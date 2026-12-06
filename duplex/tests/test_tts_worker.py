"""Runaway protection and barge-in staleness of the TTS worker, with a fake engine (no MLX)."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tts_worker  # noqa: E402
from common import max_audio_s  # noqa: E402

SR = 24000


class FakeEngine:
    sr = SR

    def __init__(self, durations):
        self.durations, self.calls = list(durations), 0

    def synth(self, text, seed):
        d = self.durations[min(self.calls, len(self.durations) - 1)]
        self.calls += 1
        return (0.3 * np.sin(np.arange(int(d * SR)) * 0.05)).astype("float32")


def _no_filler(monkeypatch):
    monkeypatch.setattr(tts_worker.ttsd, "cut_filler", lambda a, sr: a)
    monkeypatch.setattr(tts_worker.ttsd, "clean_tail", lambda a, sr: a)


def test_normal_clause_is_returned(monkeypatch):
    _no_filler(monkeypatch)
    a, cap = tts_worker.synthesize(FakeEngine([3.0]), "好啊我來看", 1)
    assert cap is None and a.size


def test_failed_filler_cut_retries_with_filler_not_without(monkeypatch):
    """Real log: no pause found before the filler (4–35% of samples depending on the voice) → the old code
    re-synthesized WITHOUT the filler, which clips the last character ("進度" → 度 half-spoken). Re-roll WITH the
    filler instead; only after 3 failed cuts fall back to no filler."""
    texts = []

    class Spy(FakeEngine):
        def synth(self, text, seed):
            texts.append(text)
            return super().synth(text, seed)

    cuts = iter([None, None, "ok"])
    monkeypatch.setattr(tts_worker.ttsd, "clean_tail", lambda a, sr: a)
    monkeypatch.setattr(tts_worker.ttsd, "cut_filler", lambda a, sr: None if (c := next(cuts)) is None else a)
    a, cap = tts_worker.synthesize(Spy([2.0]), "我來看進度", 1)
    assert a is not None and cap is None
    assert len(texts) == 3 and all(t.endswith(tts_worker.ttsd.FILLER) for t in texts)


def test_all_filler_cuts_fail_falls_back_to_no_filler(monkeypatch):
    texts = []

    class Spy(FakeEngine):
        def synth(self, text, seed):
            texts.append(text)
            return super().synth(text, seed)

    monkeypatch.setattr(tts_worker.ttsd, "clean_tail", lambda a, sr: a)
    monkeypatch.setattr(tts_worker.ttsd, "cut_filler", lambda a, sr: None)
    a, cap = tts_worker.synthesize(Spy([2.0]), "我來看進度", 1)
    assert a is not None and len(texts) == 4 and not texts[-1].endswith(tts_worker.ttsd.FILLER)


def test_runaway_then_retry_ok(monkeypatch):
    _no_filler(monkeypatch)
    text = "好啊我來看"
    eng = FakeEngine([max_audio_s(text) + 1, 1.0])
    a, cap = tts_worker.synthesize(eng, text, 1)
    assert cap is None and a is not None and eng.calls == 2


def test_runaway_twice_is_skipped(monkeypatch):
    _no_filler(monkeypatch)
    text = "好啊我來看"
    a, cap = tts_worker.synthesize(FakeEngine([max_audio_s(text) + 1]), text, 1)
    assert a is None and cap == max_audio_s(text)


def test_worker_emits_skip_and_drops_stale(monkeypatch):
    _no_filler(monkeypatch)
    out = []
    w = tts_worker.Worker(FakeEngine([99]), out.append)
    w.feed({"ep": 1, "text": "好啊我來看"})
    w.feed({"ep": 2})  # barge-in before the job ran: stale
    w.feed({"ep": 2, "text": "再說一次"})
    w.jobs.put(None)
    w.run()
    assert [o["text"] for o in out] == ["再說一次"] and out[0]["skip"] == "runaway"


def test_worker_voices_say_but_captions_text(monkeypatch):
    _no_filler(monkeypatch)
    said = []

    class Spy(FakeEngine):
        def synth(self, text, seed):
            said.append(text)
            return super().synth(text, seed)

    out = []
    w = tts_worker.Worker(Spy([1.0]), out.append)
    w.feed({"ep": 1, "text": "嗯嗯，", "say": "嗯，", "turn": 3})
    w.jobs.put(None)
    w.run()
    assert said[0].startswith("嗯，") and "嗯嗯" not in said[0] and out[0]["text"] == "嗯嗯，" and out[0]["turn"] == 3


def _scores(*vals):
    it = iter(vals)
    return lambda a: next(it)


def test_gate_retries_until_similar_enough(monkeypatch):
    _no_filler(monkeypatch)
    eng = FakeEngine([3.0])
    audio, cap, info = tts_worker.synthesize_gated(eng, "好啊我來看", 1, _scores(0.30, 0.50, 0.90), min_sim=0.75, tries=3)
    assert cap is None and audio is not None
    assert info == {"sim": 0.90, "tries": 3}


def test_gate_stops_at_first_good_sample(monkeypatch):
    _no_filler(monkeypatch)
    eng = FakeEngine([3.0])
    _, _, info = tts_worker.synthesize_gated(eng, "好啊我來看", 1, _scores(0.80), min_sim=0.75, tries=3)
    assert info == {"sim": 0.80, "tries": 1} and eng.calls == 1


def test_gate_gives_best_when_none_reach_threshold(monkeypatch):
    _no_filler(monkeypatch)
    eng = FakeEngine([3.0])
    audio, _, info = tts_worker.synthesize_gated(eng, "好啊我來看", 1, _scores(0.40, 0.70, 0.55), min_sim=0.75, tries=3)
    assert audio is not None and info == {"sim": 0.70, "tries": 3}  # best of three, never silence


def test_gate_skips_very_short_audio(monkeypatch):
    """Real log: "嗯嗯，" scored 0.05 and "困擾了，" 0.10 (CAM++ is unreliable under ~2 s), so the gate
    re-rolled 3x (+2.5 s) for nothing. Short clips are accepted as they come."""
    _no_filler(monkeypatch)
    eng = FakeEngine([0.7])
    called = []
    audio, _, info = tts_worker.synthesize_gated(eng, "嗯嗯，", 1, lambda a: called.append(1) or 0.05)
    assert audio is not None and called == [] and eng.calls == 1
    assert info == {"sim": None, "tries": 1}


def test_gate_off_without_scorer(monkeypatch):
    _no_filler(monkeypatch)
    audio, cap, info = tts_worker.synthesize_gated(FakeEngine([3.0]), "好啊我來看", 1, None)
    assert audio is not None and info == {"sim": None, "tries": 1}


def test_gate_runaway_still_skips(monkeypatch):
    _no_filler(monkeypatch)
    text = "好啊我來看"
    audio, cap, info = tts_worker.synthesize_gated(FakeEngine([max_audio_s(text) + 1]), text, 1, _scores(0.9))
    assert audio is None and cap == max_audio_s(text)


def test_worker_reports_sim_and_tries(monkeypatch):
    _no_filler(monkeypatch)
    out = []
    w = tts_worker.Worker(FakeEngine([3.0]), out.append, scorer=lambda voice: _scores(0.2, 0.9))
    w.feed({"ep": 1, "text": "好啊我來看"})
    w.jobs.put(None)
    w.run()
    assert out[0]["sim"] == 0.9 and out[0]["tries"] == 2


class FakeBreeze(FakeEngine):
    filler = False  # Breeze doesn't clip the last character: no filler trick

    def __init__(self, durations):
        super().__init__(durations)
        self.texts = []

    def synth(self, text, seed):
        self.texts.append(text)
        return super().synth(text, seed)


def test_breeze_engine_skips_filler_and_uses_its_own_reference():
    eng = FakeBreeze([3.0])
    a, cap = tts_worker.synthesize(eng, "我來看進度。", 1)
    assert a is not None and eng.texts == ["我來看進度。"]  # no 好。 appended


def test_job_engine_selects_engine_and_applies_voice_refs(monkeypatch):
    _no_filler(monkeypatch)
    qwen, breeze = FakeEngine([3.0]), FakeBreeze([3.0])
    out = []
    w = tts_worker.Worker(qwen, out.append, engines={"qwen": qwen, "breeze": breeze})
    w.feed({"ep": 1, "text": "好啊我來看", "engine": "breeze", "voice": "sweetb"})
    w.feed({"ep": 1, "text": "再來一句", "engine": "qwen", "voice": "lively"})
    w.jobs.put(None)
    w.run()
    assert breeze.texts and qwen.calls >= 1
    assert breeze.ref.endswith("sweetb-src.wav") and "Hi" in breeze.ref_text  # Breeze: short anchor
    assert qwen.ref.endswith("lively-long.wav")  # Qwen3: stitched long reference
    assert len(out) == 2


def test_job_voice_swaps_reference_and_unknown_keeps_current(monkeypatch):
    _no_filler(monkeypatch)
    eng = FakeEngine([3.0])
    w = tts_worker.Worker(eng, lambda o: None)
    w.use_voice("sweetb")
    assert eng.ref.endswith("sweetb-long.wav") and "第三頁" in eng.ref_text
    w.use_voice("no-such-voice")
    w.use_voice(None)
    assert eng.ref.endswith("sweetb-long.wav")


def _speech(sec):
    return (0.3 * np.sin(np.arange(int(sec * SR)) * 0.05)).astype("float32")


def _silence(sec):
    return np.zeros(int(sec * SR), dtype="float32")


def test_filler_cut_ignores_trailing_silence():
    """Real failure: "<sentence> 好。" followed by trailing silence; the old cut landed in the trailing
    silence AFTER 好, so a stray 好 was spoken. The cut must land in the pause BEFORE 好."""
    sentence, pause, hao, tail = 1.5, 0.3, 0.3, 0.5
    a = np.concatenate([_speech(sentence), _silence(pause), _speech(hao), _silence(tail)])
    cut = tts_worker.cut_filler_safe(a, SR)
    assert cut is not None
    assert sentence - 0.05 <= cut.size / SR <= sentence + pause, cut.size / SR


def test_filler_cut_returns_none_without_pause():
    assert tts_worker.cut_filler_safe(_speech(2.0), SR) is None


def test_dots_engine_uses_the_short_anchor_like_breeze(monkeypatch):
    _no_filler(monkeypatch)
    qwen, dots = FakeEngine([3.0]), FakeBreeze([3.0])
    w = tts_worker.Worker(qwen, lambda o: None, engines={"qwen": qwen, "dots": dots})
    w.feed({"ep": 1, "text": "好啊我來看", "engine": "dots", "voice": "sweetb"})
    w.jobs.put(None)
    w.run()
    assert dots.texts and dots.ref.endswith("sweetb-src.wav") and "Hi" in dots.ref_text


class SilentThenSpeaks(FakeBreeze):
    """First take is silence (dots on a symbol-heavy clause), second take speaks."""

    def synth(self, text, seed):
        a = super().synth(text, seed)
        return np.zeros_like(a) if self.calls == 1 else a


def test_silent_take_is_rerolled_not_played(monkeypatch):
    _no_filler(monkeypatch)
    e = SilentThenSpeaks([1.0])
    a, cap = tts_worker.synthesize(e, "（笑）好啊", 1)
    assert a is not None and np.abs(a).max() > 0.1 and e.calls == 2


def test_too_quiet_rules():
    speech = (0.3 * np.sin(np.arange(SR) * 0.05)).astype("float32")  # 1 s of sound
    assert tts_worker.too_quiet("好啊", np.zeros(SR, "float32"), SR)  # silence
    assert tts_worker.too_quiet("一二三四五六七八九十一二三四五六七八九十", speech[: SR // 10], SR)  # 0.1 s for 20 chars
    assert not tts_worker.too_quiet("一二三四五", speech, SR)  # 5 chars in 1 s: normal speed (target 4.3/s)
    assert not tts_worker.too_quiet("！？", speech[: SR // 10], SR)  # nothing to say: only the peak check


def test_clause_that_raises_is_skipped_and_worker_keeps_going(monkeypatch):
    _no_filler(monkeypatch)

    class Boom(FakeBreeze):
        def synth(self, text, seed):
            if "壞" in text:
                raise RuntimeError("bad patch")
            return super().synth(text, seed)

    out = []
    e = Boom([1.0])
    w = tts_worker.Worker(e, out.append, engines={"breeze": e})
    w.feed({"ep": 1, "text": "壞掉的句子"})
    w.feed({"ep": 1, "text": "好的句子"})
    w.jobs.put(None)
    w.run()
    assert out[0]["skip"].startswith("error: RuntimeError") and out[0]["ep"] == 1
    assert "wav" in out[1] and out[1]["text"] == "好的句子"


class _FakeDotsModel:
    def __init__(self, private=True):
        self.calls, self.loads = [], 0
        if private:
            outer = self

            class G:
                sample_rate = 48000

                def _load_reference(self, path, reference_sample_rate=None):
                    outer.loads += 1
                    return "wave:" + path

            self._generator = G()

    def generate(self, text, **kw):
        self.calls.append(kw)

        class Out:
            sample_rate = 48000
            waveform = np.ones(4800, "float32") * 0.5

        return Out()


def _dots(model):
    pytest.importorskip("scipy")  # DotsEngine resamples with scipy: present in the voice venv, not in duplex-venv
    e = tts_worker.DotsEngine.__new__(tts_worker.DotsEngine)
    e.model, e.ref, e.ref_text, e._ref_wave = model, "a.wav", "hi", {}
    return e


def test_dots_resamples_reference_once_and_outputs_24k():
    m = _FakeDotsModel()
    e = _dots(m)
    a = e.synth("好", 1)
    e.synth("好", 2)
    assert m.loads == 1 and m.calls[0]["reference_audio"] == "wave:a.wav" and m.calls[0]["reference_sample_rate"] == 48000
    assert a.size == 2400  # 0.1 s at 24 kHz


def test_dots_1step_checkpoint_is_run_with_exactly_one_step():
    m = _FakeDotsModel()
    e = _dots(m)
    e.synth("好", 1)
    e.steps = 1  # what __init__ sets when the converted 1-step model is on disk
    e.synth("好", 2)
    assert [c["solver_steps"] for c in m.calls] == [None, 1]


def test_dots_falls_back_to_the_file_path_without_the_private_api():
    m = _FakeDotsModel(private=False)
    e = _dots(m)
    e.synth("好", 1)
    assert m.calls[0]["reference_audio"] == "a.wav" and m.calls[0]["reference_sample_rate"] is None


# ---- Breeze loaded on demand, fall back to dots, previews ----
class LazyBreeze(FakeBreeze):
    def __init__(self, durations, fail=False):
        super().__init__(durations)
        self.loaded, self.fail, self.seen = False, fail, []

    def load(self):
        self.loaded = True
        return 4.2

    def unload(self):
        self.loaded = False

    def synth(self, text, seed):
        self.load()
        self.seen.append(text)
        if self.fail:
            raise RuntimeError("metal oom")
        return super().synth(text, seed)


def _pair(fail=False):
    dots, breeze = FakeBreeze([3.0]), LazyBreeze([3.0], fail=fail)
    out = []
    w = tts_worker.Worker(breeze, out.append, engines={"breeze": breeze, "dots": dots})
    return w, dots, breeze, out


def test_breeze_failure_is_said_by_dots(monkeypatch):
    _no_filler(monkeypatch)
    w, dots, breeze, out = _pair(fail=True)
    w.feed({"ep": 1, "text": "壞了，我再看一下好嗎", "engine": "breeze"})
    w.jobs.put(None)
    w.run()
    assert dots.texts == ["壞了，我再看一下好嗎"] and out[0]["engine"] == "dots" and "metal oom" in out[0]["engine_fallback"]


def test_preview_ignores_barge_in_and_always_reports_sim(monkeypatch):
    _no_filler(monkeypatch)
    dots, breeze = FakeBreeze([3.0]), LazyBreeze([3.0])
    out = []
    w = tts_worker.Worker(dots, out.append, engines={"breeze": breeze, "dots": dots},
                          scorer=lambda voice: (lambda a: 0.77))
    w.feed({"ep": 5})
    w.feed({"preview": 9, "ep": 0, "text": "試聽一下這句話好不好聽", "engine": "breeze", "gate": False})
    w.feed({"ep": 5, "text": "對話裡的一句也量一下", "engine": "breeze", "gate": False, "measure": True})
    w.feed({"ep": 5, "text": "這句不用量相似度喔", "engine": "breeze", "gate": False})
    w.jobs.put(None)
    w.run()
    assert w.latest_ep == 5 and out[0]["preview"] == 9 and out[0]["sim"] == 0.77 and "wav" in out[0]
    assert out[1]["sim"] == 0.77 and out[1]["tries"] == 1 and out[2]["sim"] is None


def test_clauses_do_not_clear_the_cache_each_time(monkeypatch):
    """The cache cap bounds the memory; clearing after every clause would only slow the next one (decided )."""
    _no_filler(monkeypatch)
    cleared = []
    monkeypatch.setattr(tts_worker, "_clear_mlx_cache", lambda: cleared.append(1))
    w = tts_worker.Worker(FakeEngine([3.0]), lambda o: None)
    w.feed({"ep": 1, "text": "好啊我來看"})
    w.jobs.put(None)
    w.run()
    assert cleared == []


def test_cache_limit_is_set_once_for_the_whole_process(monkeypatch):
    import types
    seen = []
    core = types.SimpleNamespace(set_cache_limit=lambda n: seen.append(n))
    monkeypatch.setitem(sys.modules, "mlx", types.SimpleNamespace(core=core))
    monkeypatch.setitem(sys.modules, "mlx.core", core)
    monkeypatch.setattr(tts_worker, "MLX_CACHE_MB", 2048)
    tts_worker._limit_mlx_cache()
    assert seen == [2048 * 1024 * 1024]


def test_only_the_default_and_the_voice_in_use_are_warmed(monkeypatch):
    """warming all 12 menu voices doubled the mouth's load (60 → 125 s)."""
    monkeypatch.setenv("DUPLEX_WARM_VOICE", "warm")
    assert tts_worker.warm_voices() == [tts_worker.voices.DEFAULT, "warm"]
    monkeypatch.setenv("DUPLEX_WARM_VOICE", "nope")
    assert tts_worker.warm_voices() == [tts_worker.voices.DEFAULT]
