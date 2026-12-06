#!/usr/bin/env python3
"""listener — voice-front-desk 的 edge 端：使用者面前那台（主機 本機或 遠端機）的收音／聲紋／播放／貼上。

麥克風 → Silero VAD 切出一句 → 聲紋比對（不像本人就丟掉，也擋掉喇叭傳回來的 Qwen3）→ server（link.py）做 Breeze ASR
→ 固定詞（關語音／停／再說一次）處理；其他話講完（停頓 1.2 秒）就直接貼進本機前景的 Claude 視窗送出，
不唸回、不等「送出」（要像對話一樣直接）。正在唸時偵測到本人開口（前 1.2 秒聲紋過門檻）就停播。
開啟只能打字（voicectl on）；關閉可打字也可說「關語音」。沒人說話時保持開著；主機 的語音焦點消失就結束。

server 與音訊輸出可換：
  --server local（預設）     本機子行程跑 link.py
  --server "ssh host"          ssh 到 主機 跑 link.py（主機 路徑：VOICE_REMOTE_PY、VOICE_REMOTE_REPO）
  --audio local|stream       local＝主機 的 ttsd 自己 afplay；stream＝ttsd 把 wav 串來 edge 播。預設：ssh→stream、local→local
  --wav FILE                 用音檔代替麥克風（測試；跑完就結束）
門檻：VOICE_SPK_THRESHOLD（預設 0.45，原 0.5，首次錄製：本人 2–3 秒片段最低 0.66、TTS 最高 0.26）。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inject  # noqa: E402
import voiceprint as vp  # noqa: E402
from common import STATE, VENV_PY, log  # noqa: E402

SR = 16000
THRESH = float(os.environ.get("VOICE_SPK_THRESHOLD", "0.45"))  # 使用者要求從 0.5 降（遠端機 上本人常落在 0.47–0.49）
# 口播中只有回音 0.10–0.29（ 遠端機 喇叭實測），你邊講+回音約 0.46，0.45 要等到第 5 秒才過
BARGE_THRESH = float(os.environ.get("VOICE_BARGE_THRESHOLD", "0.35"))
BARGE_MAX_S = 5.0                     # 開口超過這麼久還沒判定是你，就不再為插話比對（省 CPU）
REMOTE_PY = os.environ.get("VOICE_REMOTE_PY", "~/.local/state/voice-front-desk/venv/bin/python")
REMOTE_REPO = os.environ.get("VOICE_REMOTE_REPO", "~/projects/my-project")
PID = STATE / "listener.pid"
EDGE_STATUS = STATE / "edge-status.json"   # 給選單列燈號看：starting／on／off ＋ pid
_PUNCT = re.compile(r"[\s，。！？、,.!?：:；;「」\"'…~～]+")


def server_cmd(server: str, stream: bool) -> list[str]:
    extra = ["--stream"] if stream else []
    if server == "local":
        return [str(VENV_PY), "-I", str(Path(__file__).resolve().parent / "link.py"), *extra]
    parts = shlex.split(server)
    if len(parts) < 2 or parts[0] != "ssh":
        raise SystemExit(f"--server 只接受 local 或 'ssh HOST'：{server!r}")
    remote = " ".join([REMOTE_PY, "-I", f"{REMOTE_REPO}/voice-front-desk/link.py", *extra])
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            *parts[1:], remote]


class Link:
    """跟 link.py 的一條管線。call 等對應 id 的回應；不帶 id 的事件交給 on_event。"""

    def __init__(self, cmd: list[str], on_event) -> None:
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.on_event = on_event
        self.lock = threading.Lock()
        self.next_id = 0
        self.pending: dict[int, list] = {}
        self.closed = threading.Event()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            slot = self.pending.pop(msg.get("id"), None) if "id" in msg else None
            if slot is not None:
                slot[1] = msg
                slot[0].set()
            elif "id" not in msg:
                self.on_event(msg)
        self.closed.set()
        for slot in list(self.pending.values()):
            slot[0].set()
        self.on_event({"type": "link_closed"})

    def call(self, cmd: str, timeout: float = 5, **kw) -> dict | None:
        if self.closed.is_set():
            return None
        slot = [threading.Event(), None]
        with self.lock:
            self.next_id += 1
            i = self.next_id
            self.pending[i] = slot
            try:
                self.p.stdin.write(json.dumps({"id": i, "cmd": cmd, **kw}, ensure_ascii=False) + "\n")
                self.p.stdin.flush()
            except (OSError, ValueError):
                self.pending.pop(i, None)
                return None
        if not slot[0].wait(timeout):
            self.pending.pop(i, None)
            return None
        return slot[1]

    def close(self) -> None:
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(3)
        except subprocess.TimeoutExpired:
            self.p.kill()


class Player:
    """串流模式下在 edge 播 ttsd 送來的 wav。ep 比 min_ep 小的（已被停掉的）一律丟掉。"""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.min_ep = 0
        self.seen_ep = 0
        self.proc: subprocess.Popen | None = None
        self.last_active = 0.0                  # 最後一次在播的時間（學聲紋時避開有回音的句子）
        threading.Thread(target=self._worker, daemon=True).start()

    def feed(self, ep: int, wav: bytes) -> None:
        self.seen_ep = max(self.seen_ep, ep)
        if ep >= self.min_ep:
            self.q.put((ep, wav))

    def stop(self, ep: int | None = None) -> None:
        # 本機先停：ttsd 停一次 epoch 至少 +1，所以 seen_ep+1 不會擋到停之後的新音訊
        self.min_ep = max(self.min_ep, self.seen_ep + 1 if ep is None else ep)
        self.seen_ep = max(self.seen_ep, self.min_ep)
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        p = self.proc
        if p and p.poll() is None:
            p.kill()

    def busy(self) -> bool:
        p = self.proc
        return (p is not None and p.poll() is None) or not self.q.empty()

    def _worker(self) -> None:
        while True:
            ep, wav = self.q.get()
            if ep < self.min_ep:
                continue
            with tempfile.NamedTemporaryFile(prefix="edge-", suffix=".wav", delete=False) as f:
                f.write(wav)
            try:
                self.proc = subprocess.Popen(["/usr/bin/afplay", f.name])
                if ep < self.min_ep:            # stop 剛好落在取出與 Popen 之間
                    self.proc.kill()
                log("edge_play", ep=ep, bytes=len(wav))
                self.proc.wait()
            finally:
                self.proc = None
                self.last_active = time.time()
                Path(f.name).unlink(missing_ok=True)


OFF_WORDS = ("關語音", "關閉語音", "語音關閉", "關掉語音", "把語音關掉")
STOP_WORDS = ("停", "停止", "等一下", "安靜")
REPEAT_WORDS = ("再說一次", "再講一次", "重複一次")
# 講的話先一段段貼進輸入框不送出，說「送出」才按 Enter（單獨說或句尾說都算）
SEND_WORDS = ("送出",)              # 只認「…」：enter 常被辨識成 and（ 使用者改規則）
NEWLINE_WORDS = ("換行", "下一行")
SHORT_CMD_MAX_S = 1.6                 # 這麼短的聲音聲紋不準：辨識出是指令就不看聲紋（當時沒在播口播才行）
CLEAR_WORDS = ("取消", "清除", "全部清除", "清掉", "刪掉重來")


class Edge:
    def __init__(self, server: str, stream: bool, print_vec: np.ndarray) -> None:
        self.v = print_vec
        self.player = Player() if stream else None
        self.done = threading.Event()
        self.draft = False                       # 輸入框裡有還沒送出的語音文字
        self.link = Link(server_cmd(server, stream), self.on_event)

    def on_event(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "audio" and self.player:
            self.player.feed(int(msg.get("ep", 0)), base64.b64decode(msg.get("wav", "")))
        elif t in ("stop", "subscribed") and self.player:
            ep = int(msg.get("ep", 0))
            if t == "stop":
                self.player.stop(ep)
            else:                               # 新訂閱＝可能是重啟過的 ttsd，epoch 從 0 重來
                self.player.min_ep = self.player.seen_ep = ep
        elif t in ("focus_off", "link_closed"):
            log("listener_stop", reason=t)
            status("🔴 語音已關閉，這個視窗可以關掉", title="🔴 語音已關閉", notify="語音已關閉")
            self.done.set()

    def tts(self, req: dict, timeout: float = 5) -> dict | None:
        out = self.link.call("tts", timeout=timeout, req=req)
        return out and out.get("resp")

    def stop_audio(self) -> None:
        if self.player:
            self.player.stop()
        self.tts({"cmd": "stop"})

    def say(self, text: str) -> None:
        self.tts({"cmd": "speak", "text": text}, timeout=95)  # 第一次可能要等 ttsd 冷啟動

    def tts_busy(self) -> bool:
        if self.player and self.player.busy():
            return True
        st = self.tts({"cmd": "ping"}, timeout=1)
        return bool(st and st.get("busy"))

    def asr(self, seg: np.ndarray) -> str:
        pcm = (np.clip(seg, -1, 1) * 32767).astype("<i2").tobytes()
        out = self.link.call("asr", timeout=60, audio=base64.b64encode(pcm).decode())
        return (out or {}).get("text", "").strip()

    def echo_possible(self, dur: float) -> bool:
        """這句講的期間有沒有可能在播口播（有就不拿來學聲紋）。"""
        if self.player:
            return self.player.busy() or time.time() - self.player.last_active < dur + 1.5
        return self.tts_busy()

    def handle(self, seg: np.ndarray) -> None:
        dur = len(seg) / SR
        score = float(vp.embed(seg) @ self.v)
        short_cmd, pre_text = False, None
        if score < THRESH and dur < SHORT_CMD_MAX_S and not self.echo_possible(dur):
            # 一兩個字（「送出」約 0.7 秒）聲紋分數不準（本人 0.26–0.33），先辨識：是指令就照做
            pre_text = self.asr(seg)
            t = _PUNCT.sub("", pre_text).lower()
            short_cmd = t in SEND_WORDS or t in CLEAR_WORDS or t in STOP_WORDS or t in OFF_WORDS or t in NEWLINE_WORDS
            if short_cmd:
                log("short_command", score=round(score, 3), dur=round(dur, 2), text=t)
        if score < THRESH and not short_cmd:
            log("ignored_not_owner", score=round(score, 3), dur=round(dur, 2))
            if dur >= 1.0:  # 回音（我自己唸的）多半 < 0.3；介於中間的多半是你，但跟聲紋不夠像
                why = "喇叭的聲音，不是你" if score < 0.3 else "像你但不夠確定，沒送出，請再講一次"
                status(f"   （{why}；相似度 {score:.2f}，門檻 {THRESH}）")
            return
        t0 = time.time()
        learnable = score >= vp.LEARN_MIN_SCORE and not self.echo_possible(dur)
        text = pre_text if pre_text is not None else self.asr(seg)
        norm = _PUNCT.sub("", text)
        log("heard", score=round(score, 3), dur=round(dur, 2), asr_s=round(time.time() - t0, 2), text=text)
        if not norm:
            return
        if norm in OFF_WORDS:                       # 關閉可以用說的；開啟只能打字
            self.stop_audio()
            self.say("語音關閉。")
            deadline = time.time() + 8              # 串流模式要等這句在 edge 播完，焦點一刪 link 就斷
            time.sleep(0.5)
            while time.time() < deadline and self.tts_busy():
                time.sleep(0.2)
            self.link.call("focus_off")
            return
        if norm in STOP_WORDS:
            self.stop_audio()
            return
        if norm in REPEAT_WORDS:
            self.link.call("repeat", timeout=95)
            return
        if norm.lower() in CLEAR_WORDS:
            if inject.clear():
                self.draft = False
                status("🗑  輸入框已清除")
            return
        if norm in NEWLINE_WORDS:                   # 單獨說「換行」：輸入框斷行（貼 \n 不會送出）
            if inject.send("\n", submit=False):
                self.draft = True
                status("↵  換行")
            return
        newline = False
        for w in NEWLINE_WORDS:                     # 句尾說「換行」：這段後面斷行
            if norm.endswith(w):
                text = re.sub(rf"[\s，,。.]*{re.escape(w)}[\s。.!！]*$", "", text).strip()
                newline = True
                break
        submit = False
        low = norm.lower()
        for w in SEND_WORDS:                        # 整句就是送出詞，或句尾帶送出詞
            if low.endswith(w):
                submit = True
                text = re.sub(rf"[\s，,。.]*{re.escape(w)}[\s。.!！]*$", "", text, flags=re.I).strip()
                break
        if submit and not text:
            if inject.press_enter():
                log("sent", text="(enter)", total_s=round(time.time() - t0, 2))
                status("✅ 已送出")
                self.draft = False
            else:
                status(f"❌ 沒送出（{inject.APP} 不在前面）", notify="語音沒送出")
            return
        self.stop_audio()                           # 你開口講新話，上一段口播就不用再唸
        # 標記語音輸入（可能有辨識錯字，Claude 依上下文理解）；同一則的後續段落只接空白
        msg = text if self.draft else f"🎙️ {text}"
        if newline:
            msg += "\n"
        if inject.send(msg, submit=submit):
            self.draft = not submit
            log("sent" if submit else "drafted", text=text, total_s=round(time.time() - t0, 2))
            status(f"✅ 已送出：{text}" if submit else f"✏️  已放進輸入框（說「送出」才送）：{text}")
            if learnable:
                new = vp.learn(seg, score, self.v)
                if new is not None:
                    self.v = new
                    status("   （聲紋已用你最近講的話更新）")
        else:
            log("send_failed", app=inject.APP)
            status(f"❌ 沒送出（{inject.APP} 不在前面）：{text}", notify="語音沒送出")
            self.say(f"沒送出去，{inject.APP} 視窗不在前面。")


def status(line: str, title: str | None = None, notify: str | None = None) -> None:
    """讓人看得出語音開著沒：終端機印一行、改視窗標題、必要時發系統通知。"""
    try:
        if title:
            sys.stdout.write(f"\033]0;{title}\007")
        print(f"{time.strftime('%H:%M:%S')}  {line}", flush=True)
    except (OSError, ValueError):
        pass
    if notify and not os.environ.get("VOICE_INJECT_DRY_RUN"):
        subprocess.Popen(["/usr/bin/osascript", "-e", f'display notification "{notify}" with title "語音"'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def set_edge_status(state: str) -> None:
    try:
        EDGE_STATUS.write_text(json.dumps({"state": state, "pid": os.getpid(),
                                           "t": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
    except OSError:
        pass


def mic_frames(win: int, q: queue.Queue):
    import sounddevice as sd
    return sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=win,
                          callback=lambda d, *_: q.put(d[:, 0].copy()))


def wav_frames(path: str, win: int, q: queue.Queue, end: threading.Event) -> None:
    import wave
    try:
        with wave.open(path, "rb") as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
                raise ValueError("要 16kHz mono int16")
            a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float32") / 32768
        a = np.concatenate([a, np.zeros(int(2 * SR), dtype="float32")])  # 尾端補靜音讓 VAD 收句
        for i in range(0, len(a), win):
            q.put(a[i:i + win])
            time.sleep(win / SR)
    except Exception as e:  # noqa: BLE001
        log("listener_error", error=f"--wav {path}: {e!r}"[:200])
    finally:
        end.set()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=os.environ.get("VOICE_SERVER", "local"))
    ap.add_argument("--audio", choices=("local", "stream"), default=os.environ.get("VOICE_AUDIO"))
    ap.add_argument("--wav")
    args = ap.parse_args(argv)
    stream = (args.audio or ("local" if args.server == "local" else "stream")) == "stream"

    import sherpa_onnx
    STATE.mkdir(parents=True, exist_ok=True)
    PID.write_text(str(os.getpid()))
    set_edge_status("starting")
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(STATE / "models" / "silero_vad.onnx")
    cfg.silero_vad.min_silence_duration = 1.2   # 停頓 1.2 秒就把這段字放進輸入框（不送出，說「enter」才送）
    cfg.silero_vad.min_speech_duration = 0.3
    cfg.silero_vad.max_speech_duration = 30
    cfg.sample_rate = SR
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
    win = cfg.silero_vad.window_size
    edge = Edge(args.server, stream, np.load(vp.PRINT))
    q: queue.Queue = queue.Queue()
    work: queue.Queue = queue.Queue()

    def worker() -> None:
        while True:
            seg = work.get()
            try:
                edge.handle(seg)
            except Exception as e:  # noqa: BLE001
                log("listener_error", error=repr(e)[:200])
            finally:
                work.task_done()

    threading.Thread(target=worker, daemon=True).start()
    log("listener_start", pid=os.getpid(), threshold=THRESH, server=args.server, stream=stream)
    status("🟢 語音開啟中：直接講話，說「關語音」關閉", title="🟢 語音開啟中", notify="語音開啟中")
    wav_end = threading.Event()
    if args.wav:
        threading.Thread(target=wav_frames, args=(args.wav, win, q, wav_end), daemon=True).start()
        source = None
    else:
        source = mic_frames(win, q)
        source.start()
    set_edge_status("on")
    speech_buf: list[np.ndarray] = []
    barged = False
    next_check = int(0.8 * SR)
    barge_scores: list[float] = []
    buf = np.zeros(0, dtype="float32")
    try:
        while not edge.done.is_set():
            if wav_end.is_set() and q.empty():
                work.join()
                return 0
            try:
                buf = np.concatenate([buf, q.get(timeout=1)])
            except queue.Empty:
                continue
            while len(buf) >= win:
                frame, buf = buf[:win], buf[win:]
                vad.accept_waveform(frame)
                if vad.is_speech_detected():
                    speech_buf.append(frame)
                    n = len(speech_buf) * win
                    if not barged and n >= next_check and n <= BARGE_MAX_S * SR:
                        # 0.8 秒起每 0.4 秒用最近 1.6 秒再比一次：口播回音混進來時第一次常比不過
                        next_check = n + int(0.4 * SR)
                        if edge.tts_busy():
                            recent = np.concatenate(speech_buf)[-int(1.6 * SR):]
                            s = float(vp.embed(recent) @ edge.v)
                            barge_scores.append(round(s, 2))
                            if s >= BARGE_THRESH:
                                barged = True
                                edge.stop_audio()
                                log("barge_in", score=round(s, 3), after_s=round(n / SR, 2), checks=barge_scores)
                else:
                    if barge_scores and not barged:
                        log("barge_miss", checks=barge_scores)
                    speech_buf, barged, next_check, barge_scores = [], False, int(0.8 * SR), []
                while not vad.empty():
                    work.put(np.array(vad.front.samples, dtype="float32"))
                    vad.pop()
        return 0
    finally:
        set_edge_status("off")
        if source is not None:
            source.stop()
        edge.link.close()


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    finally:
        PID.unlink(missing_ok=True)
