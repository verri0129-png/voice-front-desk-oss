"""停用即卸載: no /ws connection for RESUME_WINDOW_S → mouth and brain unloaded; a connection loads them."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as S  # noqa: E402
import textpipe  # noqa: E402
from brain.breaker import Breaker  # noqa: E402


class FakeMouth:
    def __init__(self):
        self.ready, self.calls = asyncio.Event(), []

    async def start(self):
        self.calls.append("start")

    async def stop(self):
        self.calls.append("stop")
        await asyncio.sleep(0.05)  # an unload takes a while


def setup(monkeypatch, brain_has=None):
    calls, logs = [], []
    monkeypatch.setattr(S, "local_brain", lambda path="/health", body=None:
                        calls.append(path) or {"brain": brain_has, "parked": path == "/unload"})
    monkeypatch.setattr(S, "tts", FakeMouth())
    monkeypatch.setattr(S, "RESUME_WINDOW_S", 0.1)
    monkeypatch.setattr(S, "log", lambda e, **k: logs.append((e, k)))
    async def nothing(*a, **k):
        pass
    monkeypatch.setattr(S, "send_models", nothing)
    monkeypatch.setattr(S, "LIFE", {"timer": None, "on": False, "mu": asyncio.Lock()})
    monkeypatch.setattr(textpipe, "BREAKER", Breaker())
    monkeypatch.setitem(S.state, "ws", None)
    return calls, logs


def test_no_connection_unloads_mouth_and_brain(monkeypatch):
    calls, logs = setup(monkeypatch)
    async def go():
        S.LIFE["on"] = True
        S.deactivate_later()
        await asyncio.sleep(0.3)
    asyncio.run(go())
    assert S.tts.calls == ["stop"] and calls == ["/unload"]
    assert [e for e, _ in logs] == ["deactivate", "unload"] and not S.LIFE["on"]


def test_reconnect_within_the_window_keeps_everything(monkeypatch):
    calls, logs = setup(monkeypatch, brain_has="qwenpaw")
    async def go():
        S.LIFE["on"] = True
        S.deactivate_later()
        await asyncio.sleep(0.05)
        S.state["ws"] = object()
        await S.activate()
        await asyncio.sleep(0.2)
    asyncio.run(go())
    assert "stop" not in S.tts.calls and "/unload" not in calls
    assert not [e for e, _ in logs if e in ("deactivate", "activate")]


def test_connect_after_unload_loads_brain_then_mouth_and_probes_at_once(monkeypatch):
    calls, logs = setup(monkeypatch)  # the brain answers /load with nothing loaded yet
    async def go():
        await S.activate()
    asyncio.run(go())
    assert calls == ["/load"] and S.tts.calls == ["start"]
    assert [e for e, _ in logs] == ["activate"]
    assert not textpipe.BREAKER.use_local() and textpipe.BREAKER.probe_due()


def test_reconnect_during_unload_waits_then_loads_again(monkeypatch):
    calls, logs = setup(monkeypatch)
    async def go():
        S.LIFE["on"] = True
        S.deactivate_later()
        await asyncio.sleep(0.12)  # the unload has started (the fake stop takes 0.05 s)
        S.state["ws"] = object()
        await S.activate()
    asyncio.run(go())
    assert S.tts.calls == ["stop", "start"] and calls == ["/unload", "/load"]
    assert S.LIFE["on"]


def test_speak_voices_the_cleaned_text_and_captions_an_unreadable_line(monkeypatch):
    """speakclean before the mouth; the caption keeps the original."""
    puts, sent = [], []
    class Mouth:
        async def put(self, obj):
            puts.append(obj)
    async def send(obj):
        sent.append(obj)
    monkeypatch.setattr(S, "tts", Mouth())
    monkeypatch.setattr(S, "send", send)
    asyncio.run(S.speak("請看 **server.py** 的說明。"))
    asyncio.run(S.speak("~/projects/x/y.py:12"))
    assert puts[0]["text"] == "請看 **server.py** 的說明。" and "**" not in puts[0]["say"]
    assert len(puts) == 1 and sent[0]["type"] == "reply" and sent[0]["text"] == "~/projects/x/y.py:12"


def test_code_block_split_across_clauses_is_captioned_not_voiced(monkeypatch):
    """Code review: say keeps fence state per turn; only the line after the block is voiced."""
    puts, sent = [], []
    class Mouth:
        async def put(self, obj):
            puts.append(obj)
    async def send(obj):
        sent.append(obj)
    monkeypatch.setattr(S, "tts", Mouth())
    monkeypatch.setattr(S, "send", send)
    turn = {}
    async def go():
        for clause in ("```python", "print(1)", "```", "好了。"):
            await S.say(clause, turn)
    asyncio.run(go())
    assert [p["text"] for p in puts] == ["好了。"]
    assert [m["text"] for m in sent] == ["```python", "print(1)", "```"] and not turn["fence"]
