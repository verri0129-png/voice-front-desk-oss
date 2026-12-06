"""A reply's first fragment is voiced at once (no waiting for punctuation) and without the similarity re-roll;
later fragments still wait for a clause end and keep the re-roll."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as S  # noqa: E402
from google.genai import types  # noqa: E402


class FakeTTS:
    def __init__(self):
        self.jobs = []

    async def put(self, job):
        self.jobs.append(job)


def _delta(text):
    return types.LiveServerMessage(server_content=types.LiveServerContent(
        output_transcription=types.Transcription(text=text)))


def test_first_fragment_spoken_at_once_without_gate(monkeypatch):
    tts = FakeTTS()
    monkeypatch.setattr(S, "tts", tts)
    turn = {"drop": False}

    async def go():
        buf = await S.handle(_delta("好～這是因為待命席是讓你"), turn, "")
        assert [j["text"] for j in tts.jobs] == ["好～這是因為待命席是讓你"] and tts.jobs[0]["gate"] is False
        buf = await S.handle(_delta("知道誰在"), turn, buf)
        assert len(tts.jobs) == 1 and buf == "知道誰在"  # later fragments wait for a clause end
        buf = await S.handle(_delta("等你，"), turn, buf)
        assert tts.jobs[1]["text"] == "知道誰在等你，" and tts.jobs[1]["gate"] is True

    asyncio.run(go())


def test_short_first_fragment_waits(monkeypatch):
    tts = FakeTTS()
    monkeypatch.setattr(S, "tts", tts)
    turn = {"drop": False}
    buf = asyncio.run(S.handle(_delta("好～"), turn, ""))
    assert tts.jobs == [] and buf == "好～"
