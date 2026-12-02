"""Process-local admission with a total cap and per-identity shares."""

from collections import Counter
from threading import Lock


class RequestCapacity:
    def __init__(self, maximum, **limits):
        self.maximum = maximum
        self.limits = limits
        self.active = 0
        self.counts = Counter()
        self.lock = Lock()

    def acquire(self, **subjects):
        with self.lock:
            for kind, identity in subjects.items():
                if self.counts[kind, identity] >= self.limits[kind]:
                    return 429
            if self.active >= self.maximum:
                return 503
            self.active += 1
            self.counts.update(subjects.items())
        return None

    def release(self, **subjects):
        with self.lock:
            self.active -= 1
            for key in subjects.items():
                self.counts[key] -= 1
                if self.counts[key] == 0:
                    del self.counts[key]
