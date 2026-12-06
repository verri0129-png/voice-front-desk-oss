#!/usr/bin/env python3
"""voicectl — 語音開關（由 Claude 代使用者執行）。開啟只能打字跟 Claude 說；關閉可打字或對麥克風說「關語音」。

  voicectl.py on [SESSION_ID] [--where remote]
                                設語音焦點（預設 $CLAUDE_CODE_SESSION_ID）並啟動收音；同時只有一個 session 會唸。
                                --where：在哪台聽和播（預設 local＝主機）；非 local 時 主機 不 afplay，edge 斷線就丟掉不唸。
                                非 local 時 ssh 到該機，在終端機視窗開 edge.command（終端機才拿得到麥克風）
  voicectl.py off               取消焦點並停止播放
  voicectl.py stop              只停止正在播的
  voicectl.py say <文字>         直接唸一段（測試）
  voicectl.py status            焦點、ttsd 狀態
  voicectl.py quit              關掉 ttsd（釋放約 2.6 GB）
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import subprocess  # noqa: E402
from common import FOCUS, STATE, VENV_PY, focus_session, log, ttsd_send  # noqa: E402
from speak_reply import ensure_ttsd  # noqa: E402


def listener_alive() -> bool:
    try:
        os.kill(int((STATE / "listener.pid").read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def start_listener() -> str:
    """收音迴圈：focus.json 存在時才跑；off 刪掉 focus 後它 1 秒內自己結束。"""
    if listener_alive():
        return "already running"
    if not VENV_PY.exists():
        return "venv missing"
    with open(STATE / "listener.log", "a") as out:
        subprocess.Popen([str(VENV_PY), "-I", str(Path(__file__).resolve().parent / "listener.py")],
                         stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True)
    return "started"


def start_edge(where: str) -> str:
    """ssh 到 edge 機開終端機跑 edge.command；edge 機要有 venv、models、聲紋（見 README）。"""
    repo = os.environ.get("VOICE_EDGE_REPO", "~/projects/my-project")
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", where,
                            f"open -a Terminal {repo}/voice-front-desk/edge.command"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"edge start failed: {e!r}"
    return "started on " + where if r.returncode == 0 else f"edge start failed: {r.stderr.strip()[:200]}"


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "on":
        rest = argv[1:]
        where = "local"
        if "--where" in rest:
            i = rest.index("--where")
            if i + 1 >= len(rest):
                print("--where 要接機器名稱", file=sys.stderr)
                return 2
            where = rest[i + 1]
            del rest[i:i + 2]
        sid = rest[0] if rest else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        if not sid:
            print("no session id", file=sys.stderr)
            return 2
        STATE.mkdir(parents=True, exist_ok=True)
        FOCUS.write_text(json.dumps({"session_id": sid, "where": where,
                                     "set_at": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
        log("focus_on", session=sid, where=where)
        listener = start_listener() if where == "local" else start_edge(where)
        print(f"voice focus → {sid} @ {where}; listener {listener}")
    elif cmd == "off":
        FOCUS.unlink(missing_ok=True)
        ttsd_send({"cmd": "stop"})
        log("focus_off")
        print("voice off")
    elif cmd == "stop":
        print(ttsd_send({"cmd": "stop"}) or "ttsd not running")
    elif cmd == "say":
        if not ensure_ttsd():
            print("ttsd failed to start", file=sys.stderr)
            return 1
        print(ttsd_send({"cmd": "speak", "text": " ".join(argv[1:])}))
    elif cmd == "quit":
        print(ttsd_send({"cmd": "quit"}) or "ttsd not running")
    elif cmd == "status":
        print(json.dumps({"focus": focus_session(), "ttsd": ttsd_send({"cmd": "ping"}),
                          "listener": listener_alive()}, ensure_ascii=False))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
