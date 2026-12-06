#!/usr/bin/env python3
"""互動版 claude 的測試替身（在 pty 裡跑）。行為照實測的真 claude：
- 資料夾沒有 .trusted 時先畫「信任這個資料夾」，游標預設在 No, exit；收到 ESC[B 再 Enter 才繼續，直接 Enter 就結束（碼 1）。
- 寫 session 紀錄 $FAKE_TUI_SESSIONS/<pid>.json（sessionId、name、bridgeSessionId、status）。
- 收 bracketed paste，下一個 Enter 時把整段當一則訊息記到 $FAKE_TUI_LOG。
- 收到 "/exit" 加 Enter 就結束。
每次啟動把 argv、cwd、環境裡 CLAUDE 開頭的變數記到 $FAKE_TUI_LOG。
"""
import json, os, sys, termios, time, tty, uuid

LOG = os.environ["FAKE_TUI_LOG"]
SESS = os.environ["FAKE_TUI_SESSIONS"]


def log(**kw):
    with open(LOG, "a") as f:
        f.write(json.dumps({"pid": os.getpid(), **kw}, ensure_ascii=False) + "\n")


def out(s):
    os.write(1, s.encode())


def getc():
    b = os.read(0, 1)
    if not b:
        sys.exit(0)
    return b


def main():
    a = sys.argv[1:]
    log(event="start", argv=a, cwd=os.getcwd(), claude_env=sorted(k for k in os.environ if k.startswith("CLAUDE")))
    tty.setraw(0)
    if not os.path.exists(".trusted"):
        out("Accessing workspace:\r\nQuick safety check: Is this a project you created or one you trust?\r\n"
            "\x1b[1m❯ No, exit\x1b[0m\r\n  Yes, I trust this folder\r\n\r\nEnter to confirm · Esc to cancel\r\n")
        # 真 claude 畫完會再重畫一次，太早按的鍵被蓋掉（實測主機一畫面就按，游標被拉回 No）
        time.sleep(0.4)
        termios.tcflush(0, termios.TCIFLUSH)
        out("\x1b[1m❯ No, exit\x1b[0m\r\n  Yes, I trust this folder\r\n")
        pos = 0
        while True:
            c = getc()
            if c == b"\x1b":
                if getc() == b"[" and getc() == b"B":
                    pos = 1
                    out("  No, exit\r\n\x1b[1m❯ Yes, I trust this folder\x1b[0m\r\n")
            elif c == b"\r":
                if pos == 0:
                    log(event="trust_refused")
                    sys.exit(1)
                open(".trusted", "w").close()
                break
    sid = a[a.index("--resume") + 1] if "--resume" in a else str(uuid.uuid4())
    rec = {"pid": os.getpid(), "sessionId": sid, "cwd": os.getcwd(), "name": f"Mac·{os.path.basename(os.getcwd())}",
           "bridgeSessionId": "session_fake" + sid[:8], "status": "idle", "entrypoint": "cli"}
    with open(f"{SESS}/{os.getpid()}.json", "w") as f:
        json.dump(rec, f)
    out("❯ \r\n")
    buf, pasted, line = bytearray(), None, bytearray()
    while True:
        c = getc()
        buf += c
        if buf.endswith(b"\x1b[200~"):
            line, buf = bytearray(), bytearray()
            pasted = bytearray()
            continue
        if pasted is not None:
            if buf.endswith(b"\x1b[201~"):
                pasted += buf[:-6]
                buf = bytearray()
                line = pasted
                pasted = None
            continue
        if c == b"\r":
            msg = (bytes(line) + bytes(buf[:-1])).decode()
            buf, line = bytearray(), bytearray()
            if msg.strip() == "/exit":
                log(event="exit")
                os.remove(f"{SESS}/{os.getpid()}.json")
                sys.exit(0)
            log(event="message", sid=sid, text=msg)
            if msg == "SCRIPT:box":  # 真 claude 的 AskUserQuestion 框（實測）：按數字鍵直接選，不用 Enter
                out("\x1b[1m ☐ 水果\x1b[0m\r\n要吃哪個？\r\n\x1b[1m❯\x1b[1C1.\x1b[1C蘋果\x1b[0m\r\n  2.\x1b[1C香蕉\r\n"
                    "Enter to select · ↑/↓ to navigate · Esc to cancel\r\n")
                while True:
                    c = getc()
                    if c in b"123456789":
                        log(event="choice", sid=sid, option=c.decode())
                        out("⏺ 你選了 " + c.decode() + "\r\n" + "\x1b[2K✻ working…\r\n" * 200)
                        break
                    if c == b"\x1b":  # 框開著時的貼上：真 claude 會把它當選項框的按鍵，記下來讓測試抓
                        log(event="paste_into_box", sid=sid)
                continue
            if msg == "SCRIPT:archive":  # 真 claude 被 App 封存時印這行、程序不結束（實測）
                out("Remote Control disconnected: this session was archived from another device or app (code 4090)\r\n")
                continue
            out("● 收到\r\n")


main()
