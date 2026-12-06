"""Accuracy fixes for what the local ASR heard (text pipeline). 做法參考其他聽寫工具。
  1. phantom text: ASR invents "謝謝收看" from silence/noise → two blacklists, one always, one only for quiet audio;
  2. context-aware correction table: a misheard word is replaced only when the words around it fit (and none that
     don't) — "主管跟部屬" stays, "部屬到伺服器" becomes 部署;
  3. the model only REPORTS suspect words — in this pipeline that is the main model itself (TEXT_HEAR_HINT in the
     system prompt), so there is no extra model call (and no extra wait) between hearing and answering.
Rules live in ASR_RULES below: add a row when a word keeps being misheard (heard, to, need_any, block_any)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import numpy as np

SR = 16000
QUIET_PEAK = 0.03  # our VAD already needs 0.012 RMS to start, so "quiet" is judged higher

# Phantom phrases ASR makes up from nothing. ALWAYS: removed whatever the volume. QUIET_ONLY: also real short words,
# so removed only when the whole utterance is that word AND the audio never got loud.
PHANTOM_ALWAYS = ("字幕由Amara.org社群提供", "由Amara.org社群提供字幕", "謝謝收看", "感謝收看", "謝謝觀看", "感謝觀看", "請不吝點贊訂閱", "不吝點贊", "訂閱我的頻道",
                  "字幕由", "字幕志願者", "中文字幕", "Thanks for watching", "Thank you for watching",
                  "Subtitles by", "Amara.org")
PHANTOM_QUIET_ONLY = ("謝謝", "謝謝大家", "謝謝你", "好", "嗯", "喔", "啊", "再見", "拜拜", "你好", "Thank you", "Bye",
                      "Thanks")

# (heard, to, need_any, block_any): replace `heard` by `to` when the utterance has any of need_any (empty = always)
# and none of block_any.
ASR_RULES: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("許可權", "權限", (), ()),  # OpenCC s2twp turns 权限 into 許可權; Taiwanese say 權限
    ("型別", "類型", (), ("TypeScript", "type")),  # s2twp turns 类型 into 型別
    # demo rules: replace with the words your own ASR keeps mishearing
    ("部屬", "部署", ("伺服器", "上線", "版本"), ("主管", "下屬", "員工")),
    ("城市", "程式", ("編譯", "執行", "原始碼"), ("旅遊", "人口", "市政府")),
    ("分隻", "分支", ("git", "合併", "commit"), ()),
)

_PUNCT = re.compile(r"[\s，,。.！!？?、；;：:～~…「」『』\"'()]+")


def peak_rms(pcm: bytes, block_s: float = 0.05) -> float:
    """Loudest 0.05 s block of 16 kHz int16 mono audio (0..1)."""
    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype("float32") / 32768
    n = int(block_s * SR)
    k = a.size // n
    if k == 0:
        return float(np.sqrt((a ** 2).mean())) if a.size else 0.0
    return float(np.sqrt((a[: k * n].reshape(k, n) ** 2).mean(1)).max())

# OctoASR answers audio it cannot read with "[ERROR] 無法識別該語音。" (: reached the brain as his words).
_ASR_ERROR = re.compile(r"^\s*[\[［【]\s*error\s*[\]］】]", re.I)


def drop_phantom(text: str, peak: float | None = None) -> str:
    """text without phantom phrases; "" when nothing real is left. peak: loudest block of the audio (None = unknown →
    the quiet-only list is not applied)."""
    if _ASR_ERROR.match(text):  # the ASR's own "can't read this audio" message, not something he said
        return ""
    bare = _PUNCT.sub("", text)
    rest = bare
    for p in sorted(PHANTOM_ALWAYS, key=len, reverse=True):
        rest = re.sub(re.escape(_PUNCT.sub("", p)), "", rest, flags=re.I)
    if not rest:  # nothing but phantom phrases: only then is it invented ("找中文字幕的電影" is a real request)
        return ""
    if peak is not None and peak < QUIET_PEAK and any(bare.lower() == p.lower() for p in PHANTOM_QUIET_ONLY):
        return ""
    return text


def fix_context(text: str) -> str:
    """Apply ASR_RULES: a rule fires only when its need words fit and none of its block words are present."""
    low = text.lower()
    for heard, to, need, block in ASR_RULES:
        if heard.lower() not in low:
            continue
        if need and not any(n.lower() in low for n in need):
            continue
        if any(b.lower() in low for b in block):
            continue
        text = re.sub(re.escape(heard), to, text, flags=re.I)
        low = text.lower()
    return text


# Voice Input Mac's personal word list (, user: 詞庫直接讀 Voice Input Mac 的): one list for both apps, so a
# word fixed there ("Cloud" → Claude) is fixed for her too. Same plain longest-first replacement as its apply_terms();
# its `fuzzy` rows need its own matcher and are skipped. Re-read when the file changes.
TERMS_FILE = os.environ.get("DUPLEX_TERMS_FILE", str(Path(__file__).resolve().parents[1] / "asr/rewrite_terms.json"))
_terms: dict = {"mtime": None, "pairs": []}


def _term_pairs() -> list[tuple[str, str]]:
    try:
        mtime = os.stat(TERMS_FILE).st_mtime
    except OSError:
        return []
    if mtime != _terms["mtime"]:
        pairs = []
        try:
            data = json.loads(Path(TERMS_FILE).read_text(encoding="utf-8"))
            rows = data.get("terms", []) if isinstance(data, dict) else data
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict) or len(str(row.get("text", "")).strip()) < 2:
                    continue
                to, heard = str(row["text"]).strip(), row.get("match", row.get("variants", []))
                pairs += [(h.strip(), to) for h in ([heard] if isinstance(heard, str) else heard)
                          if isinstance(h, str) and h.strip() and h.strip() != to]
        except (OSError, ValueError, AttributeError):
            pairs = []
        _terms.update(mtime=mtime, pairs=sorted(pairs, key=lambda p: len(p[0]), reverse=True))
    return _terms["pairs"]


def hotwords() -> tuple[str, ...]:
    """The right-hand words of the list (what the ASR is primed with): a sentence made of nothing else is a dump."""
    return tuple({to for _, to in _term_pairs()})


def fix_user_terms(text: str) -> str:
    """Voice Input Mac's word list: each misheard variant → the right word (longest variant first)."""
    for heard, to in _term_pairs():
        if heard in text:
            text = text.replace(heard, to)
    return text
