#!/usr/bin/env python3
"""重播測試：把使用者真的講過的話照劇本打字送進一台私有測試伺服器，自動檢查她的回答。交給使用者前先跑這個。

用法（在 voice-front-desk/duplex）：
  ~/.local/state/voice-front-desk/duplex-venv/bin/python tests/replay.py [劇本.json ...] [--brain gemini|local] [--port 7882]
沒給劇本 = ~/.local/state/voice-front-desk/replay/scripts/ 裡全部。劇本是使用者的原話，放 repo 外。

私有伺服器：自己的埠、log、紀錄資料夾；假的 claude / hc / gh（不碰真的對話和工人）；假嘴巴（tests/fake_tts.sh，
不載模型）。--brain local 另開一台本機大腦在 7891（7871 的正式大腦有載模型時拒跑：本機一次只載一個模型）。
從不連 7870。證據放 ~/.local/state/voice-front-desk/verify-runs/replay-<時間>/。

劇本格式：
{"name": "...", "source": "server.log 11-19 15:09–15:15",
 "sessions": [{"name": "Mac·demo-workflow·…", "cwd": "/Users/x/demo-workflow", "status": "idle",
               "messages": [["user", "…"], ["assistant", "…"]]}],
 "turns": [{"say": "…", "expect_session": "demo-workflow", "stop": true}]}
每一輪都檢查：同一句重複 3 次以上、15 字以上的同一段講兩遍、說「我來查」卻沒呼叫工具、念出系統通知。
sessions 加 "host": true = 對話主機養的（假主機記下送進來的話、寫進 transcript）；其他對話主機不認得。
expect_connect：{"expect_connect": "meeting"} 這輪要讓總機接通到 name 或 folder 含這個字的對話
（看 server.log 的 switchboard_connected 事件；App 點列與大腦呼叫 connect 都記這個）。
expect_send：{"session": "meeting", "text": "Meeting App"} 這輪要送一句含 text 的話給這個對話：
經 relay 工具，或接通後總機原話直送（switchboard_sent 事件）都算；no_send：這輪不准送話。
expect_session：這輪要打開這個對話（tool_result 的 label 或 folder 含這個字）；ask_ok：沒打開但反問也算對。
stop：她要停，最多兩句、不呼叫工具；接通中 stop 輪可能沒有她的回答（原話直送，標籤判斷在 04），
檢查只看沒有工具呼叫與沒有多餘回覆。
"""
import argparse
import asyncio
import difflib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aiohttp

HERE = Path(__file__).resolve().parent
DUPLEX = HERE.parent
STATE = Path.home() / ".local/state/voice-front-desk"
PY = sys.executable
LLM_PY = STATE / "llm-venv/bin/python"
QUIET_S = 8      # her answer is over when nothing came for this long after a turn_end
TURN_MAX_S = 90
GROUNDED_S = 180  # same as server.GROUNDED_S
PROMISE = re.compile(r"我(來|再|先)?(查|讀|看|檢查|確認)(一下|看看|看)|讓我(查|讀|看|檢查|確認)")
CLAUSE = re.compile(r"[：:。！？!?\n]")


def clauses(text: str) -> list[str]:
    return [c.strip(" *-") for c in CLAUSE.split(text) if len(c.strip(" *-")) >= 4]


def most_copies(text: str) -> tuple[int, str]:
    """How many times the most repeated clause (or a near-copy of it) was said."""
    cs, best = clauses(text), (0, "")
    for c in cs:
        n = sum(difflib.SequenceMatcher(None, c, d).ratio() >= 0.6 for d in cs)
        best = max(best, (n, c))
    return best


def opened(events: list[dict]) -> list[str]:
    out = []
    for e in events:
        if e["event"] == "tool_result" and e.get("result", "").startswith("{"):
            try:
                o = json.loads(e["result"])
            except ValueError:  # cut at 400 chars in the log: take the label from the text
                m = re.search(r'"label": "([^"]*)"(?:, "folder": "([^"]*)")?', e["result"])
                o = {"label": m.group(1), "folder": m.group(2) or ""} if m else {}
            if o.get("label"):
                out.append(f"{o['label']}｜{o.get('folder', '')}")
    return out


def check_turn(turn: dict, reply: str, events: list[dict], known: tuple[str, ...] = ()) -> list[str]:
    """known: sessions she opened in the last GROUNDED_S seconds; their content is still in her context."""
    calls = [e for e in events if e["event"] == "tool_call"]
    bad = []
    n, c = most_copies(reply)
    if n >= 3:
        bad.append(f"重複：「{c}」說了 {n} 次")
    long_ = [c for c in clauses(reply) if len(c) >= 15]
    if dup := next((c for i, c in enumerate(long_) if c in long_[:i]), None):
        bad.append(f"同一段講兩遍：「{dup[:30]}」")
    if PROMISE.search(reply) and not calls:
        bad.append(f"說要查卻沒呼叫工具：「{PROMISE.search(reply).group(0)}」")
    if want := turn.get("expect_session"):
        labels = opened(events)
        wrong = [x for x in labels if want.lower() not in x.lower()]
        if wrong:
            bad.append(f"選錯對話：打開 {wrong}，要的是 {want}")
        elif labels or any(want.lower() in x.lower() for x in known):
            pass  # opened it now, or minutes ago and answers from that
        elif turn.get("ask_ok") and reply.rstrip().endswith(("？", "?")):
            pass  # unclear which one: asking back is right too
        else:
            bad.append(f"沒打開任何對話（要的是 {want}）")
    if want := turn.get("expect_connect"):
        hits = [e for e in events if e["event"] == "switchboard_connected"
                and (want.lower() in (e.get("name") or "").lower()
                     or want.lower() in (e.get("folder") or "").lower())]
        if not hits:
            got = [(e.get("name"), e.get("folder")) for e in events if e["event"] == "switchboard_connected"]
            bad.append(f"沒接通 {want}（接通事件：{got}）")
    sends = [e for e in calls if e["name"] == "relay"]
    direct = [e for e in events if e["event"] == "switchboard_sent"]
    if turn.get("no_send") and (sends or direct):
        bad.append(f"沒叫她送卻送了：工具 {[e['args'].get('text', '')[:30] for e in sends]}；"
                   f"直送 {[e.get('text', '')[:30] for e in direct]}")
    if want := turn.get("expect_send"):
        tool_done = [e for e in events if e["event"] == "tool_result" and e["name"] == "relay" and e.get("ok")
                     and want["session"].lower() in e.get("result", "").lower()]
        tool_sent = any(want["text"].lower() in e["args"].get("text", "").lower() for e in sends)
        direct_done = [e for e in direct if want["session"].lower() in (e.get("name") or "").lower()
                       and want["text"].lower() in (e.get("text") or "").lower()]
        if not ((tool_sent and tool_done) or direct_done):
            bad.append(f"沒經主機送到 {want['session']}（要含「{want['text']}」）：工具 "
                       f"{[(e['args'].get('session'), e['args'].get('text', '')[:30]) for e in sends]}；"
                       f"直送 {[(e.get('name'), e.get('text', '')[:30]) for e in direct]}")
    if turn.get("stop"):
        if calls:
            bad.append(f"叫她停還呼叫工具：{[e['name'] for e in calls]}")
        if len(clauses(reply)) > 2:
            bad.append(f"叫她停還講了 {len(clauses(reply))} 句")
    return bad


def voiced_notices(events: list[dict]) -> list[str]:
    return [e["text"] for e in events if e["event"] == "tts_out" and "系統通知" in e.get("text", "")]


def read_log(path: Path, since: float) -> list[dict]:
    out = []
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("t", 0) >= since:
            out.append(e)
    return out


def get(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return json.loads(r.read())
    except Exception:  # noqa: BLE001
        return None


class FakeHost:
    """The session host's local HTTP API (voice-front-desk/session-host), for the sessions marked "host": true:
    /list names them, /send writes the text into the transcript as the user's message."""

    def __init__(self, hosted: dict, projects: Path):
        self.hosted = hosted  # pid → session id
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, obj):
                body = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply({"ok": True, "sessions": [{"id": sid, "pid": pid, "status": "idle"}
                                                      for pid, sid in me.hosted.items()]})

            def do_POST(self):
                b = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path != "/send" or b.get("id") not in me.hosted.values():
                    return self._reply({"ok": False, "error": "主機沒有這個對話"})
                with (projects / f"{b['id']}.jsonl").open("a") as f:
                    f.write(json.dumps({"type": "user", "message": {"role": "user", "content": b["text"]}},
                                       ensure_ascii=False) + "\n")
                self._reply({"ok": True, "id": b["id"]})

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


class Server:
    """A private duplex server with fake workers and a fake mouth (the same stand-ins tests/run_protocol.sh uses)."""

    def __init__(self, script: dict, port: int, brain: str, run_dir: Path):
        self.port, self.brain, self.run = port, brain, run_dir
        self.tmp = Path(tempfile.mkdtemp(prefix="duplex-replay-"))
        self.log = run_dir / f"server-{script['_file']}.log"
        self.procs: list[subprocess.Popen] = []
        wk = self.tmp / "workers"
        for d in ("jobs", "sessions", "projects/p", "cwd", "logs", "hist", "notes"):
            (wk / d).mkdir(parents=True, exist_ok=True)
        agents, hosted = [], {}
        for i, s in enumerate(script.get("sessions", [])):
            sid = f"{i + 1:08x}-0000-0000-0000-000000000000"
            if s.get("host"):
                hosted[1000 + i] = sid
                # the real host opens every session with Remote Control: it is in the sidebar and on the 工作欄
                (wk / "sessions" / f"{1000 + i}.json").write_text(json.dumps({"bridgeSessionId": f"session_01REPLAY{i:04d}"}))
            agents.append({"pid": 1000 + i, "cwd": s["cwd"], "kind": "interactive", "name": s["name"],
                           "sessionId": sid, "status": s.get("status", "idle")})
            with (wk / "projects/p" / f"{sid}.jsonl").open("w") as f:
                for who, text in s.get("messages", []):
                    f.write(json.dumps({"type": who, "message": {"role": who, "content": text}}, ensure_ascii=False) + "\n")
        # always a fake host: the real one (7893) runs the user's sessions
        self.host = FakeHost(hosted, wk / "projects/p")
        key = self.tmp / "key"
        key.write_text(secrets.token_hex(16))
        self.env = {**os.environ,
                    "DUPLEX_CLAUDE": str(HERE / "fake_claude.py"), "DUPLEX_JOBS_DIR": str(wk / "jobs"),
                    "DUPLEX_SESSIONS_DIR": str(wk / "sessions"), "DUPLEX_PROJECTS_DIR": str(wk / "projects"),
                    "DUPLEX_WORKER_CWD": str(wk / "cwd"), "DUPLEX_ORCA": str(HERE / "fake_orca.py"),
                    "DUPLEX_WORKER_RUNS": str(wk / "runs"), "FAKE_ORCA_DIR": str(wk / "orca"),
                    "FAKE_ORCA_LOG": str(wk / "orca.jsonl"), "FAKE_ORCA_TERMINALS": "{}",
                    "FAKE_CLAUDE_LOG": str(wk / "calls.jsonl"), "FAKE_CLAUDE_AGENTS": json.dumps(agents, ensure_ascii=False),
                    "DUPLEX_RC_LOGS": str(wk / "logs"), "DUPLEX_SIDEBAR_LIST": "0", "DUPLEX_NOTES_DIR": str(wk / "notes"),
                    "DUPLEX_GH": str(HERE / "fake_gh.py"), "FAKE_GH_LOG": str(wk / "gh.jsonl"),
                    "DUPLEX_ASR_SHARE": "0", "DUPLEX_PIPELINE": "text", "DUPLEX_PORT": str(port),
                    "DUPLEX_LOG": str(self.log), "DUPLEX_HISTORY": str(wk / "hist"), "DUPLEX_KEY_FILE": str(key),
                    "DUPLEX_VOICE_PY": str(HERE / "fake_tts.sh"), "DUPLEX_SESSION_HOST_URL": self.host.url}
        self.env.pop("DUPLEX_TEXT_BACKEND", None)
        self.env["DUPLEX_FAKE_PY"] = sys.executable  # fake_tts.sh runs the stand-in mouth with the test's own Python
        if brain == "none":  # no brain, no Google credentials: only what the switchboard sends straight through
            self.env["DUPLEX_NO_CLOUD"] = "1"
        if brain == "local":
            self.env.update(DUPLEX_TEXT_BACKEND="local", DUPLEX_LOCAL_LLM_URL="http://127.0.0.1:7891")

    def start(self) -> None:
        if self.brain == "local":
            real = get("http://127.0.0.1:7871/health") or {}
            if real.get("brain"):
                sys.exit(f"正式大腦（7871）載著 {real['brain']}：本機一次只載一個模型，先別跑 --brain local")
            self.procs.append(subprocess.Popen([str(LLM_PY), "-I", "localllm_server.py", "qwenpaw", "7891"], cwd=DUPLEX,
                                               stdout=open(self.run / "brain.log", "a"), stderr=subprocess.STDOUT))
            for _ in range(180):
                if (get("http://127.0.0.1:7891/health") or {}).get("ok"):
                    break
                time.sleep(1)
            else:
                self.stop()
                sys.exit("測試用本機大腦 3 分鐘內沒載好，看 brain.log")
        self.procs.append(subprocess.Popen([PY, "server.py"], cwd=DUPLEX, env=self.env,
                                           stdout=open(self.run / "server.out", "a"), stderr=subprocess.STDOUT))
        for _ in range(60):
            if any(e["event"] == "tts_ready" for e in read_log(self.log, 0)):
                return
            time.sleep(1)
        self.stop()
        sys.exit(f"測試伺服器沒起來，看 {self.run / 'server.out'}")

    def stop(self) -> None:  # by PID, children first; never by name
        self.host.http.shutdown()
        self.host.http.server_close()
        for p in reversed(self.procs):
            kids = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
            for k in kids:
                subprocess.run(["kill", k], capture_output=True)
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()


async def converse(port: int, turns: list[dict], log: Path) -> list[dict]:
    out = []
    async with aiohttp.ClientSession() as s, s.ws_connect(f"ws://127.0.0.1:{port}/ws", max_msg_size=0) as ws:
        end = time.time() + 60
        while time.time() < end:  # the service says "ready" once her brain is connected
            m = await ws.receive(timeout=end - time.time())
            if m.type == aiohttp.WSMsgType.TEXT and json.loads(m.data).get("type") == "ready":
                break
        for turn in turns:
            t0 = time.time()
            await ws.send_json({"type": "text", "text": turn["say"]})
            reply, ended, last = "", False, time.time()
            while time.time() - t0 < TURN_MAX_S and not (ended and time.time() - last > QUIET_S):
                try:
                    m = await ws.receive(timeout=1)
                except asyncio.TimeoutError:
                    # 接通後原話直送不會有她的回答；打字直送也不經 textpipe 的 turn_complete，
                    # 所以看本輪有沒有 switchboard_sent，有就當這輪結束，不要等滿 90 秒。
                    if not ended and any(e.get("event") == "switchboard_sent" for e in read_log(log, t0)):
                        ended = True
                    continue
                if m.type != aiohttp.WSMsgType.TEXT:
                    break
                d, last = json.loads(m.data), time.time()
                if d.get("type") == "reply":
                    reply += d.get("text", "")
                elif d.get("type") == "turn_end":
                    ended = bool(reply)  # 工具呼叫的輪也會 turn_end，她的回答在下一輪；不能在這收尾
            await asyncio.sleep(0.5)
            out.append({"turn": turn, "reply": reply, "events": read_log(log, t0)})
            # events of this turn only: cut at the next turn's start later
    for a, b in zip(out, out[1:]):
        a["events"] = [e for e in a["events"] if e["t"] < b["events"][0]["t"]] if b["events"] else a["events"]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("scripts", nargs="*")
    ap.add_argument("--brain", choices=["gemini", "local"], default="gemini")
    ap.add_argument("--port", type=int, default=7882)
    a = ap.parse_args()
    files = [Path(p) for p in a.scripts] or sorted((STATE / "replay/scripts").glob("*.json"))
    if not files:
        sys.exit("沒有劇本：~/.local/state/voice-front-desk/replay/scripts/*.json")
    run = STATE / "verify-runs" / time.strftime("replay-%Y%m%d-%H%M%S")
    run.mkdir(parents=True)
    failed = 0
    for f in files:
        script = {**json.loads(f.read_text()), "_file": f.stem}
        srv = Server(script, a.port, a.brain, run)
        srv.start()
        try:
            results = asyncio.run(converse(a.port, script["turns"], srv.log))
        finally:
            srv.stop()
        print(f"== {script.get('name', f.stem)}（大腦 {a.brain}）")
        all_events = [e for r in results for e in r["events"]]
        for i, r in enumerate(results, 1):
            t0 = r["events"][0]["t"] if r["events"] else time.time()
            known = tuple(x for p in results[:i - 1] for x in opened([e for e in p["events"] if t0 - e["t"] < GROUNDED_S]))
            bad = check_turn(r["turn"], r["reply"], r["events"], known)
            failed += bool(bad)
            print(f"{'✗' if bad else '✓'} {i}. 你：{r['turn']['say']}")
            print(f"     她：{r['reply'][:160]}{'…' if len(r['reply']) > 160 else ''}")
            for b in bad:
                print(f"     → {b}")
        if v := voiced_notices(all_events):
            failed += 1
            print(f"✗ 念出系統通知：{v}")
        (run / f"{f.stem}.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))
    print(f"\n{'全部通過' if not failed else f'{failed} 項失敗'}；證據：{run}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
