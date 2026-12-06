"""The Claude App sidebar's list of conversations, read the way the App itself builds it (checked on 主機,
all 9 rows of a screenshot matched):
  * claude.ai cloud sessions that are not archived: GET {api}/v1/code/sessions?limit=100 (paged by next_cursor), the
    call Claude Code's own `--teleport` list makes, with the user's Claude Code login (user authorised using it,
    ). Covers Remote Control / background sessions of every machine, finished-but-not-archived included.
  * the Desktop App's own local sessions: ~/Library/Application Support/Claude/claude-code-sessions/*/*/local_*.json,
    not isArchived, not a side chat (spawnedFrom), not a scheduled task run (scheduledTaskId).
A cloud session that is the link of a Desktop local one is the same sidebar row: listed once, as the local one.
The login token is read from the keychain on each fetch, kept only in this call, and never logged or returned:
errors carry the exception type or the HTTP status only."""
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.anthropic.com"
KEYCHAIN_SERVICE = "Claude Code-credentials"
CLOUD_ID = re.compile(r"^(?:session|cse)_([A-Za-z0-9_-]+)$")
MAX_PAGES = 10  # Claude Code's own list stops at 10 pages of 100


def keychain_token() -> str:
    """The Claude Code OAuth access token (raises RuntimeError without saying anything about its value)."""
    out = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                         capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        raise RuntimeError("沒有 Claude Code 登入資料（鑰匙圈）")
    try:
        d = json.loads(out.stdout)["claudeAiOauth"]
        tok, exp = d["accessToken"], float(d.get("expiresAt") or 0) / 1000
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("Claude Code 登入資料格式看不懂") from None
    if exp and exp < time.time():
        raise RuntimeError("Claude Code 登入已過期（任一個 claude 對話會自動更新）")
    return tok


def http_get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token, "anthropic-version": "2023-06-01",
        "anthropic-beta": "ccr-byoc-2025-07-29", "User-Agent": "counter-worklist"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def bare(cloud_id: str) -> str:
    """'cse_01X0…' / 'session_01X0…' → '01X0…' (the two prefixes name the same session)."""
    m = CLOUD_ID.match(cloud_id or "")
    return m.group(1) if m else ""


def shown_title(t: str) -> bool:
    t = (t or "").strip()
    return bool(t) and "__CBU_POOLED__" not in t and t != "__warming__" and not t.startswith("ditto:")


class SidebarList:
    def __init__(self, log, desktop_dir: Path, token=keychain_token, get=http_get, api: str = API, ttl_s: float = 45):
        self.log, self.desktop_dir, self.token, self.get, self.api, self.ttl = log, desktop_dir, token, get, api, ttl_s
        self.lock, self.cached, self.t = threading.Lock(), None, 0.0

    def rows(self) -> dict:
        """{"ok": True, "rows": [...]} or {"ok": False, "error": "..."}; at most one fetch per ttl_s (blocking: call it
        in a thread). Row: kind cloud|desktop, title, bridge (bare cloud id or ""), cli (Desktop: CLI session id),
        and for cloud rows status_bucket / worker_status / connection_status as the API gives them."""
        with self.lock:
            if self.cached is not None and time.monotonic() - self.t < self.ttl:
                return self.cached
            try:
                desktop = self._desktop()
                linked = {b for d in desktop for b in d.pop("_links")}
                cloud = [c for c in self._cloud() if c["bridge"] not in linked]
                res = {"ok": True, "rows": cloud + desktop}
            except Exception as e:  # noqa: BLE001  the 工作欄 falls back to the local rule; the reason is logged
                err = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else (
                    str(e) if isinstance(e, RuntimeError) else type(e).__name__)
                if not (self.cached and self.cached.get("error") == err):  # : the same error every 45 s, 27 times
                    self.log("sidebar_list_failed", error=err[:200])
                res = {"ok": False, "error": err}
            self.cached, self.t = res, time.monotonic()
            return res

    def _cloud(self) -> list[dict]:
        token, out, seen, cursor = self.token(), [], set(), None
        for _ in range(MAX_PAGES):
            url = f"{self.api}/v1/code/sessions?limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
            page = self.get(url, token)
            for s in page.get("data") or []:
                b = bare(s.get("id", ""))
                if not b or b in seen or s.get("status") == "archived" or not shown_title(s.get("title")):
                    continue
                seen.add(b)
                out.append({"kind": "cloud", "bridge": b, "cli": "", "title": " ".join(s["title"].split()),
                            "status_bucket": s.get("status_bucket") or "", "worker_status": s.get("worker_status") or "",
                            "connection_status": s.get("connection_status") or "",
                            "last": s.get("last_event_at") or s.get("updated_at") or ""})
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return out

    def _desktop(self) -> list[dict]:
        out = []
        for p in self.desktop_dir.glob("*/*/local_*.json"):
            try:
                d = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if d.get("isArchived") or d.get("spawnedFrom") or d.get("scheduledTaskId"):
                continue
            links = [bare(b) for b in d.get("bridgeSessionIds") or [] if bare(b)]
            out.append({"kind": "desktop", "bridge": links[-1] if links else "", "cli": d.get("cliSessionId") or "",
                        "title": " ".join((d.get("title") or "").split()) or "新對話", "_links": links,
                        "last": d.get("lastActivityAt") or 0})
        out.sort(key=lambda d: -float(d["last"] or 0))
        return out
