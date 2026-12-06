#!/usr/bin/env python3
"""Stand-in for the `claude` CLI in tests (DUPLEX_CLAUDE points here). Writes the same status files the real CLI
writes, under DUPLEX_JOBS_DIR, so the service's worker code runs unchanged. Never starts a real Claude session.

  --bg -n NAME ... PROMPT  → prints "Started NAME · <8-hex id>", then (detached) working → done/blocked
  agents --json            → live sessions: jobs not stopped, plus FAKE_CLAUDE_AGENTS (extra JSON list, e.g. a
                             keyboard session)
  stop ID                  → state "stopped"

Script per worker via the prompt: contains "SCRIPT:blocked" → ends blocked with a question; "SCRIPT:nobridge" →
no bridgeSessionId; "SCRIPT:fail" → exit 1 without starting. Timing: FAKE_CLAUDE_WORK_S (default 4 s).
Every invocation is appended to FAKE_CLAUDE_LOG as JSON (argv + cwd) so tests can check the command line.
"""
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

JOBS = Path(os.environ["DUPLEX_JOBS_DIR"])
LOGF = os.environ.get("FAKE_CLAUDE_LOG")
WORK_S = float(os.environ.get("FAKE_CLAUDE_WORK_S", "4"))


def write(short: str, **kw) -> None:
    d = JOBS / short
    d.mkdir(parents=True, exist_ok=True)
    f = d / "state.json"
    s = json.loads(f.read_text()) if f.exists() else {}
    if s.get("state") == "stopped" and kw.get("state") != "stopped":
        return  # stopped wins over the still-running script
    s.update(kw)
    tmp = d / "state.tmp"
    tmp.write_text(json.dumps(s, ensure_ascii=False))
    tmp.replace(f)
    if kw.get("text") is not None:
        with (d / "timeline.jsonl").open("a") as t:
            t.write(json.dumps({"at": time.time(), "state": s.get("state"), "text": kw["text"]}, ensure_ascii=False) + "\n")


def run_script(short: str, prompt: str) -> None:
    time.sleep(0.5)
    if "SCRIPT:nobridge" not in prompt:
        write(short, bridgeSessionId="cse_fake" + short)
    write(short, state="working", detail="處理中")
    time.sleep(WORK_S)
    if "SCRIPT:blocked" in prompt:
        write(short, state="blocked", detail="要用哪個分支？", text="要用哪個分支？1 main 2 dev")
    else:
        answer = "hello" if "hello" in prompt.lower() else "查到了：字幕 App 上週做到第 23 張"
        write(short, state="done", detail="完成", output={"result": answer}, text=answer)


def main() -> int:
    a = sys.argv[1:]
    if LOGF:
        with open(LOGF, "a") as f:
            f.write(json.dumps({"argv": a, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
    if a[:1] == ["--script"]:  # internal: the detached worker body
        run_script(a[1], a[2])
        return 0
    if a[:1] == ["--bg"]:
        name, prompt = a[a.index("-n") + 1], a[-1]
        if "SCRIPT:fail" in prompt:
            print("Error: workspace not trusted", file=sys.stderr)
            return 1
        short = secrets.token_hex(4)
        write(short, state="starting", name=name, sessionId=short + "-0000-0000-0000-000000000000",
              cwd=os.getcwd(), pid=os.getpid())
        subprocess.Popen([sys.executable, __file__, "--script", short, prompt], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"Started {name} · {short}")
        return 0
    if a[:2] == ["agents", "--json"]:
        out = json.loads(os.environ.get("FAKE_CLAUDE_AGENTS", "[]"))
        for d in sorted(JOBS.glob("*/state.json")):
            s = json.loads(d.read_text())
            if s.get("state") == "stopped":
                continue
            out.append({"id": d.parent.name, "pid": s.get("pid"), "cwd": s.get("cwd"), "kind": "background",
                        "name": s.get("name"), "sessionId": s.get("sessionId"), "startedAt": 0,
                        "status": "busy" if s.get("state") == "working" else "idle", "state": s.get("state")})
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if a[:1] == ["stop"]:
        if not (JOBS / a[1] / "state.json").exists():
            print(f"no background session {a[1]}", file=sys.stderr)
            return 1
        write(a[1], state="stopped")
        print(f"Stopped {a[1]}")
        return 0
    print(f"fake claude: unsupported {a}", file=sys.stderr)
    return 2


sys.exit(main())
