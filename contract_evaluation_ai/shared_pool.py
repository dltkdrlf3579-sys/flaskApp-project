"""A post owns its futures, while concurrent posts share the worker's threads."""
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock


class SharedPool:
    _lock = Lock()
    _pools = {}

    def __init__(self, name, workers):
        self.name = name
        self.workers = workers
        self._pending = set()
        self._pending_lock = Lock()

    def __enter__(self):
        with self._lock:
            if self.name not in self._pools:
                self._pools[self.name] = (ThreadPoolExecutor(
                    max_workers=self.workers, thread_name_prefix=self.name), 0)
            self._executor, users = self._pools[self.name]
            self._pools[self.name] = (self._executor, users + 1)
        return self

    def submit(self, fn, *args, **kwargs):
        future = self._executor.submit(fn, *args, **kwargs)
        with self._pending_lock:
            self._pending.add(future)
        future.add_done_callback(self._finished)
        return future

    def _finished(self, future):
        with self._pending_lock:
            self._pending.discard(future)

    def __exit__(self, *exc):
        # Wait only for this post. A file task may still be using the image
        # pool, so the pipeline closes its file scope before its image scope.
        with self._pending_lock:
            remaining = tuple(self._pending)
        wait(remaining)
        with self._lock:
            executor, users = self._pools[self.name]
            if users > 1:
                self._pools[self.name] = (executor, users - 1)
                return
            del self._pools[self.name]
        executor.shutdown()
