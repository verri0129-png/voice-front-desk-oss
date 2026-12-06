"""總機：接通後原話直送、待命交給大腦、掛斷、只能念、送話失敗。

只測外部行為：餵一句話進總機，看送出了什麼、送給誰、她念了什麼、狀態變成什麼。
"""
import asyncio
import json
import sys
import time
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import switchboard as sbmod  # noqa: E402
import textpipe  # noqa: E402

ROW = {"id": "abc12345", "no": 3, "name": "demo-workflow", "host": "session_host", "can_send": True}


def make(*, send=None, say=None, record_turn=None, now=None, label=None, caption=None, label_timeout=None,
         log=None, poll=None, choose=None, reply_caption=None, poll_s=None, idle_hangup_s=None, auto_watch=False):
    sent, said, recorded = [], [], []

    async def default_send(row, text):
        sent.append((row, text))
        return {"ok": True}

    async def default_say(text):
        said.append(text)

    async def default_record(text, pcm, t_start, t_end):
        recorded.append((text, pcm, t_start, t_end))

    sb = sbmod.Switchboard(send=send or default_send, say=say or default_say,
                           record_turn=record_turn or default_record, now=now or (lambda: 1000.0),
                           label=label, caption=caption, label_timeout=label_timeout, log=log,
                           poll=poll, choose=choose, reply_caption=reply_caption,
                           poll_s=poll_s, idle_hangup_s=idle_hangup_s, auto_watch=auto_watch)
    return sb, sent, said, recorded


@pytest.mark.asyncio
async def test_connected_sends_original_text_verbatim():
    sb, sent, said, _ = make()
    assert await sb.connect(ROW)
    texts = [f"第 {i} 句：原話一字不改，標點也留著。abc {i}" for i in range(1, 21)]
    texts += ["  前後空白也照送  ", "Mixed 中文 English 123"]
    for text in texts:
        assert await sb.handle_heard(text) is True
    assert [text for _, text in sent] == texts
    assert all(row["id"] == "abc12345" for row, _ in sent)
    assert said == []


@pytest.mark.asyncio
async def test_idle_returns_false_so_brain_answers():
    sb, sent, said, _ = make()
    assert await sb.handle_heard("這句要交給大腦") is False
    assert sent == [] and said == []
    assert sb.snapshot() == {"type": "switchboard", "state": "idle"}


@pytest.mark.asyncio
async def test_hangup_returns_idle_and_says_so():
    sb, sent, said, _ = make()
    await sb.connect(ROW)
    assert await sb.hangup() is True
    assert not sb.connected and sb.target is None
    assert sb.snapshot()["state"] == "idle"
    assert said == ["掛斷 demo-workflow 了"]
    assert await sb.handle_heard("掛斷後的話") is False
    assert sent == []


@pytest.mark.asyncio
async def test_can_send_false_is_not_connected():
    sb, sent, said, _ = make()
    row = {**ROW, "host": "rc", "can_send": False}
    assert await sb.connect(row) is False
    assert not sb.connected
    assert sent == []
    assert said == ["這個只能念，不能送"]


@pytest.mark.asyncio
async def test_closed_target_hangs_up():
    async def send(row, text):
        return {"ok": False, "closed": True, "note": "這個對話已經關了"}

    sb, _, said, _ = make(send=send)
    await sb.connect(ROW)
    assert await sb.handle_heard("這句話送不進去了") is True
    assert not sb.connected
    assert sb.snapshot()["state"] == "idle"
    assert len(said) == 1 and "已經關了" in said[0] and "掛斷" in said[0]


@pytest.mark.asyncio
async def test_send_failure_says_reason_and_stays_connected():
    async def send(row, text):
        return {"ok": False, "note": "對話主機沒回應：timed out"}

    sb, _, said, _ = make(send=send)
    await sb.connect(ROW)
    assert await sb.handle_heard("送不進去的原話") is True
    assert sb.connected
    assert said == ["送不進 demo-workflow：對話主機沒回應：timed out"]


@pytest.mark.asyncio
async def test_choice_box_is_spoken_and_not_sent():
    async def send(row, text):
        return {"ok": False, "ask": {"kind": "box", "text": "1. 甲 2. 乙"}, "note": "它跳出選擇框在等"}

    sb, _, said, _ = make(send=send)
    await sb.connect(ROW)
    assert await sb.handle_heard("幫我選第二個") is True
    assert sb.connected
    assert said == ["demo-workflow 在等你選：1. 甲 2. 乙"]


@pytest.mark.asyncio
async def test_typed_input_uses_the_same_switchboard_entry(monkeypatch):
    """server.deliver_input 的 kind=text 先問總機：接通中就原話送出，不交給大腦。"""
    import server as S

    sb, sent, said, _ = make()
    await sb.connect(ROW)
    recorded = []

    async def fake_record(role, text, turn):
        recorded.append((role, text, turn))

    monkeypatch.setattr(S, "switchboard", sb)
    monkeypatch.setattr(S, "record", fake_record)
    monkeypatch.setattr(S, "log", lambda *a, **k: None)  # 沙箱寫不了 ~/.local/state/voice-front-desk/duplex/server.log

    class Act:
        superseded = False
        inputs = asyncio.Lock()
        t_input = 0.0
        input_text = ""

    await S.deliver_input(Act(), "text", {"type": "text", "text": "打字也要原話直送"})
    assert [text for _, text in sent] == ["打字也要原話直送"]
    assert recorded == [("typed", "打字也要原話直送", None)]
    assert said == []


@pytest.mark.asyncio
async def test_voice_heard_goes_through_switchboard_before_the_brain():
    sb, sent, _, _ = make()
    await sb.connect(ROW)
    session = textpipe.TextSession(client=None, hist=[], system="", tools=[], asr=None,
                                   log=lambda *a, **k: None, notify=lambda *a, **k: None, turn={},
                                   switchboard=sb)
    await session._heard("幫我查一下天氣", time.time(), time.time(), audio=b"\x00\x00" * 100,
                         t_start=time.time())
    assert [text for _, text in sent] == ["幫我查一下天氣"]
    assert session.hist == []  # 大腦沒有收到這句
    shown = [session.out.get_nowait() for _ in range(session.out.qsize())]
    assert [m.server_content.input_transcription.text for m in shown if m.server_content.input_transcription] == ["幫我查一下天氣"]
    assert shown[-1].server_content.turn_complete  # App 看得到使用者這句、紀錄也存（沒有她的回答）


@pytest.mark.asyncio
async def test_idle_voice_heard_still_goes_to_the_brain():
    sb, sent, _, _ = make()
    session = textpipe.TextSession(client=None, hist=[], system="", tools=[], asr=None,
                                   log=lambda *a, **k: None, notify=lambda *a, **k: None, turn={},
                                   switchboard=sb)
    heard = []

    async def answer(text, t_end, t_asr):
        heard.append(text)

    session._answer_heard = answer
    await session._heard("這句交給大腦", time.time(), time.time(), t_start=time.time())
    assert heard == ["這句交給大腦"]
    assert sent == []


ROWS = [
    {"id": "m1", "no": 1, "name": "meeting-app", "folder": "/x/meeting-app", "host": "session_host", "can_send": True},
    {"id": "remote", "no": 2, "name": "meeting-app-2", "folder": "/x/meeting-app-2", "host": "session_host", "can_send": True},
    {"id": "abc12345", "no": 3, "name": "demo-workflow", "folder": "/x/demo-workflow", "host": "session_host",
     "can_send": True},
    {"id": "phone1", "no": 4, "name": "phone-only", "folder": "/x/phone-only", "host": "rc", "can_send": False},
]


@pytest.mark.asyncio
async def test_connect_by_name_hit_connects_and_returns_a_spoken_line():
    sb, sent, said, _ = make()
    r = await sb.connect_by_name("demo-workflow", ROWS)
    assert r["ok"] is True and r["state"] == sbmod.CONNECTED
    assert sb.connected and sb.target["id"] == "abc12345"
    assert r["say"] == "接到 3 demo-workflow 了"
    assert sb.snapshot() == {"type": "switchboard", "state": "connected",
                             "target": {"id": "abc12345", "no": 3, "name": "demo-workflow"}}
    assert sent == [] and said == []  # 這句由大腦照工具結果念，不是總機自己念


@pytest.mark.asyncio
async def test_two_close_names_ask_1_or_2_then_second_one_connects():
    sb, sent, said, _ = make()
    r = await sb.connect_by_name("meeting", ROWS)
    assert r["state"] == sbmod.WAITING_PICK
    assert r["say"] == "1 是 meeting-app、2 是 meeting-app-2，要哪個？"
    assert not sb.connected and sb.snapshot() == {"type": "switchboard", "state": "idle"}
    assert [x["id"] for x in sb.candidates] == ["m1", "remote"]

    assert await sb.handle_heard("第二個") is True  # 候選索引，不是通訊錄的 no
    assert sb.connected and sb.target["id"] == "remote"
    assert sb.snapshot()["target"]["id"] == "remote"
    assert said[-1] == "接到 2 meeting-app-2 了"
    assert sent == []  # 接通那一句不是送話


@pytest.mark.asyncio
async def test_waiting_pick_without_a_number_goes_back_to_idle_and_the_brain():
    sb, sent, said, _ = make()
    assert (await sb.connect_by_name("meeting", ROWS))["state"] == sbmod.WAITING_PICK
    assert await sb.handle_heard("那就先不用了") is False
    assert sb.state == sbmod.IDLE and sb.candidates == []
    assert sb.snapshot() == {"type": "switchboard", "state": "idle"}
    assert sent == [] and said == []


@pytest.mark.asyncio
async def test_connect_by_name_not_found_lists_only_sendable_rows():
    sb, sent, said, _ = make()
    r = await sb.connect_by_name("third floor", ROWS)
    assert r["ok"] is False and r["say"].startswith("找不到，可以接的有：")
    assert "demo-workflow" in r["say"] and "phone-only" not in r["say"]
    assert not sb.connected


@pytest.mark.asyncio
async def test_connect_by_name_on_a_read_only_row_says_it_cannot_send():
    sb, sent, said, _ = make()
    r = await sb.connect_by_name("phone-only", ROWS)
    assert r["ok"] is False and r["say"] == "這個只能念，不能送"
    assert not sb.connected and sb.snapshot()["state"] == "idle"
    assert sent == []
    assert said == ["這個只能念，不能送"]


@pytest.mark.asyncio
async def test_connect_and_hangup_tools_reach_the_switchboard(monkeypatch):
    """假的 function call 進 server.run_tool：connect 走總機接通，hangup 走總機回待命。"""
    import server as S

    sb, sent, said, _ = make()
    names = {d.name for d in S.TOOLS[0].function_declarations}
    assert {"connect", "hangup"} <= names
    assert names == {d.name for d in S.TEXT_TOOLS[0].function_declarations}  # Live 與本機大腦共用同一份
    monkeypatch.setattr(S, "switchboard", sb)
    monkeypatch.setattr(S, "log", lambda *a, **k: None)  # 沙箱寫不了 server.log

    async def fake_work_sessions(fresh=False):
        return True, ROWS

    monkeypatch.setattr(S, "work_sessions", fake_work_sessions)

    class FakeSession:
        def __init__(self):
            self.sent = []

        async def send_tool_response(self, **kw):
            self.sent.append(kw)

    session = FakeSession()
    await S.run_tool(session, S.types.FunctionCall(id="c1", name="connect", args={"target": "demo-workflow"}))
    assert sb.connected and sb.target["id"] == "abc12345"
    r = session.sent[-1]["function_responses"][0].response
    assert r["say"] == "接到 3 demo-workflow 了"

    await S.run_tool(session, S.types.FunctionCall(id="c2", name="hangup", args={}))
    assert not sb.connected and sb.snapshot() == {"type": "switchboard", "state": "idle"}
    r = session.sent[-1]["function_responses"][0].response
    assert r["say"] == "掛斷 demo-workflow 了"
    assert said == []  # 工具結果由大腦念；總機不重複念
    assert sent == []


@pytest.mark.asyncio
async def test_recording_only_when_enabled_and_saves_wav_and_json(tmp_path):
    sb, sent, _, recorded = make()
    await sb.connect(ROW)
    await sb.handle_heard("沒有同意就不存", audio=b"\x00\x00" * 10)
    assert recorded == []
    sb.record_turns = True
    await sb.handle_heard("同意後存整句", audio=b"\x00\x00" * 10, t_start=100.0, t_end=101.0)
    assert recorded and recorded[-1][0] == "同意後存整句"

    wav = sbmod.save_turn_audio(tmp_path, "存成檔案", b"\x00\x00" * 16000, t_start=100.0, t_end=101.0)
    assert wav.exists() and wav.parent.name == time.strftime("%Y-%m-%d", time.localtime(101.0))
    with wave.open(str(wav), "rb") as w:
        assert w.getnchannels() == 1 and w.getframerate() == 16000 and w.getnframes() == 16000
    meta = json.loads(wav.with_suffix(".json").read_text())
    assert meta["text"] == "存成檔案" and meta["duration_s"] == 1.0 and meta["sample_rate"] == 16000


@pytest.mark.asyncio
async def test_close_names_with_only_one_sendable_connect_it_without_asking():
    sb, _, said, _ = make()
    rows = [{**ROWS[0]}, {**ROWS[1], "host": "rc", "can_send": False}]
    r = await sb.connect_by_name("meeting", rows)
    assert sb.connected and sb.target["id"] == "m1"
    assert r["say"] == "接到 1 meeting-app 了" and said == []


# ---- 四選一標籤 -------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_label_send_still_sends_original_text_verbatim():
    async def label(text, name):
        return "send"

    sb, sent, said, _ = make(label=label)
    await sb.connect(ROW)
    text = "  第 1 句：原話一字不改，標點也留著。abc  "
    assert await sb.handle_heard(text) is True
    assert [t for _, t in sent] == [text]
    assert said == []


@pytest.mark.asyncio
async def test_label_hangup_says_so_returns_idle_and_does_not_send():
    async def label(text, name):
        return "hangup"

    sb, sent, said, _ = make(label=label)
    await sb.connect(ROW)
    assert await sb.handle_heard("這個可以結束了") is True
    assert sent == []
    assert not sb.connected and sb.target is None
    assert sb.snapshot() == {"type": "switchboard", "state": "idle"}
    assert said == ["掛斷 demo-workflow 了"]


@pytest.mark.asyncio
async def test_label_ask_returns_false_and_leaves_one_time_note():
    async def label(text, name):
        return "ask"

    sb, sent, said, _ = make(label=label)
    await sb.connect(ROW)
    assert await sb.handle_heard("讓我問你一件事") is False
    assert sent == [] and said == []
    assert sb.connected
    note = sb.take_note()
    assert note is not None and "demo-workflow" in note and "沒送進去" in note
    assert sb.take_note() is None


@pytest.mark.asyncio
async def test_label_aside_is_not_sent_or_spoken_but_caption_is_shown():
    captions = []

    async def caption(text):
        captions.append(text)

    async def label(text, name):
        return "aside"

    sb, sent, said, _ = make(label=label, caption=caption)
    await sb.connect(ROW)
    assert await sb.handle_heard("你有沒有大便") is True
    assert sent == [] and said == []
    assert captions == ["沒送（判斷是旁人）"]


@pytest.mark.asyncio
async def test_label_exception_falls_back_to_send_and_logs_error():
    events = []

    async def label(text, name):
        raise RuntimeError("label server exploded")

    sb, sent, said, _ = make(label=label, log=lambda event, **kw: events.append((event, kw)))
    await sb.connect(ROW)
    text = "標籤壞掉也不能吞掉這句"
    assert await sb.handle_heard(text) is True
    assert [t for _, t in sent] == [text]
    assert said == []
    logged = [kw for event, kw in events if event == "switchboard_label"]
    assert logged and logged[-1]["label"] == "send" and logged[-1]["reason"] == "error"


@pytest.mark.asyncio
async def test_label_none_falls_back_to_send():
    async def label(text, name):
        return None

    sb, sent, said, _ = make(label=label)
    await sb.connect(ROW)
    text = "模型沒給標籤就照送"
    assert await sb.handle_heard(text) is True
    assert [t for _, t in sent] == [text]
    assert said == []


@pytest.mark.asyncio
async def test_slow_label_times_out_and_still_sends():
    events = []

    async def label(text, name):
        await asyncio.sleep(1.0)
        return "hangup"

    sb, sent, said, _ = make(label=label, label_timeout=0.05,
                             log=lambda event, **kw: events.append((event, kw)))
    await sb.connect(ROW)
    text = "標籤很慢也不能吞掉這句"
    t0 = time.monotonic()
    assert await sb.handle_heard(text) is True
    assert time.monotonic() - t0 < 0.5
    assert [t for _, t in sent] == [text]
    assert said == []
    logged = [kw for event, kw in events if event == "switchboard_label"]
    assert logged and logged[-1]["label"] == "send" and logged[-1]["reason"] == "timeout"


@pytest.mark.asyncio
async def test_waiting_pick_never_calls_label():
    calls = []

    async def label(text, name):
        calls.append((text, name))
        return "aside"

    sb, sent, said, _ = make(label=label)
    assert (await sb.connect_by_name("meeting", ROWS))["state"] == sbmod.WAITING_PICK
    assert calls == []
    assert await sb.handle_heard("第二個") is True
    assert calls == []
    assert sb.connected and sent == [] and said == ["接到 2 meeting-app-2 了"]


@pytest.mark.asyncio
async def test_label_log_records_label_ms_raw_and_reason():
    events = []

    async def label(text, name):
        return sbmod.LabelResult(label="aside", ms=12.5, raw="4 = 旁人，因為是對小孩說的", reason=None)

    sb, _, _, _ = make(label=label, log=lambda event, **kw: events.append((event, kw)))
    await sb.connect(ROW)
    assert await sb.handle_heard("去寫功課") is True
    logged = [kw for event, kw in events if event == "switchboard_label"]
    assert logged and logged[-1]["label"] == "aside"
    assert logged[-1]["ms"] == 12.5
    assert logged[-1]["raw"].startswith("4 = 旁人") and len(logged[-1]["raw"]) <= 20
    assert logged[-1]["reason"] is None
    assert [kw for event, kw in events if event == "switchboard_aside"]


@pytest.mark.asyncio
async def test_ask_note_is_prepended_before_voice_goes_to_the_brain():
    async def label(text, name):
        return "ask"

    sb, sent, _, _ = make(label=label)
    await sb.connect(ROW)
    session = textpipe.TextSession(client=None, hist=[], system="", tools=[], asr=None,
                                   log=lambda *a, **k: None, notify=lambda *a, **k: None, turn={},
                                   switchboard=sb)
    heard = []

    async def answer(text, t_end, t_asr):
        heard.append(text)

    session._answer_heard = answer
    await session._heard("讓我問你一件事", time.time(), time.time(), t_start=time.time())
    assert sent == []
    assert heard == ["（目前接通 demo-workflow，這句是問你的，沒送進去）讓我問你一件事"]
    assert sb.take_note() is None


@pytest.mark.asyncio
async def test_ask_note_is_prepended_for_typed_input(monkeypatch):
    import server as S

    async def label(text, name):
        return "ask"

    sb, sent, _, _ = make(label=label)
    await sb.connect(ROW)
    typed_texts = []

    async def fake_typed(session, turn, text):
        typed_texts.append(text)

    monkeypatch.setattr(S, "switchboard", sb)
    monkeypatch.setattr(S, "typed", fake_typed)
    monkeypatch.setattr(S, "log", lambda *a, **k: None)

    class Act:
        superseded = False
        inputs = asyncio.Lock()
        t_input = 0.0
        input_text = ""
        turn = {}

        async def current(self):
            return object()

    await S.deliver_input(Act(), "text", {"type": "text", "text": "讓我問你一件事"})
    assert sent == []
    assert typed_texts == ["（目前接通 demo-workflow，這句是問你的，沒送進去）讓我問你一件事"]
    assert sb.take_note() is None


@pytest.mark.asyncio
async def test_label_none_keeps_the_fallback_reason_from_the_injected_result():
    events = []

    async def label(text, name):
        return sbmod.LabelResult(label=None, ms=3.0, raw="", reason="busy")

    sb, sent, _, _ = make(label=label, log=lambda event, **kw: events.append((event, kw)))
    await sb.connect(ROW)
    text = "大腦忙就照送"
    assert await sb.handle_heard(text) is True
    assert [t for _, t in sent] == [text]
    logged = [kw for event, kw in events if event == "switchboard_label"]
    assert logged and logged[-1]["label"] == "send" and logged[-1]["reason"] == "busy"


# ---- 回話監看、選擇框、自動掛斷 -----------------------------------------------------------------------

def watch(*, last=(1, "舊回覆"), status="idle", box="", gone=False, gone_reason=None, error=None):
    """一個可改內容的假 poll：回傳總機監看要的同一份資料。"""
    state = {"last": last, "status": status, "box": box, "gone": gone,
             "gone_reason": gone_reason, "error": error}

    async def poll(row):
        if state["error"]:
            return {"error": state["error"]}
        if state["gone"]:
            return {"gone": True, "gone_reason": state["gone_reason"], "status": "closed", "box": ""}
        return {"status": state["status"], "box": state["box"], "last_reply": state["last"], "gone": False}

    return state, poll


@pytest.mark.asyncio
async def test_long_reply_reads_only_the_first_four_sentences_and_keeps_the_full_text_in_caption():
    said, captions = [], []

    async def say(text):
        said.append(text)

    async def reply_caption(text):
        captions.append(text)

    state, poll = watch()
    sb, _, _, _ = make(say=say, reply_caption=reply_caption, poll=poll)
    await sb.connect(ROW)
    full = "第一句。第二句！第三句？第四句；第五句\n第六句…第七句"
    state["last"] = (2, full)
    await sb.tick()
    assert said == ["第一句。第二句！第三句？第四句；其餘在畫面上"]
    assert captions == [full]


@pytest.mark.asyncio
async def test_short_reply_is_read_in_full_and_also_goes_to_the_caption():
    said, captions = [], []

    async def say(text):
        said.append(text)

    async def reply_caption(text):
        captions.append(text)

    state, poll = watch()
    sb, _, _, _ = make(say=say, reply_caption=reply_caption, poll=poll)
    await sb.connect(ROW)
    full = "只有兩句。第二句。"
    state["last"] = (2, full)
    await sb.tick()
    assert said == [full]
    assert captions == [full]


@pytest.mark.asyncio
async def test_the_reply_that_was_already_there_when_connecting_is_not_read_again():
    said = []

    async def say(text):
        said.append(text)

    state, poll = watch(last=(7, "接通前就有的舊回覆"))
    sb, _, _, _ = make(say=say, poll=poll)
    await sb.connect(ROW)
    await sb.tick()
    assert said == []
    state["last"] = (8, "接通後的新回覆")
    await sb.tick()
    assert said == ["接通後的新回覆"]


@pytest.mark.asyncio
async def test_a_new_reply_is_not_read_while_the_host_still_says_working():
    said = []

    async def say(text):
        said.append(text)

    state, poll = watch()
    sb, _, _, _ = make(say=say, poll=poll)
    await sb.connect(ROW)
    state.update(status="busy", last=(2, "中間過程"))
    await sb.tick()
    assert said == []
    state.update(status="idle", last=(2, "做完的回覆"))
    await sb.tick()
    assert said == ["做完的回覆"]


@pytest.mark.asyncio
@pytest.mark.parametrize("said_number", ["2", "第二個"])
async def test_choice_box_is_read_and_a_spoken_number_goes_to_choose_without_sending_or_labelling(said_number):
    said, chosen, labels = [], [], []

    async def say(text):
        said.append(text)

    async def choose(row, n):
        chosen.append((row["id"], n))
        return {"ok": True, "closed": True}

    async def label(text, name):
        labels.append((text, name))
        return "send"

    state, poll = watch(status="waiting", box="要吃哪個？\n1. 蘋果\n2. 香蕉")
    sb, sent, _, _ = make(say=say, poll=poll, choose=choose, label=label)
    await sb.connect(ROW)
    await sb.tick()
    assert said == ["demo-workflow 在等你選：要吃哪個？\n1. 蘋果\n2. 香蕉"]
    assert sb.box_pending is True

    assert await sb.handle_heard(said_number) is True
    assert chosen == [("abc12345", 2)]
    assert said[-1] == "選了第 2 個"
    assert sb.box_pending is False
    assert sent == [] and labels == []


ORCA_ROW = {"id": "cccccccc", "no": 5, "name": "寫筆記的 Claude", "host": "orca", "can_send": True}


@pytest.mark.asyncio
async def test_an_orca_row_is_watched_too_its_replies_read_and_its_box_takes_the_digit():
    """counter-orca 03: 接通 Orca 的 Claude 後，回覆照念、選擇框照念、數字走 choose（以前只監看主機列）。"""
    said, chosen = [], []

    async def say(text):
        said.append(text)

    async def choose(row, n):
        chosen.append((row["id"], n))
        return {"ok": True, "closed": True}

    state, poll = watch(last=(7, "接通前的回覆"))
    sb, sent, _, _ = make(say=say, poll=poll, choose=choose)
    await sb.connect(ORCA_ROW)
    await sb.tick()
    assert said == []  # what was there when connecting is not read again
    state["last"] = (8, "加好一段了")
    await sb.tick()
    assert said == ["加好一段了"]
    state.update(status="waiting", box="要用哪個分支？（選項：main／dev）")
    await sb.tick()
    assert said[-1] == "寫筆記的 Claude 在等你選：要用哪個分支？（選項：main／dev）"
    assert await sb.handle_heard("2") is True
    assert chosen == [("cccccccc", 2)] and sent == []


@pytest.mark.asyncio
async def test_a_number_that_is_not_one_to_nine_still_goes_through_the_label_flow():
    chosen, labels = [], []

    async def choose(row, n):
        chosen.append(n)
        return {"ok": True, "closed": True}

    async def label(text, name):
        labels.append(text)
        return "send"

    state, poll = watch(status="waiting", box="1. 甲\n2. 乙")
    sb, sent, _, _ = make(poll=poll, choose=choose, label=label)
    await sb.connect(ROW)
    await sb.tick()
    assert await sb.handle_heard("十一") is True
    assert chosen == [] and labels == ["十一"]
    assert [text for _, text in sent] == ["十一"]


@pytest.mark.asyncio
async def test_a_choice_box_reported_by_a_failed_send_also_takes_the_next_number():
    chosen = []

    async def send(row, text):
        return {"ok": False, "ask": {"kind": "box", "text": "1. 甲\n2. 乙"}, "note": "它在等選擇框"}

    async def choose(row, n):
        chosen.append(n)
        return {"ok": True, "closed": True}

    sb, _, said, _ = make(send=send, choose=choose)
    await sb.connect(ROW)
    assert await sb.handle_heard("先送這句") is True
    assert said == ["demo-workflow 在等你選：1. 甲\n2. 乙"] and sb.box_pending is True
    assert await sb.handle_heard("2") is True
    assert chosen == [2] and said[-1] == "選了第 2 個" and sb.box_pending is False


@pytest.mark.asyncio
async def test_five_minutes_without_speech_hangs_up_and_says_why():
    clock = [1000.0]
    state, poll = watch(last=None)
    sb, _, said, _ = make(now=lambda: clock[0], poll=poll, idle_hangup_s=300)
    await sb.connect(ROW)
    clock[0] = 1299.0
    assert await sb.tick() is False and sb.connected
    clock[0] = 1300.0
    assert await sb.tick() is True
    assert not sb.connected and sb.snapshot() == {"type": "switchboard", "state": "idle"}
    assert said == ["5 分鐘沒講話，掛斷 demo-workflow 了"]


@pytest.mark.asyncio
async def test_deactivation_hangs_up_and_says_stopped(monkeypatch):
    import server as S

    sb, _, said, _ = make()
    await sb.connect(ROW)
    monkeypatch.setattr(S, "switchboard", sb)
    monkeypatch.setattr(S, "RESUME_WINDOW_S", 0)
    monkeypatch.setattr(S, "log", lambda *a, **k: None)
    monkeypatch.setitem(S.state, "ws", None)
    monkeypatch.setattr(S, "LIFE", {"timer": None, "on": True, "mu": asyncio.Lock()})

    class Mouth:
        async def stop(self):
            pass

    monkeypatch.setattr(S, "tts", Mouth())
    monkeypatch.setattr(S, "local_brain", lambda *a, **k: {"brain": None})
    await S._deactivate()
    assert not sb.connected and sb.snapshot() == {"type": "switchboard", "state": "idle"}
    assert said == ["停用了，掛斷 demo-workflow 了"]


@pytest.mark.asyncio
async def test_host_closed_hangs_up_and_says_so():
    state, poll = watch(gone=True, gone_reason="closed")
    sb, _, said, _ = make(poll=poll)
    await sb.connect(ROW)
    assert await sb.tick() is True
    assert not sb.connected
    assert said == ["demo-workflow 已經關了，掛斷了"]


@pytest.mark.asyncio
async def test_archived_target_hangs_up_and_says_closed():
    state, poll = watch(gone=True, gone_reason="archived")
    sb, _, said, _ = make(poll=poll)
    await sb.connect(ROW)
    assert await sb.tick() is True
    assert not sb.connected
    assert said == ["demo-workflow 已經關了，掛斷了"]


@pytest.mark.asyncio
async def test_a_target_that_left_the_directory_hangs_up_with_its_own_line():
    state, poll = watch(gone=True, gone_reason="not_in_directory")
    sb, _, said, _ = make(poll=poll)
    await sb.connect(ROW)
    assert await sb.tick() is True
    assert not sb.connected
    assert said == ["demo-workflow 不在名單上了，掛斷了"]


@pytest.mark.asyncio
async def test_a_transcript_read_failure_is_said_only_once_per_connection():
    state, poll = watch(error="讀不到檔案")
    sb, _, said, _ = make(poll=poll)
    await sb.connect(ROW)
    assert await sb.tick() is True
    assert said == ["讀不到 demo-workflow 的回覆"]
    assert await sb.tick() is True
    assert said == ["讀不到 demo-workflow 的回覆"]
    assert sb.connected


@pytest.mark.asyncio
async def test_a_orca_session_is_not_read_aloud():
    """回覆監看只做 session_host：Orca 列有 poll 也不唸回覆。"""
    state, poll = watch(last=(2, "Orca 的回覆"))
    sb, _, said, _ = make(poll=poll)
    await sb.connect({**ROW, "host": "orca"})
    assert await sb.tick() is False
    assert said == [] and sb.connected


@pytest.mark.asyncio
async def test_the_idle_clock_also_runs_for_a_orca_session():
    """回覆監看只做 session_host，但 5 分鐘沒講話的計時對 Orca 列也要跑。"""
    clock = [1000.0]
    sb, _, said, _ = make(now=lambda: clock[0], idle_hangup_s=300, auto_watch=True)
    await sb.connect({**ROW, "host": "orca"})
    assert sb._watch_task is not None
    clock[0] = 1300.0
    assert await sb.tick() is True
    assert not sb.connected and sb._watch_task is None
    assert said == ["5 分鐘沒講話，掛斷 demo-workflow 了"]


@pytest.mark.asyncio
async def test_hangup_returns_to_idle_even_when_speaking_the_reason_fails():
    async def say(text):
        raise RuntimeError("TTS 已經關了")

    sb, _, _, _ = make(say=say)
    await sb.connect(ROW)
    assert await sb.hangup(reason="停用了，掛斷 demo-workflow 了") is True
    assert not sb.connected and sb.snapshot() == {"type": "switchboard", "state": "idle"}


@pytest.mark.asyncio
async def test_poll_ignores_a_directory_missing_one_side(monkeypatch):
    """真機：claude-sessions 一時讀不到（'claude' 找不到），名單只剩 Orca 那邊，接通中的對話被當成消失而掛斷。
    名單不完整時不判斷「不在名單上」；完整名單沒有它才算。"""
    import server as S

    row = {**ROW, "host": "session_host"}

    async def fake_poll(r):
        return {"status": "idle", "box": "", "last_reply": None, "gone": False}

    monkeypatch.setattr(S, "workers", type("W", (), {"poll_connect": staticmethod(fake_poll)})())

    async def fake_work_sessions(fresh=False):
        return True, []

    monkeypatch.setattr(S, "work_sessions", fake_work_sessions)
    monkeypatch.setitem(S._work_sessions, "full", False)
    assert not (await S._switchboard_poll(row)).get("gone")
    monkeypatch.setitem(S._work_sessions, "full", True)
    assert (await S._switchboard_poll(row))["gone_reason"] == "not_in_directory"


@pytest.mark.asyncio
async def test_a_bare_number_while_connected_is_sent_without_asking_the_label():
    """沒有選擇框時單獨講「2」，標籤模型照抄成代號 2＝掛斷。純編號說法直接送，不叫標籤。"""
    asked = []

    async def label(text, name):
        asked.append(text)
        return "hangup"

    sb, sent, said, _ = make(label=label)
    await sb.connect(ROW)
    assert await sb.handle_heard("2") is True
    assert sb.connected and asked == [] and sent[-1][1] == "2"


@pytest.mark.asyncio
async def test_connecting_waits_for_a_fresh_directory_instead_of_the_stale_one(monkeypatch):
    """剛關掉的對話還留在舊名單，「接 t05-test」接到它、兩秒後又「已經關了」掛斷。
    名單過期時，接通要等新名單；App 畫面用的照舊先回舊的。"""
    import server as S

    closed = {"id": "dead0001", "name": "t05-test", "folder": "/tmp/t05-test", "host": "session_host"}
    live = {"id": "live0002", "name": "t05-test", "folder": "/tmp/t05-test", "host": "session_host"}

    async def fake_refresh():
        await asyncio.sleep(0.05)
        S._work_sessions.update(t=time.time(), ok=True, full=True, items=[live])

    monkeypatch.setattr(S, "_refresh_work_sessions", fake_refresh)
    monkeypatch.setattr(S, "_work_sessions",
                        {"t": time.time() - 600, "ok": True, "full": True, "items": [closed], "task": None})
    assert (await S.work_sessions())[1] == [closed]  # 畫面：先回舊的
    await S._work_sessions["task"]
    S._work_sessions.update(t=time.time() - 600, items=[closed], task=None)
    assert (await S.work_sessions(fresh=True))[1] == [live]  # 接通：等新的


def test_spoken_name_is_the_folder_not_the_sidebar_title():
    """接通、掛斷念側邊欄標題（機器·資料夾·第一句話）或主機內部名，又長又聽不懂。
    念資料夾名；App 收到的 target 仍帶完整標題。"""
    row = {"id": "bbbb2222", "no": 2, "name": "Mac·t05-test·請用七句話介紹台北，每句用句號結尾，不要…",
           "folder": "/private/tmp/t05-test", "host": "session_host"}
    assert sbmod.row_name(row) == "t05-test"
    assert sbmod.target_snapshot(row)["name"] == row["name"]
    assert sbmod.row_name({"id": "x", "name": "orca 終端機"}) == "orca 終端機"  # 沒資料夾才用名字
    wt = {"id": "y", "name": "bridge-cse_01EXAMPLE0000000000000s7",
          "folder": "~/projects/meeting-app/.claude/worktrees/bridge-cse_01EXAMPLE0000000000000s7"}
    assert sbmod.row_name(wt) == "meeting-app"  # remote-control 自動取的 worktree 名念專案名
    assert sbmod.row_name({"id": "z", "folder": "/x/orca/.claude/worktrees/demo-workflow"}) == "demo-workflow"


def test_spoken_hangup_matches_only_a_whole_sentence_about_hanging_up():
    for ok in ("掛斷", "掛斷。", "請掛斷", "好，結束通話", "小妹掛電話吧", "結束通話！"):  # 結束通話 = what s2twp makes of 挂断
        assert sbmod.spoken_hangup(ok), ok
    for no in ("", "幫我看一下掛斷電話的那個函式", "不要掛斷", "結束通話功能壞了", "繼續"):
        assert not sbmod.spoken_hangup(no), no
