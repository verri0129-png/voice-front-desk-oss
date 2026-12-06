"""The work panel's GitHub block against the fake `gh` (tests/fake_gh.py): no network, a few seconds.
External behaviour only: which gh commands run (read-only, no shell), what comes back, and that failures are
reported as ok:false instead of being filled in."""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import github as G  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_gh.py"
READ_ONLY = {("search", "prs"), ("search", "issues"), ("repo", "list"), ("repo", "view"), ("pr", "list"),
             ("issue", "list"), ("run", "list"), ("api", "-X")}


@pytest.fixture
def gh(tmp_path, monkeypatch):
    exe = tmp_path / "gh"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    exe.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_GH_LOG", str(calls))
    events = []

    def make(mode="ok", **kw):
        monkeypatch.setenv("FAKE_GH_MODE", mode)
        return G.GitHub(lambda e, **k: events.append((e, k)), gh=str(exe), **kw)

    def argv():
        return [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []
    return {"make": make, "argv": argv, "events": events}


def run(coro):
    return asyncio.run(coro)


def test_missing_gh_executable_is_an_error_not_a_crash(tmp_path):
    r = run(G.GitHub(lambda *a, **k: None, gh=str(tmp_path / "nope"))._work_block())
    assert r["ok"] is False and "gh" in r["error"]


# --- GET /work: the GitHub block, cached 5 minutes ----------------------------------------------

def test_checks_state_maps_rollups():
    assert G.checks_state([]) == "none"
    assert G.checks_state([{"status": "COMPLETED", "conclusion": "SUCCESS"}]) == "pass"
    assert G.checks_state([{"status": "IN_PROGRESS", "conclusion": ""}]) == "pending"
    assert G.checks_state([{"conclusion": "SUCCESS"}, {"conclusion": "FAILURE"}]) == "fail"


def test_work_block_lists_prs_with_checks_and_issues_and_is_cached(gh):
    g = gh["make"]()

    async def go():
        first = await g.work()
        n = len(gh["argv"]())
        again = await g.work()
        return first, again, n, len(gh["argv"]())
    first, again, n, n2 = run(go())
    assert first["ok"] and first["prs"] == [{"repo": "fake-user/caption-app", "number": 12,
                                            "title": first["prs"][0]["title"], "checks": "fail"}]
    assert len(first["prs"][0]["title"]) <= G.TITLE_MAX + 1
    assert first["issues"] == [{"repo": "fake-user/voice", "number": 7, "title": "熱鍵沒有載入"}]  # no [health] #8
    assert isinstance(first["t"], float)
    assert again is first and n2 == n, "within 5 minutes gh must not run again"
    assert all(tuple(a[:2]) in READ_ONLY for a in gh["argv"]())


def test_work_block_failure_is_ok_false_not_made_up(gh):
    g = gh["make"]("fail")
    r = run(g.work())
    assert r["ok"] is False and "prs" not in r and r["error"]


def test_work_answers_fast_from_a_stale_cache_and_refreshes_in_background(gh, monkeypatch):
    g = gh["make"]("slow")
    monkeypatch.setenv("FAKE_GH_SLEEP", "3")

    async def go():
        g._work = {"t": time.time() - G.WORK_TTL_S - 1, "ok": True, "prs": [], "issues": []}
        t0 = time.time()
        r = await g.work()
        took = time.time() - t0
        await g._work_task  # background refresh finishes later
        return r, took, g._work
    r, took, newer = run(go())
    assert took < 0.5 and r["prs"] == []
    assert newer["ok"] and newer["prs"][0]["number"] == 12


def test_first_work_call_does_not_wait_long_for_a_slow_gh(gh, monkeypatch):
    g = gh["make"]("slow")
    monkeypatch.setenv("FAKE_GH_SLEEP", "4")

    async def go():
        t0 = time.time()
        r = await g.work()
        took = time.time() - t0
        g._work_task.cancel()
        return r, took
    r, took = run(go())
    assert r is None and took < G.WORK_FIRST_WAIT_S + 0.5


def test_a_failed_work_lookup_is_retried_after_30_seconds_not_5_minutes(gh):
    g = gh["make"]("fail")

    async def go():
        await g.work()
        n = len(gh["argv"]())
        g._work["t"] = time.time() - G.WORK_FAIL_TTL_S - 1
        await g.work()
        await g._work_task
        return n, len(gh["argv"]())
    n, n2 = run(go())
    assert n2 > n, "a failed GitHub block must be refreshed after WORK_FAIL_TTL_S"


