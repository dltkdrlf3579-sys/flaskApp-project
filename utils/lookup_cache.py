"""Bounded in-process reuse for read-only lookup results."""

from collections import OrderedDict
from concurrent.futures import Future
from threading import Lock
from time import monotonic


class LookupCache:
    def __init__(self, capacity, ttl=600):
        self.capacity = capacity
        self.ttl = ttl
        self._lock = Lock()
        self._entries = OrderedDict()
        self._pending = {}

    def get(self, key, load, *, keep=bool):
        # A slow lookup should only delay concurrent callers of that same key.
        with self._lock:
            entry = self._entries.pop(key, None)
            if entry is not None and monotonic() < entry[0]:
                self._entries[key] = entry
                return entry[1]
            pending = self._pending.get(key)
            if pending is None:
                future = self._pending[key] = Future()
        if pending is not None:
            return pending.result()

        try:
            value = load()
            if keep(value):
                with self._lock:
                    self._entries[key] = (monotonic() + self.ttl, value)
                    if len(self._entries) > self.capacity:
                        self._entries.popitem(last=False)
            future.set_result(value)
            return value
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[key]
