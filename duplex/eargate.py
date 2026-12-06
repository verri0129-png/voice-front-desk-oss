"""Ear gate: drop ASR no-speech markers, hotword dumps and her own echo before they reach the chat."""
from __future__ import annotations

import re
from collections.abc import Iterable
from difflib import SequenceMatcher

ECHO_TAIL_S = 1.0  # network + App buffering not counted in the estimated play end
ECHO_LEAD_S = 0.3
ECHO_MIN_CHARS = 4
ECHO_RATIO = 0.8
HOTWORD_RATIO = 0.8
HOTWORD_MIN = 5  # real dumps list 6 names; a command naming 3 tools (叫 Claude Code 在 Orca 開 Gemini) is speech

_PUNCT = re.compile(r"[\W_]+")


def _bare(text: str) -> str:
    return _PUNCT.sub("", text).lower()


def _echo(text: str, t_start: float, recent: list[tuple[str, float, float]]) -> bool:
    """Echo starts while her sentence plays; his answer starts after she finished (repeating her words is fine then)."""
    heard = _bare(text)
    if len(heard) < ECHO_MIN_CHARS:
        return False
    for said, start, end in recent:
        if not start - ECHO_LEAD_S <= t_start <= end + ECHO_TAIL_S:
            continue
        said = _bare(said)
        if not said:
            continue
        match = SequenceMatcher(None, heard, said, autojunk=False).find_longest_match(0, len(heard), 0, len(said))
        if match.size / len(heard) >= ECHO_RATIO:
            return True
    return False


def _hotword_dump(text: str, hotwords: Iterable[str]) -> bool:
    bare = _bare(text)
    if not bare:
        return False
    terms = sorted({_bare(word) for word in hotwords} - {""}, key=len, reverse=True)
    left, hits, covered = bare, set(), 0
    for term in terms:
        count = left.count(term)
        if count:
            hits.add(term)
            covered += count * len(term)
            left = left.replace(term, "")
    return len(hits) >= HOTWORD_MIN and covered / len(bare) >= HOTWORD_RATIO


_MARKER = re.compile(r"\[\s*\d{1,2}:\d{2}(?::\d{2})?\s*\]|[*\s]*上下文(?:信息|資訊)[：:]?[*\s]*")


def check(text: str, t_start: float, recent: list[tuple[str, float, float]],
          hotwords: Iterable[str] = ()) -> str | None:
    """None = 放行；否則回原因 "no_speech" | "hotword_dump" | "echo"。"""
    if "NO_SPEECH" in text.upper():
        return "no_speech"
    if "熱詞列表" in text or _hotword_dump(text, hotwords):
        return "hotword_dump"
    if _MARKER.fullmatch(text.strip()):  # OctoASR on room noise: "[ 00:00]", "**上下文信息：**"
        return "asr_marker"
    if _echo(text, t_start, recent):
        return "echo"
    return None


ECHO_NOTE = "剛剛那句聽起來像她自己的聲音，沒送出；要的話再說一次。"


def screen(text: str, t_start: float, recent: list[tuple[str, float, float]], hotwords: Iterable[str],
           log, notify) -> bool:
    """The one gate both pipelines use on what was heard: True = pass it on; False = dropped (logged, echo told)."""
    why = check(text, t_start, recent, hotwords=hotwords)
    if not why:
        return True
    log("ear_gate_drop", reason=why, text=text[:120])
    if why == "echo":
        notify(ECHO_NOTE)
    return False
