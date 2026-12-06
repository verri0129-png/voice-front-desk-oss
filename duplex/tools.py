"""小妹的工具：宣告（TOOLS / TEXT_TOOLS）與執行（run_tool）。

server.py 以 `python server.py` 啟動（模組名是 __main__），所以這裡不 import server，而是由 server 在載入時設
`tools.S = sys.modules[__name__]`；共用狀態（log、send、workers、switchboard…）一律在呼叫當下讀 `S.<name>`，
測試對 server 的 monkeypatch 因此照樣生效。
"""
import json
import re
import time
from datetime import datetime

from google.genai import types

import directory as directory_mod
import switchboard as switchboard_mod

S = None  # the server module, set by server.py at import time


# --- worker tools (Gemini function calling) -----------------------------------------------------------------------
# All NON_BLOCKING: she keeps talking while the tool runs; results come back WHEN_IDLE (after the user stops).
# A tool call ends Gemini's turn with no text and her answer comes in the next turn, so the reply mode (spoken or
# text only) is kept from the user's last input (see `handle`).
_S = types.Schema


def _tool(name: str, desc: str, props: dict | None = None, required: list[str] | None = None):
    return types.FunctionDeclaration(
        name=name, description=desc, behavior=types.Behavior.NON_BLOCKING,
        parameters=_S(type="OBJECT", properties=props, required=required) if props else None)


# 6 tools, the same for every brain: she is a switchboard and never answers facts herself.
TOOLS = [types.Tool(function_declarations=[
    _tool("check_status", "唯讀查使用者電腦上現在所有 Claude 對話和工人：在跑、卡住等回答、做完、開著沒在跑。"
                          "使用者問某一個（「1017 做到哪了」）就把它的名字填 target，只回那一個。",
          {"target": _S(type="STRING", description="使用者問的那個對話或工人的名字、資料夾名稱或編號；問全部就不填")}),
    _tool("read_session", "唯讀讀一個開著的 Claude 對話最後幾則完整的對話內容（使用者問某個對話在講什麼、問他什麼、"
                          "做到哪、最後講什麼時用；用工作欄或側邊欄上的名字、資料夾名稱都可以）。",
          {"session": _S(type="STRING", description="對話的名字（工作欄上看到的）、資料夾名稱或編號")}, ["session"]),
    _tool("connect", "接通一個對話，之後使用者講的每一句原話都直接送進去，不用再逐句轉述。"
                     "使用者說「接 X」「進去 X 問」「回到 X」「把我的話送去 X」時用；"
                     "target 填他說的對話名字、資料夾名稱或編號原字串，不要自己改成別的名字或猜。"
                     "名字有兩個以上接近時總機會回問「1 是 A、2 是 B」；只能念的對話會回「這個只能念，不能送」。"
                     "結果是一句可念的話，照它告訴使用者。",
          {"target": _S(type="STRING", description="使用者說的對話名字、資料夾名稱或編號，照原字串填"
                                                   "（例：demo-workflow、3、第三個）")}, ["target"]),
    _tool("hangup", "掛斷目前的接通，回到待命，之後的話不再送進去。"
                    "使用者說「掛斷」「出來」「切掉」「換別的」「這個可以結束了」時用。"
                    "結果是一句可念的話（例如「掛斷 X 了」），照它告訴使用者。"),
    _tool("dispatch_worker", "開一個新的工人做一件新的事（action=open，預設），或停掉你開的工人（action=stop）。"
                             "開：每個工人開一個新的 Orca 終端機，預設是訂閱 Claude；使用者說用 API、1017、Qwen 才換。"
                             "停：只能停你開的工人，使用者自己開的對話不能停。開和停都要先複述、他說好才做。",
          {"action": _S(type="STRING", description="open（開新工人，預設）或 stop（停掉你開的工人）"),
           "task": _S(type="STRING", description="開：要工人做的事，用使用者的原話完整寫清楚（含專案名稱；"
                                                  "使用者要工人說的字句保留原文，不要翻譯）；停：不填"),
           "name": _S(type="STRING", description="開：工人名字（使用者有指定就照填；只能用英文小寫、數字與連字號，最多 32 個字）；"
                                                  "停：要停的工人名字或編號，講「那件」就不填"),
           "worker": _S(type="STRING", description="開：派哪一種工人：claude（訂閱 Claude，預設）、claude-api（使用者說 API 才填）、"
                                                    "1017（DeepSeek）、qwen（Qwen）；使用者沒指定就不填"),
           "folder": _S(type="STRING", description="開：在哪個資料夾開工：絕對路徑，或使用者說的專案名字；使用者沒指定就不填"),
           "model": _S(type="STRING", description="開：fable / opus / sonnet / haiku（只有 Claude 工人能選）；使用者沒指定就不填"),
           "effort": _S(type="STRING", description="開：low / medium / high（只有 Claude 工人能選）；使用者沒指定就不填"),
           "resume": _S(type="STRING", description="開：使用者要某個已經做完的 Claude 工人「接著做」時，填那個工人的名字；"
                                                    "task 寫接下來要它做的事。其他情況不填"),
           "confirm": _S(type="BOOLEAN", description="使用者聽完你的複述、在下一句明確說好之後才填 true；第一次呼叫不填")}),
    _tool("relay", "傳話：使用者問任何問題、要某個對話做事或看一下東西（「問 X ……」「叫 X 看一下……」），都用這個。"
                   "總機把他的原話一字不差送進那個對話、等它回覆、自己念給使用者聽，你不用再講內容。"
                   "他沒說要問哪個對話時 target 留空，總機會問他要問哪個對話。",
          {"target": _S(type="STRING", description="使用者說的對話名字、資料夾名稱或編號，照原字串填；他沒講就留空"),
           "text": _S(type="STRING", description="使用者要問的話，照他的原話，不要改寫或補字")}, ["text"]),
])]


def _blocking(decl: types.FunctionDeclaration) -> types.FunctionDeclaration:
    """The same declaration without NON_BLOCKING (a Live-only field): generate_content answers a call in the next turn."""
    return types.FunctionDeclaration(name=decl.name, description=decl.description, parameters=decl.parameters)


TEXT_TOOLS = [types.Tool(function_declarations=[_blocking(d) for d in TOOLS[0].function_declarations])]


def task_key(task: str) -> str:
    """Same task = same words, whatever the spacing / punctuation Gemini puts around them."""
    return re.sub(r"[\W_]+", "", task.lower())


REFUSAL = re.compile(r"不要|不用|先不|先別|算了|不行|不好|不對|不確定|不可以|不同意|反對|別派|別停|等一下|(?<![\w-])no(?![\w-])(?!\s*problem)|nope",
                     re.I)
# 同意要明確說好／對／確定（使用者 定），沒說就不執行、再問一次。Whole-reply match, not a word search
# (code review): the reply, minus punctuation, fillers and end particles, must BE a yes, so 你好／還好／對不起／
# 不太好／可以幫我換…嗎／her own 「確定要派嗎」 echoed back through local ASR (dispatch reached the text pipeline 11-15)
# never pass. Anything else since she asked → unclear → she asks again.
_YES = r"(?:好|對|是|確定|可以|沒問題|沒錯|行|ok(?:ay)?|yes|no ?problem)"
_YES_TAIL = r"(?:(?:派|查|停|去|做|開|跑)(?:掉|一下)?吧?|就這樣|麻煩你|麻煩了|謝謝)?"
APPROVAL = re.compile(rf"(?:{_YES}[啊阿的啦喔哦呀囉吧耶la]*)+{_YES_TAIL}[啊吧喔]*", re.I)
_NOT_WORDS = re.compile(r"[\W_]+")
_FILLER = re.compile(r"^(?:嗯|呃|喔|欸|那|恩)+")


def approved(text: str) -> bool:
    """The user's reply since she asked is an explicit yes and nothing else."""
    if "?" in text or "？" in text:  # 確定？ 沒問題吧？ are questions back, not answers
        return False
    t = _FILLER.sub("", _NOT_WORDS.sub("", text.lower().replace("no problem", "noproblem")))
    return bool(t) and bool(APPROVAL.fullmatch(t))


def confirm_gate(act, tool: str, key, args: dict) -> dict | None:
    """Dispatching or stopping a worker needs the user's OK, checked here and not only by the prompt: the call
    goes through (None) only with confirm=true, when this activation holds a pending request with the same key
    (same task / same worker), younger than CONFIRM_TTL_S, after which she asked (a turn of hers with text ended)
    and the user then explicitly said yes (APPROVAL, not a refusal). On success `args` gets the arguments of the
    request she read back (folder, name, model…), never ones changed on the confirming call. Anything else → a
    needs_confirm answer (and the request is kept; a refusal drops it)."""
    if not S.DISPATCH_CONFIRM or act is None:
        return None
    now = time.time()
    for k in [k for k, p in act.pending_confirm.items() if now - p["t"] > S.CONFIRM_TTL_S]:
        del act.pending_confirm[k]
    asked = args.get("confirm") in (True, "true")
    p = act.pending_confirm.get((tool, key))
    answered = [q for q in act.pending_confirm.values() if q["armed"] and act.t_input > q["armed"]]
    if asked and answered and REFUSAL.search(act.input_text):
        for (t, k), q in list(act.pending_confirm.items()):
            if q in answered:
                del act.pending_confirm[(t, k)]
        S.log("confirm_refused", tool=tool)
        return {"ok": False, "refused": True, "instruction": "使用者說不要，沒有執行。跟他說好的、不做了，不要再呼叫。"}
    if asked and answered and not approved(act.input_text):
        for q in answered:
            q["armed"] = None  # 要她重問一次，使用者再回答才算
        S.log("confirm_unclear", tool=tool)
        return {"ok": False, "needs_confirm": True,
                "instruction": "使用者沒有明確說好、對或確定，所以還沒執行。再問他一次要不要；他明確說好才用完全一樣的內容加 confirm=true 呼叫。"}
    if asked and p and p in answered:
        del act.pending_confirm[(tool, key)]
        args.update(p["args"])
        S.log("confirm_ok", tool=tool)
        return None
    same_tool = [q for (t, _), q in act.pending_confirm.items() if t == tool and q in answered]
    if asked and p is None and len(same_tool) == 1:
        # she reworded the request the user just approved: no new question, tell her the exact words to resend
        S.log("confirm_reworded", tool=tool)
        return {"ok": False, "needs_confirm": True, "approved": same_tool[0]["args"],
                "instruction": "內容跟使用者剛剛同意的不一樣。若要做他同意的那件，用 approved 裡完全一樣的內容加 confirm=true 再呼叫"
                               "（不用再問他）；要做別的，就先複述新的內容問他好不好。"}
    if p is None:
        act.pending_confirm[(tool, key)] = {"t": now, "armed": None,
                                            "args": {k: v for k, v in args.items() if k != "confirm"}}
    S.log("confirm_needed", tool=tool, asked_with_confirm=asked, pending=p is not None)
    what = "派這個工人" if tool == "dispatch" else "停掉這個工人"
    return {"ok": False, "needs_confirm": True,
            "instruction": f"還沒{what}。先用一句話跟使用者複述（派誰、在哪個資料夾、做什麼／要停哪一個），問他好不好。"
                           "他在下一句明確說好，再用完全一樣的內容加 confirm=true 呼叫；他說不要、或沒有明確同意，就不要呼叫。"}


def _short(s: str, n: int = 80) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n] + "…"


WEEKDAYS = "一二三四五六日"


def now_info(t: float | None = None) -> dict:
    """The 主機's local date and time (the user's time zone): Gemini has no clock and guessed UTC (review)."""
    d = datetime.fromtimestamp(time.time() if t is None else t).astimezone()
    off = d.strftime("%z")
    return {"ok": True, "date": d.strftime("%Y-%m-%d"), "weekday": f"星期{WEEKDAYS[d.weekday()]}",
            "time": d.strftime("%H:%M"), "timezone": f"UTC{off[:3]}:{off[3:]}",
            "summary": f"現在是 {d.year} 年 {d.month} 月 {d.day} 日星期{WEEKDAYS[d.weekday()]} {d.strftime('%H:%M')}"
                       f"（{spoken_time(d.hour, d.minute)}）"}


def spoken_time(h: int, m: int) -> str:
    """12:03 → 中午 12 點 03 分: flash-lite read 12:03 as 「下午一點零三分」; say it the way people say it."""
    part = "凌晨" if h < 5 else "早上" if h < 9 else "上午" if h < 12 else "中午" if h < 13 else "下午" if h < 18 else "晚上"
    return f"{part} {h if h <= 12 else h - 12} 點 {m:02d} 分"


async def run_tool(session, fc, act=None) -> None:
    """Run one tool call, show what happened in the window, and give the brain the result WHEN_IDLE.
    If the Gemini connection was switched while the tool ran, the new connection does not know this call id: the
    result goes to her as a [系統通知] instead, so it is never lost."""
    args = dict(fc.args or {})
    S.log("tool_call", name=fc.name, args={k: _short(str(v), 200) for k, v in args.items()})
    try:
        if fc.name == "check_status":
            r = await _check_status(str(args.get("target") or "").strip())
        elif fc.name == "read_session":
            r = await S.workers.read_session(args.get("session"))
            await S.send({"type": "notice", "text": f"讀對話：{r['label']}（最後 {len(r['messages'])} 則）" if r.get("ok")
                        else f"讀對話：{_short(r.get('error'), 120)}"})
        elif fc.name == "connect":
            _, items = await S.work_sessions(fresh=True)  # 和 App 點列同一份名單
            r = await S.switchboard.connect_by_name(args.get("target"), items)
        elif fc.name == "hangup":
            row = S.switchboard.target
            name = switchboard_mod.row_name(row) if row is not None else None
            await S.switchboard.hangup(announce=False)  # 這句由大腦照工具結果念，避免念兩次；等編號也會取消
            if name is None:
                r = {"ok": True, "state": S.switchboard.state, "say": "現在沒有接通。",
                     "instruction": "照 say 告訴使用者現在沒有接通，不用掛斷。"}
            else:
                r = {"ok": True, "state": S.switchboard.state, "say": f"掛斷 {name} 了",
                     "instruction": "照 say 告訴使用者已經掛斷，之後的話不會再送進去。"}
        elif fc.name == "dispatch_worker":
            stop = str(args.get("action") or "open").strip().lower() == "stop"
            r = await (_stop_worker(args, act) if stop else _open_worker(args, act))
        elif fc.name == "relay":
            _, items = await S.work_sessions(fresh=True)  # 和 connect 同一份名單
            r = await S.switchboard.relay(args.get("target"), str(args.get("text") or ""), items)
        else:
            r = {"ok": False, "error": "沒有這個動作",
                 "instruction": "跟使用者說你做不到這件事，問他要交給哪個對話。"}
    except Exception as e:  # noqa: BLE001  a tool failure is reported to her, never kills the conversation
        r = {"ok": False, "error": repr(e)[:300]}
    await deliver_tool_result(session, fc, act, r)


async def _check_status(target: str) -> dict:
    """All sessions and workers; with a target only that one (one of her workers: its progress; else its row)."""
    if not target:
        r = await S.workers.status()
        if r.get("ok"):
            await S.send({"type": "notice", "text": (
                f"查狀態：開著 {r['total_live']} 個對話；在跑 {len(r['running'])}、等回答 "
                f"{len(r['waiting_for_user'])}、背景做完 {len(r['background_done'])}、沒在跑 {len(r['open_idle'])}")})
        return r
    r = await S.workers.progress(target)
    if r.get("ok"):
        await S.send({"type": "notice", "text": f"進度：{r['name']}（{r['id']}）{r['state']} {_short(r.get('detail'))}"})
        return r
    _, items = await S.work_sessions(fresh=True)
    m = directory_mod.match(target, items)
    if m.status == "hit" and m.row is not None:
        x = m.row
        return {"ok": True, "name": switchboard_mod.row_name(x), "group": x.get("group"), "detail": x.get("detail"),
                "folder": x.get("folder"), "host": x.get("host")}
    if m.candidates:
        return {"ok": False, "error": f"「{target}」有好幾個像的",
                "candidates": [switchboard_mod.row_name(x) for x in m.candidates]}
    return {"ok": False, "error": f"找不到「{target}」"}


async def _open_worker(args: dict, act) -> dict:
    task = str(args.get("task") or "").strip()
    if not args.get("worker") and not args.get("resume"):  # continuing: that worker's own kind (claude-api)
        # 11-20, the user: 「開一個 Claude 做 X」 opens the subscription Claude; the API worker only when he says so
        args["worker"] = "claude"
    r = confirm_gate(act, "dispatch", task_key(task), args)
    if r is not None:
        # what she reads back is what dispatch will really use (workers.plan): the cleaned name, the worker
        # kind, and when continuing a worker, that worker's folder
        if args.get("resume"):
            await S.workers.ensure_scanned()
        p = S.workers.plan(args.get("name"), args.get("folder"), args.get("worker"), args.get("resume"))
        if not p["ok"]:
            await S.send({"type": "notice", "text": f"派工失敗：{p.get('error')}"})
            return p
        kind = S.WORKER_WORDS.get(p["worker"], p["worker"])
        shown, where = p["name"] or "（自動取名）", str(p["cwd"])
        r.update(worker_name=shown, worker=kind, folder=where, task=_short(task, 300))
        if args.get("name") and p["name"] != args["name"]:
            r["name_note"] = "工人名字只能用英文小寫、數字與連字號，所以會用 worker_name 這個名字；複述時講這個"
        if p["worker"] == "claude":  # a new subscription conversation uses his plan's quota
            r["instruction"] = ("還沒開。先複述要開訂閱 Claude、在哪個資料夾、做什麼，最後問「確定要開嗎？」。"
                                "他在下一句明確說好，再用完全一樣的內容加 confirm=true 呼叫；他說不要、或沒有明確同意，就不要呼叫。")
        if p["resume"]:
            r["continues"] = f"接著工人「{p['resume']}」上一段對話做（在它原本的資料夾）；複述時要講"
        await S.send({"type": "notice", "text": (
            f"派工待你確認：{shown}（{kind}" + (f"，接著「{p['resume']}」做" if p["resume"] else "")
            + f"）在 {where}：{_short(task, 80)}")})
        return r
    task = str(args.get("task") or "").strip()  # the request she read back (confirm_gate)
    r = await S.workers.dispatch(task, args.get("name"), args.get("folder"), args.get("model"),
                                 args.get("effort"), "task", args.get("worker"), args.get("resume"))
    if r.get("ok") and act is not None:
        S.worker_owner[r["id"]] = act.lineage
    await S.send({"type": "notice", "text": (
        f"派工：{r['name']}（{r['id']}，"
        + "・".join(x for x in (r.get("worker"), r.get("model"), r.get("effort")) if x)
        + f"）在 {r['folder']} 開工，Orca 有它的終端機：{_short(task, 80)}") if r.get("ok")
        else f"派工失敗：{r.get('error')}"})
    return r


async def _stop_worker(args: dict, act) -> dict:
    ref = args.get("name") or args.get("worker") or None
    await S.workers.ensure_scanned()  # find_to_stop reads the last scan; it never runs the Orca CLI on this loop
    short, miss = S.workers.find_to_stop(ref)
    info = S.workers.mine.get(short) if short else None  # .get: a scan may have dropped it since the match
    if short and info is None:
        miss = {"ok": False, "error": f"小妹派的工人裡找不到「{ref}」了"}
    if miss and ref:  # one of his own conversations: refused plainly (spec story 15)
        _, items = await S.work_sessions()
        m = directory_mod.match(str(ref), items)
        if m.status == "hit" and m.row is not None and not m.row.get("mine"):
            return {"ok": False, "refused": True, "say": "這個是你自己開的，我不能停",
                    "instruction": "照 say 告訴使用者；你只能停你開的工人。"}
    r = miss or confirm_gate(act, "cancel", short, args)
    if r is not None and not miss:
        name = info["name"]
        r.update(worker_name=name, id=short, task=_short(info.get("task"), 200))
        await S.send({"type": "notice", "text": f"停止工人待你確認：{name}（{short}）"})
    elif r is None:
        r = await S.workers.cancel(short)
        await S.send({"type": "notice", "text": f"已停止：{r['name']}（{r['id']}）" if r.get("ok")
                    else f"取消失敗：{r.get('error')}"})
    return r


async def halted_tool(session, fc, act=None) -> None:
    """He told her to stop this turn: answer the call without running it."""
    S.log("tool_call", name=fc.name, args={k: _short(str(v), 200) for k, v in dict(fc.args or {}).items()}, halted=True)
    await deliver_tool_result(session, fc, act, {"ok": False, "error": "使用者叫你停，這次不查也不做。只回一句「好」，不要再說內容。"})


async def deliver_tool_result(session, fc, act, r: dict, images=()) -> None:
    S.log("tool_result", name=fc.name, ok=bool(r.get("ok")), result=_short(json.dumps(r, ensure_ascii=False), 400))
    if act is None or act.session is session:
        try:
            await session.send_tool_response(function_responses=[types.FunctionResponse(
                id=fc.id, name=fc.name, response=r, scheduling=types.FunctionResponseScheduling.WHEN_IDLE,
                parts=[types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(mime_type=m, data=d))
                       for m, d in images] or None)])
            return
        except Exception as e:  # noqa: BLE001  the connection may have closed while the tool ran
            S.log("tool_response_failed", name=fc.name, error=repr(e)[:200])
            if act is None:
                return
    S.log("tool_result_as_notice", name=fc.name)
    S.pending_notices.append((act.lineage, f"[系統通知] 剛剛換過連線，你先前呼叫的工具 {fc.name} 的結果現在才到："
                           f"{_short(json.dumps(r, ensure_ascii=False), 1500)}。請照這個結果回答使用者剛剛的問題。"))
