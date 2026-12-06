"""Worker management against the fake Orca CLI (tests/fake_orca.py: the workers' terminals) and the fake `claude`
(tests/fake_claude.py: the user's subscription sessions): no real terminal, no paid worker, a few seconds.
External behaviour only: the run records and Orca calls, what dispatch/status/progress/cancel/changes return."""
import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import workers as W  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_claude.py"
FAKE_ORCA = Path(__file__).resolve().parent / "fake_orca.py"
# the user's own terminal: never listed, stopped or typed into as a worker
USER_TERMINALS = {"term_u1": {"title": "my-shell", "worktreePath": "/"}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    jobs, sessions, projects = tmp_path / "jobs", tmp_path / "sessions", tmp_path / "projects"
    for d in (jobs, sessions, projects):
        d.mkdir()
    claude = tmp_path / "claude"
    claude.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    claude.chmod(0o755)
    orca = tmp_path / "orca-bin"
    orca.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE_ORCA} \"$@\"\n")
    orca.chmod(0o755)
    monkeypatch.setenv("DUPLEX_JOBS_DIR", str(jobs))
    monkeypatch.setenv("DUPLEX_SIDEBAR_LIST", "0")  # never the real keychain / claude.ai in tests
    monkeypatch.setenv("DUPLEX_SESSION_HOST_URL", "http://127.0.0.1:9")  # never the real session host
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CLAUDE_WORK_S", "1")
    monkeypatch.setenv("FAKE_ORCA_DIR", str(tmp_path / "orca"))
    monkeypatch.setenv("FAKE_ORCA_LOG", str(tmp_path / "orca.jsonl"))
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "1")
    monkeypatch.setenv("FAKE_ORCA_TERMINALS", json.dumps(USER_TERMINALS))
    monkeypatch.delenv("FAKE_ORCA_WORKSPACES", raising=False)
    monkeypatch.delenv("FAKE_ORCA_DOWN", raising=False)
    monkeypatch.setattr(W.ot, "ORCA", str(orca))
    monkeypatch.setattr(W.ot, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(W, "STOP_WAIT_S", 0.6)  # the fake ends a terminal at once
    events = []
    home = tmp_path / "home-cwd"
    home.mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "touched").mkdir()

    def make(**kw):
        args = dict(claude=str(claude), jobs_dir=jobs, sessions_dir=sessions, projects_dir=projects, home_cwd=home,
                    rc_logs_dir=tmp_path / "logs", touched_dir=tmp_path / "touched")
        args.update(kw)
        made.append(W.Workers(lambda e, **k: events.append((e, k)), **args))
        return made[-1]
    made = []
    yield {"make": make, "tmp": tmp_path, "jobs": jobs, "sessions": sessions, "projects": projects,
            "events": events, "home": home, "calls": tmp_path / "calls.jsonl", "claude": claude,
            "runs": tmp_path / "runs", "orca": orca}
    for w in made:  # a scan still running in its thread must not run Orca under the next test's settings
        if w._scan_thread is not None:
            w._scan_thread.join(10)


def calls(env):
    return [json.loads(x) for x in env["calls"].read_text().splitlines()] if env["calls"].exists() else []


def orca_calls(env, verb=None):
    """Command lines the fake Orca received; verb: create, list, read, show, send, interrupt, close, agents, ps."""
    f = env["tmp"] / "orca.jsonl"
    rows = [json.loads(x)["argv"] for x in f.read_text().splitlines()] if f.exists() else []

    def kind(a):
        if a[:2] == ["terminal", "send"]:
            return "interrupt" if "--interrupt" in a else "send"
        return {"agent": "agents", "worktree": "ps"}.get(a[0], a[1] if len(a) > 1 else a[0])
    return [a for a in rows if verb is None or kind(a) == verb]


def runs(env):
    """The run records of the workers opened so far, in order (meta.json + "id" = its folder's name)."""
    out = []
    for a in orca_calls(env, "create"):
        d = Path(shlex.split(a[a.index("--command") + 1])[-1]).parent
        out.append({**json.loads((d / "meta.json").read_text()), "id": d.name})
    return out


def targets(env, verb):
    """The worker ids (or the user's terminal handles) an interrupt / close / send went to, in order."""
    by_handle = {}
    for d in env["runs"].glob("w*"):
        try:
            by_handle[json.loads((d / "meta.json").read_text()).get("handle")] = d.name
        except (OSError, ValueError):
            pass
    return [by_handle.get(a[a.index("--terminal") + 1], a[a.index("--terminal") + 1]) for a in orca_calls(env, verb)]


def worker_cmd(run):
    """The worker's own command line (what run.sh runs)."""
    return run["argv"]


def end_terminal(env, rid):
    """Someone else closes a worker's terminal (the user in Orca; not her cancel)."""
    h = json.loads((env["runs"] / rid / "meta.json").read_text())["handle"]
    subprocess.run([str(env["orca"]), "terminal", "close", "--terminal", h, "--json"], capture_output=True)


def bg_job(env, name, prompt="說 hello"):
    """One of the user's own subscription background sessions (`claude --bg`), started outside this service."""
    out = subprocess.run([str(env["claude"]), "--bg", "-n", name, prompt], capture_output=True, text=True).stdout
    return out.strip().rsplit(" ", 1)[-1]


async def wait_state(w, ref, want, timeout=8):
    end = time.time() + timeout
    p = None
    while time.time() < end:
        p = await w.progress(ref)
        if p.get("state") == want:
            return p
        await asyncio.sleep(0.2)
    raise AssertionError(f"{ref} never reached {want}: {p}")


async def next_changes(w, timeout=8):
    """changes() never waits on Orca (it reads the last scan and starts the next one): poll until it reports."""
    end = time.time() + timeout
    while time.time() < end:
        ev = w.changes()
        if ev:
            return ev
        await asyncio.sleep(0.2)
    return []


# --- : dispatch goes to API workers in Orca terminals ----------------------------

@pytest.mark.asyncio
async def test_dispatch_defaults_to_claude_api_without_a_spending_cap(env):
    w = env["make"]()
    r = await w.dispatch("說 hello", name="verify hello!")
    assert r["ok"] and r["name"] == "verify hello" and W.RUN_ID_RE.fullmatch(r["id"]) and r["worker"] == "claude-api"
    assert r["model"] == "sonnet" and r["effort"] == "medium"  # defaults: Sonnet, medium effort
    create = orca_calls(env, "create")[0]
    assert create[create.index("--worktree") + 1] == "path:/"  # the Orca workspace that holds the folder
    assert create[create.index("--title") + 1] == "小妹·verify hello"
    run = runs(env)[0]
    assert run["id"] == r["id"] and run["handle"] == "term_1" and run["counter"] is True
    assert run["cwd"] == str(env["home"])  # default: the config repo (here: the test's stand-in)
    script = (env["runs"] / r["id"] / "run.sh").read_text()
    assert f"cd -- {env['home']}" in script and "CLAUDE_API_SID_OUT" in script and "/exit" in script
    cmd = worker_cmd(run)
    assert cmd[0].endswith("/claude-api-job"), cmd  # the API version: never the subscription `claude`
    assert cmd[1:-1] == ["--permission-mode", "bypassPermissions", "--model", "sonnet", "--effort", "medium",
                         "--"], cmd
    assert "--max-budget-usd" not in cmd  # the user: no spending cap for now
    assert cmd[-1].startswith("說 hello") and "先問使用者" in cmd[-1]
    assert run["worker"] == "claude-api" and run["kind"] == "task"
    assert not calls(env), "the subscription claude must not be run to dispatch"
    assert ("worker_dispatched", ) == env["events"][-1][:1]


@pytest.mark.asyncio
async def test_dispatch_to_1017_or_qwen_only_when_asked(env):
    w = env["make"]()
    a = await w.dispatch("整理 README", name="readme", worker="1017")
    b = await w.dispatch("整理 README", name="readme-q", worker="Qwen")
    c = await w.dispatch("整理 README", name="readme-d", worker="DeepSeek")
    assert a["ok"] and a["worker"] == "1017" and b["worker"] == "qwen" and c["worker"] == "1017"
    r1, r2, r3 = runs(env)
    c1, c2 = worker_cmd(r1), worker_cmd(r2)
    assert c1[:2] == ["dsh-tui", "--"] and c1[2].startswith("整理 README") and len(c1) == 3
    assert "/qwen-code-" in c2[0] and c2[-2] == "-i" and c2[-1].startswith("整理 README")
    assert r1["worker"] == "1017" and r2["worker"] == "qwen" and r3["worker"] == "1017"
    for cmd in (c1, c2):  # the budget and model flags belong to claude-api only
        assert "--max-budget-usd" not in cmd and "--model" not in cmd
    bad = await w.dispatch("t", worker="gpt")
    assert not bad["ok"] and "claude-api、1017、qwen" in bad["error"] and len(runs(env)) == 3


@pytest.mark.asyncio
async def test_dispatch_in_chosen_folder_with_model(env):
    folder = Path.home()  # must be inside the home directory
    w = env["make"]()
    r = await w.dispatch("說 hello", name="x", folder=str(folder), model="Opus", effort="high")
    assert r["ok"] and r["folder"] == str(folder) and r["model"] == "opus" and r["effort"] == "high"
    run = runs(env)[0]
    cmd = worker_cmd(run)
    assert run["cwd"] == str(folder)
    assert cmd[cmd.index("--model") + 1] == "opus" and cmd[cmd.index("--effort") + 1] == "high"


@pytest.mark.asyncio
async def test_the_terminal_opens_in_the_deepest_orca_workspace_holding_the_folder(env, monkeypatch):
    """Orca only takes its own workspaces' paths (probed ); run.sh cds into the folder itself."""
    sub = env["home"] / "sub"
    sub.mkdir()
    monkeypatch.setenv("FAKE_ORCA_WORKSPACES", json.dumps(["/", str(env["home"])]))
    w = env["make"]()
    monkeypatch.setattr(W.Workers, "_cwd", lambda self, folder: sub)
    assert (await w.dispatch("說 hello", name="deep", folder="sub"))["ok"]
    create = orca_calls(env, "create")[0]
    assert create[create.index("--worktree") + 1] == f"path:{env['home']}"
    monkeypatch.setenv("FAKE_ORCA_WORKSPACES", json.dumps([str(env["tmp"] / "elsewhere")]))
    r = await w.dispatch("說 hello", name="nowhere", folder="sub")
    assert not r["ok"] and "工作區" in r["error"]


@pytest.mark.asyncio
async def test_fable_is_a_dispatchable_model(env):
    """「幫我問 Fable」: fable is Claude's newest model."""
    w = env["make"]()
    r = await w.dispatch("說 hello", name="f", model="Fable")
    assert r["ok"] and r["model"] == "fable"
    cmd = worker_cmd(runs(env)[0])
    assert cmd[cmd.index("--model") + 1] == "fable"


@pytest.mark.asyncio
async def test_dispatch_rejects_bad_input_without_running_orca(env):
    w = env["make"]()
    assert not (await w.dispatch("", name="x"))["ok"]
    assert "不在使用者家目錄" in (await w.dispatch("t", folder="/etc"))["error"]
    assert "不支援的模型" in (await w.dispatch("t", model="gpt"))["error"]
    assert "不支援的 effort" in (await w.dispatch("t", effort="max"))["error"]
    assert not orca_calls(env) and not calls(env)


@pytest.mark.asyncio
async def test_dispatch_failure_is_reported(env):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:fail 說 hello", name="bad")
    assert not r["ok"] and "pty spawn failed" in r["error"]
    assert w.mine == {}
    assert env["events"][-1][0] == "worker_dispatch_failed"


@pytest.mark.asyncio
async def test_orca_not_running_is_said_plainly(env, monkeypatch):
    w = env["make"]()
    monkeypatch.setenv("FAKE_ORCA_DOWN", "1")
    r = await w.dispatch("說 hello", name="x")
    assert not r["ok"] and "Orca 沒開或開不出工人，派不出去" in r["error"]
    monkeypatch.delenv("FAKE_ORCA_DOWN")
    monkeypatch.setattr(W.ot, "ORCA", str(env["tmp"] / "no-such-orca"))  # the CLI itself is missing
    r = await w.dispatch("說 hello", name="x")
    assert not r["ok"] and "Orca 沒開或開不出工人，派不出去" in r["error"]
    assert env["events"][-1][0] == "worker_dispatch_failed"


@pytest.mark.asyncio
async def test_odd_or_held_names_still_dispatch(env):
    w = env["make"]()
    a = await w.dispatch("說 hello", name="#Job_1!")  # names keep a-z 0-9 - _ . 中文 and spaces only
    b = await w.dispatch("說 hello", name="job_1")  # an open worker already holds that name
    c = await w.dispatch("說 hello", name="w1a2b3c")  # shaped like a worker id
    d = await w.dispatch("說 hello", name="測試")
    assert a["ok"] and a["name"] == "job_1"
    assert b["ok"] and b["name"] == "job_1 2"
    assert c["ok"] and c["name"] == "n-w1a2b3c" and d["ok"] and d["name"] == "測試"


@pytest.mark.asyncio
async def test_task_starting_with_a_dash_stays_the_task(env):
    w = env["make"]()
    r = await w.dispatch("-n 說 hello", name="dash")
    assert r["ok"]
    cmd = worker_cmd(runs(env)[0])
    assert cmd[-2] == "--" and cmd[-1].startswith("-n 說 hello")


@pytest.mark.asyncio
async def test_done_is_reported_once_with_result(env):
    w = env["make"]()
    r = await w.dispatch("說 hello", name="verify hello")
    assert w.changes() == []  # working: nothing to report
    ev = await next_changes(w)
    assert [(e["id"], e["state"], e["result"]) for e in ev] == [(r["id"], "done", "hello")]
    await asyncio.sleep(0.5)
    assert w.changes() == [] and await next_changes(w, 1) == []  # once per state


@pytest.mark.asyncio
async def test_blocked_is_reported_with_question(env):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:blocked 改設定", name="q", worker="1017")
    ev = await next_changes(w)
    assert ev[0]["id"] == r["id"] and ev[0]["state"] == "blocked" and "分支" in ev[0]["result"]


@pytest.mark.asyncio
async def test_qwen_stuck_on_trust_folder_is_blocked_and_never_answered(env):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:trust 整理", name="qw", worker="qwen")
    ev = await next_changes(w)
    assert ev[0]["id"] == r["id"] and ev[0]["state"] == "blocked" and "信任資料夾" in ev[0]["result"]
    assert not orca_calls(env, "send")  # she tells the user; she does not answer it


@pytest.mark.asyncio
async def test_a_failed_worker_is_reported_as_failed(env):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:exit1 改設定", name="boom")
    ev = await next_changes(w)
    assert [(e["id"], e["state"]) for e in ev] == [(r["id"], "failed")] and "boom" in ev[0]["result"]


# --- Claude API at its limit → the same task goes to 1017 by itself ------------------------------------

@pytest.mark.parametrize("text", [
    "Credit balance is too low",
    "API Error: 400 {\"type\":\"error\",\"error\":{\"type\":\"invalid_request_error\",\"message\":\"Your credit "
    "balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits.\"}}",
    "You have reached your specified API usage limits. You will regain access on at 00:00 UTC.",
    "This organization has reached its monthly spend limit",
    "Your prepaid credits have expired",
    "billing_error: payment required",
])
def test_api_limit_messages_are_recognised(text):
    assert W.api_limit(text)


@pytest.mark.parametrize("text", ["boom", "", "Error: ENOENT no such file", "rate_limit_error: too many requests",
                                  "▶ claude-api -p（bypassPermissions）：修 billing 頁面的 spend limit 文案\n\nboom"])
def test_other_failures_are_not_an_api_limit(text):
    assert not W.api_limit(text)  # the task line on top of the screen is the user's words, not the API's answer


@pytest.mark.asyncio
async def test_claude_api_at_its_limit_is_reassigned_to_1017(env, tmp_path):
    folder = Path.home()  # any folder in the user's home: the 1017 worker opens in the same one
    w = env["make"]()
    r = await w.dispatch("SCRIPT:credit 整理 README", name="readme", folder=str(folder))
    ev = await next_changes(w)
    assert [(e["id"], e["state"]) for e in ev] == [(r["id"], "failed")]
    assert "Claude API 到上限了，已改派 1017" in ev[0]["result"] and "credit balance" in ev[0]["result"].lower()
    rs = runs(env)
    assert len(rs) == 2 and rs[1]["worker"] == "1017" and rs[1]["counter"] is True
    assert worker_cmd(rs[1])[-1] == worker_cmd(rs[0])[-1]  # the same task, word for word
    assert rs[1]["cwd"] == rs[0]["cwd"] == str(folder)
    new = ev[0]["reassigned_to"]
    assert new != r["id"] and w.mine[new]["worker"] == "1017"
    p = await w.progress(r["id"])
    assert p["state"] == "failed"
    done = await next_changes(w)  # the 1017 worker is an ordinary worker: reported when it finishes
    assert [(e["id"], e["state"]) for e in done] == [(new, "done")]
    assert any(e == "worker_reassigned" and k["id"] == r["id"] and k["to"] == new for e, k in env["events"])


@pytest.mark.asyncio
async def test_a_plain_failure_is_not_reassigned(env):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:exit1 改設定", name="boom")
    ev = await next_changes(w)
    assert [(e["id"], e["state"]) for e in ev] == [(r["id"], "failed")]
    assert "reassigned_to" not in ev[0] and "改派" not in ev[0]["result"]
    assert len(runs(env)) == 1


@pytest.mark.asyncio
async def test_a_reassigned_1017_with_a_plain_failure_is_only_reported(env):
    w = env["make"]()
    await w.dispatch("SCRIPT:credit SCRIPT:exit1 改設定", name="twice")
    first = await next_changes(w)
    new = first[0]["reassigned_to"]
    second = await next_changes(w)
    assert [(e["id"], e["state"]) for e in second] == [(new, "failed")] and "reassigned_to" not in second[0]
    assert second[0]["result"].startswith("1017 也沒做成：")
    await asyncio.sleep(1.5)
    assert w.changes() == [] and len(runs(env)) == 2  # not an API limit: no Qwen


@pytest.mark.parametrize("text", ["turn error · 402 Insufficient Balance", "turn error · 402 Payment Required",
                                  "回合出错 · 402 status code (no body)", "turn error · insufficient_quota"])
def test_deepinfra_limit_as_dsh_tui_shows_it_is_recognised(text):
    assert W.api_limit(text, "1017")


@pytest.mark.parametrize("text", ["turn error · 400 invalid request", "turn error · 429 rate limit", "✦ 做好了"])
def test_other_dsh_tui_errors_are_not_a_limit(text):
    assert not W.api_limit(text, "1017")


@pytest.mark.asyncio
async def test_1017_at_its_limit_is_reassigned_to_qwen(env):
    """dsh-tui does not exit on a 402: the turn ends, the TUI stays open with "turn error · 402 …" on screen."""
    w = env["make"]()
    r = await w.dispatch("SCRIPT:credit SCRIPT:credit1017 整理 README", name="chain")
    first = await next_changes(w)
    mid = first[0]["reassigned_to"]
    second = await next_changes(w)
    assert [(e["id"], e["state"]) for e in second] == [(mid, "failed")]
    assert "1017 也到上限了，已改派 Qwen" in second[0]["result"]
    last = second[0]["reassigned_to"]
    rs = runs(env)
    assert len(rs) == 3 and rs[2]["worker"] == "qwen"
    assert worker_cmd(rs[2])[-1] == worker_cmd(rs[0])[-1]  # the same task, word for word
    assert rs[2]["cwd"] == rs[0]["cwd"]
    assert w.mine[last]["reassigned_from"] == mid and w.mine[mid]["reassigned_from"] == r["id"]
    assert (await w.progress(mid))["state"] == "failed"  # stays failed though its TUI is still open
    third = await next_changes(w)
    assert [(e["id"], e["state"]) for e in third] == [(last, "done")]


@pytest.mark.asyncio
async def test_qwen_failing_at_the_end_of_the_chain_is_only_reported(env):
    w = env["make"]()
    await w.dispatch("SCRIPT:credit SCRIPT:credit1017 SCRIPT:exit1 整理", name="chain")
    await next_changes(w)
    second = await next_changes(w)
    last = second[0]["reassigned_to"]
    third = await next_changes(w)
    assert [(e["id"], e["state"]) for e in third] == [(last, "failed")] and "reassigned_to" not in third[0]
    assert third[0]["result"].startswith("Qwen 也沒做成：")
    await asyncio.sleep(1.5)
    assert w.changes() == [] and len(runs(env)) == 3


# review 1, 2: only the provider's own error row counts, never the model's answer or the task text
@pytest.mark.parametrize("worker", ["1017", "qwen"])
def test_an_answer_that_mentions_402_or_payment_is_not_a_limit(worker):
    said = "> 修錯誤\n✦ 看了 server.py 第 402 行，順便處理 payment required 與 insufficient balance 的錯誤\n"
    assert not W.limit_line(said, worker)


def test_qwen_limit_is_read_from_its_api_error_row_only():
    assert "402" in W.limit_line("✦ 處理中\n✕ [API Error: 402 Insufficient balance]\n", "qwen")
    assert W.limit_line("[API Error: insufficient_quota: you exceeded your current quota]", "qwen")
    assert not W.limit_line("✕ [API Error: 500 Internal Server Error]", "qwen")


@pytest.mark.asyncio
@pytest.mark.parametrize("worker", ["1017", "qwen"])
async def test_a_tui_that_answers_about_402_is_done_not_failed(env, worker):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:say402 修錯誤", name="say", worker=worker)
    ev = await next_changes(w)
    assert [(e["id"], e["state"]) for e in ev] == [(r["id"], "done")] and len(runs(env)) == 1


@pytest.mark.asyncio
async def test_a_multi_line_task_mentioning_insufficient_balance_is_not_a_limit(env):
    w = env["make"]()
    r = await w.dispatch("整理錯誤處理：\ninsufficient balance 時要提示使用者\npayment required 也一樣", name="ml",
                         worker="1017")
    ev = await next_changes(w)
    assert [(e["id"], e["state"]) for e in ev] == [(r["id"], "done")] and len(runs(env)) == 1


# review 3: a worker is reassigned at most once, though its old 402 row stays on screen
@pytest.mark.asyncio
async def test_a_1017_that_runs_another_turn_with_the_old_402_row_is_not_reassigned_again(env):
    w = env["make"]()
    await w.dispatch("SCRIPT:credit SCRIPT:credit1017 整理", name="again")
    mid = (await next_changes(w))[0]["reassigned_to"]
    await next_changes(w)  # 1017 at its limit → Qwen
    await next_changes(w)  # Qwen done
    f = env["tmp"] / "orca" / f"{w.mine[mid]['handle']}.json"  # the user types in the 1017 terminal: another turn
    t = json.loads(f.read_text())
    t["created"] = time.time()
    f.write_text(json.dumps(t))
    await wait_state(w, mid, "working", 3)
    await asyncio.sleep(1.5)
    later = await next_changes(w, 3)
    assert all(e["state"] != "failed" and "reassigned_to" not in e for e in later)
    assert len(runs(env)) == 3


# review 4: the row found when judging is the one used, even when it is far up the screen
@pytest.mark.asyncio
async def test_a_402_row_far_up_the_screen_still_reassigns_and_is_quoted(env):
    w = env["make"]()
    await w.dispatch("SCRIPT:credit SCRIPT:credit1017 SCRIPT:tail 整理", name="tail")
    mid = (await next_changes(w))[0]["reassigned_to"]
    second = await next_changes(w)
    assert second[0]["id"] == mid and "1017 也到上限了，已改派 Qwen" in second[0]["result"]
    assert "402 Insufficient Balance" in second[0]["result"]


# review 5: where a worker came from is in its run record, so a restart still knows it
@pytest.mark.asyncio
async def test_a_restart_mid_chain_still_says_also_and_names_from_the_original(env):
    w = env["make"]()
    r = await w.dispatch("SCRIPT:credit SCRIPT:credit1017 整理", name="chain")
    mid = (await next_changes(w))[0]["reassigned_to"]
    assert runs(env)[1]["from"] == r["id"]
    w2 = env["make"]()  # the service restarts while the 1017 worker runs
    ev = await next_changes(w2)
    assert ev[0]["id"] == mid and "1017 也到上限了，已改派 Qwen（新工人「chain-qwen」）" in ev[0]["result"]


# review 6: a resumed conversation cannot move to 1017
@pytest.mark.asyncio
async def test_a_resumed_claude_worker_at_its_limit_is_not_reassigned(env):
    w = env["make"]()
    first = await w.dispatch("說 hello", name="hello")
    await wait_state(w, first["id"], "done")
    w.changes()  # its "done" report
    r = await w.dispatch("SCRIPT:credit 接著做", name="more", resume="hello")
    ev = await next_changes(w)
    assert [(e["id"], e["state"]) for e in ev] == [(r["id"], "failed")] and "reassigned_to" not in ev[0]
    assert "Claude API 到上限了；這件是接著之前的對話做的，1017 接不上，沒有改派" in ev[0]["result"]
    assert len(runs(env)) == 2


# review 7: at the limit but the task cannot be read back → still said
def test_a_limit_without_the_task_text_is_still_said(env):
    w = env["make"]()
    w.mine["w000009"] = {"name": "x", "worker": "claude-api", "kind": "task", "cwd": "",
                         "result": "Credit balance is too low"}
    more = w._reassign_if_limit("w000009")  # no run record to read the task from
    assert "Claude API 到上限了，但拿不到任務原文，沒有改派" in more["result"] and "reassigned_to" not in more
    assert not runs(env)


# review 8: the next worker's name comes from the original name, not from a name with a random tail
@pytest.mark.asyncio
async def test_names_down_the_chain_come_from_the_original_name(env, monkeypatch):
    w = env["make"]()
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    assert (await w.dispatch("整理", name="chain-1017", worker="1017"))["ok"]  # holds the 1017 worker's name
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "1")
    await w.dispatch("SCRIPT:credit SCRIPT:credit1017 整理", name="chain")
    mid = (await next_changes(w))[0]["reassigned_to"]
    assert w.mine[mid]["name"] == "chain-1017 2"
    last = (await next_changes(w))[0]["reassigned_to"]
    assert w.mine[last]["name"] == "chain-qwen"


@pytest.mark.asyncio
async def test_progress_reads_the_screen_and_cancel_resolves_that_one(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "3")
    w = env["make"]()
    a = await w.dispatch("說 hello", name="first-job")
    b = await w.dispatch("說 hello", name="second-job")
    assert (await w.progress())["id"] == b["id"]  # "剛剛那件" = the last one
    p = await w.progress("first")
    assert p["ok"] and p["id"] == a["id"] and p["state"] == "working" and p["name"] == "first-job"
    assert "處理中" in p["screen"] and "處理中" in p["detail"]  # what is on the worker's screen now
    c = await w.cancel()  # "那件" now = the one just talked about
    assert c["ok"] and c["id"] == a["id"] and c["state"] == "stopped"
    assert targets(env, "interrupt") == [a["id"]]
    assert not orca_calls(env, "close")  # the one-shot job ended on Ctrl-C
    assert (await w.progress(a["id"]))["state"] == "stopped"
    ev = await next_changes(w, 6)
    assert [e["id"] for e in ev] == [b["id"]]  # a cancelled worker is not reported as done
    s = await w.status()
    stopped = [x for x in s["my_finished_or_stopped"] if x["id"] == a["id"]][0]
    assert stopped["state"] == "stopped" and "result" not in stopped and "沒有做完" in stopped["note"]
    assert stopped["ended"] > time.time() - 60


@pytest.mark.asyncio
async def test_cancel_closes_what_ctrl_c_did_not_end(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "5")
    w = env["make"]()
    tui = await w.dispatch("整理 README", name="tui", worker="1017")  # a TUI stays open after the stop key
    stub = await w.dispatch("SCRIPT:stubborn 說 hello", name="stubborn")
    assert (await w.cancel("tui"))["ok"] and (await w.cancel("stubborn"))["ok"]
    assert targets(env, "interrupt") == [tui["id"], stub["id"]]
    assert targets(env, "close") == [tui["id"], stub["id"]]
    assert (await w.progress("tui"))["state"] == "stopped"  # the terminal is closed
    r = await w.cancel("tui")  # already ended
    assert not r["ok"] and "已經結束" in r["error"] and len(orca_calls(env, "interrupt")) == 2


@pytest.mark.asyncio
async def test_only_her_own_workers_can_be_stopped(env, monkeypatch):
    """Story 24: only a terminal with a run record is hers; the user's terminals and a subscription claude never."""
    monkeypatch.setenv("FAKE_ORCA_TERMINALS", json.dumps({
        **USER_TERMINALS,
        "term_u2": {"title": "my-deepseek", "worktreePath": "/", "agentIdentity": "dsh", "state": "working"},
        "term_u3": {"title": "sub-claude", "worktreePath": "/", "agentIdentity": "claude", "state": "working"}}))
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    w = env["make"]()
    r = await w.cancel("someone-elses-session")
    assert not r["ok"] and "找不到" in r["error"]
    for ref in ("my-shell", "term_u1", "my-deepseek", "term_u2", "sub-claude", "term_u3"):  # not workers at all
        assert not (await w.cancel(ref))["ok"], ref
    assert not orca_calls(env, "interrupt") and not orca_calls(env, "close") and not calls(env)
    mine = await w.dispatch("說 hello", name="mine")
    s = await w.status(with_ids=True)
    assert {x["id"] for x in s["running"] if x.get("mine")} == {mine["id"]}  # the user's terminals are not listed
    meta = env["runs"] / mine["id"] / "meta.json"
    meta.rename(meta.with_suffix(".old"))  # without its run record a terminal is not hers to stop
    r = await w.cancel("mine")
    assert not r["ok"] and "不是小妹開的" in r["error"] and not orca_calls(env, "interrupt")
    meta.with_suffix(".old").rename(meta)
    r = await w.cancel("mine")
    assert r["ok"] and targets(env, "interrupt") == [mine["id"]]


@pytest.mark.asyncio
async def test_status_lists_orca_workers_and_subscription_sessions_together(env, monkeypatch):
    sid = "11111111-2222-3333-4444-555555555555"
    (env["sessions"] / "4242.json").write_text(json.dumps({"statusUpdatedAt": time.time() * 1000 - 600_000}))
    (env["projects"] / "p").mkdir()
    (env["projects"] / "p" / f"{sid}.jsonl").write_text(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "已推到 main，做完了。"}]}}) + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 4242, "cwd": str(Path.home() / "proj"), "kind": "interactive", "name": "鍵盤開的對話",
         "sessionId": sid, "status": "idle"},
        {"pid": 4343, "cwd": "/x", "kind": "interactive", "name": "正在跑的對話", "sessionId": "b" * 36,
         "status": "busy"}]))
    bg_job(env, "sub-done")  # the user's own `claude --bg` sessions
    q = bg_job(env, "sub-asks", "SCRIPT:blocked 改設定")
    w = env["make"]()
    done = await w.dispatch("說 hello", name="verify hello")
    asks = await w.dispatch("SCRIPT:blocked 改設定", name="asks", worker="1017")
    await wait_state(w, done["id"], "done")
    await wait_state(w, asks["id"], "blocked")
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    slow = await w.dispatch("整理 README", name="slow-1017", worker="1017")
    while json.loads((env["jobs"] / q / "state.json").read_text()).get("state") != "blocked":
        await asyncio.sleep(0.2)
    s = await w.status(with_ids=True)
    assert s["ok"] and s["total_live"] == 6  # 4 subscription sessions + 2 open Orca workers
    assert s["orca_ok"] and s["subscription_ok"] and s["notes"] == []
    assert {x["name"]: x["mine"] for x in s["running"]} == {"正在跑的對話": False, "slow-1017": True}
    assert {x["name"]: x["mine"] for x in s["waiting_for_user"]} == {"sub-asks": False, "asks": True}
    assert [x["name"] for x in s["background_done"]] == ["sub-done"]
    orca = [x for x in s["running"] + s["waiting_for_user"] if x["mine"]]
    assert all(x["host"] == "orca" and x["cleanup"] == "keep" for x in orca)
    assert {x["name"]: (x["worker"], x["id"]) for x in orca} == {"slow-1017": ("1017", slow["id"]),
                                                                 "asks": ("1017", asks["id"])}
    fin = s["my_finished_or_stopped"]
    assert [(x["name"], x["state"], x["result"]) for x in fin] == [("verify hello", "done", "hello")]
    idle = s["open_idle"][0]
    assert idle["name"] == "鍵盤開的對話" and idle["last_said"] == "已推到 main，做完了。" and idle["idle_min"] == 10
    assert idle["folder"] == "~/proj" and not idle["mine"] and idle["guess"] == "looks_done"
    assert "在跑 2 件：正在跑的對話、slow-1017" in s["summary"] and "背景做完 1 件：sub-done" in s["summary"]
    assert "卡住等使用者 2 件" in s["summary"] and "asks（" in s["summary"] and "看起來做完 1 個" in s["summary"]
    assert "Orca 工人最近結束 1 件：verify hello（做完）" in s["summary"]
    assert "my-shell" not in json.dumps(s, ensure_ascii=False)  # the user's own Orca terminal is not a worker


@pytest.mark.asyncio
async def test_status_reports_orca_only_when_claude_sessions_fails(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    w = env["make"](sessions_cmd=str(env["tmp"] / "no-claude-sessions"))
    await w.dispatch("說 hello", name="verify hello")
    s = await w.status()
    assert s["ok"] and not s["subscription_ok"] and s["orca_ok"]
    assert [x["name"] for x in s["running"]] == ["verify hello"] and s["open_idle"] == [] and s["total_live"] == 1
    assert "訂閱版那邊讀不到" in s["summary"] and any("訂閱版那邊讀不到" in n for n in s["notes"])
    assert any(e == "subscription_sessions_failed" for e, _ in env["events"])
    # claude-sessions itself runs but `claude agents` fails → the same answer
    broken = env["tmp"] / "claude-broken"
    broken.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    broken.chmod(0o755)
    s = await env["make"](claude=str(broken)).status()
    assert s["ok"] and not s["subscription_ok"] and [x["name"] for x in s["running"]] == ["verify hello"]
    assert "訂閱版那邊讀不到" in s["summary"]


@pytest.mark.asyncio
async def test_status_without_orca_still_lists_subscription_sessions(env, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 4343, "cwd": "/x", "kind": "interactive", "name": "正在跑的對話", "sessionId": "b" * 36,
         "status": "busy"}]))
    monkeypatch.setenv("FAKE_ORCA_DOWN", "1")
    w = env["make"]()
    s = await w.status()
    assert s["ok"] and s["subscription_ok"] and not s["orca_ok"]
    assert [x["name"] for x in s["running"]] == ["正在跑的對話"] and "Orca 沒開" in s["summary"]
    w2 = env["make"](sessions_cmd=str(env["tmp"] / "no-claude-sessions"))  # both sides unreadable
    s = await w2.status()
    assert not s["ok"] and "Orca" in s["error"] and "訂閱版" in s["error"]


@pytest.mark.asyncio
async def test_the_only_state_is_the_run_records_and_a_restart_reads_them(env, monkeypatch):
    """Story 30: Orca keeps no labels or exit codes, so each worker's state is its run record (RUNS/<id>/) plus
    what Orca lists; nothing else is written."""
    monkeypatch.setenv("DUPLEX_WORKERS", str(env["tmp"] / "workers.json"))  # the old registry path: never written
    w = env["make"]()

    def files():
        return {str(p.relative_to(env["tmp"])) for p in env["tmp"].rglob("*")
                if p.is_file() and p.relative_to(env["tmp"]).parts[0] not in ("orca", "orca.jsonl", "calls.jsonl",
                                                                              "runs")}  # the fakes' own records
    before = files()
    r = await w.dispatch("說 hello", name="keep-me")
    k = await w.dispatch("說 hello", name="kill-me", worker="1017")
    await w.cancel("kill-me")
    assert (await next_changes(w))[0]["id"] == r["id"]
    await w.status()
    assert files() == before, files() - before
    assert {d.name for d in env["runs"].iterdir()} == {r["id"], k["id"]}
    assert json.loads((env["runs"] / k["id"] / "meta.json").read_text())["stopped"] is True
    assert not hasattr(w, "registry")
    w2 = env["make"]()  # the service restarted: the workers are still known, from their run records
    p = await w2.progress("keep-me")
    assert p["ok"] and p["id"] == r["id"] and p["state"] == "done" and p["result"] == "hello"
    assert (await w2.progress("kill-me"))["state"] == "stopped" and k["id"] in w2.mine
    await asyncio.sleep(0.5)
    assert w2.changes() == [] and await next_changes(w2, 1) == []  # what ended before the restart is not re-announced


@pytest.mark.asyncio
async def test_a_worker_still_running_across_a_restart_is_reported_when_done(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "3")
    r = await env["make"]().dispatch("說 hello", name="long-job")
    w2 = env["make"]()
    assert w2.changes() == []
    ev = await next_changes(w2)
    assert [(e["id"], e["state"], e["result"]) for e in ev] == [(r["id"], "done", "hello")]


@pytest.mark.asyncio
async def test_continue_resumes_the_same_claude_conversation(env, monkeypatch):
    """Story 17: 「叫它接著做」 → a new one-shot worker with --resume <that worker's session id>, same folder."""
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "2")
    w = env["make"]()
    folder = Path.home()
    first = await w.dispatch("說 hello", name="verify hello", folder=str(folder))
    busy = await w.dispatch("說 hello", name="early", resume="verify hello")
    assert not busy["ok"] and "還在跑" in busy["error"]
    await wait_state(w, first["id"], "done")
    r = await w.dispatch("再說一次 hello", name="again", resume="verify hello")
    assert r["ok"] and r["folder"] == str(folder) and r["id"] != first["id"]
    run = runs(env)[-1]
    cmd = worker_cmd(run)
    assert cmd[cmd.index("--resume") + 1] == f"sid-{w.mine[first['id']]['handle']}" and run["cwd"] == str(folder)
    assert "--max-budget-usd" not in cmd
    tui = await w.dispatch("整理", name="tui", worker="1017")
    assert tui["ok"]
    r = await w.dispatch("繼續", resume="tui")
    assert not r["ok"] and "Claude" in r["error"]
    r = await w.dispatch("繼續", resume="zzz-unknown")
    assert not r["ok"] and "找不到" in r["error"]


def test_voice_tool_takes_a_worker_parameter():
    """The dispatch_worker tool Gemini sees: worker = claude-api / 1017 / qwen (story 1–3)."""
    import server as S
    tool = next(f for t in S.TOOLS for f in t.function_declarations if f.name == "dispatch_worker")
    props = tool.parameters.properties
    assert "worker" in props and all(k in props["worker"].description for k in ("1017", "qwen", "claude-api"))
    assert "worker" not in (tool.parameters.required or [])
    assert "Orca" in tool.description and "側邊欄" not in tool.description


def test_speakable_labels_and_guess():
    assert W.speakable("Mac·demo-counter-a·讀 HANDOFF-…") == "demo-counter-a：讀 HANDOFF-"
    assert W.speakable("bridge-cse-01x0example0", "~/orca/sample-meter-app/.claude/worktrees/x") == "sample-meter-app 的對話"
    assert W.speakable("verify hello") == "verify hello"
    assert W.speakable("Mac·scratch--00000f·<system-reminder> Th…") == "scratch--00000f"
    assert W.guess("這支 script 還沒 commit，要不要 push 你說一聲。") == "waiting_on_you"
    assert W.guess("我的建議：先接讀信。 在你回覆前，我不會 commit。") == "waiting_on_you"
    assert W.guess("今天的東西都已經 commit 並 push，下次不需要接手什麼。") == "looks_done"
    assert W.guess("我看了一下設定檔。") == "unclear"


@pytest.mark.asyncio
async def test_misheard_spoken_name_still_finds_the_worker(env):
    w = env["make"]()
    a = await w.dispatch("說 hello", name="boys-hello")
    await w.dispatch("整理 README", name="readme-fix")
    assert w.resolve("boy-say-hello") == a["id"]  # measured : "boys hello" heard as "boy-say-hello"
    assert w.resolve("zzz-unknown") is None
    r = await w.cancel("zzz-unknown")
    assert not r["ok"] and any(n.startswith("boys-hello") for n in r["my_workers"])


def rc_link(cloud: str, title: str) -> str:
    """One line as a Remote Control server prints it: OSC 8 link to the session, then the sidebar title."""
    return f"    \x1b]8;;https://claude.ai/code/session_{cloud}?from=cli\x07{title}\x1b]8;;\x07\n"


@pytest.mark.asyncio
async def test_status_names_sessions_by_their_sidebar_title(env, monkeypatch):
    cloud_a, cloud_b = "01EXAMPLE0000000000000C1", "01EXAMPLE000000000000000"
    log = env["tmp"] / "logs" / "rc-host.log"
    log.write_text("Connected\n" + rc_link(cloud_a, "舊標題") + rc_link(cloud_a, "櫃檯小妹 app 問題評估")
                   + rc_link(cloud_b, "Attached"))
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 1, "cwd": f"/Users/x/repo/.claude/worktrees/bridge-cse_{cloud_a}", "kind": "interactive",
         "name": f"Mac·bridge-cse_{cloud_a}·在「Mac·app-s-app-setu…", "sessionId": "a" * 36, "status": "busy"},
        {"pid": 1, "cwd": f"/Users/x/repo/.claude/worktrees/bridge-cse_{cloud_a}", "kind": "interactive",
         "name": f"Mac·bridge-cse_{cloud_a}·在「Mac·app-s-app-setu…", "sessionId": "a" * 36, "status": "busy"},
        {"pid": 2, "cwd": f"/Users/x/repo/.claude/worktrees/bridge-cse_{cloud_b}", "kind": "interactive",
         "name": "Mac·demo-shop·修正股價", "sessionId": "c" * 36, "status": "waiting"},
        {"pid": 3, "cwd": "/Users/x/proj", "kind": "interactive", "name": "Mac·caption-app·字幕斷線",
         "sessionId": "d" * 36, "status": "idle"}]))
    w = env["make"]()
    d = {"id": bg_job(env, "verify hello")}  # a subscription background session (`claude --bg`)
    while not w.job(d["id"]).get("bridgeSessionId"):  # the fake connects Remote Control a moment after it starts
        await asyncio.sleep(0.1)
    bridge = w.job(d["id"])["bridgeSessionId"]  # the fake writes cse_fake<id>; make it a real-looking cloud id
    cloud_w = "01" + "W" * 22
    state = env["jobs"] / d["id"] / "state.json"
    state.write_text(state.read_text().replace(bridge, "cse_" + cloud_w))
    s = await w.status()
    assert s["total_live"] == 4, "the duplicated entry counts once"
    running = [x for x in s["running"] if x["name"] != "verify hello"]
    assert [x["label"] for x in running] == ["櫃檯小妹 app 問題評估"]  # last title in the log wins
    assert running[0]["sidebar_title"] == "櫃檯小妹 app 問題評估"
    assert [x["label"] for x in s["waiting_for_user"]] == ["demo-shop：修正股價"], "'Attached' is not a title"
    assert s["open_idle"][0]["label"] == "caption-app：字幕斷線"  # no Remote Control link: its own name
    assert s["open_idle"][0]["sidebar_title"] == "Mac·caption-app·字幕斷線"
    with log.open("a") as f:  # a rename later in the log is picked up (only the new bytes are read)
        f.write(rc_link(cloud_w, "說哈囉的工人"))
    s = await w.status()
    worker = [x for x in s["running"] + s["background_done"] if x["name"] == "verify hello"][0]
    assert worker["label"] == "說哈囉的工人"


@pytest.mark.asyncio
async def test_only_sessions_linked_to_the_claude_app_are_in_its_sidebar(env, monkeypatch):
    """Measured against the 主機 Claude App: sessions with a bridgeSessionId and the App's own sessions are in
    the sidebar; tmux re-attached ones without a link and terminal sessions are not. A re-attached session's folder
    still names its old cloud session: the sidebar shows the live link's title, not that one."""
    old, live = "01EXAMPLE0000000000000B1", "01EXAMPLE000000000000001"
    (env["tmp"] / "logs" / "rc-host.log").write_text(rc_link(old, "示範舊標題…"))
    agents = [
        {"pid": 11, "cwd": f"/Users/x/qa/.claude/worktrees/bridge-cse_{old}", "kind": "interactive",
         "name": f"Mac·bridge-cse_{old}·11月13號跟11月14號的summa…", "sessionId": "a" * 36, "status": "idle"},
        {"pid": 12, "cwd": "/Users/x/repo/.claude/worktrees/bridge-cse_01EXAMPLE0000000000000AG", "kind": "interactive",
         "name": "Mac·bridge-cse_01EXAMPLE0000000000000AG·在", "sessionId": "b" * 36, "status": "idle"},
        {"pid": 13, "cwd": "/Users/x", "kind": "interactive", "name": "Mac·me·hi", "sessionId": "c" * 36,
         "status": "idle"},
        {"pid": 14, "cwd": "/Users/x/scratch", "kind": "interactive", "name": "remote control斷線自動重連",
         "sessionId": "d" * 36, "status": "idle"}]
    recs = {11: {"entrypoint": "claude-desktop", "tmux": "rck-QsoKze1Q:@35.%35", "bridgeSessionId": f"session_{live}"},
            12: {"entrypoint": "claude-desktop", "tmux": "rc-e0000002:@6.%6", "bridgeSessionId": ""},
            13: {"entrypoint": "cli", "bridgeSessionId": ""},
            14: {"entrypoint": "claude-desktop", "hostSessionId": "x"}}
    for pid, r in recs.items():
        (env["sessions"] / f"{pid}.json").write_text(json.dumps(r))
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps(agents))
    w = env["make"]()
    s = await w.status(with_ids=True)
    by = {x["name"]: x for x in s["open_idle"]}
    assert {n: x["in_sidebar"] for n, x in by.items()} == {
        f"Mac·bridge-cse_{old}·11月13號跟11月14號的summa…": True, "Mac·bridge-cse_01EXAMPLE0000000000000AG·在": False,
        "Mac·me·hi": False, "remote control斷線自動重連": True}
    assert by[f"Mac·bridge-cse_{old}·11月13號跟11月14號的summa…"]["sidebar_title"] == \
        f"Mac·bridge-cse_{old}·11月13號跟11月14號的summa…", "not the old link's 「Daily qa都是落後資訊…」"
    import server as S
    assert sorted(r["name"] for r in S.work_items(s)) == sorted(
        [f"Mac·bridge-cse_{old}·11月13號跟11月14號的summa…", "remote control斷線自動重連"])


# --- review fixes (B2, A2, 12c, 7) ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stopping_needs_an_exact_or_unique_match_never_a_guess(env):
    w = env["make"]()
    v = await w.dispatch("檢查語音", name="voice-check")
    s = await w.dispatch("修股票程式", name="stock-fix")
    assert w.match("demo-counter-b", strict=True) is None  # one shared word is not the same worker
    assert w.match("x", strict=True) is None  # too short to mean anything
    assert w.match("fix", strict=True) == s["id"]  # unique name substring
    assert w.match("voice-check", strict=True) == v["id"] and w.match(v["id"], strict=True) == v["id"]
    assert w.match("修股票", strict=True) is None  # task text is not enough to stop something
    r = await w.cancel("demo-counter-b")
    assert not r["ok"] and "找不到" in r["error"] and len(r["my_workers"]) == 2
    assert not orca_calls(env, "interrupt") and not orca_calls(env, "close")


@pytest.mark.asyncio
async def test_stop_by_worker_kind_when_only_one_of_that_kind_is_open(env, monkeypatch):
    """真機：「停掉 1017」was refused (only names matched) and the 1017 terminal stayed open. The kind works when
    exactly one of hers of that kind is open; two open → still asks which one."""
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "5")
    w = env["make"]()
    a = await w.dispatch("說 hello", name="counter-201307", worker="1017")
    await w.dispatch("檢查語音", name="voice-check")  # a claude-api worker: not a 1017
    r = await w.cancel("1017")
    assert r["ok"] and r["id"] == a["id"], r
    b = await w.dispatch("整理 README", name="tui-a", worker="1017")
    await w.dispatch("整理 docs", name="tui-b", worker="deepseek")
    r = await w.cancel("DeepSeek")
    assert not r["ok"] and "找不到" in r["error"] and b["id"] not in targets(env, "interrupt")


@pytest.mark.asyncio
async def test_progress_is_looser_but_does_not_guess(env):
    w = env["make"]()
    v = await w.dispatch("檢查語音", name="voice-check")
    await w.dispatch("修股票程式", name="stock-fix")
    assert w.resolve("修股票") is not None and w.resolve("修股票") != v["id"]  # unique task text
    assert w.resolve("demo-counter-b") is None
    assert w.resolve("x") is None
    r = await w.progress("demo-counter-b")
    assert not r["ok"] and r["my_workers"]
    a = await w.dispatch("a", name="check-one")
    await w.dispatch("b", name="check-two")
    assert w.resolve("check") is None and a["id"]  # two names contain it: ask, don't pick


def test_lookup_worker_is_told_never_to_read_the_saved_conversations():
    assert "duplex/history" in W.LOOKUP_TASK and "不記得以前的對話" in W.LOOKUP_TASK


# --- cleanup: sample sessions ---------------------------------
DAY = 24 * 60


@pytest.mark.parametrize("sample, want", [
    # e0000004
    ({"bucket": "idle", "host": "tmux", "typed_min": 6 * DAY, "git": {}, "last_said": "可以關了，都已 push。",
      "guess": "looks_done"}, "close"),  # re-attached after a reboot: no sidebar link, nothing to archive
    # e0000005
    ({"bucket": "idle", "host": "rc_server", "typed_min": 2 * DAY, "git": {}, "last_said": "已推上 main。",
      "guess": "looks_done", "url": "https://claude.ai/code/session_01X"}, "archive"),
    # e0000006 / e0000007
    ({"bucket": "idle", "host": "tmux", "typed_min": 8 * 60, "twin": "e0000007", "last_said": "好"}, "duplicate"),
    # e0000008
    ({"bucket": "idle", "host": "rc_server", "typed_min": 2 * DAY, "git": {},
      "last_said": "在你回覆前，我不會 commit。", "guess": "waiting_on_you"}, "ask"),
    # e0000002
    ({"bucket": "idle", "host": "tmux", "typed_min": 2 * DAY, "git": {"dirty": 0, "ahead": 6},
      "last_said": "已推到分支。", "guess": "looks_done"}, "ask"),
    # e0000009
    ({"bucket": "idle", "host": "rc_server", "typed_min": None, "standby": True}, "keep"),
    # e0000000
    ({"bucket": "idle", "host": "desktop", "typed_min": 30, "last_said": "x"}, "keep"),
    # e0000010
    ({"bucket": "idle", "host": "tmux", "typed_min": 6 * 60, "last_said": "要我先幫你備好檢查指令嗎？還有…"}, "hot"),
    # e0000011
    ({"bucket": "waiting", "host": "background", "state": "blocked", "typed_min": 3 * DAY}, "keep"),
])
def test_cleanup_classifies_real_samples(sample, want):
    assert W.classify(sample)[0] == want


@pytest.mark.asyncio
async def test_status_marks_twins_urls_standby_and_archivable(env, monkeypatch):
    home = Path.home()
    twin_dir = str(home / ".claude/worktrees/bridge-cse_01EXAMPLE0000000000000E1")
    a, b, old, seat = ("a" * 8 + "-1111-2222-3333-444444444444", "b" * 8 + "-1111-2222-3333-444444444444",
                       "c" * 8 + "-1111-2222-3333-444444444444", "d" * 8 + "-1111-2222-3333-444444444444")
    recs = {11: {"entrypoint": "sdk-cli", "bridgeSessionId": "session_01AAAAAAAAAAAAAAAAAAAAAA"},
            12: {"entrypoint": "claude-desktop", "tmux": "rc-bbbbbbbb:@1.%1",
                 "bridgeSessionId": "session_01BBBBBBBBBBBBBBBBBBBBBB"},
            13: {"entrypoint": "claude-desktop", "tmux": "rc-cccccccc:@2.%2",
                 "bridgeSessionId": "session_01CCCCCCCCCCCCCCCCCCCCCC"},
            14: {"entrypoint": "sdk-cli", "bridgeSessionId": "session_01DDDDDDDDDDDDDDDDDDDDDD"},
            15: {"entrypoint": "claude-desktop", "tmux": "rc-eeeeeeee:@3.%3"}}  # re-attached after a reboot: no bridge id
    for pid, r in recs.items():
        (env["sessions"] / f"{pid}.json").write_text(json.dumps(r))
    (env["projects"] / "p").mkdir()
    for sid in (a, b, old):
        (env["projects"] / "p" / f"{sid}.jsonl").write_text(json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "都已推上 main，做完了。"}]}}) + "\n")
    week = time.time() - 7 * 86400
    for sid in (a, b, old):
        f = env["tmp"] / "touched" / sid
        f.write_text("")
        os.utime(f, (week, week))
    (env["tmp"] / "logs" / "rc-1.log").write_text(rc_link("01CCCCCCCCCCCCCCCCCCCCCC", "<system-reminder> Th…") + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"cwd": twin_dir, "kind": "interactive", "name": "Mac·詢問sonnet", "sessionId": a, "status": "idle"},  # no pid
        {"pid": 11, "cwd": twin_dir, "kind": "interactive", "name": "Mac·詢問sonnet", "sessionId": a, "status": "idle"},
        {"pid": 12, "cwd": twin_dir, "kind": "interactive", "name": "Mac·詢問sonnet", "sessionId": b, "status": "idle"},
        {"pid": 13, "cwd": str(home / "proj"), "kind": "interactive", "name": "Mac·proj·權限設定完成", "sessionId": old,
         "status": "idle"},
        {"pid": 14, "cwd": str(home / "demo-shop"), "kind": "interactive", "name": "Mac·demo-shop", "sessionId": seat,
         "status": "idle"},
        {"pid": 15, "cwd": str(home / ".claude/worktrees/bridge-cse_01EEEEEEEEEEEEEEEEEEEEEE"), "kind": "interactive",
         "name": "x", "sessionId": "e" * 8 + "-1111-2222-3333-444444444444", "status": "idle"}]))
    w = env["make"]()
    s = await w.status(with_ids=True)
    by = {x["id"]: x for x in s["open_idle"]}
    assert set(by) == {"aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd", "eeeeeeee"}
    assert by["eeeeeeee"]["url"] == ""  # never from the folder name: that link is "not found" once re-attached
    assert by["aaaaaaaa"]["host"] == "rc_server" and by["bbbbbbbb"]["host"] == "tmux"  # the live one, not the pid-less
    assert by["aaaaaaaa"]["cleanup"] == by["bbbbbbbb"]["cleanup"] == "duplicate"
    assert "bbbbbbbb" in by["aaaaaaaa"]["why"]
    assert by["cccccccc"]["cleanup"] == "archive" and not by["cccccccc"]["label"].startswith("<")
    assert by["cccccccc"]["url"] == "https://claude.ai/code/session_01CCCCCCCCCCCCCCCCCCCCCC"
    assert by["dddddddd"]["standby"] and by["dddddddd"]["cleanup"] == "keep"



@pytest.mark.asyncio
async def test_read_session_returns_the_last_full_messages(env):
    w = env["make"]()
    sid = "5" * 8 + "-1111-2222-3333-" + "4" * 12
    d = env["projects"] / "p"
    d.mkdir(exist_ok=True)
    long = "很長" * 1000
    rows = [("user", "幫我評估 SayIt"), ("assistant", [{"type": "text", "text": "結論：選 1"}]),
            ("user", [{"type": "tool_result", "tool_use_id": "x", "content": "工具輸出"}]),
            ("user", "<command-name>/clear</command-name>"), ("assistant", [{"type": "text", "text": long}])]
    (d / f"{sid}.jsonl").write_text("\n".join(json.dumps({"type": t, "message": {"content": c}}) for t, c in rows))
    msgs = w.messages(sid)
    assert [m["who"] for m in msgs] == ["使用者", "Claude", "Claude"] and msgs[1]["text"] == "結論：選 1"
    assert "中間略" in msgs[2]["text"] and len(msgs[2]["text"]) < W.READ_MAX + 20
    assert len(w.messages(sid, 1)) == 1



@pytest.mark.asyncio
async def test_read_session_finds_an_open_session_by_its_name(env, monkeypatch):
    sid = "11111111-2222-3333-4444-555555555555"
    (env["sessions"] / "4242.json").write_text(json.dumps({"statusUpdatedAt": time.time() * 1000}))
    (env["projects"] / "p").mkdir()
    (env["projects"] / "p" / f"{sid}.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "message": {"content": "選 1 還是 2？"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "建議選 1，因為比較穩。"}]}}]))
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 4242, "cwd": str(Path.home() / "proj"), "kind": "interactive", "name": "詢問sonnet",
         "sessionId": sid, "status": "idle"}]))
    w = env["make"]()
    r = await w.read_session("詢問 sonnet")
    assert r["ok"] and r["label"] == "詢問sonnet" and r["messages"][-1]["text"] == "建議選 1，因為比較穩。"
    miss = await w.read_session("不存在")
    assert not miss["ok"] and "找不到" in miss["error"] and miss["candidates"]



@pytest.mark.asyncio
async def test_a_conversation_still_open_in_a_terminal_is_not_typed_into(env, monkeypatch):
    """Terminal conversations live in the session host: one the CLI still opened is not in the host,
    so she does not type into its window."""
    sid = "a" * 8 + "-1111-2222-3333-444444444444"
    (env["sessions"] / "999970.json").write_text(json.dumps({"entrypoint": "cli"}))
    (env["projects"] / "p").mkdir(exist_ok=True)
    (env["projects"] / "p" / f"{sid}.jsonl").write_text(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "要推嗎？"}]}}) + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 999970, "cwd": str(env["home"] / "pt"), "kind": "interactive", "name": "Mac·pt", "sessionId": sid,
         "status": "idle"}]))
    w = env["make"]()
    row = next(x for x in (await w.status(with_ids=True))["open_idle"] if x["id"] == "aaaaaaaa")
    r = await w.send_direct(row, "好")
    assert r["ok"] is False and "不能送" in r["note"], r


@pytest.mark.asyncio
async def test_stale_permission_status_is_not_shown_as_waiting(env, monkeypatch):
    """demo-autoclose: `claude agents` kept "permission prompt" after the session had finished its
    turn. Only a tool call with no result in the transcript makes it 「等你核准權限」."""
    home = Path.home()
    sids = {c: c * 8 + "-1111-2222-3333-444444444444" for c in "fg"}
    p = env["projects"] / "p"
    p.mkdir(exist_ok=True)
    (p / f"{sids['f']}.jsonl").write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git push origin main"}}]}}) + "\n")
    (p / f"{sids['g']}.jsonl").write_text("\n".join(json.dumps(o) for o in (
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "五張都關了。"}]}})) + "\n")
    for pid, c in ((999921, "f"), (999922, "g")):
        (env["sessions"] / f"{pid}.json").write_text(json.dumps({"entrypoint": "claude-desktop"}))
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": pid, "cwd": str(home / f"p{c}"), "kind": "interactive", "name": f"Mac·p{c}", "sessionId": sids[c],
         "status": "waiting", "waitingFor": "permission prompt"} for pid, c in ((999921, "f"), (999922, "g"))]))
    st = await env["make"]().status()
    waiting = {x["name"]: x for x in st["waiting_for_user"]}
    assert list(waiting) == ["Mac·pf"] and waiting["Mac·pf"]["waiting_for"] == "等你核准權限"
    assert [x["name"] for x in st["open_idle"]] == ["Mac·pg"]


@pytest.mark.asyncio
async def test_sending_into_the_users_orca_terminal_never_types_into_a_shell(env, monkeypatch):
    """The user's own Orca terminal (「能」), reached by relay / connect (send_direct → _send_orca): a
    terminal with no agent Orca recognises (text would run as a command) is refused; a choice box takes only a number,
    sent without Enter."""
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", "[]")
    monkeypatch.setenv("FAKE_ORCA_TERMINALS", json.dumps({
        "term_q": {"title": "my-qwen-2026", "worktreePath": "/x/qwen-play", "agentIdentity": "qwen-code"},
        "term_sh": {"title": "zsh", "worktreePath": "/x/orca-config"},
        "term_cl": {"title": "sub", "worktreePath": "/x/sub", "agentIdentity": "claude"},
        "term_st": {"title": "stuck", "worktreePath": "/x/st", "agentIdentity": "qwen-code", "state": "blocked"},
        "term_wt": {"title": "asking", "worktreePath": "/x/wt", "agentIdentity": "qwen-code", "state": "waiting"},
        "term_re": {"title": "repl", "worktreePath": "/x/r"},
        "term_dq": {"title": "done-qwen", "worktreePath": "/x/dq"},  # its qwen exited: a shell now
    }))
    w = env["make"]()

    def send(handle, text):
        return w._send_orca({"handle": handle, "where": handle}, text)

    def sent():
        return [(a[a.index("--terminal") + 1], a[a.index("--text") + 1]) for a in orca_calls(env, "send")]
    assert send("term_q", "幫我看一下測試")["ok"]
    assert sent() == [("term_q", "幫我看一下測試")]
    assert not send("term_sh", "ls")["ok"]  # a shell
    assert send("term_cl", "好")["ok"] and sent()[-1] == ("term_cl", "好")  # a Claude in his tab
    assert not send("term_re", "好")["ok"]  # not an agent Orca recognises (a REPL, vim, ssh…)
    assert not send("term_dq", "好")["ok"]  # its worker exited
    assert not send("term_st", "好")["ok"]  # a choice box takes only a number
    assert send("term_st", "2")["ok"] and sent()[-1] == ("term_st", "2")
    assert not send("term_wt", "選第二個好了")["ok"]  # `waiting` (a question box) takes only a number too
    assert send("term_wt", "1")["ok"] and sent()[-1] == ("term_wt", "1")
    assert len(sent()) == 4
    enters = ["--enter" in a for a in orca_calls(env, "send")]
    assert enters == [True, True, False, False]  # a digit into a choice box goes without Enter


@pytest.mark.asyncio
async def test_find_to_stop_never_runs_orca_itself(env):
    """It is called on the event loop: an Orca call that hangs must not freeze the voice service."""
    d = await env["make"]().dispatch("說 hello", name="verify hello")
    w = env["make"]()  # restarted: nothing read yet
    n = len(orca_calls(env))
    addr, miss = w.find_to_stop("verify hello")
    assert addr is None and not miss["ok"] and len(orca_calls(env)) == n
    assert await w.ensure_scanned() is None and len(orca_calls(env)) > n  # the async read, off the loop
    n = len(orca_calls(env))
    assert w.find_to_stop("verify hello") == (d["id"], None)
    assert await w.ensure_scanned() is None and len(orca_calls(env)) == n  # already read: nothing more


@pytest.mark.asyncio
async def test_a_worker_someone_else_closed_is_reported_as_failed(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    monkeypatch.setattr(W, "START_GRACE_S", 0)
    w = env["make"]()
    r = await w.dispatch("說 hello", name="killed-outside")
    t = await w.dispatch("整理", name="tui-closed", worker="1017")
    assert w.changes() == []
    for rid in (r["id"], t["id"]):  # the user closed the terminal in Orca: not our cancel
        end_terminal(env, rid)
    ev = []
    while len(ev) < 2:
        got = await next_changes(w)
        assert got, ev
        ev += got
    assert {(e["id"], e["state"]) for e in ev} == {(r["id"], "failed"), (t["id"], "failed")}
    assert all("被中斷或被關掉，沒有做完" in e["result"] for e in ev)
    p = await w.progress("killed-outside")
    assert p["state"] == "failed" and "被中斷或被關掉" in p["result"]
    c = await w.dispatch("說 hello", name="we-stop")  # ours: stopped, not announced, also after a restart
    assert (await w.cancel("we-stop"))["ok"]
    assert await next_changes(w, 1.5) == []
    w2 = env["make"]()
    assert (await w2.progress("we-stop"))["state"] == "stopped" and c["id"] in w2.mine
    assert (await w2.progress("killed-outside"))["state"] == "failed"


@pytest.mark.asyncio
async def test_a_terminal_not_listed_yet_is_not_taken_for_closed(env, monkeypatch):
    """Orca may not list a terminal it has just created: it is closed only after START_GRACE_S."""
    w = env["make"]()
    r = await w.dispatch("說 hello", name="fresh")
    end_terminal(env, r["id"])
    assert (await w.progress("fresh"))["state"] == "working"


@pytest.mark.asyncio
async def test_read_and_send_on_an_orca_worker_row(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", "[]")
    w = env["make"]()
    d = await w.dispatch("整理 README", name="slow-1017", worker="1017")
    r = await w.read_session("slow-1017")
    assert r["ok"] and r["label"] == "slow-1017" and "Orca" in r["note"]
    assert len(r["messages"]) == 1 and "處理中" in r["messages"][0]["text"]  # its screen, not an empty conversation
    row = next(x for x in (await w.status(with_ids=True))["running"] if x["name"] == "slow-1017")
    r = await w.send_direct(row, "好")  # she sends into her workers (orca terminal send), the user's call
    assert r["ok"] and targets(env, "send") == [d["id"]], r


@pytest.mark.asyncio
async def test_finished_workers_are_all_hers(env, monkeypatch):
    """Every worker with a run record is hers (mine: True); the user's terminals never show up as workers."""
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", "[]")
    w = env["make"]()
    r = await w.dispatch("說 hello", name="verify hello")
    await wait_state(w, r["id"], "done")
    s = await w.status(with_ids=True)
    assert {x["name"]: x["mine"] for x in s["my_finished_or_stopped"]} == {"verify hello": True}
    import server as S
    assert {x["name"]: x["mine"] for x in S.work_items(s) if x["group"] == "done"} == {"verify hello": True}


@pytest.mark.asyncio
async def test_a_worker_that_left_orca_meanwhile_is_not_found(env, monkeypatch):
    """The background scan may drop a worker between the match and the read: an answer, never a KeyError."""
    w = env["make"]()
    await w.dispatch("說 hello", name="verify hello")
    monkeypatch.setattr(w, "match", lambda ref, strict: "t99")  # matched in the copy, gone from self.mine since
    for r in (await w.progress("verify hello"), await w.cancel("verify hello"),
              await w.dispatch("繼續", resume="verify hello"), w.plan(None, None, None, "verify hello")):
        assert not r["ok"] and "找不到" in r["error"], r
    assert w.find_to_stop("verify hello")[0] is None


def test_claude_sessions_falls_back_to_the_installed_copy(env, monkeypatch, tmp_path):
    monkeypatch.delenv("DUPLEX_CLAUDE_SESSIONS", raising=False)
    assert W.Workers(print).sessions_cmd == str(W.REPO_BIN / "claude-sessions")
    monkeypatch.setattr(W, "REPO_BIN", tmp_path / "no-repo")  # the service deployed without the repo beside it
    assert W.Workers(print).sessions_cmd == str(Path.home() / ".local/bin/claude-sessions")


@pytest.mark.asyncio
async def test_continuing_a_worker_that_was_just_stopped(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    w = env["make"]()
    await w.dispatch("說 hello", name="verify hello")
    assert (await w.cancel("verify hello"))["ok"]
    monkeypatch.setenv("FAKE_ORCA_DOWN", "1")  # Orca cannot be read again yet: all we know is that it was stopped
    r = await w.dispatch("繼續", resume="verify hello")
    assert not r["ok"] and "剛停掉" in r["error"] and "還在跑" not in r["error"]
    monkeypatch.delenv("FAKE_ORCA_DOWN")
    r = await w.dispatch("繼續", resume="verify hello")  # read as ended: stopped before it had a conversation id
    assert not r["ok"] and "對話編號" in r["error"]


@pytest.mark.asyncio
async def test_qwen_that_answered_and_then_asks_to_trust_the_folder(env):
    """Seen on the real Qwen : in a folder it does not trust it does the task, its Stop hook is refused,
    and only then it asks (the agent state at that box is not verified on Orca: the screen is checked)."""
    w = env["make"]()
    r = await w.dispatch("SCRIPT:trustdone 說 hello", name="qw", worker="qwen")
    b = await w.dispatch("SCRIPT:blocked 改設定", name="asks", worker="1017")
    ev = []
    while len(ev) < 2:
        got = await next_changes(w)
        assert got, ev
        ev += got
    e = next(x for x in ev if x["id"] == r["id"])
    assert e["state"] == "blocked" and e["result"].startswith(W.TRUST_NOTE)
    assert "它已經做完" in e["result"] and "hello" in e["result"] and "Stop hook" not in e["result"]
    assert "1 main 2 dev" in next(x for x in ev if x["id"] == b["id"])["result"]  # any other question: as it is
    assert not orca_calls(env, "send")  # she tells the user; she does not answer it
    w2 = env["make"]()  # first seen after a restart
    p = await w2.progress("qw")
    assert p["state"] == "blocked" and p["result"].startswith(W.TRUST_NOTE) and "hello" in p["result"]
    assert (await w2.progress("asks"))["state"] == "blocked"


@pytest.mark.asyncio
async def test_folder_can_be_a_project_name(env, tmp_path, monkeypatch):
    """「在 my-project 資料夾」: she passes the spoken project name, not a path (real run on
    the private instance: 「資料夾不存在或不在使用者家目錄裡：my-project」). Names come from projects.json."""
    import workers
    repo = tmp_path / "proj" / "My-Repo"
    repo.mkdir(parents=True)
    pj = tmp_path / "projects.json"
    pj.write_text(json.dumps({"projects": [{"name": "my-repo", "live_repo": str(repo)}]}))
    monkeypatch.setattr(workers, "HOME", tmp_path)
    monkeypatch.setenv("DUPLEX_PROJECTS_JSON", str(pj))
    w = env["make"]()
    for spoken in ("my-repo", "My Repo", "MY_REPO"):
        p = w.plan(None, spoken, None, None)
        assert p["ok"] and p["cwd"] == repo.resolve(), (spoken, p)
    assert "不在使用者家目錄" in w.plan(None, "no-such-project", None, None)["error"]


@pytest.mark.asyncio
async def test_folder_can_be_a_worktree_name(env, tmp_path, monkeypatch):
    """「我說的是 demo Workflow，這個資料夾」(real run on 7870: 「資料夾不存在…：<name> Workflow」):
    a spoken worktree name → <repo>/.claude/worktrees/<name>; two repos with that name → not guessed."""
    import workers
    repo = tmp_path / "proj" / "my-repo"
    wt = repo / ".claude/worktrees/demo-workflow"
    wt.mkdir(parents=True)
    other = tmp_path / "proj" / "other"
    (other / ".claude/worktrees/shared").mkdir(parents=True)
    (repo / ".claude/worktrees/shared").mkdir(parents=True)
    pj = tmp_path / "projects.json"
    pj.write_text(json.dumps({"projects": [{"name": "my-repo", "live_repo": str(repo)},
                                           {"name": "other", "live_repo": str(other)}]}))
    monkeypatch.setattr(workers, "HOME", tmp_path)
    monkeypatch.setenv("DUPLEX_PROJECTS_JSON", str(pj))
    w = env["make"]()
    for spoken in ("demo Workflow", "demo-workflow", "DEMO_WORKFLOW"):
        p = w.plan(None, spoken, None, None)
        assert p["ok"] and p["cwd"] == wt.resolve(), (spoken, p)
    assert "不在使用者家目錄" in w.plan(None, "shared", None, None)["error"]


def test_a_tui_result_is_its_answer_not_the_input_box():
    """Qwen said hello, and the done notice read 「──── > Type your message or @path/to/file ────…」:
    the end of a TUI screen is its input box and status bar, the answer sits above them."""
    screen = "\n".join([
        " > 說 hello",
        " ▪ hello",
        "",
        "   任務完成：照原文說了「hello」，沒有其他動作。",
        "",
        "                                                        ? for shortcuts",
        "─" * 120,
        " Default Shift+Tab to Accept Edits                                29 skills",
        "─" * 120,
        " >   Type your message or @path/to/file",
        "─" * 120,
        " Qwen/Qwen3.8-Flash-Next Model · ctx ▓▓░░░░░░░░ 18% · ~/projects/x",
    ])
    r = W._result(" ██╗ Qwen Code banner\n" + "thinking about it. " * 40 + "\n" + screen, "qwen")
    assert len(r) <= 300
    assert r.endswith("任務完成：照原文說了「hello」，沒有其他動作。") and "hello" in r
    assert "Type your message" not in r and "─" * 10 not in r
    claude = "⏺ hello\n\n" + "─" * 80 + "\n❯ \n" + "─" * 80 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    assert W._result(claude, "claude") == "⏺ hello"


def test_a_spoken_worktree_name_may_be_partial(tmp_path, monkeypatch):
    """she passed 「Workflow」 for the worktree 「demo-workflow」: one worktree containing the words is it;
    two are ambiguous, and a too-short word matches nothing."""
    repo = tmp_path / "repo"
    for n in ("demo-workflow", "quota-sync", "quota-fix"):
        (repo / ".claude/worktrees" / n).mkdir(parents=True)
    pj = tmp_path / "projects.json"
    pj.write_text(json.dumps({"projects": [{"name": "repo", "live_repo": str(repo)}]}))
    monkeypatch.setenv("DUPLEX_PROJECTS_JSON", str(pj))
    assert W._project_dir("demo workflow") == (repo / ".claude/worktrees/demo-workflow").resolve()
    assert W._project_dir("Workflow") == (repo / ".claude/worktrees/demo-workflow").resolve()
    assert W._project_dir("quota") is None and W._project_dir("wf") is None


@pytest.mark.asyncio
async def test_sending_never_stops_or_moves_a_remote_control_session(env, monkeypatch):
    """20:37: the auto-move picked the wrong conversation, ended its Remote Control child and reopened it
    in a Terminal window without asking; the user: 照建議去關掉. A session inside a Remote Control server
    is never stopped or moved: she says she can't type there."""
    home = Path.home()
    sid = "e" * 8 + "-1111-2222-3333-444444444444"
    p = env["projects"] / "p"
    p.mkdir()
    (home / "pr").mkdir(exist_ok=True)
    (env["sessions"] / "999961.json").write_text(json.dumps({"entrypoint": "sdk-cli"}))
    (p / f"{sid}.jsonl").write_text(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "讀完了。"}]}}) + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 999961, "cwd": str(home / "pr"), "kind": "interactive", "name": "Mac·pe", "sessionId": sid,
         "status": "idle"}]))
    w = env["make"]()
    killed = []
    monkeypatch.setattr(W.os, "kill", lambda pid, sig: killed.append(pid))
    row = next(x for x in (await w.status(with_ids=True))["open_idle"] if x["id"] == "eeeeeeee")
    r = await w.send_direct(row, "請只回收到")
    assert not r["ok"] and "不能送" in r["note"] and not killed, r


@pytest.mark.asyncio
async def test_sending_to_a_session_host_session_goes_through_the_host(env, monkeypatch):
    """Subscription sessions live in the session host: relay / connect send
    through its /send, an open choice box takes no words, and a session the phone or the App opened (Remote Control
    server) is read-only for her."""
    home = Path.home()
    sids = {c: c * 8 + "-1111-2222-3333-444444444444" for c in "ab"}
    p = env["projects"] / "p"
    p.mkdir()
    (env["sessions"] / "999960.json").write_text(json.dumps({"entrypoint": "cli", "bridgeSessionId": "session_x1"}))
    (env["sessions"] / "999961.json").write_text(json.dumps({"entrypoint": "sdk-cli", "bridgeSessionId": "session_x2"}))
    for c in "ab":
        (p / f"{sids[c]}.jsonl").write_text(json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "要推嗎？"}]}}) + "\n")
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 999960 + i, "cwd": str(home / f"p{c}"), "kind": "interactive", "name": f"Mac·p{c}",
         "sessionId": sids[c], "status": "idle"} for i, c in enumerate("ab")]))
    w = env["make"]()
    calls, box = [], {"text": "", "stuck": False}

    def host_call(method, path, body=None, **_):
        calls.append((path, body))
        if path == "/list":
            row = {"id": sids["a"], "pid": 999960, "status": "waiting" if box["text"] else "idle"}
            return {"ok": True, "sessions": [{**row, "box": box["text"]} if box["text"] else row]}
        if path == "/send":
            with open(p / f"{body['id']}.jsonl", "a") as f:
                f.write(json.dumps({"type": "user", "message": {"content": body["text"]}}) + "\n")
            return {"ok": True, "id": body["id"]}
        if path == "/choose":
            if not box["stuck"]:
                box["text"] = ""
            return {"ok": True, "id": body["id"], "option": body["option"], "closed": not box["stuck"]}
        return {"ok": False, "error": "?"}
    monkeypatch.setattr(w, "host_call", host_call)

    st = await w.status(with_ids=True)
    rows = {x["id"]: x for x in st["open_idle"]}
    assert {x["name"]: x["host"] for x in st["open_idle"]} == {"Mac·pa": "session_host", "Mac·pb": "rc_server"}
    r = await w.send_direct(rows["aaaaaaaa"], "好，推上去")
    assert r["ok"], r
    assert ("/send", {"id": sids["a"], "text": "好，推上去"}) in calls
    box["text"] = "要推嗎？\n❯ 1. 推\n  2. 不推\nEnter to select"
    await w.status(with_ids=True)  # the directory refreshes: the host now lists the box
    r = await w.send_direct(rows["aaaaaaaa"], "推啊")
    assert not r["ok"] and "2. 不推" in str(r.get("ask") or r.get("note")), r
    assert [c for c in calls if c[0] == "/send"] == [("/send", {"id": sids["a"], "text": "好，推上去"})]
    r = await w.send_direct(rows["bbbbbbbb"], "好")
    assert not r["ok"] and "只能念" in r["note"], r
    assert ("session_replied", {"id": "aaaaaaaa", "host": "session_host", "choice": False, "chars": 5,
                                "delivered": True}) in env["events"]


@pytest.mark.asyncio
async def test_choose_direct_presses_the_host_option_number(env, monkeypatch):
    """總機選擇框收數字：session_host 走主機 /choose，回 ok／closed。"""
    w = env["make"]()
    sid = "a" * 8 + "-1111-2222-3333-444444444444"
    w._sid_of = {"abc12345": sid}
    calls, box = [], {"closed": True}

    def host_call(method, path, body=None, **_):
        calls.append((method, path, body))
        if path == "/choose":
            return {"ok": True, "id": sid, "option": body["option"], "closed": box["closed"]}
        return {"ok": False, "error": "?"}

    monkeypatch.setattr(w, "host_call", host_call)
    row = {"id": "abc12345", "name": "demo-workflow", "host": "session_host"}
    r = await w.choose_direct(row, 2)
    assert r["ok"] and r["closed"] and "第 2 個" in r["note"]
    assert calls == [("POST", "/choose", {"id": sid, "option": "2"})]

    box["closed"] = False  # 按進去了，但主機還看到框：不能說已經選好
    r = await w.choose_direct(row, 2)
    assert r["ok"] and not r["closed"] and "還開著" in r["note"]

    assert not (await w.choose_direct({**row, "host": "orca"}, 2))["ok"]
    assert not (await w.choose_direct(row, 10))["ok"]


@pytest.mark.asyncio
async def test_poll_connect_reads_the_host_box_and_the_last_claude_reply(env, monkeypatch):
    """回話監看：一次讀到 status／box／最後一則 Claude 回覆的位置。"""
    w = env["make"]()
    sid = "b" * 8 + "-1111-2222-3333-444444444444"
    w._sid_of = {"abc12345": sid}
    p = env["projects"] / "p"
    p.mkdir()
    transcript = p / f"{sid}.jsonl"
    transcript.write_text("\n".join([
        json.dumps({"type": "user", "message": {"content": "使用者說的"}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "第一句。第二句。"}]}}),
    ]) + "\n")
    rows = [{"id": sid, "status": "waiting", "box": "1. 甲\n2. 乙"}]
    monkeypatch.setattr(w, "host_call", lambda method, path, body=None, **_: {"ok": True, "sessions": rows})
    info = await w.poll_connect({"id": "abc12345", "host": "session_host"})
    # 主機畫面的 box 只代表「有框」；紀錄裡沒有待回的提問 → 題目留空（總機念「題目在畫面上」），不念畫面雜訊
    assert info["status"] == "waiting" and info["box"] == "" and not info["gone"]
    assert info["last_reply"] == (len(transcript.read_bytes()), "第一句。第二句。")

    with transcript.open("a") as f:  # 真機：題目要從 AskUserQuestion 讀，不是畫面最後幾行
        f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "q1",
                "name": "AskUserQuestion", "input": {"questions": [{"question": "喜歡哪個顏色？",
                "options": [{"label": "紅色"}, {"label": "藍色"}]}]}}]}}) + "\n")
    rows[:] = [{"id": sid, "status": "idle", "box": "❯ 輸入列\n✶Puzzling…\nTip: 雜訊"}]
    info = await w.poll_connect({"id": "abc12345", "host": "session_host"})
    assert info["status"] == "waiting" and info["box"] == "喜歡哪個顏色？（選項：紅色／藍色）"

    rows[:] = [{"id": sid, "status": "detached"}]  # 主機重啟後還沒接回：名單還在，但已經不算開著
    info = await w.poll_connect({"id": "abc12345", "host": "session_host"})
    assert info["gone"] is True and info["gone_reason"] == "detached"

    rows.clear()
    info = await w.poll_connect({"id": "abc12345", "host": "session_host"})
    assert info["gone"] is True and info["gone_reason"] == "closed"


# ---  : a subscription Claude opens in an Orca terminal ------------------------

@pytest.mark.asyncio
async def test_subscription_claude_opens_in_orca_with_remote_control_and_its_own_session_id(env, monkeypatch):
    w = env["make"]()
    monkeypatch.setattr(w, "host_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("session host")))
    r = await w.dispatch("整理 README", name="readme", worker="訂閱")
    assert r["ok"] and r["worker"] == "claude" and r["remote_control"] is True, r
    assert "Claude App" in r["note"]
    run = runs(env)[0]
    cmd = worker_cmd(run)
    assert cmd[0].endswith("/claude") and not cmd[0].endswith("claude-api-job"), cmd
    sid = cmd[cmd.index("--session-id") + 1]
    assert __import__("uuid").UUID(sid) and run["sid"] == sid == r["sid"]
    assert "--remote-control" in cmd and cmd[cmd.index("--permission-mode") + 1] == "bypassPermissions"
    assert cmd[-2] == "--" and cmd[-1].startswith("整理 README")
    assert run["worker"] == "claude" and run["handle"] and run["pane"]
    create = orca_calls(env, "create")[0]
    assert create[create.index("--title") + 1] == "小妹·readme"
    assert cmd[cmd.index("--name") + 1] == f"{W.machine()}·小妹·readme"  # the sidebar shows the 工作欄 name
    for said in ("claude", "Claude 訂閱", "subscription"):
        assert w.plan(None, None, said, None)["worker"] == "claude"
    assert w.plan(None, None, None, None)["worker"] == "claude-api"  # nothing said: still the API worker
    assert w.plan(None, None, "claude-api", None)["worker"] == "claude-api"
    assert not calls(env), "dispatch never runs claude itself"


@pytest.mark.asyncio
async def test_subscription_claude_result_is_read_from_its_transcript(env):
    w = env["make"]()
    r = await w.dispatch("整理 README", name="readme", worker="claude")
    d = env["projects"] / "p"
    d.mkdir(exist_ok=True)
    rows = [("user", "整理 README"), ("assistant", [{"type": "text", "text": "README 整理好了，刪了三段"}])]
    (d / f"{r['sid']}.jsonl").write_text("\n".join(json.dumps({"type": t, "message": {"content": c}}) for t, c in rows))
    ev = await next_changes(w)
    assert ev and ev[0]["state"] == "done" and "刪了三段" in ev[0]["result"], ev


@pytest.mark.asyncio
async def test_a_folder_in_no_orca_workspace_opens_in_the_default_one_and_says_so(env, monkeypatch, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("FAKE_ORCA_WORKSPACES", json.dumps([str(env["home"])]))
    w = env["make"]()
    monkeypatch.setattr(W.Workers, "_cwd", lambda self, folder: other if folder else env["home"])
    r = await w.dispatch("說 hello", name="away", folder="other", worker="claude")
    assert r["ok"], r
    create = orca_calls(env, "create")[0]
    assert create[create.index("--worktree") + 1] == f"path:{env['home']}"
    assert "預設工作區" in r["note"] and str(other) in (env["runs"] / r["id"] / "run.sh").read_text()
    r2 = await w.dispatch("說 hello", name="home", worker="claude")
    assert "預設工作區" not in r2["note"]


# ---  : sending, choice boxes and connecting go through Orca --------------------

ORCA_CLAUDE_SID = "c" * 8 + "-1111-2222-3333-444444444444"


def orca_claude(env, monkeypatch, **term):
    """The user's own Claude in an Orca tab (term_cl), listed by claude-sessions as pid 5151."""
    monkeypatch.setenv("FAKE_ORCA_TERMINALS", json.dumps({
        "term_cl": {"title": "my-claude", "worktreePath": "/x/notes", "agentIdentity": "claude", **term}}))
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 5151, "cwd": "/x/notes", "kind": "interactive", "name": "寫筆記的 Claude",
         "sessionId": ORCA_CLAUDE_SID, "status": "idle"}]))
    monkeypatch.setattr(W, "WAIT_SUBMIT_S", 0.6)
    w = env["make"]()
    monkeypatch.setattr(w, "orca_handles", lambda pids: {5151: "term_cl"} if 5151 in pids else {})
    p = env["projects"] / "notes"
    p.mkdir(exist_ok=True)
    (p / f"{ORCA_CLAUDE_SID}.jsonl").write_text(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "筆記寫好了"}]}}) + "\n")
    return w, p / f"{ORCA_CLAUDE_SID}.jsonl"


async def orca_claude_row(w):
    return next(x for x in (await w.status(with_ids=True))["open_idle"] if x["name"] == "寫筆記的 Claude")


def sends(env):
    return [(a[a.index("--terminal") + 1], a[a.index("--text") + 1], "--enter" in a, "--wait-submit" in a)
            for a in orca_calls(env, "send")]


@pytest.mark.asyncio
@pytest.mark.parametrize("term", [{"submit": "stall"}, {"deaf": True}])
async def test_a_prompt_that_starts_no_turn_is_said_plainly(env, monkeypatch, term):
    """Orca watched and no turn started (stall), or it cannot watch a Claude and its row never moved (deaf)."""
    w, _ = orca_claude(env, monkeypatch, **term)
    r = await w.send_direct(await orca_claude_row(w), "幫我加一段")
    assert not r["ok"] and r["note"] == "送不進「寫筆記的 Claude」：沒回應", r
    assert sends(env) == [("term_cl", "幫我加一段", True, True)]  # sent once, with --wait-submit, never resent


@pytest.mark.asyncio
async def test_a_prompt_that_starts_a_turn_is_sent(env, monkeypatch):
    for term in ({"submit": "turn"}, {}):  # Orca saw the turn start; or it cannot watch, but the row moved on
        w, _ = orca_claude(env, monkeypatch, **term)
        r = await w.send_direct(await orca_claude_row(w), "幫我加一段")
        assert r["ok"], (term, r)


@pytest.mark.asyncio
async def test_the_users_own_orca_claude_is_listed_readable_and_sendable(env, monkeypatch):
    w, _ = orca_claude(env, monkeypatch)
    s = await w.status(with_ids=True)
    row = next(x for x in s["open_idle"] if x["name"] == "寫筆記的 Claude")
    assert row["host"] == "orca" and not row["mine"]
    import directory
    assert directory.can_send(row)
    r = await w.read_session("寫筆記的 Claude")
    assert r["ok"] and r["messages"][-1]["text"] == "筆記寫好了", r  # its transcript, not its screen
    r = await w.send_direct(row, "幫我加一段")
    assert r["ok"] and sends(env) == [("term_cl", "幫我加一段", True, True)], r


@pytest.mark.asyncio
async def test_an_orca_claude_choice_box_says_the_question_and_takes_only_the_digit(env, monkeypatch):
    w, transcript = orca_claude(env, monkeypatch, state="waiting")
    with transcript.open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "q1",
                "name": "AskUserQuestion", "input": {"questions": [{"question": "要用哪個分支？",
                "options": [{"label": "main"}, {"label": "dev"}]}]}}]}}) + "\n")
    await w.status(with_ids=True)
    row = {"id": ORCA_CLAUDE_SID[:8], "host": "orca", "name": "寫筆記的 Claude"}
    info = await w.poll_connect(row)
    assert info["status"] == "waiting" and info["box"] == "要用哪個分支？（選項：main／dev）" and not info["gone"]
    r = await w.send_direct(row, "選第二個好了")
    assert not r["ok"] and r["ask"]["text"] == "要用哪個分支？（選項：main／dev）" and sends(env) == [], r
    r = await w.choose_direct(row, 2)
    assert r["ok"] and r["closed"], r
    assert sends(env) == [("term_cl", "2", False, False)]  # only the digit, no Enter
    assert (await w.poll_connect(row))["status"] != "waiting"


@pytest.mark.asyncio
async def test_poll_connect_on_an_orca_row_reads_the_last_reply_and_sees_it_close(env, monkeypatch):
    w, transcript = orca_claude(env, monkeypatch)
    await w.status(with_ids=True)
    row = {"id": ORCA_CLAUDE_SID[:8], "host": "orca", "name": "寫筆記的 Claude"}
    info = await w.poll_connect(row)
    assert info["last_reply"] == (len(transcript.read_bytes()), "筆記寫好了") and not info["gone"]
    monkeypatch.setenv("FAKE_ORCA_TERMINALS", "{}")
    info = await w.poll_connect(row)
    assert info["gone"] and info["gone_reason"] == "closed"


@pytest.mark.asyncio
async def test_her_own_subscription_claude_is_listed_once(env, monkeypatch):
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "30")
    w = env["make"]()
    d = await w.dispatch("整理 README", name="readme", worker="claude")
    handle = w.mine[d["id"]]["handle"]
    monkeypatch.setenv("FAKE_CLAUDE_AGENTS", json.dumps([
        {"pid": 6161, "cwd": "/x", "kind": "interactive", "name": "小妹·readme", "sessionId": d["sid"],
         "status": "busy"}]))
    monkeypatch.setattr(w, "orca_handles", lambda pids: {6161: handle})
    s = await w.status(with_ids=True)
    rows = [x for k in ("running", "waiting_for_user", "background_done", "open_idle") for x in s[k]]
    assert [(x["name"], x["id"]) for x in rows] == [("readme", d["id"])]


# --- code review  -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_worker_without_a_transcript_does_not_repeat_its_old_reply_as_new(env, monkeypatch):
    """qwen／1017 have no transcript: the reply is Orca's lastAssistantMessage. Its updatedAt also moves when a prompt
    goes in, so the same old message must keep its old index (else relay reads it out as the answer)."""
    monkeypatch.setenv("FAKE_ORCA_WORK_S", "0")
    monkeypatch.setattr(W, "WAIT_SUBMIT_S", 0.6)
    w = env["make"]()
    d = await w.dispatch("說 hello", name="q", worker="qwen")
    row = {"id": d["id"], "host": "orca", "name": "q"}
    first = (await w.poll_connect(row))["last_reply"]
    assert first and first[1], first
    assert (await w.send_direct(row, "再說一次"))["ok"]
    assert (await w.poll_connect(row))["last_reply"] == first


@pytest.mark.asyncio
async def test_a_failed_ps_scan_keeps_the_users_orca_claude_in_its_tab(env, monkeypatch):
    """`ps -E` timing out must not read as "its tab closed" (a live call would hang up by itself)."""
    w, _ = orca_claude(env, monkeypatch)
    monkeypatch.setattr(w, "orca_handles", W.Workers.orca_handles.__get__(w))
    answers = iter([{5151: "term_cl"}, None])
    monkeypatch.setattr(W.ot, "handles_of", lambda pids: next(answers))
    for _ in range(2):
        s = await w.status(with_ids=True)
        row = next(x for x in s["open_idle"] if x["name"] == "寫筆記的 Claude")
        assert row["host"] == "orca", row
    assert not (await w.poll_connect(row))["gone"]


@pytest.mark.asyncio
async def test_no_name_given_names_it_after_the_task(env):
    """user: 「counter-210144 哪知道對應哪個 session」— 工作欄、Orca 分頁、側邊欄都叫任務開頭。"""
    w = env["make"]()
    a = await w.dispatch("說 hello\n第二行不算", worker="claude")
    b = await w.dispatch("說 hello", worker="claude")
    c = await w.dispatch("！！！", worker="claude")  # nothing nameable: the old automatic name
    assert a["name"] == "說 hello" and b["name"] == "說 hello 2" and c["name"].startswith("counter-")
    cmd = worker_cmd(runs(env)[0])
    assert any(x["name"] == "說 hello" for x in w.mine.values())
    assert f"{W.machine()}·小妹·" in " ".join(cmd)
