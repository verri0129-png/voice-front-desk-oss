"""Which local brain runs, by available memory."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "brain"))
from switch import Switcher, available_gb  # noqa: E402


def make():
    return Switcher(["e128-ha", "qwenpaw"], {"e128-ha": 13, "qwenpaw": 5}, down_below_gb=4, up_above_gb=8, hold_s=300)


def test_starts_big_only_with_room_to_spare():
    assert make().start(30) == "e128-ha"
    assert make().start(20) == "qwenpaw"  # 20 − 13 = 7 < 8


def test_low_memory_switches_down_at_once():
    s = make()
    assert s.decide("e128-ha", 5, 0) is None
    assert s.decide("e128-ha", 3.5, 30) == "qwenpaw"


def test_switching_down_frees_memory_but_does_not_flap_back():
    s = make()  # after the switch 8 GB came back: 3.5 → 11.5, room = 11.5 − 8 = 3.5
    assert all(s.decide("qwenpaw", 11.5, t) is None for t in range(0, 1000, 30))


def test_back_to_big_only_after_five_minutes_of_room():
    s = make()
    assert s.decide("qwenpaw", 17, 0) is None
    assert s.decide("qwenpaw", 17, 270) is None
    assert s.decide("qwenpaw", 17, 300) == "e128-ha"


def test_a_dip_restarts_the_five_minutes():
    s = make()
    s.decide("qwenpaw", 17, 0)
    s.decide("qwenpaw", 10, 200)  # room 2: the clock stops
    assert s.decide("qwenpaw", 17, 330) is None
    assert s.decide("qwenpaw", 17, 630) == "e128-ha"


def test_nothing_loaded_tries_again():
    assert make().decide(None, 30, 0) == "e128-ha"
    assert make().decide(None, 10, 0) == "qwenpaw"


def test_fake_available_memory_file(tmp_path, monkeypatch):
    f = tmp_path / "avail"
    f.write_text("6.5\n")
    monkeypatch.setenv("LOCALLLM_FAKE_AVAIL", str(f))
    assert available_gb() == 6.5


def test_real_available_memory_reads_vm_stat(monkeypatch):
    monkeypatch.delenv("LOCALLLM_FAKE_AVAIL", raising=False)
    assert 0 < available_gb() < 1000


def test_pinned_small_goes_down_and_never_up():
    s = make()
    s.pin("qwenpaw")
    assert s.decide("e128-ha", 60, 0) == "qwenpaw"  # plenty of memory: still down
    assert all(s.decide("qwenpaw", 60, t) is None for t in range(0, 2000, 30))
    assert s.start(60) == "qwenpaw"


def test_pinning_the_big_one_is_auto_again():
    s = make()
    s.pin("qwenpaw")
    s.pin("e128-ha")
    assert s.pinned is None
    assert s.start(30) == "e128-ha" and s.start(20) == "qwenpaw"  # low memory still keeps the small one
    assert s.decide("e128-ha", 3.5, 0) == "qwenpaw"


def test_pinned_cloud_unloads_and_stays_empty():
    """大腦選「Gemini（雲端）」: unload the local brain to free memory, never load one back on its own."""
    s = make()
    s.pin("gemini")
    assert s.pinned == "gemini"
    assert s.decide("e128-ha", 60, 0) == "gemini" and s.decide("qwenpaw", 60, 0) == "gemini"  # = unload
    assert all(s.decide(None, 60, t) is None for t in range(0, 2000, 30))  # nothing loaded stays nothing
    assert s.start(60) is None


def test_leaving_cloud_loads_by_memory_again():
    s = make()
    s.pin("gemini")
    s.pin("e128-ha")
    assert s.pinned is None and s.decide(None, 30, 0) == "e128-ha"
    s.pin("gemini")
    s.pin("qwenpaw")
    assert s.decide(None, 60, 0) == "qwenpaw"
