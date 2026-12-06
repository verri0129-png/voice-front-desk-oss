"""Reminders set before the tool cut still fire: once each, late ones say how late."""
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import notes  # noqa: E402


@pytest.fixture
def nd(tmp_path, monkeypatch):
    monkeypatch.setattr(notes, "DIR", tmp_path / "notes")
    return tmp_path / "notes"


def test_a_reminder_already_on_file_fires_once_and_says_how_late(nd):
    now = datetime(2026, 11, 13, 9, 0).timestamp()
    notes._save([{"id": "ra", "due": now + 600, "text": "打給牙醫", "made": now},
                 {"id": "rb", "due": now + 3600, "text": "倒垃圾", "made": now}])
    assert notes.pop_due(now + 599) == []
    fired = notes.pop_due(now + 600 + 180)  # 3 minutes late
    assert [(r["text"], r["late_min"]) for r in fired] == [("打給牙醫", 3)]
    assert notes.pop_due(now + 900) == []  # once only
    assert [r["id"] for r in notes._load()] == ["rb"]


def test_no_reminder_file_fires_nothing(nd):
    assert notes.pop_due() == [] and not nd.exists()
