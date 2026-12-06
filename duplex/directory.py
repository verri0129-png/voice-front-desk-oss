"""通訊錄：/work 的編號、host、can_send，以及用名字或編號找一列。

`workers.status(with_ids=True)` 已經是工作列的唯一來源；這個模組只加三件事，不另外讀 Orca 或 Claude：
  * 編號：`Directory` 記 id → no。列第一次出現取最小空號，既有列不重排，列消失才釋放；服務重啟重新編。
  * host：`session_host`（對話主機養的）／`orca`（Orca 終端機）／`rc`（RC、App、背景工作開的）／`other`。
  * can_send：主機養的與 Orca 工人為真；RC／App／其他為假。
  * match：先看是不是編號（「3」「第三個」「三號」），再全等、包含，最後字元相似度。只有唯一最高分
    ≥ 0.75 且領先第二名 ≥ 0.15 才直接命中；否則回前幾名候選；最高分不到門檻就找不到。

純函式與一個小類別，沒有 I/O；`server.work_items` 只負責把 `decorate` 的結果放進 /work。
"""
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

HIT_SCORE = 0.75
HIT_LEAD = 0.15
MAX_CANDIDATES = 3
SENDABLE_HOSTS = {"session_host", "orca"}
RC_HOSTS = {"rc", "rc_server", "desktop", "background"}
_PUNCT_RE = re.compile(r"[\W_]+", re.UNICODE)
_ARABIC_NO_RE = re.compile(r"^第?(\d+)(?:個|个|號|号)?$")
_CHINESE_NO_RE = re.compile(r"^第?([零〇一二兩三四五六七八九十]+)(?:個|个|號|号)?$")
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


@dataclass(frozen=True)
class MatchResult:
    """match 的結果：status = hit（row 有值）／candidates／none。"""
    status: str
    row: dict | None = None
    candidates: tuple[dict, ...] = ()

    @property
    def hit(self) -> bool:
        return self.status == "hit"

    @property
    def ambiguous(self) -> bool:
        return self.status == "candidates"

    @property
    def not_found(self) -> bool:
        return self.status == "none"


def normalize(text: str) -> str:
    """比對前處理：去空白與標點、轉小寫；側邊欄常見的 Mac· 前綴不算名字的一部分。"""
    s = _PUNCT_RE.sub("", (text or "").lower())
    return s[3:] if s.startswith("mac") else s


def display_host(row: dict) -> str:
    """一列的來源 → session_host／orca／rc／other（舊資料沒有 host 時算 other）。"""
    raw = (row.get("host") or "").strip().lower()
    if raw in ("session_host", "orca"):
        return raw
    if raw in RC_HOSTS:
        return "rc"
    return "other"


def can_send(row: dict) -> bool:
    """主機養的對話與 Orca 工人可以原話直送；RC／App 開的與其他只能念。"""
    return display_host(row) in SENDABLE_HOSTS


def row_key(row: dict) -> str:
    """編號表的鍵：有 id 用 id；少數沒有 id 的列用名字＋資料夾等欄位湊一個穩定鍵。"""
    rid = str(row.get("id") or "").strip()
    if rid:
        return rid
    return "\x1f".join(str(row.get(k) or "") for k in ("name", "folder", "url", "group"))


class Directory:
    """id → no 的編號表。只認得目前這一批列；上一次有、這一次沒有的列就釋放號碼。"""

    def __init__(self) -> None:
        self._by_key: dict[str, int] = {}

    def numbers(self, keys) -> dict[str, int]:
        """這一輪的鍵 → 編號。既有鍵保留原號；新鍵依序拿目前最小的空號。"""
        keys = list(keys)
        present = set(keys)
        for key in list(self._by_key):
            if key not in present:
                del self._by_key[key]
        used = set(self._by_key.values())
        for key in keys:
            if key in self._by_key:
                continue
            no = 1
            while no in used:
                no += 1
            self._by_key[key] = no
            used.add(no)
        return dict(self._by_key)


def decorate(rows: list[dict], directory: Directory) -> list[dict]:
    """就地補上 no／host／can_send 後回傳 rows；can_send 已明確給的列不覆寫（例如已結束的 Orca 工人）。"""
    for row in rows:
        row["host"] = display_host(row)
        row.setdefault("can_send", can_send(row))
    numbers = directory.numbers([row_key(row) for row in rows])
    for row in rows:
        row["no"] = numbers[row_key(row)]
    return rows


def _folder_name(folder: str) -> str:
    return (folder or "").rstrip("/").rsplit("/", 1)[-1]


def _fields(row: dict) -> list[str]:
    """要比對的欄位：label、name、sidebar_title、資料夾名；去重後保留非空的。"""
    out: list[str] = []
    for value in (row.get("label"), row.get("name"), row.get("sidebar_title"), _folder_name(row.get("folder") or "")):
        s = normalize(value or "")
        if s and s not in out:
            out.append(s)
    return out


def _chinese_number(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    if not s or any(ch not in _CN_DIGITS and ch != "十" for ch in s):
        return None
    if "十" not in s:
        return _CN_DIGITS[s] if len(s) == 1 else None
    left, _, right = s.partition("十")
    tens = (_CN_DIGITS.get(left, 1) if left else 1) if len(left) <= 1 else None
    ones = (_CN_DIGITS.get(right, 0) if right else 0) if len(right) <= 1 else None
    if tens is None or ones is None:
        return None
    return tens * 10 + ones


def spoken_number(text: str) -> int | None:
    """「3」「第三個」「三號」「十一」→ 3／3／3／11；不是純編號說法就回 None。"""
    n = normalize(text)
    if not n:
        return None
    m = _ARABIC_NO_RE.fullmatch(n)
    if m:
        return int(m.group(1))
    m = _CHINESE_NO_RE.fullmatch(n)
    return _chinese_number(m.group(1)) if m else None


def _result(status: str, row: dict | None = None, candidates=()) -> MatchResult:
    return MatchResult(status, row, tuple(candidates))


def match(said: str, rows: list[dict]) -> MatchResult:
    """用使用者說的名字或編號找一列。回傳 MatchResult（hit／candidates／none）。

    講編號時只認編號：號碼不存在就找不到，不會再拿那個數字去猜名字。
    """
    rows = list(rows or [])
    text = (said or "").strip()
    if not text or not rows:
        return _result("none")
    n = normalize(text)
    if not n:
        return _result("none")

    number = spoken_number(text)
    if number is not None:
        hits = [row for row in rows if row.get("no") == number]
        if len(hits) == 1:
            return _result("hit", row=hits[0])
        return _result("candidates", candidates=hits[:MAX_CANDIDATES]) if hits else _result("none")

    exact = [row for row in rows if n in _fields(row)]
    if len(exact) == 1:
        return _result("hit", row=exact[0])
    if len(exact) > 1:
        return _result("candidates", candidates=exact[:MAX_CANDIDATES])

    contains = [row for row in rows if any(n in field for field in _fields(row))]
    if len(contains) == 1:
        return _result("hit", row=contains[0])
    if len(contains) > 1:
        return _result("candidates", candidates=contains[:MAX_CANDIDATES])

    scored = []
    for order, row in enumerate(rows):
        score = max((SequenceMatcher(None, n, field).ratio() for field in _fields(row)), default=0.0)
        scored.append((score, order, row))
    scored.sort(key=lambda item: (-item[0], item[1]))
    best = scored[0][0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best >= HIT_SCORE and best - second >= HIT_LEAD:
        return _result("hit", row=scored[0][2])
    if best < HIT_SCORE:
        return _result("none")
    return _result("candidates", candidates=[row for _, _, row in scored[:MAX_CANDIDATES]])
