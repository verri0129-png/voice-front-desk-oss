"""Conversation history kept on 主機: one JSON line per message, one file per local day, 30 days.

Each entry: {"id": int (increasing, never reused), "t": unix seconds, "role": "you"|"typed"|"her", "turn": int|None,
"text": str}. Read by the App through GET /history (read-only, separate from the WebSocket). Never sent to Gemini.
Ids survive clear, pruning and restarts: the next id is kept in `next_id` next to the day files (clear only deletes
the day files), so an App that already holds ids never sees a new message with an old id. Only the owner can read
the folder and files (0700 / 0600).
"""
import json
import os
import time
from bisect import bisect_left
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

ROLES = ("you", "typed", "her")
KEEP_DAYS = 30
MAX_LIMIT = 500
DIR_MODE, FILE_MODE = 0o700, 0o600
COUNTER = "next_id"


class HistoryStore:
    def __init__(self, root: Path, keep_days: int = KEEP_DAYS, now: Callable[[], float] = time.time,
                 log: Callable[..., None] = lambda *a, **k: None) -> None:
        self.root, self.keep_days, self.now, self.log = Path(root), keep_days, now, log
        self.entries: list[dict] = []  # sorted by id
        self.next_id = 1

    # -- files -------------------------------------------------------------------------------------------------
    def _files(self) -> list[Path]:
        return sorted(self.root.glob("*.jsonl")) if self.root.exists() else []

    def _ensure_dir(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)

    def _read_counter(self) -> int:
        try:
            return int((self.root / COUNTER).read_text().strip())
        except (OSError, ValueError):
            return 1

    def _write_counter(self, value: int) -> None:
        tmp = self.root / (COUNTER + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
        with os.fdopen(fd, "w") as f:
            f.write(str(value))
        os.replace(tmp, self.root / COUNTER)

    def _file(self, t: float) -> Path:
        return self.root / f"{datetime.fromtimestamp(t).date().isoformat()}.jsonl"

    def _cutoff_day(self) -> date:
        return datetime.fromtimestamp(self.now()).date() - timedelta(days=self.keep_days)

    def load(self) -> None:
        """Read every day file (skipping corrupt lines), after dropping expired ones."""
        if self.root.exists():  # tighten folders/files written by older versions (they were world-readable)
            os.chmod(self.root, DIR_MODE)
            for f in self.root.iterdir():
                if f.is_file():
                    os.chmod(f, FILE_MODE)
        self.prune()
        entries: list[dict] = []
        for f in self._files():
            for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                e = _valid(line)
                if e is None:
                    if line.strip():
                        self.log("history_bad_line", file=f.name, line=n)
                    continue
                entries.append(e)
        entries.sort(key=lambda e: e["id"])
        self.entries = entries
        self.next_id = max(self.next_id, self._read_counter(), (entries[-1]["id"] + 1) if entries else 1)

    def prune(self) -> int:
        """Delete day files older than keep_days (and their entries in memory). Returns files removed."""
        cut = self._cutoff_day()
        removed = 0
        for f in self._files():
            try:
                day = date.fromisoformat(f.stem)
            except ValueError:
                continue
            if day < cut:
                f.unlink(missing_ok=True)
                removed += 1
        if removed:
            limit = datetime.combine(cut, datetime.min.time()).timestamp()
            self.entries = [e for e in self.entries if e["t"] >= limit]
            self.log("history_pruned", files=removed)
        return removed

    def append(self, role: str, text: str, turn: int | None = None) -> dict | None:
        """Store one message. Returns the entry, or None when it could not be written (disk full, read-only…)."""
        text = text.strip()
        if role not in ROLES or not text:
            return None
        e = {"id": self.next_id, "t": round(self.now(), 3), "role": role, "turn": turn, "text": text}
        try:
            self._ensure_dir()
            self._write_counter(self.next_id + 1)  # counter first: if the entry then fails, its id is just skipped
            fd = os.open(self._file(e["t"]), os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        except OSError as err:
            self.log("history_write_failed", error=repr(err)[:200])
            return None
        self.next_id += 1
        self.entries.append(e)
        return e

    def page(self, before: int | None = None, limit: int = 100) -> tuple[list[dict], bool]:
        """Newest `limit` entries (oldest first) with id < before (or the newest overall). Second value: more exist."""
        limit = max(1, min(MAX_LIMIT, int(limit)))
        end = len(self.entries) if before is None else bisect_left(self.entries, before, key=lambda e: e["id"])
        start = max(0, end - limit)
        return self.entries[start:end], start > 0

    def clear(self) -> None:
        """Delete everything. Ids keep increasing so an App holding an old cursor never sees reused ids."""
        for f in self._files():
            f.unlink(missing_ok=True)
        self.entries = []
        self.log("history_cleared")


def _valid(line: str) -> dict | None:
    try:
        e = json.loads(line)
    except ValueError:
        return None
    if not (isinstance(e, dict) and isinstance(e.get("id"), int) and isinstance(e.get("t"), (int, float))
            and e.get("role") in ROLES and isinstance(e.get("text"), str)):
        return None
    turn = e.get("turn")
    return {"id": e["id"], "t": float(e["t"]), "role": e["role"], "turn": turn if isinstance(turn, int) else None,
            "text": e["text"]}
