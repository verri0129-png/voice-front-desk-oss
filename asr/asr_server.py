#!/usr/bin/env python3
"""Speech recognition server for the voice front desk: Qwen3-ASR on Apple Silicon (MLX).

One JSON object per line on stdin and stdout; diagnostics go to stderr.
  request : {"audio": base64 PCM, 16 kHz mono, "fmt": "i2" (int16 LE; omitted = float32 LE), "language": "zh" | null,
             "terms": ["hot word", ...], "op": "append" | "final" | omitted, "offset": samples already sent}
  reply   : {"text": "...", "segments": []}  or  {"ok": true, "len": n} (append)  or  {"error": "..."}

Model: VOICE_QWEN_REPO, a Hugging Face id or a local folder (default Qwen/Qwen3-ASR-1.7B, Apache-2.0).
The "--listen" argument some callers pass is accepted and ignored: this server only talks over stdin and stdout.
"""
import base64
import contextlib
import json
import os
import sys

import numpy as np

MODEL = os.environ.get("VOICE_QWEN_REPO", "Qwen/Qwen3-ASR-1.7B")


def handle_request(req: dict, buf: bytearray):
    """解一個請求。回傳 (回應, 要辨識的音訊)；音訊為 None 代表不用跑模型，直接回「回應」。

    op=append：邊錄邊傳的增量；offset（樣本數）必須等於已收到的長度，否則回 error=offset，
               客戶端會改送整段。offset=0 代表新的一段錄音，先清空。
    op=final ：停止後只補尾巴；offset 對得上才把 buf + 尾巴 當整段辨識。
    其他     ：整段音訊（舊行為）；順便清空 buf，避免殘留。
    """
    op = req.get("op")
    raw = base64.b64decode(req["audio"]) if req.get("audio") else b""
    if req.get("fmt") == "i2":  # int16 PCM
        pcm = raw
    else:  # float32 PCM（舊客戶端）→ 只能是整段
        buf.clear()
        return None, np.frombuffer(raw, dtype="<f4").astype("float32")
    if op == "append" and req.get("offset") == 0:
        buf.clear()
    have = len(buf) // 2
    if op in ("append", "final") and req.get("offset") != have:
        return {"error": "offset", "have": have}, None  # the client resends the whole utterance
    if op == "append":
        buf += pcm
        return {"ok": True, "len": have + len(pcm) // 2}, None
    if op == "final":
        pcm = bytes(buf) + pcm
    buf.clear()
    return None, np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0


def load_model():
    import mlx.core as mx
    from mlx_qwen3_asr import Session

    session = Session(MODEL, dtype=mx.float16)

    def run(audio, req):
        context = " ".join(t for t in (req.get("terms") or []) if t)  # hot words, space separated
        result = session.transcribe(audio, context=context, language=req.get("language") or None)
        return {"text": result.text or "", "segments": []}
    return run


def serve_line(line: str, buf: bytearray, recognise) -> dict:
    try:
        req = json.loads(line)
        out, audio = handle_request(req, buf)
        return recognise(audio, req) if audio is not None else out
    except Exception as e:  # noqa: BLE001
        print(f"[asr-server] 處理失敗: {e!r}", file=sys.stderr, flush=True)
        return {"error": repr(e)}


def main() -> int:
    # stdout is the protocol channel: anything a library prints while loading or transcribing goes to stderr
    try:
        with contextlib.redirect_stdout(sys.stderr):
            model = load_model()
    except Exception as e:  # noqa: BLE001
        print(f"[asr-server] 模型載入失敗: {e!r}", file=sys.stderr, flush=True)
        return 1

    def recognise(audio, req):
        with contextlib.redirect_stdout(sys.stderr):
            return model(audio, req)

    # the client (duplex/textpipe.py) waits for the word 就緒 ("ready") on stderr
    print(f"[asr-server] 就緒 model={MODEL}", file=sys.stderr, flush=True)
    buf = bytearray()
    for line in sys.stdin:
        if line.strip():
            print(json.dumps(serve_line(line, buf, recognise), ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
