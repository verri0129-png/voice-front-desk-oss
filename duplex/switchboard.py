"""總機：待命／接通(target) 兩種狀態，接通期間原話直送。

純邏輯：送話、念一句原因、存整句錄音、推狀態給 App 都是注入的函式。總機物件放伺服器層
（`server.switchboard`），不放在 textpipe／live 的引擎物件裡；服務重啟就是新的待命總機。

本張（04）在「接通期間原話直送」之上加四選一標籤：送／掛斷／問小妹／旁人；
本張（05）再加回話監看、選擇框收數字與自動掛斷（5 分鐘、停用、主機已關、封存／消失、名單消失）。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import directory as directory_mod

IDLE = "idle"
CONNECTED = "connected"
WAITING_PICK = "waiting_pick"
SENDABLE_HOSTS = {"session_host", "orca"}
LABELS = {"send", "hangup", "ask", "aside"}

# 接通中整句只是「掛斷」這個意思：不靠大腦判斷也要掛斷（預設的 Gemini 大腦模式沒有本機標籤）。
# 繁簡轉換會把「挂断」寫成「結束通話」，所以兩種都收。整句比對，「我要掛斷電話線」之類的長句不算。
_HANGUP_WORDS = {"掛斷", "掛斷電話", "掛電話", "掛掉", "掛了", "結束通話", "結束接通", "結束連線", "斷開", "斷線",
                 "掛斷接通", "掛斷對話", "結束對話"}
_HANGUP_LEAD = re.compile(r"^(?:小妹|請|麻煩|好|那|先|嗯|欸)+")
_HANGUP_TAIL = re.compile(r"(?:吧|啦|喔|哦|囉|了啦|謝謝|謝謝你)+$")


def spoken_hangup(text: str) -> bool:
    """整句只是在說「掛斷」（含「請掛斷」「好，結束通話」）→ True。"""
    t = re.sub(r"[\s，,。.！!？?、；;：:～~…「」『』\"'()]+", "", str(text or ""))
    t = _HANGUP_TAIL.sub("", _HANGUP_LEAD.sub("", t))
    return t in _HANGUP_WORDS
_SHELL_START = re.compile(r"(?i)^(?:sudo\s+)?(?:rm|rmdir|mv|cp|ls|cd|cat|git|curl|python3?|bash|sh|chmod|kill|pkill|launchctl|brew|npm|dangerous)\b")
_BOX_OPTION = re.compile(r"(?m)^\s*(?:☐|\d+[.)、])")

# 回話監看：每 2 秒看一次；接通後 5 分鐘沒講話就掛斷（環境變數可調，測試用注入的假時鐘）。
DEFAULT_POLL_S = 2.0
DEFAULT_IDLE_HANGUP_S = 300.0
# 傳話：送出後最多等這麼久；超過先念「還在想」，晚到的回覆再等最多 30 分鐘、使用者沒講話時念。
DEFAULT_RELAY_WAIT_S = 30.0
RELAY_LATE_MAX_S = 1800.0
HEARD_FRESH_S = 120.0  # 這麼久以內聽到的那句才算「使用者原話」；記住的原話也只留這麼久
SPOKEN = "總機已經把這句念給使用者了（回覆全文也在 App 視窗），不要重述，也不要再講內容。"
_SENTENCE_ENDS = "。！？!?；;…\n"
_WORKING_STATUS = {"working", "busy", "running"}


@dataclass
class LabelResult:
    """注入的 label 除了字串，也可以回這個帶 ms／raw／reason，讓總機寫進 switchboard_label log。"""
    label: str | None
    ms: float = 0.0
    raw: str = ""
    reason: str | None = None


def can_send(row: dict) -> bool:
    """列上明確的 can_send 優先；舊資料沒有這個欄位時，主機養的與 Orca 工人為真。"""
    if "can_send" in row:
        return bool(row["can_send"])
    return (row.get("host") or "") in SENDABLE_HOSTS


def row_name(row: dict) -> str:
    """念給使用者聽的名字：資料夾的最後一段，沒有資料夾才用 name／label。

    側邊欄標題是「機器·資料夾·第一句話」、沒進側邊欄的是主機內部名（some-mac-local-…），念起來又長又聽不懂
    （11-19、真機）。worktree 名是使用者叫的（demo-workflow）就念它；remote-control 自動取的
    bridge-cse_<亂碼> 念專案名。同名兩個對話靠前面的編號分。
    """
    project, _, worktree = (row.get("folder") or "").rstrip("/").partition("/.claude/worktrees/")
    folder = worktree if worktree and not worktree.startswith("bridge-") else project.rsplit("/")[-1]
    return folder or row.get("name") or row.get("label") or "那個對話"


def partial_to_his_own(said: str, row: dict) -> str | None:
    """使用者自己開的 Orca 對話只認完整名字或編號：名字的一部分不算點名（程式審查）。回要念的話，沒事回 None。"""
    if (row.get("host") or "") != "orca" or row.get("mine"):
        return None
    text = (said or "").strip()
    if directory_mod.spoken_number(text) is not None or directory_mod.normalize(text) in directory_mod._fields(row):
        return None
    return f"要送進「{row_name(row)}」請講它完整的名字"


def target_snapshot(row: dict) -> dict:
    """推給 App 的 target：只帶 id／no／name（不把整列內容送出去）。App 顯示完整標題，念的是 row_name。"""
    return {"id": str(row.get("id") or ""), "no": row.get("no"), "name": row.get("name") or row_name(row)}


def split_sentences(text: str) -> list[str]:
    """把一則回覆切成句子：句號、驚嘆號、問號、分號、換行、省略號都算一句的結尾。

    連續的結尾符號（「？！」「……」）留在同一句；不是純標點的空片段丟掉。
    """
    text = (text or "").strip()
    if not text:
        return []
    return [part.strip() for part in re.findall(rf"[^{re.escape(_SENTENCE_ENDS)}]+[{re.escape(_SENTENCE_ENDS)}]*", text)
            if part.strip()]


def reply_to_speak(text: str, limit: int = 4) -> str:
    """念出來的版本：前 `limit` 句；更多就接「其餘在畫面上」。全文另外送字幕。"""
    text = (text or "").strip()
    sentences = split_sentences(text)
    if len(sentences) <= limit:
        return text
    spoken = "".join(sentences[:limit]).strip()
    if spoken and spoken[-1] not in _SENTENCE_ENDS:
        spoken += "。"
    return spoken + "其餘在畫面上"


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


class Switchboard:
    """待命／接通。`handle_heard` 回 True = 這句總機接走了，大腦不要回答。

    send(row, text) -> dict：原話送進那一列；回 {"ok": True} 或 {"ok": False, "note"/"error", "closed"/"ask"}。
    say(text)：念一句給使用者聽（原因、掛斷）。record_turn(text, pcm, t_start, t_end)：存整句錄音。
    on_change(snapshot)：狀態變了推給 App。log(event, **kw)：寫服務紀錄。
    """

    def __init__(self, *, send=None, say=None, record_turn=None, log=None, now=None, on_change=None,
                 label=None, caption=None, label_timeout=None, poll=None, choose=None, reply_caption=None,
                 poll_s=None, idle_hangup_s=None, auto_watch=False, rows=None, idle=None,
                 relay_wait_s=None) -> None:
        self._send = send
        self._say = say
        self._record_turn = record_turn
        self._log = log
        self._now = now or time.time
        self._on_change = on_change
        self._label = label  # async callable(text, name) -> send/hangup/ask/aside；None = 全當送
        self._caption_fn = caption  # async/sync callable(text)：App 字幕（旁人提示）
        self._reply_caption_fn = reply_caption or caption  # 回覆全文的字幕（server 接成 reply）
        self._label_timeout = label_timeout or 2.5  # server 傳 connect_label 的逾時 + 0.5 秒
        self._poll = poll  # async callable(row) -> 監看快照；None = 這張沒接監看
        self._choose = choose  # async callable(row, n) -> {"ok", "closed"}；選擇框收數字
        self._poll_s = max(0.05, float(poll_s if poll_s is not None
                                       else os.environ.get("DUPLEX_CONNECT_POLL_S", DEFAULT_POLL_S)))
        self._idle_hangup_s = float(idle_hangup_s if idle_hangup_s is not None
                                    else os.environ.get("DUPLEX_CONNECT_IDLE_S", DEFAULT_IDLE_HANGUP_S))
        self._auto_watch = auto_watch
        self._rows = rows  # async callable() -> 通訊錄名單；傳話問「要問哪個對話？」後比對下一句用
        self._idle = idle or (lambda: True)  # callable() -> 使用者沒在講話；晚到的回覆等它為真才念
        self._relay_wait_s = float(relay_wait_s if relay_wait_s is not None
                                   else os.environ.get("DUPLEX_RELAY_WAIT_S", DEFAULT_RELAY_WAIT_S))
        self.last_heard, self._heard_t = "", 0.0  # 最後聽到的一句（語音或打字）：傳話送的就是它
        self._relay_text: str | None = None  # 問了「要問哪個對話？」：記住的原話，只等下一句
        self._relay_t = 0.0
        self._pick_relay: str | None = None  # WAITING_PICK 是傳話來的：選到編號就送這句
        self._late: dict[str, asyncio.Task] = {}  # 列 id → 等晚到回覆的背景工作；同一列只留一個
        self._tasks: set[asyncio.Task] = set()
        self._watch_task: asyncio.Task | None = None
        self._watch_primed = False  # 接通當下的最後一則回覆已記成「唸過」
        self._last_reply_index = None  # 上次唸過的回覆位置（poll 給的不透明單調值）
        self._last_reply_text = ""
        self._last_box: str | None = None  # 上次唸過的選擇框文字
        self._read_error_spoken = False  # 同一次接通只唸一次「讀不到」
        self.box_pending = False  # X 在等選擇框：下一句數字走 choose
        self._note: str | None = None  # 一次性給大腦的「目前接通 X」提示
        self.state = IDLE
        self.target: dict | None = None
        self.candidates: list[dict] = []  # WAITING_PICK：使用者剛聽到的 1、2、3 候選（不是通訊錄的 no）
        self.last_user = 0.0  # 最後一次使用者說話（接通期間的每一句，含打字）
        self.record_turns = False  # App 設定同意後才存整句錄音
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self.state == CONNECTED

    def snapshot(self) -> dict:
        if not self.connected or self.target is None:
            return {"type": "switchboard", "state": IDLE}
        return {"type": "switchboard", "state": CONNECTED, "target": target_snapshot(self.target)}

    # --- 回話監看 -----------------------------------------------------------------------------------
    def _reset_watch(self) -> None:
        self._watch_primed = False
        self._last_reply_index = None
        self._last_reply_text = ""
        self._last_box = None
        self._read_error_spoken = False
        self.box_pending = False

    async def _prime_watch(self) -> None:
        """接通當下讀一次：現有的最後一則回覆記成已唸，不在一接通就唸舊回覆。"""
        if self._poll is None or not self.connected or self.target is None:
            return
        if (self.target.get("host") or "") not in SENDABLE_HOSTS:
            return
        try:
            info = await _maybe_await(self._poll(self.target))
        except Exception as e:  # noqa: BLE001  讀不到就讓第一次 tick 再試；不要擋接通
            self._log_event("switchboard_watch_prime_failed", error=repr(e)[:200])
            return
        if not isinstance(info, dict) or info.get("error") or info.get("gone"):
            return
        last = info.get("last_reply")
        if isinstance(last, (tuple, list)) and len(last) >= 2 and str(last[1] or "").strip():
            self._last_reply_index, self._last_reply_text = last[0], str(last[1]).strip()
        self._watch_primed = True

    def start_watch(self) -> None:
        """起背景監看；同時只有一個。

        5 分鐘沒講話的計時對每一列都跑；回覆／選擇框只讀主機養的對話（tick 自己依 host 判斷，Orca 列不唸回覆）。
        """
        self.stop_watch()
        if not self.connected or self.target is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 沒有事件迴圈（例如同步測試直接呼叫 connect）：由呼叫端自己 tick
            return
        self._watch_task = loop.create_task(self._watch_loop())

    def stop_watch(self) -> None:
        task, self._watch_task = self._watch_task, None
        if task is None:
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:  # 沒有事件迴圈（同步呼叫）：只能取消，不能比對 current
            current = None
        if task is not current:
            task.cancel()

    async def _watch_loop(self) -> None:
        try:
            while self.connected and self.target is not None:
                await asyncio.sleep(self._poll_s)
                if not self.connected or self.target is None:
                    break
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001  監看自己炸掉不能影響總機
                    self._log_event("switchboard_watch_failed", error=repr(e)[:200])
        finally:
            if self._watch_task is asyncio.current_task():
                self._watch_task = None

    @staticmethod
    def _working(status) -> bool:
        return str(status or "").strip().lower() in _WORKING_STATUS

    @staticmethod
    def _newer(index, old) -> bool:
        if old is None:
            return True
        try:
            return index > old
        except TypeError:  # 注入端換了 index 型別：至少不能重唸同一個
            return index != old

    async def _read_error(self, name: str) -> None:
        if self._read_error_spoken:
            return
        self._read_error_spoken = True
        self._log_event("switchboard_watch_read_failed", name=name)
        await self.notify(f"讀不到 {name} 的回覆")

    async def _reply_caption(self, text: str) -> None:
        if self._reply_caption_fn is None:
            return
        try:
            await _maybe_await(self._reply_caption_fn(text))
        except Exception as e:  # noqa: BLE001
            self._log_event("switchboard_reply_caption_failed", error=repr(e)[:200])

    async def _speak_reply(self, name: str, text: str) -> None:
        """唸前 4 句；全文另外送字幕。speak 沿用現有嘴巴，所以照樣可以被插話。"""
        full = text.strip()
        if not full:
            return
        spoken = reply_to_speak(full)
        await self._reply_caption(full)
        await self.notify(spoken)
        self._log_event("switchboard_reply_spoken", name=name, chars=len(full),
                        sentences=len(split_sentences(full)), spoken_chars=len(spoken))

    async def _auto_hangup(self, reason: str) -> None:
        name = row_name(self.target or {})
        line = (f"{name} 不在名單上了，掛斷了" if reason == "not_in_directory"
                else f"{name} 已經關了，掛斷了")
        self._log_event("switchboard_auto_hangup", id=str((self.target or {}).get("id") or ""),
                        name=name, reason=reason)
        await self._hangup(reason=line, announce=True)

    async def tick(self) -> bool:
        """監看一步：可直接呼叫（假時鐘／假 poll／假 choose 的單元測試走這裡）。

        回 True = 這一步有唸話或掛斷。沒有接通、不是主機或 Orca 列、沒有 poll 時只做 5 分鐘檢查。
        """
        async with self._lock:
            if not self.connected or self.target is None:
                return False
            name = row_name(self.target)
            # 5 分鐘沒講話：不用等 poll，假時鐘也能直接測。
            if self._now() - self.last_user >= self._idle_hangup_s:
                await self._hangup(reason=f"5 分鐘沒講話，掛斷 {name} 了", announce=True)
                return True
            if (self.target.get("host") or "") not in SENDABLE_HOSTS or self._poll is None:
                return False
            try:
                info = await _maybe_await(self._poll(self.target))
            except Exception as e:  # noqa: BLE001
                info = {"error": repr(e)[:200]}
            if not isinstance(info, dict):
                info = {"error": "監看端沒有回覆"}
            if info.get("gone"):
                await self._auto_hangup(str(info.get("gone_reason") or "closed"))
                return True
            if info.get("error"):
                await self._read_error(name)
                return True
            status = str(info.get("status") or "")
            last = info.get("last_reply")
            if isinstance(last, (tuple, list)) and len(last) >= 2:
                index, text = last[0], str(last[1] or "").strip()
                if not self._watch_primed:
                    # 沒有在 connect 先讀到（讀取失敗或沒有 poll）：第一次成功 tick 先把現有回覆記成已唸。
                    if text:
                        self._last_reply_index, self._last_reply_text = index, text
                    self._watch_primed = True
                elif text and not self._working(status) and self._newer(index, self._last_reply_index):
                    await self._speak_reply(name, text)
                    self._last_reply_index, self._last_reply_text = index, text
            elif not self._watch_primed:
                self._watch_primed = True
            # 選擇框：status waiting 或 box 非空；跟上次唸過的不同才唸。
            box = str(info.get("box") or "").strip()
            waiting = status.strip().lower() == "waiting" or bool(box)
            if waiting:
                marker = box or "__waiting__"
                if marker != self._last_box:
                    self._last_box = marker
                    self.box_pending = True
                    self._log_event("switchboard_box", name=name, box=box[:500])
                    await self.notify(self._box_line(name, box))
                    return True
            else:
                self._last_box = None
                self.box_pending = False
            return False

    async def connect(self, row: dict, send=None, announce_refusal: bool = True) -> bool:
        """接通一列。can_send 為假時只念「這個只能念，不能送」，不接通。"""
        if not can_send(row):
            if announce_refusal:
                await self.notify("這個只能念，不能送")
            self._log_event("switchboard_connect_refused", id=str(row.get("id") or ""), reason="can_send_false")
            return False
        if send is not None:
            self._send = send
        if self.connected:
            await self._hangup(announce=False, reason="switch_target")
        self.stop_watch()
        self.target = dict(row)
        self.state = CONNECTED
        self.candidates = []
        self.last_user = self._now()
        self._reset_watch()
        self._log_event("switchboard_connected", id=str(row.get("id") or ""), name=row_name(row),
                        folder=str(row.get("folder") or ""), host=row.get("host"), no=row.get("no"))
        await self._prime_watch()
        await self._changed()
        if self._auto_watch:
            self.start_watch()
        return True

    def _pick_line(self) -> str:
        """候選索引是念出來的 1、2、3（不是通訊錄的 no）。"""
        said = "、".join(f"{i} 是 {row_name(row)}" for i, row in enumerate(self.candidates, 1))
        return f"{said}，要哪個？" if said else "找不到，可以接的有：沒有。"

    def _not_found_line(self, rows: list[dict]) -> str:
        sendable = [row for row in rows if can_send(row)][:directory_mod.MAX_CANDIDATES]
        if not sendable:
            return "找不到，現在沒有可以接的對話。"
        return "找不到，可以接的有：" + "、".join(
            (f"{row['no']} {row_name(row)}" if row.get("no") is not None else row_name(row)) for row in sendable)

    async def connect_by_name(self, said, rows: list[dict]) -> dict:
        """拿鎖再接：大腦呼叫 connect 時使用者可能又講了一句（handle_heard 也拿這把鎖）。"""
        async with self._lock:
            return await self._connect_by_name(said, rows)

    async def _connect_by_name(self, said, rows: list[dict]) -> dict:
        """用使用者說的名字／編號接通（大腦的 connect 工具走這裡）。

        回一個給大腦的結果：`say` 是一句可念的話，`state` 是總機現在的狀態。
        多個候選時進入 WAITING_PICK，snapshot 仍回 idle（App 只認 idle／connected）；
        下一次 handle_heard 先由程式收「1」「第二個」等數字，收到就接，收不到就回待命交給大腦。
        """
        text = (said or "").strip() if isinstance(said, str) else ""
        rows = list(rows or [])
        if not text:
            return {"ok": False, "state": self.state, "say": "沒說要接哪一個。",
                    "instruction": "問使用者要接哪一個對話。"}
        found = directory_mod.match(text, rows)
        if found.hit:
            row = found.row or {}
            if not can_send(row):
                # 走現有 connect：它會念「這個只能念，不能送」並記 log，不接通。
                await self.connect(row, announce_refusal=True)
                return {"ok": False, "state": self.state, "say": "這個只能念，不能送",
                        "instruction": "總機已經念過 say 了，不要重複；若使用者沒聽到才照 say 再念一次。不要再猜別的名字。"}
            await self.connect(row)
            return {"ok": True, "state": self.state, "say": f"接到 {self._connected_line(row)}",
                    "instruction": "用一句話告訴使用者已經接通了（照 say 念），之後他講的話會直接送進去。"}
        candidates = [row for row in found.candidates if can_send(row)] if found.ambiguous else []
        if len(candidates) == 1:  # 接近的只有一個能送：只能念的不拿來問
            await self.connect(candidates[0])
            return {"ok": True, "state": self.state, "say": f"接到 {self._connected_line(candidates[0])}",
                    "instruction": "用一句話告訴使用者已經接通了（照 say 念），之後他講的話會直接送進去。"}
        if candidates:
            if self.connected:  # 要換一個：先離開舊的，免得使用者的下一句還被送進舊對話
                await self._hangup(announce=False, reason="switch_target")
            self.state, self.target = WAITING_PICK, None
            self.candidates, self._pick_relay = candidates, None
            self.last_user = self._now()
            line = self._pick_line()
            self._log_event("switchboard_waiting_pick", candidates=[
                {"id": str(row.get("id") or ""), "no": row.get("no"), "name": row_name(row)} for row in self.candidates])
            return {"ok": True, "state": WAITING_PICK, "say": line,
                    "candidates": [target_snapshot(row) for row in self.candidates],
                    "instruction": "照 say 問使用者要哪一個；他下一句講 1、2、3 或「第二個」，總機會自己接，不用再呼叫工具。"}
        if self.state == WAITING_PICK:  # 等編號時又聽到別的名字：先回待命再交給大腦
            self.state, self.candidates = IDLE, []
        line = self._not_found_line(rows)
        self._log_event("switchboard_connect_not_found", said=text[:80])
        return {"ok": False, "state": self.state, "say": line,
                "instruction": "照 say 告訴使用者找不到，並念可以接的選項；不要自己編名字或編號。"}

    def _connected_line(self, row: dict) -> str:
        no = row.get("no")
        return f"{no} {row_name(row)} 了" if no is not None else f"{row_name(row)} 了"

    async def hangup(self, reason: str | None = None, announce: bool = True) -> bool:
        """掛斷回待命；有接通時才動作。等編號時說掛斷也算取消，回待命。"""
        if self.state == WAITING_PICK:
            self.state, self.candidates = IDLE, []
            self._log_event("switchboard_pick_cancelled", text=reason or "hangup")
        return await self._hangup(reason=reason, announce=announce)

    async def _hangup(self, reason: str | None = None, announce: bool = True) -> bool:
        if not self.connected:
            return False
        self.stop_watch()
        row = self.target or {}
        name = row_name(row)
        self.state, self.target = IDLE, None
        self.candidates = []
        self.box_pending = False
        self._last_box = None
        self._log_event("switchboard_hangup", id=str(row.get("id") or ""), name=name, reason=reason or "user")
        await self._changed()
        if announce:
            await self.notify(reason or f"掛斷 {name} 了")
        return True

    def take_note(self) -> str | None:
        """取走一次性提示（問小妹時「目前接通 X」）；取過就清掉。"""
        note, self._note = self._note, None
        return note

    async def _classify(self, text: str, name: str) -> tuple[str, float, str, str | None]:
        """問標籤；回 (最終標籤, ms, 模型原輸出前 20 字, fallback 原因)。

        None、例外、逾時、解析失敗、不是四個標籤之一，一律當 send。
        """
        if self._label is None:
            return "send", 0.0, "", None
        t0 = time.monotonic()
        try:
            result = await asyncio.wait_for(_maybe_await(self._label(text, name)),
                                            timeout=self._label_timeout)
        except asyncio.TimeoutError:
            return "send", round((time.monotonic() - t0) * 1000, 1), "", "timeout"
        except Exception as e:  # noqa: BLE001  標籤端自己炸了：當送
            self._log_event("switchboard_label_failed", error=repr(e)[:200])
            return "send", round((time.monotonic() - t0) * 1000, 1), "", "error"
        elapsed = round((time.monotonic() - t0) * 1000, 1)
        return self._label_parts(result, elapsed)

    @staticmethod
    def _label_parts(result, elapsed: float) -> tuple[str, float, str, str | None]:
        """注入 label 的回傳值（LabelResult、標籤字串或 None）→ (標籤, ms, raw, fallback 原因)；不是四個標籤之一就當 send。"""
        if not isinstance(result, LabelResult):
            result = LabelResult(label=result if isinstance(result, str) else None, raw=str(result or ""))
        label = result.label.strip().lower() if isinstance(result.label, str) else None
        ms, raw = result.ms or elapsed, (result.raw or "")[:20]
        if label in LABELS:
            return label, ms, raw, None
        return "send", ms, raw, result.reason or ("none" if label is None else "parse")

    async def _show_caption(self, text: str) -> None:
        """App 字幕提示；失敗只寫 log，不能影響總機。"""
        if self._caption_fn is None:
            return
        try:
            await _maybe_await(self._caption_fn(text))
        except Exception as e:  # noqa: BLE001
            self._log_event("switchboard_caption_failed", error=repr(e)[:200])

    async def _choose_box(self, row: dict, name: str, number: int) -> None:
        """選擇框的數字：走注入的 choose（server 接 workers.choose_direct），不送話。"""
        self._log_event("switchboard_choose", id=str(row.get("id") or ""), name=name, option=number)
        if self._choose is None:
            await self.notify(f"沒辦法替你選 {name} 的第 {number} 個")
            return
        try:
            result = await _maybe_await(self._choose(row, number))
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "note": f"{type(e).__name__}: {e}"}
        if not isinstance(result, dict):
            result = {"ok": False, "note": "選擇端沒有回應"}
        if result.get("ok"):
            closed = bool(result.get("closed", True))
            self.box_pending = not closed
            self._log_event("switchboard_chosen", id=str(row.get("id") or ""), name=name,
                            option=number, closed=closed)
            if closed:
                await self.notify(f"選了第 {number} 個")
            else:
                await self.notify(f"按了第 {number} 個，選擇框還開著")
            return
        note = str(result.get("note") or result.get("error") or "沒有回應").strip()
        self._log_event("switchboard_choose_failed", id=str(row.get("id") or ""), name=name,
                        option=number, note=note[:200])
        await self.notify(f"沒選到 {name} 的第 {number} 個：{note[:200]}")

    async def handle_heard(self, text, audio: bytes | None = None, t_start: float | None = None,
                           t_end: float | None = None) -> bool:
        """聽到一句（語音或打字）。接通中：原話直送、回 True；待命：回 False 交給大腦。

        送失敗不吞掉這句：念一句原因；主機說對話已經關了 → 掛斷回待命。錄音寫失敗不影響送話。
        """
        if not isinstance(text, str) or not text.strip():
            return False
        handled = await self._relay_followup(text)
        if handled is not None:
            return handled
        async with self._lock:
            self._note = None  # 上一句沒被取走的一次性提示不能留到這句
            if self.state == WAITING_PICK:
                number = directory_mod.spoken_number(text)
                if number is not None and 1 <= number <= len(self.candidates):
                    row = self.candidates[number - 1]
                    self.state, self.candidates = IDLE, []
                    self.last_user = self._now()
                    self._log_event("switchboard_picked", index=number, id=str(row.get("id") or ""),
                                    name=row_name(row))
                    if await self.connect(row):
                        await self.notify(f"接到 {self._connected_line(row)}")
                    return True
                # 不是候選編號：回待命，這句交給大腦回答
                self.state, self.candidates = IDLE, []
                self._log_event("switchboard_pick_cancelled", text=text[:80])
                return False
            if not self.connected or self.target is None:
                return False
            self.last_user = self._now()
            row = self.target
            name = row_name(row)
            if self.record_turns and audio and self._record_turn is not None:
                try:
                    await _maybe_await(self._record_turn(text, audio, t_start, t_end))
                except Exception as e:  # noqa: BLE001  錄音失敗只影響第 5 步資料，不能影響送話
                    self._log_event("switchboard_audio_failed", error=repr(e)[:200])
            # 選擇框收數字要在標籤判斷之前（規格第 68 行）：是 1–9 就走 choose，不送話、不叫標籤。
            if self.box_pending:
                number = directory_mod.spoken_number(text)
                if number is not None and 1 <= number <= 9:
                    await self._choose_box(row, name, number)
                    return True
            label = "send"
            # 單獨講 1–4 直接送：標籤代號也是 1–4，模型會把「…」照抄成掛斷（真機）。
            if self._label is not None and directory_mod.spoken_number(text) not in (1, 2, 3, 4):
                label, ms, raw, reason = await self._classify(text, name)
                self._log_event("switchboard_label", label=label, ms=ms, raw=raw[:20], reason=reason)
            if label == "hangup" and self.box_pending:
                # 選擇框開著時，使用者多半在回框或回小妹剛念的話；誤掛斷（「不是」被標成掛斷，真機）比多送一句貴
                self._log_event("switchboard_hangup_ignored_box_pending", id=str(row.get("id") or ""), name=name)
                label = "send"
            if label == "hangup":
                self._log_event("switchboard_hangup_by_label", id=str(row.get("id") or ""), name=name)
                await self._hangup(reason=f"掛斷 {name} 了", announce=True)
                return True
            if label == "ask":
                # 這句不送：交給大腦回答，並讓它知道目前接通 X（呼叫端用 take_note 接在原話前面）
                self._note = f"（目前接通 {name}，這句是問你的，沒送進去）"
                self._log_event("switchboard_ask", id=str(row.get("id") or ""), name=name, chars=len(text))
                return False
            if label == "aside":
                self._log_event("switchboard_aside", id=str(row.get("id") or ""), name=name, text=text[:500])
                await self._show_caption("沒送（判斷是旁人）")
                return True
            try:
                result = await _maybe_await(self._send(row, text))
            except Exception as e:  # noqa: BLE001  送話端自己炸了：念原因，這句仍算總機接走
                result = {"ok": False, "note": f"{type(e).__name__}: {e}"}
            if not isinstance(result, dict):
                result = {"ok": False, "note": "送話端沒有回應"}
            if result.get("ok"):
                self._log_event("switchboard_sent", id=str(row.get("id") or ""), name=name, chars=len(text),
                                text=text[:500])
                return True
            note = str(result.get("note") or result.get("error") or "沒有回應").strip()
            box = result.get("box") or (result.get("ask") or {}).get("text")
            if box:
                box = str(box)
                self.box_pending = True
                self._last_box = box
                await self.notify(self._box_line(name, box[-300:]))
            elif result.get("closed"):  # workers.send_direct decides what "closed" means
                self._log_event("switchboard_target_closed", id=str(row.get("id") or ""), name=name, note=note[:200])
                await self._hangup(reason=f"{name} 已經關了，掛斷了", announce=True)
            else:
                await self.notify(f"送不進 {name}：{note[:200]}")
            return True

    # --- 傳話 ---------------------------------------------------------------------------------
    def heard(self, text: str) -> None:
        """使用者剛講的話（Gemini Live 的語音不經 handle_heard，由 server 的轉寫餵進來）。"""
        if isinstance(text, str) and text.strip():
            self.last_heard, self._heard_t = text, time.monotonic()

    def _verbatim(self, text) -> str:
        """送出去的字一定是使用者講的：大腦給的字是他原話的一段（不計空白）就用它，否則用他整句原話（大腦改寫過）。"""
        words = (text or "").strip() if isinstance(text, str) else ""
        heard = self.last_heard.strip() if time.monotonic() - self._heard_t <= HEARD_FRESH_S else ""
        if words and (not heard or re.sub(r"\s", "", words) in re.sub(r"\s", "", heard)):
            return words
        return heard or words

    def _remember(self, words: str) -> None:
        self._relay_text, self._relay_t = words, time.monotonic()

    def _relay_decide(self, said, words: str, rows: list[dict]) -> tuple[dict | None, str | None]:
        """拿著鎖決定傳給誰：回 (列, None) 就送；回 (None, 一句話) 就念那句。沒對象或找不到時記住原話。"""
        text = (said or "").strip() if isinstance(said, str) else ""
        if not words:
            return None, "要問什麼？"
        if not text:
            if self.connected:  # 接通中下一句會直送進接通的對話：請他連名字一起講
                return None, "要問哪個對話？請連名字一起再講一次"
            self._remember(words)
            return None, "要問哪個對話？"
        found = directory_mod.match(text, list(rows or []))
        if found.hit:
            row = found.row or {}
            if not can_send(row):
                return None, "這個只能念，不能送"
            refused = partial_to_his_own(text, row)
            return (None, refused) if refused else (row, None)
        candidates = [row for row in found.candidates if can_send(row)] if found.ambiguous else []
        if len(candidates) == 1:
            refused = partial_to_his_own(text, candidates[0])
            return (None, refused) if refused else (candidates[0], None)
        if candidates:
            if self.connected:  # 接通中下一句會直送：念候選，請他連完整名字再講一次
                said = "、".join(row_name(row) for row in candidates)
                return None, f"有好幾個像的：{said}，請連完整名字再講一次"
            self.state, self.candidates, self._pick_relay = WAITING_PICK, candidates, words
            return None, self._pick_line()
        if self.connected:
            return None, f"找不到 {text}，請連完整名字再講一次"
        self._remember(words)
        return None, f"找不到 {text}，要問哪個對話？"

    async def relay(self, said, text, rows: list[dict]) -> dict:
        """大腦的 relay 工具：原話送進點名的對話、等回覆、自己念。回給大腦的結果一律標明已念過。"""
        async with self._lock:
            words = self._verbatim(text)
            row, line = self._relay_decide(said, words, rows)
            self._log_event("relay_decided", said=str(said or "")[:80], chars=len(words),
                            to=row_name(row) if row else None, line=line)
        if row is None:
            await self.notify(line)
            return {"ok": False, "spoken": True, "say": line, "instruction": SPOKEN}
        return await self._relay_run(row, words)

    async def _relay_followup(self, text: str) -> bool | None:
        """問了「要問哪個對話？」或念了 1／2 之後的下一句。回 None = 不關傳話的事，照原本流程。"""
        rows: list[dict] = []
        if self._relay_text is not None and self._rows is not None:  # 名單在拿鎖前抓：抓得慢不能卡住總機
            try:
                rows = list(await _maybe_await(self._rows()) or [])
            except Exception as e:  # noqa: BLE001
                self._log_event("relay_rows_failed", error=repr(e)[:200])
        async with self._lock:
            self.heard(text)
            remembered, self._relay_text = self._relay_text, None
            if remembered is not None and time.monotonic() - self._relay_t > HEARD_FRESH_S:
                remembered = None
            row = None
            if self.state == WAITING_PICK and self._pick_relay is not None:
                words, self._pick_relay = self._pick_relay, None
                number = directory_mod.spoken_number(text)
                if number is not None and 1 <= number <= len(self.candidates):
                    row = self.candidates[number - 1]
                self.state, self.candidates = IDLE, []
                if row is None:
                    self._log_event("relay_pick_cancelled", text=text[:80])
                    return False
                line = None
            elif remembered is not None and not self.connected and self.state == IDLE:
                if directory_mod.match(text, rows).not_found:
                    self._log_event("relay_dropped", text=text[:80])
                    return None
                words = remembered
                row, line = self._relay_decide(text, words, rows)
            else:
                return None
        if row is None:
            await self.notify(line)
        else:
            self._spawn(self._relay_run(row, words))
        return True

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _relay_read(self, row: dict) -> dict:
        try:
            info = await _maybe_await(self._poll(row))
        except Exception as e:  # noqa: BLE001
            info = {"error": repr(e)[:200]}
        return info if isinstance(info, dict) else {"error": "監看端沒有回覆"}

    def _relay_new_reply(self, info: dict, base) -> str | None:
        last = info.get("last_reply")
        if not isinstance(last, (tuple, list)) or len(last) < 2 or self._working(info.get("status")):
            return None
        text = str(last[1] or "").strip()
        return text if text and self._newer(last[0], base) else None

    async def _relay_run(self, row: dict, words: str) -> dict:
        """送一句、等回覆、念前 4 句。等太久先念「還在想」，晚到的交給背景、使用者沒講話時念。"""
        name = row_name(row)
        reads = self._poll is not None and can_send(row)
        base, blind = None, False
        if reads:
            info = await self._relay_read(row)
            blind = bool(info.get("error"))  # 送之前讀不到：之後分不出哪則是新回覆，不能拿舊回覆當答案
            last = info.get("last_reply")
            base = last[0] if isinstance(last, (tuple, list)) and last else None
        try:
            result = await _maybe_await(self._send(row, words))
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "note": f"{type(e).__name__}: {e}"}
        if not isinstance(result, dict):
            result = {"ok": False, "note": "送話端沒有回應"}
        if not result.get("ok"):
            box = result.get("box") or (result.get("ask") or {}).get("text")
            note = str(result.get("note") or result.get("error") or "沒有回應").strip()
            line = (self._box_line(name, str(box)[-300:]) if box
                    else f"{name} 已經關了" if result.get("closed")
                    else note[:200] if note.startswith(("送不進", "Orca 沒開")) else f"送不進 {name}：{note[:200]}")
            self._log_event("relay_send_failed", name=name, note=note[:200])
            return await self._relay_say(line, ok=False)
        self._log_event("relay_sent", id=str(row.get("id") or ""), name=name, chars=len(words), text=words[:500])
        watched = self.connected and str((self.target or {}).get("id") or "") == str(row.get("id") or "")
        if result.get("queued"):  # 它正在忙：下一則回覆是手上那件的，不是這句的答案，不等
            return await self._relay_say(f"{name} 正在忙，這句排在後面，做完會接著處理")
        if not reads or watched:  # 接通中的對象由回話監看念，不念兩次
            return await self._relay_say(f"送進 {name} 了")
        if blind:
            return await self._relay_say(f"送進 {name} 了，但我讀不到它的紀錄，請看 App")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._relay_wait_s
        while loop.time() < deadline:
            await asyncio.sleep(self._poll_s)
            info = await self._relay_read(row)
            if info.get("error"):
                return await self._relay_say(f"{name} 回了，但我讀不到，請看 App", ok=False)
            if info.get("gone"):
                return await self._relay_say(f"{name} 已經關了", ok=False)
            if text := self._relay_new_reply(info, base):
                await self._speak_reply(name, text)
                return {"ok": True, "spoken": True, "replied": True, "instruction": SPOKEN}
            if info.get("box") or str(info.get("status") or "").strip().lower() == "waiting":
                return await self._relay_say(self._box_line(name, str(info.get("box") or "")))
        self._log_event("relay_late", name=name)
        key = str(row.get("id") or name)
        if (old := self._late.pop(key, None)) is not None:  # 同一列又問一次：舊的那個不再念，免得同一則念兩次
            old.cancel()
        task = self._spawn(self._relay_late(row, name, base))
        self._late[key] = task
        task.add_done_callback(lambda t: self._late.pop(key, None) if self._late.get(key) is t else None)
        return await self._relay_say("還在想，好了告訴你")

    async def _relay_say(self, line: str, ok: bool = True) -> dict:
        await self.notify(line)
        return {"ok": ok, "spoken": True, "say": line, "instruction": SPOKEN}

    async def _relay_late(self, row: dict, name: str, base) -> None:
        """晚到的回覆：繼續讀，到了就等使用者沒在講話再念。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RELAY_LATE_MAX_S
        while loop.time() < deadline:
            await asyncio.sleep(self._poll_s)
            info = await self._relay_read(row)
            if info.get("error") or info.get("gone"):
                self._log_event("relay_late_lost", name=name, error=str(info.get("error") or "gone")[:200])
                return
            if text := self._relay_new_reply(info, base):
                while not self._idle() and loop.time() < deadline:
                    await asyncio.sleep(self._poll_s)
                if self.connected and str((self.target or {}).get("id") or "") == str(row.get("id") or ""):
                    return  # 後來接通了這個對話：回話監看會念
                await self._speak_reply(name, text)
                return
        self._log_event("relay_late_gave_up", name=name)

    @staticmethod
    def _box_line(name: str, box: str) -> str:
        """選擇框念什麼：短題目照念；指令、路徑、很長的原文（Bash 權限框）念出來沒意義，改「題目在畫面上」。"""
        box = (box or "").strip()
        first = next((ln.strip() for ln in box.splitlines() if ln.strip()), "")
        if (not box or len(box) > 80 or "\n" in box and not _BOX_OPTION.search(box)
                or box.count("/") >= 2 or _SHELL_START.match(first)):
            return f"{name} 在等你選，題目在畫面上"
        return f"{name} 在等你選：{box}"

    async def notify(self, text: str) -> None:
        """念一句（App 也看得到字幕）；沒有注入就只寫 log。"""
        if self._say is None:
            self._log_event("switchboard_say_skipped", text=text[:200])
            return
        try:
            await _maybe_await(self._say(text))
        except Exception as e:  # noqa: BLE001  念不出來不能讓總機卡住
            self._log_event("switchboard_say_failed", error=repr(e)[:200])

    async def _changed(self) -> None:
        if self._on_change is None:
            return
        try:
            await _maybe_await(self._on_change(self.snapshot()))
        except Exception as e:  # noqa: BLE001  App 斷線時推不出去是正常的
            self._log_event("switchboard_push_failed", error=repr(e)[:200])

    def _log_event(self, event: str, **kw) -> None:
        if self._log is not None:
            try:
                self._log(event, **kw)
            except Exception:  # noqa: BLE001
                pass


def save_turn_audio(root, text: str, pcm: bytes, t_start: float | None = None,
                    t_end: float | None = None, sample_rate: int = 16000, source: str = "voice") -> Path:
    """存一句的 wav＋同名 json（時間戳、原話）。目錄：root/<日期>/。回傳 wav 路徑。"""
    if not pcm:
        raise ValueError("沒有音訊")
    end = float(t_end or time.time())
    duration = len(pcm) / 2 / sample_rate
    start = float(t_start) if t_start is not None else end - duration
    day = datetime.fromtimestamp(end).strftime("%Y-%m-%d")
    folder = Path(root) / day
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(end).strftime("%H%M%S-%f")[:-3]
    base = folder / f"turn-{stamp}"
    n = 1
    while (base.with_suffix(".wav")).exists():
        base = folder / f"turn-{stamp}-{n}"
        n += 1
    wav_path = base.with_suffix(".wav")
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    meta = {
        "text": text,
        "started_at": datetime.fromtimestamp(start).astimezone().isoformat(),
        "ended_at": datetime.fromtimestamp(end).astimezone().isoformat(),
        "start_epoch": start,
        "end_epoch": end,
        "duration_s": round(duration, 3),
        "sample_rate": sample_rate,
        "channels": 1,
        "sample_width": 2,
        "source": source,
    }
    base.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    return wav_path
