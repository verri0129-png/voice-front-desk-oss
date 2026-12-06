"""Reminders she set for the user before the tool cut: she no longer adds or lists them, but the ones
already in reminders.json still fire once each (server.watch_reminders tells the App, her and 推播服務); one whose time
passed while the service was down fires as soon as it is back, saying how late. Times are the 主機's local time."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

DIR = Path(os.environ.get("DUPLEX_NOTES_DIR", Path.home() / ".local/state/voice-front-desk/notes"))


def _load() -> list[dict]:
    try:
        return json.loads((DIR / "reminders.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return []


def _save(rows: list[dict]) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = DIR / "reminders.json.tmp"
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(DIR / "reminders.json")


def pop_due(now: float | None = None) -> list[dict]:
    """Reminders whose time came, removed from the file (each fires once). `late_min` = minutes past due."""
    now = time.time() if now is None else now
    rows = _load()
    due = [r for r in rows if r["due"] <= now]
    if due:
        _save([r for r in rows if r["due"] > now])
    return [{**r, "late_min": int((now - r["due"]) // 60)} for r in sorted(due, key=lambda r: r["due"])]
