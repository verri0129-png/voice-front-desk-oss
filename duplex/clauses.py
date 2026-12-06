"""Clause splitting + text cleaning for the duplex voice service (pure functions, no I/O)."""
import json
import os
import re
import unicodedata
from pathlib import Path

import opencc

CLAUSE_END = re.compile(r"[，。！？；,.!?;…]|(?<=[一-鿿])\s+(?=[一-鿿])")  # Gemini sometimes marks pauses with spaces
MAX_CLAUSE = 14  # sometimes no punctuation at all: force a cut instead of waiting for turn_complete
S2T = opencc.OpenCC("s2twp")
S2T_CHARS = opencc.OpenCC("s2tw")  # characters only: tells whether a text has any simplified character


def _eng(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


FIRST_MIN = 4  # a reply's first fragment shorter than this waits for more (a lone "好～" is too short to voice well)


def first_cut(buf: str) -> int:
    """Index to cut a reply's FIRST clause from buf without waiting for punctuation, or 0 to keep waiting.
    Gemini's transcript streams at speaking pace, so the chunk after the first one is ~1.7 s away: in server.log
    first clauses of 13+ characters waited a median 1.7 s for it. Never cuts inside an English word."""
    i = len(buf)
    while i > 0 and _eng(buf[i - 1]):  # the word may continue in the next chunk
        i -= 1
    return i if i >= FIRST_MIN else 0


def clause_cut(buf: str) -> int:
    """Index to cut the first speakable clause from buf, or 0 if none yet."""
    m = CLAUSE_END.search(buf)
    if m and m.end() >= 2:
        return m.end()
    if len(buf) <= MAX_CLAUSE:
        return 0
    i = MAX_CLAUSE  # forced cut: never inside an English word ("Goo|gle")
    while i > 2 and _eng(buf[i - 1]) and _eng(buf[i]):
        i -= 1
    return i if i > 2 else 0


# Text pipeline (textpipe.py): the model's text arrives at once, so she is voiced in whole sentences — not the 14-char
# comma pieces of the Live pipeline (those left gaps and a different pace per piece).
SENT_END = re.compile(r"[。！？!?；;\n]+|…+|\.(?=\s)")
SENT_CLOSERS = "」』”’）)～~"
MIN_SENT = 6  # a shorter sentence ("嗯。") waits and is voiced together with the next one
MAX_SENT = 48  # no sentence end this far in: cut at a comma (or hard) instead of waiting for the end of the reply


def sentence_cut(buf: str) -> int:
    """Index to cut the first sentence from buf (text pipeline), or 0 if it is not finished yet."""
    for m in SENT_END.finditer(buf):
        end = m.end()
        while end < len(buf) and buf[end] in SENT_CLOSERS:
            end += 1
        if end >= MIN_SENT:
            return end
    if len(buf) <= MAX_SENT:
        return 0
    commas = [m.end() for m in re.finditer(r"[，,、：:]", buf[:MAX_SENT])]
    if commas and commas[-1] >= MIN_SENT:
        return commas[-1]
    i = MAX_SENT  # never inside an English word
    while i > 2 and _eng(buf[i - 1]) and _eng(buf[i]):
        i -= 1
    return i if i > 2 else 0


FIRST_COMMA_MIN = 5  # the reply's first piece: cut at the first comma at least this far in, so audio starts sooner
# (Breeze: a 6–7 char piece takes ~0.5 s to synthesize, a 22 char one 1.8 s;  server.log)


def first_comma_cut(buf: str) -> int:
    """Text pipeline, nothing said yet: index just after the first comma that is >= FIRST_COMMA_MIN chars in (before
    any sentence end, which sentence_cut handles), else 0."""
    end = SENT_END.search(buf)
    for m in re.finditer(r"[，,、：:]", buf):
        if end and m.start() >= end.start():
            return 0
        if m.end() >= FIRST_COMMA_MIN:
            return m.end()
    return 0


def _allowed(ch: str) -> bool:
    if ch.isspace() or ch.isascii() or ch == "…":
        return True
    cp = ord(ch)
    if 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x3000 <= cp <= 0x303F or 0xFF00 <= cp <= 0xFFEF:
        return True  # CJK ideographs, CJK punctuation, full-width forms
    return unicodedata.name(ch, "").startswith("LATIN")


RULES_FILE = Path(os.environ.get("DUPLEX_RULES", Path(__file__).resolve().parent / "speech-rules.json"))


def load_rules(path: Path = RULES_FILE) -> dict:
    """Read speech-rules.json. Fails loudly (FileNotFoundError / ValueError) rather than silently speaking unfixed text."""
    return json.loads(Path(path).read_text())


def make_speech_text(rules: dict):
    """Build speech_text(clause) from the rules (see speech-rules.json). The caption keeps Gemini's original text.

    - collapse: runs of the same char (嗯嗯 → 嗯) are voiced as separate beats and sound doubled.
    - sentence_final: a clause-final particle is replaced (呢 → 喔: the models can't voice a neutral-tone 呢).
      Never after keep_after chars: "你呢／我呢／他呢" is a question even without a question mark; "呢？" has a
      mark after it so the end-of-clause pattern doesn't match.
    - min_chars: a clause this short ("呢", "你呢") is not a sentence with a final particle.
    """
    collapse = [re.compile(re.escape(c) + "{2,}") for c in rules.get("collapse", [])]
    keep_after = rules.get("keep_after", "")
    guard = f"(?<![{re.escape(keep_after)}])" if keep_after else ""
    final = {k: re.compile(f"(?<=[一-鿿]){guard}{re.escape(k)}(?=[～~]*[。！!，,、…]?\\s*$)")
             for k in rules.get("sentence_final", {})}
    min_chars = rules.get("min_chars", 2)
    replace = {k: v for k, v in rules.get("replace", {}).items() if not k.startswith("_")}

    def speech_text(text: str) -> str:
        for k, v in replace.items():  # pronunciation swaps: the caption keeps the original character
            text = text.replace(k, v)
        for c, rx in zip(rules.get("collapse", []), collapse):
            text = rx.sub(c, text)
        if len(text.rstrip("～~。！!，,、… \t")) <= min_chars:
            return text
        for k, rx in final.items():
            text = rx.sub(rules["sentence_final"][k], text)
        return text

    return speech_text


speech_text = make_speech_text(load_rules())


# A kaomoji: brackets with no letter, digit or CJK inside ("(´▽`)", "（＾_＾）"). Dropped whole; char by char it left
# "(`)" (the local brain's reply, 7870 ).
_KAOMOJI = re.compile(r"\s*[(（](?:(?![(（)）])[\W_]){1,12}[)）]")


def clean(text: str) -> str:
    """Traditional Chinese (Taiwan phrasing) and drop scripts the TTS would garble (Hindi, Arabic, emoji, kaomoji…)."""
    kept = "".join(c for c in _KAOMOJI.sub("", text) if _allowed(c))
    kept = re.sub(r"[ \t]{2,}", " ", kept)
    # Taiwan phrasing only for text that has simplified characters: on text already in Traditional the phrase table
    # rewrites correct words (項目→專案, 權限→許可權, 類型→型別; Claude's answer ).
    return S2T.convert(kept) if S2T_CHARS.convert(kept) != kept else kept


# Gemini's input transcription sometimes spaces out every character ("你 現 在 查 得 到 ? 哪 些"; server.log
#  21:54, sent like that by Gemini — clean only squeezes runs of 2+ spaces). Spaces between CJK
# characters, and before/around punctuation next to CJK, are dropped; spaces next to English words or digits stay
# ("我的 GitHub 帳號", "Project Alpha").
_CJK = "一-鿿㐀-䶿぀-ヿㄱ-ㆎ가-힯"
_CJK_PUNCT = "　-〿＀-￯…"
_ASCII_PUNCT = re.escape(".,?!;:")
_TIGHT = re.compile(
    rf"(?<=[{_CJK_PUNCT}])\s+"                                              # after "，" / "。"
    rf"|(?<=[{_CJK}])\s+(?=[{_CJK}{_CJK_PUNCT}{_ASCII_PUNCT}])"            # "你 現" / "嗎 ?"
    rf"|(?<=[{_CJK}][{_ASCII_PUNCT}])\s+(?=[{_CJK}])"                      # "嗎? 哪" → "嗎?哪"; "ok. 好" stays
    rf"|\s+(?=[{_CJK_PUNCT}])")                                            # "repo 。" → "repo。"


def tighten_cjk(text: str) -> str:
    """Drop the spaces Gemini puts between CJK characters (see _TIGHT); English spacing is kept."""
    for _ in range(3):  # "作 ? 哪": the space before "?" must go before the one after it can be judged
        new = _TIGHT.sub("", text)
        if new == text:
            break
        text = new
    return text


# 使用者念「…」，語音辨識幾乎都寫成「…」（ 使用者回報）；他幾乎不會講雲端的 cloud。
# Cloudflare、Google Cloud、iCloud 不改。
_CLAUDE = re.compile(r"(?<![A-Za-z])(?<!google )(?<!google)(?:cloud|clod|claud)(?![A-Za-z])(?!\s*flare)|[克可]勞德",
                     re.I)


def fix_terms(text: str, before: str = "") -> str:
    """Misheard product names in what the user said → the real name; `before` = text already shown (context only)."""
    n = len(before)
    return _CLAUDE.sub(lambda m: "Claude" if m.start() >= n else m.group(), before + text)[n:]


class CjkSpacer:
    """tighten_cjk for text that arrives in fragments ("你 現 " + " 在 可 以"): a fragment's trailing space is held
    back and only emitted before the next fragment when it belongs there (not between two CJK characters)."""

    def __init__(self) -> None:
        self.tail, self.space = "", False  # the last few characters emitted (no trailing space); a space is pending

    def feed(self, fragment: str) -> str:
        t = tighten_cjk(fragment)
        lead, t = bool(t) and t[0].isspace(), t.lstrip()
        if not t:
            self.space = self.space or lead
            return ""
        trail, t = t[-1].isspace(), t.rstrip()
        prev = self.tail[-1:]
        if (self.space or lead) and prev and tighten_cjk(prev + " " + t[0]) != prev + t[0]:
            t = " " + t
        t = fix_terms(t, self.tail)
        self.space, self.tail = trail, (self.tail + t)[-12:]
        return t

    def reset(self) -> None:
        self.tail, self.space = "", False


# 插話只認關鍵字：背景的電視、小孩叫聲、玩具聲都不能打斷她，只有說出這些詞才停。
# 辨識文字常夾空白／標點、或把重複的詞斷開，所以只看漢字。
# 「…」實測被辨識成「…」（同音），所以同音字也算。
STOP_WORDS = re.compile(r"[停聽亭庭挺]{3,}|(?:等下){2,}|(?:等一下){2,}|等{4,}")


def stop_word_hit(text: str) -> bool:
    """True when the (recent) transcribed speech contains one of the user's stop phrases."""
    return bool(STOP_WORDS.search("".join(c for c in text if "一" <= c <= "鿿")))
