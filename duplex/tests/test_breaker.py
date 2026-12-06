"""Breaker transitions and backoff with a fake clock."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "brain"))
from breaker import Breaker  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make():
    clock = Clock()
    return clock, Breaker(clock=clock)


def test_starts_local_and_event_only_on_a_real_trip():
    clock, b = make()
    assert b.state == "local" and b.use_local()
    assert not b.probe_due()
    assert b.probe_result(True) is None  # not tripped: nothing to restore
    assert b.trip("timeout") == "brain_trip"
    assert b.state == "tripped" and not b.use_local()
    assert b.trip("error") is None  # one record per trip
    clock.advance(60)
    assert b.probe_result(True) is None  # first of two good probes, still tripped


def test_a_normal_trip_needs_two_good_probes():
    clock, b = make()
    b.trip("timeout")
    clock.advance(59)
    assert not b.probe_due()
    clock.advance(1)
    assert b.probe_due()
    assert b.probe_result(True) is None
    assert b.state == "tripped"
    clock.advance(60)
    assert b.probe_due()
    assert b.probe_result(True) == "brain_restore"
    assert b.state == "local" and b.use_local()


def test_activation_trip_probes_at_once_and_one_success_restores():
    clock, b = make()
    b.activated()
    assert b.state == "tripped"
    assert b.probe_due()  # due at the same instant
    assert b.probe_result(True) == "brain_restore"
    assert b.use_local()


def test_activation_overrides_a_normal_trip_and_needs_only_one_success():
    clock, b = make()
    b.trip("timeout")
    clock.advance(60)
    assert b.probe_result(True) is None  # one of two already
    b.activated()
    assert b.probe_due()
    assert b.probe_result(True) == "brain_restore"


def test_failed_activation_probe_retries_after_one_minute():
    clk = Clock()
    b = Breaker(clock=clk)
    b.activated()
    assert b.probe_due() and b.probe_result(False) is None
    clk.advance(59)
    assert not b.probe_due()
    clk.advance(1)
    assert b.probe_due() and b.probe_result(True) == "brain_restore"


def test_failed_probes_double_to_a_cap():
    clock, b = make()
    b.trip("error")
    waits = []
    for _ in range(5):
        clock.advance(b.next_at - clock())
        assert b.probe_due()
        before = clock()
        assert b.probe_result(False) is None
        waits.append(b.next_at - before)
    assert waits == [120, 240, 480, 600, 600]
    assert b.state == "tripped"


def test_a_failure_breaks_the_success_streak():
    clock, b = make()
    b.trip("timeout")
    clock.advance(60)
    assert b.probe_result(True) is None
    clock.advance(60)
    assert b.probe_result(False) is None
    clock.advance(120)
    assert b.probe_result(True) is None  # first success after the failure, not the second
    clock.advance(120)
    assert b.probe_result(True) == "brain_restore"


def test_restore_resets_the_interval_for_the_next_trip():
    clock, b = make()
    b.trip("timeout")
    clock.advance(60)
    b.probe_result(True)
    clock.advance(60)
    assert b.probe_result(True) == "brain_restore"
    assert b.trip("timeout") == "brain_trip"
    clock.advance(59)
    assert not b.probe_due()
    clock.advance(1)
    assert b.probe_due()
