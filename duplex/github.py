"""Read-only GitHub block of the App's 工作欄 (GET /work), through 主機's logged-in `gh`. Her check_github tool is gone
Only the work panel reads GitHub now.

Only read-only subcommands: `search prs/issues`, `pr list`.
Arguments go to subprocess as a list (no shell); a repo is checked with REPO_RE first. Every call has a timeout and the
whole lookup returns within TOTAL_S. A part that fails is listed in `unavailable`, never filled in; when every part
fails the result is {"ok": False, "error": …}. The token is never read or printed here (gh keeps it in the keyring).
`DUPLEX_GH` points to another executable (tests use tests/fake_gh.py).
"""
import asyncio
import json
import os
import re
import time

REPO_RE = re.compile(r"^(?:([A-Za-z0-9][A-Za-z0-9-]{0,38})/)?(?!\.{1,2}$)([A-Za-z0-9_.][A-Za-z0-9._-]{0,99})$")
CALL_S = 15.0  # one gh call
TOTAL_S = 20.0  # the whole lookup
TITLE_MAX = 60
LIST_MAX = 15


def _short(s, n: int = TITLE_MAX) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n] + "…"


def checks_summary(rollup) -> str:
    """statusCheckRollup (CheckRun / StatusContext entries) → '全部通過' / '失敗 1、進行中 2' / '沒有檢查'."""
    if not rollup:
        return "沒有檢查"
    fail = ok = pending = 0
    for c in rollup:
        concl = (c.get("conclusion") or c.get("state") or "").upper()
        status = (c.get("status") or "").upper()
        if concl in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"):
            fail += 1
        elif concl in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            ok += 1
        elif status in ("COMPLETED",) and not concl:
            ok += 1
        else:
            pending += 1
    if not fail and not pending:
        return "全部通過"
    return "、".join(p for p in (f"失敗 {fail}" if fail else "", f"進行中 {pending}" if pending else "",
                                 f"通過 {ok}" if ok else "") if p)


def checks_state(rollup) -> str:
    """statusCheckRollup → 'pass' / 'fail' / 'pending' / 'none' (the App's 工作欄: fail = red hand)."""
    if not rollup:
        return "none"
    text = checks_summary(rollup)
    return "pass" if text == "全部通過" else "fail" if "失敗" in text else "pending"


WORK_TTL_S = 300  # GET /work: the GitHub part is refreshed at most every 5 minutes
WORK_FAIL_TTL_S = 30  # …but a failed lookup is retried after 30 seconds
WORK_FIRST_WAIT_S = 2.0  # the very first /work waits this long for GitHub, then answers without it (null)


AUTO_ISSUE = re.compile(r"\[health\]")


class GitHub:
    def __init__(self, log, gh: str | None = None, call_s: float = CALL_S, total_s: float = TOTAL_S) -> None:
        self.log = log
        self.gh = gh or os.environ.get("DUPLEX_GH", "gh")
        self.call_s, self.total_s = call_s, total_s
        self._work: dict | None = None  # last /work GitHub block (with its time "t")
        self._work_task: asyncio.Task | None = None

    async def _run(self, *args: str):
        """One gh call → parsed JSON. Raises RuntimeError with a short reason on failure / timeout."""
        try:
            p = await asyncio.create_subprocess_exec(self.gh, *args, stdin=asyncio.subprocess.DEVNULL,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            raise RuntimeError(f"gh 無法執行：{e.strerror or e}") from None
        try:
            out, err = await asyncio.wait_for(p.communicate(), self.call_s)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            raise RuntimeError(f"gh 逾時（{self.call_s:.0f} 秒）") from None
        if p.returncode != 0:
            raise RuntimeError(f"gh 失敗：{_short(err.decode(errors='replace') or out.decode(errors='replace'), 160)}")
        try:
            return json.loads(out or b"null")
        except ValueError:
            raise RuntimeError("gh 回傳的不是 JSON") from None

    async def _parts(self, parts: dict) -> tuple[dict, list[str]]:
        names = list(parts)
        res = await asyncio.gather(*parts.values(), return_exceptions=True)
        got, missing = {}, []
        for n, v in zip(names, res):
            if isinstance(v, BaseException):
                missing.append(f"{n}：{v if isinstance(v, RuntimeError) else repr(v)[:120]}")
            else:
                got[n] = v
        return got, missing

    # --- GET /work (the App's 工作欄) ----------------------------------------------------------------------------
    async def work(self) -> dict | None:
        """The GitHub block of GET /work, cached WORK_TTL_S. Never waits for gh once there is a cached block: a stale
        block is answered at once and refreshed in the background. None = nothing fetched yet."""
        ttl = WORK_TTL_S if self._work and self._work.get("ok") else WORK_FAIL_TTL_S
        fresh = self._work and time.time() - self._work["t"] < ttl
        if not fresh and (self._work_task is None or self._work_task.done()):
            self._work_task = asyncio.create_task(self._refresh_work())
        if self._work is None and self._work_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._work_task), WORK_FIRST_WAIT_S)
            except asyncio.TimeoutError:
                pass
        return self._work

    async def _refresh_work(self) -> None:
        t0 = time.time()
        try:
            r = await asyncio.wait_for(self._work_block(), self.total_s)
        except asyncio.TimeoutError:
            r = {"ok": False, "error": f"GitHub 查詢超過 {self.total_s:.0f} 秒沒回來"}
        except Exception as e:  # noqa: BLE001  never kill the cache task; the App sees ok:false
            r = {"ok": False, "error": _short(repr(e), 160)}
        self.log("github_work", ok=r["ok"], ms=int((time.time() - t0) * 1000), error=r.get("error"))
        self._work = {"t": round(time.time(), 3), **r}

    # Issues a script opens by itself (a healthcheck script: "[health] …") stay out of the work panel; the
    # user : "那種東西應該不用列進來吧，不然我每天都會看到好幾次".
    async def _work_block(self) -> dict:
        """{"ok", "prs":[{repo, number, title, checks}], "issues":[{repo, number, title}]} — the same open PRs and
        issues the user is involved in; checks come from `pr list -R` once per repo with open PRs."""
        got, missing = await self._parts({
            "prs": self._run("search", "prs", "--involves=@me", "--state=open", "--limit", str(LIST_MAX),
                             "--json", "repository,title,number"),
            "issues": self._run("search", "issues", "--involves=@me", "--state=open", "--limit", str(LIST_MAX),
                                "--json", "repository,title,number"),
        })
        if "prs" not in got:  # no PR list = nothing to show (never made up)
            return {"ok": False, "error": "；".join(missing)}
        prs = [{"repo": (p.get("repository") or {}).get("nameWithOwner"), "number": p.get("number"),
                "title": _short(p.get("title")), "checks": "none"} for p in got["prs"][:LIST_MAX]]
        repos = sorted({p["repo"] for p in prs if p["repo"] and REPO_RE.match(p["repo"])})
        rolls, _ = await self._parts({r: self._run("pr", "list", "-R", r, "--state", "open", "--limit", "50",
                                                    "--json", "number,statusCheckRollup") for r in repos})
        for p in prs:
            for x in rolls.get(p["repo"]) or []:
                if x.get("number") == p["number"]:
                    p["checks"] = checks_state(x.get("statusCheckRollup"))
        r = {"ok": True, "prs": prs,
             "issues": [{"repo": (i.get("repository") or {}).get("nameWithOwner"), "number": i.get("number"),
                         "title": _short(i.get("title"))} for i in (got.get("issues") or [])[:LIST_MAX]
                        if not AUTO_ISSUE.match(i.get("title") or "")]}
        if missing:
            r["unavailable"] = missing
        return r
