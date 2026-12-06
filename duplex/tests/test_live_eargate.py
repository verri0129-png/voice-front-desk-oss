"""Gemini Live hears the audio itself, so the ear gate runs on its transcript when her reply starts: an echo of her
own sentence is neither recorded nor answered; real speech goes through. The text pipeline gates before the model."""
import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as S  # noqa: E402
from google.genai import types  # noqa: E402


class FakeTTS:
    def __init__(self):
        self.jobs = []

    async def put(self, job):
        self.jobs.append(job)


def _reply(text):
    return types.LiveServerMessage(server_content=types.LiveServerContent(
        output_transcription=types.Transcription(text=text)))


def _run(monkeypatch, pipeline, you):
    tts, recorded, notes = FakeTTS(), [], []
    monkeypatch.setattr(S, "tts", tts)
    monkeypatch.setattr(S, "notice_soon", notes.append)

    async def record(role, text, _turn):
        recorded.append((role, text))
    monkeypatch.setattr(S, "record", record)
    now = time.time()
    S.SAID.clear()
    S.SAID.append(("可以啊，你想聊什麼？", now - 2, now + 1))
    act = NS(pipeline=pipeline, superseded=False, pending_confirm={})
    turn = {"drop": False, "act": act, "you_buf": you, "you_t0": now - 1}
    asyncio.run(S.handle(_reply("好～這是因為待命席是讓你"), turn, ""))
    S.SAID.clear()
    return turn, tts.jobs, recorded, notes


def test_live_drops_her_own_echo(monkeypatch):
    turn, jobs, recorded, notes = _run(monkeypatch, "live", "可以啊你想聊什麼")
    assert turn["drop"] is True and jobs == [] and recorded == [] and notes == [S.eargate.ECHO_NOTE]


def test_live_passes_real_speech(monkeypatch):
    turn, jobs, recorded, notes = _run(monkeypatch, "live", "幫我查一下明天的會議")
    assert turn["drop"] is False and recorded == [("you", "幫我查一下明天的會議")] and len(jobs) == 1 and notes == []


def test_text_pipeline_is_not_gated_twice(monkeypatch):
    turn, jobs, recorded, _ = _run(monkeypatch, "text", "可以啊你想聊什麼")  # TextLive already gated it
    assert turn["drop"] is False and recorded == [("you", "可以啊你想聊什麼")]


def test_every_pipeline_has_an_engine():
    assert set(S.ENGINES) == set(S.PIPELINES) and S.PIPELINE in S.PIPELINES
