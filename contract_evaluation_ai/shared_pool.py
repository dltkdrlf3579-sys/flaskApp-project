"""A post owns its futures, while concurrent posts share the worker's threads."""
from collections import Counter, OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from threading import Lock

from .run_store import file_cancel_event


class _FairExecutor:
    """Only put runnable work on threads. Keep each post's backlog separate."""

    def __init__(self, name, workers):
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self.workers = workers
        self.running = 0
        self.active = Counter()
        self.queues = OrderedDict()
        self.lock = Lock()

    def submit(self, owner, fn, args, kwargs):
        future = Future()
        with self.lock:
            queue = self.queues.setdefault(owner, deque())
            queue.append((future, fn, args, kwargs))
            if self.running < self.workers:
                self.running += 1
                try:
                    self.pool.submit(self._drain)
                except BaseException:
                    self.running -= 1
                    queue.pop()
                    if not queue:
                        del self.queues[owner]
                    raise
        return future

    def _drain(self):
        while True:
            with self.lock:
                if not self.queues:
                    self.running -= 1
                    return
                # Give the next free thread to the least-served waiting post.
                # Rotate ties; a lone post can always use the entire pool.
                owner = min(self.queues, key=self.active.__getitem__)
                queue = self.queues[owner]
                future, fn, args, kwargs = queue.popleft()
                if queue:
                    self.queues.move_to_end(owner)
                else:
                    del self.queues[owner]
                if not future.set_running_or_notify_cancel():
                    continue
                self.active[owner] += 1
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                with self.lock:
                    self.active[owner] -= 1
                    if not self.active[owner]:
                        del self.active[owner]
                    if owner in self.queues:
                        self.queues.move_to_end(owner)

    def shutdown(self, wait):
        self.pool.shutdown(wait=wait)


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
                self._pools[self.name] = (_FairExecutor(self.name, self.workers), 0)
            self._executor, users = self._pools[self.name]
            self._pools[self.name] = (self._executor, users + 1)
        return self

    def submit(self, fn, *args, **kwargs):
        future = self._executor.submit(self, fn, args, kwargs)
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
