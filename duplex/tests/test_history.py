"""HistoryStore unit tests (no network): paging cursors, corrupt lines, 30-day pruning, clear, write failure."""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from history import HistoryStore  # noqa: E402


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def store(tmp_path, clock=None, logs=None):
    return HistoryStore(tmp_path / "h", now=clock or time.time,
                        log=(lambda ev, **kw: logs.append((ev, kw))) if logs is not None else (lambda *a, **k: None))


def test_paging_walks_back_without_gaps_or_repeats(tmp_path):
    s = store(tmp_path)
    for i in range(250):
        assert s.append(["you", "her", "typed"][i % 3], f"第{i}句", turn=i // 2)["id"] == i + 1
    seen, before, pages = [], None, 0
    while True:
        page, more = s.page(before, 100)
        assert page == sorted(page, key=lambda e: e["id"]), "each page oldest first"
        seen = [e["id"] for e in page] + seen
        pages += 1
        if not more:
            break
        before = page[0]["id"]
    assert seen == list(range(1, 251)) and pages == 3


def test_reload_from_disk_keeps_ids_and_continues(tmp_path):
    s = store(tmp_path)
    s.append("you", "a"); s.append("her", "b", 3)
    s2 = store(tmp_path); s2.load()
    assert [(e["id"], e["role"], e["text"], e["turn"]) for e in s2.entries] == [(1, "you", "a", None), (2, "her", "b", 3)]
    assert s2.append("typed", "c")["id"] == 3


def test_corrupt_lines_are_skipped_and_logged(tmp_path):
    logs = []
    s = store(tmp_path, logs=logs)
    s.append("you", "ok1")
    f = next((tmp_path / "h").glob("*.jsonl"))
    with f.open("a") as fh:
        fh.write("{not json\n" + json.dumps({"id": "x", "t": 1, "role": "you", "text": "bad id"}) + "\n"
                 + json.dumps({"id": 9, "t": 1, "role": "robot", "text": "bad role"}) + "\n")
    s.append("her", "ok2")
    s2 = store(tmp_path, logs=logs); s2.load()
    assert [e["text"] for e in s2.entries] == ["ok1", "ok2"]
    assert sum(1 for ev, _ in logs if ev == "history_bad_line") == 3


def test_files_older_than_30_days_are_removed(tmp_path):
    now = datetime(2026, 11, 11, 12).timestamp()
    clock = Clock(now - 40 * 86400)
    s = store(tmp_path, clock)
    s.append("you", "四十天前")
    clock.t = now - 29 * 86400
    s.append("you", "二十九天前")
    clock.t = now
    s.append("her", "今天")
    assert len(list((tmp_path / "h").glob("*.jsonl"))) == 3
    s2 = store(tmp_path, clock); s2.load()
    assert [e["text"] for e in s2.entries] == ["二十九天前", "今天"]
    assert len(list((tmp_path / "h").glob("*.jsonl"))) == 2
    clock.t = now + 2 * 86400  # running service: the daily prune drops the 29-day-old file too
    assert s2.prune() == 1 and [e["text"] for e in s2.entries] == ["今天"]


def test_clear_empties_everything_but_ids_keep_growing(tmp_path):
    s = store(tmp_path)
    s.append("you", "a"); s.append("her", "b")
    s.clear()
    assert s.page() == ([], False) and not list((tmp_path / "h").glob("*.jsonl"))
    s2 = store(tmp_path); s2.load()
    assert s2.page() == ([], False)
    assert s.append("you", "c")["id"] == 3


def test_unwritable_directory_returns_none_and_logs(tmp_path):
    logs = []
    ro = tmp_path / "h"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        s = store(tmp_path, logs=logs)
        assert s.append("you", "寫不進去") is None
        assert s.page() == ([], False)
        assert any(ev == "history_write_failed" for ev, _ in logs)
    finally:
        os.chmod(ro, 0o700)


@pytest.mark.parametrize("role,text", [("system", "x"), ("you", "   "), ("ai", "y")])
def test_rejects_unknown_roles_and_blank_text(tmp_path, role, text):
    assert store(tmp_path).append(role, text) is None


def test_page_limits_are_clamped(tmp_path):
    s = store(tmp_path)
    for i in range(600):
        s.append("you", str(i))
    assert len(s.page(limit=10_000)[0]) == 500 and len(s.page(limit=0)[0]) == 1


def test_ids_never_reused_after_clear_and_restart(tmp_path):
    s = store(tmp_path)
    for t in ("a", "b", "c"):
        s.append("you", t)
    s.clear()
    s2 = store(tmp_path); s2.load()          # restart after clear: no day files left
    assert s2.append("her", "new")["id"] == 4, "ids continue after clear + restart"
    s3 = store(tmp_path); s3.load()
    assert s3.append("you", "newer")["id"] == 5


def test_ids_continue_after_everything_expired(tmp_path):
    now = datetime(2026, 11, 11, 12).timestamp()
    clock = Clock(now - 40 * 86400)
    s = store(tmp_path, clock)
    s.append("you", "old"); s.append("her", "old2")
    clock.t = now
    s2 = store(tmp_path, clock); s2.load()   # both expired and pruned at startup
    assert s2.entries == [] and s2.append("you", "fresh")["id"] == 3


def test_only_the_owner_can_read_history(tmp_path):
    s = store(tmp_path)
    s.append("you", "secret")
    root = tmp_path / "h"
    assert oct(root.stat().st_mode & 0o777) == oct(0o700)
    assert all(oct(f.stat().st_mode & 0o777) == oct(0o600) for f in root.iterdir())
    os.chmod(root, 0o755)                     # files left by an older version, world-readable
    for f in root.iterdir():
        os.chmod(f, 0o644)
    store(tmp_path).load()
    assert oct(root.stat().st_mode & 0o777) == oct(0o700)
    assert all(oct(f.stat().st_mode & 0o777) == oct(0o600) for f in root.iterdir())
