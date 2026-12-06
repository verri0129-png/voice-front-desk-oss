import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # voice-front-desk/: common.py
import voices  # noqa: E402


@pytest.mark.skipif(not (Path(__file__).resolve().parents[1] / "refs" / "sweetb-long.wav").is_file(),
                    reason="reference audio is not shipped: add your own (see duplex/refs/README.md)")
def test_every_voice_has_qwen_ref_breeze_ref_and_anchor_files():
    assert set(voices.VOICES) == set(voices.BREEZE_VOICES) == set(voices.ANCHORS)
    for name in voices.VOICES:
        for path in (voices.VOICES[name][1], voices.BREEZE_VOICES[name][1], voices.ANCHORS[name]):
            assert Path(path).is_file(), f"{name}: missing {path}"
        assert voices.VOICES[name][2].strip() and voices.BREEZE_VOICES[name][2].strip()


def test_default_voice_and_engine_exist():
    assert voices.DEFAULT in voices.VOICES and voices.DEFAULT_ENGINE in voices.ENGINES


def test_requested_voices_are_present():  # user's picks : casual, sweet-b, warm, voicebase
    assert {"casual", "sweetb", "warm", "voicebase"} <= set(voices.VOICES)


def test_drama_menu_skips_voices_missing_from_voices_json(tmp_path):
    import json
    import os
    import subprocess
    (tmp_path / "voices.json").write_text(json.dumps({"model": "m", "P4": {"ref": "P4.wav", "ref_text": "嗨"},
                                                      "P1": {"ref": "P1.wav", "ref_text": "你好"}}))
    out = subprocess.run([sys.executable, "-c", "import voices; print(list(voices.VOICES), voices.DEFAULT)"],
                         cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, check=True,
                         env={**os.environ, "DUPLEX_DRAMA": "1", "DRAMA_VOICES_DIR": str(tmp_path),
                              "PYTHONPATH": str(Path(__file__).resolve().parents[2])}).stdout
    assert out.strip() == "['p1', 'p4'] p4"


def _menu(env_extra, code="print(list(voices.VOICES), sorted(voices.BREEZE_VOICES) == sorted(voices.VOICES) == sorted(voices.ANCHORS), voices.DEFAULT)"):
    import os
    import subprocess
    return subprocess.run([sys.executable, "-c", "import voices; " + code],
                          cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, check=True,
                          env={**{k: v for k, v in os.environ.items() if k != "DUPLEX_DRAMA"}, **env_extra,
                               "PYTHONPATH": str(Path(__file__).resolve().parents[2])}).stdout.strip()


def test_dots_menu_adds_the_drama3_voices_as_clones(tmp_path):  # user : dots 用 Drama 3 的參考音複製聲音
    import json
    (tmp_path / "voices.json").write_text(json.dumps({"model": "m", "P4": {"ref": "P4.wav", "ref_text": "嗨"},
                                                      "P1": {"ref": "P1.wav", "ref_text": "你好"}}))
    out = _menu({"DRAMA_VOICES_DIR": str(tmp_path)})
    assert out.startswith("['sweetb',") and "'p4'" in out and "'p1'" in out
    assert out.endswith("True sweetb")


def test_dots_menu_without_drama3_folder_is_unchanged(tmp_path):
    assert _menu({"DRAMA_VOICES_DIR": str(tmp_path / "none")}) == \
        "['sweetb', 'lively', 'casual', 'voicebase', 'warm', 'anchor'] True sweetb"



def test_dots_menu_prefers_dots_only_sample(tmp_path):
    import json
    (tmp_path / "voices.json").write_text(json.dumps({"P4": {"ref": "P4.wav", "ref_text": "舊", "dots_ref": "P4-dots.wav", "dots_ref_text": "新"}}))
    out = _menu({"DRAMA_VOICES_DIR": str(tmp_path)}, "print(voices.VOICES['p4'])")
    assert "P4-dots.wav" in out and "'新'" in out
