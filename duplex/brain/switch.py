"""Which brain to run, by available memory (no MLX here: the counter's tests import it).

Brains are ordered big → small in brains.json "_switch.order". Rules (the two thresholds differ so it does not flap):
  start:        the big brain if, after loading it, at least up_above_gb would stay free; else the small one.
  on the big:   available < down_below_gb                                  → the small one, now.
  on the small: available − (need_big − need_small) ≥ up_above_gb, held hold_s without a break → the big one.
  none loaded (both failed): try the start rule again on every check.
  pinned to the small one (the App's 大腦 menu): go to it and never up; pinned None / the big one = the rules above.
  pinned to CLOUD (大腦「Gemini（雲端）」): unload whatever runs and load nothing (the counter's Gemini answers).
"Available" = free + inactive + speculative pages (vm_stat; purgeable pages already sit in those queues), read-only; LOCALLLM_FAKE_AVAIL names a file
holding a number of GB to use instead (tests)."""
import os
import re
import subprocess

CLOUD = "gemini"  # not a local brain: decide returning it means "unload, keep nothing loaded"


def available_gb() -> float:
    fake = os.environ.get("LOCALLLM_FAKE_AVAIL")
    if fake:
        return float(open(fake).read().strip())
    out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=10).stdout
    page = int(re.search(r"page size of (\d+) bytes", out).group(1))
    n = {k: int(v) for k, v in re.findall(r"Pages (free|inactive|speculative):\s+(\d+)\.", out)}
    return sum(n.values()) * page / 1e9


class Switcher:
    def __init__(self, order: list, need_gb: dict, down_below_gb: float, up_above_gb: float, hold_s: float):
        self.big, self.small = order[0], order[-1]
        self.need, self.down, self.up, self.hold = need_gb, down_below_gb, up_above_gb, hold_s
        self.good_since = None  # when the "room for the big one" condition started holding
        self.pinned = None  # the small one: stay on it whatever the memory (set by POST /pin)

    def pin(self, name: str | None) -> None:
        self.pinned = name if name in (self.small, CLOUD) else None
        self.good_since = None

    def start(self, avail: float) -> str | None:
        if self.pinned == CLOUD:
            return None
        if self.pinned:
            return self.small
        return self.big if avail - self.need[self.big] >= self.up else self.small

    def decide(self, current: str | None, avail: float, now: float) -> str | None:
        """The brain to switch to now, or None to stay."""
        if self.pinned == CLOUD:
            return CLOUD if current is not None else None
        if current is None:
            return self.start(avail)
        if self.pinned:
            return self.small if current != self.small else None
        if current == self.big:
            self.good_since = None
            return self.small if avail < self.down else None
        room = avail - (self.need[self.big] - self.need[self.small])
        if room < self.up:
            self.good_since = None
            return None
        if self.good_since is None:
            self.good_since = now
        if now - self.good_since >= self.hold:
            self.good_since = None
            return self.big
        return None
