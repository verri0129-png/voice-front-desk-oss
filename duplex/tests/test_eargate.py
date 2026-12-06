"""eargate.py: no-speech markers, hotword dumps and her own echo are dropped by pure rules."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import eargate  # noqa: E402

HOTWORDS = ["Claude", "Claude Code", "Claude App", "Fable", "Usage Meter", "orca"]


def test_no_speech_marker_is_dropped():
    assert eargate.check("[NO_SPEECH]", 10.0, []) == "no_speech"
    assert eargate.check("前面 [NO_SPEECH] 後面", 10.0, []) == "no_speech"


def test_hotword_list_phrase_and_dump_are_dropped():
    assert eargate.check("熱詞列表：[Claude, Claude Code]", 10.0, []) == "hotword_dump"
    dump = "Claude, Claude Code, Claude App, Fable, Usage Meter, orca"
    assert eargate.check(dump, 10.0, [], HOTWORDS) == "hotword_dump"


def test_hotword_dump_needs_five_distinct_terms_and_80_percent():
    assert eargate.check("Claude Code", 10.0, [], HOTWORDS) is None
    assert eargate.check("叫 Claude Code 在 orca 開 Fable", 10.0, [], HOTWORDS) is None
    assert eargate.check("Claude、Fable、orca 這三個名字要記住，以後不要再問我", 10.0, [], HOTWORDS) is None


def test_echo_starts_while_she_plays_or_within_a_second_after():
    recent = [("可以啊，你想聊什麼？", 8.0, 9.0)]
    assert eargate.check("可以啊，你想聊什麼？", 8.5, recent) == "echo"
    assert eargate.check("可以啊，你想聊什麼？", 7.7, recent) == "echo"
    assert eargate.check("可以啊，你想聊什麼？", 10.0, recent) == "echo"
    assert eargate.check("可以啊，你想聊什麼？", 10.1, recent) is None
    assert eargate.check("可以啊，你想聊什麼？", 7.6, recent) is None


def test_he_may_repeat_her_words_once_she_finished():
    """Code review: 「要派給 Claude 嗎？」 then 「派給 Claude」 1.5 s later is his answer, not her echo."""
    recent = [("要派給 Claude 嗎？", 8.0, 9.0)]
    assert eargate.check("派給 Claude", 10.5, recent) is None
    assert eargate.check("派給 Claude", 8.6, recent) == "echo"


def test_old_sentences_never_match_while_a_new_one_plays():
    recent = [("你想聊什麼呢", 1.0, 2.0), ("今天天氣很好喔", 50.0, 53.0)]
    assert eargate.check("你想聊什麼呢", 51.0, recent) is None


def test_echo_needs_four_chars_and_ratio():
    recent = [("好", 8.0, 9.0), ("對呀", 8.0, 9.0), ("你。", 8.0, 9.0)]
    for text in ("好", "對呀", "你。"):
        assert eargate.check(text, 10.0, recent) is None
    assert eargate.check("甲乙丙丁戊", 10.0, [("甲乙丙丁", 8.0, 9.0)]) == "echo"  # 4/5
    assert eargate.check("甲乙丙丁", 10.0, [("甲乙丙", 8.0, 9.0)]) is None  # 3/4


def test_real_11_18_data():
    recent = [("好，Claude Code 下面那些呼叫次數…", 8.0, 9.0)]
    assert eargate.check("我要把 Claude Code 修改成……", 10.0, recent) is None
    assert eargate.check("我要處理 遠端機 和 主機 促銷額度數字不一樣的問題。", 10.0, recent) is None


def test_real_11_20_asr_markers():
    """Room noise came back from OctoASR as a timestamp or its prompt's heading; real speech mentioning them passes."""
    for text in ("[ 00:00]", "[01:02:03]", "**上下文信息：**", "上下文資訊"):
        assert eargate.check(text, 10.0, []) == "asr_marker", text
    for text in ("我拿了一杯熱可可。", "把上下文資訊整理一下", "00:00 開會"):
        assert eargate.check(text, 10.0, []) is None, text
