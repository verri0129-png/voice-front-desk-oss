"""Local brain for a TEST counter: one MLX model behind a tiny HTTP endpoint, driven by the smallwrap recipe.

Run with the llm venv (it has mlx_lm), never inside the duplex venv:
  python -I localllm_server.py <brain name in brain/brains.json> [port]         e.g. ... e128-ha 7891
  python -I localllm_server.py <model path> [port] [recipe] [window]           (bench form, window "N:M")
The brain code (smallwrap, recipes, prompts) is brain/ next to this file; LOCALLLM_LIB points elsewhere (bench copy).

POST /pin   body {"brain": "<name>"}  (auto mode, the App's 大腦 menu) — the small one: go to it and stay; the big one:
  back to choosing by memory (now, if there is room); "gemini": unload and keep nothing loaded (the counter's Gemini
  answers). Answer {"pinned": ..., "brain": <loaded now>}; unknown name 400.
POST /turn  body {"messages": [...]}  — the WHOLE conversation, normalised by localllm.py:
  {"role": "user"|"tool", "content": str} | {"role": "assistant", "content": str, "call": [name, args] | null}
Answer: NDJSON lines {"text": "..."} (as she speaks), then {"call": [name, args]} or nothing, then {"done": {...}}.
She stays quiet (stay_silent, or the gate): {"silent": "tool" | "gate"} instead of words and call.

The recipe brings its own system prompt and tool list (the tool names match the counter's), so the server's system
prompt and tools are ignored. One conversation is kept warm: when the new list starts with what the server already has,
only the tail is fed; anything else (history trimmed, App reconnect) rebuilds the session from the list.
POST /complete body {"system", "user", "max_tokens"?, "wait_s"?, "timeout_s"?} — one-shot answer on the loaded model
  (asr-service's dictation rewrite): no recipe, tools, gate or history, greedy, thinking off. It takes the same
  lock as /turn (waits at most wait_s, default 3), stops at timeout_s (default 20). Answer {"text", "brain", "ms"};
  busy / switching / no brain 503, timeout 504, bad body 400.

Window "N:M": past N user turns, forget all but the last M (done after the reply, off the clock)."""
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BRAIN_DIR = os.environ.get("LOCALLLM_LIB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "brain")
sys.path.insert(0, BRAIN_DIR)
import mlx.core as mx  # noqa: E402
from mlx_lm import load  # noqa: E402
import smallwrap, recipes, complete  # noqa: E402

BRAINS_FILE = json.load(open(os.path.join(BRAIN_DIR, "brains.json")))
BRAINS = {k: dict(v, model=os.path.expanduser(v["model"])) for k, v in BRAINS_FILE.items() if not k.startswith("_")}
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 7891
SILENT_MARK = "（沒出聲）"  # = localllm.SILENT_MARK: what the client's history holds for a turn she stayed quiet in
QUIET = "stay_silent"


class Brain:
    """One loaded model with its recipe, window and (brains.json rows only) gate."""

    def __init__(self, name, repo, recipe, win, gate_cfg):
        t0 = time.time()
        self.name, self.repo, self.recipe, self.win, self.gate_cfg = name, repo, recipe, win, gate_cfg
        if not os.path.isdir(repo):  # the external disk is not mounted: fail fast, the counter falls back
            raise FileNotFoundError(repo)
        model_tok = load(repo)
        self.model, self.tok = model_tok
        self.llm = smallwrap.make(repo, model_tok=model_tok, **recipes.get(recipe))
        self.caller = getattr(self.llm, "a", self.llm)  # the prefix that writes tool calls (DualLLM.a, or the ToolLLM)
        self.gate = None
        if gate_cfg:
            from gate import Gate
            self.gate = Gate(*model_tok, gate_cfg["version"])
        print(f"LOCALLLM ready {name} {repo} recipe={recipe} window={win} gate={gate_cfg} "
              f"load_s={time.time() - t0:.1f} port={PORT}", flush=True)

    def complete(self, system: str, user: str, max_tokens: int, deadline: float) -> str:
        from mlx_lm import stream_generate
        prompt = complete.chat_prompt(self.tok, system, user, smallwrap.think_kw(self.tok, False))
        out = []
        for r in stream_generate(self.model, self.tok, prompt, max_tokens=max_tokens):  # no sampler = greedy
            out.append(r.text)
            if time.time() > deadline:
                raise TimeoutError
        return complete.clean("".join(out))

    @classmethod
    def named(cls, name):
        row = BRAINS[name]
        return cls(name, row["model"], row["recipe"], tuple(row["window"]), row.get("gate"))


MU = threading.Lock()  # one model, one stream: turns and switches take it
CUR = {"b": None, "switching": False}
PARKED = {"on": False}  # /unload: the counter is deactivated, nothing loaded until /load (停用即卸載)
SWR = {"sw": None}  # the memory Switcher (auto mode only): /pin sets its pin
STATE = {"sess": None, "have": []}  # have = the normalised list the session holds (what the client will send back)


def to_model(m: dict) -> dict:
    """A normalised message → the message smallwrap keeps (an assistant call is written in the model's own syntax)."""
    if m["role"] == "assistant":
        text = m.get("content") or ""
        if text == SILENT_MARK and not m.get("call"):  # a quiet turn: the model sees its own stay_silent call again
            m = {"content": "", "call": [QUIET, {}]}
            text = ""
        if m.get("call"):
            name, args = m["call"]
            ct = CUR["b"].caller._call_text({"role": "assistant", "content": "", "tool_calls": [
                {"type": "function", "function": {"name": name, "arguments": args}}]})
            text = (text + "\n" + ct).strip()
        return {"role": "assistant", "content": text}
    return {"role": m["role"], "content": m.get("content") or ""}


def set_history(sess, msgs: list) -> None:
    hist = [to_model(m) for m in msgs]
    llm = CUR["b"].llm
    if hasattr(sess, "a"):  # DualSession: both prefixes get the same history
        sess.a.messages = list(llm.a.base_msgs) + hist
        sess.b.messages = list(llm.b.base_msgs) + hist
    else:
        sess.messages = list(llm.base_msgs) + hist


def add_history(sess, msgs: list) -> None:
    """Append messages to the session without feeding them now (the next turn's sync feeds the difference)."""
    hist = [to_model(m) for m in msgs]
    for s in (sess.a, sess.b) if hasattr(sess, "a") else (sess,):
        s.messages = s.messages + hist


def prepare(msgs: list):
    """Session + the new messages to feed. Reuse the warm session when it is a prefix; else rebuild."""
    have = STATE["have"]
    if STATE["sess"] is not None and len(msgs) > len(have) and msgs[:len(have)] == have:
        return STATE["sess"], msgs[len(have):], False
    k = len(msgs)  # the tail = everything after the last assistant message
    while k > 0 and msgs[k - 1]["role"] != "assistant":
        k -= 1
    sess = CUR["b"].llm.new_session()
    set_history(sess, msgs[:k])
    return sess, msgs[k:], True


def keep_warm(B, sess) -> None:
    """After a turn: cut the history to the window, then feed what is certain while waiting for the next user."""
    if B.win and sum(1 for m in sess.messages if m["role"] == "user") > B.win[0]:
        B.llm.trim_history(sess, B.win[1])
    B.llm.idle_sync(sess)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _line(self, obj) -> bool:
        b = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
        try:
            self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
            self.wfile.flush()
            return True
        except OSError:
            return False

    def _end(self) -> bool:
        """The chunked-encoding end marker; False when the client is gone."""
        try:
            self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
            return True
        except OSError:
            return False

    def _local(self) -> bool:
        # DNS 重綁：網頁把自己的網域指到 127.0.0.1 就能打進來；Host 不是本機就不理（同 session-host/host.py）
        return self.headers.get("Host", "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

    def _empty(self, code: int):
        self.send_response(code); self.send_header("Content-Length", "0"); self.end_headers()

    def do_GET(self):
        if not self._local():
            return self._empty(403)
        b = CUR["b"]
        sw = SWR["sw"]
        body = json.dumps({"ok": b is not None and not CUR["switching"], "brain": b and b.name, "repo": b and b.repo,
                           "recipe": b and b.recipe, "switching": CUR["switching"],
                           "pinned": sw and (sw.pinned or sw.big), "parked": PARKED["on"]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def _pin(self):
        sw = SWR["sw"]
        try:
            name = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["brain"]
        except Exception:  # noqa: BLE001
            name = None
        if SW.get("fixed") and name in SW.get("order", []):  # fixed: the App's other local choice (e128-ha) means the fixed one
            name = SW["fixed"]
        if sw is None or name not in ORDER + [CLOUD]:
            return self._json(400, {"error": "unknown brain or not in auto mode", "brains": ORDER + [CLOUD]})
        sw.pin(name)
        have = CUR["b"] and CUR["b"].name
        to = None
        if not CUR["switching"] and not PARKED["on"]:  # parked: remember the choice, load on /load; mid-swap: the watcher judges with the pin afterwards
            if name == CLOUD and have:
                to = CLOUD
            elif name == sw.small and have != sw.small:
                to = sw.small
            elif name == sw.big and have != sw.big and sw.start(available_gb()) == sw.big:
                to = sw.big
        print("PIN", json.dumps({"brain": name, "have": have, "swap_to": to}), flush=True)
        if to:
            threading.Thread(target=swap, args=(to,), daemon=True).start()
        return self._json(200, {"pinned": sw.pinned or sw.big, "brain": have})

    def _park(self, on: bool):
        """/unload: the counter was deactivated — free the model, keep the 大腦 choice. /load: activated again —
        load what the choice says (nothing for Gemini). Both return at once; the swap runs in the background."""
        sw = SWR["sw"]
        if sw is None:
            return self._json(400, {"error": "not in auto mode"})
        PARKED["on"] = on
        have = CUR["b"] and CUR["b"].name
        print("PARK" if on else "UNPARK", json.dumps({"have": have, "switching": CUR["switching"]}), flush=True)
        threading.Thread(target=settle_park, daemon=True).start()
        return self._json(200, {"parked": on, "brain": have})

    def _complete(self):
        try:
            system, user, max_tokens, wait_s, timeout_s = complete.parse(
                json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        except Exception as e:  # noqa: BLE001
            return self._json(400, {"error": repr(e)[:200]})
        if CUR["switching"] or CUR["b"] is None:
            return self._json(503, {"error": "no brain"})
        if not MU.acquire(timeout=wait_s):  # she is talking: the caller falls back to the cloud
            return self._json(503, {"error": "busy"})
        t = time.time()
        try:
            B = CUR["b"]
            if B is None:
                return self._json(503, {"error": "no brain"})
            text = B.complete(system, user, max_tokens, t + timeout_s)
        except TimeoutError:
            return self._json(504, {"error": f"timeout {timeout_s}s"})
        except Exception as e:  # noqa: BLE001
            print("COMPLETE_FAILED", repr(e)[:300], flush=True)
            return self._json(500, {"error": repr(e)[:200]})
        finally:
            MU.release()
        ms = int((time.time() - t) * 1000)
        print("COMPLETE", json.dumps({"brain": B.name, "ms": ms, "in": len(user), "out": len(text)}), flush=True)
        return self._json(200, {"text": text, "brain": B.name, "ms": ms})

    def do_POST(self):
        if not self._local():
            return self._empty(403)
        if self.path == "/pin":
            return self._pin()
        if self.path == "/complete":
            return self._complete()
        if self.path in ("/unload", "/load"):
            return self._park(self.path == "/unload")
        if self.path != "/turn":
            return self._empty(404)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        msgs, want_gate = body["messages"], bool(body.get("gate"))
        if CUR["switching"] or CUR["b"] is None:  # loading / swapping models, or none could load: the counter uses Gemini
            return self._empty(503)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson"); self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        with MU:
            B = CUR["b"]
            if B is None:  # a switch failed while this request waited for the lock
                self._line({"error": "no brain loaded"}); self._end(); return
            t = time.time()
            sess, new, rebuilt = prepare(msgs)
            if not new:  # nothing new to answer (should not happen): say nothing
                self._line({"done": {"empty": True}}); self._end(); return
            gate_score = None
            if want_gate and B.gate is not None and new[-1]["role"] == "user":
                try:
                    gate_score = round(B.gate.score(new[-1]["content"] or ""), 3)
                except Exception as e:  # noqa: BLE001  the gate failing must not cost the answer: answer it
                    print("GATE_FAILED", repr(e)[:300], flush=True)
                if gate_score is not None and gate_score >= B.gate_cfg["threshold"]:  # not meant for her: no words, no call; warm session untouched
                    info = {"total_s": round(time.time() - t, 3), "gate": gate_score}
                    self._line({"silent": "gate", "score": gate_score})
                    self._line({"done": info})
                    self._end()
                    quiet = {"role": "assistant", "content": SILENT_MARK, "call": None}  # = what the client stores
                    add_history(sess, new + [quiet])
                    STATE["sess"], STATE["have"] = sess, msgs + [quiet]
                    keep_warm(B, sess)
                    print("TURN", json.dumps({**info, "silent": "gate", "heard": (new[-1]["content"] or "")[:80]},
                                             ensure_ascii=False), flush=True)
                    return
            gone = {"v": False}
            segs: list[str] = []

            held = {"s": ""}  # a tail that could be the start of the tool name: wait for the next token to decide

            def emit(s):
                if s:
                    segs.append(s)
                    if not self._line({"text": s}):
                        gone["v"] = True

            def on_text(seg):  # the tool name arrives one token at a time ("stay", "_s", "ilent"): never stream it
                buf = (held["s"] + seg).replace(QUIET, "")
                k = next((i for i in range(len(buf)) if QUIET.startswith(buf[i:])), len(buf))
                held["s"] = buf[k:]
                emit(buf[:k])

            try:
                r = B.llm.turn(sess, complete.with_clock([to_model(m) for m in new]), max_tokens=200, on_text=on_text, should_stop=lambda n: gone["v"])
            except Exception as e:  # the session may hold half a turn now: forget it, the next request rebuilds
                STATE["sess"], STATE["have"] = None, []
                print("TURN_FAILED", repr(e)[:300], flush=True)
                self._line({"error": repr(e)[:200]}); self._end()
                return
            emit(held["s"])
            said = "".join(segs)  # = exactly what was streamed, so the client's history matches STATE["have"]
            call = [r["call"][0], r["call"][1]] if r["call"] else None
            if not said and r["visible"] and not call and not r.get("cancelled"):
                said = r["visible"].replace(QUIET, "")
                if said:
                    self._line({"text": said})
            silent = None
            if call and call[0] == QUIET:  # she chose to stay quiet: no call goes out (unless she already spoke)
                call = None
                if not said:
                    silent = "tool"
                    self._line({"silent": silent})
            elif call:
                self._line({"call": call})
            info = {"first_s": round(r["first_s"] or 0, 3), "total_s": round(time.time() - t, 3), "fed": r.get("fed"),
                    "path": r.get("path"), "rebuilt": rebuilt, "n_tokens": r.get("n_tokens"), "gate": gate_score,
                    "brain": B.name}
            self._line({"done": info})
            if not self._end():
                gone["v"] = True
            if gone["v"] or r.get("cancelled"):
                STATE["sess"], STATE["have"] = None, []  # the client kept something else: rebuild next time
            else:
                STATE["sess"], STATE["have"] = sess, msgs + [
                    {"role": "assistant", "content": SILENT_MARK if silent else said, "call": call}]
                keep_warm(B, sess)
            print("TURN", json.dumps({**info, "said": said[:80], "call": call and call[0], "silent": silent},
                                     ensure_ascii=False), flush=True)


def warm_up(b):
    """One tiny answer right after loading (still under MU), so the first real request does not pay the
    Metal kernel compile (~1.5 s extra, enough to time out callers that fall back to the cloud). Failure only logs."""
    t = time.time()
    try:
        b.complete("", "你好", 4, t + 30)
        print("WARMED", json.dumps({"brain": b.name, "ms": int((time.time() - t) * 1000)}), flush=True)
    except Exception as e:  # noqa: BLE001
        print("WARM_FAILED", repr(e)[:200], flush=True)


def swap(name):
    """Unload the current model, then load `name` (one model at a time); if it fails, the other one; both fail →
    nothing loaded (503) and the next check tries again. Holds MU, so no turn runs half on each."""
    import gc
    if name == CLOUD:  # 大腦「Gemini（雲端）」: unload only; /turn answers 503 and the counter's Gemini replies
        CUR["switching"] = True
        with MU:
            try:
                old = CUR["b"]
                CUR["b"], STATE["sess"], STATE["have"] = None, None, []
                del old
                gc.collect(); mx.clear_cache()
                print("SWITCH_UNLOADED", json.dumps({"to": CLOUD, "active_gb": round(mx.get_active_memory() / 1e9, 2)}),
                      flush=True)
            finally:
                CUR["switching"] = False
        return
    # fall back only to smaller brains: a failed down-switch must not reload the big one under the same memory pressure
    smaller = ORDER[ORDER.index(name) + 1:] if name in ORDER else []
    tries = [n for n in [name] + smaller if os.path.isdir(BRAINS[n]["model"])]
    have = CUR["b"] and CUR["b"].name
    if have and (not tries or tries[0] == have):  # the wanted one is not on disk: keep the one that runs
        print("SWITCH_SKIPPED", json.dumps({"asked": name, "missing": BRAINS[name]["model"], "keep": have}), flush=True)
        return
    CUR["switching"] = True  # before the lock: new requests get 503 at once instead of queueing behind the swap
    with MU:
        try:
            old = CUR["b"]
            CUR["b"], STATE["sess"], STATE["have"] = None, None, []
            del old
            gc.collect(); mx.clear_cache()
            print("SWITCH_UNLOADED", json.dumps({"active_gb": round(mx.get_active_memory() / 1e9, 2)}), flush=True)
            for n in tries or [name]:  # nothing on disk: try the wanted one anyway (logs why it failed)
                try:
                    CUR["b"] = Brain.named(n)
                    print("SWITCH", json.dumps({"to": n, "asked": name}), flush=True)
                    warm_up(CUR["b"])
                    return
                except Exception as e:  # noqa: BLE001
                    print("SWITCH_FAILED", json.dumps({"brain": n, "error": repr(e)[:200]}), flush=True)
                    gc.collect(); mx.clear_cache()
        finally:
            CUR["switching"] = False


def settle_park():
    """After /unload or /load: wait out a running swap (an /unload mid-load must not leave the model loaded), then
    unload if parked, or load the 大腦 choice if not parked and nothing is loaded."""
    with SETTLE:  # one settler at a time; re-check after each swap so the last /load or /unload wins
        while True:
            while CUR["switching"]:
                time.sleep(0.5)
            have = CUR["b"] and CUR["b"].name
            to = (CLOUD if have else None) if PARKED["on"] else (None if have else SWR["sw"].start(available_gb()))
            if not to:
                return
            swap(to)
            if (CUR["b"] and CUR["b"].name) == have:  # the swap failed: stop, never retry in a loop
                return


SETTLE = threading.Lock()


def watch(sw):
    while True:
        time.sleep(SW["every_s"])
        if CUR["switching"]:  # a load is still running (the first one takes ~10 s): judge after it
            continue
        try:
            avail = available_gb()
            to = sw.decide(CUR["b"] and CUR["b"].name, avail, time.time())
        except Exception as e:  # noqa: BLE001
            print("SWITCH_CHECK_FAILED", repr(e)[:200], flush=True); continue
        if to is not None:
            print("SWITCH_START", json.dumps({"from": CUR["b"] and CUR["b"].name, "to": to, "avail_gb": round(avail, 1)}),
                  flush=True)
            swap(to)


SW = BRAINS_FILE.get("_switch", {})
ORDER = [SW["fixed"]] if SW.get("fixed") else SW.get("order", [])  # fixed: one local brain, no memory switching
if sys.argv[1] == "auto":  # the service: pick by memory now, keep checking
    from switch import CLOUD, Switcher, available_gb
    sw = SWR["sw"] = Switcher(ORDER, {n: BRAINS[n]["need_gb"] for n in ORDER}, SW["down_below_gb"], SW["up_above_gb"],
                              SW["hold_s"])
    avail = available_gb()
    if SW.get("fixed"):  # nothing loaded until the counter is activated (/load); deactivated → /unload
        PARKED["on"], first = True, None
    else:
        sw.pin(SW.get("start_pin"))  # "gemini": start with nothing loaded (the counter's Gemini answers)
        first = sw.start(avail)
    print("SWITCH_START", json.dumps({"from": None, "to": first, "pinned": sw.pinned, "avail_gb": round(avail, 1)}), flush=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)  # listen first: while loading, /turn answers 503
    if first is not None:
        CUR["switching"] = True  # until the first load ends; the watcher must not start a second one
        threading.Thread(target=swap, args=(first,), daemon=True).start()
    if not SW.get("fixed"):
        threading.Thread(target=watch, args=(sw,), daemon=True).start()
    srv.serve_forever()
elif sys.argv[1] in BRAINS:  # one brain from brains.json, no switching
    ORDER = [sys.argv[1]]
    CUR["b"] = Brain.named(sys.argv[1])
else:  # a model path (bench form): recipe and window from the command line, no gate
    CUR["b"] = Brain("bench", sys.argv[1], sys.argv[3] if len(sys.argv) > 3 else "shortpq+fsq+dualr+cg+bc+S0.7@free",
                     tuple(int(x) for x in sys.argv[4].split(":")) if len(sys.argv) > 4 else None, None)
ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
