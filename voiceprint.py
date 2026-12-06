#!/usr/bin/env python3
"""voiceprint — 只認使用者本人的聲音：建立聲紋、比對一段聲音像不像本人。在 ~/.local/state/voice-front-desk/venv 跑。

模型：sherpa-onnx ＋ 3D-Speaker CAM++（zh_en advanced，16 kHz，約 28 MB），存在 ~/.local/state/voice-front-desk/models/。
  voiceprint.py enroll        錄 4 段（每段前 Qwen3 提示＋嗶聲，錄 12 秒）：前 3 段建聲紋，第 4 段留作測試
  voiceprint.py score <wav…>  印出每個檔與聲紋的餘弦相似度
平常講話自動學（learn，由 listener 呼叫）：確定是本人的句子（分數 ≥0.6、≥3 秒、當時沒在播口播）存進 enroll-auto/，
  每 5 句用最近 30 句重算聲紋；新舊聲紋相似度 <0.8 視為學歪、不換；換之前舊的備份到 voiceprint-backups/。
聲紋：~/.local/state/voice-front-desk/voiceprint.npy（3 段嵌入的平均、單位化）；錄音存 ~/.local/state/voice-front-desk/enroll/。
"""
from __future__ import annotations

import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import STATE, log, ttsd_send  # noqa: E402

MODEL = STATE / "models" / "campplus_zh_en.onnx"
PRINT = STATE / "voiceprint.npy"
ENROLL = STATE / "enroll"
SR = 16000
PASSAGES = [
    "我現在要建立聲紋，這是第一段。今天下午我想先把語音橋接的收音做完，然後測試送出的功能。",
    "第二段。如果 API 那邊在等我批准，請先唸給我聽，我確認之後會說送出。",
    "第三段。幫我看一下 pull request 的 CI 有沒有過，失敗的話把 log 的重點整理給我。",
    "第四段。這段是測試用的，不會拿來建立聲紋，我隨便講幾句話，看看系統認不認得我。",
]

_extractor = None


def extractor():
    global _extractor
    if _extractor is None:
        import sherpa_onnx
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(MODEL), num_threads=2, provider="cpu")
        _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    return _extractor


def embed(samples: np.ndarray) -> np.ndarray:
    ex = extractor()
    s = ex.create_stream()
    s.accept_waveform(sample_rate=SR, waveform=samples.astype("float32"))
    s.input_finished()
    v = np.array(ex.compute(s), dtype="float32")
    return v / (np.linalg.norm(v) + 1e-9)


def load_wav16(path: str | Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    a = np.frombuffer(raw, "<i2").astype("float32") / 32768 if sw == 2 else np.frombuffer(raw, "<f4").astype("float32")
    if ch > 1:
        a = a.reshape(-1, ch).mean(1)
    if sr != SR:
        n = int(len(a) * SR / sr)
        a = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype("float32")
    return a


AUTO = STATE / "enroll-auto"
BACKUPS = STATE / "voiceprint-backups"
LEARN_MIN_SCORE = 0.6
LEARN_MIN_S = 3.0
LEARN_EVERY = 5
LEARN_KEEP = 30
LEARN_MIN_AGREE = 0.8


def learn(seg: np.ndarray, score: float, v: np.ndarray) -> np.ndarray | None:
    """存一句確定是本人的錄音；夠 5 句就重算聲紋。回傳新聲紋（有換時），否則 None。"""
    if score < LEARN_MIN_SCORE or len(seg) < LEARN_MIN_S * SR:
        return None
    AUTO.mkdir(parents=True, exist_ok=True)
    save_wav16(AUTO / f"{time.strftime('%Y%m%d-%H%M%S')}.wav", seg)
    files = sorted(AUTO.glob("*.wav"))
    for old in files[:-LEARN_KEEP]:
        old.unlink(missing_ok=True)
    files = files[-LEARN_KEEP:]
    counter = AUTO / ".since_rebuild"
    try:
        n = int(counter.read_text()) + 1
    except (OSError, ValueError):
        n = 1
    if n < LEARN_EVERY:
        counter.write_text(str(n))
        return None
    counter.write_text("0")
    embs = [embed(load_wav16(f)) for f in files]
    if len(embs) < 10:  # 一開始句子少，跟原本錄的前 3 段一起算
        embs += [embed(load_wav16(ENROLL / f"enroll-{i}.wav")) for i in (1, 2, 3) if (ENROLL / f"enroll-{i}.wav").exists()]
    new = np.mean(embs, axis=0)
    new /= np.linalg.norm(new) + 1e-9
    agree = float(new @ v)
    if agree < LEARN_MIN_AGREE:
        log("voiceprint_learn_rejected", n=len(files), agree=round(agree, 3))
        return None
    BACKUPS.mkdir(parents=True, exist_ok=True)
    if PRINT.exists():
        (BACKUPS / f"voiceprint-{time.strftime('%Y%m%d-%H%M%S')}.npy").write_bytes(PRINT.read_bytes())
    np.save(PRINT, new)
    log("voiceprint_learned", n=len(files), agree=round(agree, 3))
    return new


def save_wav16(path: Path, a: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(a, -1, 1) * 32767).astype("<i2").tobytes())


def wait_tts_idle(timeout: float = 30) -> None:
    deadline = time.time() + timeout
    time.sleep(0.5)
    while time.time() < deadline:
        st = ttsd_send({"cmd": "ping"})
        if not st or not st.get("busy"):
            return
        time.sleep(0.3)


def record(seconds: float) -> np.ndarray:
    import sounddevice as sd
    a = sd.rec(int(seconds * SR), samplerate=SR, channels=1, dtype="float32")
    sd.wait()
    return a.reshape(-1)


def enroll() -> int:
    ENROLL.mkdir(parents=True, exist_ok=True)
    embs = []
    for i, text in enumerate(PASSAGES, 1):
        print(f"\n第 {i} 段（嗶聲後唸，錄 12 秒）：\n  {text}", flush=True)
        time.sleep(3)  # 沒有 ttsd 的機器（遠端機）只能看螢幕，給時間讀
        ttsd_send({"cmd": "speak", "text": f"第{i}段，聽到嗶聲後開始唸。"})
        wait_tts_idle()
        subprocess.run(["/usr/bin/afplay", "/System/Library/Sounds/Tink.aiff"])
        a = record(12)
        subprocess.run(["/usr/bin/afplay", "/System/Library/Sounds/Glass.aiff"])
        path = ENROLL / f"enroll-{i}.wav"
        save_wav16(path, a)
        rms = float(np.sqrt((a ** 2).mean()))
        print(f"段 {i}: rms={rms:.4f} → {path}", flush=True)
        if i <= 3:
            embs.append(embed(a))
    v = np.mean(embs, axis=0)
    v /= np.linalg.norm(v) + 1e-9
    np.save(PRINT, v)
    held = embed(load_wav16(ENROLL / "enroll-4.wav"))
    print(f"聲紋已存：{PRINT}；第 4 段（沒用來建聲紋）相似度 {float(held @ v):.3f}", flush=True)
    log("voiceprint_enrolled", heldout_cos=round(float(held @ v), 3))
    ttsd_send({"cmd": "speak", "text": "聲紋錄好了。"})
    return 0


def score(paths: list[str]) -> int:
    v = np.load(PRINT)
    for p in paths:
        print(f"{float(embed(load_wav16(p)) @ v):.3f}  {p}", flush=True)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "enroll":
        sys.exit(enroll())
    if cmd == "score":
        sys.exit(score(sys.argv[2:]))
    print(__doc__)
    sys.exit(2)
