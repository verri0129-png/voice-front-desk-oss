"""傳話：使用者說「問 X ……」，原話送進主機養的對話 X，等回覆，總機自己念前 4 句。

只測外部行為：一句話進總機（handle_heard）、大腦的 relay 呼叫進 server.run_tool，看送出了什麼、送給誰、念了什麼。
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import switchboard as sbmod  # noqa: E402

WF = {"id": "abc12345", "no": 3, "name": "demo-workflow", "host": "session_host", "can_send": True}
MEMOIR = {"id": "def67890", "no": 4, "name": "sample-memo", "host": "session_host", "can_send": True}
PHONE = {"id": "rc000001", "no": 5, "name": "phone-chat", "host": "rc", "can_send": False}
ORCA_A = {"id": "aaa00001", "no": 6, "name": "demo-alpha", "host": "session_host", "can_send": True}
ORCA_B = {"id": "bbb00002", "no": 7, "name": "demo-beta", "host": "session_host", "can_send": True}
ROWS = [WF, MEMOIR, PHONE]


class Host:
    """假主機：記下送進來的話；`answer` 設好時，送話後第 `after` 次讀取才出現新回覆。"""

    def __init__(self, answer="好，我看一下。", after=1, status_while_working="working"):
        self.sent, self.answer, self.after = [], answer, after
        self.status_while_working = status_while_working
        self.index, self.text, self.reads_since_send, self.error = 1, "舊回覆", None, None

    async def send(self, row, text):
        self.sent.append((row["name"], text))
        self.reads_since_send = 0
        return {"ok": True}

    async def poll(self, row):
        if self.error:
            return {"error": self.error}
        if self.reads_since_send is not None:
            self.reads_since_send += 1
            if self.answer is not None and self.reads_since_send > self.after:
                self.index, self.text, self.reads_since_send = self.index + 1, self.answer, None
            elif self.reads_since_send > 0:
                return {"status": self.status_while_working, "box": "", "last_reply": (self.index, self.text)}
        return {"status": "idle", "box": "", "last_reply": (self.index, self.text)}


def make(host=None, rows=ROWS, idle=None, relay_wait_s=1.0):
    host = host or Host()
    said, captions = [], []

    async def say(text):
        said.append(text)

    async def caption(text):
        captions.append(text)

    async def get_rows():
        return rows

    sb = sbmod.Switchboard(send=host.send, say=say, poll=host.poll, reply_caption=caption, rows=get_rows,
                           idle=idle, poll_s=0.01, relay_wait_s=relay_wait_s, now=lambda: 1000.0)
    return sb, host, said, captions


class FakeSession:
    def __init__(self):
        self.sent = []

    async def send_tool_response(self, **kw):
        self.sent.append(kw)


async def relay_call(monkeypatch, sb, target, text):
    """大腦呼叫 relay：走 server.run_tool，跟其他工具同一個入口。回大腦拿到的結果。"""
    import server as S

    monkeypatch.setattr(S, "switchboard", sb)
    monkeypatch.setattr(S, "log", lambda *a, **k: None)

    async def fake_work_sessions(fresh=False):
        return True, ROWS + [ORCA_A, ORCA_B]

    monkeypatch.setattr(S, "work_sessions", fake_work_sessions)
    session = FakeSession()
    await S.run_tool(session, S.types.FunctionCall(id="r1", name="relay", args={"target": target, "text": text}))
    return session.sent[-1]["function_responses"][0].response


@pytest.mark.asyncio
async def test_relay_is_one_of_the_tools_for_every_brain():
    import server as S

    assert "relay" in {d.name for d in S.TOOLS[0].function_declarations}
    assert "relay" in {d.name for d in S.TEXT_TOOLS[0].function_declarations}


@pytest.mark.asyncio
async def test_named_relay_sends_the_users_words_and_reads_the_reply_itself(monkeypatch):
    sb, host, said, captions = make(Host(answer="第一句。第二句。第三句。第四句。第五句。"))
    assert await sb.handle_heard("問 demo-workflow 這個 bug 怎麼修") is False  # 待命：交給大腦
    r = await relay_call(monkeypatch, sb, "demo-workflow", "這個 bug 怎麼修")
    assert host.sent == [("demo-workflow", "這個 bug 怎麼修")]
    assert said == ["第一句。第二句。第三句。第四句。其餘在畫面上"]
    assert captions == ["第一句。第二句。第三句。第四句。第五句。"]
    assert r["spoken"] is True and "不要重述" in r["instruction"]


@pytest.mark.asyncio
async def test_relay_never_sends_the_brains_rewording(monkeypatch):
    sb, host, _, _ = make()
    await sb.handle_heard("問 demo-workflow 那個登入錯誤是怎麼回事")
    await relay_call(monkeypatch, sb, "demo-workflow", "請說明登入錯誤的原因")  # 大腦改寫了
    assert host.sent == [("demo-workflow", "問 demo-workflow 那個登入錯誤是怎麼回事")]


@pytest.mark.asyncio
async def test_no_target_asks_who_then_a_name_sends_the_remembered_words(monkeypatch):
    sb, host, said, _ = make(Host(answer="現在是晚上十點。"))
    await sb.handle_heard("現在幾點")
    r = await relay_call(monkeypatch, sb, "", "現在幾點")
    assert said == ["要問哪個對話？"] and host.sent == []
    assert r["spoken"] is True
    assert await sb.handle_heard("demo-workflow") is True
    for _ in range(100):
        if said[-1] != "要問哪個對話？":
            break
        await asyncio.sleep(0.01)
    assert host.sent == [("demo-workflow", "現在幾點")]
    assert said[-1] == "現在是晚上十點。"


@pytest.mark.asyncio
async def test_a_next_sentence_that_is_not_a_name_drops_the_remembered_words(monkeypatch):
    sb, host, said, _ = make()
    await sb.handle_heard("現在幾點")
    await relay_call(monkeypatch, sb, "", "現在幾點")
    assert await sb.handle_heard("算了今天天氣好嗎") is False  # 照常交給大腦
    assert await sb.handle_heard("demo-workflow") is False  # 原話已丟掉，名字不會再送
    await asyncio.sleep(0.05)
    assert host.sent == []


@pytest.mark.asyncio
async def test_an_unknown_name_asks_again_and_remembers_the_words(monkeypatch):
    sb, host, said, _ = make(Host(answer="收到。"))
    await sb.handle_heard("問 nothing-here 進度如何")
    await relay_call(monkeypatch, sb, "nothing-here", "進度如何")
    assert said == ["找不到 nothing-here，要問哪個對話？"] and host.sent == []
    assert await sb.handle_heard("sample-memo") is True
    for _ in range(100):
        if host.sent:
            break
        await asyncio.sleep(0.01)
    assert host.sent == [("sample-memo", "進度如何")]


@pytest.mark.asyncio
async def test_two_close_names_ask_1_or_2_and_the_number_sends_the_words(monkeypatch):
    sb, host, said, _ = make(Host(answer="beta 這邊好了。"), rows=ROWS + [ORCA_A, ORCA_B])
    await sb.handle_heard("問 demo 部署好了沒")
    await relay_call(monkeypatch, sb, "demo-", "部署好了沒")
    assert said == ["1 是 demo-workflow、2 是 demo-alpha、3 是 demo-beta，要哪個？"]
    assert host.sent == []
    assert await sb.handle_heard("3") is True
    for _ in range(100):
        if len(said) > 1:
            break
        await asyncio.sleep(0.01)
    assert host.sent == [("demo-beta", "部署好了沒")]
    assert said[-1] == "beta 這邊好了。"


@pytest.mark.asyncio
async def test_a_read_only_session_is_refused(monkeypatch):
    sb, host, said, _ = make()
    await sb.handle_heard("問 phone-chat 你在嗎")
    r = await relay_call(monkeypatch, sb, "phone-chat", "你在嗎")
    assert said == ["這個只能念，不能送"] and host.sent == []
    assert r["ok"] is False


@pytest.mark.asyncio
async def test_a_failed_send_says_why_and_is_not_retried(monkeypatch):
    host = Host()

    async def broken_send(row, text):
        host.sent.append((row["name"], text))
        return {"ok": False, "note": "主機沒回應"}

    host.send = broken_send
    sb, _, said, _ = make(host)
    await sb.handle_heard("問 demo-workflow 好了嗎")
    r = await relay_call(monkeypatch, sb, "demo-workflow", "好了嗎")
    assert len(host.sent) == 1
    assert said == ["送不進 demo-workflow：主機沒回應"]
    assert r["ok"] is False


@pytest.mark.asyncio
async def test_a_slow_reply_says_still_thinking_then_reads_it_only_when_the_user_is_quiet(monkeypatch):
    quiet = {"v": False}
    host = Host(answer="慢慢想好了。", after=8)  # 總機最快 0.05 秒讀一次：約 0.4 秒後才到
    sb, _, said, captions = make(host, idle=lambda: quiet["v"], relay_wait_s=0.1)
    await sb.handle_heard("問 demo-workflow 這要怎麼設計")
    r = await relay_call(monkeypatch, sb, "demo-workflow", "這要怎麼設計")
    assert said == ["還在想，好了告訴你"]
    assert r["spoken"] is True
    await asyncio.sleep(0.6)  # 回覆已經到了，但使用者在講話
    assert said == ["還在想，好了告訴你"]
    quiet["v"] = True
    for _ in range(100):
        if len(said) > 1:
            break
        await asyncio.sleep(0.01)
    assert said == ["還在想，好了告訴你", "慢慢想好了。"]
    assert captions == ["慢慢想好了。"]


@pytest.mark.asyncio
async def test_a_reply_that_cannot_be_read_says_to_look_at_the_app(monkeypatch):
    host = Host(answer=None)

    async def send_then_break(row, text):
        host.sent.append((row["name"], text))
        host.error = "紀錄讀不到"
        return {"ok": True}

    host.send = send_then_break
    sb, _, said, _ = make(host)
    await sb.handle_heard("問 demo-workflow 好了嗎")
    await relay_call(monkeypatch, sb, "demo-workflow", "好了嗎")
    assert said == ["demo-workflow 回了，但我讀不到，請看 App"]


@pytest.mark.asyncio
async def test_an_abandoned_relay_pick_does_not_hijack_a_later_connect_pick(monkeypatch):
    rows = ROWS + [ORCA_A, ORCA_B]
    sb, host, said, _ = make(rows=rows)
    await sb.handle_heard("問 demo 部署好了沒")
    await relay_call(monkeypatch, sb, "demo-", "部署好了沒")
    await sb.hangup()  # 不選了
    await sb.connect_by_name("demo-", rows)  # 之後改成要接通
    assert await sb.handle_heard("2") is True
    await asyncio.sleep(0.05)
    assert sb.connected and sb.target["name"] == "demo-alpha"
    assert host.sent == []


@pytest.mark.asyncio
async def test_while_connected_a_relay_without_a_clear_name_does_not_wait_for_the_next_sentence(monkeypatch):
    sb, host, said, _ = make()
    await sb.connect(MEMOIR)
    r = await relay_call(monkeypatch, sb, "", "現在幾點")
    assert said == ["要問哪個對話？請連名字一起再講一次"]
    assert await sb.handle_heard("demo-workflow") is True  # 接通中：照常直送進 sample-memo
    assert host.sent == [("sample-memo", "demo-workflow")]
    assert r["spoken"] is True


@pytest.mark.asyncio
async def test_when_the_transcript_cannot_be_read_before_sending_the_old_reply_is_not_read_as_the_answer(monkeypatch):
    host = Host(answer=None)
    host.error = "暫時讀不到"
    real_send = host.send

    async def send_and_recover(row, text):
        host.error = None
        return await real_send(row, text)

    host.send = send_and_recover
    sb, _, said, _ = make(host)
    await sb.handle_heard("問 demo-workflow 好了嗎")
    await relay_call(monkeypatch, sb, "demo-workflow", "好了嗎")
    assert host.sent == [("demo-workflow", "好了嗎")]
    assert said == ["送進 demo-workflow 了，但我讀不到它的紀錄，請看 App"]


@pytest.mark.asyncio
async def test_asking_the_same_session_twice_while_it_is_slow_reads_its_reply_once(monkeypatch):
    host = Host(answer="一次就好。", after=8)
    sb, _, said, _ = make(host, relay_wait_s=0.06)
    await sb.handle_heard("問 demo-workflow 第一題")
    await relay_call(monkeypatch, sb, "demo-workflow", "第一題")
    await sb.handle_heard("問 demo-workflow 第二題")
    await relay_call(monkeypatch, sb, "demo-workflow", "第二題")
    await asyncio.sleep(0.8)
    assert said.count("一次就好。") == 1


# --- 傳話送進 Orca 分頁裡的 Claude（假 Orca + 真的 Workers）---------------------------------------

from test_workers import env, orca_claude, sends  # noqa: E402,F401  (env 是 pytest fixture)

ORCA_NAME = "寫筆記的 Claude"


async def orca_switchboard(env, monkeypatch, answer=None, **term):
    """總機接真的 Workers（send_direct／poll_connect）跟假 Orca；answer：送進去之後那個 Claude 寫進紀錄的回覆。"""
    import json

    w, transcript = orca_claude(env, monkeypatch, **term)
    s = await w.status(with_ids=True)
    rows = [x for k in ("running", "waiting_for_user", "open_idle") for x in s[k]]

    async def send(row, text):
        r = await w.send_direct(row, text)
        if r.get("ok") and answer:
            with transcript.open("a") as f:
                f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}},
                                   ensure_ascii=False) + "\n")
        return r

    said = []

    async def say(text):
        said.append(text)

    async def get_rows():
        return rows

    async def nothing(_):
        return None

    sb = sbmod.Switchboard(send=send, say=say, poll=w.poll_connect, reply_caption=nothing, rows=get_rows,
                           poll_s=0.01, relay_wait_s=3.0, now=lambda: 1000.0)
    return sb, rows, said


async def orca_relay(monkeypatch, sb, rows, text):
    import server as S

    monkeypatch.setattr(S, "switchboard", sb)
    monkeypatch.setattr(S, "log", lambda *a, **k: None)

    async def fake_work_sessions(fresh=False):
        return True, rows

    monkeypatch.setattr(S, "work_sessions", fake_work_sessions)
    await sb.handle_heard(f"問{ORCA_NAME} {text}")
    session = FakeSession()
    await S.run_tool(session, S.types.FunctionCall(id="r1", name="relay", args={"target": ORCA_NAME, "text": text}))
    return session.sent[-1]["function_responses"][0].response


@pytest.mark.asyncio
async def test_relay_into_an_orca_claude_sends_once_and_reads_its_reply(env, monkeypatch):
    sb, rows, said = await orca_switchboard(env, monkeypatch, answer="加好了，在第三段。")
    r = await orca_relay(monkeypatch, sb, rows, "幫我加一段")
    assert sends(env) == [("term_cl", "幫我加一段", True, True)]
    assert said == ["加好了，在第三段。"] and r["spoken"] is True


@pytest.mark.asyncio
async def test_an_orca_prompt_that_starts_no_turn_is_said_plainly_and_not_resent(env, monkeypatch):
    sb, rows, said = await orca_switchboard(env, monkeypatch, submit="stall")
    await orca_relay(monkeypatch, sb, rows, "幫我加一段")
    assert said == [f"送不進「{ORCA_NAME}」：沒回應"]
    assert sends(env) == [("term_cl", "幫我加一段", True, True)]  # 一次，沒重送


@pytest.mark.asyncio
async def test_relay_when_orca_is_not_running_says_so(env, monkeypatch):
    sb, rows, said = await orca_switchboard(env, monkeypatch)
    monkeypatch.setenv("FAKE_ORCA_DOWN", "1")
    await orca_relay(monkeypatch, sb, rows, "幫我加一段")
    assert said == ["Orca 沒開"] and sends(env) == []


@pytest.mark.asyncio
async def test_relay_into_a_busy_orca_claude_says_it_is_queued_not_failed(env, monkeypatch):
    """Orca 等滿沒看到開始處理、但它正在忙：這句排著、做完會跑（`orca terminal send --help`），不能說送不進，否則他會再講一次。"""
    sb, rows, said = await orca_switchboard(env, monkeypatch, answer="手上那件的回覆", submit="stall", state="working")
    await orca_relay(monkeypatch, sb, rows, "幫我加一段")
    assert len(said) == 1 and said[0].endswith(" 正在忙，這句排在後面，做完會接著處理"), said  # 不把手上那件的回覆當答案
    assert sends(env) == [("term_cl", "幫我加一段", True, True)]


HIS_ORCA = {"id": "ccc00003", "no": 8, "name": "sub", "host": "orca", "can_send": True, "mine": False}
HER_WORKER = {"id": "ddd00004", "no": 9, "name": "fixer", "host": "orca", "can_send": True, "mine": True}


@pytest.mark.asyncio
async def test_a_piece_of_a_name_never_sends_into_the_users_own_orca_conversation():
    """他自己開的 Orca 對話只認完整名字或編號（程式審查）；她自己派的工人照樣可以講簡稱。"""
    rows = [HIS_ORCA, HER_WORKER]
    sb, host, said, _ = make(rows=rows)
    r = await sb.relay("su", "好", rows)
    assert host.sent == [] and r["spoken"] is True and said == ["要送進「sub」請講它完整的名字"]
    await sb.relay("sub", "好", rows)
    await sb.relay("8", "繼續", rows)
    await sb.relay("fix", "做完了嗎", rows)
    assert host.sent == [("sub", "好"), ("sub", "繼續"), ("fixer", "做完了嗎")]
