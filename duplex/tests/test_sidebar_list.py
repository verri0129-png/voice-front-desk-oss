"""The Claude App sidebar list (sidebar_list.py) and the 工作欄 built from it (server.work_items).
Shapes copied from the real reads (cloud API fields, Desktop local_*.json keys); no keychain, no network."""
import json
import sys
import time
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as S  # noqa: E402
import sidebar_list as SL  # noqa: E402

TOKEN = "sk-ant-oat01-SECRET-never-shown"


def cloud(id_, title, status="active", bucket="completed", worker="idle", conn="connected"):
    return {"id": id_, "title": title, "status": status, "status_bucket": bucket, "worker_status": worker,
            "connection_status": conn, "environment_kind": "bridge", "last_event_at": "T03:00:00Z"}


def desktop(root, name, title, cli, links=(), **extra):
    d = root / "acct" / "org"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"local_{name}.json").write_text(json.dumps({"title": title, "cliSessionId": cli, "isArchived": False,
                                                      "bridgeSessionIds": list(links), "lastActivityAt": 1, **extra}))


def make(tmp_path, pages, logs=None):
    calls = []

    def get(url, token):
        calls.append((url, token))
        p = pages[len(calls) - 1]
        if isinstance(p, Exception):
            raise p
        return p
    sl = SL.SidebarList(lambda e, **k: (logs if logs is not None else []).append((e, k)), tmp_path,
                        token=lambda: TOKEN, get=get, api="https://api.test")
    return sl, calls


def test_the_list_is_what_the_sidebar_shows(tmp_path):
    """Measured cloud not-archived + Desktop local (no side chats, no scheduled runs) = the 9 rows seen."""
    pages = [{"data": [cloud("cse_01AAA", "Mac·demo-workflow", worker="running"),
                       cloud("cse_01BBB", "舊的", status="archived"),
                       cloud("cse_01CCC", "__CBU_POOLED__x"),
                       cloud("session_01DDD", "Mac·scratch 的雲端連線")],  # the link of a Desktop local session
              "next_cursor": "c2"},
             {"data": [cloud("cse_01AAA", "Mac·demo-workflow"), cloud("cse_01EEE", "https://x\n這如何？")],
              "next_cursor": None}]
    desktop(tmp_path, "1", "Mac·scratch", "cccc3333-aaaa", links=["session_01DDD"])
    desktop(tmp_path, "2", "btw: 側聊", "e0000001", spawnedFrom={"sessionId": "local_1"})
    desktop(tmp_path, "3", "排程", "x", scheduledTaskId="login-compare")
    desktop(tmp_path, "4", "封存的", "y", isArchived=True)
    sl, calls = make(tmp_path, pages)
    res = sl.rows()
    assert res["ok"] and [(r["kind"], r["title"]) for r in res["rows"]] == [
        ("cloud", "Mac·demo-workflow"), ("cloud", "https://x 這如何？"), ("desktop", "Mac·scratch")]
    assert calls[1][0] == "https://api.test/v1/code/sessions?limit=100&cursor=c2"
    assert res["rows"][2]["bridge"] == "01DDD" and res["rows"][2]["cli"] == "cccc3333-aaaa"
    assert sl.rows() is res and len(calls) == 2, "cached: one fetch per ttl"


def test_a_failed_read_never_shows_the_token(tmp_path):
    logs = []
    sl, _ = make(tmp_path, [urllib.error.HTTPError("u", 401, "no", {}, None)], logs)
    res = sl.rows()
    assert res == {"ok": False, "error": "HTTP 401"} and logs == [("sidebar_list_failed", {"error": "HTTP 401"})]
    sl2, _ = make(tmp_path, [ValueError(f"bad {TOKEN}")], logs)
    assert sl2.rows()["error"] == "ValueError"
    assert TOKEN not in repr(logs)


def test_an_expired_login_is_an_error_not_a_call(monkeypatch):
    class R:
        returncode, stdout = 0, json.dumps({"claudeAiOauth": {"accessToken": TOKEN, "expiresAt": (time.time() - 5) * 1000}})
    monkeypatch.setattr(SL.subprocess, "run", lambda *a, **k: R)
    try:
        SL.keychain_token()
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert TOKEN not in str(e) and "過期" in str(e)


def test_work_column_follows_the_sidebar_list():
    """Live sessions get their live details under the sidebar title; sidebar-only rows (another Mac, an unarchived
    finished job, a Desktop session not running) still show; her Orca workers are added."""
    st = {"running": [{"id": "eeee5555", "label": "demo-workflow", "url": "https://claude.ai/code/session_01AAA",
                       "detail": "修登入頁", "in_sidebar": True},
                      {"id": "t9", "label": "counter-000002", "host": "orca", "mine": True}],
          "open_idle": [{"id": "e0000000", "label": "rc", "url": "https://claude.ai/code/session_01ZZZ",
                         "why": "Claude App 自己的對話", "in_sidebar": True},
                        {"id": "5734abcd", "label": "tmux 接回來的", "in_sidebar": False}],
          "sidebar": {"ok": True, "rows": [
              {"kind": "cloud", "bridge": "01AAA", "cli": "", "title": "Mac·demo-workflow"},
              {"kind": "cloud", "bridge": "01ABX", "cli": "", "title": "Mac·me·你再去…",
               "status_bucket": "completed", "worker_status": "idle", "connection_status": "disconnected"},
              {"kind": "cloud", "bridge": "01AUD", "cli": "", "title": "Mac·sample-audit-batch1",
               "status_bucket": "review_ready", "worker_status": "idle", "connection_status": "disconnected"},
              {"kind": "desktop", "bridge": "01OLD", "cli": "e0000000-1111", "title": "remote control斷線自動重連"},
              {"kind": "desktop", "bridge": "", "cli": "dddd4444-2222", "title": "Mac·demo-folder·不對"}]}}
    rows = S.work_items(st)
    assert [(r["id"], r["name"], r["group"]) for r in rows] == [
        ("eeee5555", "Mac·demo-workflow", "running"),
        ("cse_01ABX", "Mac·me·你再去…", "idle"),
        ("cse_01AUD", "Mac·sample-audit-batch1", "done"),
        ("e0000000", "remote control斷線自動重連", "idle"),
        ("dddd4444", "Mac·demo-folder·不對", "idle"),
        ("t9", "counter-000002", "running")]
    assert rows[0]["detail"] == "修登入頁" and rows[2]["url"] == "https://claude.ai/code/session_01AUD"
    assert "還沒封存" in rows[2]["detail"] and rows[4]["url"] == ""


def test_work_column_falls_back_to_the_local_rule_when_the_list_is_unreadable():
    st = {"open_idle": [{"id": "a", "label": "連著的", "in_sidebar": True}, {"id": "b", "label": "沒連", "in_sidebar": False}],
          "sidebar": {"ok": False, "error": "HTTP 401"}}
    assert [r["id"] for r in S.work_items(st)] == ["a"]
