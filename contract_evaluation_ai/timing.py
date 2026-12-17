"""Per-run timing, with no prompts, filenames or employee details in log fields."""
from collections import Counter
from contextlib import contextmanager
from threading import Lock
from time import monotonic


class RequestTimes:
    def __init__(self):
        self.lock = Lock()
        self.calls = Counter()
        self.failures = Counter()
        self.wait_seconds = self.http_seconds = 0.0
        self.active = self.peak = 0

    @contextmanager
    def sending(self, kind, queued):
        began = monotonic()
        with self.lock:
            self.wait_seconds += began - queued
            self.calls[kind] += 1
            self.active += 1
            self.peak = max(self.active, self.peak)
        try:
            yield
        except Exception as exc:
            with self.lock:
                self.failures[type(exc).__name__] += 1
            raise
        finally:
            with self.lock:
                self.active -= 1
                self.http_seconds += monotonic() - began

    def summary(self):
        with self.lock:
            return dict(calls=dict(self.calls), transport_errors=dict(self.failures), peak=self.peak,
                        summed_wait_s=round(self.wait_seconds, 2), summed_http_s=round(self.http_seconds, 2))
