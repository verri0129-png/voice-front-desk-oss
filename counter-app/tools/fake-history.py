#!/usr/bin/env python3
"""假的櫃檯小妹服務（只給測試版 App 截圖、驗證用）。只用標準函式庫、只聽 127.0.0.1。
用法：python3 fake-history.py [埠，預設 7893]，App 那邊設 COUNTER_SERVER=ws://127.0.0.1:<埠>/ws。

- GET /history：一段固定的假對話（不啟用、不開麥克風也有對話可看）。
- GET /work：工作欄的假資料。內容用 GET /_work?mode=<名字> 切換：
    normal（預設：在跑 2、等你回答 1、做完 2、閒置 24、GitHub 六筆，含很長的名字）、empty（全空）、
    nogithub（"github": null）、githubfail（GitHub ok:false）、stale（sessions_ok:false）、
    404、500、garbage（200 但不是 JSON）。
- GET /ws：最小的 WebSocket。每條連線的網址記下來（看有沒有帶 resume=1）、送 ready、1 秒後送一則 usage，
  開了 drop 秒就直接斷線（App 會自己重連）。用 GET /_ws?drop=<秒，0＝不斷>&tokens=<數字> 調整。
  App 要用 COUNTER_TEST_HOOKS=1 COUNTER_NO_MIC=1 才能不開麥克風「啟用」。
- GET /_log：到目前為止每條 /ws 連線的網址與有沒有帶金鑰標頭（JSON）。
/voices 與其他路徑回 404（App 會用內建的人聲清單）。"""
import base64, hashlib, json, select, struct, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LINES = [  # (幾分鐘前, 角色, 文字)；全部是假資料
    (6, "you", "你好，今天有哪些工作在跑？"),
    (6, "her", "好～現在有兩件在跑：demo-api 在修測試，demo-web 在等你回答。"),
    (4, "you", "GitHub 上還有哪些沒合併？"),
    (4, "her", "欸～有三個 PR 還沒合，其中 demo-web 那個 CI 是紅的喔。"),
    (3, "typed", "把紅的那個派給工人修"),
    (3, "her", "沒問題啦，我派了一個叫 fix-ci 的工人，做完跟你說。"),
    (1, "you", "接 demo-api，問它還要多久"),
    (1, "her", "接通了喔。它說測試快跑完了，大概再五分鐘。"),
    (0, "you", "好，掛斷"),
    (0, "her", "嗯嗯，掛斷了。"),
]

STATE = {"work": "normal", "drop": 6.0, "tokens": 65536, "t0": time.time(), "activation": None}
WS_LOG = []
IDLE = ["demo-docs", "demo-web", "demo-api", "demo-tool", "demo-shop", "demo-bot", "readme-pass", "release-notes",
        "一個名字非常非常長的閒置工作階段-用來看截尾-refactor-everything-again", "ui-polish", "test-cleanup"]


def work(mode):
    """GET /work 的假資料（欄位跟 duplex/server.py 的 work_page 一樣）。"""
    mins = int((time.time() - STATE["t0"]) // 60) + 3  # 說明裡的分鐘數會變：看同一列更新時走路的小人有沒有重頭走
    sessions = [] if mode == "empty" else [
        {"id": "run-1", "name": "Mac·demo-dispatch", "folder": "/x", "group": "running", "detail": f"接派工程式・{mins} 分鐘", "mine": False},
        {"id": "run-2", "name": "fix-ci", "folder": "", "group": "running", "detail": "Sonnet 5.5・剛開始", "mine": True},
        {"id": "wait-1", "name": "demo-qa", "folder": "/x", "group": "waiting", "detail": "問：要不要重跑 11/10？", "mine": False},
        {"id": "done-1", "name": "verify-hello", "folder": "", "group": "done", "detail": "說了 hello・16:21", "mine": True},
        {"id": "done-2", "name": "Mac·一個名字很長很長的工作階段要看它會不會在欄位右邊截尾而不是換行", "folder": "/x", "group": "done",
         "detail": "這一行說明也很長很長很長，一樣只有一行，超過寬度就截尾，不會把下一列擠下去", "mine": False},
    ] + [{"id": f"idle-{i}", "name": "Mac·" + n, "folder": "/x", "group": "idle",
          "detail": ["20:57 之後沒動", "看起來在等你回覆", "看起來做完了", ""][i % 4], "mine": False} for i, n in enumerate(IDLE)]
    github = {"t": time.time(), "ok": True, "prs": [
        {"repo": "me/demo-config", "number": 171, "title": "docs: handoff", "checks": "pass"},
        {"repo": "me/voice-front-desk", "number": 12, "title": "fix(counter): work panel", "checks": "fail"},
        {"repo": "me/voice-front-desk", "number": 14, "title": "feat: usage ring", "checks": "pending"},
        {"repo": "me/demo-notes", "number": 3, "title": "配樂", "checks": "none"},
    ], "issues": [
        {"repo": "me/demo-config", "number": 164, "title": "roadmap"},
        {"repo": "me/一個很長的-repo-名字-看截尾", "number": 1024, "title": "標題也很長很長很長很長很長很長很長很長"},
    ]}
    if mode == "empty":
        github = {"t": time.time(), "ok": True, "prs": [], "issues": []}
    elif mode == "nogithub":
        github = None
    elif mode == "githubfail":
        github = {"t": time.time(), "ok": False, "prs": [], "issues": [], "error": "GitHub 查不到（原因記在 主機 的 log）"}
    return {"t": round(time.time(), 3), "sessions": sessions, "sessions_ok": mode != "stale", "github": github}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # WebSocket 的交握要 1.1

    def reply(self, status, body=b"", ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/history":
            base = time.time() // 60 * 60 - 60  # 對齊整分鐘：同一分鐘的幾則不會被切成兩分鐘
            older = "before" in q  # 往更舊的翻頁：沒有了
            entries = [] if older else [{"id": i + 1, "t": base - m * 60 + i, "role": r, "text": t}
                                        for i, (m, r, t) in enumerate(LINES)]
            self.reply(200, json.dumps({"entries": entries, "more": False}).encode())
        elif u.path == "/work":
            mode = STATE["work"]
            if mode in ("404", "500"):
                self.reply(int(mode))
            elif mode == "garbage":
                self.reply(200, b"<html>not json</html>", "text/html")
            else:
                self.reply(200, json.dumps(work(mode), ensure_ascii=False).encode())
        elif u.path == "/_work":
            STATE["work"] = q.get("mode", "normal")
            self.reply(200, json.dumps({"work": STATE["work"]}).encode())
        elif u.path == "/_ws":
            for k in ("drop", "tokens"):
                if k in q:
                    STATE[k] = float(q[k]) if k == "drop" else int(q[k])
            self.reply(200, json.dumps({"drop": STATE["drop"], "tokens": STATE["tokens"]}).encode())
        elif u.path == "/_log":
            self.reply(200, json.dumps(WS_LOG).encode())
        elif u.path == "/ws":
            self.websocket(q)
        else:
            self.reply(404)

    def websocket(self, q):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.reply(400)
            return
        resume = q.get("resume") == "1"
        WS_LOG.append({"t": round(time.time(), 2), "path": self.path, "resume": resume, "key_header": "X-Counter-Key" in self.headers})
        print("ws", self.path, flush=True)
        if not resume or STATE["activation"] is None:  # 沒帶 resume＝新的一次啟用（session_s 從頭算），跟真的服務一樣
            STATE["activation"] = time.time()
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        sock = self.connection

        def send(obj):
            data = json.dumps(obj, ensure_ascii=False).encode()
            head = b"\x81" + (bytes([len(data)]) if len(data) < 126 else b"\x7e" + struct.pack(">H", len(data)))
            sock.sendall(head + data)

        def wait(secs):  # 等 secs 秒；App 先關線（停用、結束）就回 False
            end = time.time() + secs
            while time.time() < end:
                if select.select([sock], [], [], 0.1)[0]:
                    data = sock.recv(4096)
                    if not data or data[0] & 0x0F == 8:
                        return False
            return True

        try:
            send({"type": "ready"})
            if not wait(1):
                return
            send({"type": "usage", "context_tokens": STATE["tokens"], "limit": 131072, "estimated": False,
                  "session_s": round(time.time() - STATE["activation"], 1)})
            wait(STATE["drop"] if STATE["drop"] > 0 else 3600)  # 時間到就直接關 TCP（沒有關閉框）：App 看到的是斷線
        except OSError:
            pass

    def log_message(self, *args):
        pass


port = int(sys.argv[1]) if len(sys.argv) > 1 else 7893
ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
