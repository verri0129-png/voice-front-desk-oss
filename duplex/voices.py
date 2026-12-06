"""Voices selectable on the duplex page. All are Qwen3-TTS 0.6B clones of a reference clip + its exact transcript.

- voicebase: the default (voice-front-desk/refs, defined in common.VOICES).
- lively / sweetb / anchor: user-supplied Breeze-TTS-2 anchors, each extended to ~32–42 s by re-speaking
  7 sentences with Breeze-TTS-2 from the anchor (ASR-verified), see refs/README.md. Same transcript for all three.
"""
import json
import os
from pathlib import Path

from common import REFS, VOICES as COMMON_VOICES

HERE = Path(__file__).resolve().parent / "refs"
_NEW_TEXT = (HERE / "ref-text.txt").read_text()

# name -> (label shown on the page, ref wav path, ref transcript)
VOICES = {
    "voicebase": ("voicebase", str(REFS / COMMON_VOICES["voicebase"][0]), COMMON_VOICES["voicebase"][1]),
    "lively": ("活潑 lively", str(HERE / "lively-long.wav"), _NEW_TEXT),
    "sweetb": ("甜 sweet-b", str(HERE / "sweetb-long.wav"), _NEW_TEXT),
    "anchor": ("主播 anchor", str(HERE / "anchor-long.wav"), _NEW_TEXT),
    # casual / warm: Breeze presets from ~/.local/state/voice-audition, extended the same way.
    # casual's long clip lacks sentence 5 (Breeze-ASR rejected all 3 draws), so it has its own transcript.
    "casual": ("鄰家 casual", str(HERE / "casual-long.wav"), (HERE / "casual-ref-text.txt").read_text()),
    "warm": ("溫暖 warm", str(HERE / "warm-long.wav"), _NEW_TEXT),
}
# User's choice : Breeze with lively / sweetb / casual is the default TTS; the rest stay selectable below.
_ORDER = ["sweetb", "lively", "casual", "voicebase", "warm", "anchor"]
VOICES = {k: VOICES[k] for k in _ORDER}
DEFAULT = "sweetb"  #  after testing: service restarts with Breeze-TTS-2 + sweet-b

# Speaking engines selectable on the page. Same voices/rules/gate for all; only the model that speaks differs (dots and Breeze share BREEZE_VOICES).
ENGINES = {"breeze": "Breeze-TTS-2", "dots": "dots.tts MeanFlow（預設，最自然）"}  # Qwen3-TTS removed 
DEFAULT_ENGINE = "dots"
# Breeze takes ONE reference pair;  measurement: the user's short anchor beat the stitched long clip
# (lively 0.80/0.80, sweetb 0.83/0.82, anchor 0.80/0.74), so Breeze uses the short anchors (voicebase: its own clip).
_BREEZE_TEXT = "Hi，我是你的語音助理。這一段用來試聽聲音，你聽聽看喜不喜歡。"
BREEZE_VOICES = {
    "voicebase": VOICES["voicebase"],
    "lively": (VOICES["lively"][0], str(HERE / "lively-src.wav"), _BREEZE_TEXT),
    "sweetb": (VOICES["sweetb"][0], str(HERE / "sweetb-src.wav"), _BREEZE_TEXT),
    "anchor": (VOICES["anchor"][0], str(HERE / "anchor-src.wav"), _BREEZE_TEXT),
    # Breeze-ASR heard casual without the leading 嗨 and "這段": the transcript follows what was heard
    "casual": (VOICES["casual"][0], str(HERE / "casual-src.wav"), "我是你的語音助理。這段用來試聽聲音，你聽聽看喜不喜歡。"),
    "warm": (VOICES["warm"][0], str(HERE / "warm-src.wav"), _BREEZE_TEXT),
}

# Quality gate (tts_worker.synthesize_gated): re-roll the seed when a sample's speaker similarity to the anchor
# is below MIN_SIM.  screening (4 sentences x 8 seeds): lively/anchor had samples at 0.34–0.7.
MIN_SIM, MAX_TRIES = 0.75, 3
MIN_GATE_S = 2.0  # clips shorter than this are not scored: CAM++ gave 0.05–0.10 for 0.7–1 s interjections (real log)
ANCHORS = {  # similarity is measured against the user's own clip (voicebase: its reference clip)
    "voicebase": VOICES["voicebase"][1],
    "lively": str(HERE / "lively-src.wav"),
    "sweetb": str(HERE / "sweetb-src.wav"),
    "anchor": str(HERE / "anchor-src.wav"),
    "casual": str(HERE / "casual-src.wav"),
    "warm": str(HERE / "warm-src.wav"),
}

# Local Fish Drama 3 with three Fish voices (P1 / P4 / P6), each spoken
# from its official sample. DUPLEX_DRAMA=1 (set by install-launchd.sh unless MOUTH=dots) makes it the only engine and
# these the only voices; the tts worker then loads nothing else (Drama 3 alone peaks ~28 GB).
DRAMA = os.environ.get("DUPLEX_DRAMA") == "1"
# VoxCPM2 (DUPLEX_VOXCPM=1, MOUTH=voxcpm) clones from the reference audio alone (no transcript).
VOXCPM = os.environ.get("DUPLEX_VOXCPM") == "1" and not DRAMA
VOXCPM_MODEL = "mlx-community/VoxCPM2-8bit"


DRAMA_DIR = Path(os.environ.get("DRAMA_VOICES_DIR", Path.home() / ".local/state/voice-front-desk/drama3-voices"))
# Fish's official example voices. No audio ships: only the files you put in DRAMA_DIR appear.
_labels = {"P1": "P1", "P4": "P4（預設）", "P6": "P6"}
_VOX = {k.lower(): (lbl, str(DRAMA_DIR / f"{k}.wav"), "")
        for k, lbl in _labels.items() if (DRAMA_DIR / f"{k}.wav").is_file()}
VOXCPM = VOXCPM and bool(_VOX)  # no reference clip on this machine: stay on dots instead of failing at startup
if DRAMA:
    _cfg = json.loads((DRAMA_DIR / "voices.json").read_text())
    DRAMA_MODEL = _cfg["model"]
    VOICES = {k.lower(): (lbl, str(DRAMA_DIR / _cfg[k]["ref"]), _cfg[k]["ref_text"])
              for k, lbl in _labels.items() if k in _cfg}
    DEFAULT = "p4" if "p4" in VOICES else next(iter(VOICES))
    ENGINES, DEFAULT_ENGINE = {"drama": "Fish Drama 3（本機測試）"}, "drama"
    ANCHORS = {k: v[1] for k, v in VOICES.items()}
elif VOXCPM:
    VOICES = _VOX
    DEFAULT = "p4" if "p4" in VOICES else next(iter(VOICES))
    ENGINES, DEFAULT_ENGINE = {"voxcpm": "VoxCPM2"}, "voxcpm"
    ANCHORS = {k: v[1] for k, v in VOICES.items()}
elif (DRAMA_DIR / "voices.json").is_file():
    # The same Drama 3 voices on dots, cloned from the same official samples (one dots model, no extra
    # memory).
    # Similarity is scored against the sample itself.
    _cfg = json.loads((DRAMA_DIR / "voices.json").read_text())
    for _k in ("P1", "P4", "P6"):
        if _k in _cfg:
            _c = _cfg[_k]  # dots_ref: an optional dots-only sample
            _v = (_labels[_k].replace("（預設）", ""), str(DRAMA_DIR / _c.get("dots_ref", _c["ref"])), _c.get("dots_ref_text", _c["ref_text"]))
            VOICES[_k.lower()] = BREEZE_VOICES[_k.lower()] = _v
            ANCHORS[_k.lower()] = _v[1]
