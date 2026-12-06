"""One-shot completion on the loaded brain (asr-service's dictation rewrite): no recipe, no tools, no gate.
Pure helpers here (no MLX) so the counter's tests can import them; localllm_server.py runs the model."""
import re
import time

MAX_TOKENS = 1024
THINK = re.compile(r"<think>.*?</think>", re.S)


def chat_prompt(tok, system: str, user: str, think_kw: dict) -> str:
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    return tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False, **think_kw)


def clean(text: str) -> str:
    """The answer only: an empty think block (thinking off still prints one on some templates) and an unclosed tail go."""
    text = THINK.sub("", text)
    if "<think>" in text:
        text = text.split("<think>", 1)[0]
    return text.strip()


def parse(body: dict) -> tuple[str, str, int, float, float]:
    """(system, user, max_tokens, wait_s, timeout_s) from a /complete body; bad input raises ValueError."""
    system, user = body.get("system"), body.get("user")
    if not isinstance(system, str) or not isinstance(user, str) or not user.strip():
        raise ValueError("system and user must be strings, user not empty")
    max_tokens = max(1, min(int(body.get("max_tokens") or 512), MAX_TOKENS))
    wait_s = max(0.0, min(float(body.get("wait_s", 3)), 30.0))
    timeout_s = max(1.0, min(float(body.get("timeout_s", 20)), 60.0))
    return system, user, max_tokens, wait_s, timeout_s


WEEKDAYS = "一二三四五六日"


def with_clock(msgs: list) -> list:
    """The recipe's system prompt is fixed and has no clock (she said 「現在是 2024 年」): the newest user line
    carries the date and time now. Only the model sees it; the client's history is unchanged.
    (Here, not in localllm_server.py, because that file starts the brain on import.)"""
    if msgs and msgs[-1]["role"] == "user":
        d = time.localtime()
        clock = f"（現在是 {d.tm_year} 年 {d.tm_mon} 月 {d.tm_mday} 日星期{WEEKDAYS[d.tm_wday]} {d.tm_hour:02d}:{d.tm_min:02d}）"
        msgs = msgs[:-1] + [{**msgs[-1], "content": clock + msgs[-1]["content"]}]
    return msgs

