"""POST /complete helpers (asr-service's dictation rewrite on the counter's brain)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "brain"))
import complete  # noqa: E402


class Tok:
    def apply_chat_template(self, msgs, add_generation_prompt, tokenize, **kw):
        self.seen = (msgs, add_generation_prompt, tokenize, kw)
        return "PROMPT"


def test_prompt_is_system_then_user_with_thinking_off():
    tok = Tok()
    assert complete.chat_prompt(tok, "S", "U", {"enable_thinking": False}) == "PROMPT"
    assert tok.seen == ([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}], True, False,
                        {"enable_thinking": False})


def test_clean_drops_think_blocks_and_unclosed_tails():
    assert complete.clean("<think>\n\n</think>\n\n好，走吧。") == "好，走吧。"
    assert complete.clean("好。<think>still going") == "好。"


def test_parse_caps_and_defaults():
    assert complete.parse({"system": "S", "user": "U"}) == ("S", "U", 512, 3.0, 20.0)
    assert complete.parse({"system": "", "user": "U", "max_tokens": 99999, "wait_s": 999, "timeout_s": 0}) == \
        ("", "U", complete.MAX_TOKENS, 30.0, 1.0)


@pytest.mark.parametrize("body", [{}, {"system": "S"}, {"system": "S", "user": "  "}, {"system": 1, "user": "U"}])
def test_parse_rejects_bad_bodies(body):
    with pytest.raises(ValueError):
        complete.parse(body)
