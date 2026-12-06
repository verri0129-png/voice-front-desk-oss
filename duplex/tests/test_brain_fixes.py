"""live test: the local brain said 「現在是 2024 年」 and stopped mid-sentence (left alone: the user said long answers only came up because of the test)."""
import sys
from pathlib import Path


def test_local_brain_gets_todays_date():
    import time
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "brain"))
    import complete as L
    out = L.with_clock([{"role": "assistant", "content": "嗨"}, {"role": "user", "content": "今天幾號"}])
    assert out[0]["content"] == "嗨" and out[1]["content"].endswith("今天幾號")
    assert f"{time.localtime().tm_year} 年" in out[1]["content"]
    assert L.with_clock([{"role": "tool", "content": "{}"}]) == [{"role": "tool", "content": "{}"}]
    src = (Path(__file__).resolve().parent.parent / "localllm_server.py").read_text()
    assert "complete.with_clock(" in src  # the server starts a brain on import

