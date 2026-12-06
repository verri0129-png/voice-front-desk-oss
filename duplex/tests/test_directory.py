"""通訊錄：編號表、/work 的 no/host/can_send、名字與編號比對。"""
import sys
import time
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # voice-front-desk/duplex
import directory as D  # noqa: E402
import server as S  # noqa: E402


def _rows():
    return [
        {"id": "t9", "no": 1, "name": "Mac·demo-workflow", "host": "orca", "can_send": True,
         "folder": "~/projects/example-config/.claude/worktrees/demo-workflow"},
        {"id": "a1", "no": 2, "name": "daily-qa", "host": "session_host", "can_send": True, "folder": "~/qa"},
        {"id": "r1", "no": 3, "name": "remote control", "host": "rc", "can_send": False, "folder": ""},
    ]


def test_numbers_use_the_smallest_free_number_and_never_renumber_live_rows():
    directory = D.Directory()
    assert directory.numbers(["a", "b", "c"]) == {"a": 1, "b": 2, "c": 3}
    # b disappears: its number is released, c keeps 3 (existing rows never move)
    assert directory.numbers(["a", "c"]) == {"a": 1, "c": 3}
    # d is new: it takes the smallest free number, 2
    assert directory.numbers(["a", "c", "d"]) == {"a": 1, "c": 3, "d": 2}
    # a disappears too; e takes 1, d and c keep theirs
    assert directory.numbers(["c", "d", "e"]) == {"c": 3, "d": 2, "e": 1}


def test_a_misheard_demo_workflow_hits_demo_workflow_directly():
    result = D.match("Demmo Workflow", _rows())
    assert result.hit and result.row["name"] == "Mac·demo-workflow", result


def test_two_close_names_ask_instead_of_guessing():
    rows = [{"id": "a", "no": 1, "name": "alpha-workflow"},
            {"id": "b", "no": 2, "name": "alpha-workflows"}]
    result = D.match("alpha-workflo", rows)
    assert result.ambiguous and [r["name"] for r in result.candidates] == ["alpha-workflow", "alpha-workflows"], result


def test_third_floor_is_not_found():
    result = D.match("third floor", _rows())
    assert result.not_found and result.row is None and result.candidates == ()


def test_spoken_number_wins_over_name_similarity():
    rows = [{"id": "a", "no": 1, "name": "demo-workflow"},
            {"id": "b", "no": 2, "name": "third floor"},
            {"id": "c", "no": 3, "name": "完全不同的名字"}]
    assert D.match("第二個", rows).row["id"] == "b"
    assert D.match("第三個", rows).row["id"] == "c"
    assert D.match("三號", rows).row["id"] == "c"
    assert D.match("2", rows).row["id"] == "b"
    assert D.match("3", rows).row["id"] == "c"
    assert D.match("4", rows).not_found  # no row 4: do not fall back to a name guess


def test_can_send_follows_host():
    assert D.can_send({"host": "session_host"})
    assert D.can_send({"host": "orca"})
    assert not D.can_send({"host": "rc"})
    assert not D.can_send({"host": "rc_server"})
    assert not D.can_send({"host": "other"})
    assert not D.can_send({})


def test_work_rows_carry_no_host_and_can_send(monkeypatch):
    monkeypatch.setattr(S, "_work_directory", D.Directory())
    st = {"running": [
              {"id": "s1", "label": "主機養的", "host": "session_host", "in_sidebar": True},
              {"id": "h1", "label": "Orca 工人", "host": "orca", "worker": "claude-api", "mine": True}],
          "open_idle": [{"id": "r1", "label": "App 開的", "host": "rc_server", "in_sidebar": True}],
          "my_finished_or_stopped": [
              {"id": "h0", "name": "做完的工人", "state": "done", "ended": time.time()}]}
    rows = S.work_items(st)
    assert [(r["id"], r["no"], r["host"], r["can_send"]) for r in rows] == [
        ("s1", 1, "session_host", True),
        ("h1", 2, "orca", True),
        ("r1", 3, "rc", False),
        ("h0", 4, "orca", False),
    ]
    assert all(r["no"] for r in rows)
