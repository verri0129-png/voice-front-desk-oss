#!/usr/bin/env python3
"""link — voice-front-desk 的 server 端（模型所在的 主機）。edge（listener.py）用本機子行程或 `ssh host …` 拉起它。

edge 與 link 之間只有一條 stdin/stdout，一行一個 JSON，所以本機與 ssh 是同一套程式。
edge → link（帶 id 的會回 {"id":…, …}）：
  {"id":1,"cmd":"asr","audio":"<base64 int16 16kHz>"}   → {"id":1,"text":"…"}（Breeze，經 asr-service 的 asr_server.py）
  {"id":2,"cmd":"tts","req":{"cmd":"ping"|"stop"|"speak",…}} → {"id":2,"resp":{…}|null}（轉給 ttsd；speak 會先拉起 ttsd）
  {"id":3,"cmd":"repeat"}                                → 重唸上一段口播（last-brief.txt 在 主機）
  {"id":4,"cmd":"focus_off"}                             → 刪語音焦點、停播（使用者說「關語音」）
link → edge（不帶 id 的事件）：
  {"type":"audio","ep":n,"wav":"<base64 wav>"}  串流模式（--stream）下 ttsd 合成好的一段，edge 自己播
  {"type":"stop","ep":n}                         ttsd 停播（任何來源），edge 丟掉 ep 比 n 小的音訊
  {"type":"subscribed","ep":n}
  {"type":"focus_off"}                           主機 上的語音焦點不見了 → edge 結束；link 隨後也結束
stdin 關閉（edge 結束或 ssh 斷線）→ link 結束。沒有 launchd／KeepAlive，只在語音開著時存在。
"""
from __future__ import annotations

import base64
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import FOCUS, SOCK, STATE, log, ttsd_send  # noqa: E402
from speak_reply import ensure_ttsd  # noqa: E402

ASR_REPO = Path(os.environ.get("VOICE_ASR_REPO", Path.home() / "asr-service"))
_out_lock = threading.Lock()


def emit(obj: dict | str) -> None:
    """obj 可以是 dict，或已經是一行 JSON 的字串（ttsd 的音訊直接轉送，不重新解析約 1 MB 的 base64）。"""
    line = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False) + "\n"
    with _out_lock:
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            os._exit(0)  # edge 不在了


_PUNCT_HELPER = r"""
import sys, json, re
sys.path.insert(0, ".")
import transcribe as T
from rewrite_cloud import load_term_rules
rules = load_term_rules(T.rewrite_settings().terms_file)
print(json.dumps({"prompt": T.STT_INITIAL_PROMPT}), flush=True)
CJK = r"[\u3400-\u9fff]"
for line in sys.stdin:
    t = json.loads(line)["text"]
    t = re.sub(rf"(?<={CJK})\s+(?={CJK})", "，", t)   # Breeze 用空白標停頓 → 逗號
    print(json.dumps({"text": T.rules_rewrite_text(t, rules)}, ensure_ascii=False), flush=True)
"""


class Punct:
    """借用 asr-service 的標點：Breeze 的 initial_prompt＋確定性規則標點與詞庫（不改字，<0.1 秒）。"""

    def __init__(self) -> None:
        self.p = subprocess.Popen([str(ASR_REPO / ".venv" / "bin" / "python"), "-I", "-c", _PUNCT_HELPER],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, cwd=str(ASR_REPO))
        try:
            self.prompt = json.loads(self.p.stdout.readline() or "{}").get("prompt") or ""
        except ValueError:
            self.prompt = ""

    def __call__(self, text: str) -> str:
        if not text or self.p.poll() is not None:
            return text
        try:
            self.p.stdin.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")
            self.p.stdin.flush()
            return json.loads(self.p.stdout.readline() or "{}").get("text") or text
        except (OSError, ValueError):
            return text

    def close(self) -> None:
        self.p.kill()


class Asr:
    """asr_server.py（只載 Breeze），stdin/stdout 一行一個 JSON。"""

    def __init__(self) -> None:
        env = dict(os.environ, VOICE_ASR_BACKENDS="breeze", VOICE_ASR_BACKEND="breeze")
        self.punct = Punct()
        self.p = subprocess.Popen([str(ASR_REPO / ".venv" / "bin" / "python"), "-I", str(ASR_REPO / "asr_server.py")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, env=env, cwd=str(ASR_REPO))

    def __call__(self, pcm_b64: str) -> str:
        req = {"audio": pcm_b64, "fmt": "i2", "language": "zh", "backend": "breeze", "prompt": self.punct.prompt}
        self.p.stdin.write(json.dumps(req) + "\n")
        self.p.stdin.flush()
        out = json.loads(self.p.stdout.readline() or "{}")
        return self.punct((out.get("text") or "").strip())

    def close(self) -> None:
        self.punct.close()
        self.p.kill()


def subscribe_loop() -> None:
    """把 ttsd 的音訊轉給 edge。ttsd 閒置退出或重啟時，等它回來再訂閱一次。
    先收進佇列再由另一條執行緒送出：ssh 慢的時候卡住的是 link，不是 ttsd（ttsd 送訂閱者有 5 秒逾時）。"""
    outq: queue.Queue = queue.Queue()

    def pump() -> None:
        while True:
            emit(outq.get())

    threading.Thread(target=pump, daemon=True).start()
    ensure_ttsd()
    while True:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.connect(str(SOCK))
                s.sendall(b'{"cmd":"subscribe"}\n')
                f = s.makefile("r", encoding="utf-8")
                ack = json.loads(f.readline() or "{}")
                if not ack.get("subscribed"):
                    raise OSError(f"subscribe refused: {ack}")
                outq.put({"type": "subscribed", "ep": ack.get("ep", 0)})
                for line in f:
                    outq.put(line if line.endswith("\n") else line + "\n")
        except (OSError, ValueError):
            pass
        time.sleep(0.5)


def focus_watch() -> None:
    while True:
        if not FOCUS.exists():
            emit({"type": "focus_off"})
            log("link_stop", reason="focus_off")
            os._exit(0)
        time.sleep(1)


def handle(msg: dict, asr: Asr) -> dict | None:
    cmd = msg.get("cmd")
    if cmd == "asr":
        return {"text": asr(msg.get("audio", ""))}
    if cmd == "tts":
        req = msg.get("req") or {}
        if req.get("cmd") == "speak":
            ensure_ttsd()
        return {"resp": ttsd_send(req)}
    if cmd == "repeat":
        try:
            text = (STATE / "last-brief.txt").read_text(encoding="utf-8")
        except OSError:
            text = "還沒有可以重複的內容。"
        ensure_ttsd()
        return {"resp": ttsd_send({"cmd": "speak", "text": text})}
    if cmd == "focus_off":
        FOCUS.unlink(missing_ok=True)
        ttsd_send({"cmd": "stop"})
        log("focus_off_by_voice")
        return {"ok": True}
    return {"error": f"unknown cmd {cmd!r}"}


def main(argv: list[str]) -> int:
    asr = Asr()
    log("link_start", pid=os.getpid(), stream="--stream" in argv)
    threading.Thread(target=focus_watch, daemon=True).start()
    if "--stream" in argv:
        threading.Thread(target=subscribe_loop, daemon=True).start()
    # ASR 一次一句（Breeze 單行程），放自己的執行緒，免得卡住 ping／stop
    asr_lock = threading.Lock()

    def run(msg: dict) -> None:
        try:
            if msg.get("cmd") == "asr":
                with asr_lock:
                    out = handle(msg, asr)
            else:
                out = handle(msg, asr)
        except Exception as e:  # noqa: BLE001
            out = {"error": repr(e)[:200]}
        emit({"id": msg.get("id"), **(out or {})})

    try:
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            threading.Thread(target=run, args=(msg,), daemon=True).start()
    finally:
        asr.close()
        log("link_stop", reason="stdin_closed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
