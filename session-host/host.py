#!/usr/bin/env python3
"""對話主機（session host）：訂閱版 Claude 對話唯一的啟動者與主人。

每個對話跑在主機自己的 pty 裡：`claude --remote-control --permission-mode bypassPermissions`，App 側邊欄與手機
看得到，桌面沒有視窗。送話用 bracketed paste 再按 Enter；回話由呼叫者從 transcript 讀。

用法：
  host.py serve                 常駐（launchd com.example.session-host）
  host.py list                  名單
  host.py open <資料夾>          開新對話
  host.py adopt <對話編號> [資料夾]  接回既有對話（--resume）
  host.py send <對話> <文字>     送話（多行可）
  host.py choose <對話> <數字>   回答選擇框
  host.py close <對話>           關掉（/exit）
<對話> 可用完整編號或前 8 碼。

環境變數（測試用）：SESSION_HOST_PORT（預設 7893）、SESSION_HOST_DIR（狀態檔資料夾）、SESSION_HOST_CLAUDE
（claude 執行檔）、SESSION_HOST_SESSIONS（~/.claude/sessions）。
"""
import fcntl, json, os, pty, re, select, shutil, signal, struct, subprocess, sys, termios, threading, time
import urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
PORT = int(os.environ.get("SESSION_HOST_PORT", "7893"))
STATE_DIR = os.environ.get("SESSION_HOST_DIR", f"{HOME}/.local/state/session-host")
# launchd 的 PATH 沒有 claude 的安裝位置：先找好絕對路徑
CLAUDE = os.environ.get("SESSION_HOST_CLAUDE") or shutil.which("claude") or "/opt/homebrew/bin/claude"
SESSIONS = os.environ.get("SESSION_HOST_SESSIONS", f"{HOME}/.claude/sessions")
# 不繼承這些：帶著 CLAUDE_CODE_CHILD_SESSION 之類的標記，claude 不存 transcript、不寫 session 紀錄（實測）
DIRTY_ENV = ("CLAUDE_CODE", "CLAUDECODE", "CLAUDE_AGENT", "CLAUDE_PID", "CLAUDE_EFFORT")
PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
ANSI = re.compile(rb"\x1b\[[0-9;?<>=]*[A-Za-z~]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-Za-z]|\x1b[78=>]")
# 送進去的文字只留可見字、換行、Tab：ESC[201~ 之類的控制碼會提早結束貼上，後面的字被當成按鍵（例如 /exit）
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
START_TIMEOUT = float(os.environ.get("SESSION_HOST_START_TIMEOUT", "40"))
BRIDGE_TIMEOUT = float(os.environ.get("SESSION_HOST_BRIDGE_TIMEOUT", "20"))
RECONCILE_S = float(os.environ.get("SESSION_HOST_RECONCILE_S", "600"))
CLOUD_FILE = os.environ.get("SESSION_HOST_CLOUD_FILE")  # 測試用：假的雲端清單 [{id, status}]
DUPLEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "duplex")
NOTIFY = os.environ.get("SESSION_HOST_NOTIFY", f"{HOME}/.local/bin/notify-hook")
CLOSE_TIMEOUT = float(os.environ.get("SESSION_HOST_CLOSE_TIMEOUT", "15"))


def clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(DIRTY_ENV) and not k.startswith("SESSION_HOST_")}
    env["TERM"] = "xterm-256color"
    return env


def kill_hard(pid: int, grace: float = 3.0) -> None:
    """SIGTERM，等 grace 秒還在就 SIGKILL；程序早已不在也不算錯。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        end = time.time() + grace
        while time.time() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)


CURSOR_RIGHT = re.compile(rb"\x1b\[(\d*)C")
# 選擇框的頁尾；開著的框一定在輸出最後面（實測頁尾離結尾約 570 位元組，
# 選完之後還會再輸出好幾千位元組），所以只看最後 BOX_WINDOW 位元組
BOX_MARKERS = ("Enter to select", "Esc to cancel", "Do you want to proceed?", "Would you like to proceed?")
BOX_WINDOW = 1500


def plain(b: bytes) -> str:
    b = CURSOR_RIGHT.sub(lambda m: b" " * int(m.group(1) or 1), b)  # 畫面用「游標右移」當空白
    return ANSI.sub(b"", b).decode("utf-8", "replace")


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, timeout=60)
    return r.stdout.strip() if r.returncode == 0 else ""


def git_place(folder: str) -> dict:
    """記下資料夾屬於哪個 repo、哪個分支：資料夾（worktree）被刪了，重啟時照這個重建。"""
    common = git("-C", folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
    branch = git("-C", folder, "rev-parse", "--abbrev-ref", "HEAD")
    return {"repo": os.path.dirname(common), "branch": branch} if common and branch and branch != "HEAD" else {}


def notify(text: str) -> None:
    try:
        subprocess.run([NOTIFY, "--source", "session-host"], input=text, text=True, timeout=100, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass


class Session:
    """一支 claude 程序與它的 pty。讀輸出的執行緒負責回答信任對話框、記下最後一段畫面文字。"""

    def __init__(self, folder: str, resume: str | None = None, on_archived=None):
        self.folder, self.resume, self.on_archived = folder, resume, on_archived
        self.archived = False
        self.sid: str | None = resume
        self.tail = bytearray()          # 最近的 pty 輸出（給信任框、之後的封存偵測與選擇框用）
        self.trusted = False
        self.last_out = time.time()
        self.total = 0         # 收過的位元組數
        self.box_floor = 0     # 這之前的輸出不算選擇框（信任框的頁尾也寫 Esc to cancel）
        self.lock = threading.Lock()     # tail
        self.io = threading.Lock()       # 單次寫入與關 fd
        self.io_turn = threading.Lock()  # 一整個動作（貼上＋Enter、/exit）不被別的請求插隊
        self.reap = threading.Lock()
        argv = [CLAUDE] + (["--resume", resume] if resume else []) + [
            "--remote-control", "--permission-mode", "bypassPermissions"]
        env = clean_env()
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(folder)
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        self.exit_code: int | None = None
        self.closed_fd = False
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while True:
            try:
                r, _, _ = select.select([self.fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            if not r:
                if self.alive():
                    continue
                break
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            with self.lock:
                self.last_out = time.time()
                self.total += len(chunk)
                self.tail.extend(chunk)
                del self.tail[:-65536]
                text = plain(bytes(self.tail[-2048:]))
            self._on_screen(text)
        self.alive()
        with self.io:  # 只有讀的執行緒關 fd：別的執行緒關了，號碼可能被下一個對話拿去
            self.closed_fd = True
            try:
                os.close(self.fd)
            except OSError:
                pass

    def _on_screen(self, text: str) -> None:
        squashed = text.replace(" ", "")
        # App 封存：程序印「…」但不會自己結束（實測）
        if not self.archived and ("code4090" in squashed or "archivedfromanotherdevice" in squashed):
            self.archived = True
            if self.on_archived:
                threading.Thread(target=self.on_archived, args=(self,), daemon=True).start()
        if not self.trusted and "Itrustthisfolder" in squashed and "Entertoconfirm" in squashed:
            self.trusted = True
            threading.Thread(target=self._answer_trust, daemon=True).start()

    def _squashed(self, n: int = 4000) -> str:
        with self.lock:
            return plain(bytes(self.tail[-n:])).replace(" ", "")

    def _answer_trust(self) -> None:
        """「信任這個資料夾」預設游標在 No, exit，畫完還會重畫一次、太早按的鍵會被蓋掉：
        等畫面安靜 1 秒再往下，看到游標真的在 Yes 才按 Enter。"""
        for _ in range(3):
            while time.time() - self.last_out < 1.0 and self.alive():
                time.sleep(0.1)
            self.write(b"\x1b[B")
            end = time.time() + 2
            while time.time() < end:
                sq = self._squashed()
                if sq.rfind("❯Yes") > sq.rfind("❯No"):
                    time.sleep(0.3)
                    with self.lock:
                        self.box_floor = self.total
                    self.write(b"\r")
                    return
                time.sleep(0.1)
        self.trusted = False  # 三次都沒對上：下次畫面再出現信任框時重來

    def box(self) -> str:
        """開著的選擇框的文字（題目與選項）；沒有就回空字串。"""
        with self.lock:
            n = min(BOX_WINDOW, self.total - self.box_floor)
            near = plain(bytes(self.tail[-n:])) if n > 0 else ""
            if not any(m in near for m in BOX_MARKERS):
                return ""
            text = plain(bytes(self.tail[-6000:]))
        # 去掉轉圈的單一符號與分隔線（線尾可能帶對話名字）
        lines = [l.strip() for l in text.splitlines() if len(l.strip()) > 1 and "───" not in l]
        return "\n".join(lines[-14:])

    def write(self, data: bytes) -> bool:
        """整段寫完才回 True（pty 緩衝滿時 os.write 只寫一部分）；程序已結束回 False。"""
        with self.io:
            if self.closed_fd:
                return False
            view = memoryview(data)
            try:
                while view:
                    n = os.write(self.fd, view)
                    view = view[n:]
            except OSError:
                return False
            return True

    def alive(self) -> bool:
        with self.reap:
            if self.exit_code is not None:
                return False
            try:
                p, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self.exit_code = -1
                return False
            if p == 0:
                return True
            self.exit_code = os.waitstatus_to_exitcode(status)
            return False

    def record(self) -> dict:
        try:
            with open(f"{SESSIONS}/{self.pid}.json") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def send(self, text: str) -> bool:
        with self.io_turn:
            if not self.write(PASTE_START + CONTROL.sub("", text).encode() + PASTE_END):
                return False
            time.sleep(0.5)
            return self.write(b"\r")


class Host:
    def __init__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.state_file = f"{STATE_DIR}/state.json"
        self.live: dict[str, Session] = {}   # sid → Session
        self.starting: set[str] = set()      # 正在開的資料夾／接回的編號：同一個不重複開
        self.lock = threading.RLock()
        self.state = self._load()

    # --- 名單（只有主機寫） ---
    def _load(self) -> dict:
        try:
            with open(self.state_file) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = self.state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_file)

    def log(self, event: str, **kw) -> None:
        with open(f"{STATE_DIR}/host.log", "a") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **kw}, ensure_ascii=False) + "\n")

    def _mark(self, sid: str, **kw) -> None:
        with self.lock:
            self.state.setdefault(sid, {}).update(kw)
            self._save()

    # --- 動作 ---
    def _start(self, folder: str, resume: str | None) -> dict:
        folder = os.path.realpath(os.path.expanduser(folder))
        if not os.path.isdir(folder):
            return {"ok": False, "error": f"沒有這個資料夾：{folder}"}
        key = resume or folder
        with self.lock:
            if key in self.starting:
                return {"ok": False, "error": "這個對話正在開，等一下再看名單"}
            self.starting.add(key)
        try:
            return self._spawn(folder, resume)
        finally:
            with self.lock:
                self.starting.discard(key)

    def _spawn(self, folder: str, resume: str | None) -> dict:
        s = Session(folder, resume, on_archived=lambda x: self._end(x, "archived"))
        end = time.time() + START_TIMEOUT
        rec: dict = {}
        while time.time() < end:
            rec = s.record()
            if rec.get("sessionId") and (not resume or rec["sessionId"] == resume):
                break
            if not s.alive():
                self.log("start_failed", folder=folder, resume=resume, exit=s.exit_code, screen=plain(bytes(s.tail))[-300:])
                return {"ok": False, "error": f"claude 沒起來（結束碼 {s.exit_code}）", "screen": plain(bytes(s.tail))[-300:]}
            time.sleep(0.3)
        else:
            kill_hard(s.pid)
            self.log("start_timeout", folder=folder, resume=resume, screen=plain(bytes(s.tail))[-300:])
            return {"ok": False, "error": f"{int(START_TIMEOUT)} 秒內沒等到對話紀錄", "screen": plain(bytes(s.tail))[-300:]}
        sid = rec["sessionId"]
        s.sid = sid
        bridge_end = time.time() + BRIDGE_TIMEOUT  # App 側邊欄要等 Remote Control 連上才有那一列
        while not s.record().get("bridgeSessionId") and time.time() < bridge_end and s.alive():
            time.sleep(0.3)
        with self.lock:
            self.live[sid] = s
        self._mark(sid, folder=folder, status="open", pid=s.pid, opened=time.time(), **git_place(folder))
        self.log("opened" if not resume else "adopted", id=sid, pid=s.pid, folder=folder)
        return {"ok": True, **self._row(sid)}

    def open(self, folder: str) -> dict:
        return self._start(folder, None)

    def adopt(self, sid: str, folder: str | None = None) -> dict:
        if sid in self.live and self.live[sid].alive():
            return {"ok": True, **self._row(sid), "note": "已經在主機裡"}
        folder = folder or self.state.get(sid, {}).get("folder")
        if not folder:
            return {"ok": False, "error": "不知道這個對話在哪個資料夾，要給資料夾"}
        return self._start(folder, sid)

    def resolve(self, ref: str) -> tuple[str | None, str | None]:
        ref = (ref or "").strip()
        hits = [sid for sid in self.state if sid == ref or (len(ref) >= 8 and sid.startswith(ref))]
        if len(hits) == 1:
            return hits[0], None
        return None, ("找不到這個對話" if not hits else "有好幾個對話符合，給長一點的編號")

    def _session(self, ref: str) -> tuple[Session | None, dict | None]:
        sid, err = self.resolve(ref)
        if err:
            return None, {"ok": False, "error": err}
        s = self.live.get(sid)
        if s is None and self.state[sid].get("status") == "open":
            return None, {"ok": False, "id": sid, "error": "主機還沒接回這個對話"}
        if s is None or not s.alive():
            self._mark(sid, status="closed", closed=time.time())
            self.live.pop(sid, None)
            return None, {"ok": False, "id": sid, "error": "這個對話已經關了"}
        return s, None

    def send(self, ref: str, text: str) -> dict:
        if not text:
            return {"ok": False, "error": "沒有要送的內容"}
        s, err = self._session(ref)
        if err:
            return err
        if box := s.box():  # 框開著時貼上的字會被當成選項框的按鍵
            return {"ok": False, "id": s.sid, "box": box, "error": "它跳出選擇框在等，只能用 choose 回選項編號"}
        if not s.send(text):
            return {"ok": False, "id": s.sid, "error": "沒送進去（對話剛結束）"}
        self.log("sent", id=s.sid, chars=len(text))
        return {"ok": True, "id": s.sid}

    def choose(self, ref: str, option: str) -> dict:
        if not re.fullmatch(r"[1-9]", option or ""):
            return {"ok": False, "error": "選項要是一個數字（1–9）"}
        s, err = self._session(ref)
        if err:
            return err
        if not s.box():
            return {"ok": False, "id": s.sid, "error": "現在沒有選擇框"}
        with s.io_turn:
            ok = s.write(option.encode())  # 數字鍵直接選中，不用 Enter（實測；多按 Enter 會選到下一個框的預設）
        end = time.time() + 5
        while ok and time.time() < end and s.box():
            time.sleep(0.1)
        closed = not s.box()
        self.log("chose", id=s.sid, option=option, closed=closed)
        return {"ok": ok, "id": s.sid, "option": option, "closed": closed} if ok else {"ok": False, "id": s.sid, "error": "沒按進去"}

    def close(self, ref: str) -> dict:
        s, err = self._session(ref)
        if err:
            return err
        return self._end(s, "closed")

    def _end(self, s: "Session", reason: str) -> dict:
        """關掉一個對話：/exit，超時才砍。closed 的永遠不接回。"""
        if s.sid is None:  # 還在開（例如資料夾內容一出來就是封存），交給 _spawn 的逾時
            return {"ok": False, "error": "還沒開好"}
        with s.io_turn:
            s.write(b"/exit\r")
        end = time.time() + CLOSE_TIMEOUT
        while time.time() < end and s.alive():
            time.sleep(0.2)
        forced = s.alive()
        if forced:
            kill_hard(s.pid)
            s.alive()
        self.live.pop(s.sid, None)
        self._mark(s.sid, status="closed", closed=time.time(), reason=reason)
        self.log(reason, id=s.sid, forced=forced)
        return {"ok": True, "id": s.sid, "forced": forced}

    def _row(self, sid: str) -> dict:
        st = self.state.get(sid, {})
        s = self.live.get(sid)
        alive = bool(s and s.alive())
        rec = s.record() if alive else {}
        # detached＝名單上還開著、主機卻沒養著它（主機重啟後尚未接回）
        box = s.box() if alive else ""
        row = {"id": sid, "pid": s.pid if alive else None, "folder": st.get("folder"),
               "name": rec.get("name"), "bridge": rec.get("bridgeSessionId"),
               "status": ("waiting" if box else rec.get("status") or "open") if alive else "detached"}
        return {**row, "box": box} if box else row

    def list(self) -> dict:
        with self.lock:
            for sid, s in list(self.live.items()):
                if not s.alive():
                    self.live.pop(sid)
                    self._mark(sid, status="closed", closed=time.time())
            return {"ok": True, "sessions": [self._row(sid) for sid, st in self.state.items() if st.get("status") == "open"]}

    # --- 雲端對照：4090 字串沒抓到（例如改版）時的兜底 ---
    def cloud_statuses(self) -> dict:
        if CLOUD_FILE:
            try:
                with open(CLOUD_FILE) as f:
                    rows = json.load(f)
            except (OSError, ValueError):
                return {}
        else:
            sys.path.insert(0, DUPLEX)
            import sidebar_list as S  # 讀 App 側邊欄同一份清單（金鑰在鑰匙圈，不印）
            rows = S.http_get(S.API + "/v1/code/sessions?limit=100", S.keychain_token()).get("data", [])
        return {r.get("id"): r.get("status") for r in rows}

    def reconcile(self) -> None:
        try:
            cloud = self.cloud_statuses()
        except Exception as ex:  # 網路、鑰匙圈：這一輪跳過，下一輪再來
            self.log("reconcile_failed", err=str(ex)[:200])
            return
        for sid, s in list(self.live.items()):
            bridge = s.record().get("bridgeSessionId") or ""
            if bridge and cloud.get("cse_" + bridge.removeprefix("session_")) == "archived" and s.alive():
                self.log("archived_by_cloud", id=sid)
                self._end(s, "archived")

    def run_reconciler(self) -> None:
        while True:
            time.sleep(RECONCILE_S)
            self.reconcile()

    # --- 主機重啟（含重開機）：名單上還開著的接回同一列 ---
    def _rebuild(self, sid: str, st: dict) -> bool:
        folder, repo, branch = st.get("folder") or "", st.get("repo"), st.get("branch")
        if os.path.isdir(folder):
            return True
        if not (repo and branch and os.path.isdir(repo)):
            return False
        if git("-C", repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            subprocess.run(["git", "-C", repo, "worktree", "add", folder, branch], capture_output=True, timeout=120)
        else:
            subprocess.run(["git", "-C", repo, "worktree", "add", "-b", branch, folder, "origin/main"],
                           capture_output=True, timeout=120)
        self.log("folder_rebuilt" if os.path.isdir(folder) else "folder_rebuild_failed", id=sid, folder=folder)
        return os.path.isdir(folder)

    def reattach_all(self) -> None:
        failed = []
        for sid, st in list(self.state.items()):
            if st.get("status") != "open" or sid in self.live:
                continue
            r = self.adopt(sid) if self._rebuild(sid, st) else {"ok": False, "error": f"資料夾不見了：{st.get('folder')}"}
            if not r.get("ok"):
                self._mark(sid, status="closed", closed=time.time(), reason="reattach_failed")
                self.log("reattach_failed", id=sid, err=r.get("error"))
                failed.append(f"- {sid[:8]}（{st.get('folder')}）：{r.get('error')}")
        if failed:
            notify("對話主機重啟後有對話接不回來，要的話自己 `claude --resume <編號>`：\n" + "\n".join(failed))

    def shutdown(self) -> None:
        # 主機自己結束時不關對話：留給 launchd 重啟後接回（工作單 03）
        pass


# --- HTTP ---
def make_handler(host: Host):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, code: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _local(self) -> bool:
            # DNS 重綁：網頁把自己的網域指到 127.0.0.1 就能同源打進來；Host 標頭不是本機就不理
            return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

        def do_GET(self):
            if not self._local():
                return self._reply(403, {"ok": False, "error": "只收本機"})
            if self.path == "/list":
                return self._reply(200, host.list())
            self._reply(404, {"ok": False, "error": "沒有這個路徑"})

        def do_POST(self):
            if not self._local():
                return self._reply(403, {"ok": False, "error": "只收本機"})
            # 只收本機、只收 JSON：瀏覽器的跨站表單送不出 application/json 而不先問（CORS 預檢不會過）
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._reply(415, {"ok": False, "error": "要 application/json"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                a = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._reply(400, {"ok": False, "error": "看不懂的 JSON"})
            p = self.path
            if p == "/open":
                r = host.open(str(a.get("folder") or ""))
            elif p == "/adopt":
                r = host.adopt(str(a.get("id") or ""), a.get("folder"))
            elif p == "/send":
                r = host.send(str(a.get("id") or ""), str(a.get("text") or ""))
            elif p == "/choose":
                r = host.choose(str(a.get("id") or ""), str(a.get("option") or ""))
            elif p == "/close":
                r = host.close(str(a.get("id") or ""))
            else:
                return self._reply(404, {"ok": False, "error": "沒有這個路徑"})
            self._reply(200, r)
    return H


def serve() -> int:
    host = Host()
    threading.Thread(target=host.reattach_all, daemon=True).start()
    threading.Thread(target=host.run_reconciler, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), make_handler(host))
    srv.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: (host.shutdown(), os._exit(0)))
    host.log("serve", port=PORT, pid=os.getpid())
    srv.serve_forever()
    return 0


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
                                 data=json.dumps(body or {}).encode() if method == "POST" else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=START_TIMEOUT + BRIDGE_TIMEOUT + 30) as r:
        return json.load(r)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "serve":
        return serve()
    try:
        if cmd == "list":
            r = call("GET", "/list")
        elif cmd == "open" and rest:
            r = call("POST", "/open", {"folder": rest[0]})
        elif cmd == "adopt" and rest:
            r = call("POST", "/adopt", {"id": rest[0], "folder": rest[1] if len(rest) > 1 else None})
        elif cmd == "send" and len(rest) >= 2:
            r = call("POST", "/send", {"id": rest[0], "text": " ".join(rest[1:])})
        elif cmd == "choose" and len(rest) == 2:
            r = call("POST", "/choose", {"id": rest[0], "option": rest[1]})
        elif cmd == "close" and rest:
            r = call("POST", "/close", {"id": rest[0]})
        else:
            print(__doc__)
            return 2
    except urllib.error.HTTPError as ex:
        print(json.dumps({"ok": False, "error": f"主機拒絕（HTTP {ex.code}）：{ex.read().decode(errors='replace')[:200]}"},
                         ensure_ascii=False))
        return 1
    except urllib.error.URLError as ex:
        print(json.dumps({"ok": False, "error": f"主機沒開（127.0.0.1:{PORT}）：{ex.reason}"}, ensure_ascii=False))
        return 1
    except TimeoutError:
        print(json.dumps({"ok": False, "error": "主機還在處理，先看 list 再決定要不要重來"}, ensure_ascii=False))
        return 1
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
