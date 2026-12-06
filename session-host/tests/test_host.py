"""對話主機的外部行為：打 HTTP 介面，看假 claude 收到什麼、名單變成什麼。"""
import json, os, socket, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path
import pytest

HERE = Path(__file__).resolve().parent
HOST = HERE.parent / "host.py"
FAKE = HERE / "fake_claude_tui.py"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class H:
    def __init__(self, tmp: Path):
        self.tmp, self.port = tmp, free_port()
        self.sessions = tmp / "sessions"; self.sessions.mkdir()
        self.state = tmp / "state"
        self.logf = tmp / "fake.jsonl"
        self.env = {**os.environ, "SESSION_HOST_PORT": str(self.port), "SESSION_HOST_DIR": str(self.state),
                    "SESSION_HOST_CLAUDE": str(FAKE), "SESSION_HOST_SESSIONS": str(self.sessions),
                    "SESSION_HOST_START_TIMEOUT": "10", "SESSION_HOST_CLOSE_TIMEOUT": "5",
                    "SESSION_HOST_CLOUD_FILE": str(tmp / "cloud.json"), "SESSION_HOST_NOTIFY": str(HERE / "fake_notify.sh"),
                    "FAKE_NOTIFY_LOG": str(tmp / "notify.txt"), "SESSION_HOST_RECONCILE_S": "1",
                    "FAKE_TUI_LOG": str(self.logf), "FAKE_TUI_SESSIONS": str(self.sessions),
                    "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDECODE": "1"}  # 主機要把這些擋掉
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([sys.executable, str(HOST), "serve"], env=self.env)
        for _ in range(50):
            try:
                self.get("/list"); return self
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("host did not start")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate(); self.proc.wait(5)

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=20) as r:
            return json.load(r)

    def post(self, path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def events(self, kind=None):
        if not self.logf.exists():
            return []
        ev = [json.loads(l) for l in self.logf.read_text().splitlines() if l.strip()]
        return [e for e in ev if kind is None or e["event"] == kind]

    def wait_for(self, kind, n=1, t=5):
        end = time.time() + t
        while time.time() < end:
            if len(self.events(kind)) >= n:
                return self.events(kind)
            time.sleep(0.1)
        return self.events(kind)


@pytest.fixture
def host(tmp_path):
    h = H(tmp_path).start()
    yield h
    for p in [json.loads(f.read_text())["pid"] for f in h.sessions.glob("*.json")]:
        try: os.kill(p, 9)
        except ProcessLookupError: pass
    h.stop()


def folder(tmp, name="proj"):
    d = tmp / name; d.mkdir(); return d


def test_open_answers_the_trust_box_and_lists_the_session(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    assert r["ok"], r
    assert r["bridge"].startswith("session_fake") and r["name"] == "Mac·proj"
    assert host.events("trust_refused") == []
    rows = host.get("/list")["sessions"]
    assert [x["id"] for x in rows] == [r["id"]]


def test_the_child_gets_a_clean_environment(host, tmp_path):
    host.post("/open", {"folder": str(folder(tmp_path))})
    start = host.events("start")[0]
    assert start["claude_env"] == [] and "--remote-control" in start["argv"]
    assert "bypassPermissions" in start["argv"]


def test_send_delivers_multiline_text_verbatim(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    text = "第一行：請看 README\n第二行 with 'quotes' & $HOME"
    assert host.post("/send", {"id": r["id"][:8], "text": text})["ok"]
    msgs = host.wait_for("message")
    assert [m["text"] for m in msgs] == [text] and msgs[0]["sid"] == r["id"]


def test_close_ends_the_process_and_marks_it_closed(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    c = host.post("/close", {"id": r["id"]})
    assert c["ok"] and not c["forced"]
    assert host.events("exit")
    assert host.get("/list")["sessions"] == []
    with pytest.raises(ProcessLookupError):
        os.kill(r["pid"], 0)


def test_sending_to_a_dead_session_says_it_is_closed(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    os.kill(r["pid"], 9); time.sleep(0.5)
    s = host.post("/send", {"id": r["id"], "text": "hi"})
    assert not s["ok"] and "關了" in s["error"]
    assert host.get("/list")["sessions"] == []


def test_open_reports_a_refused_start(host, tmp_path):
    host.env["SESSION_HOST_CLAUDE"] = "/usr/bin/false"
    host.stop(); host.start()
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    assert not r["ok"] and "沒起來" in r["error"]


def test_unknown_or_ambiguous_ids_are_refused(host, tmp_path):
    assert "找不到" in host.post("/send", {"id": "nope", "text": "x"})["error"]


def test_post_requires_json_content_type(host):
    req = urllib.request.Request(f"http://127.0.0.1:{host.port}/close", data=b"id=x", method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 415


def test_requests_with_a_foreign_host_header_are_refused(host):
    req = urllib.request.Request(f"http://127.0.0.1:{host.port}/list", headers={"Host": "evil.example:80"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 403


def test_control_codes_in_text_cannot_end_the_paste_early(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    assert host.post("/send", {"id": r["id"], "text": "hi\x1b[201~/exit\r 還在"})["ok"]
    msgs = host.wait_for("message")
    assert [m["text"] for m in msgs] == ["hi[201~/exit 還在"]
    assert host.events("exit") == [] and host.get("/list")["sessions"]


def test_concurrent_sends_arrive_as_separate_messages(host, tmp_path):
    import threading
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    ts = [threading.Thread(target=host.post, args=("/send", {"id": r["id"], "text": f"訊息{i}"})) for i in range(3)]
    [t.start() for t in ts]; [t.join() for t in ts]
    msgs = host.wait_for("message", 3)
    assert sorted(m["text"] for m in msgs) == ["訊息0", "訊息1", "訊息2"]


def wait_gone(host, sid, t=8):
    end = time.time() + t
    while time.time() < end:
        if all(x["id"] != sid for x in host.get("/list")["sessions"]):
            return True
        time.sleep(0.2)
    return False


def test_archived_in_the_app_ends_the_process(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    host.post("/send", {"id": r["id"], "text": "SCRIPT:archive"})
    assert wait_gone(host, r["id"])
    assert host.wait_for("exit")
    st = json.loads((host.state / "state.json").read_text())[r["id"]]
    assert st["status"] == "closed" and st["reason"] == "archived"


def test_cloud_list_saying_archived_ends_the_process(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    other = host.post("/open", {"folder": str(folder(tmp_path, "other"))})
    cse = "cse_" + r["bridge"].removeprefix("session_")
    (tmp_path / "cloud.json").write_text(json.dumps([{"id": cse, "status": "archived"},
                                                     {"id": "cse_" + other["bridge"].removeprefix("session_"), "status": "active"}]))
    assert wait_gone(host, r["id"])
    assert [x["id"] for x in host.get("/list")["sessions"]] == [other["id"]]


def test_closed_sessions_are_never_reopened(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    host.post("/send", {"id": r["id"], "text": "SCRIPT:archive"})
    assert wait_gone(host, r["id"])
    time.sleep(2)
    assert len(host.events("start")) == 1


def wait_rows(host, n, t=15):
    end = time.time() + t
    while time.time() < end:
        rows = [x for x in host.get("/list")["sessions"] if x["status"] != "detached"]
        if len(rows) >= n:
            return rows
        time.sleep(0.2)
    return host.get("/list")["sessions"]


def test_restart_reattaches_open_sessions_with_the_same_id(host, tmp_path):
    keep = host.post("/open", {"folder": str(folder(tmp_path, "keep"))})
    gone = host.post("/open", {"folder": str(folder(tmp_path, "gone"))})
    host.post("/close", {"id": gone["id"]})
    host.stop(); time.sleep(0.5); host.start()
    rows = wait_rows(host, 1)
    assert [(x["id"], x["bridge"]) for x in rows] == [(keep["id"], keep["bridge"])]
    starts = host.events("start")
    assert starts[-1]["argv"][:2] == ["--resume", keep["id"]] and len(starts) == 3


def test_a_deleted_git_worktree_is_rebuilt_on_its_branch(host, tmp_path):
    repo = folder(tmp_path, "repo")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q", "-b", "main"); run("commit", "-q", "--allow-empty", "-m", "x")
    wt = tmp_path / "wt"
    run("worktree", "add", "-q", "-b", "feat", str(wt))
    r = host.post("/open", {"folder": str(wt)})
    host.stop()
    run("worktree", "remove", "--force", str(wt))
    host.start()
    rows = wait_rows(host, 1)
    assert [x["id"] for x in rows] == [r["id"]] and wt.is_dir()
    assert subprocess.run(["git", "-C", str(wt), "branch", "--show-current"], capture_output=True, text=True).stdout.strip() == "feat"


def test_a_session_whose_folder_cannot_come_back_is_reported(host, tmp_path):
    d = folder(tmp_path, "plain")
    r = host.post("/open", {"folder": str(d)})
    host.stop()
    import shutil; shutil.rmtree(d)
    host.start()
    end = time.time() + 10
    while time.time() < end and not (tmp_path / "notify.txt").exists():
        time.sleep(0.2)
    assert r["id"][:8] in (tmp_path / "notify.txt").read_text()
    assert host.get("/list")["sessions"] == []


def open_box(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    host.post("/send", {"id": r["id"], "text": "SCRIPT:box"})
    end = time.time() + 5
    while time.time() < end:
        row = host.get("/list")["sessions"][0]
        if row["status"] == "waiting":
            return r, row
        time.sleep(0.1)
    raise AssertionError(host.get("/list"))


def test_a_choice_box_is_listed_with_its_options(host, tmp_path):
    r, row = open_box(host, tmp_path)
    assert "要吃哪個" in row["box"] and "1. 蘋果" in row["box"] and "2. 香蕉" in row["box"]


def test_send_is_refused_while_a_box_waits(host, tmp_path):
    r, row = open_box(host, tmp_path)
    s = host.post("/send", {"id": r["id"], "text": "隨便說說"})
    assert not s["ok"] and "香蕉" in s["box"]
    time.sleep(0.5)
    assert host.events("paste_into_box") == []


def test_choose_presses_the_option_number(host, tmp_path):
    r, row = open_box(host, tmp_path)
    c = host.post("/choose", {"id": r["id"], "option": "2"})
    assert c["ok"] and c["closed"], c
    assert [e["option"] for e in host.wait_for("choice")] == ["2"]
    assert host.get("/list")["sessions"][0]["status"] != "waiting"


def test_choose_without_a_box_or_with_a_bad_option_is_refused(host, tmp_path):
    r = host.post("/open", {"folder": str(folder(tmp_path))})
    assert "沒有選擇框" in host.post("/choose", {"id": r["id"], "option": "1"})["error"]


def test_choose_rejects_anything_but_one_digit(host, tmp_path):
    r, row = open_box(host, tmp_path)
    for bad in ("12", "a", "2\r", ""):
        assert not host.post("/choose", {"id": r["id"], "option": bad})["ok"]
    assert host.events("choice") == []
