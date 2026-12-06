"""接通中的四選一標籤。

只問本機大腦一個問題、只要它回一個數字；不讓它產生要送進對話的文字。逾時、忙、連不上、
解析失敗一律回 None，總機把 None 當「送」。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time

import aiohttp

LABEL_SYSTEM = """你是接通中的櫃檯小妹，只負責判斷使用者這句話屬於哪一類。只回一個數字，不要解釋、不要標點、不要其他文字。

1 = 送：這句話是對目前接通的 Claude 對話說的，包含問題、交代事情、長篇解釋、抱怨、指令；預設就是這一類。
2 = 掛斷：語意上要結束目前的接通關係（不是結束某個話題，而是不要再送進這個對話、要離開或改接別的）。
3 = 問小妹：使用者明確把發話對象改成小妹本人，表示這句要小妹回答而不是送進 Claude。
4 = 旁人：明顯不是對目前接通的 Claude 說，而是對身邊家人或小孩的日常照顧、催促、閒聊；或只有語助詞；或表示要對方等待、自己要先思考。

不確定就選 1。只回一個數字（1、2、3 或 4）。"""

_DIGITS = {"1": "send", "2": "hangup", "3": "ask", "4": "aside"}
_FULLWIDTH = str.maketrans("１２３４", "1234")
DEFAULT_TIMEOUT_S = 2.0


def default_timeout_s() -> float:
    """環境變數 DUPLEX_LABEL_TIMEOUT_S（預設 2.0）；壞值就回預設。"""
    try:
        value = float(os.environ.get("DUPLEX_LABEL_TIMEOUT_S", str(DEFAULT_TIMEOUT_S)))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    return value if value > 0 else DEFAULT_TIMEOUT_S


def parse(raw) -> str | None:
    """模型原輸出 → send/hangup/ask/aside；取第一個 1–4 數字，其他回 None。"""
    if not isinstance(raw, str):
        return None
    m = re.search(r"[1-4]", raw.translate(_FULLWIDTH))
    return _DIGITS.get(m.group(0)) if m else None


async def ask_local(text, name, url, timeout_s=None):
    """問本機大腦這句是哪一類。回 (label|None, ms, raw, reason)。

    reason：timeout／busy／error／parse；成功時 None。HTTP 503 = busy、504 = timeout、
    其他非 200 = error；連不上或壞掉 = error；200 但內文不是 JSON／沒有 1–4 = parse。
    """
    timeout = default_timeout_s() if timeout_s is None else float(timeout_s)
    body = {
        "system": LABEL_SYSTEM,
        "user": (f"目前接通的對話：{name}\n\n{text}" if name else str(text)),
        "max_tokens": 4,
        "wait_s": 0.3,
        "timeout_s": timeout,
    }
    t0 = time.monotonic()

    def elapsed() -> float:
        return round((time.monotonic() - t0) * 1000, 1)

    try:
        timeout_cfg = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            async with session.post(str(url).rstrip("/") + "/complete", json=body) as r:
                if r.status == 503:
                    return None, elapsed(), "", "busy"
                if r.status == 504:
                    return None, elapsed(), "", "timeout"
                if r.status != 200:
                    return None, elapsed(), "", "error"
                body_text = await r.text()
    except asyncio.TimeoutError:
        return None, elapsed(), "", "timeout"
    except Exception:  # noqa: BLE001  aiohttp 的連線錯誤、DNS、連線被關都算 error
        return None, elapsed(), "", "error"
    try:
        data = json.loads(body_text)
    except (TypeError, ValueError):
        return None, elapsed(), body_text, "parse"
    raw = data.get("text") if isinstance(data, dict) else ""
    raw = raw if isinstance(raw, str) else str(raw or "")
    label = parse(raw)
    return label, elapsed(), raw, (None if label else "parse")
