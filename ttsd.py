#!/usr/bin/env python3
"""ttsd — voice-front-desk 的 TTS 常駐程式（用時才啟動、閒置自動退出）。在 ~/.local/state/voice-front-desk/venv 跑。

引擎：Qwen3-TTS-12Hz-0.6B-Base-8bit（temperature 0.5），複製固定參考音鎖住音色；聲音由 common.tts_voice 決定
（STATE/tts.json 的 voice，預設 voice03 知性）。改設定要重啟 ttsd（quit）。
保險：每段 max_tokens＝ceil(12.5×(0.45×字數＋2))；音檔長度碰到上限＝失控 → 換種子重試 1 次 → 仍失控就跳過並記 log。
協定（unix socket，一行 JSON）：
  {"cmd":"speak","text":"…"}  加進播放佇列（同一 epoch 依序唸）
  {"cmd":"stop"}              停掉正在播的、清空佇列（epoch+1）
  {"cmd":"ping"} / {"cmd":"quit"}
  {"cmd":"subscribe"}         連線不關，之後收到 {"type":"audio","ep":n,"wav":b64} 與 {"type":"stop","ep":n}（link.py 轉給 edge）
輸出端：有訂閱者就把 wav 串給訂閱者（不 afplay），並等這段的播放長度再送下一段；沒有訂閱者時，
語音焦點的 where 是 local（預設）才 afplay，否則丟掉（edge 斷線時不讓 主機 喇叭在沒人的地方唸）。
閒置（沒有請求也沒在播）超過 VOICE_TTSD_IDLE_S（預設 14400＝4 小時）自動退出；同時只允許一個實例（flock）。
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import queue
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (REFS, SOCK, STATE, TTS_MODEL, TTS_TEMPERATURE, VOICES, focus_where, log, tts_text,  # noqa: E402
                    max_audio_s, max_tokens, split_chunks, tts_voice)

IDLE_S = float(os.environ.get("VOICE_TTSD_IDLE_S", "14400"))

epoch = 0
epoch_lock = threading.Lock()
synth_q: queue.Queue = queue.Queue()
play_q: queue.Queue = queue.Queue()
last_activity = time.time()
player: subprocess.Popen | None = None
synthesizing = False
remote_until = 0.0                    # 串流給 edge 的那段預計播完的時間（含 REMOTE_LAG_S），改動都在 epoch_lock 內
REMOTE_LAG_S = 1.0                    # edge 開始播的延遲（ssh 傳輸＋afplay 啟動），只算進 busy，不拖慢下一段
subscribers: list[socket.socket] = []
subs_lock = threading.Lock()


def is_busy() -> bool:
    p = player
    return (synthesizing or (p is not None and p.poll() is None) or time.time() < remote_until
            or not synth_q.empty() or not play_q.empty())


def touch() -> None:
    global last_activity
    last_activity = time.time()


def current_epoch() -> int:
    with epoch_lock:
        return epoch


def broadcast(msg: dict) -> int:
    """送給所有訂閱者，送不出去的（edge 已斷線）移除；回傳送達數。"""
    line = (json.dumps(msg) + "\n").encode()
    with subs_lock:
        if subscribers:  # 對方關掉的連線會變成可讀（EOF），先清掉
            readable, _, _ = select.select(subscribers, [], [], 0)
            for s in readable:
                try:
                    dead = s.recv(1, socket.MSG_PEEK) == b""
                except OSError:
                    dead = True
                if dead:
                    subscribers.remove(s)
                    s.close()
        for s in list(subscribers):
            try:
                s.sendall(line)
            except OSError:
                subscribers.remove(s)
                s.close()
        return len(subscribers)


def stop_all() -> None:
    global epoch, remote_until
    with epoch_lock:
        epoch += 1
        ep = epoch
        remote_until = 0.0
    broadcast({"type": "stop", "ep": ep})
    for q in (synth_q, play_q):
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if q is play_q:
                Path(item[1]).unlink(missing_ok=True)
    p = player
    if p and p.poll() is None:
        p.kill()


class Engine:
    """Qwen3 ＋ 所選聲音的參考音；synth(文字, 種子) → float32 音訊。"""

    def __init__(self, voice: str) -> None:
        import mlx.core as mx
        from mlx_audio.tts.utils import load_model
        self.mx = mx
        ref_file, self.ref_text = VOICES[voice]
        self.ref = str(REFS / ref_file)
        self.model = load_model(TTS_MODEL)
        self.sr = int(getattr(self.model, "sample_rate", 24000) or 24000)
        mx.set_cache_limit(2048 * 1024 * 1024)

    def synth(self, text: str, seed: int):
        import numpy as np
        self.mx.random.seed(seed)
        gen = self.model.generate(text=text, ref_audio=self.ref, ref_text=self.ref_text, lang_code="chinese",
                                  max_tokens=max_tokens(text), temperature=TTS_TEMPERATURE)
        parts = [np.array(r.audio, dtype=np.float32).reshape(-1) for r in gen]
        return np.concatenate(parts) if parts else np.zeros(0, dtype="float32")


def synth_worker(voice: str) -> None:
    """載入、暖機、生成都在這條執行緒（MLX 的 GPU stream 綁執行緒）。socket 先開，載入期間進來的 speak 先排隊。"""
    global synthesizing
    t0 = time.time()
    try:
        engine = Engine(voice)
        engine.synth("好。", 1)  # 暖機：第一次生成要編譯，別讓使用者的第一句等
    except Exception as e:  # noqa: BLE001  載不起來就退出，下次 ensure_ttsd 重拉
        log("ttsd_load_failed", error=repr(e)[:200], voice=voice)
        os._exit(1)
    log("ttsd_start", load_s=round(time.time() - t0, 2), pid=os.getpid(), model=TTS_MODEL, voice=voice)
    while True:
        ep, chunk = synth_q.get()
        if ep != current_epoch():
            continue
        synthesizing = True
        try:
            _synth_one(engine, ep, chunk)
        except Exception as e:  # noqa: BLE001  一段出錯只跳過這段，執行緒不能死（ping 仍會回 ok）
            log("synth_error", chars=len(chunk), error=repr(e)[:200])
        finally:
            synthesizing = False
            touch()


# 句尾補字：Qwen3 常在最後一個字念到一半就停（18 句有 12 句）。句尾偷加「…」讓真正的最後一個字不是最後，
# 念完從「…」前面的停頓切掉 → 18 句只剩 1 句（實測，Breeze-ASR 驗 17/18 字完全相同）
FILLER = "好。"


def cut_filler(a, sr: int):
    """切在最後 1.5 秒內最後一段 ≥120 ms 停頓的中間；找不到回 None。"""
    import numpy as np
    hop = int(0.02 * sr)
    n = a.size // hop
    if n < 10:
        return None
    rms = np.sqrt((a[: n * hop].reshape(n, hop) ** 2).mean(1))
    best, run = None, 0
    for i in range(max(0, n - 75), n):
        run = run + 1 if rms[i] < 0.006 else 0
        if run >= 6:
            best = i - run // 2
    return a[: best * hop] if best else None


TARGET_RMS = 0.18                     # 播放音量（有聲部分 RMS）；使用者嫌小聲／大聲就調這個（ 嫌複製聲音比原聲小：0.1 → 0.18）
SOFT_KNEE = 0.7                       # 超過這個振幅的峰值軟壓縮（不硬切），讓峰值高的聲音也能放大


def clean_tail(a, sr: int):
    """結尾處理：Qwen3 常在最後一點音量還很大時就停（5 句裡 2 句），喇叭會「啪」一聲
    → 最後 30 ms 淡出，再補 120 ms 靜音。（試過切掉「靜音後的短尾音」，會把句尾弱音節一起切掉，放棄）"""
    import numpy as np
    a = a.astype("float32", copy=True)
    # 開頭雜音：Qwen3 每段開頭都先生出一樣的 ~150 ms 悶聲（400–1000 Hz，使用者聽起來像「噗」／放屁聲），
    # 接著約 0.4 秒靜音才開始念。前 0.5 秒內找到 ≥100 ms 的靜音就把它之前全部切掉，再把靜音縮到 40 ms。
    hop = int(0.02 * sr)
    n = min(a.size // hop, 25)
    if n:
        rms = np.sqrt((a[: n * hop].reshape(n, hop) ** 2).mean(1))
        run = 0
        for i in range(n):
            run = run + 1 if rms[i] < 0.002 else 0
            if run >= 5:
                j = i
                while j < a.size // hop and np.sqrt((a[j * hop:(j + 1) * hop] ** 2).mean()) < 0.002:
                    j += 1
                a = a[max(j - 2, 0) * hop:]
                break
    k = min(int(0.01 * sr), a.size)
    if k:
        a[:k] *= np.linspace(0, 1, k, dtype="float32")
    # 音量統一：有聲部分 RMS 調到 TARGET_RMS（voicebase 參考音小聲，輸出只有 0.035，別的聲音約 0.1），峰值軟壓縮在 0.97 以內
    voiced = a[np.abs(a) > 0.005]
    if voiced.size:
        g = TARGET_RMS / (float(np.sqrt((voiced ** 2).mean())) + 1e-9)
        g = min(g, 1.6 / (float(np.abs(a).max()) + 1e-9), 8.0)  # 峰值最多到 1.6，下面軟壓回 1 以內
        a *= g
        over = np.abs(a) > SOFT_KNEE
        a[over] = np.sign(a[over]) * (SOFT_KNEE + (1 - SOFT_KNEE) * np.tanh((np.abs(a[over]) - SOFT_KNEE) / (1 - SOFT_KNEE)))
        a *= 0.97
    k = min(int(0.03 * sr), a.size)
    if k:
        a[-k:] *= np.linspace(1, 0, k, dtype="float32")
    return np.concatenate([a, np.zeros(int(0.12 * sr), dtype="float32")])


def _synth_one(engine: Engine, ep, chunk) -> None:
    import numpy as np
    sr = engine.sr
    cap_s = max_audio_s(chunk)
    audio = None
    for attempt in range(2):
        t0 = time.time()
        seed = int(time.time() * 1000) % 2**31 + attempt
        a = cut_filler(engine.synth(tts_text(chunk) + FILLER, seed), sr) if attempt == 0 else None
        if a is None:                       # 找不到「好」前面的停頓：不加尾字重念，免得把「好」念出來
            a = engine.synth(tts_text(chunk), seed)
        dur = a.size / sr
        if dur and dur < cap_s * 0.95:
            audio = a
            log("synth", chars=len(chunk), audio_s=round(dur, 2), synth_s=round(time.time() - t0, 2), attempt=attempt)
            break
        log("runaway", chars=len(chunk), audio_s=round(dur, 2), cap_s=round(cap_s, 2), attempt=attempt)
    if audio is None or ep != current_epoch():
        return
    audio = clean_tail(audio, sr)
    f = tempfile.NamedTemporaryFile(prefix="ttsd-", suffix=".wav", delete=False)
    with wave.open(f, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
    play_q.put((ep, f.name))


def play_worker() -> None:
    global player, remote_until
    while True:
        ep, path = play_q.get()
        try:
            if ep != current_epoch():
                continue
            data = Path(path).read_bytes()
            if broadcast({"type": "audio", "ep": ep, "wav": base64.b64encode(data).decode()}):
                with wave.open(path, "rb") as w:
                    dur = w.getnframes() / w.getframerate()
                end = time.time() + dur
                with epoch_lock:
                    if ep == epoch:
                        remote_until = end + REMOTE_LAG_S
                while time.time() < end and ep == current_epoch():
                    time.sleep(0.05)
                touch()
            elif focus_where() == "local":
                player = subprocess.Popen(["/usr/bin/afplay", path])
                player.wait()
                touch()
            else:
                log("no_edge_drop", ep=ep)
        finally:
            player = None
            Path(path).unlink(missing_ok=True)


def handle(req: dict) -> dict:
    cmd = req.get("cmd")
    if cmd == "speak":
        touch()
        ep = current_epoch()
        chunks = split_chunks(str(req.get("text", "")))
        for c in chunks:
            synth_q.put((ep, c))
        return {"ok": True, "chunks": len(chunks)}
    if cmd == "stop":
        stop_all()
        return {"ok": True}
    if cmd == "ping":
        return {"ok": True, "busy": is_busy(), "idle_s": round(time.time() - last_activity)}
    if cmd == "quit":
        stop_all()
        return {"ok": True, "quit": True}
    return {"ok": False, "error": f"unknown cmd {cmd!r}"}


def main() -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "ttsd.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # 已有實例在跑
    voice = tts_voice()
    threading.Thread(target=synth_worker, args=(voice,), daemon=True).start()
    threading.Thread(target=play_worker, daemon=True).start()

    SOCK.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCK))
    srv.listen(8)
    srv.settimeout(5)
    try:
        while True:
            if not is_busy() and time.time() - last_activity > IDLE_S:
                log("ttsd_idle_exit", idle_s=round(time.time() - last_activity))
                return 0
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            keep = False
            try:
                conn.settimeout(3)
                data = b""
                try:
                    while not data.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    req = json.loads(data or b"{}")
                    req = req if isinstance(req, dict) else {}
                    keep = req.get("cmd") == "subscribe"
                    out = {"ok": True, "subscribed": True, "ep": current_epoch()} if keep else handle(req)
                except (OSError, ValueError) as e:
                    keep, out = False, {"ok": False, "error": str(e)}
                try:
                    conn.sendall((json.dumps(out, ensure_ascii=False) + "\n").encode())
                except OSError:
                    keep = False
                if keep:
                    conn.settimeout(5)
                    with subs_lock:
                        subscribers.append(conn)
                    log("ttsd_subscribe", n=len(subscribers))
            finally:
                if not keep:
                    conn.close()
            if out.get("quit"):
                log("ttsd_quit")
                return 0
    finally:
        SOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
