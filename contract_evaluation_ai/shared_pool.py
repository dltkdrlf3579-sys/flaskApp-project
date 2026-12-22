"""A post owns its futures, while concurrent posts share the worker's threads."""
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock

from .run_store import file_cancel_event


class SharedPool:
    _lock = Lock()
    _pools = {}

    def __init__(self, name, workers):
        self.name = name
        self.workers = workers
        self._pending = {}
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
            self._pending[future] = file_cancel_event()
        future.add_done_callback(self._finished)
        return future

    def _finished(self, future):
        with self._pending_lock:
            self._pending.pop(future, None)

    def detach(self, future):
        """Called after the file's cancellation fence is set. Python cannot
        interrupt a native read, so don't join that read on the result path."""
        self._finished(future)
        future.cancel()

    def __exit__(self, *exc):
        # Wait only for this post. A file task may still be using the image
        # pool, so the pipeline closes its file scope before its image scope.
        with self._pending_lock:
            pending = tuple(self._pending.items())
        remaining = []
        for task, cancelled in pending:
            if cancelled is not None and cancelled.is_set():
                task.cancel()
            else:
                remaining.append(task)
        if remaining:
            wait(remaining)
        with self._lock:
            executor, users = self._pools[self.name]
            if users > 1:
                self._pools[self.name] = (executor, users - 1)
                return
            del self._pools[self.name]
        # Non-detached work (including all work owned by other posts) has
        # already drained. A detached late reader has no permission to write.
        executor.shutdown(wait=False)
