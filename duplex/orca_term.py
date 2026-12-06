"""小妹的工人開在 Orca 的終端機裡（起）。

Orca CLI（Orca 1.4.265，實測）：
  * `orca terminal create --worktree path:<工作區> --title T --command C --json` → result.terminal：handle
    (term_<uuid>)、paneKey (tabId:leafId)、incarnationId…。`--worktree path:` 只收 Orca 工作區本身的路徑
    （`orca worktree ps` 列的那些；子資料夾、/tmp 都是 selector_not_found）。C 是打進登入 zsh 的一行字。
  * `orca terminal list --json` → result.terminals：只列還開著的（handle、tabId、leafId、title、worktreePath）；
    沒有狀態、沒有結束碼。`terminal show` 對關掉的 handle 只說 connected false，unknown 的回 terminal_handle_stale。
  * `orca agent list --json` → result.agents：Orca 認得的 TUI（dsh-tui、qwen）的 state（working／blocked／waiting／
    done），以 paneKey 對到終端機。
  * `terminal read --screen --limit N` → result.terminal.tail（行的陣列）；`send --text T --enter`；
    `send --interrupt`（Ctrl-C 一個位元組）；`close`（ptyKilled）。錯誤一律 rc 1 + {"ok": false, "error": {code, message}}。
Orca 沒有標籤也沒有結束碼，所以每個工人的紀錄由這裡自己寫在 RUNS/<id>/：meta.json（handle、paneKey、工人、任務…）、
run.sh、exit（結束碼）、sid（claude-api 的對話編號，CLAUDE_API_SID_OUT）、out（claude-api 的輸出，tee）。終端機跑的是
`exec zsh <run.sh>`：程式結束終端機就關（實測：不會留下 shell，Ctrl-C 也一樣），結束碼在 exit 檔。
只有 RUNS 裡有紀錄的終端機是小妹開的、能停；使用者自己的 Orca 終端機永遠不在這裡。
"""
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

ORCA = os.environ.get("DUPLEX_ORCA", "/Applications/Orca.app/Contents/Resources/bin/orca")
RUNS = Path(os.environ.get("DUPLEX_WORKER_RUNS", Path.home() / ".local/state/voice-front-desk/duplex/workers"))

# the subscription Claude (): the interactive TUI, so the Claude App sidebar shows it
CLAUDE = os.environ.get("DUPLEX_CLAUDE_SUB", "/opt/homebrew/bin/claude")
QWEN = os.path.expanduser("~/.local/opt/qwen-code-1.0.0-preview.1/qwen")
QWEN_READONLY = ("Read", "Glob", "Grep", "Bash(ls *)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(wc *)",
                 "Bash(echo *)", "Bash(pwd)", "Bash(git status *)", "Bash(git log *)", "Bash(git diff *)")
# worker → (program, what goes right before the task)
WORKERS = {"claude-api": ([os.path.expanduser("~/.local/bin/claude-api-job")], []),
           "claude": ([CLAUDE], ["--"]),
           "1017": (["dsh-tui"], ["--"]),
           "qwen": ([QWEN, "--config-dir", os.path.expanduser("~/.qwen1")]
                    + [x for t in QWEN_READONLY for x in ("--allowed-tools", t)], ["-i"])}


class OrcaError(RuntimeError):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def call(*args: str, timeout: float = 20) -> dict:
    """One Orca CLI call → its `result`; OrcaError when Orca is missing, closed or refuses."""
    try:
        p = subprocess.run([ORCA, *args, "--json"], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except FileNotFoundError as e:
        raise OrcaError(f"找不到 Orca 的指令：{ORCA}", "missing") from e
    except (OSError, subprocess.SubprocessError) as e:
        raise OrcaError(f"Orca 沒回應：{e!r}"[:200], "unreachable") from e
    try:
        d = json.loads(p.stdout)
    except ValueError:
        d = None
    if isinstance(d, dict) and d.get("ok") and p.returncode == 0:
        return d.get("result") or {}
    err = (d or {}).get("error") if isinstance(d, dict) else None
    if isinstance(err, dict):
        raise OrcaError(str(err.get("message") or err.get("code") or "error"), str(err.get("code") or ""))
    raise OrcaError((p.stderr or p.stdout).strip()[-200:] or f"rc {p.returncode}", "unreadable")


def command(worker: str, task: str, resume: str | None = None, extra: list[str] | None = None) -> list[str]:
    """The worker's own command line (no shell around it)."""
    if worker not in WORKERS:
        raise ValueError(f"worker 只能是 {', '.join(WORKERS)}")
    prog, pre = WORKERS[worker]
    if worker == "claude-api":
        prog = prog + (["--resume", resume] if resume else []) + ["--permission-mode", "bypassPermissions"]
    elif worker == "claude":  # Remote Control: the Claude App and the phone see it (`agent launch` has no --session-id)
        prog = prog + (["--resume", resume] if resume else []) + [
            "--remote-control", "--permission-mode", "bypassPermissions"]
    return prog + list(extra or []) + pre + [task]


def run_script(d: Path, worker: str, cwd: str, argv: list[str]) -> str:
    """run.sh: cd, run the worker, write its exit code. claude-api's output also goes to `out` (its screen is gone
    once the terminal closes); a TUI keeps the terminal to itself."""
    q = shlex.quote
    lines = ["# 小妹開的工人（duplex/orca_term.py）", f"cd -- {q(cwd)} || exit 1"]
    if worker == "claude-api":
        lines += [f"export CLAUDE_API_SID_OUT={q(str(d / 'sid'))}",
                  f"{shlex.join(argv)} 2>&1 | tee {q(str(d / 'out'))}", "code=${pipestatus[1]}"]
    else:
        lines += [shlex.join(argv), "code=$?"]
    lines += [f"print -r -- $code > {q(str(d / 'exit.tmp'))} && mv -f {q(str(d / 'exit.tmp'))} {q(str(d / 'exit'))}"]
    return "\n".join(lines) + "\n"


def workspaces() -> list[str]:
    return [str(w.get("path")) for w in call("worktree", "ps").get("worktrees") or [] if w.get("path")]


def workspace_for(folder: str, fallback: str) -> str | None:
    """The deepest Orca workspace that is or contains `folder`, else the one for `fallback`; None if neither."""
    ws = workspaces()
    for f in (folder, fallback):
        p = os.path.realpath(f)
        hits = [w for w in ws if p == os.path.realpath(w) or p.startswith(os.path.realpath(w).rstrip("/") + "/")]
        if hits:
            return max(hits, key=len)
    return None


def terminals() -> list[dict]:
    return list(call("terminal", "list").get("terminals") or [])


def pane_key(t: dict) -> str:
    return t.get("paneKey") or f"{t.get('tabId')}:{t.get('leafId')}"


def agents() -> dict[str, dict]:
    """paneKey → Orca's agent row (agent, state, lastAssistantMessage)."""
    return {a["paneKey"]: a for a in call("agent", "list").get("agents") or [] if a.get("paneKey")}


def create(workspace: str, title: str, cmd: str) -> dict:
    return call("terminal", "create", "--worktree", f"path:{workspace}", "--title", title, "--command", cmd,
                timeout=30).get("terminal") or {}


def read(handle: str, lines: int = 60) -> str:
    t = call("terminal", "read", "--terminal", handle, "--screen", "--limit", str(lines), timeout=15).get("terminal")
    tail = (t or {}).get("tail") or []
    return "\n".join(str(x) for x in tail) if isinstance(tail, list) else str(tail)


def show(handle: str) -> dict:
    return call("terminal", "show", "--terminal", handle, timeout=15).get("terminal") or {}


def send(handle: str, text: str, enter: bool = True, wait: float = 0) -> dict:
    """enter=False for a choice box: the digit picks the option by itself, an Enter after it would land in the next prompt.
    wait > 0: `--wait-submit`, Orca watches that long for the prompt to start a turn and never resends → its receipt
    {stages: [input_accepted, turn_started?], observation: supported | unsupported | permission …} (probed a
    Claude started with `terminal create` reports provider/observation "unsupported" and returns at once)."""
    r = call("terminal", "send", "--terminal", handle, "--text", text, *(["--enter"] if enter else []),
             *(["--wait-submit", f"{wait:g}"] if wait else []), timeout=30 + wait)
    return (r.get("send") or {}).get("prompt") or {}


def handles_of(pids: list[int]) -> dict[int, str] | None:
    """pid → the Orca terminal it runs in (its ORCA_TERMINAL_HANDLE), for processes started inside Orca. Only that one
    variable is kept: the environment also holds Orca's hook token."""
    pids = [int(p) for p in pids if p]
    if not pids:
        return {}
    try:
        out = subprocess.run(["ps", "-E", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, pids))],
                             capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None  # unknown, not "none of them": the caller keeps its last answer
    found = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s.*?\bORCA_TERMINAL_HANDLE=(term_[\w-]+)", line)
        if m:
            found[int(m.group(1))] = m.group(2)
    return found


def interrupt(handle: str) -> None:
    call("terminal", "send", "--terminal", handle, "--interrupt", timeout=30)


def close(handle: str) -> None:
    call("terminal", "close", "--terminal", handle, timeout=30)
