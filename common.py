"""voice-front-desk 共用：路徑、語音焦點、切句、TTS 聲音設定與長度上限。只用標準庫（hook 與 worker 用系統 python3 -I 跑）。"""
from __future__ import annotations

import json
import math
import os
import re
import socket
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATE = Path(os.environ.get("VOICE_BRIDGE_STATE", Path.home() / ".local" / "state" / "voice-front-desk"))
FOCUS = STATE / "focus.json"          # 語音焦點：只有這個 session 的回覆會被唸
SOCK = STATE / "ttsd.sock"
VENV_PY = STATE / "venv" / "bin" / "python"
LOG = STATE / "events.log"

TTS_CONF = STATE / "tts.json"         # 選聲音：{"voice":"voice02"}；改完要重啟 ttsd
REFS = Path(__file__).resolve().parent / "refs"
TTS_MODEL = "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-8bit"   # 使用者選定，不設備援
TTS_TEMPERATURE = 0.5                 # 音色較穩（聲紋實測）
_T0 = "今天天氣很好，我們一起出去走走吧。"
_T = {5: "如果還有什麼需要幫忙的，隨時告訴我就可以了。", 7: "好的，我知道了，我現在就開始處理。",
      2: "你先去休息沒關係，等結果出來我再跟你說。"}
VOICES = {                            # 參考音檔, 參考音逐字內容（必須跟音檔一字不差；來源見 refs/README.md）
    "voice03": ("voice03L-ref.wav", _T0 + _T[5] + _T[2] + _T[7]),   # 知性（20 秒）
    "voice02": ("voice02Q30-ref.wav", '結論是主機這邊能做的都做完了，剩下要等遠端機開機，在遠端機上安裝、重錄聲紋，再實際試用延遲跟回音。今天早上的報表已經寄出去了，下午三點記得開會，有問題再叫我。我剛剛看了一下，今天的工作差不多都做完了。這個問題我查過了，應該是設定檔寫錯，改一下就好。報表我已經整理好了，有幾個數字要請你再確認一下。'),   # 溫柔（30 秒，CosyVoice3 唸的）
    "voice06": ("voice06Q30-ref.wav", '結論是主機這邊能做的都做完了，剩下要等遠端機開機，在遠端機上安裝、重錄聲紋，再實際試用延遲跟回音。今天早上的報表已經寄出去了，下午三點記得開會，有問題再叫我。我剛剛看了一下，今天的工作差不多都做完了。這個問題我查過了，應該是設定檔寫錯，改一下就好。報表我已經整理好了，有幾個數字要請你再確認一下。'),   # 客服（33 秒，CosyVoice3 唸的）
    "voicebase": ("voicebase-ref.wav", '嗨，我是你的語音助理。這一段用來試聽聲音，你聽聽看喜不喜歡。結論是主機這邊能做的都做完了，剩下要等遠端機開機，在遠端機上安裝、重錄聲紋，再實際試用延遲跟回音。今天早上的報表已經寄出去了，下午三點記得開會，有問題再叫我。我剛剛看了一下，今天的工作差不多都做完了！你要不要先休息一下？報表我已經整理好了，有幾個數字要請你再確認一下，尤其是第三頁那張表。好啦，不用擔心，交給我就好，弄好了我馬上跟你說。'),   # voice-out 的 Breeze-TTS-2 voicebase（41 秒，Breeze 用原錨點重念）
    "voiceold": ("qwen3-voiceold-ref.wav", "有兩個 session 在等你，API 要你批准，文件那邊有份 draft。"),
}
# 讀音替換：模型念錯的詞換成同音好念的寫法，只影響念出來的聲音（「…」被念成門漏／門路）
PRONOUNCE = {"門檻": "門坎", "網頁": "網業"}   # 網頁被念成盲友／夢遊
DEFAULT_VOICE = "voicebase"

FRAME_RATE = 12.5                     # Qwen3-TTS-12Hz 每秒 token 數（config.frame_rate）
SEC_PER_CHAR = 0.45                   # 正常取樣最慢 0.26 s/字，留 1.7 倍
EXTRA_SEC = 2.0
MAX_CHUNK = 60                        # 每段最多字數，長句再按逗號切


def log(event: str, **kw) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event, **kw},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass


def focus_session() -> str | None:
    try:
        return json.loads(FOCUS.read_text(encoding="utf-8")).get("session_id") or None
    except (OSError, ValueError):
        return None


def tts_voice() -> str:
    """tts.json 的 voice；寫錯或不存在就用預設。"""
    try:
        raw = json.loads(TTS_CONF.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    voice = raw.get("voice") if isinstance(raw, dict) else None
    return voice if isinstance(voice, str) and voice in VOICES else DEFAULT_VOICE


def tts_text(text: str) -> str:
    for k, v in PRONOUNCE.items():
        text = text.replace(k, v)
    return text


def max_audio_s(text: str) -> float:
    """這段文字合理的最長音檔秒數；超過＝失控（亂唸、拖長）。正常取樣最慢 0.26 s/字。"""
    return SEC_PER_CHAR * len(text) + EXTRA_SEC


def max_tokens(text: str) -> int:
    """Qwen3 用：實測 80 次取樣，此上限擋下全部 3 次失控，正常取樣最多只用到約 6 成。"""
    return math.ceil(FRAME_RATE * max_audio_s(text))


_SENT_END = re.compile(r"(?<=[。！？!?；;\n])")
_SOFT = re.compile(r"(?<=[，、,：:])")


def split_chunks(text: str, max_len: int = MAX_CHUNK) -> list[str]:
    """按句末標點切；超過 max_len 的句子再按逗號切；仍過長就硬切。空白段丟掉。"""
    out: list[str] = []
    for sent in _SENT_END.split(text or ""):
        sent = sent.strip()
        if not sent:
            continue
        if len(sent) <= max_len:
            out.append(sent)
            continue
        buf = ""
        for part in _SOFT.split(sent):
            if buf and len(buf) + len(part) > max_len:
                out.append(buf)
                buf = ""
            buf += part
            while len(buf) > max_len:
                out.append(buf[:max_len])
                buf = buf[max_len:]
        if buf.strip():
            out.append(buf.strip())
    return out


def ttsd_send(req: dict, timeout: float = 3.0) -> dict | None:
    """送一個請求給 ttsd；連不上回 None。"""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(SOCK))
            s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data or b"{}")
    except (OSError, ValueError):
        return None


def focus_where() -> str:
    """語音焦點在哪台播：local（主機 本機，預設）或 edge 的名字（例如 remote）。"""
    try:
        return json.loads(FOCUS.read_text(encoding="utf-8")).get("where") or "local"
    except (OSError, ValueError):
        return "local"
