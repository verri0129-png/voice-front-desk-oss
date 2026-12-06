"""TTS worker, text pipeline: every clause at about the same speed (re-roll a far-too-slow clause, then stretch).
Fake engine, no MLX."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pace  # noqa: E402
import tts_worker  # noqa: E402

SR = 24000
TEXT = "好呀那我們週末一起去看展覽你來決定時間就好囉"  # 21 units


class Engine:
    sr, filler = SR, False  # like Breeze

    def __init__(self, durations):
        self.durations, self.calls = list(durations), 0

    def synth(self, text, seed):
        d = self.durations[min(self.calls, len(self.durations) - 1)]
        self.calls += 1
        return (0.3 * np.sin(np.arange(int(d * SR)) * 0.05)).astype("float32")


def run_job(monkeypatch, durations, **job):
    monkeypatch.setattr(tts_worker.ttsd, "clean_tail", lambda a, sr: a)
    out, eng = [], Engine(durations)
    w = tts_worker.Worker(eng, out.append)
    w.use_voice = lambda name: None
    w.feed({"ep": 1, "text": TEXT, "pace": True, **job})
    w.jobs.put(None)
    w.run()
    return out[0], eng


def test_slow_clause_is_rerolled_then_stretched(monkeypatch):
    msg, eng = run_job(monkeypatch, [8.0, 8.0, 7.0])  # 2.6, 2.6, 3.0 units/s: all far below the target
    assert eng.calls == 3 and msg["rerolls"] == 2 and msg["factor"] > 1.2


def test_good_reroll_is_kept_and_not_stretched(monkeypatch):
    msg, eng = run_job(monkeypatch, [8.0, 21 / pace.TARGET])
    assert eng.calls == 2 and msg["rerolls"] == 1 and msg["factor"] == 1.0


def test_first_clause_is_never_rerolled(monkeypatch):
    msg, eng = run_job(monkeypatch, [8.0, 4.4], gate=False)
    assert eng.calls == 1 and msg["rerolls"] == 0 and msg["factor"] > 1.2  # stretched instead


def test_on_target_clause_is_untouched(monkeypatch):
    msg, eng = run_job(monkeypatch, [21 / pace.TARGET])
    assert eng.calls == 1 and msg["factor"] == 1.0


def test_pace_off_leaves_audio_alone(monkeypatch):
    msg, eng = run_job(monkeypatch, [8.0], pace=False)
    assert "factor" not in msg and eng.calls == 1


def test_stretch_failure_still_says_the_clause(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("ffmpeg gone")
    monkeypatch.setattr(pace, "stretch", boom)
    msg, _ = run_job(monkeypatch, [8.0], gate=False)
    assert "pace_error" in msg and msg["wav"]


def test_engine_that_opts_out_is_never_stretched(monkeypatch):
    """dots: atempo on its clauses was heard as jitter, so an engine with even_pace False is left alone."""
    monkeypatch.setattr(Engine, "even_pace", False, raising=False)
    msg, eng = run_job(monkeypatch, [8.0])
    assert "factor" not in msg and eng.calls == 1


def test_dots_opts_out_by_default():
    assert tts_worker.DotsEngine.even_pace is False and getattr(tts_worker.BreezeEngine, "even_pace", True) is True
