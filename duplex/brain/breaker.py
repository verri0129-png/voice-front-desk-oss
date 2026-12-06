"""Breaker: after the local brain fails, answer with Gemini until probes prove it is back."""
import time

LOCAL, TRIPPED = "local", "tripped"


class Breaker:
    """Local/Gemini switch; a normal trip needs two good probes, an activation trip only one."""

    def __init__(self, clock=time.monotonic, first_s=60.0, max_s=600.0):
        self.clock, self.first_s, self.max_s = clock, first_s, max_s
        self.state = LOCAL
        self.reason = None
        self.need = 2
        self.good = 0
        self.interval = first_s
        self.next_at = 0.0

    def use_local(self) -> bool:
        return self.state == LOCAL

    def trip(self, reason: str) -> str | None:
        if self.state == TRIPPED:
            return None
        self.state, self.reason, self.need, self.good = TRIPPED, reason, 2, 0
        self.interval = self.first_s
        self.next_at = self.clock() + self.interval
        return "brain_trip"

    def activated(self) -> None:
        self.state, self.reason, self.need, self.good = TRIPPED, "activate", 1, 0
        self.interval = self.first_s / 2  # probed at once; a failure doubles it to first_s
        self.next_at = self.clock()

    def probe_due(self) -> bool:
        return self.state == TRIPPED and self.clock() >= self.next_at

    def probe_result(self, ok: bool) -> str | None:
        if self.state != TRIPPED:
            return None
        if not ok:
            self.good = 0
            self.interval = min(self.interval * 2, self.max_s)
            self.next_at = self.clock() + self.interval
            return None
        self.good += 1
        if self.good < self.need:
            self.next_at = self.clock() + self.interval
            return None
        self.state, self.reason, self.good = LOCAL, None, 0
        self.interval = self.first_s
        self.next_at = 0.0
        return "brain_restore"
