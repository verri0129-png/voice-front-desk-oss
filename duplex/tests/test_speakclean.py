"""speakclean.for_speech: markdown, code, paths, URLs and tool tags never reach the mouth."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import speakclean  # noqa: E402


def test_heading_markdown_removed():
    assert speakclean.for_speech("## 標題\n文字內容") == "標題。文字內容"


def test_bold_and_italic_markers_removed():
    assert speakclean.for_speech("這是 **粗體** 與 *斜體*。") == "這是 粗體 與 斜體。"
    assert speakclean.for_speech("這是 __粗體__ 與 _斜體_。") == "這是 粗體 與 斜體。"


def test_dash_bullets_become_pause():
    assert speakclean.for_speech("- 第一點\n- 第二點") == "第一點，第二點。"


def test_star_bullets_become_pause():
    assert speakclean.for_speech("* 第一點\n* 第二點") == "第一點，第二點。"


def test_numbered_bullets_become_pause():
    assert speakclean.for_speech("1. 打開設定\n2. 選擇帳號") == "打開設定，選擇帳號。"


def test_table_rule_removed_and_pipes_not_spoken():
    assert speakclean.for_speech("| 項目 | 說明 |\n|---|---|\n| a | b |") == "項目，說明。a，b"


def test_blockquote_marker_removed():
    assert speakclean.for_speech("> 引用文字\n\n---\n\n結束。") == "引用文字。結束。"


def test_code_block_removed_whole():
    assert speakclean.for_speech("前言\n```python\nprint('x')\n```\n結尾") == "前言。結尾"


def test_inline_code_keeps_content_without_backticks():
    assert speakclean.for_speech("用 `print(1)` 偵錯。") == "用 print(1) 偵錯。"


def test_inline_code_dunder_untouched():
    assert speakclean.for_speech("變數 `__init__` 不要改。") == "變數 __init__ 不要改。"


def test_inline_code_path_removed():
    assert speakclean.for_speech("打開 `server.py`。") == "打開。"
    assert speakclean.for_speech("開啟 `voice-front-desk/duplex/server.py`。") == "開啟。"


def test_file_paths_removed():
    assert speakclean.for_speech("路徑 /Users/me/x.py") == "路徑"
    assert speakclean.for_speech("路徑 ~/notes.txt") == "路徑"
    assert speakclean.for_speech("路徑 a/b/c.py") == "路徑"
    assert speakclean.for_speech("行號 foo.py:88") == "行號"


def test_urls_removed():
    assert speakclean.for_speech("看 https://example.com/a?b=1") == "看"
    assert speakclean.for_speech("看 www.example.com") == "看"
    assert speakclean.for_speech("看 example.org/x") == "看"


def test_tool_call_block_removed():
    assert speakclean.for_speech('<tool_call>{"name": "x"}</tool_call>結果如上') == "結果如上"


def test_citation_numbers_removed():
    assert speakclean.for_speech("有根據 [1][2]。") == "有根據。"
    assert speakclean.for_speech("有根據 [3, 4]。") == "有根據。"


def test_annotation_label_removed():
    assert speakclean.for_speech("【Claude sonnet 的回答】\n# Meeting App 設計指南") == "Meeting App 設計指南"


def test_only_symbols_or_blank_returns_empty():
    assert speakclean.for_speech("   \n\t") == ""
    assert speakclean.for_speech("**\n---\n[1]") == ""
    assert speakclean.for_speech("，。！？…") == ""


def test_normal_sentence_untouched():
    text = "Claude Code 跑在 主機 上，demo-workflow 已經好了。"
    assert speakclean.for_speech(text) == text


def test_actual_meetingbot_reply():
    text = "看到了，這是 MeetingApp 的對話紀錄。根據紀錄：1. 使用者說「幫我查 MeetingApp」 2. 助理回覆「好的」"
    assert speakclean.for_speech(text) == "看到了，這是 MeetingApp 的對話紀錄。根據紀錄：使用者說「幫我查 MeetingApp」，助理回覆「好的」"


def test_dates_and_slash_lists_are_read_out():
    assert speakclean.for_speech("會議改到 2026/11/19 下午") == "會議改到 2026/11/19 下午"
    assert speakclean.for_speech("A/B/C 三個方案") == "A/B/C 三個方案"
    assert speakclean.for_speech("在 voice-front-desk/duplex/server.py 裡") == "在 裡"
