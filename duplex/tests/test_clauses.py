import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clauses import clause_cut, clean, load_rules, make_speech_text, speech_text  # noqa: E402


def test_rules_file_drives_speech_text(tmp_path):
    f = tmp_path / "rules.json"
    f.write_text('{"collapse": ["哈"], "sentence_final": {"啦": "囉"}, "keep_after": "你", "min_chars": 2}')
    fn = make_speech_text(load_rules(f))
    assert fn("哈哈哈，好啦。") == "哈，好囉。"
    assert fn("那你啦") == "那你啦"          # keep_after
    assert fn("嗯嗯呢。") == "嗯嗯呢。"      # the shipped rules are NOT applied when another file is given


def test_replace_rule_changes_speech_only_and_applies_everywhere():
    fn = make_speech_text({"replace": {"啦": "喇", "潑": "坡"}})
    assert fn("好啦，不用擔心啦！") == "好喇，不用擔心喇！"
    assert fn("個性活潑") == "個性活坡"


def test_shipped_rules_replace_la_with_lǎ():
    assert speech_text("好啦，我來看。") == "好喇，我來看。"


def test_shipped_rules_pronunciation_fixes_for_jian_and_po():
    """監 and 潑 are voiced wrong (Qwen3 leans Mainland: 活潑 huó·po with a light tone; Taiwan
    says huópō, 1st tone). Spoken as 1st-tone homophones 堅 (jiān) / 坡 (pō); captions keep the original characters."""
    assert speech_text("沒辦法監看你的螢幕畫面喔。") == "沒辦法堅看你的螢幕畫面喔。"
    assert speech_text("我今天的個性很活潑喔。") == "我今天的個性很活坡喔。"


def test_shipped_rules_file_is_valid_and_complete():
    r = load_rules()
    assert r["sentence_final"]["呢"] == "喔" and "嗯" in r["collapse"] and "你" in r["keep_after"]


def test_missing_or_broken_rules_file_fails_loudly(tmp_path):
    import pytest
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ValueError):
        load_rules(bad)
    with pytest.raises(FileNotFoundError):
        load_rules(tmp_path / "nope.json")


def test_speech_final_ne_becomes_ou():
    assert speech_text("這部分要由你確認才行呢。") == "這部分要由你確認才行喔。"
    assert speech_text("這部分要由你確認才行呢～") == "這部分要由你確認才行喔～"
    assert speech_text("這部分要由你確認才行呢，") == "這部分要由你確認才行喔，"
    assert speech_text("這部分要由你確認才行呢") == "這部分要由你確認才行喔"


def test_speech_question_ne_is_kept():
    assert speech_text("那你呢？") == "那你呢？"
    assert speech_text("這樣可以呢?") == "這樣可以呢?"


def test_speech_pronoun_ne_question_is_kept_even_without_question_mark():
    for t in ["那你呢，", "你呢", "你呢～", "那他呢。", "我呢，我也想知道。"]:
        assert speech_text(t) == t, t
    assert speech_text("這樣可以呢？沒問題呢。") == "這樣可以呢？沒問題喔。"


def test_speech_ne_inside_word_or_mid_sentence_is_kept():
    assert speech_text("他在呢喃，聲音很小。") == "他在呢喃，聲音很小。"
    assert speech_text("呢，我想想。") == "呢，我想想。"  # a lone filler at clause start is not a sentence particle


def test_speech_repeated_hmm_collapses():
    assert speech_text("嗯嗯，") == "嗯，"
    assert speech_text("嗯嗯～我來看一下，") == "嗯～我來看一下，"
    assert speech_text("嗯嗯嗯好") == "嗯好"
    assert speech_text("嗯，") == "嗯，"


def test_cut_at_punctuation():
    assert clause_cut("好啊，我來看一下") == 3


def test_cut_at_space_between_chinese():
    buf = "好啊 我來看"
    assert buf[: clause_cut(buf)].strip() == "好啊"


def test_no_cut_when_short_and_unpunctuated():
    assert clause_cut("我來看一下") == 0


def test_forced_cut_after_14_chars():
    assert clause_cut("一" * 20) == 14


def test_forced_cut_never_splits_english_word():
    buf = "我現在幫你打開電腦裡的" + "GoogleChromeBrowser" + "好嗎"  # 14th char lands inside "Google..."
    cut = clause_cut(buf)
    assert 0 < cut <= 14
    assert not (buf[cut - 1].isascii() and buf[cut - 1].isalnum() and buf[cut].isascii() and buf[cut].isalnum())


def test_clean_drops_hindi_and_emoji():
    assert clean("好的 नमस्ते 😀沒問題") == "好的 沒問題"


def test_clean_keeps_latin_and_digits():
    assert clean("好 Chrome 第3個") == "好 Chrome 第3個"


def test_clean_converts_to_traditional_taiwan():
    assert clean("软件和内存") == "軟體和記憶體"
    assert clean("項目的權限類型") == "項目的權限類型"  # already Traditional: no phrase rewrite


def test_stop_word_hit_user_phrases():
    from clauses import stop_word_hit
    for s in ["停停停", "停，停，停", "等下等下", "等一下 等一下", "等等等等", "哎 等一下，等一下啦", "停 停 停 停", "聽聽聽聽聽。", "聽，聽，聽"]:
        assert stop_word_hit(s), s


def test_stop_word_hit_ignores_ordinary_speech():
    from clauses import stop_word_hit
    for s in ["等一下再說", "停車場", "等等我", "你等一下", "停停", "我等下過去", "等等等", "聽聽看", "庭院"]:
        assert not stop_word_hit(s), s


def test_parse_attachments_and_label():
    import base64
    import server
    jpg = base64.b64encode(b"\xff\xd8\xff fake jpeg").decode()
    ev = {"type": "attach", "text": "  這是什麼？ ",
          "images": [{"mime": "image/jpeg", "data": jpg}, {"mime": "image/gif", "data": jpg}, {"mime": "image/png", "data": "!!notb64"}],
          "files": [{"name": "a.txt", "text": "hello"}, {"name": "empty.txt", "text": "  "}]}
    images, files, text = server.parse_attachments(ev)
    assert [m for m, _ in images] == ["image/jpeg"]          # gif and bad base64 dropped
    assert files == [("a.txt", "hello")] and text == "這是什麼？"
    assert server.attachment_label(1, ["a.txt"], text) == "[圖片] [檔案 a.txt] 這是什麼？"
    assert server.attachment_label(2, [], "") == "[圖片] [圖片]"


# --- Gemini spaces out the user's words ("你 現 在 可 以") ------------------------------------------------
from clauses import CjkSpacer, fix_terms, tighten_cjk  # noqa: E402


def test_tighten_drops_spaces_between_cjk_as_gemini_sent_them():
    # verbatim from server.log  (Gemini input transcription)
    assert tighten_cjk("你 現 在 查 得 到 我 的 工 作 ? 哪 些 沒 做 ? 哪 些 做 好 了 ?") == "你現在查得到我的工作?哪些沒做?哪些做好了?"
    assert tighten_cjk("你 查 不 到 我 的 repo 。") == "你查不到我的 repo。"
    assert tighten_cjk("我 的 GitHub 你 也 看 不 到 。") == "我的 GitHub 你也看不到。"


def test_tighten_keeps_english_spacing():
    assert tighten_cjk("點完送回去， Project Alpha 就照著拍囉。") == "點完送回去，Project Alpha 就照著拍囉。"
    assert tighten_cjk("de du du du du du") == "de du du du du du"
    assert tighten_cjk("Hi, there. OK? yes") == "Hi, there. OK? yes"
    assert tighten_cjk("用 Claude Code 跑 3 次") == "用 Claude Code 跑 3 次"
    assert tighten_cjk("こ ん に ち は 안 녕") == "こんにちは안녕"


def test_spacer_joins_fragments_without_cjk_gaps_but_keeps_english_gaps():
    s = CjkSpacer()
    parts = [s.feed(x) for x in ["你 現 ", " 在 可 以", " 聽 到 ", "我 的 ", "GitHub", " 嗎 ?"]]
    assert "".join(parts) == "你現在可以聽到我的 GitHub 嗎?"
    s.reset()
    assert s.feed(" 好") == "好"  # nothing before: a leading space is dropped
    s = CjkSpacer()
    assert "".join(s.feed(x) for x in ["hello ", "world", " ", "你好"]) == "hello world 你好"


def test_tighten_keeps_the_space_after_an_english_sentence():
    assert tighten_cjk("ok. 好") == "ok. 好"
    assert tighten_cjk("what? 你說") == "what? 你說"
    assert tighten_cjk("好嗎? 哪 些") == "好嗎?哪些"


def test_misheard_claude_becomes_claude():
    assert fix_terms("叫 Cloud 幫我查") == "叫 Claude 幫我查"
    assert fix_terms("打開cloud code") == "打開Claude code"
    assert fix_terms("克勞德App有沒有在跑") == "ClaudeApp有沒有在跑"


def test_real_cloud_products_are_kept():
    for s in ("Cloudflare 的 Worker", "Cloud flare", "Google Cloud 帳號", "googlecloud", "iCloud 照片", "Cloudy"):
        assert fix_terms(s) == s


def test_spacer_fixes_claude_across_fragments():
    s = CjkSpacer()
    assert "".join(s.feed(f) for f in ["請", " Cloud", " 幫我"]) == "請 Claude 幫我"
    s = CjkSpacer()
    assert "".join(s.feed(f) for f in ["我的 Google", " Cloud 帳號"]) == "我的 Google Cloud 帳號"


def test_first_cut_speaks_the_first_fragment_without_punctuation():
    from clauses import first_cut
    assert first_cut("好～這是因為待命席是讓你") == len("好～這是因為待命席是讓你")
    assert first_cut("好～") == 0                      # too short: wait for more
    assert first_cut("好～repo 就在 Goo") == len("好～repo 就在 ")  # never inside an English word
    assert first_cut("Google") == 0


def test_clean_drops_whole_kaomoji():
    """the local brain ended with "(´▽`)" and the caption showed "(`)"."""
    assert clean("想聊什麼嗎？(´▽`)") == "想聊什麼嗎？"
    assert clean("好喔（＾_＾）") == "好喔"
    assert clean("見第(1)點（笑）") == "見第(1)點（笑）"
