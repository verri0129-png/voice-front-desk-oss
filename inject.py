"""把一段文字送進使用者正在看的 Claude 視窗：剪貼簿貼上＋Enter，再還原剪貼簿。只用標準庫。

為什麼用貼上：使用者在 主機 用 Claude 桌面版跟 Remote Control session 對話，沒有可呼叫的送訊息 API
（send_message 對該 session 回 elevated_session_untrusted_device）；跟 asr-service 打字進前景視窗是同一種做法。
VOICE_INJECT_APP：目標 App（預設 Claude）。VOICE_INJECT_DRY_RUN=1：只記 log 不貼（測試用）。
"""
from __future__ import annotations

import os
import subprocess
import time

APP = os.environ.get("VOICE_INJECT_APP", "Claude")
DRY_RUN = os.environ.get("VOICE_INJECT_DRY_RUN") == "1"


def _osa(script: str) -> str:
    return subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=10).stdout.strip()


def frontmost() -> str:
    return _osa('tell application "System Events" to get name of first application process whose frontmost is true')


def _front() -> bool:
    _osa(f'tell application "{APP}" to activate')
    time.sleep(0.4)
    return frontmost() == APP


def press_enter() -> bool:
    """只按 Enter（使用者說「enter」／「送出」時）。"""
    if DRY_RUN:
        from common import log
        log("inject_dry_run", app=APP, key="enter")
        return True
    if not _front():
        return False
    _osa('tell application "System Events" to key code 36')
    return True


def clear() -> bool:
    """清掉輸入框（全選＋刪除；使用者說「清除」時）。"""
    if DRY_RUN:
        return True
    if not _front():
        return False
    _osa('tell application "System Events" to keystroke "a" using command down')
    _osa('tell application "System Events" to key code 51')
    return True


def send(text: str, submit: bool = True) -> bool:
    """貼上 text；submit=False 只貼不按 Enter（語音一段段累積在輸入框，等使用者說送出）。"""
    if DRY_RUN:
        from common import log
        log("inject_dry_run", app=APP, text=text, submit=submit)
        return True
    old = subprocess.run(["/usr/bin/pbpaste"], capture_output=True).stdout
    subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=True)
    try:
        _osa(f'tell application "{APP}" to activate')
        time.sleep(0.4)
        if frontmost() != APP:
            return False
        _osa('tell application "System Events" to keystroke "v" using command down')
        if submit:
            time.sleep(0.3)
            _osa('tell application "System Events" to key code 36')  # Return
        return True
    finally:
        time.sleep(0.3)
        subprocess.run(["/usr/bin/pbcopy"], input=old)
