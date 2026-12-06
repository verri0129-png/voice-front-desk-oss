"""voicebase TTS worker for the duplex service. Run with ~/.local/state/voice-front-desk/venv/bin/python (MLX lives there).

stdin  (one JSON per line): {"ep": n, "text": "..."}  synthesize one clause
                             {"ep": n}                 everything older than n is stale (barge-in)
stdout (one JSON per line): {"ready": true} once loaded
                             {"ep": n, "text": "...", "wav": "<b64 int16 mono>", "sr": 24000, "synth_s": 1.1}
                             {"ep": n, "text": "...", "skip": "runaway", "cap_s": 6.2}   both attempts ran away (or came out silent)
                             {"ep": n, "text": "...", "skip": "error: ..."}             the clause raised; the worker keeps going
Breeze-TTS-2 is loaded only when a job asks for it (engine "breeze") and unloads after BREEZE_IDLE_S without use.
A Breeze job that fails is said by dots instead ("engine_fallback": reason). {"preview": rid, ...} jobs ignore barge-in
and always report "sim"; "measure": true reports "sim" without the re-roll gate.

Reuses ttsd.py as-is (PRONOUNCE, filler-then-cut, head trim, RMS) and its runaway rule: audio at the per-sentence
length cap = runaway → retry once with another seed → still runaway → skip (never play it).
"""
import base64
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # voice-front-desk/: ttsd.py, common.py
import numpy as np  # noqa: E402
import ttsd  # noqa: E402
import pace  # noqa: E402
import voices  # noqa: E402  (sibling module: this file's own folder is first on sys.path)
from common import max_audio_s, tts_text  # noqa: E402

BREEZE_IDLE_S = float(os.environ.get("DUPLEX_BREEZE_IDLE_S", "300"))  # unload Breeze after this long unused
# Freed-buffer cache cap for the whole worker (every engine). MLX keeps freed buffers, so an engine that never clears
# them only grows (: a Breeze worker 16 → 41 GB). NOT a fix for the ~24 GB seen later: that is
# Drama 3's own weights (23.8 GB, mostly already compressed/swapped by macOS), which every clause already clears around.
MLX_CACHE_MB = int(os.environ.get("DUPLEX_TTS_CACHE_MB", "2048"))
PACE_REROLLS = 2  # extra seeds tried for a clause that is far slower than the target speed
# Official dots.tts-mf-1step converted to mlx-speech's layout (one DiT evaluation per audio patch instead of four).
DOTS_1STEP = Path(os.environ.get("DOTS_1STEP_DIR", Path.home() / ".local/state/voice-front-desk/models/dots-tts-1step/mlx-int8"))
def cut_filler_safe(a, sr: int):
    """ttsd.cut_filler, but ignoring silence after the last sound. Otherwise the "last pause" it picks can be the
    trailing silence AFTER the filler 好, which then stays in the audio (stray 好 at the end of a sentence)."""
    hop = int(0.02 * sr)
    n = a.size // hop
    if n < 10:
        return None
    rms = np.sqrt((a[: n * hop].reshape(n, hop) ** 2).mean(1))
    voiced = np.nonzero(rms >= 0.006)[0]
    if not voiced.size:
        return None
    return ttsd.cut_filler(a[: (voiced[-1] + 1) * hop], sr)


def too_quiet(text: str, a, sr: int) -> bool:
    """A take with (almost) nothing said: dots sometimes returns silence for clauses full of symbols, e.g. 「（笑）」
    1 seed in 3 = 0.16 s of silence, a URL 1 in 4 = 4.2 s of silence (review ; 0 of 90 real clauses).
    Voiced time shorter than the text needs at twice the target speed (8.6/s; Breeze draws 1.9-5.7/s, so real speech
    from either engine passes), or no sound at all."""
    if not a.size or float(np.abs(a).max()) < 0.02:
        return True
    return pace.voiced_seconds(a, sr) < pace.units(text) / (2 * pace.TARGET)


def synthesize(engine, text: str, seed: int):
    """Returns (audio, None) on success, or (None, cap_s) when every attempt failed (runaway / no usable audio).

    Qwen3 (engine.filler True) often stops half-way through the LAST character, so a filler "好。" is appended and cut
    off at the pause before it. A sample with no cuttable pause is re-rolled WITH the filler (up to 3 draws); only then
    the no-filler fallback (whose last character may be clipped). Engines that don't clip (Breeze) skip the filler."""
    sr, cap_s = engine.sr, max_audio_s(text)
    if not getattr(engine, "filler", True):
        for attempt in range(2):
            a = engine.synth(tts_text(text), seed + attempt)
            if a.size and a.size / sr < cap_s * 0.95 and not too_quiet(text, a, sr):
                return ttsd.clean_tail(a, sr), None
        return None, cap_s
    for attempt in range(3):
        a = cut_filler_safe(engine.synth(tts_text(text) + ttsd.FILLER, seed + attempt), sr)
        if a is not None and a.size and a.size / sr < cap_s * 0.95:
            return ttsd.clean_tail(a, sr), None
    a = engine.synth(tts_text(text), seed + 3)
    if a.size and a.size / sr < cap_s * 0.95:
        return ttsd.clean_tail(a, sr), None
    return None, cap_s


def synthesize_gated(engine, text: str, seed: int, score=None, min_sim: float = voices.MIN_SIM,
                     tries: int = voices.MAX_TRIES):
    """Quality gate on top of synthesize: a sample whose speaker similarity to the voice's anchor is below
    min_sim is re-rolled with another seed (up to `tries`); if none passes, the best one is used (never silence).
    Returns (audio, cap_s, {"sim", "tries"}); audio None only when the sentence runs away (skip, as before)."""
    best, best_sim, n = None, None, 0
    for n in range(1, (tries if score else 1) + 1):
        a, cap_s = synthesize(engine, text, seed + 7919 * (n - 1))
        if a is None:  # runaway even after its own retry: more seeds won't fix the sentence
            return (best, None, {"sim": best_sim, "tries": n}) if best is not None else (None, cap_s, {"sim": None, "tries": n})
        if score and a.size / engine.sr < voices.MIN_GATE_S:  # too short for a reliable speaker score: accept as is
            return a, None, {"sim": None, "tries": n}
        sim = round(float(score(a)), 3) if score else None
        if best is None or (sim or 0) > (best_sim or 0):
            best, best_sim = a, sim
        if not score or sim >= min_sim:
            break
    return best, None, {"sim": best_sim, "tries": n}


def make_scorer(voice: str):
    """Speaker-similarity scorer against the voice's anchor clip (CAM++, the same model as voiceprint.py)."""
    import voiceprint as vp  # voice-front-desk/voiceprint.py; needs sherpa_onnx (in the voice venv)
    anchor = vp.embed(vp.load_wav16(voices.ANCHORS[voice]))

    def score(a) -> float:
        n = int(len(a) * vp.SR / 24000)
        a16 = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype("float32")
        return float(np.dot(anchor, vp.embed(a16)))

    return score


class Worker:
    def __init__(self, engine, emit, scorer=None, engines=None) -> None:
        """scorer(voice) -> score(audio)->similarity, or None for no gate (cached per voice).
        engines: {"qwen": ..., "breeze": ...}; a job's "engine" picks one (default: `engine`)."""
        self.engine, self.emit = engine, emit
        self.engines = engines or {"qwen": engine}
        self.engine_name = next((k for k, v in self.engines.items() if v is engine), "qwen")
        self.scorer, self._scores = scorer, {}
        self.latest_ep = 0
        self.voice = voices.DEFAULT
        self._applied: dict = {}  # engine name -> voice whose reference is currently loaded on it
        self.jobs: queue.Queue = queue.Queue()
        self.breeze_used = 0.0

    def use_engine(self, name) -> None:
        if name and name in self.engines and name != self.engine_name:
            self.engine, self.engine_name = self.engines[name], name

    def use_voice(self, name) -> None:
        """Swap the reference clip when a job asks for another voice (unknown names keep the current one).
        Each engine has its own reference table (Qwen3: stitched long clip; Breeze and dots: the short anchor)."""
        table = voices.BREEZE_VOICES if self.engine_name in ("breeze", "dots") else voices.VOICES
        if name and name in table:
            self.voice = name
        if self.voice in table and self._applied.get(self.engine_name) != self.voice:
            _, self.engine.ref, self.engine.ref_text = table[self.voice]
            self._applied[self.engine_name] = self.voice

    def feed(self, msg: dict) -> None:
        if msg.get("preview") is None:
            self.latest_ep = max(self.latest_ep, msg["ep"])
        if msg.get("text"):
            self.jobs.put(msg)

    def run(self) -> None:
        while True:
            try:
                job = self.jobs.get(timeout=min(30.0, BREEZE_IDLE_S))
            except queue.Empty:
                self._idle_check()
                continue
            if job is None:
                return
            preview = job.get("preview") is not None
            if not preview and job["ep"] < self.latest_ep:
                continue
            try:
                self._speak(job)
            except Exception as e:  # noqa: BLE001  one bad clause must not kill the worker (all three models reload)
                if preview or job["ep"] >= self.latest_ep:  # a barged-in clause is dropped quietly, as on the normal path
                    self.emit({"ep": job.get("ep"), "text": job["text"], "skip": "error: " + repr(e)[:160],
                               **({"preview": job["preview"]} if preview else {})})
            self._idle_check()

    def _breeze(self):
        b = self.engines.get("breeze")
        return b if b is not None and hasattr(b, "unload") else None

    def _idle_check(self) -> None:
        b = self._breeze()
        if "dots" not in self.engines:  # Breeze is the only mouth (dots failed to load): it stays
            return
        if b is not None and b.loaded and time.time() - self.breeze_used > BREEZE_IDLE_S:
            if self.engine is b:
                self.use_engine("dots")
            b.unload()

    def _score(self):
        if self.voice not in self._scores:
            self._scores[self.voice] = self.scorer(self.voice)
        return self._scores[self.voice]

    def _speak(self, job: dict) -> None:
        t0 = time.time()
        preview = job.get("preview") is not None
        self.use_engine(job.get("engine"))
        self.use_voice(job.get("voice"))
        load_s = None
        if self.engine is self._breeze() and not re.search(r"\w", job.get("say") or job["text"]):
            # a clause that is only "～" or punctuation: Breeze rambles on it (9 s for "～" on )
            self.emit({"ep": job.get("ep"), "text": job["text"], "skip": "nothing to say",
                       **({"preview": job["preview"]} if preview else {})})
            return
        if self.engine is self._breeze():
            if not self.engine.loaded:  # first Breeze sentence since it was unloaded: report the load time
                try:
                    load_s = self.engine.load()
                except Exception:  # noqa: BLE001  synthesize below fails the same way and falls back to dots
                    pass
            self.breeze_used = time.time()
        score = None
        if self.scorer and job.get("gate", True):  # gate False: the reply's first clause, no re-roll
            score = self._score()
        fallback = None
        try:
            a, cap_s, info = synthesize_gated(self.engine, job.get("say") or job["text"], int(t0 * 1000) % 2**31, score)
        except Exception as e:  # noqa: BLE001
            if self.engine_name != "breeze" or "dots" not in self.engines:
                raise
            fallback = "Breeze 失敗：" + repr(e)[:100]  # a Breeze failure is said by dots
            self.use_engine("dots")
            self.use_voice(job.get("voice"))
            a, cap_s, info = synthesize_gated(self.engine, job.get("say") or job["text"], int(t0 * 1000) % 2**31,
                                              self._score() if self.scorer and job.get("gate", True) else None)
        if not preview and job["ep"] < self.latest_ep:
            return
        if a is not None and fallback is None and (b := self._breeze()) is not None and self.engine is b:
            self.breeze_used = time.time()
        if ((preview or job.get("measure")) and a is not None and info.get("sim") is None and self.scorer
                and a.size / self.engine.sr >= voices.MIN_GATE_S):  # similarity still reported for un-gated lines
            info = {**info, "sim": round(float(self._score()(a)), 3)}
        extra = {**({"preview": job["preview"]} if preview else {}), **({"engine_fallback": fallback} if fallback else {}),
                 **({"load_s": load_s} if load_s else {})}  # synth_s includes loading Breeze when load_s is there
        if a is None:
            self.emit({"ep": job.get("ep"), "text": job["text"], "skip": "runaway", "cap_s": round(cap_s, 2), **extra})
            return
        pace_info = {}
        if job.get("pace") and getattr(self.engine, "even_pace", True):  # text pipeline: every clause at the same speed
            # the reply's first clause (gate False) is only stretched, never re-rolled: a re-roll doubles the wait
            a, pace_info = self.even_out(job.get("say") or job["text"], a, int(t0 * 1000) % 2**31,
                                         rerolls=PACE_REROLLS if job.get("gate", True) else 0, score=score)
        pcm = (np.clip(a, -1, 1) * 32767).astype("<i2").tobytes()
        self.emit({"ep": job.get("ep"), "text": job["text"], "turn": job.get("turn"), "sr": self.engine.sr,
                   "say": job.get("say") or job["text"], "voice": self.voice,
                   "synth_s": round(time.time() - t0, 2), "sim": info["sim"], "tries": info["tries"], "engine": self.engine_name,
                   "wav": base64.b64encode(pcm).decode(), **pace_info, **extra})

    def even_out(self, text: str, a, seed: int, rerolls: int = PACE_REROLLS, score=None):
        """Speed of the clause → the target (pace.py). A clause far slower than the target is re-rolled with another
        seed first (up to `rerolls`; Breeze draws 1.9–5.7 units/s from the same voice, ), then the
        closest one is time-stretched. Never fails the clause: on any error the audio is played as synthesized."""
        sr, done = self.engine.sr, 0
        try:
            r = pace.rate(text, a, sr)
            while r and pace.TARGET / r > pace.MAX_FACTOR and done < rerolls:
                done += 1
                b, _ = synthesize(self.engine, text, seed + 104729 * done)
                rb = pace.rate(text, b, sr) if b is not None else None
                if rb and score and b.size / sr >= voices.MIN_GATE_S and float(score(b)) < voices.MIN_SIM:
                    continue  # the speaker-similarity gate still applies to a re-rolled sample
                if rb and abs(rb - pace.TARGET) < abs(r - pace.TARGET):
                    a, r = b, rb
            a, info = pace.even_out(text, a, sr)
            return a, {**info, "rerolls": done}
        except Exception as e:  # noqa: BLE001  speed is polish; the sentence itself must still be said
            return a, {"pace_error": repr(e)[:120]}


def _clear_mlx_cache() -> None:
    """Give MLX's cached (already freed) buffers back to the system."""
    try:
        import mlx.core as mx
        mx.clear_cache()
    except Exception:  # noqa: BLE001  no mlx (tests) / older mlx: nothing cached to give back
        pass


def _limit_mlx_cache() -> None:
    """Cap the freed-buffer cache for every engine in this process (call once, before the first model loads)."""
    try:
        import mlx.core as mx
        mx.set_cache_limit(MLX_CACHE_MB * 1024 * 1024)
    except Exception:  # noqa: BLE001  no mlx (tests)
        pass


class BreezeEngine:
    """Breeze-TTS-2 (MLX 4bit) speaking directly from one reference pair; same interface as ttsd.Engine.
    Loaded on first use (or load), unload gives the memory back."""
    filler = False  # unlike Qwen3 it doesn't clip the last character, so no filler trick
    sr = 24000
    MODEL = "mlx-community/Breeze-TTS-2-mlx-4bit"

    def __init__(self, load: bool = True) -> None:
        self.model = None
        self.ref, self.ref_text = None, None
        if load:
            self.load()

    @property
    def loaded(self) -> bool:
        return self.model is not None

    def load(self) -> float:
        """→ seconds spent (0 when already loaded). Includes the first generation, which compiles."""
        if self.model is not None:
            return 0.0
        from mlx_audio.tts.utils import load_model
        t = time.time()
        self.model = load_model(self.MODEL)
        list(self.model.generate(text="好。", ref_audio=self.ref, ref_text=self.ref_text, seed=1)) if self.ref else None
        return round(time.time() - t, 2)

    def unload(self) -> None:
        self.model = None
        import gc
        gc.collect()
        _clear_mlx_cache()

    def synth(self, text: str, seed: int):
        self.load()
        try:
            gen = self.model.generate(text=text, cfg_scale=4, seed=seed, ref_audio=self.ref, ref_text=self.ref_text)
            parts = [np.array(r.audio, dtype=np.float32).reshape(-1) for r in gen]
        finally:
            _clear_mlx_cache()  # MLX keeps every freed buffer: the worker grew 16 → 41 GB over 25 sentences
        return np.concatenate(parts) if parts else np.zeros(0, dtype="float32")


class DotsEngine:
    """dots.tts MeanFlow (MLX int8, via mlx-speech) speaking from one reference pair; same interface as BreezeEngine.
    Picked by as the most natural in Chinese and English (17-sentence round: CER 0.060, ~3.6 s/sentence)."""
    filler = False  # stops cleanly on the last character
    # no pace.even_out: atempo at 0.8-1.3 (66% of its clauses,  log) was heard as jitter; DUPLEX_PACE_DOTS=1 = on
    even_pace = os.environ.get("DUPLEX_PACE_DOTS") == "1"
    sr = 24000  # the model speaks at 48 kHz; resampled so pace/gate/player keep their 24 kHz assumption

    steps = None  # solver steps passed to generate; None = the checkpoint's default (4 for dots-tts-mf)

    def __init__(self) -> None:
        from mlx_speech import tts
        if (DOTS_1STEP / "mlx_config.json").exists():
            self.model, self.steps = tts.load(str(DOTS_1STEP)), 1  # this checkpoint is only valid with exactly 1 step
        else:  # not converted on this machine: the 4-step model from the hub
            self.model, self.steps = tts.load("dots-tts-mf"), None
        self.ref, self.ref_text = None, None
        self._ref_wave: dict = {}  # path -> reference already resampled to the model's rate

    def _reference(self):
        """(audio, sample rate) to pass as the reference. mlx-speech 0.5.6 re-resamples a file reference on every call
        (1.3 s of the 1.8 s before the first sound, measured ), so it is resampled once with the library's own
        resampler (private API; same output verified on 0.5.6). If that API is gone after an upgrade, pass the path:
        still correct, only 0.9-7 s slower per clause."""
        if self.ref not in self._ref_wave:
            try:
                g = self.model._generator
                self._ref_wave[self.ref] = (g._load_reference(self.ref, reference_sample_rate=None), g.sample_rate)
            except (AttributeError, TypeError):
                self._ref_wave[self.ref] = (self.ref, None)
        return self._ref_wave[self.ref]

    def synth(self, text: str, seed: int):
        from scipy.signal import resample_poly
        ref, ref_sr = self._reference()
        out = self.model.generate(text, reference_audio=ref, reference_sample_rate=ref_sr,
                                  reference_text=self.ref_text, language="zh", seed=seed, solver_steps=self.steps)
        a = np.asarray(out.waveform, dtype=np.float32).reshape(-1)
        if out.sample_rate != self.sr:
            a = resample_poly(a, self.sr, out.sample_rate).astype(np.float32)
        return a  # occasional full-scale samples come from the library itself; clean_tail rescales the level anyway


class DramaEngine:
    """Fish Drama 3 (MLX 4bit, mlx-audio) speaking from the Fish voice's official sample; same interface as BreezeEngine.
    Test mouth (DUPLEX_DRAMA=1). bench on 主機: 0.7-1.7 s per clause (0.4x real time), first call ~4 s (compile)."""
    filler = False
    even_pace = False  # its pacing is part of the acting
    sr = 24000

    def __init__(self) -> None:
        from mlx_audio.tts.utils import load_model
        self.model = load_model(voices.DRAMA_MODEL)
        # mlx-audio keeps the 4 most recent voices' encoded references (VOICE_CACHE_SIZE); with 5 voices one would be
        # re-encoded (~1 s) on every switch back to it
        vc = getattr(self.model, "_voices", None)
        if hasattr(vc, "_size"):
            vc._size = max(vc._size, len(voices.VOICES))
        else:  # mlx-audio changed: say so (each switch back to an evicted voice costs ~1 s again)
            print("drama: voice cache size not found, kept the library default", file=sys.stderr, flush=True)
        self.ref, self.ref_text = None, None

    def synth(self, text: str, seed: int):
        import mlx.core as mx
        from scipy.signal import resample_poly
        mx.random.seed(seed)
        try:
            parts = [np.asarray(r.audio, dtype=np.float32).reshape(-1)
                     for r in self.model.generate(text=text, ref_audio=self.ref, ref_text=self.ref_text)]
        finally:
            _clear_mlx_cache()
        a = np.concatenate(parts) if parts else np.zeros(0, dtype="float32")
        if self.model.sample_rate != self.sr:
            a = resample_poly(a, self.sr, self.model.sample_rate).astype(np.float32)
        return a


class VoxEngine:
    """VoxCPM2 (MLX 8bit, mlx-audio) cloning from the reference audio alone; same interface as DramaEngine.
    No ref_text is passed. cfg 2.0 / 10 steps as in the listening rounds and bench
    on 主機: 2.4 s median per sentence, 6.9 GB, no clipping in 17 sentences. Not streamed."""
    filler = False
    even_pace = False
    sr = 24000

    def __init__(self) -> None:
        from mlx_audio.tts.utils import load_model
        self.model = load_model(voices.VOXCPM_MODEL)
        self.ref, self.ref_text = None, None

    def synth(self, text: str, seed: int):
        import mlx.core as mx
        from scipy.signal import resample_poly
        mx.random.seed(seed)
        try:
            parts = [np.asarray(r.audio, dtype=np.float32).reshape(-1)
                     for r in self.model.generate(text=text, ref_audio=self.ref, cfg_value=2.0, inference_timesteps=10)]
        finally:
            _clear_mlx_cache()
        a = np.concatenate(parts) if parts else np.zeros(0, dtype="float32")
        if self.model.sample_rate != self.sr:
            a = resample_poly(a, self.sr, self.model.sample_rate).astype(np.float32)
        return a


def main_voxcpm(emit) -> "Worker":
    """DUPLEX_VOXCPM=1: VoxCPM2 is the only mouth. No similarity gate (as with Drama 3: re-rolls would triple the wait)."""
    vox = VoxEngine()
    worker = Worker(vox, emit, scorer=None, engines={"voxcpm": vox})
    for name in voices.VOICES:  # first clause per voice compiles / encodes the reference
        worker.use_voice(name)
        vox.synth("好。", 1)
    worker.use_voice(voices.DEFAULT)
    emit({"ready": True})
    return worker


def main_drama(emit) -> "Worker":
    """DUPLEX_DRAMA=1: Drama 3 is the only mouth (no dots / Breeze loaded). No similarity gate: the user accepted that
    Drama 3 sounds different from the sample, so a gate against it would only re-roll and triple the wait."""
    drama = DramaEngine()
    worker = Worker(drama, emit, scorer=None, engines={"drama": drama})
    for name in voices.VOICES:  # first clause per voice compiles / encodes the reference
        worker.use_voice(name)
        drama.synth("好。", 1)
    worker.use_voice(voices.DEFAULT)
    emit({"ready": True})
    return worker


def warm_voices() -> list:
    """Voices to warm before "ready": the default plus the one the server says is in use (DUPLEX_WARM_VOICE)."""
    return list(dict.fromkeys(v for v in (voices.DEFAULT, os.environ.get("DUPLEX_WARM_VOICE"))
                              if v in voices.BREEZE_VOICES))


def main_default(emit):
    # Qwen3-TTS is no longer loaded (: taken off the menu, saves its memory); Worker still accepts it (tests).
    # Breeze-TTS-2 is loaded only when the engine menu picks it (~8 GB): dots is the resident mouth.
    breeze = BreezeEngine(load=False)
    engines, unavailable = {"breeze": breeze}, {}
    try:  # optional engine: if mlx-speech is missing or the model fails, Breeze must still speak
        engines["dots"] = DotsEngine()
    except Exception as e:  # noqa: BLE001
        unavailable["dots"] = repr(e)[:200]
    worker = Worker(breeze, emit, scorer=make_scorer, engines=engines)
    worker.use_engine("breeze")
    worker.use_voice(voices.DEFAULT)
    if "dots" not in engines:
        breeze.synth("好。", 1)  # dots failed: Breeze is the mouth, loaded now (the first generation compiles)
    if "dots" in engines:
        try:  # the voice in use only: warming every voice took 60 → 125 s once the menu grew to 12;
            # another voice pays its first-clause cost (resample + compile, 5-35 s, review ) when picked
            worker.use_engine("dots")
            for name in warm_voices():
                worker.use_voice(name)
                engines["dots"].synth("好。", 1)
        except Exception as e:  # noqa: BLE001
            del engines["dots"]
            unavailable["dots"] = repr(e)[:200]
    for name in voices.VOICES:  # every voice's speaker embedding now, so the first sentence isn't slow
        worker._scores[name] = make_scorer(name)
    worker.use_engine(voices.DEFAULT_ENGINE if voices.DEFAULT_ENGINE in engines else "breeze")
    worker.use_voice(voices.DEFAULT)
    emit({"ready": True, **({"unavailable": unavailable} if unavailable else {})})
    return worker


def main() -> None:
    def emit(obj: dict) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    _limit_mlx_cache()
    worker = main_drama(emit) if voices.DRAMA else main_voxcpm(emit) if voices.VOXCPM else main_default(emit)

    def reader() -> None:
        for line in sys.stdin:
            worker.feed(json.loads(line))
        worker.jobs.put(None)

    threading.Thread(target=reader, daemon=True).start()
    worker.run()


if __name__ == "__main__":
    main()
