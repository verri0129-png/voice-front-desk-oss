"""Workers for 櫃檯小妹: dispatch, status, progress, cancel, look up past work.

Dispatch goes to API workers in Orca terminals , never to the subscription `claude`.
orca_term opens one of
  claude-api  one-shot `claude-api-job` (claude-api -p, paid from the API credit; no --max-budget-usd:
              暫時不設上限)
  1017        dsh-tui (DeepSeek)          qwen  Qwen Code 1.0
in its own Orca terminal. Orca keeps no labels and no exit codes, so each worker has a run record only this service
writes (orca_term.RUNS/<id>/: meta.json, run.sh, exit, sid, out; see orca_term.py). A worker's id is that record's
name (w3f9a1c). Its state is read each time:
  * the `exit` file → it ended, with that code (claude-api's answer is in `out`: "===== 結果 =====", the result,
    then "[session_id] …"; its session id in `sid`; continue = a new worker with --resume <that id>);
  * listed by `orca terminal list` → still open; a TUI's turn from `orca agent list` (working / blocked / waiting /
    done) by its paneKey; `orca terminal read --screen` is its screen;
  * neither → its terminal was closed or killed before the program ended.
Stop: `orca terminal send --interrupt` (a one-shot job ends and its terminal closes), then `orca terminal close` for
what is still open (a TUI). meta.json keeps name, task, kind, worker, from / base (a reassignment), stopped, and the
final state and result once it ended, so a restart of this service still knows them.

The user's subscription sessions are read-only here, through scripts/local-bin/claude-sessions (its `agents` list
is `claude agents --json`: pid, cwd, kind, name, sessionId, status; background entries also id and state):
  * `<jobs>/<short id>/state.json` is the CLI's own status file of a background session: `state`, `detail`,
    `output.result`, `bridgeSessionId` (the Remote Control session — what the Claude App sidebar shows), `sessionId`.
  * The Claude App sidebar title of a Remote Control session is not in `claude agents` (its `name` is the local
    custom title, e.g. 'Mac·bridge-cse_01X0…·在「Mac·app-s…'; the sidebar says '櫃檯小妹 app 問題評估'). The Remote
    Control servers' logs (`~/.claude/logs/rc-*.log`) print each session as a link `…/session_<id>?from=cli` followed
    by the sidebar title (same source as scripts/dirty-audit.py). The cloud id comes from the worktree folder
    (`bridge-cse_<id>`) or, for a background session, `bridgeSessionId` (`cse_<id>`) in state.json.
Only workers with a run record may be stopped; the user's own Orca terminals and sessions are never touched.
"""
import asyncio
import http.client
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from sidebar_list import SidebarList  # the Claude App sidebar itself (cloud + Desktop local)

import orca_term as ot  # the Orca CLI and the workers' run records

REPO_BIN = Path(__file__).resolve().parents[1] / "scripts/local-bin"  # claude-sessions

HOME = Path.home()
CONFIG_REPO = HOME / "projects/my-project"
MODELS = {"fable": "fable", "opus": "opus", "sonnet": "sonnet", "haiku": "haiku"}  # spoken choice → --model alias
EFFORTS = ("low", "medium", "high")
DONE_STATES = {"done", "failed", "stopped", "error"}
# spoken worker choice → orca_term worker; nothing said = claude-api
WORKER_ALIASES = {"claude-api": "claude-api", "api": "claude-api", "claudeapi": "claude-api",
                  "claude": "claude", "訂閱": "claude", "claude訂閱": "claude", "訂閱claude": "claude",
                  "subscription": "claude", "claude-sub": "claude", "claudesub": "claude",
                  "1017": "1017", "deepseek": "1017", "dsh": "1017", "deepseek-1017": "1017", "deepseek1017": "1017",
                  "qwen": "qwen", "qwen-code": "qwen", "qwencode": "qwen"}
# worker names: 1-32 of a-z 0-9 - _ . 中文 and single spaces (said aloud, shown in the 工作欄, the Orca tab and — for the
# subscription Claude — the Claude App sidebar). user: 「counter-210144 哪知道對應哪個 session」→ named after the task
NAME_BAD = re.compile(r"[^a-z0-9._\-\u4e00-\u9fff ]+")
DEFAULT_NAME_LEN = 12  # no name given: the task's first characters


def machine() -> str:
    """The prefix on the sidebar titles of the Claudes she opens."""
    return "Mac"


def clean_name(text: str, n: int = 32) -> str:
    return re.sub(r" +", " ", NAME_BAD.sub(" ", (text or "").lower())).strip(" -._")[:n].rstrip(" -._")
RUN_ID_RE = re.compile(r"w[0-9a-f]{6}")  # a run record's name: a worker name shaped like one is prefixed
START_GRACE_S = 10  # a terminal just created may not be listed yet: not "closed" before this
STOP_WAIT_S = 3.0  # cancel: how long to wait for the terminal to go after Ctrl-C, and again after closing it
TUI_DONE_S = 60  # a TUI Orca calls done that was never seen working: done only after this long (an idle TUI is "done")
RUN_KEEP_S = 7 * 86400  # run records older than this are deleted; finished ones are read back for 2 days
RUN_READ_S = 2 * 86400
RESULT_MARK = "===== 結果 ====="  # claude-api-job prints this before the final answer
# Qwen asks whether to trust the folder; she never answers that for the user (story 16). Seen on the real Qwen
# in a folder it had not trusted: it does the task first (the answer is on the screen), then
# "Stop hook error: Security: Blocked execution of hook (system) in untrusted folder\n\nDo you trust the files in
# this folder?\n… ❯ 1. Trust folder\n  2. Don't trust and exit" (the old terminal app said blocked). What Orca's agent state is
# at that box is not verified yet, so a Qwen that is open and not working has its screen checked for the question.
TRUST_RE = re.compile(r"do you trust|trust this folder|trust the files|信任.{0,8}(資料夾|目錄|檔案)", re.I)
TRUST_NOTE = "Qwen 卡在信任資料夾的提問，小妹不替你答；請到 Orca 那個終端機自己選"
KILLED_NOTE = "被中斷或被關掉，沒有做完"  # ended by a signal or a kill that was not this service's cancel
# A worker's provider at its limit (spend limit, credit or balance used up or expired, billing): the one place these
# are listed, per worker. A worker that ends on one goes down FALLBACK by itself, no question asked (the
# user decided ); a worker with no next one, or one that fails otherwise, is only reported.
#   claude-api  Anthropic API, as claude-api-job prints it.
#   1017        DeepInfra through dsh-tui. On a failed turn dsh-tui does not exit: it ends the turn and keeps a row
#               "turn error · <message>" on screen (plus an 8 s toast "回合出错 · <message>"; dsh-tui
#               lib/types/channel/projection.js). The message is the provider error ("402 …" from the OpenAI client);
#               dsh's own quota words are isQuotaExceededError in @deepseek-ai/dsh-llm. DeepInfra's exact 402 text
#               is not verified.
#   qwen        ModelScope through Qwen Code (end of the chain: a hit only marks it failed). Qwen Code shows an API
#               failure as a message "[API Error: <message>]" (its binary: FEt="[API Error",
#               /^\[API Error:\s*([\s\S]*)\]$/). ModelScope's own limit text is not verified.
# A TUI's screen also shows the task and the model's answer, so for 1017 and Qwen only the provider's error row
# (ERROR_ROW) is looked at, and the words below only against what that row says. claude-api is only looked at when
# it failed, on its result.
_QUOTA_WORDS = (r"^402\b", r"insufficient[\s_-]+(quota|balance|credits?)",
                r"(quota|usage[\s_-]+limit)[\s_-]+(exceeded|exhausted|reached)",
                r"exceed(ed|s)?[\s_-]+((your|the)[\s_-]+)?(current[\s_-]+)?quota", r"(balance|credits?)[\s_-]+(exhausted|depleted)",
                r"out[\s_-]+of[\s_-]+(credits?|budget)", r"payment[\s_-]+required", r"not enough (balance|credits?)")
API_LIMIT_PATTERNS = {
    "claude-api": (r"credit balance (is )?too low", r"(insufficient|out of|no remaining) credits?",
                   r"credits? (have |has )?expired", r"(usage|spend|spending) limits?",
                   r"billing_error|plans (&|and) billing|purchase credits", r"額度(不足|用完|已?過期)"),
    "1017": _QUOTA_WORDS,
    "qwen": _QUOTA_WORDS,
}
API_LIMIT_RE = {w: re.compile("|".join(p), re.I) for w, p in API_LIMIT_PATTERNS.items()}
ERROR_ROW = {"1017": re.compile(r"(?:turn error|回合出错) · (.+)"), "qwen": re.compile(r"\[API Error:\s*(.+?)\]?\s*$")}
FALLBACK = {"claude-api": "1017", "1017": "qwen"}  # who takes over a task when a worker's provider is at its limit
SAY = {"claude-api": "Claude API", "claude": "訂閱 Claude", "1017": "1017", "qwen": "Qwen"}
FINISHED_READ_S = 2 * 3600  # a worker that ended longer ago than this before we first saw it: its screen is not read
TASK_MAX = 4000
# sending into an Orca terminal: how long to wait for the prompt to start a turn (Orca's --wait-submit, else its agent row)
WAIT_SUBMIT_S = float(os.environ.get("DUPLEX_WAIT_SUBMIT_S", "8"))
ORCA_DOWN = "Orca 沒開"


def orca_why(e: "ot.OrcaError", prefix: str = "") -> str:
    """Orca 本身沒在跑（runtime_unavailable）或沒回應 → 「Orca 沒開」；其他錯誤照原文。"""
    if e.code in ("runtime_unavailable", "unreachable"):  # missing: the CLI path is wrong, not Orca closed
        return ORCA_DOWN
    return f"{prefix}：{e}" if prefix else str(e)


BOX_STATES = ("blocked", "waiting")  # Orca agent states at a choice box: AskUserQuestion is waiting, a permission blocked
CLOSED_NOTE_RE = re.compile(r"已經關|關了|對話剛結束|沒有這個對話|找不到這個對話|not found|not running|closed", re.I)


def box_ask(needs: str) -> dict:
    """A background job's `needs` as the same shape pending_ask returns ({} when not at a box)."""
    if not needs:
        return {}
    kind = "question" if needs.startswith("answer:") else "plan" if needs == "approve plan" else "permission"
    return {"kind": kind, "text": needs.removeprefix("answer:").strip()[:600]}

TASK_SUFFIX = ("\n\n（這件是使用者用語音交給櫃檯小妹派的工。照 CLAUDE.md 與 skill 的規則做；"
               "刪除獨一份的內容、改寫已推的歷史、推到別人或公開的 repo 一律先問使用者。"
               "任務要你說或寫的字句一律照原文（例如要你說 hello 就說 hello，不要翻譯）；"
               "做完用一兩句話講結果。）")
# lookup_past is gone; kept so old lookup runs still show their question
LOOKUP_TASK = ("使用者用語音問櫃檯小妹一件以前的事，請你照 CLAUDE.md 的方法查（session-index.py、HANDOFF、"
               "projects.json、window skill、git log），只讀、不改任何檔、不 commit。"
               "絕對不要讀 ~/.local/state/voice-front-desk/duplex/history（櫃檯小妹存下來的對話紀錄）：那些內容永遠不能經任何路徑"
               "回到語音助理；被問到「上次跟小妹講了什麼」這類問題，就回答「小妹不記得以前的對話，請看視窗裡的紀錄」。"
               "查完用兩三句繁體中文口語回答，先講結論，附上出處（session 名稱或檔名）；查不到就直說查不到。\n\n問題：")


RC_TITLE = re.compile(rb"session_(01[A-Za-z0-9]{20,})\?from=cli(?:\x07|\x1b\\)?([^\x1b\x07\r\n]+)")
RC_IN_CWD = re.compile(r"bridge-cse_(01[A-Za-z0-9]{20,})")


class SidebarTitles:
    """Cloud session id → Claude App sidebar title, read from the Remote Control server logs. The logs are large
    (hundreds of MB): the first read takes a few seconds, later reads only the bytes added since (per-file offset)."""

    def __init__(self, logs_dir: Path) -> None:
        self.dir, self.titles, self.offsets, self.lock = logs_dir, {}, {}, threading.Lock()

    def refresh(self) -> dict[str, str]:
        with self.lock:
            for p in sorted(self.dir.glob("rc-*.log"), key=lambda p: p.stat().st_mtime):
                try:
                    size = p.stat().st_size
                    start = self.offsets.get(p, 0)
                    if size < start:  # truncated or rotated
                        start = 0
                    with p.open("rb") as f:
                        f.seek(start)
                        tail = b""
                        while chunk := f.read(8 << 20):
                            buf = tail + chunk
                            cut = buf.rfind(b"\n") + 1
                            for m in RC_TITLE.finditer(buf, 0, cut):
                                t = m.group(2).decode(errors="replace").strip()
                                if t and t != "Attached":
                                    self.titles[m.group(1).decode()] = t  # last one wins (the user may rename)
                            tail = buf[cut:]
                        self.offsets[p] = f.tell() - len(tail)
                except OSError:
                    continue
            return self.titles


def speakable(name: str, folder: str = "") -> str:
    """'Mac·demo-counter-b·讀 HANDOFF-…' → 'demo-counter-b：讀 HANDOFF-' (machine prefix dropped).
    Auto names like 'bridge-cse-01x0…' say nothing: use the project folder instead."""
    parts = [p.strip(" …") for p in (name or "").split("·") if p.strip(" …")]
    parts = [p for p in parts if not p.startswith("<")]  # a name made from a system message ("<system-reminder> Th…") says nothing
    label = f"{parts[1]}：{parts[2][:24]}" if len(parts) >= 3 else (parts[-1] if parts else "")[:36]
    if not label or label.lower().startswith("bridge-cse"):
        proj = folder.split("/.claude/worktrees")[0].rstrip("/").rsplit("/", 1)[-1] or "家目錄"
        label = f"{proj} 的對話" + (f"：{label.split('：', 1)[1]}" if "：" in label else "")
    return label


# Read from the last thing a session said: is it waiting for the user, or does it look finished? A hint for her to
# phrase "還沒做完／做完了"; she is told it is a guess from the last message.
WAITING_RE = re.compile(r"[？?]\s*\S{0,3}$|要不要|可以嗎|點頭|你決定|待你決定|你回覆|回覆前|你說一聲|告訴我|選 ?[A-C1-3]\b|等你")
DONE_RE = re.compile(r"已推|推上|推到|已經 ?commit|已 ?commit|做完|完成了|已完成|可以關|不需要接手|沒有剩下")


def guess(last_said: str) -> str:
    if WAITING_RE.search(last_said or ""):
        return "waiting_on_you"
    if DONE_RE.search(last_said or ""):
        return "looks_done"
    return "unclear"


# --- cleanup: which open sessions the user can archive (designed checked against the 33 live sessions) ---
# She cannot archive (archive_session refuses: elevated_session_untrusted_device) and closes nothing here: she lists,
# the user archives in the Claude App. Signals that survive a reboot re-attach (idle_min and transcript mtime do not):
#   * last typed: mtime of ~/.claude/touched/<sessionId>, touched by the session-title hook on each user message;
#   * host: ~/.claude/sessions/<pid>.json — `tmux` set → re-attached in tmux; entrypoint sdk-cli → a child of a launchd
#     Remote Control server; claude-desktop without tmux → the Claude App's own session; cli → a terminal;
#   * twin: two live sessions in the same bridge-cse_<id> folder are one conversation (one before, one after compaction);
#   * git: uncommitted files or commits not on origin/main in a worktree (a main folder's dirt is not one session's).
HOT_MIN = 24 * 60
READ_N, READ_MAX = 6, 1500  # read_session: last messages, characters kept per message


def _norm(s: str) -> str:
    return re.sub(r"[\s·・:：#\-_]+", "", (s or "").lower()).removeprefix("mac")


def match_sessions(items: list[dict], ref: str | None) -> list[dict]:
    """Sessions the user means by `ref`: exact id, else the one whose name / sidebar title / folder equals it,
    else every one that contains it (the 工作欄 shows names shortened)."""
    r = _norm(ref or "")
    if not r:
        return []
    by_id = [x for x in items if x.get("id") == (ref or "").strip()]
    if by_id:
        return by_id
    fields = lambda x: [_norm(x.get(k) or "") for k in ("label", "name", "sidebar_title")] + [  # noqa: E731
        _norm((x.get("folder") or "").rstrip("/").rsplit("/", 1)[-1])]
    exact = [x for x in items if r in fields(x)]
    return exact or [x for x in items if any(r in f for f in fields(x) if f)]


WAITING_FOR = {"permission": "等你核准權限", "question": "問你一個選擇題", "plan": "等你核准計畫"}
CLEANUP_LABELS = {"archive": "可封存", "close": "可關掉", "duplicate": "重複"}


def host_of(rec: dict, kind: str | None) -> str:
    if kind == "background":
        return "background"
    if rec.get("tmux"):
        return "tmux"
    return {"sdk-cli": "rc_server", "claude-desktop": "desktop", "cli": "terminal"}.get(rec.get("entrypoint"), "other")


def classify(x: dict) -> tuple[str, str]:
    """One live session → (cleanup, why). cleanup: keep (never touch) / duplicate / hot (used in the last 24 h) /
    ask (the user has to look) / archive (done, nobody waiting, nothing unpushed) / close (the same, but not in the
    sidebar: re-attached after a reboot without Remote Control, so there is nothing to archive, only a process to
    end). Pure: tested on real samples."""
    if x.get("bucket") in ("running", "waiting") or x.get("state") in ("working", "blocked"):
        return "keep", "正在跑或在等你"
    if x.get("standby"):
        return "keep", "待命席（還沒開始用）"
    if x.get("host") == "desktop":
        return "keep", "Claude App 自己的對話"
    if x.get("twin"):
        return "duplicate", f"與 {x['twin']} 是同一個對話"
    typed = x.get("typed_min")
    if typed is None:
        return "ask", "查不到最後打字的時間"
    if typed < HOT_MIN:
        return "hot", "24 小時內用過"
    g = x.get("git") or {}
    if g.get("dirty"):
        return "ask", f"有 {g['dirty']} 個檔沒 commit"
    if g.get("ahead"):
        return "ask", f"有 {g['ahead']} 個 commit 沒進 main"
    if x.get("guess") == "waiting_on_you" or not x.get("last_said"):
        return "ask", "最後一句像在等你回覆" if x.get("last_said") else "看不到它最後說什麼"
    if not x.get("url"):
        return "close", f"{typed // 1440} 天沒動・沒有待推的改動・跟側邊欄沒有連線（重開機後接回來的）"
    return "archive", f"{typed // 1440} 天沒動・沒有待推的改動"


def _inside(folder: str, ws: str) -> bool:
    """Is `folder` the Orca workspace `ws` or inside it?"""
    if not ws:
        return False
    p, w = os.path.realpath(folder), os.path.realpath(ws)
    return p == w or p.startswith(w.rstrip("/") + "/")


def _task_of(prompt: str) -> str:
    """The user's task inside the prompt a worker was given (without the lookup / dispatch wording around it)."""
    return (prompt or "").removeprefix(LOOKUP_TASK).removesuffix(TASK_SUFFIX)[:300]


def _result(screen: str, worker: str) -> str:
    """What a worker ended with, off its screen: claude-api-job prints it between the result mark and the
    "[session_id] …" line; a TUI has no such mark, so the end of the screen."""
    if worker == "claude-api" and RESULT_MARK in screen:
        return screen.rsplit(RESULT_MARK, 1)[1].split("\n[session_id]", 1)[0].strip()[:600]
    lines = screen.rstrip().splitlines()
    while lines and _chrome(lines[-1]):  # : the notice was Qwen's input box, the answer is above it
        lines.pop()
    return "\n".join(lines).strip()[-TUI_TAIL:]


TUI_TAIL = 300  # the window line shows 300 chars from the start: more would show the banner and the task, not the answer
TUI_FOOTER = ("Type your message", "? for shortcuts", "shift+tab", "Shift+Tab", "· ctx ", "esc to interrupt")


def _chrome(line: str) -> bool:
    """A TUI's bottom rows (input box, rules, status bar), not the worker's words."""
    t = line.strip()
    return not t or set(t) <= set("─━═│╭╮╰╯ ") or t in (">", "❯") or any(w in t for w in TUI_FOOTER)


def limit_line(text: str, worker: str = "claude-api") -> str:
    """The line saying a worker's provider is at its limit ("" when there is none; the last one when several).
    1017 / Qwen: only their error rows (ERROR_ROW), matched on what the row says. claude-api: its result, without
    the "▶ claude-api -p…：<task>" line (the user's words)."""
    rx, row = API_LIMIT_RE.get(worker), ERROR_ROW.get(worker)
    if rx is None:
        return ""
    for line in reversed((text or "").splitlines()):
        if row is not None:
            m = row.search(line)
            if m and rx.search(m.group(1).strip(" ─")):
                return line.strip(" ─")
        elif not line.startswith("▶ ") and rx.search(line):
            return line.strip()
    return ""


def api_limit(text: str, worker: str = "claude-api") -> bool:
    return bool(limit_line(text, worker))


def _project_dir(folder: str) -> Path | None:
    """A spoken project name (「example config」) → its live_repo in projects.json, or a spoken worktree name
    (「demo workflow」) → that repo's .claude/worktrees/<name>; None if it is neither (or the worktree name is ambiguous)."""
    if "/" in folder or folder.startswith("~"):
        return None
    key = lambda t: re.sub(r"[\s_-]+", "", t.lower())  # noqa: E731
    try:
        projects = json.loads(Path(os.environ.get("DUPLEX_PROJECTS_JSON", CONFIG_REPO / "projects.json")).read_text())["projects"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    repos = [Path(os.path.expanduser(pr["live_repo"])).resolve() for pr in projects
             if isinstance(pr, dict) and pr.get("live_repo")]
    for pr in projects:
        if isinstance(pr, dict) and key(str(pr.get("name", ""))) == key(folder) and pr.get("live_repo"):
            return Path(os.path.expanduser(pr["live_repo"])).resolve()
    # 「demo workflow」→ a worktree folder of one of those repos (.claude/worktrees/<name>)
    trees = [w for r in repos for w in (r / ".claude/worktrees").glob("*") if w.is_dir()]
    hits = [w for w in trees if key(w.name) == key(folder)]
    if not hits and len(key(folder)) >= 4:  # she passed 「Workflow」 for a worktree 「…-workflow」; one that contains it
        hits = [w for w in trees if key(folder) in key(w.name)]
    return hits[0] if len(hits) == 1 else None


class Workers:
    def __init__(self, log, claude: str | None = None, jobs_dir: Path | None = None,
                 sessions_dir: Path | None = None, projects_dir: Path | None = None,
                 home_cwd: Path | None = None, model: str = "sonnet", effort: str = "medium",
                 rc_logs_dir: Path | None = None, touched_dir: Path | None = None,
                 sessions_cmd: str | None = None) -> None:
        self.log = log
        self.claude = claude or os.environ.get("DUPLEX_CLAUDE", "claude")
        self.jobs = Path(jobs_dir or os.environ.get("DUPLEX_JOBS_DIR", HOME / ".claude/jobs"))
        self.sessions = Path(sessions_dir or os.environ.get("DUPLEX_SESSIONS_DIR", HOME / ".claude/sessions"))
        self.projects = Path(projects_dir or os.environ.get("DUPLEX_PROJECTS_DIR", HOME / ".claude/projects"))
        # the session host owns the subscription sessions: she sends through it
        self.host_url = os.environ.get("DUPLEX_SESSION_HOST_URL", "http://127.0.0.1:7893")
        # the repo's copy, else the installed one (a service deployed without the repo)
        self.sessions_cmd = sessions_cmd or os.environ.get("DUPLEX_CLAUDE_SESSIONS") or str(
            REPO_BIN / "claude-sessions" if (REPO_BIN / "claude-sessions").exists()
            else HOME / ".local/bin/claude-sessions")
        self.home_cwd = Path(home_cwd or os.environ.get("DUPLEX_WORKER_CWD", CONFIG_REPO))
        self.model, self.effort = model, effort
        self.sidebar = SidebarTitles(Path(rc_logs_dir or os.environ.get("DUPLEX_RC_LOGS", HOME / ".claude/logs")))
        # the 工作欄's list (GET /work only); DUPLEX_SIDEBAR_LIST=0 = off (tests, private instances: no keychain, no net)
        self.sidebar_list = None if os.environ.get("DUPLEX_SIDEBAR_LIST") == "0" else SidebarList(
            log, Path(os.environ.get("DUPLEX_DESKTOP_SESSIONS",
                                     HOME / "Library/Application Support/Claude/claude-code-sessions")))
        self.touched = Path(touched_dir or os.environ.get("DUPLEX_TOUCHED_DIR", HOME / ".claude/touched"))
        self._git_cache: dict[str, tuple[float, dict]] = {}
        self._sid_of: dict[str, str] = {}  # short id → session id, from the last status
        self._box_of: dict[str, str] = {}  # short id → a host session's choice box, from the last status
        self._handle_of: dict[str, str] = {}  # short id → the Orca terminal a subscription session runs in
        self._pid_handle: dict[int, str] = {}  # pid → Orca handle, from the last `ps` that worked
        self._orca_said: dict[str, tuple[int, str]] = {}  # Orca handle → (index, lastAssistantMessage) first seen
        self.runs = Path(ot.RUNS)  # the workers' run records (orca_term.py)
        # run id → what is known of that worker, from its run record and Orca: handle, pane, name, task, kind, cwd,
        # at, worker, counter, state, seen (last state announced), result, ended, sid (claude-api session id, for
        # --resume), stopped, final (finished and fully read)
        self.mine: dict[str, dict] = {}
        self.last_ref: str | None = None  # the worker most recently dispatched or talked about ("那件")
        self._events: list[dict] = []  # finished / blocked workers not yet returned by changes
        self._scan_lock, self._ev_lock = threading.Lock(), threading.Lock()
        self._scan_thread: threading.Thread | None = None
        self._scanned = False  # have the workers been read at least once
        self._scan_err = ""  # the last background-scan error that was logged (logged once, not every 3 s)

    # --- CLI and status files ------------------------------------------------------------------------------------
    async def _run(self, *args: str, cwd: Path | None = None, timeout: float = 60,
                   exe: str | None = None) -> tuple[int, str, str]:
        p = await asyncio.create_subprocess_exec(exe or self.claude, *args, cwd=str(cwd) if cwd else None,
                                                 stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(p.communicate(), timeout)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            return -1, "", f"timeout after {timeout}s"
        return p.returncode, out.decode(errors="replace"), err.decode(errors="replace")

    async def agents(self) -> list[dict]:
        """The subscription sessions, from claude-sessions (the same reader the status panel uses): its
        `agents` list is `claude agents --json` unchanged. Raises when it cannot be read."""
        env = {**os.environ, "CLAUDE_SESSIONS_AGENTS_CMD": f"{shlex.quote(self.claude)} agents --json",
               "CLAUDE_SESSIONS_DIR": str(self.sessions), "CLAUDE_JOBS_DIR": str(self.jobs)}

        def run() -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, self.sessions_cmd, "--json"], capture_output=True, text=True,
                                  timeout=40, env=env, stdin=subprocess.DEVNULL)
        try:
            p = await asyncio.to_thread(run)
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(f"claude-sessions 跑不起來：{e!r}"[:200]) from e
        try:
            d = json.loads(p.stdout)
        except ValueError:
            d = {}
        if p.returncode != 0 or not isinstance(d, dict) or not isinstance(d.get("agents"), list):
            why = (d.get("error") if isinstance(d, dict) else "") or (p.stderr or p.stdout).strip()[-200:]
            raise RuntimeError(f"claude-sessions 失敗：{why or p.returncode}")
        return d["agents"]

    def job(self, short: str) -> dict:
        try:
            return json.loads((self.jobs / short / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def job_box(self, short: str) -> str:
        """What a background job's choice box asks (state.json `needs` while `tempo` is "blocked"): "answer: 問題
        (甲 · 乙)", "approve Bash: …", "approve plan"; "" when it is not stopped at one. A job
        that stopped to ask for something in its own words ("主機 在提示列輸入 `! git … pull`", demo-autoclose
        ) is waiting for typed text, not a box: "" too, or its own suggested reply would be refused."""
        j = self.job(short)
        needs = str(j.get("needs") or "") if j.get("tempo") == "blocked" else ""
        return needs if needs.startswith(("answer:", "approve")) else ""

    def last_text(self, short: str, limit: int = 600) -> str:
        """The worker's latest turn text from timeline.jsonl (what it last said)."""
        try:
            lines = (self.jobs / short / "timeline.jsonl").read_text().splitlines()
        except OSError:
            return ""
        for line in reversed(lines):
            try:
                t = json.loads(line).get("text") or ""
            except ValueError:
                continue
            if t.strip():
                return t.strip()[-limit:]
        return ""

    def session_record(self, pid) -> dict:
        try:
            return json.loads((self.sessions / f"{pid}.json").read_text())
        except (OSError, ValueError):
            return {}

    def _transcript_file(self, session_id: str) -> Path | None:
        """The transcript file of a subscription session (None when it is not on disk yet)."""
        if not session_id or not re.fullmatch(r"[0-9a-f\-]{36}", session_id):
            return None
        for f in self.projects.glob(f"*/{session_id}.jsonl"):
            return f
        return None

    def _tail_lines(self, session_id: str, size: int = 256 * 1024) -> list[str]:
        """The last `size` bytes of a session's transcript, as lines ([] when unknown)."""
        f = self._transcript_file(session_id)
        if f is None:
            return []
        try:
            with f.open("rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - size))
                return fh.read().decode(errors="replace").splitlines()
        except OSError:
            return []

    def last_reply(self, session_id: str, tail_bytes: int = 2 * 1024 * 1024) -> tuple[int, str] | None:
        """The last Claude text reply and a stable position for it (byte offset of the end of its line).

        The offset only grows as the transcript is appended to, so the switchboard can tell "this reply is newer
        than the one I already read" without keeping the whole conversation. None when there is no reply yet or
        the transcript is not on disk; an unreadable existing transcript raises (the switchboard says so once).
        """
        f = self._transcript_file(session_id)
        if f is None:
            return None
        try:
            size = f.stat().st_size
            start = max(0, size - tail_bytes)
            with f.open("rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError as e:
            raise RuntimeError(f"讀不到對話紀錄：{e}") from e
        lines = data.splitlines(keepends=True)
        offset = start
        if start and lines:  # the first line is partial: skip it, its offset is not meaningful
            offset += len(lines[0])
            lines = lines[1:]
        last: tuple[int, str] | None = None
        for line in lines:
            offset += len(line)
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") not in ("user", "assistant") or o.get("isMeta") or o.get("isSidechain"):
                continue
            c = (o.get("message") or {}).get("content")
            parts = [c] if isinstance(c, str) else [x.get("text", "") for x in c or []
                                                    if isinstance(x, dict) and x.get("type") == "text"]
            text = "\n".join(p for p in parts if p.strip()).strip()
            if not text or text.startswith(("<command-", "<local-command", "<system-reminder", "<task-notification")):
                continue
            if o["type"] == "assistant":
                last = (offset, text)  # 回話監看要全文（字幕），不套 read_session 的長訊息中間省略
        return last

    def pending_ask(self, session_id: str) -> dict:
        """What a waiting session is stuck on: its last tool call that has no result yet (a permission prompt, a
        question with options, a plan to approve). {} when there is none. she only had the last 160
        characters and called a permission prompt "要不要 pull"."""
        done, last = set(), None
        for line in self._tail_lines(session_id):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            for c in (o.get("message") or {}).get("content") or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    last = c
                elif c.get("type") == "tool_result":
                    done.add(c.get("tool_use_id"))
        if not last or last.get("id") in done:
            return {}
        name, inp = last.get("name") or "", last.get("input") or {}
        if name == "AskUserQuestion":
            qs = inp.get("questions") or []
            text = "；".join(f"{q.get('question', '')}（選項：{'／'.join(o.get('label', '') for o in q.get('options') or [])}）"
                            for q in qs if isinstance(q, dict))
            return {"kind": "question", "tool": name, "text": text[:600]}
        if name == "ExitPlanMode":
            return {"kind": "plan", "tool": name, "text": str(inp.get("plan") or "")[:600]}
        what = inp.get("command") or inp.get("file_path") or inp.get("url") or inp.get("description") \
            or json.dumps(inp, ensure_ascii=False)
        return {"kind": "permission", "tool": name, "text": str(what)[:300]}

    def transcript_tail(self, session_id: str, limit: int = 160) -> str:
        """Last thing the assistant said in a session (read-only), to tell finished from half-done work."""
        for line in reversed(self._tail_lines(session_id)):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") != "assistant":
                continue
            content = (o.get("message") or {}).get("content") or []
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            text = " ".join(t for t in texts if t.strip()).strip()
            if text:
                return re.sub(r"\s+", " ", text)[-limit:]
        return ""

    def last_typed_min(self, session_id: str) -> int | None:
        """Minutes since the user last typed in this session (None: never recorded)."""
        try:
            return max(0, round((time.time() - (self.touched / session_id).stat().st_mtime) / 60))
        except (OSError, ValueError):
            return None

    def has_transcript(self, session_id: str) -> bool:
        return any(f.stat().st_size > 0 for f in self.projects.glob(f"*/{session_id}.jsonl")) if session_id else False

    def git_state(self, cwd: str) -> dict:
        """{dirty, ahead} for a worktree under .claude/worktrees (cached 60 s); {} for anything else."""
        if "/.claude/worktrees/" not in cwd or not os.path.isdir(cwd):
            return {}
        hit = self._git_cache.get(cwd)
        if hit and time.time() - hit[0] < 60:
            return hit[1]

        def git(*args: str) -> str:
            r = subprocess.run(["git", "--no-optional-locks", "-C", cwd, *args], capture_output=True, text=True,
                               timeout=10)
            return r.stdout.strip() if r.returncode == 0 else ""
        try:
            dirty = len(git("status", "--porcelain").splitlines())
            ahead = int(git("rev-list", "--count", "origin/main..HEAD") or 0)
        except Exception:  # noqa: BLE001  unknown git state → ask the user rather than call it clean
            dirty, ahead = 1, 0
        st = {"dirty": dirty, "ahead": ahead}
        self._git_cache[cwd] = (time.time(), st)
        return st

    # --- dispatch ------------------------------------------------------------------------------------------------
    def _cwd(self, folder: str | None) -> Path:
        if not folder:
            return self.home_cwd
        p = _project_dir(folder) or Path(os.path.expanduser(folder)).resolve()
        if p == self.home_cwd.resolve():  # the default folder, read back from the confirmation she was shown
            return self.home_cwd
        if not (p == HOME or HOME in p.parents) or not p.is_dir():
            raise ValueError(f"資料夾不存在或不在使用者家目錄裡：{folder}")
        return p

    def _no_such(self, ref: str | None) -> dict:
        return {"ok": False, "error": f"小妹派的工人裡找不到確定是「{ref}」的；把 my_workers 的名字唸給使用者問是哪一個，"
                                      "不要自己猜", "my_workers": self.recent_names()}

    def plan(self, name: str | None, folder: str | None, worker: str | None, resume: str | None) -> dict:
        """What a dispatch with these arguments will really use, for the confirmation she reads back and for
        dispatch itself: {ok, worker, name ("" = dispatch names it after the task), cwd, resume (the name of the worker
        it continues, or ""), sid} or {ok: False, error}. Reads the last scan only; never runs the Orca CLI."""
        wk = WORKER_ALIASES.get(re.sub(r"[\s_]+", "", str(worker or "claude-api").lower()))
        if wk is None:
            return {"ok": False, "error": f"不支援的工人：{worker}（可用 claude-api、1017、qwen，或 claude（訂閱 Claude））"}
        try:
            cwd = self._cwd(folder)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        sid, prev_name = None, ""
        if resume:
            if wk != "claude-api":
                return {"ok": False, "error": "只有 Claude 工人（claude-api）能接著做"}
            pi = self.mine.get(self.resolve(resume) or "")  # .get: a scan may have dropped it since the match
            if not pi:
                return self._no_such(resume)
            if pi.get("worker") != "claude-api":
                return {"ok": False, "error": f"「{pi['name']}」不是 Claude 工人，只有 Claude 工人（claude-api）能接著做；"
                                              "1017、Qwen 的終端機還開著的話，可以用 relay 把話傳進去"}
            if not pi.get("final"):
                return {"ok": False, "error": f"「{pi['name']}」剛停掉，等幾秒再叫它接著做" if pi.get("state") == "stopped"
                        else f"「{pi['name']}」還在跑，等它做完再叫它接著做"}
            sid = pi.get("sid")
            if not sid:
                return {"ok": False, "error": f"查不到「{pi['name']}」的對話編號（它沒跑完就結束了），沒辦法接著做；請重新派一件"}
            if not folder and os.path.isdir(pi.get("cwd") or ""):
                cwd = Path(pi["cwd"])
            prev_name = pi["name"]
        base = clean_name(name or "")
        if RUN_ID_RE.fullmatch(base):  # would read as another worker's id
            base = f"n-{base}"
        return {"ok": True, "worker": wk, "name": base, "cwd": cwd, "resume": prev_name, "sid": sid}

    async def ensure_scanned(self) -> str | None:
        """The workers have been read at least once (the first call reads them, in a thread); the error text if not."""
        return None if self._scanned else await self._refresh()

    # --- run records ---------------------------------------------------------------------------------------------
    def _meta(self, rid: str) -> dict:
        try:
            return json.loads((self.runs / rid / "meta.json").read_text())
        except (OSError, ValueError):
            return {}

    def _save_meta(self, rid: str, **changes) -> None:
        """Update a run record (written atomically; changes of None remove the key)."""
        d = self.runs / rid
        m = self._meta(rid)
        for k, v in changes.items():
            if v is None:
                m.pop(k, None)
            else:
                m[k] = v
        tmp = d / "meta.json.tmp"
        try:
            tmp.write_text(json.dumps(m, ensure_ascii=False))
            tmp.replace(d / "meta.json")
        except OSError as e:
            self.log("worker_record_failed", id=rid, err=repr(e)[:200])

    def _exit_code(self, rid: str) -> int | None:
        try:
            return int((self.runs / rid / "exit").read_text().strip())
        except (OSError, ValueError):
            return None

    def _file(self, rid: str, name: str, tail: int = 64 * 1024) -> str:
        try:
            with (self.runs / rid / name).open("rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - tail))
                return f.read().decode(errors="replace")
        except OSError:
            return ""

    def _start(self, worker: str, cwd: str, prompt: str, name: str, kind: str, resume: str | None = None,
               extra: list[str] | None = None, **more) -> str:
        """Write a run record and open its Orca terminal (in a thread: it runs the Orca CLI) → the run id.
        Raises OrcaError / ValueError."""
        argv = ot.command(worker, prompt, resume, extra)
        ws = ot.workspace_for(cwd, str(self.home_cwd))
        if not ws:
            raise ot.OrcaError(f"Orca 裡沒有包含這個資料夾的工作區：{cwd}", "no_workspace")
        self.runs.mkdir(parents=True, exist_ok=True)
        while True:
            rid = "w" + secrets.token_hex(3)
            try:
                (self.runs / rid).mkdir()
                break
            except FileExistsError:
                continue
        d = self.runs / rid
        (d / "run.sh").write_text(ot.run_script(d, worker, cwd, argv))
        self._save_meta(rid, name=name, worker=worker, kind=kind, cwd=cwd, prompt=prompt, argv=argv,
                        counter=True, created=time.time(), workspace=ws, resumed=bool(resume), **more)
        try:
            t = ot.create(ws, f"小妹·{name}", f"exec zsh {shlex.quote(str(d / 'run.sh'))}")
        except ot.OrcaError:
            self._save_meta(rid, state="failed", final=True, ended=time.time(), result="沒開成")
            raise
        if not t.get("handle"):
            self._save_meta(rid, state="failed", final=True, ended=time.time(), result="沒開成")
            raise ot.OrcaError("Orca 沒有回終端機編號", "no_handle")
        self._save_meta(rid, handle=t["handle"], pane=ot.pane_key(t), incarnation=t.get("incarnationId") or "")
        return rid

    def _unique_name(self, base: str) -> str:
        """A name no open worker of this service has (the 工作欄 and 「停掉 X」 go by name)."""
        held = {i.get("name") for i in list(self.mine.values()) if not i.get("final")}
        if base not in held:
            return base
        for i in range(2, 100):  # 「說 hello 2」: still says what it does
            if (nm := f"{base[:28]} {i}") not in held:
                return nm
        return f"{base[:25]}-{secrets.token_hex(3)}"

    async def dispatch(self, task: str, name: str | None = None, folder: str | None = None,
                       model: str | None = None, effort: str | None = None,
                       worker: str | None = None, resume: str | None = None) -> dict:
        """Open one API worker in an Orca terminal for `task`. worker: claude-api (default) / 1017 / qwen. resume:
        the name or id of a finished claude-api worker → the new one continues that conversation (--resume)."""
        task = (task or "").strip()
        if not task:
            return {"ok": False, "error": "沒有任務內容"}
        err = await self._refresh() if resume else None  # continuing: the earlier worker's state as of now
        p = self.plan(name, folder, worker, resume)
        if not p["ok"]:
            return {**p, "error": f"{err}；{p['error']}"} if err and "my_workers" in p else p
        wk, cwd, sid = p["worker"], p["cwd"], p["sid"]
        m = e = ""
        if wk == "claude" and not (model or effort):  # the subscription Claude: his own default model unless named
            pass
        elif wk in ("claude-api", "claude"):  # model and effort are Claude's; 1017 and Qwen have one model each
            m = MODELS.get((model or self.model).lower())
            if m is None:
                return {"ok": False, "error": f"不支援的模型：{model}（可用 fable、opus、sonnet、haiku）"}
            e = (effort or self.effort).lower()
            if e not in EFFORTS:
                return {"ok": False, "error": f"不支援的 effort：{effort}（可用 low、medium、high）"}
        nm = self._unique_name(p["name"] or clean_name(task.splitlines()[0], DEFAULT_NAME_LEN)
                               or f"counter-{time.strftime('%H%M%S')}")
        prompt, kind = (task + TASK_SUFFIX)[:TASK_MAX], "task"
        # the trailing `--` ends claude-api-job's options: a task starting with "-" is never read as a flag
        extra = ["--model", m, "--effort", e, "--"] if wk == "claude-api" else None
        more = {}
        if wk == "claude":  # its own conversation id: the run record finds the transcript (replies, boxes) by it
            more["sid"] = str(uuid.uuid4())
            # --name: the Claude App sidebar shows the same name as the 工作欄 and the Orca tab (the auto-title hook
            # leaves a named session alone)
            extra = ["--session-id", more["sid"], "--name", f"{machine()}·小妹·{nm}"] + (
                ["--model", m, "--effort", e] if m else [])
        try:
            rid = await asyncio.to_thread(self._start, wk, str(cwd), prompt, nm, kind, resume=sid, extra=extra, **more)
        except (ot.OrcaError, ValueError, OSError) as ex:
            self.log("worker_dispatch_failed", name=nm, worker=wk, err=str(ex)[-300:])
            return {"ok": False, "error": f"Orca 沒開或開不出工人，派不出去：{str(ex)[-200:]}"}
        self.mine[rid] = {**self._info(rid, self._meta(rid)), "model": m, "effort": e, "state": "working",
                          "seen": "starting"}
        self.last_ref = rid
        self.log("worker_dispatched", id=rid, name=nm, kind=kind, cwd=str(cwd), worker=wk, model=m, effort=e,
                 resumed=bool(sid))
        ws = self._meta(rid).get("workspace") or ""
        away = not _inside(str(cwd), ws)
        note = (f"已開工，在 Orca 的終端機「小妹·{nm}」" + ("（接著上一段對話）" if sid else "")
                + ("，Claude App 側邊欄也看得到" if wk == "claude" else "")
                + (f"；Orca 裡沒有包含 {cwd} 的工作區，分頁開在預設工作區 {ws}，它照樣在 {cwd} 做事" if away else ""))
        return {"ok": True, "id": rid, "name": nm, "worker": wk, "folder": str(cwd), "model": m, "effort": e,
                "remote_control": wk == "claude", **({"sid": more["sid"]} if more else {}), "note": note}

    # --- what the run records and Orca say about the workers -----------------------------------------------------
    @staticmethod
    def _info(rid: str, meta: dict) -> dict:
        """What self.mine keeps of a run record."""
        info = {"name": meta.get("name") or rid, "task": _task_of(meta.get("prompt") or ""),
                "kind": meta.get("kind", "task"), "cwd": meta.get("cwd") or "", "at": meta.get("created") or 0,
                "worker": meta.get("worker") or "", "counter": bool(meta.get("counter", True)),
                "handle": meta.get("handle") or "", "pane": meta.get("pane") or "",
                "resumed": bool(meta.get("resumed"))}
        for k in ("stopped", "reassigned_to", "sid", "ended", "last_said", "limit_line"):
            if meta.get(k):
                info[k] = meta[k]
        if meta.get("from"):  # opened by a reassignment: survives a restart
            info["reassigned_from"] = meta["from"]
        if meta.get("base"):
            info["base_name"] = meta["base"]
        if meta.get("final"):
            info.update(final=True, state=meta.get("state") or "failed", result=meta.get("result") or "")
        return info

    def _load_runs(self) -> None:
        """Run records not in self.mine yet (after a restart, or opened by another instance): taken as they are."""
        try:
            dirs = [d for d in self.runs.iterdir() if d.is_dir() and RUN_ID_RE.fullmatch(d.name)]
        except OSError:
            return
        now = time.time()
        for d in dirs:
            if d.name in self.mine:
                continue
            try:
                age = now - d.stat().st_mtime
            except OSError:
                continue
            if age > RUN_KEEP_S:
                shutil.rmtree(d, ignore_errors=True)
                continue
            meta = self._meta(d.name)
            if not meta.get("handle") or (meta.get("final") and age > RUN_READ_S):
                continue
            self.mine[d.name] = {**self._info(d.name, meta), **({} if meta.get("final") else {"first": True})}

    def _scan(self) -> None:
        """Read the workers into self.mine (in a thread: it runs the Orca CLI). Raises RuntimeError when Orca cannot
        be read. Workers whose state changed to done / failed / blocked are queued for changes(); a worker first seen
        here (after a restart) is taken as it is, not announced."""
        with self._scan_lock:
            self._load_runs()
            open_ = [r for r, i in list(self.mine.items()) if not i.get("final")]
            try:  # also with no open worker: whether Orca can be read at all is part of the answer
                live = {t.get("handle"): t for t in ot.terminals()}
            except ot.OrcaError as e:
                raise RuntimeError(f"Orca 沒開或讀不到：{str(e)[-200:]}") from e
            panes: dict[str, dict] | None = None
            for rid in open_:
                info = self.mine.get(rid)
                if info is None:
                    continue
                t = live.get(info.get("handle"))
                if t is not None and info["worker"] != "claude-api" and panes is None:
                    try:
                        panes = ot.agents()
                    except ot.OrcaError:
                        panes = {}
                self._judge(rid, info, t, panes or {})
            self._scanned = True

    def _judge(self, rid: str, info: dict, t: dict | None, panes: dict[str, dict]) -> None:
        """One open worker's state now: from its exit file, whether its terminal is listed, and Orca's agent row."""
        first = info.pop("first", False)
        code = self._exit_code(rid)
        now = time.time()
        screen, cut, finished = None, False, False
        if code is not None or (t is None and (info.get("stopped") or now - info.get("at", 0) > START_GRACE_S)):
            finished = True
            # closed or killed before the program ended: only our own cancel is "stopped"; a terminal the user
            # closed, or a worker something else killed, did not finish → failed, and announced
            info["stopped"] = info.get("stopped") or bool(self._meta(rid).get("stopped"))
            cut = code is None and not info.get("stopped")
            state = "stopped" if info.get("stopped") else "done" if code == 0 else "failed"
            try:
                ended = (self.runs / rid / "exit").stat().st_mtime if code is not None else now
            except OSError:
                ended = now
            info["ended"] = info.get("ended") or ended
            info["sid"] = self._file(rid, "sid").strip() or info.get("sid")
            info["final"] = True
        elif t is None:
            state = info.get("state") or "working"  # just created: Orca may not list it yet
        else:
            row = panes.get(info.get("pane") or ot.pane_key(t)) or {}
            astate = row.get("state")
            if astate == "working":
                info["worked"] = True
            if info["worker"] == "claude-api" or astate in (None, "working"):
                state = "working"
            elif astate in ("blocked", "waiting"):
                state = "blocked"
            elif info.get("worked") or row.get("lastAssistantMessage") or now - info.get("at", 0) > TUI_DONE_S:
                state = "done"  # a TUI finished its turn and stays open
            else:
                state = "working"  # Orca calls a TUI that has not started its task "done" too
            if state == "done":
                if info.get("state") == "failed":  # it ended its turn on its provider's limit (below)
                    state = "failed"
                elif info.get("state") != "done" and not info.get("reassigned_to"):
                    # dsh-tui does not exit on a 402: read the screen once. Once passed on, its old error row
                    # (still on screen in a later turn) is not judged again.
                    screen = self._screen(rid)
                    info["limit_line"] = limit_line(screen, info["worker"])
                    state = "failed" if info["limit_line"] else "done"
            seen_as, info["astate"] = info.get("astate"), astate
            if info["worker"] == "qwen" and astate not in (None, "working") and (
                    astate != seen_as or state != info.get("state") or first):
                screen = self._screen(rid, 200) if screen is None else screen
                ask = TRUST_RE.search(screen)
                if ask:  # the trust question, not a question about the task
                    state, info["result"] = "blocked", TRUST_NOTE
                    above = screen[:ask.start()]
                    if "Stop hook error" in above:  # it had already answered when the hook was refused
                        said = above.split("Stop hook error")[0].strip()[-400:]
                        info["result"] += f"。它已經做完：{said}" if said else ""
        if state != info.get("state") or first:
            old = first and finished and now - info["ended"] > FINISHED_READ_S
            trust = state == "blocked" and (info.get("result") or "").startswith(TRUST_NOTE)
            if state in ("done", "failed", "blocked") and not trust and not old:
                said = self._said(info, state) if info["worker"] == "claude" else ""
                info["result"] = said or _result(self._screen(rid, 200) if screen is None else screen, info["worker"])
                if cut:
                    last = info["result"][-400:]
                    info["result"] = KILLED_NOTE + (f"。它結束前畫面上最後的字：{last}" if last else "")
            elif cut:
                info["result"] = KILLED_NOTE
            elif state == "working":
                info.pop("result", None)
        info["state"] = state
        if first:
            info["seen"] = state
        elif state != info.get("seen") and not info.get("stopped"):
            info["seen"] = state
            if info.get("counter") and state in ("done", "failed", "blocked"):
                more = self._reassign_if_limit(rid) if state == "failed" else {}
                with self._ev_lock:
                    self._events.append({**self._view(rid), **more})
        if finished:
            self._save_meta(rid, final=True, state=state, result=info.get("result") or "", ended=info["ended"],
                            sid=info.get("sid"), stopped=True if info.get("stopped") else None)

    def _reassign_if_limit(self, rid: str) -> dict:
        """A worker that failed on its provider's limit → the same task, word for word, in the same folder, to the
        next worker in FALLBACK (no question asked; each worker is passed on at most once). Returns what to add to
        its failed event ({} = nothing). A reassigned worker that is not passed on is reported as 「<worker> 也沒做成：…」."""
        info = self.mine[rid]
        if info.get("reassigned_to"):
            return {}
        wk, why = info.get("worker") or "", info.get("result") or ""
        line = info.get("limit_line") or limit_line(why, wk)
        nxt, also = FALLBACK.get(wk), "也" if info.get("reassigned_from") else ""
        head = f"{SAY.get(wk, wk)} {also}到上限了"

        def said(text: str) -> dict:
            info["result"] = f"{text}。原因：{(line or why)[:300]}"
            return {"result": info["result"]}
        if not line or not nxt:
            if not also:
                return {}
            if line:
                return said(f"{head}，不再改派")
            info["result"] = f"{SAY.get(wk, wk)} 也沒做成：{why[:400]}"
            return {"result": info["result"]}
        if info.get("resumed"):  # it went on with an earlier Claude conversation: the next worker has none of it
            return said(f"{head}；這件是接著之前的對話做的，{SAY[nxt]} 接不上，沒有改派")
        prompt = self._meta(rid).get("prompt") or ""
        if not prompt:
            return said(f"{head}，但拿不到任務原文，沒有改派")
        orig = info.get("base_name") or info["name"]
        nm = self._unique_name(f"{orig[:27]}-{nxt}")
        cwd = info.get("cwd") or str(self.home_cwd)
        try:
            new = self._start(nxt, cwd, prompt, nm, info.get("kind", "task"), **{"from": rid, "base": orig})
        except (ot.OrcaError, ValueError, OSError) as ex:
            self.log("worker_reassign_failed", id=rid, to=nxt, err=str(ex)[-300:])
            return said(f"{head}，改派 {SAY[nxt]} 也沒開成（{str(ex)[-150:]}）")
        self.mine[new] = {**self._info(new, self._meta(new)), "state": "working", "seen": "starting"}
        info["reassigned_to"] = new
        self._save_meta(rid, reassigned_to=new)
        self.log("worker_reassigned", id=rid, to=new, name=nm, worker=nxt, why=(line or why)[:200])
        return {**said(f"{head}，已改派 {SAY[nxt]}（新工人「{nm}」）"), "reassigned_to": new}

    def _said(self, info: dict, state: str) -> str:
        """A subscription Claude's last words, from its transcript: the box it waits at, else its last reply ("" when
        the transcript is not there or unreadable; the caller then falls back to its screen)."""
        sid = info.get("sid") or ""
        ask = self.pending_ask(sid) if state == "blocked" else {}
        if ask:
            return ask["text"]
        try:
            last = self.last_reply(sid)
        except RuntimeError:
            return ""
        return last[1][-600:] if last else ""

    def _screen(self, rid: str, lines: int = 60) -> str:
        """What the worker shows: claude-api's output file (its terminal closes when it ends), else the Orca screen."""
        info = self.mine.get(rid) or {}
        if info.get("worker") == "claude-api":
            out = self._file(rid, "out")
            if out:
                return "\n".join(out.splitlines()[-lines:])
        h = info.get("handle")
        if not h:
            return ""
        try:
            return ot.read(h, lines)
        except ot.OrcaError:
            return ""

    async def _refresh(self) -> str | None:
        """Read the workers now; the error text when Orca cannot be read (then the last reading stands)."""
        try:
            await asyncio.to_thread(self._scan)
        except RuntimeError as e:
            return str(e)
        return None

    def _scan_quiet(self) -> None:
        try:
            self._scan()
            self._scan_err = ""
        except Exception as e:  # noqa: BLE001  Orca closed: nothing to announce; said once in the log
            if repr(e) != self._scan_err:
                self._scan_err = repr(e)
                self.log("orca_scan_failed", error=repr(e)[:200])

    # --- status --------------------------------------------------------------------------------------------------
    def _view(self, addr: str) -> dict:
        info = self.mine.get(addr, {})
        state = info.get("state") or "unknown"
        v = {"id": addr, "name": info.get("name") or addr, "kind": info.get("kind", "task"),
             "worker": info.get("worker") or "", "state": state, "detail": "",
             "mine": bool(info.get("counter"))}  # dispatched by this service (every run record is)
        if state == "stopped":
            # stopped before finishing: its last line is not a result (「還沒好…做完會回報你」)
            v["last_said"] = (info.get("last_said") or "")[:600]
            v["note"] = "已停止，沒有做完；last_said 是它停之前畫面上最後的字，不會再回報"
        elif state in ("done", "failed", "blocked"):
            v["result"] = (info.get("result") or "")[:600]
        v["ended"] = info.get("ended") or info.get("at") or 0
        return v

    def _orca_items(self, with_ids: bool) -> tuple[list[dict], list[dict]]:
        """(open Orca workers as status rows, finished ones as worker views), oldest first."""
        live, finished = [], []
        for addr, info in sorted(list(self.mine.items()), key=lambda kv: kv[1].get("at", 0)):
            if info.get("final") or info.get("state") in ("stopped", "failed"):
                finished.append(self._view(addr))
                continue
            state = info.get("state") or "working"
            item = {"label": info["name"], "name": info["name"], "sidebar_title": info["name"],
                    "folder": (info.get("cwd") or "").replace(str(HOME), "~"), "mine": bool(info.get("counter")),
                    "url": "", "host": "orca", "worker": info.get("worker") or "", "typed_min": None,
                    "standby": False, "state": state, "detail": "",
                    "bucket": {"blocked": "waiting", "done": "done"}.get(state, "running"),
                    "cleanup": "keep", "why": "Orca 工人"}
            if with_ids:
                item["id"] = addr
            if state == "blocked":
                item["waiting_for"] = "等你回答"
                item["ask"] = {"kind": "question", "text": (info.get("result") or "")[:600]}
            live.append(item)
        finished.sort(key=lambda v: v["ended"])
        return live, finished

    async def status(self, with_ids: bool = False) -> dict:
        """Everything running on this Mac (read-only): the API workers in Orca together with the user's
        subscription sessions (from claude-sessions). One side unreadable → the other is still reported, with a
        note saying which is missing. with_ids adds each row's id (GET /work needs it; check_status, which Gemini
        reads, does not get it)."""
        orca_err = await self._refresh()
        try:
            running, waiting, idle, done, n_live = await self._subscription(with_ids)
            sub_err = None
        except (RuntimeError, ValueError, OSError) as e:
            running, waiting, idle, done, n_live, sub_err = [], [], [], [], 0, str(e)
            self.log("subscription_sessions_failed", error=sub_err[:200])
        if orca_err and sub_err:
            return {"ok": False, "error": f"Orca 和訂閱版兩邊都讀不到。Orca：{orca_err}；訂閱版：{sub_err}"}
        notes, workers, finished = [], [], []
        if orca_err:
            notes.append(f"Orca 沒開或讀不到，這份只有訂閱版的對話，沒有 Orca 工人（{orca_err[:120]}）")
        else:
            workers, finished = self._orca_items(with_ids)
            for x in workers:
                {"running": running, "waiting": waiting, "done": done}[x["bucket"]].append(x)
        if sub_err:
            notes.append(f"訂閱版那邊讀不到，這份只有 Orca 工人（{sub_err[:120]}）")
        by = {g: [x["label"] for x in idle if x.get("guess") == g] for g in ("waiting_on_you", "looks_done", "unclear")}
        names = lambda xs: "、".join(x["label"] for x in xs) or "沒有"  # noqa: E731
        waits = "、".join(f"{x['label']}（{x['waiting_for']}" + (f"：{x['ask']['text'][:80]}" if x.get("ask") else "") + "）"
                          for x in waiting) or "沒有"
        words = {"done": "做完", "failed": "失敗", "stopped": "已停止"}
        ended = "、".join(f"{v['name']}（{words.get(v['state'], v['state'])}）" for v in reversed(finished[-5:]))  # newest first
        summary = ("".join(n + "。" for n in notes)
                   + f"在跑 {len(running)} 件：{names(running)}。卡住等使用者 {len(waiting)} 件：{waits}。"
                   f"背景做完 {len(done)} 件：{names(done)}。"
                   + (f"Orca 工人最近結束 {len(finished)} 件：{ended}。" if finished else "")
                   + f"開著沒在跑的對話 {len(idle)} 個，依最後一句話判斷："
                   f"看起來還在等使用者回覆或決定 {len(by['waiting_on_you'])} 個（最近的：{'、'.join(by['waiting_on_you'][:4]) or '沒有'}），"
                   f"看起來做完 {len(by['looks_done'])} 個（最近的：{'、'.join(by['looks_done'][:3]) or '沒有'}），"
                   f"看不出來 {len(by['unclear'])} 個。")
        sidebar = await asyncio.to_thread(self.sidebar_list.rows) if with_ids and self.sidebar_list else None
        return {"ok": True, "total_live": n_live + len(workers), "summary": summary, "notes": notes, **({"sidebar": sidebar} if with_ids else {}),
                "orca_ok": not orca_err, "subscription_ok": not sub_err,
                "running": running, "waiting_for_user": waiting, "background_done": done,
                "open_idle": idle, "my_finished_or_stopped": finished[-10:],
                "legend": "label=念給使用者聽的名字（訂閱版對話是 Claude App 側邊欄的標題，查不到才用專案·任務開頭；"
                          "Orca 工人是派工時取的名字）；host=orca 的是 Orca 終端機裡的工人（worker：claude／claude-api／1017／qwen；"
                          "mine=true 是你派的）或使用者自己在 Orca 開的 Claude（只有使用者點名才送話），其他是使用者訂閱版的 Claude 對話；"
                          "sidebar_title=側邊欄完整標題；in_sidebar=Claude App 側邊欄看得到（工作欄只列這些）；open_idle 依最近活動排序，idle_min=幾分鐘沒動；"
                          "running=正在跑；waiting_for_user=卡住等使用者（waiting_for 是在等什麼，ask.text 是卡住的指令或完整問題）；background_done=背景工作已做完；"
                          "open_idle=對話還開著但目前沒在跑（last_said 是它最後講的話，可判斷做完沒）；"
                          "my_finished_or_stopped=已結束、失敗或被停掉的 Orca 工人；notes 有字就先把它講給使用者聽"}

    def host_call(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        """One call to the session host's local HTTP API; {"ok": False, "error": …} when it is not running."""
        req = urllib.request.Request(self.host_url + path, method=method,
                                     data=json.dumps(body or {}).encode() if method == "POST" else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except (OSError, ValueError, http.client.HTTPException) as e:
            return {"ok": False, "error": f"對話主機沒回應：{str(e)[:120]}"}

    def orca_handles(self, pids: list) -> dict:
        """pid → the Orca terminal that session runs in (tests replace this). `ps` failed → what it said last time
        for those pids: an empty answer would read as "its tab closed" and hang up a live call."""
        found = ot.handles_of(pids)
        if found is None:
            return {p: self._pid_handle[p] for p in pids if p in self._pid_handle}
        self._pid_handle = found
        return found

    def _host_rows(self) -> dict:
        """pid → the host's row for each session it runs ({} when the host is not running)."""
        r = self.host_call("GET", "/list", timeout=3)  # on every status: a hung host must not hold her turn
        return {x["pid"]: x for x in r.get("sessions") or [] if x.get("pid")} if r.get("ok") else {}

    async def poll_connect(self, row: dict) -> dict:
        """總機回話監看：讀狀態、選擇框、最後一則回覆。session_host 讀主機；orca 見 _poll_orca。

        回 {"status", "box", "last_reply": (index, text)|None, "gone": bool, "gone_reason"}；
        讀不到紀錄時回 {"error": …}（總機只唸一次「讀不到」）。主機名單沒這個 id 或 detached/closed → gone。
        """
        if (row.get("host") or "") == "orca":
            return await asyncio.to_thread(self._poll_orca, row)
        if (row.get("host") or "") != "session_host":
            return {"status": "", "box": "", "last_reply": None, "gone": False}
        short = str(row.get("id") or "")
        listing = await asyncio.to_thread(self.host_call, "GET", "/list", timeout=3)
        if not listing.get("ok"):
            return {"error": str(listing.get("error") or "主機沒回應")}
        sessions = [x for x in listing.get("sessions") or [] if isinstance(x, dict)]
        sid = self._sid_of.get(short, "")
        mine = next((x for x in sessions if sid and str(x.get("id") or "") == sid), None)
        if mine is None and short:  # status 還沒跑過：主機的 id 是完整編號，短 id 是前綴
            mine = next((x for x in sessions if str(x.get("id") or "").startswith(short)), None)
        if mine is None:
            return {"gone": True, "gone_reason": "closed", "status": "closed", "box": "", "last_reply": None}
        sid = str(mine.get("id") or sid)
        if sid and short:
            self._sid_of[short] = sid
        status = str(mine.get("status") or "")
        if status.strip().lower() in ("detached", "closed"):
            return {"gone": True, "gone_reason": status, "status": status, "box": "", "last_reply": None}
        box = ""
        if mine.get("box") or status.strip().lower() == "waiting":
            # 主機的 box 是終端畫面最後幾行（夾輸入列、Tip、轉圈）：只拿來判斷「…」；題目從對話紀錄的
            # AskUserQuestion／計畫／權限讀。紀錄讀不到題目就給空字串，總機念「…」。
            status = "waiting"
            ask = await asyncio.to_thread(self.pending_ask, sid)
            box = str(ask.get("text") or "")
        try:
            last = await asyncio.to_thread(self.last_reply, sid)
        except Exception as e:  # noqa: 讀不到紀錄 → 總機唸一次提示
            return {"error": f"讀不到對話紀錄：{e}", "status": status, "box": box, "last_reply": None}
        return {"status": status, "box": box, "last_reply": last, "gone": False}

    def _poll_orca(self, row: dict) -> dict:
        """Orca 列的監看：分頁不在名單 → gone；agent state waiting／blocked 算選擇框，題目讀對話紀錄的 pending_ask；
        Claude 讀對話紀錄的最後一則回覆，沒有紀錄的 API 工人用 Orca 的 lastAssistantMessage（位置是 updatedAt）。"""
        short = str(row.get("id") or "")
        pane = self._pane_of(short, row.get("name") or row.get("label") or short)
        if not pane.get("handle"):
            return {"gone": True, "gone_reason": "closed", "status": "closed", "box": "", "last_reply": None}
        try:
            t, a = self._pane_row(pane)
        except ot.OrcaError as e:
            return {"error": f"Orca 讀不到：{e}"}
        if t is None:
            return {"gone": True, "gone_reason": "closed", "status": "closed", "box": "", "last_reply": None}
        status = str(a.get("state") or "")
        box = ""
        if status in BOX_STATES:
            status, box = "waiting", self._ask_text(pane)
        sid = pane.get("sid") or ""
        if not sid:  # updatedAt also moves on a mere state change: the index moves only when the message does
            msg = str(a.get("lastAssistantMessage") or "")
            seen = self._orca_said.get(pane["handle"])
            if msg and (seen is None or seen[1] != msg):
                seen = self._orca_said[pane["handle"]] = (int(a.get("updatedAt") or 0), msg)
            return {"status": status, "box": box, "gone": False, "last_reply": seen if msg else None}
        try:
            last = self.last_reply(sid)
        except Exception as e:  # noqa: BLE001  讀不到紀錄 → 總機唸一次提示
            return {"error": f"讀不到對話紀錄：{e}", "status": status, "box": box, "last_reply": None}
        return {"status": status, "box": box, "last_reply": last, "gone": False}

    async def _subscription(self, with_ids: bool) -> tuple[list, list, list, list, int]:
        """The user's subscription sessions, classified: (running, waiting, idle, done, how many). Raises when
        claude-sessions cannot be read."""
        live = await self.agents()
        try:
            titles = await asyncio.to_thread(self.sidebar.refresh)
        except Exception as e:  # noqa: BLE001  no titles → local names, never a failed status
            self.log("sidebar_titles_failed", error=repr(e)[:200])
            titles = {}
        running, waiting, idle, done = [], [], [], []
        live_ids, everyone = set(), []
        hosted = await asyncio.to_thread(self._host_rows)
        in_orca = await asyncio.to_thread(self.orca_handles, [a.get("pid") for a in live if a.get("pid")])
        ours = {i.get("handle") for i in self.mine.values() if i.get("handle")}
        our_sids = {i.get("sid") for i in self.mine.values() if i.get("sid")}
        # `claude agents` can list one session twice (a job record without pid and the live process): keep the live one
        for a in sorted(live, key=lambda a: a.get("pid") is None):
            sid = a.get("sessionId", "")
            short = a.get("id") or sid[:8]
            if short in live_ids:
                continue
            live_ids.add(short)
            handle = in_orca.get(a.get("pid")) or ""
            if (handle and handle in ours) or sid in our_sids:  # her own Claude: listed once, as her worker (_orca_items)
                continue
            name = (a.get("name") or "")[:60]
            folder = (a.get("cwd") or "").replace(str(HOME), "~")
            rec = self.session_record(a.get("pid")) if a.get("pid") else {}
            bridge = rec.get("bridgeSessionId") or (self.job(short).get("bridgeSessionId")
                                                     if a.get("kind") == "background" else "") or ""
            bridge = re.sub(r"^(cse_|session_)", "", bridge)
            m = RC_IN_CWD.search(a.get("cwd") or "")
            # The live link's title first: after a reboot re-attach the folder still names the old cloud session,
            # whose title the sidebar no longer shows (bridge-cse_…00B1 read 「…」, ).
            sidebar = titles.get(bridge or (m.group(1) if m else ""))
            title = None if sidebar and sidebar.startswith("<") else sidebar  # one made from a system message says nothing
            host = "session_host" if a.get("pid") in hosted else "orca" if handle else host_of(rec, a.get("kind"))
            # label: what she says. The sidebar title when known (the name the user sees in the Claude App);
            # otherwise the session's own name, shortened (its sidebar shows that same name).
            item = {"label": title[:40] if title else speakable(name, folder), "name": name, "folder": folder,
                    "sidebar_title": sidebar or name, "mine": False,
                    # In the Claude App sidebar: linked to claude.ai (Remote Control / background) or the App's own
                    # session. Without a link (re-attached in tmux after a reboot, a plain terminal) it is not there.
                    "in_sidebar": bool(bridge) or host == "desktop",
                    "url": f"https://claude.ai/code/session_{bridge}" if bridge else "",  # not the folder id: that link is "not found" once re-attached
                    "host": host, "typed_min": self.last_typed_min(sid),
                    "standby": a.get("kind") != "background" and not self.has_transcript(sid),
                    "_cwd": a.get("cwd") or "", "_short": short,
                    "_sid": sid, "_box": (hosted.get(a.get("pid")) or {}).get("box") or "", "_handle": handle}
            if with_ids:
                item["id"] = short
            if a.get("kind") == "background":
                j = self.job(short)
                st = j.get("state") or a.get("state") or a.get("status")
                item["detail"] = (j.get("detail") or "")[:120]
                bucket = {"working": running, "blocked": waiting, "done": done}.get(st)
                if bucket is None:
                    bucket = running if a.get("status") == "busy" else idle
                if self.job_box(short):  # at a choice box `state` still says working
                    bucket = waiting
                item["state"] = st
            else:
                upd = rec.get("statusUpdatedAt") or rec.get("updatedAt")
                if upd:
                    item["idle_min"] = max(0, round((time.time() * 1000 - float(upd)) / 60000))
                bucket = {"busy": running, "waiting": waiting}.get(a.get("status"), idle)
                if bucket is idle:
                    item["last_said"] = self.transcript_tail(sid)
                    item["guess"] = guess(item["last_said"])
            ask = (self.pending_ask(sid) or box_ask(self.job_box(short))) if bucket is waiting else {}
            if bucket is waiting and not ask and a.get("waitingFor") == "permission prompt":
                # A permission prompt always has a tool call with no result in the transcript; without one the status
                # is stale (demo-autoclose, : "permission prompt" from 22:22, the session ended at 22:41
                # and the record was never updated) → it is an open session that is not running.
                bucket = idle
                item["last_said"] = self.transcript_tail(sid)
                item["guess"] = guess(item["last_said"])
            if bucket is waiting:
                item["waiting_for"] = WAITING_FOR.get(ask.get("kind") or "", "") or (
                    "等你核准權限" if a.get("waitingFor") == "permission prompt" else a.get("waitingFor") or "等你回答")
                if ask:
                    item["ask"] = ask
            item["bucket"] = {id(running): "running", id(waiting): "waiting", id(done): "done"}.get(id(bucket), "idle")
            bucket.append(item)
            everyone.append(item)
        await asyncio.to_thread(self._mark_cleanup, everyone)
        # most recently typed first (idle_min is reset when a session is re-attached after a reboot)
        idle.sort(key=lambda x: (x["typed_min"] is None, x["typed_min"] or 0, x.get("idle_min", 10 ** 9)))
        return running, waiting, idle, done, len(live_ids)

    def _mark_cleanup(self, items: list[dict]) -> None:
        """Adds twin, git, cleanup, why to every live session (git runs here, off the event loop)."""
        by_folder: dict[str, list[dict]] = {}
        for x in items:
            if RC_IN_CWD.search(x["_cwd"]):
                by_folder.setdefault(x["_cwd"], []).append(x)
        for xs in by_folder.values():
            for x in xs if len(xs) > 1 else ():
                x["twin"] = "、".join(o["_short"] for o in xs if o is not x)
        sids, boxes, handles = {}, {}, {}
        for x in items:
            sids[x["_short"]] = x["_sid"]  # read_session finds the transcript by the short id the 工作欄 shows
            boxes[x["_short"]] = x.get("_box", "")
            if x.get("_handle"):
                handles[x["_short"]] = x["_handle"]
            if x["bucket"] == "idle":
                x["git"] = self.git_state(x["_cwd"])
            x["cleanup"], x["why"] = classify(x)
            for k in ("_cwd", "_short", "git", "_sid", "_box", "_handle"):
                x.pop(k, None)
        self._sid_of = sids
        self._box_of = boxes
        self._handle_of = handles
    def match(self, ref: str | None, strict: bool) -> str | None:
        """'那件' → a worker this service dispatched, or None (then the caller lists the candidates).
        No ref: the one last talked about (else the newest). With a ref, in order: the id; the exact name; a unique
        name containing the ref (ref ≥ 3 characters). strict (stopping a worker) stops there. Otherwise (asking for
        progress) also a unique task containing the ref, then misheard spoken names: the unique best word overlap
        covering at least half of the words ("boy-say-hello" → boys-hello), never a lone shared word
        ("demo-counter-b" is not voice-check)."""
        ref = (ref or "").strip().lower()
        mine = dict(self.mine)  # a background scan may add to self.mine meanwhile
        if not ref:
            if self.last_ref in mine:
                return self.last_ref
            return max(mine, key=lambda s: mine[s].get("at", 0)) if mine else None
        if ref in mine:
            return ref
        names = {s: (i.get("name") or "").lower() for s, i in mine.items()}

        def one(found: list[str]) -> str | None:
            """The only one; several of one name (a finished worker and a newer one) → the newest."""
            if len({names[s] for s in found}) == 1:
                return max(found, key=lambda s: mine[s].get("at", 0))
            return None
        exact = one([s for s, n in names.items() if n == ref])
        if exact:
            return exact
        if len(ref) < 3:
            return None
        sub = [s for s, n in names.items() if ref in n]
        if one(sub):
            return one(sub)
        if strict or sub:
            return None
        task = [s for s, i in mine.items() if ref in (i.get("task") or "").lower()]
        if len(task) == 1:
            return task[0]
        words = set(re.findall(r"[a-z0-9]+|[一-鿿]", ref))
        if not words:
            return None

        def score(s):
            ws = set(re.findall(r"[a-z0-9]+|[一-鿿]", names[s]))
            return sum(1 for a in words if any(a.startswith(b) or b.startswith(a) for b in ws if len(b) > 1 or a == b))
        scores = {s: score(s) for s in mine}
        top = max(scores.values(), default=0)
        best = [s for s, v in scores.items() if v == top]
        if len(best) == 1 and top >= 2 and top * 2 >= len(words):
            return best[0]
        return None

    def resolve(self, ref: str | None) -> str | None:
        """Loose match (progress questions)."""
        return self.match(ref, strict=False)

    def recent_names(self, n: int = 8) -> list[str]:
        latest = sorted(list(self.mine.values()), key=lambda i: i.get("at", 0), reverse=True)[:n]
        return [f"{i['name']}（{i.get('state')}）" for i in latest]

    async def progress(self, ref: str | None = None) -> dict:
        """Where one worker is: its state and, while it is open, what is on its screen now."""
        err = await self._refresh()
        addr = self.resolve(ref)
        info = self.mine.get(addr or "")  # .get: a scan may have dropped it since the match
        if not info:
            miss = self._no_such(ref)
            return {**miss, "error": err or miss["error"] + "；其他對話請用 check_status"}
        self.last_ref = addr
        v = {"ok": True, **self._view(addr)}
        if not info.get("final") and not err:
            screen = (await asyncio.to_thread(self._screen, addr, 40)).strip()
            v["screen"] = screen[-1500:]  # the worker's terminal right now
            v["detail"] = next((x.strip() for x in reversed(screen.splitlines()) if x.strip()), "")[:200]
        if err:
            v["note"] = f"Orca 現在讀不到，這是上一次看到的狀態（{err[:100]}）"
        return v

    def messages(self, session_id: str, n: int = READ_N) -> list[dict]:
        """The last n user / Claude text messages of a session (tool calls, tool output and system lines skipped)."""
        out = []
        for line in self._tail_lines(session_id, 2 * 1024 * 1024):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") not in ("user", "assistant") or o.get("isMeta") or o.get("isSidechain"):
                continue
            c = (o.get("message") or {}).get("content")
            parts = [c] if isinstance(c, str) else [x.get("text", "") for x in c or []
                                                    if isinstance(x, dict) and x.get("type") == "text"]
            text = "\n".join(p for p in parts if p.strip()).strip()
            if not text or text.startswith(("<command-", "<local-command", "<system-reminder", "<task-notification")):
                continue
            if len(text) > READ_MAX:
                text = text[:READ_MAX // 2] + " …（中間略）… " + text[-READ_MAX // 2:]
            out.append({"who": "使用者" if o["type"] == "user" else "Claude", "text": text})
        return out[-n:]

    async def find_session(self, ref: str | None) -> tuple[dict | None, dict | None]:
        """(the one open session the user means, None) or (None, an answer for her: no match / which one?)."""
        st = await self.status(with_ids=True)
        if not st.get("ok"):
            return None, st
        items = [x for k in ("running", "waiting_for_user", "background_done", "open_idle") for x in st.get(k) or []]
        hits = match_sessions(items, ref)
        if len(hits) == 1:
            return hits[0], None
        names = [f"{x['label']}（{x['folder']}）" for x in (hits or items)][:10]
        return None, {"ok": False, "error": (f"有 {len(hits)} 個對話符合「{ref}」，問使用者是哪一個" if hits
                                             else f"開著的對話裡找不到「{ref}」"), "candidates": names,
                      "matches": len(hits)}

    async def read_session(self, ref: str | None) -> dict:
        """Read-only: the last few full messages of one open session, found by the name on the 工作欄 / sidebar,
        its folder or id (she only had its last 160 characters)."""
        x, miss = await self.find_session(ref)
        if miss:
            return miss
        sid = self._pane_of(x["id"], x["label"]).get("sid") if x.get("host") == "orca" else ""
        if x.get("host") == "orca" and not sid:  # an API worker has no Claude transcript here: what its Orca terminal shows
            screen = (await asyncio.to_thread(self._screen, x["id"], 80)).strip()
            if not screen:
                return {"ok": False, "label": x["label"],
                        "error": "這是 Orca 工人，沒有對話紀錄可讀，它的畫面現在也讀不到；做到哪請用 check_status 問"}
            return {"ok": True, "label": x["label"], "folder": x["folder"], "state": x["bucket"],
                    "messages": [{"who": "工人的畫面", "text": screen[-1500:]}],
                    "note": "這是 Orca 工人，沒有對話紀錄；messages 是它 Orca 終端機畫面上最後的字，照內容回答，沒讀到的不要猜"}
        msgs = self.messages(sid or self._sid_of.get(x["id"], ""))
        r = {"ok": True, "label": x["label"], "folder": x["folder"], "state": x["bucket"], "messages": msgs,
             "note": f"這是最後 {len(msgs)} 則對話（長訊息中間有略），更早的沒有讀；照內容回答，沒讀到的不要猜"}
        for k in ("waiting_for", "ask", "url"):
            if x.get(k):
                r[k] = x[k]
        return r

    async def send_direct(self, row: dict, text: str) -> dict:
        """總機接通後的原話直送：不改字（現在是唯一的送話路徑）。

        session_host 走主機 /send（選擇框開著時不送，回 ask 讓總機念）；orca 走 _send_orca。
        closed=True 代表主機說這個對話已經沒了（總機據此掛斷）。
        """
        if not text:
            return {"ok": False, "note": "沒有要送的內容"}
        host = row.get("host") or ""
        sendable = row.get("can_send")
        if sendable is None:
            sendable = host in ("session_host", "orca")
        if not sendable:
            return {"ok": False, "note": "這個只能念，不能送"}
        short = str(row.get("id") or "")
        name = row.get("name") or row.get("label") or short or "那個對話"
        if host == "orca":
            r = await asyncio.to_thread(self._send_orca, self._pane_of(short, name), text)
            return {**r, "closed": bool(CLOSED_NOTE_RE.search(str(r.get("note") or "")))}
        if host != "session_host":
            return {"ok": False, "label": name, "note": "這個對話不在主機或 Orca 終端機裡，不能原話直送"}
        sid = self._sid_of.get(short, "")
        if not sid:
            return {"ok": False, "label": name, "closed": True, "note": "主機沒有這個對話（已經關了）"}
        # 選擇框開著時，貼上的字會被當成選項框的按鍵：不送，回題目讓總機念（本張不做 choose）
        ask = await asyncio.to_thread(self.pending_ask, sid)
        box = self._box_of.get(short, "") or (ask or {}).get("text", "")
        if box:
            return {"ok": False, "label": name, "ask": {"kind": "box", "text": box[-600:]},
                    "note": "它跳出選擇框在等，只能回選項編號"}
        r = await asyncio.to_thread(self.host_call, "POST", "/send", {"id": sid, "text": text})
        if not r.get("ok"):
            err = str(r.get("error") or "")
            return {"ok": False, "label": name, "note": f"沒送進去：{err[:200]}",
                    "closed": bool(CLOSED_NOTE_RE.search(err)),
                    **({"box": r["box"]} if r.get("box") else {})}
        self.log("session_replied", id=short, host="session_host", choice=False, chars=len(text), delivered=True)
        return {"ok": True, "label": name, "note": f"已經送進「{name}」"}

    async def choose_direct(self, row: dict, n: int) -> dict:
        """總機選擇框收數字：主機 /choose，回 {"ok", "closed"}。

        closed=False 代表按了選項但框還開著（主機沒看到它關）；總機會照實回報。
        """
        name = row.get("name") or row.get("label") or str(row.get("id") or "") or "那個對話"
        if (row.get("host") or "") not in ("session_host", "orca"):
            return {"ok": False, "closed": False, "note": "這個對話不在主機或 Orca 裡，不能選"}
        if not isinstance(n, int) or not 1 <= n <= 9:
            return {"ok": False, "closed": False, "note": "選項要是一個數字（1–9）"}
        if row.get("host") == "orca":
            return await asyncio.to_thread(self._choose_orca, self._pane_of(str(row.get("id") or ""), name), n)
        short = str(row.get("id") or "")
        sid = self._sid_of.get(short, "")
        if not sid:
            return {"ok": False, "closed": True, "label": name, "note": "主機沒有這個對話（已經關了）"}
        r = await asyncio.to_thread(self.host_call, "POST", "/choose", {"id": sid, "option": str(n)})
        if not r.get("ok"):
            err = str(r.get("error") or "")
            return {"ok": False, "closed": bool(CLOSED_NOTE_RE.search(err)), "label": name,
                    "note": f"沒選到：{err[:200]}"}
        closed = bool(r.get("closed", True))
        self.log("session_chose", id=short, host="session_host", option=str(n), closed=closed)
        return {"ok": True, "closed": closed, "label": name,
                "note": f"選了第 {n} 個" if closed else f"按了第 {n} 個，選擇框還開著"}

    def _choose_orca(self, pane: dict, n: int) -> dict:
        """Press option n in an Orca tab at a choice box: only the digit, no Enter (orca_term.send). closed: the agent
        left waiting／blocked within WAIT_SUBMIT_S."""
        name = pane.get("where") or pane.get("handle") or "那個對話"
        try:
            t, a = self._pane_row(pane)
        except ot.OrcaError as e:
            return {"ok": False, "closed": False, "label": name, "note": f"Orca 讀不到：{e}"}
        if t is None:
            return {"ok": False, "closed": True, "label": name, "note": "那個終端機已經關了"}
        if a.get("state") not in BOX_STATES:
            return {"ok": False, "closed": True, "label": name, "note": "它現在沒有選擇框在等，沒按"}
        try:
            ot.send(pane["handle"], str(n), enter=False)
        except ot.OrcaError as e:
            return {"ok": False, "closed": False, "label": name, "note": f"沒選到：{str(e)[:200]}"}
        end, closed = time.time() + WAIT_SUBMIT_S, False
        while not closed:
            try:
                closed = self._pane_row(pane)[1].get("state") not in BOX_STATES
            except ot.OrcaError:
                pass
            if closed or time.time() >= end:
                break
            time.sleep(0.3)
        self.log("session_chose", id=pane["handle"], host="orca", option=str(n), closed=closed)
        return {"ok": True, "closed": closed, "label": name,
                "note": f"選了第 {n} 個" if closed else f"按了第 {n} 個，選擇框還開著"}

    # --- Orca: API workers, and the user's own Orca terminals when he names one (「能」). Only a terminal
    # running an agent Orca recognises right now (show reports an agentIdentity only for those): never a shell, REPL,
    # vim or ssh (the text would run there), never a Claude (the subscription claude is not typed into).
    def _worker_pane(self, rid: str, label: str) -> dict:
        """One of her own workers, as a terminal to type into."""
        info = self.mine.get(rid) or {}
        return {"handle": info.get("handle") or "", "where": label or info.get("name") or rid, "mine": True,
                "sid": info.get("sid") or "" if info.get("worker") == "claude" else ""}

    def _pane_of(self, rid: str, label: str) -> dict:
        """An Orca row of the directory as a terminal: her own worker (run id), else the user's own Claude in an Orca
        tab (short id from the last status; reached only when he names it)."""
        if rid in self.mine:
            return self._worker_pane(rid, label)
        return {"handle": self._handle_of.get(rid, ""), "where": label or rid, "sid": self._sid_of.get(rid, "")}

    def _pane_row(self, pane: dict) -> tuple[dict | None, dict]:
        """(the terminal as Orca lists it or None when it is gone, its agent row). OrcaError when either list fails:
        an unread agent row must not read as "the box closed"."""
        t = next((x for x in ot.terminals() if x.get("handle") == pane.get("handle")), None)
        if t is None:
            return None, {}
        return t, ot.agents().get(ot.pane_key(t)) or {}

    def _ask_text(self, pane: dict) -> str:
        sid = pane.get("sid") or ""
        return str((self.pending_ask(sid) or {}).get("text") or "") if sid else ""

    def _turn_started(self, pane: dict, receipt: dict, t0: float) -> bool | str:
        """Did the prompt just sent start a turn? Orca's receipt says so when it can watch that agent; a Claude started
        by `terminal create` it cannot (observation "unsupported"), so then its agent row must turn working or move
        on (updatedAt) within WAIT_SUBMIT_S. "box": Orca saw a permission prompt instead."""
        if "turn_started" in (receipt.get("stages") or []):
            return True
        if receipt.get("observation") == "permission":
            return "box"
        if receipt.get("observation") == "supported":  # Orca watched the whole wait and no turn started:
            # timeout returns the queued receipt and the prompt still runs after the current turn (`send --help`), so a
            # busy agent has it queued; only an idle agent that ignored it is "沒回應" (said that way, he would say it again)
            if any("queue" in str(x) for x in receipt.get("stages") or []):
                return "queued"
            try:
                return "queued" if self._pane_row(pane)[1].get("state") == "working" else False
            except ot.OrcaError:
                return False
        end = time.time() + WAIT_SUBMIT_S
        while True:
            try:
                _, row = self._pane_row(pane)
            except ot.OrcaError:
                row = {}
            if row.get("state") == "working" or float(row.get("updatedAt") or 0) / 1000 >= t0:
                return True
            if time.time() >= end:
                return False
            time.sleep(0.3)

    def _send_orca(self, pane: dict, text: str) -> dict:
        h, label = pane.get("handle", ""), pane.get("where") or pane.get("handle", "")
        try:
            t = ot.show(h) if h else {}
        except ot.OrcaError as e:
            t = {} if e.code == "terminal_handle_stale" else None
            if t is None:
                return {"ok": False, "label": label, "note": orca_why(e, "Orca 終端機讀不到")}
        if not t.get("connected"):
            return {"ok": False, "label": label, "note": "那個終端機已經關了"}
        who = str(t.get("agentIdentity") or "").lower()
        if not pane.get("mine"):  # her own workers are known; the user's terminal must be running an agent now
            if not who:
                return {"ok": False, "label": label,
                        "note": "那個 Orca 終端機不是 AI 工人（一般命令列或其他程式），打字會被當指令執行，小妹不打"}
        try:
            row = ot.agents().get(ot.pane_key(t)) or {}
        except ot.OrcaError as e:  # unread is not "no box": text into a box would press its options
            return {"ok": False, "label": label, "note": orca_why(e, "讀不到它現在有沒有選擇框，沒送")}
        # a choice box is open: only its number may go in. Claude's AskUserQuestion shows as `waiting`, a permission box as `blocked`
        blocked = row.get("state") in BOX_STATES
        if blocked and not re.fullmatch(r"[1-9]", text):
            return {"ok": False, "label": label, "ask": {"kind": "box", "text": self._ask_text(pane)[-600:]},
                    "note": "它跳出選擇框在等，只能回選項編號；念選項給使用者聽，讓他選一個"}
        t0 = time.time()
        try:
            receipt = ot.send(h, text, enter=not blocked, wait=0 if blocked else WAIT_SUBMIT_S)
            sent, why = True, ""
        except ot.OrcaError as e:
            receipt, sent, why = {}, False, orca_why(e)
        started = sent and (blocked or self._turn_started(pane, receipt, t0))
        self.log("session_replied", id=h, host="orca", choice=blocked, chars=len(text), typed=sent,
                 delivered=started is True, queued=started == "queued")
        if not sent:
            return {"ok": False, "label": label, "note": why if why == ORCA_DOWN else f"打不進去：{why[:200]}"}
        if started == "box":
            return {"ok": False, "label": label, "ask": {"kind": "box", "text": self._ask_text(pane)[-600:]},
                    "note": "字打進去了，但它跳出權限框在等；念選項給使用者聽，讓他選一個"}
        if not started:
            return {"ok": False, "label": label, "note": f"送不進「{label}」：沒回應"}
        if started == "queued":
            return {"ok": True, "label": label, "queued": True,
                    "note": f"「{label}」正在忙，這句排在後面，做完手上的會接著處理"}
        return {"ok": True, "label": label,
                "note": f"已經替使用者在 Orca「{label}」" + (f"選了第 {text} 個選項" if blocked else "送出") + "；它會接著做"}

    def find_to_stop(self, ref: str | None) -> tuple[str | None, dict | None]:
        """Strict match for stopping: (id, None) or (None, an ok:false answer listing the candidates). Reads the
        last scan only and never runs the Orca CLI (it is called on the event loop): the caller awaits
        ensure_scanned() first."""
        addr = self.match(ref, strict=True)
        if addr and addr in self.mine:
            return addr, None
        # 「停掉 1017」: the worker kind, when exactly one of hers of that kind is still open (refused, she went silent)
        kind = WORKER_ALIASES.get(re.sub(r"[\s_]+", "", str(ref or "").lower()))
        open_ = [r for r, i in list(self.mine.items()) if kind and i.get("worker") == kind and i.get("handle")
                 and not i.get("final") and i.get("state") not in ("stopped", "failed")]
        if len(open_) == 1:
            return open_[0], None
        return None, {"ok": False, "error": f"小妹派的工人裡找不到確定是「{ref}」的；先把 my_workers 的名字唸給使用者，"
                                            "問他要停哪一個，再用完整的名字呼叫（使用者自己開的終端機和訂閱版對話不能停）",
                      "my_workers": self.recent_names()}

    def _stop(self, rid: str) -> tuple[bool, str, str, str]:
        """Ctrl-C first (run.sh ends with the worker, and the terminal with it: probed ), then close the
        terminal if it is still open (a TUI may only end its turn on Ctrl-C). → (ended, how, last error, screen)."""
        h = (self.mine.get(rid) or {}).get("handle") or ""

        def gone() -> bool:
            end = time.time() + STOP_WAIT_S
            while True:
                if self._exit_code(rid) is not None:
                    return True
                try:
                    if h not in {t.get("handle") for t in ot.terminals()}:
                        return True
                except ot.OrcaError:
                    pass
                if time.time() >= end:
                    return False
                time.sleep(0.3)
        screen = self._screen(rid, 40)
        # in the run record, so after a restart of this service it still reads as stopped by us, not failed
        self._save_meta(rid, stopped=True)
        how, said = "interrupt", ""
        try:
            ot.interrupt(h)
        except ot.OrcaError as e:
            said = str(e)
        ended = gone()
        if not ended:
            how = "close"
            try:
                ot.close(h)
            except ot.OrcaError as e:
                said = str(e)
            ended = gone()
        if not ended:
            self._save_meta(rid, stopped=None)
        return ended, how, said.strip()[-200:], screen

    async def cancel(self, ref: str | None = None) -> dict:
        err = await self._refresh()
        addr, miss = self.find_to_stop(ref)
        if miss:
            return {**miss, "error": f"{err}；{miss['error']}"} if err else miss
        info = self.mine.get(addr)  # .get: a scan may have dropped it since the match
        if not info:
            return self._no_such(ref)
        self.last_ref = addr
        if info.get("final") or info.get("state") in ("stopped", "failed"):
            return {"ok": False, "id": addr, "name": info["name"], "error": f"「{info['name']}」已經結束了，不用停"}
        # only a terminal with a run record is hers: never the user's own terminals
        if not (self.runs / addr / "meta.json").is_file() or not info.get("handle"):
            why = f"「{info['name']}」不是小妹開的終端機，不能停"
            self.log("worker_stop_refused", id=addr, why=why)
            return {"ok": False, "id": addr, "name": info["name"], "error": why}
        info["stopped"] = True  # before the keys go out: a scan in between must not announce it as done
        ended, how, said, screen = await asyncio.to_thread(self._stop, addr)
        self.log("worker_stop", id=addr, how=how, ended=ended, out=said)
        if not ended:
            info.pop("stopped", None)
            return {"ok": False, "id": addr, "name": info["name"], "error": f"停不掉：{said or '它還開著'}"}
        info.update(state="stopped", seen="stopped", ended=time.time(), last_said=screen.strip()[-600:])
        return {"ok": True, "id": addr, "name": info["name"], "state": "stopped"}

    # --- change watch (finished / blocked) -----------------------------------------------------------------------
    def changes(self) -> list[dict]:
        """Workers of this service that finished, failed or got stuck since the last call; each once per new state.
        Called from the event loop every few seconds, so it never waits on the Orca CLI: it hands over what the last
        scan found and starts the next scan in a thread."""
        t = self._scan_thread
        if t is None or not t.is_alive():
            self._scan_thread = threading.Thread(target=self._scan_quiet, daemon=True, name="orca-scan")
            self._scan_thread.start()
        with self._ev_lock:
            events, self._events = self._events, []
        return events
