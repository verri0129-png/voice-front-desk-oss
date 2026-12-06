"""嘴巴整理層：唸出來前去掉讀不出來的 markdown、程式碼、路徑、網址與工具標籤（字幕不經過這裡）。"""
from __future__ import annotations

import re

_FENCE = re.compile(r"(?ms)^[ \t]*(?:```|~~~)[^\n]*\n.*?^[ \t]*(?:```|~~~)[^\n]*$")
_OPEN_FENCE = re.compile(r"(?ms)^[ \t]*(?:```|~~~).*\Z")
_TOOL_BLOCK = re.compile(r"(?is)<(tool_call|tool_response|tool_result|function_call|function_response)\b[^>]*>.*?</\1\s*>")
_TAG = re.compile(r"</?[a-zA-Z][\w:-]*(?:\s[^<>]*)?>")
_LABEL = re.compile(r"【[^】]*】")
_CITATION = re.compile(r"\[\d+(?:\s*[,，、\-–]\s*\d+)*\]")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"(?i)(?:\b(?:https?|ftp)://|\bwww\.)[^\s，。；！？、）】》」』]+"
                  r"|(?<![\w@])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:com|org|net|io|dev|ai|co|tw|app|me|info|xyz)"
                  r"(?:/[^\s，。；！？、）】》」』]*)?")
_TILDE_PATH = re.compile(r"~/(?:[^\s，。；：！？、）】》」』\"'`]+)(?::\d+(?::\d+)?)?")
_ABS_PATH = re.compile(r"(?<![\w:/])/(?:[\w.@%+~-]+/)+[\w.@%+~-]*(?::\d+(?::\d+)?)?")
_REL_PATH = re.compile(r"(?<![\w:/])(?:[\w.@%+~-]+/){2,}[\w.@%+~-]*(?::\d+(?::\d+)?)?")
_FILE_LINE = re.compile(r"(?<![\w/])[\w.-]+\.(?:[A-Za-z0-9]{1,6}):\d+(?::\d+)?")
_CODE = re.compile(r"`([^`\n]+)`")
_EMPTY_PARENS = re.compile(r"[（(]\s*[)）]")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_BOLD3 = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
_BOLD2 = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_STAR = re.compile(r"(?<!\*)\*(?=\S)(.+?)(?<=\S)\*(?!\*)")
_UNDER1 = re.compile(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)")
_STAR = re.compile(r"\*+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*(.*?)\s*#*\s*$")
_QUOTE = re.compile(r"^\s*(?:>\s*)+")
_BULLET = re.compile(r"^\s*(?:[-*+]\s+|\d{1,2}[.)、](?!\d)\s*)(.*)$")
_HR = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_INLINE_NUM = re.compile(r"(?:^|(?<=[：:，,。；;！？!?\s]))\d{1,2}[.、)](?!\d)\s*(?=[^\s\d])", re.M)
_PUNCT_END = tuple("，。！？；：、,.!?;:…")
_TERMINAL = tuple("。！？.!?…")
_FILE_EXT = re.compile(r"[\w.@+-]+\.(?:py|js|ts|tsx|jsx|json|md|sh|bash|zsh|yaml|yml|toml|ini|cfg|conf|html|css|"
                       r"scss|txt|log|csv|xml|sql|rs|go|java|rb|php|c|cc|cpp|h|hpp|swift|kt)", re.I)


def _is_path(s: str) -> bool:
    """一行程式碼是不是路徑（拿掉），不是的話內容照念。"""
    s = s.strip()
    return bool(s) and (s.startswith(("~/", "/")) or "://" in s or s.count("/") >= 2
                        or re.search(r":\d+(?::\d+)?$", s) or _FILE_EXT.fullmatch(s))


def _looks_like_path(s: str) -> bool:
    """a/b/c is a path only if some part is a name (2026/11/19 and A/B/C are read out)."""
    return any(len(p) >= 2 and re.search(r"[A-Za-z]", p) for p in re.split(r"[/:]", s))


def _is_table_rule(s: str) -> bool:
    return "|" in s and "-" in s and not set(s) - set("|-: \t")


def _clean_inline(s: str) -> str:
    """一行裡的標籤、連結、程式碼、路徑與 markdown 記號。"""
    codes: list[str] = []

    def keep_code(m: re.Match) -> str:
        if _is_path(m.group(1)):  # 路徑不念，其他行內程式碼照念
            return ""
        codes.append(m.group(1))
        return f"\x00{len(codes) - 1}\x00"

    s = _CODE.sub(keep_code, s)
    s = _TAG.sub("", s)
    s = _LABEL.sub("", s)
    s = _CITATION.sub("", s)
    s = _IMAGE.sub("", s)
    s = _LINK.sub(r"\1", s)
    s = _URL.sub("", s)
    s = _FILE_LINE.sub("", s)
    s = _TILDE_PATH.sub("", s)
    s = _ABS_PATH.sub("", s)
    s = _REL_PATH.sub(lambda m: "" if _looks_like_path(m.group(0)) else m.group(0), s)
    s = _EMPTY_PARENS.sub("", s)
    s = _STRIKE.sub(r"\1", s)
    s = _BOLD3.sub(r"\1", s)
    s = _BOLD2.sub(r"\1", s)
    s = _ITALIC_STAR.sub(r"\1", s)
    s = re.sub(r"_{2,}", "", s)
    s = _UNDER1.sub(r"\1", s)
    s = _STAR.sub("", s)
    s = re.sub(r"(?<!\w)_{1,}(?!\w)", "", s)
    s = re.sub(r"[，、,;]+$", "", s).strip()
    s = re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], s)
    return s.replace("`", "").replace("\u00a0", " ").strip()


def _join(chunks: list[tuple[str, str]]) -> str:
    """把段落與條列接起來；條列項之間用逗號停頓，條列結束用句號。"""
    out, prev = "", ""
    for kind, part in chunks:
        if not out:
            out, prev = part, kind
            continue
        sep = "" if out.endswith(_PUNCT_END) else ("，" if kind == prev == "li" else "。")
        out += sep + part
        prev = kind
    if prev == "li" and not out.endswith(_TERMINAL):
        out += "。"
    return out


def _normalize(s: str) -> str:
    """收掉重複空白與標點，開頭不要有逗號。"""
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s+([，。；：、！？,.;:!?])", r"\1", s)
    s = re.sub(r"([，。；：、])\s+", r"\1", s)
    s = re.sub(r"[，,]{2,}", "，", s)
    s = re.sub(r"([：:])[，,]+", r"\1", s)
    s = re.sub(r"[，,]+([。！？!?])", r"\1", s)
    s = re.sub(r"([。！？!?])[，,]+", r"\1", s)
    s = re.sub(r"([。！？!?])\1+", r"\1", s)
    s = re.sub(r"^[\s，,。.；;：:、]+", "", s)
    return re.sub(r"[，、,;]+$", "", s).strip()


def for_speech(text: str) -> str:
    """回覆原文 → 要交給嘴巴的文字；只剩標點或空白時回空字串。"""
    if not text:
        return ""
    text = _TOOL_BLOCK.sub("", text)
    text = _FENCE.sub("", text)
    text = _OPEN_FENCE.sub("", text)
    chunks: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = _QUOTE.sub("", raw.strip())
        if not line or _HR.match(line) or _is_table_rule(line):
            continue
        kind = "li" if _BULLET.match(line) else "text"
        if kind == "li":
            line = _BULLET.match(line).group(1).strip()
        else:
            line = _HEADING.sub(r"\1", line).strip()
        line = _clean_inline(line.replace("|", "，"))
        if line:
            chunks.append((kind, line))
    out = _normalize(_INLINE_NUM.sub("，", _join(chunks)))
    return out if any(c.isalnum() for c in out) else ""
