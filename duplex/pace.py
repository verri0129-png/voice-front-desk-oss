"""Even out her speaking speed (text pipeline). Breeze draws every clause with its own random seed and has no speed
control, so the characters-per-second vary from clause to clause. After each clause is synthesized its speed is
measured and, when it is off the target, changed with ffmpeg's `atempo` (time-stretch: pitch and tone stay).
Pure functions + one subprocess call; used by tts_worker.py."""
import os
import re
import shutil
import subprocess

import numpy as np

# Target speed in units/s and how far a clause may be off before it is stretched. Measured  (see
# Overridable for re-measuring.
TARGET = float(os.environ.get("DUPLEX_PACE_TARGET", "4.3"))
TOL = float(os.environ.get("DUPLEX_PACE_TOL", "0.05"))
MIN_FACTOR, MAX_FACTOR = 0.80, 1.30  # beyond this the stretch itself is audible
MIN_UNITS = 5  # shorter clauses ("好～") have no speed worth measuring
MIN_VOICED_S = 1.0

_CJK = re.compile(r"[一-鿿㐀-䶿]")


def units(text: str) -> float:
    """How much there is to say: a Chinese character = 1, an English word = 2, a digit = 1 (punctuation = 0)."""
    return len(_CJK.findall(text)) + 2 * len(re.findall(r"[A-Za-z]+", text)) + len(re.findall(r"\d", text))


def voiced_seconds(a, sr: int, floor: float = 0.006) -> float:
    """Length of the audio from the first to the last 20 ms block above `floor` (leading / trailing silence is not speech)."""
    hop = int(0.02 * sr)
    n = a.size // hop
    if n < 2:
        return a.size / sr
    rms = np.sqrt((a[: n * hop].reshape(n, hop) ** 2).mean(1))
    v = np.nonzero(rms >= floor)[0]
    return 0.0 if not v.size else (v[-1] - v[0] + 1) * hop / sr


def rate(text: str, a, sr: int) -> float | None:
    """units per second of speech, or None when the clause is too short to judge."""
    u, s = units(text), voiced_seconds(a, sr)
    return None if u < MIN_UNITS or s < MIN_VOICED_S else u / s


def factor_for(r: float | None, target: float | None = None, tol: float | None = None) -> float:
    """atempo factor that brings rate r to the target; 1.0 when within tolerance (or unmeasurable)."""
    target, tol = TARGET if target is None else target, TOL if tol is None else tol
    if not r:
        return 1.0
    f = target / r
    return 1.0 if abs(f - 1) <= tol else min(MAX_FACTOR, max(MIN_FACTOR, f))


def stretch(a, sr: int, factor: float):
    """Speed the audio up (factor > 1) or slow it down, keeping pitch (ffmpeg atempo). Raises when ffmpeg fails."""
    ff = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    pcm = (np.clip(a, -1, 1) * 32767).astype("<i2").tobytes()
    p = subprocess.run([ff, "-loglevel", "error", "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
                        "-filter:a", f"atempo={factor:.4f}", "-f", "s16le", "pipe:1"],
                       input=pcm, capture_output=True, timeout=20)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"ffmpeg atempo failed: {p.stderr.decode(errors='replace')[:200]}")
    return np.frombuffer(p.stdout, "<i2").astype("float32") / 32768


def even_out(text: str, a, sr: int):
    """(audio, info): the clause at the target speed. info = {"rate", "factor"} (rate = measured before)."""
    r = rate(text, a, sr)
    f = factor_for(r)
    if f == 1.0:
        return a, {"rate": None if r is None else round(r, 2), "factor": 1.0}
    return stretch(a, sr, f), {"rate": round(r, 2), "factor": round(f, 3)}
