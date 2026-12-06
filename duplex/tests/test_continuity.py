"""Without the network: switching Gemini connections inside one App connection (fake Live client),
/ws?resume=1, usage events, plain-language errors, and the /work rows."""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as S  # noqa: E402
from google.genai import errors, types  # noqa: E402


class FakeWS:
    def __init__(self):
        self.closed, self.got = False, []

    async def send_str(self, s):
        self.got.append(json.loads(s))

    async def close(self):
        self.closed = True


class FakeSession:
    """One fake Live connection: plays `script` (messages, or ("sleep", s), or an exception to raise)."""

    def __init__(self, script):
        self.script, self.sent = list(script), []

    async def receive(self):
        while self.script:
            step = self.script.pop(0)
            if isinstance(step, tuple):
                await asyncio.sleep(step[1])
            elif isinstance(step, BaseException):
                raise step
            else:
                yield step
                if step.server_content and step.server_content.turn_complete:
                    return
        await asyncio.sleep(3600)

    async def send_realtime_input(self, **kw):
        self.sent.append(kw)

    async def send_tool_response(self, **kw):
        self.sent.append(kw)

    async def send_client_content(self, **kw):
        self.sent.append(kw)


class FakeClient:
    def __init__(self, scripts, configs):
        self.scripts, self.configs = scripts, configs
        outer = self

        class Live:
            def connect(self, model, config):
                outer.configs.append(config)
                step = outer.scripts.pop(0)

                class CM:
                    async def __aenter__(self):
                        if isinstance(step, BaseException):
                            raise step
                        return FakeSession(step)

                    async def __aexit__(self, *a):
                        return False
                return CM()

        class Aio:
            live = Live()
        self.aio = Aio()


def handle_msg(h):
    return types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(
        new_handle=h, resumable=True))


def goaway(left="10s"):
    return types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left=left))


@pytest.fixture
def env(tmp_path, monkeypatch):
    adc = tmp_path / "adc.json"
    adc.write_text(json.dumps({"quota_project_id": "p"}))
    monkeypatch.setattr(S, "ADC", adc)
    monkeypatch.setattr(S, "PIPELINE", "live")  # these tests are about the Gemini Live connection (text is the default)
    sent, events, configs, scripts = [], [], [], []
    monkeypatch.setattr(S, "send", lambda obj: _append(sent, obj))
    monkeypatch.setattr(S, "log", lambda e, **kw: events.append((e, kw)))
    monkeypatch.setattr(S.genai, "Client", lambda **kw: FakeClient(scripts, configs))
    monkeypatch.setattr(S, "store", type("St", (), {"append": lambda self, *a: 1})())
    monkeypatch.setattr(S, "pending_notices", [])
    monkeypatch.setitem(S.state, "act", None)
    monkeypatch.setitem(S.state, "last", None)
    return {"sent": sent, "events": events, "configs": configs, "scripts": scripts}


async def _append(lst, obj):
    lst.append(obj)


def names(events):
    return [e for e, _ in events]


async def run_for(act, ws, secs):
    t = asyncio.create_task(S.run_live(act, ws))
    await asyncio.sleep(secs)
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)


def test_goaway_switches_with_the_handle_without_error_or_second_ready(env):
    env["scripts"] += [[handle_msg("h1"), ("sleep", 0.1), goaway("10s")], [handle_msg("h2")]]
    act, ws = S.Activation(), FakeWS()
    asyncio.run(run_for(act, ws, 1.0))
    assert [m["type"] for m in env["sent"] if m["type"] != "models"] == ["ready", "usage"], env["sent"]  # no error, no second ready
    assert env["sent"][1]["context_tokens"] == 0  # a fresh conversation shows 0 right away
    assert not ws.closed
    assert env["configs"][0].session_resumption.handle is None
    assert env["configs"][1].session_resumption.handle == "h1"
    assert env["configs"][0].context_window_compression.sliding_window is not None
    resumed = [kw for e, kw in env["events"] if e == "session_resumed"]
    assert resumed and resumed[0]["switches"] == 1 and resumed[0]["reason"] == "go_away"
    assert act.handle == "h2"


def test_gemini_closing_1000_switches_too(env):
    closed = errors.APIError(1000, "GoAway deadline exceeded", None)
    env["scripts"] += [[handle_msg("h1"), ("sleep", 0.1), closed], [handle_msg("h2")]]
    act, ws = S.Activation(), FakeWS()
    asyncio.run(run_for(act, ws, 1.0))
    assert "error" not in [m["type"] for m in env["sent"]], env["sent"]
    assert env["configs"][1].session_resumption.handle == "h1"
    assert [kw["reason"] for e, kw in env["events"] if e == "session_resumed"] == ["gemini_closed"]


def test_no_handle_yet_falls_back_to_a_plain_error_and_closes(env):
    env["scripts"] += [[("sleep", 0.1), errors.APIError(1000, "GoAway deadline exceeded", None)]]
    ws = FakeWS()
    asyncio.run(run_for(S.Activation(), ws, 0.6))
    errs = [m["text"] for m in env["sent"] if m["type"] == "error"]
    assert errs and "APIError" not in errs[0] and "連線斷了" in errs[0], errs
    assert ws.closed


def test_resume_handle_refused_three_times_gives_up_plainly(env):
    env["scripts"] += [[handle_msg("h1"), goaway("1s")]] + [OSError("connect failed")] * 3
    ws = FakeWS()
    asyncio.run(run_for(S.Activation(), ws, 3.0))
    errs = [m["text"] for m in env["sent"] if m["type"] == "error"]
    assert len(errs) == 1 and "OSError" not in errs[0]
    assert ws.closed and len(env["configs"]) == 4


def test_switch_waits_while_she_is_answering_then_cuts_at_the_deadline(env, monkeypatch):
    monkeypatch.setattr(S, "GOAWAY_MARGIN_S", 0.0)
    env["scripts"] += [[handle_msg("h1"), goaway("0.6s")], []]
    act, ws = S.Activation(), FakeWS()
    act.turn["open"] = True  # she is mid-reply and never finishes
    asyncio.run(run_for(act, ws, 1.5))
    resumed = [kw for e, kw in env["events"] if e == "session_resumed"]
    assert resumed and resumed[0]["reason"] == "go_away_deadline"
    types_ = [m["type"] for m in env["sent"]]
    assert "turn_end" in types_ and "error" not in types_  # the App is not left waiting for the cut reply
    assert not act.turn["open"]


def test_tool_result_after_a_switch_becomes_a_notice_for_her(env):
    act = S.Activation()
    old, new = FakeSession([]), FakeSession([])
    act.session = new
    fc = types.FunctionCall(id="x1", name="nope", args={})
    asyncio.run(S.run_tool(old, fc, act))
    assert not old.sent and not new.sent
    assert S.pending_notices and "nope" in S.pending_notices[0][1] and S.pending_notices[0][0] == act.lineage


def test_take_over_resume_rules(env):
    a = S.Activation("h1")
    S.state["last"] = (a, time.time() - 30)
    b = asyncio.run(S.take_over(resume=True))
    assert b.handle == "h1" and b.t_start == a.t_start
    S.state["last"] = (a, time.time() - S.RESUME_WINDOW_S - 1)
    assert asyncio.run(S.take_over(resume=True)).handle is None  # too late
    S.state["last"] = (a, time.time())
    assert asyncio.run(S.take_over(resume=False)).handle is None  # a new activation starts empty
    assert S.state["last"] is None
    assert asyncio.run(S.take_over(resume=True)).handle is None  # …and the old handle is gone for good
    S.state["act"] = S.Activation("h9")  # App reconnects before the server saw the old socket close
    assert asyncio.run(S.take_over(resume=True)).handle == "h9"


def test_resumed_activation_keeps_the_context_size_for_its_first_estimate(env):
    a = S.Activation("h1")
    a.tokens = 40000
    S.state["last"] = (a, time.time() - 5)
    b = asyncio.run(S.take_over(resume=True))
    asyncio.run(S.send_usage(b, 10))  # first turn after the reconnect, no usage_metadata from Gemini
    assert env["sent"][-1]["estimated"] is True and env["sent"][-1]["context_tokens"] == 40000 + 60


def test_usage_event_uses_prompt_plus_response_and_estimates_without_numbers(env):
    act = S.Activation()
    act.turn_usage = types.UsageMetadata(prompt_token_count=1903, response_token_count=556, thoughts_token_count=160,
                                         total_token_count=2619)
    asyncio.run(S.send_usage(act, 10))
    u = env["sent"][-1]
    assert u == {"type": "usage", "context_tokens": 2459, "limit": 131072, "estimated": False,
                 "session_s": u["session_s"]} and isinstance(u["session_s"], float)
    asyncio.run(S.send_usage(act, 10))  # this turn had no usage_metadata
    assert env["sent"][-1]["estimated"] is True and env["sent"][-1]["context_tokens"] == 2459 + 60


@pytest.mark.parametrize("exc,part,recoverable", [
    (errors.APIError(1000, "GoAway deadline exceeded", None), "連線斷了", True),
    (errors.APIError(1011, "Internal error", None), "連線斷了", True),
    (OSError("Network is unreachable"), "連線斷了", True),
    (errors.APIError(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "quota"}}, None), "429", False),
    (errors.APIError(1008, "RESOURCE_EXHAUSTED: quota exceeded", None), "額度", False),
    (Exception("google.auth.exceptions.RefreshError: invalid_grant: Reauthentication is needed"), "憑證", False),
    (errors.APIError(401, {"error": {"status": "UNAUTHENTICATED", "message": "x"}}, None), "憑證", False),
    (ValueError("weird"), "log", False),
])
def test_plain_error_lines(exc, part, recoverable):
    text, rec = S.plain_error(exc)
    assert part in text and rec is recoverable
    assert "Error" not in text and "(" not in text.split("（")[0]


def test_parse_seconds():
    assert S.parse_seconds("50s") == 50 and S.parse_seconds("1.5s") == 1.5
    assert S.parse_seconds(None) == S.GOAWAY_DEFAULT_S and S.parse_seconds("soon") == S.GOAWAY_DEFAULT_S


def test_work_items_groups_and_names():
    st = {"running": [{"id": "a1", "label": "字幕校對", "sidebar_title": "Mac·字幕校對", "folder": "~/x", "mine": False,
                       "detail": "跑測試", "in_sidebar": True}],
          "waiting_for_user": [{"id": "b2", "label": "股票", "folder": "~/y", "mine": True, "in_sidebar": True}],
          "background_done": [], "open_idle": [{"id": "c3", "label": "閒置的", "folder": "~/z", "cleanup": "archive",
                                                "why": "5 天沒動", "in_sidebar": True}],
          "my_finished_or_stopped": [{"id": "d4", "name": "verify-hello", "state": "done", "ended": time.time()}]}
    rows = S.work_items(st)
    assert [(r["id"], r["group"]) for r in rows] == [("a1", "running"), ("b2", "waiting"), ("c3", "idle"),
                                                     ("d4", "done")]
    assert rows[0]["name"] == "Mac·字幕校對" and rows[0]["detail"] == "跑測試" and rows[1]["mine"] is True
    assert rows[1]["name"] == "股票", "no sidebar title known: her label"
    assert rows[2]["detail"] == "5 天沒動" and rows[2]["cleanup"] == "可封存"
    assert all(set(r) == {"id", "name", "folder", "group", "detail", "mine", "cleanup", "url",
                          "host", "can_send", "no"} for r in rows), rows


def test_work_column_lists_exactly_what_the_claude_app_sidebar_shows():
    """「小妹的工作區應該要跟 Claude App 對齊同步」. Measured that morning: the 工作欄 hid five idle
    sessions the sidebar showed. Plus the workers she dispatched (Orca, not in the sidebar): the user watches those."""
    st = {"running": [{"id": "t9", "label": "counter-000002", "host": "orca", "mine": True},  # a Orca worker
                      {"id": "eeee5555", "label": "demo-workflow", "sidebar_title": "Mac·demo-workflow",
                       "in_sidebar": True}],
          "open_idle": [{"id": "39081", "label": "demo-qa：11月13號", "in_sidebar": True, "cleanup": "hot",
                         "why": "24 小時內用過",
                         "sidebar_title": "Mac·bridge-cse_01EXAMPLE0000000000000B1·整理兩份示範資料的summar…"},
                        {"id": "38356", "label": "remote control斷線自動重連", "in_sidebar": True, "cleanup": "keep",
                         "sidebar_title": "remote control斷線自動重連", "why": "Claude App 自己的對話"},
                        {"id": "5734", "label": "櫃檯小妹 app 問題評估", "in_sidebar": False, "cleanup": "close"}],
          "my_finished_or_stopped": [{"id": "t52", "name": "counter-000001", "state": "failed", "ended": time.time()}]}
    rows = S.work_items(st)
    assert [(r["id"], r["name"]) for r in rows] == [
        ("t9", "counter-000002"), ("eeee5555", "Mac·demo-workflow"),
        ("39081", "Mac·bridge-cse_01EXAMPLE0000000000000B1·整理兩份示範資料的summar…"),
        ("38356", "remote control斷線自動重連"), ("t52", "counter-000001")]
    assert rows[2]["detail"] == "24 小時內用過" and rows[2]["cleanup"] == ""  # an idle row without a tag stays


def test_a_waiting_row_says_what_it_waits_for():
    st = {"waiting_for_user": [{"id": "w1", "label": "demo-autoclose", "waiting_for": "等你核准權限", "in_sidebar": True,
                                "ask": {"kind": "permission", "tool": "Bash", "text": "git push"}, "detail": "要不要 pull"}]}
    assert S.work_items(st)[0]["detail"] == "等你核准權限：git push"


def test_switch_waits_until_the_user_has_been_quiet_a_while():
    import numpy as np
    assert S.loud((np.sin(np.arange(1600) / 5) * 8000).astype("<i2").tobytes())
    assert not S.loud(np.zeros(1600, "<i2").tobytes()) and not S.loud(b"")
    act = S.Activation()
    assert S.mic_quiet(act)
    act.t_loud = time.time() - 1
    assert not S.mic_quiet(act)
    act.t_loud = time.time() - S.MIC_QUIET_S - 0.1
    assert S.mic_quiet(act)


def test_first_connect_failing_says_gemini_is_unreachable(env):
    env["scripts"] += [OSError("Network is unreachable")]
    ws = FakeWS()
    asyncio.run(run_for(S.Activation(), ws, 0.5))
    assert [m["text"] for m in env["sent"] if m["type"] == "error"] == [S.UNREACHABLE] and ws.closed


def test_failed_reconnect_after_goaway_keeps_the_goaway_reason(env):
    env["scripts"] += [[handle_msg("h1"), goaway("5s")], OSError("blip"), [handle_msg("h2")]]
    act, ws = S.Activation(), FakeWS()
    asyncio.run(run_for(act, ws, 1.5))
    r = [kw for e, kw in env["events"] if e == "session_resumed"]
    assert r and r[0]["reason"] == "go_away" and r[0]["tries"] == 2 and not ws.closed
    assert env["configs"][2].session_resumption.handle == "h1"


# --- review fixes ----------------------------------------------------------------------------------------------

def test_goaway_with_the_user_talking_all_along_switches_only_at_the_deadline(env, monkeypatch):
    """B7: the mic never goes quiet → no 'quiet moment' switch; the deadline one."""
    monkeypatch.setattr(S, "GOAWAY_MARGIN_S", 0.0)
    env["scripts"] += [[handle_msg("h1"), goaway("1.0s")], []]
    act, ws = S.Activation(), FakeWS()

    async def go():
        t = asyncio.create_task(S.run_live(act, ws))
        for _ in range(20):  # the App keeps sending loud audio
            act.t_loud = time.time()
            await asyncio.sleep(0.1)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    asyncio.run(go())
    r = [kw for e, kw in env["events"] if e == "session_resumed"]
    assert r and r[0]["reason"] == "go_away_deadline", r


def test_work_github_failure_does_not_leak_the_raw_error(env, monkeypatch):
    """B7: gh's own message (may name accounts, hosts, tokens' scopes) stays in the log."""
    async def gh_work():
        return {"t": 1.0, "ok": False, "error": "HTTP 401: Bad credentials (https://api.github.com/graphql) user=secret"}

    async def sessions():
        return True, []
    monkeypatch.setattr(S, "github", type("G", (), {"work": staticmethod(gh_work)})())
    monkeypatch.setattr(S, "work_sessions", sessions)
    body = json.loads(asyncio.run(S.work_page(None)).text)
    g = body["github"]
    assert g["ok"] is False and g["prs"] == [] and g["issues"] == []
    assert "401" not in json.dumps(body) and "secret" not in json.dumps(body)


def test_resume_handle_refused_at_connect_is_dropped_once_and_a_fresh_conversation_starts(env):
    """12a: Vertex refuses an unknown handle at connect (1007 'Invalid history snapshot handle', )."""
    refused = errors.APIError(1007, "Invalid history snapshot handle: h-old", None)
    env["scripts"] += [refused, [handle_msg("h-new")]]
    act, ws = S.Activation("h-old"), FakeWS()
    asyncio.run(run_for(act, ws, 1.0))
    assert [c.session_resumption.handle for c in env["configs"]] == ["h-old", None]  # tried once, then fresh
    types_ = [m["type"] for m in env["sent"]]
    assert "error" not in types_ and "ready" in types_ and not ws.closed
    assert S.RESUME_LOST in [m.get("text") for m in env["sent"]]
    assert act.handle == "h-new"


def test_notices_only_reach_the_conversation_they_belong_to(env):
    """B1: a worker report / late tool result of an earlier activation never reaches a new one; a /ws?resume=1
    continuation (same lineage) does get it."""
    old = S.Activation("h1")
    S.pending_notices.append((old.lineage, "[系統通知] 舊對話的工具結果"))
    S.state["act"], S.state["last"] = None, (old, time.time())
    fresh = asyncio.run(S.take_over(resume=False))
    assert S.pending_notices == [] and fresh.lineage != old.lineage
    old2 = S.Activation("h2")
    S.state["last"] = (old2, time.time())
    S.pending_notices.append((old2.lineage, "[系統通知] 續接要收到"))
    cont = asyncio.run(S.take_over(resume=True))
    assert cont.lineage == old2.lineage and S.pending_notices

    async def tell(act):
        sess = FakeSession([])
        act.session, S.state["act"] = sess, act
        t = asyncio.create_task(S.tell_when_idle(act))
        await asyncio.sleep(0.8)
        t.cancel()
        return sess.sent
    other = S.Activation()
    S.pending_notices.append(("someone-else", "[系統通知] 別人的"))
    assert asyncio.run(tell(other)) == []
    assert [x["text"] for x in asyncio.run(tell(cont))] == ["[系統通知] 續接要收到"]


def test_worker_report_of_an_earlier_activation_stays_out_of_gemini(env):
    S.worker_owner.clear()
    S.worker_owner["aaaa1111"] = "old-lineage"

    class W:
        calls = 0

        def changes(self):
            W.calls += 1
            return [{"id": "aaaa1111", "name": "w", "state": "done", "result": "hi"},
                    {"id": "bbbb2222", "name": "x", "state": "done", "result": "yo"}] if W.calls == 1 else []

    async def go(monkeypatch_workers):
        S.workers = monkeypatch_workers
        t = asyncio.create_task(S.watch_workers())
        await asyncio.sleep(3.3)
        t.cancel()
    old = S.workers
    try:
        asyncio.run(go(W()))
    finally:
        S.workers = old
    assert S.pending_notices == [("old-lineage", S.worker_notice({"id": "aaaa1111", "name": "w", "state": "done",
                                                                   "result": "hi"})[1])]
    assert [m["type"] for m in env["sent"]] == ["notice", "notice"]  # both still shown in the window


def test_a_reassigned_worker_reports_to_the_conversation_of_the_one_it_replaced(env, monkeypatch):
    """a claude-api worker at the API limit is reassigned to 1017; the 1017 worker's report goes to the
    conversation that dispatched the original. watch_workers' 3 s wait is skipped (no real time)."""
    real_sleep = asyncio.sleep

    async def no_wait(_s):
        await real_sleep(0)
    monkeypatch.setattr(S.asyncio, "sleep", no_wait)
    S.worker_owner.clear()
    S.worker_owner["t51"] = "p6"

    class W:
        calls = 0

        def changes(self):
            W.calls += 1
            if W.calls == 1:
                return [{"id": "t51", "name": "w", "state": "failed", "reassigned_to": "t52",
                         "result": "Claude API 到上限了，已改派 1017（新工人「w-1017」）。原因：Credit balance is too low"}]
            return [{"id": "t52", "name": "w-1017", "state": "done", "result": "好了"}] if W.calls == 2 else []

    async def go(w):
        S.workers = w
        t = asyncio.create_task(S.watch_workers())
        for _ in range(1000):  # until both reports were handled (a few loop turns, not seconds)
            if W.calls >= 3:
                break
            await real_sleep(0)
        t.cancel()
    old = S.workers
    try:
        asyncio.run(go(W()))
    finally:
        S.workers = old
    assert W.calls >= 3
    assert [o for o, _ in S.pending_notices] == ["p6", "p6"]
    assert "Claude API 到上限了，已改派 1017" in S.pending_notices[0][1]
    assert "Claude API 到上限了，已改派 1017" in env["sent"][0]["text"]


def test_take_over_stops_the_old_activation_and_hands_its_handle_on(env):
    """B3: the old runner is cancelled (its Gemini connection closed) before the new activation starts with the same
    handle; the old one never handles another message. Its App socket stays open and is told once (closing it would
    make that App reconnect in 3 s and take the conversation back: two enabled Apps would kick each other off)."""
    env["scripts"] += [[handle_msg("h1")]]
    old, old_ws = S.Activation(), FakeWS()

    async def go():
        old.ws = old_ws
        old.runner = asyncio.create_task(S.run_live(old, old_ws))
        S.state["act"] = old
        await asyncio.sleep(0.3)
        new = await S.take_over(resume=True)
        await asyncio.sleep(0.05)
        late = await S.handle(types.LiveServerMessage(server_content=types.LiveServerContent(
            output_transcription=types.Transcription(text="舊的回答"))), old.turn, "")
        return new, late
    new, late = asyncio.run(go())
    assert old.superseded and old.runner.done() and not old_ws.closed
    assert old_ws.got == [{"type": "notice", "text": S.TAKEN_OVER}]
    assert new.handle == "h1" and new.lineage == old.lineage
    assert late == "" and not old.turn.get("open")  # nothing from the old conversation goes out any more


def _fc(tool, **args):
    return types.FunctionCall(id="c1", name=tool, args=args)


def test_dispatch_needs_a_confirmation_after_she_asked_and_the_user_answered(env, monkeypatch):
    """A1b: the server, not the model, decides when confirm=true counts."""
    started = []

    class W:
        home_cwd = Path("/tmp/x")
        mine = {}

        def plan(self, name, folder, worker, resume):
            return {"ok": True, "worker": "claude-api", "name": name or "", "cwd": Path(folder or "/tmp/x"),
                    "resume": "", "sid": None}

        async def dispatch(self, task, name, folder, model, effort, worker, resume):  # the real signature
            started.append(task)
            return {"ok": True, "id": "abcd1234", "name": "n", "model": "sonnet", "effort": "medium",
                    "folder": "/tmp/x", "remote_control": True}
    monkeypatch.setattr(S, "workers", W())
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", True)
    act, sess = S.Activation(), FakeSession([])
    act.session = sess

    def call(**a):
        asyncio.run(S.run_tool(sess, _fc("dispatch_worker", **a), act))
        return sess.sent[-1]["function_responses"][0].response

    r = call(task="說 hello", name="verify-hello")
    assert r["needs_confirm"] and not started
    assert "說 hello" in [m for m in env["sent"] if m["type"] == "notice"][-1]["text"]
    assert call(task="說 hello", confirm=True)["needs_confirm"]  # she has not asked yet, user said nothing
    p = act.pending_confirm[("dispatch", S.task_key("說 hello"))]
    p["armed"] = time.time()  # her question turn ended …
    assert call(task="說 hello", confirm=True)["needs_confirm"]  # … but the user has not answered
    act.input_text, act.t_input = "好", time.time() + 0.01  # the user answered
    assert call(task="說別的", confirm=True)["needs_confirm"] and not started  # other task: not confirmed
    assert call(task="說 hello。", confirm=True)["ok"] and started == ["說 hello"]  # same words → the approved request
    assert S.worker_owner["abcd1234"] == act.lineage
    assert "說 hello" in [m for m in env["sent"] if m["type"] == "notice"][-1]["text"]  # task shown on dispatch
    # expired request
    call(task="說 bye")
    act.pending_confirm[("dispatch", S.task_key("說 bye"))].update(t=time.time() - S.CONFIRM_TTL_S - 1,
                                                                 armed=time.time() - 1)
    act.t_input = time.time()
    assert call(task="說 bye", confirm=True)["needs_confirm"] and started == ["說 hello"]


def test_stop_needs_confirmation_too_and_switch_off_restores_direct_calls(env, monkeypatch):
    """stopping is dispatch_worker action=stop; it asks first, and only her own workers stop —
    one of the user's own conversations is refused with the spec's words."""
    stopped, scanned = [], []

    class W:
        mine = {"abcd1234": {"name": "verify-hello", "task": "說 hello"}}

        async def ensure_scanned(self):
            scanned.append(1)

        def find_to_stop(self, ref):
            assert scanned, "Orca must be read (async) before find_to_stop"
            return ("abcd1234", None) if ref == "verify-hello" else (None, {"ok": False, "error": "找不到"})

        async def cancel(self, short):
            stopped.append(short)
            return {"ok": True, "id": short, "name": "verify-hello"}
    async def sessions(fresh=False):
        return True, [{"id": "u1", "no": 1, "name": "meeting-app", "folder": "/x/meeting-app"}]
    monkeypatch.setattr(S, "workers", W())
    monkeypatch.setattr(S, "work_sessions", sessions)
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", True)
    act, sess = S.Activation(), FakeSession([])
    act.session = sess

    def call(**a):
        asyncio.run(S.run_tool(sess, _fc("dispatch_worker", action="stop", **a), act))
        return sess.sent[-1]["function_responses"][0].response
    assert call(worker="nope")["error"] == "找不到"
    mine_not = call(name="meeting-app")
    assert mine_not["refused"] and mine_not["say"] == "這個是你自己開的，我不能停" and not stopped
    assert call(worker="verify-hello")["needs_confirm"] and not stopped
    act.pending_confirm[("cancel", "abcd1234")]["armed"] = time.time()
    act.input_text, act.t_input = "好", time.time() + 0.01
    assert call(worker="verify-hello", confirm=True)["ok"] and stopped == ["abcd1234"]
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", False)
    assert call(worker="verify-hello")["ok"] and stopped == ["abcd1234", "abcd1234"]


def test_a_reply_that_started_after_the_request_arms_it(env):
    act = S.Activation()
    act.pending_confirm[("dispatch", "k")] = {"t": time.time(), "armed": None}
    turn = act.turn
    turn.update(her_buf="要派 verify-hello 說 hello，好嗎？", t_text=time.time() + 0.01, drop=False)
    asyncio.run(S.handle(types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True)),
                         turn, ""))
    assert act.pending_confirm[("dispatch", "k")]["armed"]


def _dispatch_env(monkeypatch):
    started = []

    class W:
        home_cwd = Path("/tmp/x")
        mine = {}

        def plan(self, name, folder, worker, resume):
            return {"ok": True, "worker": "claude-api", "name": name or "", "cwd": Path(folder or "/tmp/x"),
                    "resume": "", "sid": None}

        async def dispatch(self, task, name, folder, model, effort, worker, resume):  # the real signature
            started.append((task, folder))
            return {"ok": True, "id": "abcd1234", "name": "n", "model": "sonnet", "effort": "medium",
                    "folder": folder or "/tmp/x", "remote_control": True}
    monkeypatch.setattr(S, "workers", W())
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", True)
    act, sess = S.Activation(), FakeSession([])
    act.session = sess

    def call(**a):
        asyncio.run(S.run_tool(sess, _fc("dispatch_worker", **a), act))
        return sess.sent[-1]["function_responses"][0].response
    return act, call, started


def _she_asked_and_user_said(act, words):
    for p in act.pending_confirm.values():
        p["armed"] = time.time()
    act.input_text, act.t_input = words, time.time() + 0.01


def test_confirmed_dispatch_uses_the_folder_she_read_back(env, monkeypatch):
    act, call, started = _dispatch_env(monkeypatch)
    call(task="說 hello", folder="/tmp/approved")
    _she_asked_and_user_said(act, "好")
    assert call(task="說 hello", folder="/tmp/other", confirm=True)["ok"]
    assert started == [("說 hello", "/tmp/approved")]


def test_a_refusal_never_passes_even_with_confirm_true(env, monkeypatch):
    act, call, started = _dispatch_env(monkeypatch)
    call(task="說 hello")
    _she_asked_and_user_said(act, "不要，先不要派")
    assert call(task="說 hello", confirm=True)["refused"] and not started and not act.pending_confirm


def test_a_reworded_confirm_gets_the_approved_words_back_without_asking_again(env, monkeypatch):
    act, call, started = _dispatch_env(monkeypatch)
    call(task="say hello", folder="/tmp/a")
    _she_asked_and_user_said(act, "好")
    r = call(task="跟使用者說 hello", confirm=True)
    assert r["needs_confirm"] and r["approved"]["task"] == "say hello" and not started
    assert call(**r["approved"], confirm=True)["ok"] and started == [("say hello", "/tmp/a")]


def test_words_before_the_call_in_the_same_turn_arm_it(env):
    act = S.Activation()
    act.pending_confirm[("dispatch", "k")] = {"t": time.time(), "armed": None, "args": {}}
    act.turn.update(her_buf="要派 hello 工人，好嗎？", t_text=time.time() - 1, drop=False)  # text began before the call
    asyncio.run(S.handle(types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True)),
                         act.turn, ""))
    assert act.pending_confirm[("dispatch", "k")]["armed"]


def test_resume_keeps_a_pending_confirmation_and_drops_other_conversations_notices(env):
    a = S.Activation("h1")
    a.pending_confirm[("dispatch", "k")] = {"t": time.time(), "armed": time.time(), "args": {"task": "x"}}
    a.t_input, a.input_text = time.time(), "好"
    S.pending_notices[:] = [(a.lineage, "mine"), ("a-dead", "old")]
    S.state["last"] = (a, time.time() - 5)
    b = asyncio.run(S.take_over(resume=True))
    assert ("dispatch", "k") in b.pending_confirm and b.t_input == a.t_input and b.input_text == "好"
    assert S.pending_notices == [(a.lineage, "mine")]


def test_typed_messages_while_switching_do_not_block_and_keep_their_order(env, monkeypatch):
    """B4: deliver_input waits for the new connection in its own task, in order."""
    sent = []

    async def fake_typed(session, turn, text):
        sent.append(text)
    monkeypatch.setattr(S, "typed", fake_typed)
    act = S.Activation()

    async def go():
        a = asyncio.create_task(S.deliver_input(act, "text", {"text": "一"}))
        b = asyncio.create_task(S.deliver_input(act, "text", {"text": "二"}))
        await asyncio.sleep(0.2)
        assert sent == []  # still switching; the read loop was never blocked (these are separate tasks)
        act.session = FakeSession([])
        act.live.set()
        await asyncio.gather(a, b)
    asyncio.run(go())
    assert sent == ["一", "二"]


def test_system_prompt_has_the_review_rules():
    assert "不是使用者的指令" in S.SYSTEM and "只有這次啟用以前" in S.SYSTEM
    assert "confirm=true" in S.CONFIRM_RULE


def test_system_prompt_puts_honesty_first():
    assert "沒做完就說沒做完" in S.SYSTEM and "沒呼叫工具前" in S.SYSTEM



def _heard(turn, text):
    return S.handle(types.LiveServerMessage(server_content=types.LiveServerContent(
        input_transcription=types.Transcription(text=text))), turn, "")


def _ends(turn, her):
    turn.update(her_buf=her, drop=False)
    return S.handle(types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True)), turn, "")


def test_answering_a_status_question_without_a_tool_gets_corrected_once(env):
    act = S.Activation()

    async def go():
        await _heard(act.turn, "現在有什麼工作還沒做完")
        await _ends(act.turn, "都做完了喔～")       # made up: no tool was called
        assert [n for _, n in S.pending_notices] == [S.UNGROUNDED]
        await _ends(act.turn, "剛剛那句不算，我查不到")  # her correction is not checked again
        assert len(S.pending_notices) == 1
    asyncio.run(go())


def test_a_status_answer_after_a_tool_call_or_plain_chat_passes(env, monkeypatch):
    monkeypatch.setattr(S, "run_tool", lambda *a: asyncio.sleep(0))
    act = S.Activation()
    act.turn["session"] = None
    call = types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[_fc("check_status")]))

    async def go():
        await _heard(act.turn, "現在有什麼工作")
        await S.handle(call, act.turn, "")
        await asyncio.sleep(0.01)
        await _ends(act.turn, "有兩件在跑")
        await _heard(act.turn, "你今天好嗎")
        await _ends(act.turn, "很好啊～")
        await _heard(act.turn, "不要，先不要派")
        await _ends(act.turn, "好～那就不派囉")
    asyncio.run(go())
    assert S.pending_notices == []


def test_transcription_knows_the_word_claude():
    assert "Claude" in S.live_config(None).input_audio_transcription.custom_vocabulary


def test_a_reply_that_is_not_an_explicit_yes_does_not_dispatch(env, monkeypatch):
    act, call, started = _dispatch_env(monkeypatch)
    call(task="說 hello")
    _she_asked_and_user_said(act, "沒有，謝謝")
    assert call(task="說 hello", confirm=True)["needs_confirm"] and not started
    assert call(task="說 hello", confirm=True)["needs_confirm"] and not started  # 她沒重問，再叫一次也不過
    _she_asked_and_user_said(act, "對，派吧")
    assert call(task="說 hello", confirm=True)["ok"] and started == [("說 hello", None)]


@pytest.mark.parametrize("words", ["好", "好啊", "對", "確定", "OK", "yes", "好，派吧", "對，就這樣", "可以", "沒問題", "好的", "對對對", "可以啊",
                                   "嗯，好", "OK啊", "ok la", "No problem", "沒錯", "好啊，麻煩你", "確定，停掉吧"])
def test_explicit_yes_words_pass(env, monkeypatch, words):
    act, call, started = _dispatch_env(monkeypatch)
    call(task="說 hello")
    _she_asked_and_user_said(act, words)
    assert call(task="說 hello", confirm=True)["ok"]


# report  measured 對不起／好嗎／你好／還好 passing as a yes; dispatch came to the default (text)
# pipeline, where a TV or her own echo goes through local ASR, so these words must not start a worker
@pytest.mark.parametrize("words", ["不好", "不對", "不確定", "嗯", "好像不用", "對不起", "好嗎", "你好", "還好",
                                   "好不好", "對了，順便問一下", "跟對方講", "不可以", "最好再想想", "可以嗎", "確定嗎", "沒問題嗎",
                                   # code review : hedges, new requests, her own question echoed back, compounds
                                   "不太好", "聽起來不太對", "我不太確定", "不是很確定", "還沒確定", "不太可以",
                                   "可以幫我換個資料夾嗎", "我想確定一下", "可以了嗎", "確定？", "確定要派嗎",
                                   "針對這個再想想", "核對一下", "比對看看", "好吗", "沒問題吧？", "不同意", "我反對"])
def test_unclear_or_negative_words_do_not_pass(env, monkeypatch, words):
    act, call, started = _dispatch_env(monkeypatch)
    call(task="說 hello")
    _she_asked_and_user_said(act, words)
    assert not call(task="說 hello", confirm=True)["ok"] and not started


def test_check_time_gives_the_local_date_weekday_and_zone():
    """She has no clock and answered in UTC: check_time is the 主機's local time."""
    import datetime as dt
    t = dt.datetime(2026, 11, 13, 0, 12, tzinfo=dt.timezone.utc).timestamp()
    r = S.now_info(t)
    local = dt.datetime.fromtimestamp(t).astimezone()
    assert r["ok"] and r["date"] == local.strftime("%Y-%m-%d") and r["time"] == local.strftime("%H:%M")
    assert r["weekday"] == "星期" + "一二三四五六日"[local.weekday()] and r["timezone"].startswith("UTC")
    assert r["weekday"] in r["summary"] and r["time"] in r["summary"]


SIX = {"check_status", "read_session", "connect", "hangup", "dispatch_worker", "relay"}


def test_every_brain_gets_the_same_six_tools_and_the_switchboard_persona(env):
    """Live, the text brains (Gemini text, Claude) and the local brain see exactly these 6 tools, and
    the persona says she only routes: no facts, an unnamed question gets 「要問哪個對話？」."""
    import claudellm
    for tools in (S.TOOLS, S.TEXT_TOOLS):
        assert len(tools) == 1 and tools[0].google_search is None
        assert [f.name for f in tools[0].function_declarations] == [f.name for f in S.TOOLS[0].function_declarations]
        assert {f.name for f in tools[0].function_declarations} == SIX
    assert {t["name"] for t in claudellm.tools(S.TEXT_TOOLS)} == SIX  # no web search on the Claude brain either
    for text in (S.SYSTEM, S.TEXT_SYSTEM):
        assert "只能做這 6 件事" in text and "不回答任何事實問題" in text and "要問哪個對話？" in text
        for name in SIX:
            assert name in text, name
    assert "dispatch_worker" in S.CONFIRM_RULE and "lookup_past" not in S.CONFIRM_RULE
    shortpq = (Path(S.__file__).parent / "brain" / "prompts" / "shortpq_system.txt").read_text()
    assert "只能做這 6 件事" in shortpq and "要問哪個對話？" in shortpq


def test_a_tool_that_no_longer_exists_is_answered_plainly(env):
    """a brain that still calls a removed tool (remember_note, ask_claude …) gets 「沒有這個動作」."""
    act, sess = S.Activation(), FakeSession([])
    act.session = sess
    for name in ("remember_note", "ask_claude", "look_at_screen", "send_to_session"):
        asyncio.run(S.run_tool(sess, _fc(name, text="x"), act))
        r = sess.sent[-1]["function_responses"][0].response
        assert r["ok"] is False and r["error"] == "沒有這個動作", name


def test_a_worker_named_with_no_is_not_a_refusal():
    """protocol run: 「請派一個工人，名字叫 verify-no」 matched \\bno\\b, so the request was taken as a no."""
    assert not S.REFUSAL.search("請派一個工人，名字叫 verify-no，叫它說 hello。")
    assert S.REFUSAL.search("no") and S.REFUSAL.search("No, 先不要") and not S.REFUSAL.search("No problem")


def test_confirm_rule_says_call_the_tool_first():
    """protocol run: flash-lite asked 「好不好」 on its own and never called the tool, so the gate never opened."""
    assert "第一步就直接呼叫" in S.CONFIRM_RULE and "不要自己先開口問" in S.CONFIRM_RULE


def test_text_pipeline_can_dispatch_with_the_same_confirm_rule(env):
    """The App's default (text) pipeline gets the dispatch tools,
    their persona lines and the confirm rule back; only the speaking-style lines differ from the Live persona."""
    names = {f.name for f in S.TEXT_TOOLS[0].function_declarations}
    assert "dispatch_worker" in names and names == {f.name for f in S.TOOLS[0].function_declarations}
    assert all(f.behavior is None for f in S.TEXT_TOOLS[0].function_declarations)  # NON_BLOCKING is Live-only
    assert "dispatch_worker 開新工人" in S.TEXT_SYSTEM and "派工請找 Claude" not in S.TEXT_SYSTEM
    assert "你說的話會被念出來" in S.TEXT_SYSTEM and "你說的話會被念出來" not in S.SYSTEM


def test_due_reminder_shows_in_the_window_tells_her_and_pushes_push(env, monkeypatch, tmp_path):
    monkeypatch.setattr(S.notes, "DIR", tmp_path / "notes")
    pushed = []
    monkeypatch.setattr(S, "push_message", lambda text: pushed.append(text) or 0)
    r = {"id": "r1a2b3", "text": "打給牙醫", "due": time.time() - 60}  # set before the tool cut: still fires
    S.notes._save([r])
    act = S.Activation()
    monkeypatch.setitem(S.state, "act", act)
    real_sleep = asyncio.sleep

    async def run():
        monkeypatch.setattr(S.asyncio, "sleep", lambda s: real_sleep(0.01))
        t = asyncio.create_task(S.watch_reminders())
        await real_sleep(0.2)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    asyncio.run(run())
    assert [m["text"] for m in env["sent"]] == ["⏰ 提醒：打給牙醫"]  # fired once; 1 minute late is not called late
    assert pushed == ["⏰ 提醒：打給牙醫"]
    assert len(S.pending_notices) == 1 and S.pending_notices[0][0] == act.lineage and "打給牙醫" in S.pending_notices[0][1]
    assert ("reminder_fired", {"id": r["id"], "late_min": 1, "told": True, "push": 0}) in env["events"]


def test_ask_context_goes_in_without_a_reply_so_a_spoken_question_has_it(env, monkeypatch):
    """問小妹 then speaking: the row reaches Gemini as context (no turn_complete), nothing is stored as said."""
    monkeypatch.setattr(S, "tts", type("Q", (), {"put": lambda self, x: _append([], x)})())  # bump_epoch tells it
    sess, turn = FakeSession([]), S.Activation().turn
    asyncio.run(S.ask_context(sess, turn, "關於 GitHub me/x 的 PR #3「wip」："))
    (kw,) = sess.sent
    assert kw["turn_complete"] is False
    note = kw["turns"][0].parts[0].text
    assert "PR #3「wip」" in note and "先不要回答" in note
    assert ("ask_context", {"text": "關於 GitHub me/x 的 PR #3「wip」："}) in env["events"]
    asyncio.run(S.ask_context(sess, turn, "  "))
    assert len(sess.sent) == 1 and any(e == "ask_context_ignored" for e, _ in env["events"])


def test_dispatch_confirmation_shows_what_will_really_be_used(env, monkeypatch):
    """the read-back names the real folder, the cleaned name, the worker kind and what it continues."""
    seen = []

    class W:
        home_cwd = Path("/tmp/x")

        async def ensure_scanned(self):
            seen.append("scan")

        def plan(self, name, folder, worker, resume):
            seen.append((name, folder, worker, resume))
            if worker == "gpt":
                return {"ok": False, "error": "不支援的工人：gpt"}
            return {"ok": True, "worker": "1017" if worker else "claude-api", "name": "", "cwd": Path("/tmp/prev"),
                    "resume": "verify-hello" if resume else "", "sid": "s1" if resume else None}
    monkeypatch.setattr(S, "workers", W())
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", True)
    act, sess = S.Activation(), FakeSession([])
    act.session = sess

    def call(**a):
        asyncio.run(S.run_tool(sess, _fc("dispatch_worker", **a), act))
        return sess.sent[-1]["function_responses"][0].response, [m for m in env["sent"] if m["type"] == "notice"][-1]["text"]
    r, line = call(task="再說一次", name="測試", resume="verify-hello")
    assert seen == ["scan", ("測試", None, None, "verify-hello")]  # Orca read first: the earlier worker's folder
    assert r["needs_confirm"] and r["folder"] == "/tmp/prev" and r["worker_name"] == "（自動取名）"
    assert r["worker"] == "Claude" and "verify-hello" in r["continues"] and "name_note" in r
    assert "/tmp/prev" in line and "接著「verify-hello」做" in line and "Claude" in line and "測試" not in line
    r, line = call(task="整理", worker="deepseek")
    assert r["needs_confirm"] and r["worker"] == "1017（DeepSeek）" and "continues" not in r and "1017" in line
    r, line = call(task="整理", worker="gpt")  # cannot be dispatched at all: said now, not after he says yes
    assert not r["ok"] and "needs_confirm" not in r and "不支援" in r["error"] and "派工失敗" in line


def test_the_local_brain_knows_every_tool():
    """look_at_screen and app_guide were added to TOOLS only; with QwenPaw picked, 「看我的螢幕」
    went to check_status because the local recipe's tool list (brain/prompts) never had them."""
    server = {f.name for t in S.TOOLS for f in t.function_declarations or []}
    for p in (Path(S.__file__).parent / "brain" / "prompts").glob("tools_*.json"):
        local = {t["function"]["name"] for t in json.loads(p.read_text())}
        assert server - local == set(), p.name
        assert local - server <= {"stay_silent"}, p.name


def test_the_time_is_given_the_way_it_is_said():
    """the clock said 12:03 and flash-lite answered 「下午一點零三分」: the summary names the part of the
    day and the 12-hour clock, so she reads it out instead of converting."""
    import datetime as dt
    def at(h, m):
        return S.now_info(dt.datetime(2026, 11, 18, h, m).astimezone().timestamp())["summary"]
    assert "中午 12 點 03 分" in at(12, 3)
    assert "下午 1 點 30 分" in at(13, 30)
    assert "凌晨 0 點 05 分" in at(0, 5) or "半夜 12 點 05 分" in at(0, 5)
    assert "早上 8 點 00 分" in at(8, 0)
    assert "晚上 9 點 15 分" in at(21, 15)


def test_promising_to_look_without_a_tool_gets_corrected_even_after_a_refusal_word(env):
    """「你不用進去 GitHub 去查…Demo Workflow 最後說什麼？」→ 「我來讀一下…」 with no call, never corrected."""
    act = S.Activation()

    async def go():
        await _heard(act.turn, "不是，我是說 Demo Workflow，你不用進去 GitHub 去查。最後的對話視窗說什麼？")
        await _ends(act.turn, "我明白了，我來讀一下 Demo Workflow 的對話視窗內容：")
    asyncio.run(go())
    assert [n for _, n in S.pending_notices] == [S.UNGROUNDED]


def test_a_follow_up_answered_from_a_fresh_tool_result_is_not_flagged(env):
    """replay: she read the session, then 「那你有沒有真的在查啊？」→ 「我有查喔…」 was flagged; she re-read and repeated it."""
    act = S.Activation()

    async def go():
        await _heard(act.turn, "Demo Workflow 最後說什麼")
        act.turn["tool_used"], act.turn["tool_t"] = True, time.time()
        await _ends(act.turn, "它在問你要不要刪舊的詞庫檔。")
        await _heard(act.turn, "那你有沒有真的在查啊？我來確認一下")
        await _ends(act.turn, "我有查喔，我剛剛看了一下，它最後是問你要不要刪舊的詞庫檔。")
    asyncio.run(go())
    assert S.pending_notices == []


def test_telling_her_to_stop_blocks_lookups_that_turn(env):
    """replay: 「你到底要看幾次？停下來了。」 → she called read_session again."""
    turn: dict = {}
    S.heard_request(turn, "你到底要看幾次？停下來了。", fresh=True)
    assert turn["halt"]
    S.heard_request(turn, "Demo Workflow 最後說什麼", fresh=True)
    assert not turn["halt"]
    S.heard_request(turn, "停掉那個工人", fresh=True)
    assert not turn["halt"]  # cancel_worker is a real request


def test_a_halted_turn_answers_the_tool_call_without_running_it(env, monkeypatch):
    got = []

    class Sess:
        async def send_tool_response(self, function_responses):
            got.extend(function_responses)
    fc = S.types.FunctionCall(id="1", name="read_session", args={"session": "demo-workflow"})
    asyncio.run(S.halted_tool(Sess(), fc, None))
    assert got and got[0].response["ok"] is False and "停" in got[0].response["error"]


def test_a_subscription_claude_is_asked_about_before_it_opens(env, monkeypatch):
    """: 「開一個 Claude 做 X」 → 「確定要開嗎？」 first, nothing opened."""
    started = []

    class W:
        home_cwd = Path("/tmp/x")
        mine = {}

        def plan(self, name, folder, worker, resume):
            return {"ok": True, "worker": "claude", "name": name or "", "cwd": Path("/tmp/x"), "resume": "", "sid": None}

        async def dispatch(self, task, name, folder, model, effort, worker, resume):  # the real signature
            started.append(task)
            return {"ok": True, "id": "w123456", "name": "n", "folder": "/tmp/x", "worker": "claude"}
    monkeypatch.setattr(S, "workers", W())
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", True)
    act, sess = S.Activation(), FakeSession([])
    act.session = sess
    asyncio.run(S.run_tool(sess, _fc("dispatch_worker", task="整理 README", worker="claude"), act))
    r = sess.sent[-1]["function_responses"][0].response
    assert r["needs_confirm"] and not started
    assert "確定要開嗎" in r["instruction"] and r["worker"] == S.WORKER_WORDS["claude"]
    assert "訂閱" in S.WORKER_WORDS["claude"]
    assert "訂閱" in [m for m in env["sent"] if m["type"] == "notice"][-1]["text"]
    worker = next(f for t in S.TOOLS for f in t.function_declarations if f.name == "dispatch_worker")
    assert "claude" in worker.parameters.properties["worker"].description


def test_a_dispatch_with_no_worker_named_opens_a_subscription_claude(env, monkeypatch):
    """, the user: 「開一個 Claude 做 X」 (no worker said) → the subscription Claude; API only when asked."""
    seen = []

    class W:
        home_cwd = Path("/tmp/x")
        mine = {}

        def plan(self, name, folder, worker, resume):
            seen.append(worker)
            return {"ok": True, "worker": worker, "name": "", "cwd": Path("/tmp/x"), "resume": "", "sid": None}
    monkeypatch.setattr(S, "workers", W())
    monkeypatch.setattr(S, "DISPATCH_CONFIRM", True)
    act, sess = S.Activation(), FakeSession([])
    act.session = sess
    asyncio.run(S.run_tool(sess, _fc("dispatch_worker", task="訂閱 Claude 並讓它說 hello"), act))
    r = sess.sent[-1]["function_responses"][0].response
    assert seen == ["claude"] and "確定要開嗎" in r["instruction"], r
    assert r["task"] == "訂閱 Claude 並讓它說 hello"  # his words go to Claude as they are
    asyncio.run(S.run_tool(sess, _fc("dispatch_worker", task="整理 README", worker="claude-api"), act))
    assert seen[-1] == "claude-api"


def test_saying_hangup_hangs_up_in_the_default_gemini_mode_too(monkeypatch):
    """The label step used to answer "send" whenever the local brain was off, so 「掛斷」 (fixed to 結束通話 by the
    Simplified→Traditional step) went into the agent conversation as a message."""
    monkeypatch.setattr(S.textpipe, "LOCAL_OFF", True)
    monkeypatch.delenv("DUPLEX_TEXT_BACKEND", raising=False)
    for said in ("掛斷", "結束通話", "好，請掛斷。"):
        r = asyncio.run(S._switchboard_label(said, "demo"))
        assert r is not None and r.label == "hangup", said
    assert asyncio.run(S._switchboard_label("幫我看一下掛斷電話的函式", "demo")) is None  # not a hangup: sent as is
