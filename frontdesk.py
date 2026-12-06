"""語音前台：把 Claude 的完整回覆轉成 30 秒內的口播（串流，一句一句吐出）。只用標準庫。

模型：DeepInfra 的 DeepSeek-V4.1-Flash-1017（OpenAI 相容端點，標準 tier）。實測首字約 0.85 秒、整段約 2.5 秒。
金鑰：語音專用的 ~/.local/state/voice-front-desk/.env（chmod 600）的 DEEPINFRA_API_KEY，執行時讀取，不印出、不寫 log。
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Iterator

URL = os.environ.get("VOICE_FRONTDESK_URL", "https://api.deepinfra.com/v1/openai/chat/completions")
MODEL = os.environ.get("VOICE_FRONTDESK_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash-1017")
ENV_FILE = Path(os.environ.get("VOICE_BRIDGE_STATE", Path.home() / ".local" / "state" / "voice-front-desk")) / ".env"

BRIEF_PROMPT = (
    "你是語音前台。使用者不看螢幕、只用聽的。根據 Claude 剛寫完的完整回覆，產生口語播報，把重點全部講完，"
    "不要問使用者要不要聽剩下的（不准說「另外還有 N 項，要聽嗎」）。上限 400 個字（約一分半），超過才省略最次要的細節。"
    "順序：先講結論；再把每個重點、風險、沒驗證的地方各用一句話依序講完；"
    "最後，有需要使用者決定或回答的事，一定要用問句講出來（放在最後，講完使用者可以直接回答）。"
    "只講原文有的內容，不補、不猜。繁體中文口語，不要表格、清單符號、路徑、程式碼。"
    "英文詞有通用中文說法的一律改說中文（例：branch→分支、review→檢查、log→紀錄、commit→提交、deploy→部署、"
    "test→測試、bug→錯誤、image→映像檔、staging→測試環境）；產品、工具、公司、人名等沒有中文說法的照原文英文（例：Claude Code、Docker、GitHub）。"
    "只輸出播報內容。"
)
_SENT_END = re.compile(r"[。！？!?\n]")


def _key() -> str:
    m = re.search(r"^(?:export )?DEEPINFRA_API_KEY=(.*)$", ENV_FILE.read_text(encoding="utf-8"), re.M)
    if not m:
        raise RuntimeError("DEEPINFRA_API_KEY not found")
    return m.group(1).strip().strip("\"'")


def stream_chat(system: str, user: str, max_tokens: int = 400, timeout: float = 20) -> Iterator[str]:
    body = {"model": MODEL, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": True, "max_tokens": max_tokens, "temperature": 0.3}
    req = urllib.request.Request(URL, data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for line in r:
            line = line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                delta = (json.loads(data).get("choices") or [{}])[0].get("delta", {})
            except ValueError:
                continue
            if delta.get("content"):
                yield delta["content"]


def sentences(tokens: Iterator[str]) -> Iterator[str]:
    """把串流 token 組成完整句子再吐出，讓 TTS 一拿到第一句就能開始唸。"""
    buf = ""
    for tok in tokens:
        buf += tok
        while (m := _SENT_END.search(buf)):
            sent, buf = buf[:m.end()].strip(), buf[m.end():]
            if sent:
                yield sent
    if buf.strip():
        yield buf.strip()


def brief(reply: str) -> Iterator[str]:
    return sentences(stream_chat(BRIEF_PROMPT, reply, max_tokens=800))

