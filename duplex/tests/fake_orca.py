#!/usr/bin/env python3
"""Stand-in for the Orca CLI in tests (DUPLEX_ORCA points here). Never opens a real terminal or runs run.sh, so no
paid worker starts. Terminals are JSON files under FAKE_ORCA_DIR; their state is worked out from the clock.

  worktree ps                         → FAKE_ORCA_WORKSPACES (JSON list of paths; default ["/"])
  terminal create --worktree path:W --title T --command "exec zsh <run dir>/run.sh"
        reads <run dir>/meta.json (worker, prompt) the way the real run.sh would run them
  terminal list | show | read --screen --limit N | send --text X --enter | send --interrupt | close
  agent list                          → our live TUIs and FAKE_ORCA_TERMINALS that have an agentIdentity

Life of a worker, FAKE_ORCA_WORK_S seconds (default 1) after `create`:
  claude-api (one-shot)  → run.sh ends: `exit` 0, `out` ends with "===== 結果 =====" + the answer + "[session_id] …",
                           `sid`; the terminal is gone from the list
  1017 / qwen (TUI)      → stays listed; agent state working, then done with lastAssistantMessage
Script per worker via the task text: SCRIPT:fail → create fails; SCRIPT:blocked → agent state blocked;
SCRIPT:trust → agent state done, no message, the screen asks to trust the folder; SCRIPT:trustdone → what the real
Qwen does in a folder it does not trust (seen ): it answers, its Stop hook is refused, then it asks to
trust; agent state blocked; SCRIPT:exit1 → run.sh ends with exit 1 (a TUI too);
SCRIPT:credit → a claude-api worker ends with exit 1 and the API's "credit balance is too low" answer;
SCRIPT:credit1017 → a 1017 worker hits DeepInfra's 402 the way dsh-tui shows it: the turn ends, the TUI stays open
with a "turn error · 402 …" row on screen; with SCRIPT:tail, 40 more lines follow that row.
SCRIPT:say402 → the answer talks about 402 / payment required; SCRIPT:stubborn → Ctrl-C has no effect (close is needed).
Ctrl-C ends a claude-api run.sh (no exit file, as probed ); a TUI ends its turn and stays open.
FAKE_ORCA_DOWN=1 → every call fails like a closed Orca. FAKE_ORCA_TERMINALS = JSON {handle: {title, worktreePath,
agentIdentity?, state?, submit?: turn|stall, deaf?}}: the user's own terminals. `send --wait-submit` returns
Orca's receipt: submit=turn → turn_started, stall → watched and no turn, else "unsupported" (what a Claude started by
`terminal create` gets); a prompt with --enter moves the agent row's updatedAt unless deaf; a digit without Enter at
state waiting／blocked closes the box (state done). Every call is appended to FAKE_ORCA_LOG as {"argv": […]}.
"""
import json
import os
import shlex
import sys
import time
from pathlib import Path

DIR = Path(os.environ.get("FAKE_ORCA_DIR") or "/tmp/fake-orca")
LOGF = os.environ.get("FAKE_ORCA_LOG")
WORK_S = float(os.environ.get("FAKE_ORCA_WORK_S", "1"))


def out(result: dict) -> int:
    print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    return 0


def fail(code: str, msg: str) -> int:
    print(json.dumps({"ok": False, "error": {"code": code, "message": msg}}, ensure_ascii=False))
    return 1


def extra() -> dict:
    return {h: {"handle": h, "user": True, "tabId": f"utab-{h}", "leafId": "leaf", "title": None,
                "worktreePath": "/", **t}
            for h, t in json.loads(os.environ.get("FAKE_ORCA_TERMINALS") or "{}").items()}


def answer(task: str) -> str:
    if "SCRIPT:say402" in task:  # a model's own answer that only talks about such errors
        return "看了 server.py 第 402 行，順便處理 payment required 與 insufficient balance 的錯誤"
    return "hello" if "hello" in task.lower() else "查到了：字幕 App 上週做到第 23 張"


def save(t: dict) -> None:
    tmp = DIR / f"{t['handle']}.tmp"
    tmp.write_text(json.dumps(t, ensure_ascii=False))
    tmp.replace(DIR / f"{t['handle']}.json")


def saved() -> list[dict]:
    return sorted((json.loads(f.read_text()) for f in DIR.glob("*.json")), key=lambda t: t.get("n", 0))


def ours() -> list[dict]:
    return [t for t in saved() if not t.get("user")]


def write_run(t: dict, name: str, text: str) -> None:
    p = Path(t["run"]) / name
    p.with_suffix(".tmp").write_text(text)
    p.with_suffix(".tmp").replace(p)


def view(t: dict) -> dict:
    """Our terminal now: live, agent state; run.sh's files are written once it ends on its own."""
    if t.get("user"):
        return {**t, "live": not t.get("closed")}
    task, worker = t["task"], t["worker"]
    v = {"live": True, "astate": "working", "message": ""}
    if t.get("closed") or t.get("killed"):
        return {**v, "live": False}
    if t.get("interrupted"):
        return {**v, "astate": "done"}
    if time.time() - t["created"] < t["work_s"]:
        return v
    if "SCRIPT:blocked" in task or "SCRIPT:trustdone" in task:
        return {**v, "astate": "blocked"}
    if "SCRIPT:trust" in task:
        return {**v, "astate": "done"}
    if worker == "1017" and "SCRIPT:credit1017" in task:
        return {**v, "astate": "done", "message": "turn error"}
    if worker == "claude-api" or "SCRIPT:exit1" in task:
        code = 1 if "SCRIPT:exit1" in task or "SCRIPT:credit" in task else 0
        if not t.get("exited"):
            if worker == "claude-api":
                write_run(t, "out", claude_out(t, code))
                if code == 0:
                    write_run(t, "sid", f"sid-{t['handle']}\n")
            write_run(t, "exit", f"{code}\n")
            t["exited"] = True
            save(t)
        return {**v, "live": False}
    return {**v, "astate": "done", "message": answer(task)}


def claude_out(t: dict, code: int) -> str:
    task = t["task"]
    head = f"▶ claude-api -p（bypassPermissions）：{task}\n\n→ Bash: echo 處理中\n"
    if code == 0:
        return (head + f"{answer(task)}\n\n\n===== 結果 =====\n{answer(task)}\n\n"
                f"[session_id] sid-{t['handle']}  [花費] US$0.0100  [輪數] 1  [狀態] success\n")
    if "SCRIPT:credit" in task:
        return (head + "\n===== 結果 =====\nCredit balance is too low\n\n"
                "[session_id] x  [花費] US$0.0000  [輪數] 1  [狀態] success\n")
    return head + "\n===== 結果 =====\nboom\n\n[session_id] x  [花費] US$0.0000  [輪數] 1  [狀態] error\n"


def screen(t: dict) -> str:
    if t.get("user"):
        return "user@m4 ~ %"
    v, task = view(t), t["task"]
    if t["worker"] == "claude-api":
        return f"% exec zsh {t['run']}/run.sh\n▶ claude-api -p（bypassPermissions）：{task}\n\n→ Bash: echo 處理中\n"
    if "SCRIPT:trustdone" in task:
        return (f"> {task}\n✦ {answer(task)}\n\nStop hook error: Security: Blocked execution of hook (system) in "
                "untrusted folder\n\nDo you trust the files in this folder?\n\n❯ 1. Trust folder\n"
                "  2. Don't trust and exit\n") if v["astate"] == "blocked" else f"> {task}\n✦ 處理中…\n"
    if "SCRIPT:trust" in task:
        return "Do you trust this folder?\n  1. Trust folder\n  2. Don't trust\n"
    if v["astate"] == "blocked":
        return f"> {task}\n要用哪個分支？1 main 2 dev\n"
    if "SCRIPT:exit1" in task and not v["live"]:
        return f"> {task}\n✦ boom\n"
    if t["worker"] == "1017" and "SCRIPT:credit1017" in task and v["astate"] == "done":
        more = "".join(f"→ Bash: 其他輸出 {i}\n" for i in range(40)) if "SCRIPT:tail" in task else ""
        return f"> {task}\n✦ 處理中…\n──── turn error · 402 Insufficient Balance ────\n" + more
    return f"> {task}\n" + (f"✦ {answer(task)}\n" if v["astate"] == "done" else "✦ 處理中…\n")


def everyone() -> list[dict]:
    files = saved()  # a user terminal that was closed is saved too
    held = {t["handle"] for t in files}
    return [t for h, t in extra().items() if h not in held] + files


def load(h: str) -> dict | None:
    f = DIR / f"{h}.json"
    return json.loads(f.read_text()) if f.exists() else extra().get(h)


def row(t: dict) -> dict:
    return {"handle": t["handle"], "tabId": t["tabId"], "leafId": t["leafId"], "title": t.get("title"),
            "worktreePath": t["worktreePath"], "connected": True, "writable": True, "preview": "",
            "lastOutputAt": int(time.time() * 1000)}


def opt(a: list[str], name: str) -> str | None:
    return next((a[i + 1] for i, x in enumerate(a[:-1]) if x == name), None)


def main() -> int:
    a = [x for x in sys.argv[1:] if x != "--json"]
    DIR.mkdir(parents=True, exist_ok=True)
    if LOGF:
        with open(LOGF, "a") as f:
            f.write(json.dumps({"argv": a}, ensure_ascii=False) + "\n")
    if os.environ.get("FAKE_ORCA_DOWN"):
        return fail("runtime_unavailable", "Orca is not running")
    verb = " ".join(a[:2])
    if verb == "worktree ps":
        ws = json.loads(os.environ.get("FAKE_ORCA_WORKSPACES") or '["/"]')
        return out({"worktrees": [{"path": w} for w in ws]})
    if verb == "terminal create":
        w = (opt(a, "--worktree") or "").removeprefix("path:")
        ws = json.loads(os.environ.get("FAKE_ORCA_WORKSPACES") or '["/"]')
        if w not in ws:
            return fail("selector_not_found", f"no worktree {w}")
        cmd = shlex.split(opt(a, "--command") or "")
        run = Path(cmd[-1]).parent
        meta = json.loads((run / "meta.json").read_text())
        task = meta.get("prompt") or ""
        if "SCRIPT:fail" in task:
            return fail("create_failed", "pty spawn failed")
        n = 1 + len(ours())
        t = {"n": n, "handle": f"term_{n}", "tabId": f"tab-{n}", "leafId": f"leaf-{n}", "title": opt(a, "--title"),
             "worktreePath": w, "run": str(run), "worker": meta.get("worker"), "task": task, "created": time.time(),
             "work_s": WORK_S}  # fixed when it starts: a later FAKE_ORCA_WORK_S is for later workers
        save(t)
        return out({"terminal": {**row(t), "paneKey": f"{t['tabId']}:{t['leafId']}", "processId": 1000 + n,
                                 "ptyId": f"pty-{n}", "incarnationId": f"inc-{n}", "surface": "background"}})
    if verb == "terminal list":
        return out({"terminals": [row(t) for t in everyone() if view(t)["live"]]})
    if verb == "agent list":
        rows = []
        for t in everyone():
            v = view(t)
            if not v["live"]:
                continue
            if t.get("user"):
                if t.get("agentIdentity"):
                    rows.append({"agent": t["agentIdentity"], "state": t.get("state") or "done",
                                 "paneKey": f"{t['tabId']}:{t['leafId']}", "title": t.get("title"),
                                 "lastAssistantMessage": "", "updatedAt": int(t.get("sent_at", 0) * 1000)})
            elif t["worker"] != "claude-api":
                rows.append({"agent": {"1017": "dsh-tui"}.get(t["worker"], t["worker"]), "state": v["astate"],
                             "paneKey": f"{t['tabId']}:{t['leafId']}", "title": "✦ 🐋",
                             "lastAssistantMessage": v["message"],
                             "updatedAt": int((t.get("sent_at") or t["created"] + t["work_s"]) * 1000)})
        return out({"agents": rows})
    h = opt(a, "--terminal")
    t = load(h) if h else None
    if t is None:
        return fail("terminal_handle_stale", f"unknown terminal {h}")
    v = view(t)
    if verb == "terminal show":
        if not v["live"]:
            return out({"terminal": {"handle": h, "connected": False, "exitCause": "exited"}})
        r = {**row(t), "agentWait": None}
        who = t.get("agentIdentity") if t.get("user") else {"1017": "dsh", "qwen": "qwen-code"}.get(t["worker"])
        if who:
            r["agentIdentity"] = who
        return out({"terminal": r})
    if verb == "terminal read":
        return out({"terminal": {"handle": h, "status": "running" if v["live"] else "exited",
                                 "tail": screen(t).splitlines()}})
    if verb == "terminal send":
        if not v["live"]:
            return fail("terminal_closed", "terminal is closed")
        if "--interrupt" in a:
            if not t.get("user") and "SCRIPT:stubborn" not in t["task"]:
                t["killed" if t["worker"] == "claude-api" else "interrupted"] = True
                save(t)
            return out({"send": {"accepted": True, "bytesWritten": 1}})
        text = opt(a, "--text") or ""
        if "--enter" in a and not t.get("deaf"):  # the agent takes the prompt: its row moves on
            t["sent_at"] = time.time()
            save(t)
        elif t.get("state") in ("waiting", "blocked") and text.isdigit():  # an option pressed: the box closes
            t["state"], t["chose"] = "done", text
            save(t)
        r = {"accepted": True, "bytesWritten": len(text.encode()) + 1}
        if "--wait-submit" in a:
            r["prompt"] = {"turn": {"stages": ["input_accepted", "turn_started"], "observation": "supported"},
                           "stall": {"stages": ["input_accepted"], "observation": "supported"}}.get(
                t.get("submit") or "", {"stages": ["input_accepted"], "provider": "unsupported",
                                        "observation": "unsupported"})
        return out({"send": r})
    if verb == "terminal close":
        if v["live"]:
            t["closed"] = True
            save(t)
        return out({"close": {"ptyKilled": True}})
    print(f"fake orca: unsupported {a}", file=sys.stderr)
    return 2


sys.exit(main())
