"""asrfix.py: phantom-text blacklists and the context-aware correction table (no models)."""
import json
import os
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import asrfix  # noqa: E402
import textpipe  # noqa: E402


def pcm(amp: float, sec: float = 1.0) -> bytes:
    n = int(sec * asrfix.SR)
    return (amp * 32767 * np.sin(np.arange(n) * 0.1)).astype("<i2").tobytes()


def test_always_phantom_removed_at_any_volume():
    assert asrfix.drop_phantom("謝謝收看", peak=0.5) == ""
    assert asrfix.drop_phantom("謝謝收看。", peak=0.5) == ""
    assert asrfix.drop_phantom("字幕由Amara.org社群提供", peak=0.2) == ""
    assert asrfix.drop_phantom("字幕由 Amara.org 社群提供。", peak=0.2) == ""
    assert asrfix.drop_phantom("幫我找中文字幕的電影", peak=0.5) == "幫我找中文字幕的電影"  # a real request stays


def test_quiet_only_phantom_needs_quiet_audio():
    assert asrfix.drop_phantom("謝謝。", peak=0.01) == ""  # quiet: invented
    assert asrfix.drop_phantom("謝謝。", peak=0.2) == "謝謝。"  # loud: the user really said it
    assert asrfix.drop_phantom("謝謝。", peak=None) == "謝謝。"  # volume unknown: keep


def test_real_sentence_untouched_when_quiet():
    assert asrfix.drop_phantom("幫我查一下工作", peak=0.01) == "幫我查一下工作"


def test_peak_rms_is_loudest_block():
    a = pcm(0.001, 0.5) + pcm(0.3, 0.1) + pcm(0.001, 0.5)
    assert 0.15 < asrfix.peak_rms(a) < 0.25 and asrfix.peak_rms(b"") == 0.0


def test_context_rule_fires_only_with_fitting_words():
    assert asrfix.fix_context("把新版本部屬到伺服器") == "把新版本部署到伺服器"
    assert asrfix.fix_context("他是我的部屬") == "他是我的部屬"  # no need word
    assert asrfix.fix_context("主管叫部屬看版本") == "主管叫部屬看版本"  # block word wins
    assert asrfix.fix_context("這段城市編譯不過") == "這段程式編譯不過"

def test_fix_text_keeps_the_taiwanese_word_for_permission():
    assert "權限" in textpipe.fix_text("这个权限开了没") and "許可權" not in textpipe.fix_text("这个权限开了没")


def test_asr_error_marker_is_dropped():
    # OctoASR writes this for audio it cannot read ( test instance: it reached the brain as if he said it)
    assert asrfix.drop_phantom(textpipe.fix_text("[ERROR] 無法識別該語音。"), 0.3) == ""
    assert asrfix.drop_phantom(textpipe.fix_text("[ERROR] 无法识别该语音。"), None) == ""
    assert asrfix.drop_phantom(textpipe.fix_text("幫我看一下 error log"), 0.3) == "幫我看一下 error log"


def test_voice_input_mac_word_list_fixes_what_she_hears(tmp_path, monkeypatch):
    """One word list for both apps: a variant listed in rewrite_terms.json becomes the right word;
    edits to the file apply without a restart; a missing or broken file changes nothing."""
    f = tmp_path / "rewrite_terms.json"
    f.write_text(json.dumps({"version": 1, "terms": [
        {"text": "Orca", "match": ["Orka", "歐卡"]}, {"text": "詞庫", "match": ["磁庫"]},
        {"text": "詞庫房", "match": ["磁庫房"]}, {"text": "x", "match": ["y"]}]}, ensure_ascii=False))
    monkeypatch.setattr(asrfix, "TERMS_FILE", str(f))
    assert asrfix.fix_user_terms("打開 Orka 那個終端機") == "打開 Orca 那個終端機"
    assert asrfix.fix_user_terms("去磁庫房找") == "去詞庫房找" and asrfix.fix_user_terms("y") == "y"
    f.write_text(json.dumps({"terms": [{"text": "Qwen", "match": ["千問"]}]}, ensure_ascii=False))
    os.utime(f, (1, 1))
    assert asrfix.fix_user_terms("Herder 跟千問") == "Herder 跟Qwen"
    f.write_text("{broken")
    os.utime(f, (2, 2))
    assert asrfix.fix_user_terms("Herder") == "Herder"
    monkeypatch.setattr(asrfix, "TERMS_FILE", str(tmp_path / "missing.json"))
    assert asrfix.fix_user_terms("Herder") == "Herder"
