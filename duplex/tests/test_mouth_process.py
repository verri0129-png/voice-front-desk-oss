"""TtsProcess (the mouth's supervisor) with a fake worker: restart only after the old process exited, watchdog on
a worker that holds sentences but says nothing, give up after 3 restarts without ready, stop/start."""
import asyncio
import json
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as S  # noqa: E402

FAKE = textwrap.dedent('''
    import json, sys, os, time
    mode = sys.argv[1]
    open(sys.argv[2], "a").write(f"{os.getpid()}\\n")
    if mode == "never_ready":
        sys.exit(1)
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        m = json.loads(line)
        if "say" in m and mode == "ok":
            print(json.dumps({"ep": m["ep"], "text": m["text"], "synth_s": 0.1}), flush=True)
        # mode "hang": swallow the sentence, stay alive
''')



@pytest.fixture
def env(tmp_path, monkeypatch):
    sent, logs = [], []

    async def send(obj):
        sent.append(obj)

    monkeypatch.setattr(S, "send", send)
    monkeypatch.setattr(S, "log", lambda ev, **kw: logs.append((ev, kw)))
    monkeypatch.setitem(S.state, "ep", 1)
    monkeypatch.setitem(S.state, "act", None)
    monkeypatch.setattr(S, "MOUTH_WATCHDOG_S", 1.0)
    worker = tmp_path / "fake_worker.py"
    worker.write_text(FAKE)
    pids = tmp_path / "pids"
    return dict(sent=sent, logs=logs, cmd=lambda mode: [sys.executable, str(worker), mode, str(pids)], pids=pids)


def events(env, name):
    return [kw for ev, kw in env["logs"] if ev == name]


async def wait_for(cond, s=8.0):
    for _ in range(int(s * 20)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def alive(pid):
    import os
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_voiced_sentence_clears_pending(env):
    async def run():
        t = S.TtsProcess(env["cmd"]("ok"))
        await t.start()
        await asyncio.wait_for(t.ready.wait(), 8)
        await t.put({"ep": 1, "text": "你好。", "say": "你好", "turn": 0})
        assert await wait_for(lambda: not t.pending)
        await t.stop()
        assert t.proc.returncode is not None
    asyncio.run(run())
    assert not events(env, "mouth_watchdog")


class QuietSession:
    def __init__(self):
        self.quiet = []

    async def send_client_content(self, turns=None, turn_complete=True):
        assert turn_complete is False  # context only: she must not answer it
        self.quiet += [p.text for c in turns for p in c.parts]


def test_watchdog_restarts_hung_worker_and_captions(env):
    async def run():
        t = S.TtsProcess(env["cmd"]("hang"))
        await t.start()
        await asyncio.wait_for(t.ready.wait(), 8)
        first = t.proc
        await t.put({"ep": 1, "text": "這句卡住了。", "say": "這句卡住了", "turn": 3})
        assert await wait_for(lambda: events(env, "mouth_watchdog"))
        assert await wait_for(lambda: t.ready.is_set() and t.proc is not first)
        assert first.returncode is not None  # old one exited before the new one was started
        await t.stop()
    S.state["act"] = S.Activation.__new__(S.Activation)
    S.state["act"].lineage = "L1"
    S.state["act"].session = sess = QuietSession()
    S.pending_notices.clear()
    try:
        asyncio.run(run())
        # she knows why, as context only:  a normal notice was read out word for word
        assert any("嘴巴" in m and "自動重啟" in m for m in sess.quiet) and not S.pending_notices
    finally:
        S.state["act"] = None
        S.pending_notices.clear()
    assert {"type": "reply", "text": "這句卡住了。", "turn": 3} in env["sent"]
    assert any(m["type"] == "notice" and "卡住" in m["text"] for m in env["sent"])
    pids = [int(x) for x in env["pids"].read_text().split()]
    assert len(pids) == 2 and not any(alive(p) for p in pids)


def test_new_epoch_drops_pending_no_watchdog(env):
    async def run():
        t = S.TtsProcess(env["cmd"]("hang"))
        await t.start()
        await asyncio.wait_for(t.ready.wait(), 8)
        await t.put({"ep": 1, "text": "會被插話。", "say": "會被插話", "turn": 0})
        S.state["ep"] = 2
        await t.put({"ep": 2})
        await asyncio.sleep(2.5)
        await t.stop()
    asyncio.run(run())
    assert not events(env, "mouth_watchdog")


def test_gives_up_after_three_restarts_without_ready(env):
    async def run():
        t = S.TtsProcess(env["cmd"]("never_ready"))
        await t.start()
        assert await wait_for(lambda: t.given_up, 15)
        await t.put({"ep": 1, "text": "只剩字幕。", "say": "只剩字幕", "turn": 1})
        await t.stop()
    asyncio.run(run())
    assert len(events(env, "mouth_give_up")) == 1
    assert {"type": "reply", "text": "只剩字幕。", "turn": 1} in env["sent"]
    assert len(env["pids"].read_text().split()) == 3


def test_stop_then_start(env):
    async def run():
        t = S.TtsProcess(env["cmd"]("ok"))
        await t.start()
        await asyncio.wait_for(t.ready.wait(), 8)
        p1 = t.proc
        await t.stop()
        assert p1.returncode is not None and not t.ready.is_set()
        await asyncio.sleep(1.5)
        assert t.proc is p1  # no auto-restart after stop
        await t.start()
        await asyncio.wait_for(t.ready.wait(), 8)
        assert t.proc is not p1
        await t.stop()
    asyncio.run(run())
    assert len(events(env, "unload")) == 2


def test_watchdog_restarts_that_reach_ready_never_add_up_to_give_up(env):
    """Code review: each hang→restart→ready must start the count again (MOUTH_GIVE_UP = restarts in a row without ready)."""
    async def run():
        t = S.TtsProcess(env["cmd"]("hang"))
        await t.start()
        for i in range(S.MOUTH_GIVE_UP + 1):
            await asyncio.wait_for(t.ready.wait(), 8)
            await t.put({"ep": 1, "text": f"第{i}句。", "say": f"第{i}句", "turn": i})
            assert await wait_for(lambda: len(events(env, "mouth_watchdog")) == i + 1)
        await asyncio.wait_for(t.ready.wait(), 8)
        assert not t.given_up
        await t.stop()
    asyncio.run(run())
    assert not events(env, "mouth_give_up")


def test_restart_after_give_up_runs_one_watchdog(env):
    async def run():
        t = S.TtsProcess(env["cmd"]("never_ready"))
        await t.start()
        assert await wait_for(lambda: t.given_up, 15)
        old = t.dog
        t.cmd = env["cmd"]("ok")
        await t.start()
        await asyncio.sleep(0)
        assert old.cancelled() or old.done()
        await t.stop()
    asyncio.run(run())


def test_loading_mouth_says_so_once_and_tells_her(monkeypatch):
    """「你是不是把小妹的聲音又關掉了？」: while the mouth loads, the first captioned sentence carries one notice."""
    sent = []

    async def fake_send(o):
        sent.append(o)
    monkeypatch.setattr(S, "send", fake_send)
    sess = QuietSession()
    monkeypatch.setitem(S.state, "act", type("A", (), {"lineage": "L1", "session": sess})())
    monkeypatch.setattr(S, "pending_notices", [])

    async def go():
        t = S.TtsProcess([])
        for text in ("我看一下喔～", "現在沒有工作在跑。"):
            await t.put({"say": True, "text": text, "ep": S.state["ep"]})
        await asyncio.sleep(0)  # let the quiet send run
    asyncio.run(go())
    notices = [o["text"] for o in sent if o["type"] == "notice"]
    assert len(notices) == 1 and "聲音還在準備" in notices[0]
    assert [o["text"] for o in sent if o["type"] == "reply"] == ["我看一下喔～", "現在沒有工作在跑。"]
    assert len(sess.quiet) == 1 and "還在載入" in sess.quiet[0] and S.pending_notices == []


def test_first_clause_in_a_cold_voice_gets_extra_watchdog_time():
    """the first V4 clause (not warmed) took >10 s and the watchdog killed the mouth."""
    class Stdin:
        def write(self, b):
            pass

        async def drain(self):
            pass

    async def go():
        t = S.TtsProcess([])
        t.proc = type("P", (), {"returncode": None, "stdin": Stdin()})()
        t.ready.set()
        t.spoken = {("dots", "sweetb")}
        await t.put({"ep": S.state["ep"], "text": "好。", "say": "好", "voice": "p1", "engine": "dots"})
        cold = t._limit()
        t.pending.clear()
        await t.put({"ep": S.state["ep"], "text": "好。", "say": "好", "voice": "p1", "engine": "dots"})
        return cold, t._limit()
    cold, warm = asyncio.run(go())
    assert cold == S.MOUTH_WATCHDOG_S + S.MOUTH_COLD_EXTRA_S and warm == S.MOUTH_WATCHDOG_S


def test_an_echoed_system_notice_is_never_voiced(monkeypatch):
    sent, put = [], []

    async def fake_send(o):
        sent.append(o)

    async def fake_put(o):
        put.append(o)
    monkeypatch.setattr(S, "send", fake_send)
    monkeypatch.setattr(S, "tts", type("T", (), {"put": staticmethod(fake_put)})())
    asyncio.run(S.speak("[系統通知] 你的嘴巴剛剛卡住，系統已自動重啟。"))
    assert put == [] and sent and sent[0]["type"] == "reply"
