"""How much memory is left, and whether that is a problem. No GTK in here."""
import collections
import dataclasses
import time

OK, LOW, CRITICAL = 0, 1, 2
GB = 1024 ** 3
MB = 1024 ** 2


@dataclasses.dataclass
class Sample:
    at: float            # monotonic seconds
    total: int
    available: int       # what programs can still get without swapping
    swap_total: int
    swap_free: int
    some: float          # % of the last 10 s in which something waited for memory
    full: float          # % of the last 10 s in which everything waited for memory

    @property
    def available_pct(self):
        return 100 * self.available / self.total if self.total else 0


def read(root="/proc"):
    info = {}
    with open(f"{root}/meminfo") as f:
        for line in f:
            key, rest = line.split(":", 1)
            info[key] = int(rest.split()[0]) * 1024
    some = full = 0.0
    try:
        with open(f"{root}/pressure/memory") as f:
            for line in f:
                kind, avg10 = line.split()[:2]
                value = float(avg10.split("=")[1])
                if kind == "some":
                    some = value
                else:
                    full = value
    except (OSError, ValueError, IndexError):
        pass                       # kernel without pressure information
    return Sample(time.monotonic(), info["MemTotal"], info.get("MemAvailable", info["MemFree"]),
                  info.get("SwapTotal", 0), info.get("SwapFree", 0), some, full)


class Judge:
    """Turns samples into a level. Goes up quickly, comes down only after a calm spell."""
    UP_SAMPLES = 2
    CALM_SECONDS = 10
    TREND_SECONDS = 5
    SOON_SECONDS = 60
    BLOCKS_BELOW = 20        # % available: above that, falls in blocks look just like opening a few programs

    def __init__(self, warn_pct=12, crit_pct=6):
        self.warn_pct, self.crit_pct = warn_pct, crit_pct
        self.history = collections.deque(maxlen=600)
        self.level = OK
        self.seconds_left = None
        self._above = 0
        self._calm_since = None

    def _trend(self):
        """Seconds until nothing is available at the present rate, or None.
        Only for a steady fall: a program that has just loaded something large is one step, not a leak."""
        last = self.history[-1]
        near = list(self.history)[-40:]
        recent = [s for s in near if last.at - s.at <= self.TREND_SECONDS + 0.5]
        if len(recent) < 5:            # the looks came late: judge by five of them
            recent = [s for s in near[-5:] if last.at - s.at <= 15]
        span = last.at - recent[0].at
        if len(recent) >= 4 and span >= self.TREND_SECONDS - 1:
            rate = (recent[0].available - last.available) / span
            falls = sum(a.available - b.available > rate / 3 * (b.at - a.at) for a, b in zip(recent, recent[1:]))
            if rate > 5 * MB and falls >= len(recent) - 2:
                return max(0.0, last.available / rate)
        # One that takes its memory in blocks: over 20 seconds, falls in at least three of the four quarters.
        long = [s for s in near if last.at - s.at <= 20.5]
        span = last.at - long[0].at
        if span >= 15 and last.available_pct < self.BLOCKS_BELOW:
            rate = (long[0].available - last.available) / span
            quarters = [0.0] * 4
            for a, b in zip(long, long[1:]):
                quarters[min(3, int(4 * (b.at - long[0].at) / (span + 0.001)))] += a.available - b.available
            if rate > 5 * MB and sum(q > rate * span / 12 for q in quarters) >= 3 and quarters[3] > 0:
                return max(0.0, last.available / rate)
        # A very fast one cannot wait five seconds: three falls in a row, each enough to empty it within ten.
        if len(recent) >= 4:
            rates = [(a.available - b.available) / max(0.1, b.at - a.at) for a, b in zip(recent[-4:], recent[-3:])]
            if min(rates) > last.available / 10 and min(rates) > 5 * MB:
                return max(0.0, last.available / min(rates))
        return None

    def raw_level(self, s):
        if s.available_pct < self.crit_pct or s.full >= 15:
            return CRITICAL
        if s.available_pct < self.warn_pct or s.some >= 20:
            return LOW
        if self.seconds_left is not None and self.seconds_left < self.SOON_SECONDS and s.available_pct < 40:
            return LOW
        return OK

    def add(self, s):
        self.history.append(s)
        self.seconds_left = self._trend()
        raw = self.raw_level(s)
        if raw > self.level:
            self._above += 1
            self._calm_since = None
            soon = self.seconds_left is not None and self.seconds_left < self.SOON_SECONDS
            if self._above >= self.UP_SAMPLES or soon:        # a forecast rests on several samples already
                self.level, self._above = raw, 0
        else:
            self._above = 0
            if raw < self.level:
                if self._calm_since is None:
                    self._calm_since = s.at
                elif s.at - self._calm_since >= self.CALM_SECONDS:
                    self.level, self._calm_since = raw, None
            else:
                self._calm_since = None
        return self.level


def size(n):
    """1.4 GB / 620 MB. Same units everywhere in the app."""
    if n >= 0.95 * GB:
        return f"{n / GB:.1f} GB"
    return f"{max(0, n) / MB:.0f} MB"


def duration(seconds):
    s = int(max(0, seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60} min"
