"""QwenPaw wrote its tool call as text; it must become a call and never be spoken."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localllm import MarkupCall  # noqa: E402


def feed_all(pieces):
    m = MarkupCall()
    said = "".join(m.feed(p) for p in pieces)
    rest, call = m.end()
    return said + rest, call


def test_tool_markup_becomes_a_call():
    said, call = feed_all(["我看一下喔～", "<tool_con", 'tent type="tool_call"><tool_name>check_github</tool_name>',
                           "<tool_args></tool_args></tool_content></tool_response>"])
    assert said == "我看一下喔～" and call == ("check_github", {})


def test_tool_markup_args_are_read():
    said, call = feed_all(['<tool_call><tool_name>set_options</tool_name><tool_args>{"voice": "p4", "tags": []}',
                           "</tool_args></tool_call>"])
    assert said == "" and call == ("set_options", {"voice": "p4", "tags": []})


def test_plain_text_and_other_tags_pass():
    said, call = feed_all(["好，", "1 < 2", " 對吧<b>", "。"])
    assert call is None and said == "好，1 < 2 對吧。"
