"""選擇框開著時的總機行為（真機：「不是」被標成掛斷、Bash 權限框的指令被念出來）。"""
import pytest

import switchboard as sbmod  # noqa: E402
from test_switchboard import ROW, make  # noqa: E402


@pytest.mark.asyncio
async def test_hangup_label_is_ignored_while_a_choice_box_is_pending():
    async def label(text, name):
        return "hangup"

    sb, sent, said, _ = make(label=label)
    await sb.connect(ROW)
    sb.box_pending = True
    assert await sb.handle_heard("不是。") is True
    assert sb.connected and [t for _, t in sent] == ["不是。"]
    assert said == []


@pytest.mark.parametrize("box", [
    'rm -rf "/Users/x/.claude/projects/-a"\nrmdir "/Users/x/.local/state/a"',
    "Dangerous rmdir operation on working directory or its ancestor: /Users/x/orca\n Claude Code will automatically",
    "x" * 200,
])
def test_box_that_is_a_command_or_too_long_is_not_read_aloud(box):
    assert sbmod.Switchboard._box_line("對話", box) == "對話 在等你選，題目在畫面上"


def test_short_question_box_is_read_in_full():
    assert sbmod.Switchboard._box_line("對話", "☐ 顏色\n1.紅色\n2.藍色") == "對話 在等你選：☐ 顏色\n1.紅色\n2.藍色"
    assert sbmod.Switchboard._box_line("對話", "1. 甲 2. 乙") == "對話 在等你選：1. 甲 2. 乙"
