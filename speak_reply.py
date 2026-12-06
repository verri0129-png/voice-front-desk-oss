#!/usr/bin/env python3
"""speak_reply — Stop hook 拉起的背景工作：前台產生口播 → 一句一句交給 ttsd 唸。

用法：python3 -I speak_reply.py <回覆檔路徑> [世代 id]
世代 id：hook 每次寫進 state/speak-gen；送每一句前比對，不同代表有更新的回覆，舊 worker 立刻停止（避免兩則口播交錯）。
新回覆會先叫 ttsd stop（上一則還沒唸完就讓位）。ttsd 沒在跑就用 venv 拉起，等 socket 最多 90 秒。
前台失敗（網路、金鑰）→ 改唸固定一句「語音前台連不上，請看螢幕」，不唸原文。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import STATE, VENV_PY, log, ttsd_send  # noqa: E402
import frontdesk  # noqa: E402

TTSD = Path(__file__).resolve().parent / "ttsd.py"


def ensure_ttsd(wait_s: float = 90) -> bool:
    if ttsd_send({"cmd": "ping"}):
        return True
    py = VENV_PY
    if not py.exists():
        log("ttsd_missing_venv", venv=str(py))
        return False
    with open(STATE / "ttsd.log", "a") as out:
        subprocess.Popen([str(py), "-I", str(TTSD)], stdout=out, stderr=out,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(0.5)
        if ttsd_send({"cmd": "ping"}):
            return True
    log("ttsd_start_timeout")
    return False


def superseded(gen: str | None) -> bool:
    if not gen:
        return False
    try:
        return (STATE / "speak-gen").read_text(encoding="utf-8").strip() != gen
    except OSError:
        return False


def main() -> int:
    reply = Path(sys.argv[1]).read_text(encoding="utf-8")
    gen = sys.argv[2] if len(sys.argv) > 2 else None
    t0 = time.time()
    if not ensure_ttsd():
        return 1
    if superseded(gen):
        return 0
    ttsd_send({"cmd": "stop"})
    spoken, first = [], None
    try:
        for sent in frontdesk.brief(reply):
            if superseded(gen):
                log("superseded", sent=len(spoken))
                return 0
            if first is None:
                first = round(time.time() - t0, 2)
            spoken.append(sent)
            ttsd_send({"cmd": "speak", "text": sent})
    except Exception as e:  # noqa: BLE001 — 任何前台錯誤都改唸固定句
        log("frontdesk_error", error=type(e).__name__)
        if not spoken:
            ttsd_send({"cmd": "speak", "text": "語音前台連不上，請看螢幕。"})
    if spoken:
        (STATE / "last-brief.txt").write_text("".join(spoken), encoding="utf-8")
    log("briefed", first_sentence_s=first, total_s=round(time.time() - t0, 2),
        chars=sum(map(len, spoken)), text="".join(spoken)[:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())
