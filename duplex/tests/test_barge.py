"""Voiceprint barge-in: a low score on 0.8 s is rechecked on 1.2 s and 1.6 s before giving up (no Gemini, fake model)."""
import asyncio
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as S  # noqa: E402


class FakeVP:
    """Score depends on how many seconds of audio it gets, like the real CAM++ on the user's voice."""

    def __init__(self, by_window):
        self.by_window = by_window
        self.windows = []

    def embed(self, x):
        w = round(len(x) / 16000, 1)
        self.windows.append(w)
        s = self.by_window[w]
        return np.array([s, np.sqrt(1 - s * s)], dtype="float32")

    def save_wav16(self, path, a):
        Path(path).write_bytes(b"x")


@pytest.fixture
def run(tmp_path, monkeypatch):
    events, cuts = [], []

    async def fake_cut(turn, reason):
        cuts.append(reason)
        S.state["ep"] += 1

    async def no_sleep(_):
        return None

    monkeypatch.setattr(S, "log", lambda e, **kw: events.append((e, kw)))
    monkeypatch.setattr(S, "cut_her", fake_cut)
    monkeypatch.setattr(S, "BARGE_CLIPS", tmp_path / "clips")
    monkeypatch.setattr(S.asyncio, "sleep", no_sleep)
    monkeypatch.setitem(S.state, "mic", bytearray(2 * 16000 * 2))
    monkeypatch.setitem(S.state, "ep", 7)

    def go(by_window, before=None):
        vp = FakeVP(by_window)
        monkeypatch.setattr(S, "vp_model", (vp, np.array([1.0, 0.0], dtype="float32")))
        if before:
            before()
        asyncio.run(S.verify_barge({}))
        checks = [kw for e, kw in events if e == "barge_check"]
        return vp, cuts, checks, sorted((tmp_path / "clips").glob("*.wav")) if (tmp_path / "clips").exists() else []
    return go


def test_user_passes_on_first_window_without_recheck(run):
    vp, cuts, checks, clips = run({0.8: 0.45})
    assert vp.windows == [0.8] and cuts == ["voiceprint"]
    assert checks[0]["ok"] and checks[0]["scores"] == [0.45] and len(clips) == 1 and "-ok-" in clips[0].name


def test_gray_score_is_rechecked_on_a_longer_window(run):
    vp, cuts, checks, _ = run({0.8: 0.28, 1.2: 0.41})  #  real miss scored 0.28 on 0.8 s
    assert vp.windows == [0.8, 1.2] and cuts == ["voiceprint"] and checks[0]["window"] == 1.2


def test_other_voice_never_stops_her_even_after_1_6_s(run):
    vp, cuts, checks, clips = run({0.8: 0.10, 1.2: 0.15, 1.6: 0.22})
    assert vp.windows == [0.8, 1.2, 1.6] and cuts == []
    assert not checks[0]["ok"] and checks[0]["scores"] == [0.1, 0.15, 0.22] and "-no-" in clips[0].name


def test_already_stopped_while_waiting_does_not_cut_again(run, monkeypatch):
    async def stop_meanwhile(_):  # keyword stop / new connection lands during the wait
        S.state["ep"] += 1

    vp, cuts, checks, clips = run({0.8: 0.9}, before=lambda: monkeypatch.setattr(S.asyncio, "sleep", stop_meanwhile))
    assert vp.windows == [] and cuts == [] and checks == [] and clips == []


def test_clip_folder_keeps_only_the_latest(run, monkeypatch):
    monkeypatch.setattr(S, "BARGE_CLIPS_KEEP", 2)
    for i in range(4):
        monkeypatch.setattr(S.time, "strftime", lambda fmt, i=i: f"2026111{i}-000000")
        *_, clips = run({0.8: 0.5})
    assert [c.name[:8] for c in clips] == ["20261112", "20261113"]


def speech(seconds, loud_from=0.0):
    """16 kHz int16 mic audio: silence, then a voice-level tone from loud_from seconds on."""
    t = np.arange(int(seconds * 16000)) / 16000
    x = np.where(t >= loud_from, 0.05 * np.sin(2 * np.pi * 220 * t), 0.0)
    return bytearray((x * 32767).astype("<i2").tobytes())


def test_cough_scoring_just_over_the_threshold_does_not_stop_her(run):
    vp, cuts, checks, clips = run({0.8: 0.306})  # : cough 0.306, sound already over → quiet mic
    assert cuts == [] and not checks[0]["ok"] and checks[0]["held"] == "stopped" and "-no-" in clips[0].name


def test_borderline_score_stops_her_when_he_keeps_talking(run, monkeypatch):
    vp, cuts, checks, _ = run({0.8: 0.31}, before=lambda: monkeypatch.setitem(S.state, "mic", speech(2.0)))
    assert cuts == ["voiceprint"] and checks[0]["held"] == "talking"


def test_short_burst_then_quiet_is_a_cough(run, monkeypatch):
    burst = speech(0.5) + bytearray(int(0.6 * 16000) * 2)  # 0.5 s of sound, then 0.6 s of silence
    vp, cuts, checks, _ = run({0.8: 0.316}, before=lambda: monkeypatch.setitem(S.state, "mic", burst))
    assert cuts == [] and checks[0]["held"] == "stopped"


def test_clear_match_still_stops_her_at_once(run):
    vp, cuts, checks, _ = run({0.8: 0.40})  # quiet mic, but the score is sure
    assert cuts == ["voiceprint"] and "held" not in checks[0]


def test_turn_gate_threshold_is_lower_for_short_sentences(monkeypatch):
    """a 0.2 score passes a short 「好」 (his short words score as low as 0.17) but not a long sentence;
    no voiceprint loaded → None (let it through)."""
    vp = type("VP", (), {"embed": staticmethod(lambda x: np.array([0.2, 0.0], dtype="float32"))})
    audio = lambda s: np.zeros(int(s * 16000), dtype="<i2").tobytes()  # noqa: E731
    monkeypatch.setattr(S, "vp_model", None)
    assert asyncio.run(S.speaker_score(audio(0.5))) is None
    monkeypatch.setattr(S, "vp_model", (vp, np.array([1.0, 0.0], dtype="float32")))
    ok_short, _ = asyncio.run(S.speaker_score(audio(0.5)))
    ok_long, score = asyncio.run(S.speaker_score(audio(2.0)))
    assert ok_short and not ok_long and abs(score - 0.2) < 1e-6
