"""Bounded look-ahead on a shared pool. All validation and merging stay on the caller."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from .run_store import check_cancelled


class PacketPool(ThreadPoolExecutor):
    def __init__(self, workers, metrics):
        super().__init__(max_workers=workers, thread_name_prefix="contract-text")
        self.metrics = metrics

    def submit(self, fn, *args, **kwargs):
        self.metrics.add("queued")

        def run():
            self.metrics.add("queued", -1)
            return fn(*args, **kwargs)

        try:
            future = super().submit(run)
        except BaseException:
            self.metrics.add("queued", -1)
            raise
        future.add_done_callback(self._release_cancelled)
        return future

    def _release_cancelled(self, future):
        if future.cancelled():
            self.metrics.add("queued", -1)


def ordered_packets(client, values, fn, *, first_alone=False):
    pool = getattr(client, "packet_pool", None)
    width = getattr(client, "packet_parallelism", 1) if pool else 1
    source = iter(values)
    if width <= 1:
        for value in source:
            check_cancelled()
            yield fn(value)
        return
    # Frequently enough for certificates, policies and short plans. Do not
    # read ahead into another file unless the caller needs a second batch.
    if first_alone:
        first = next(source, None)
        if first is None:
            return
        check_cancelled()
        yield fn(first)
    queue = deque()
    try:
        while True:
            while len(queue) < width:
                check_cancelled()
                value = next(source, None)
                if value is None:
                    break
                queue.append(pool.submit(copy_context().run, _invoke, fn, value))
            if not queue:
                break
            yield queue.popleft().result()
    finally:
        for future in queue:
            future.cancel()


def _invoke(fn, value):
    check_cancelled()
    return fn(value)
