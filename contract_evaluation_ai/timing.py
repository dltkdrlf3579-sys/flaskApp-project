"""Per-run timing, with no prompts, filenames or employee details in log fields."""
from collections import Counter
from contextlib import contextmanager
from contextvars import copy_context
import json
import logging
from threading import Event, Lock, Thread
from time import monotonic, time

from requests.exceptions import Timeout

from .run_store import RunOwnershipLost, job_write_connection


class RequestTimes:
    def __init__(self, limit=1, file_limit=1, total=0):
        self.lock = Lock()
        self.started = monotonic()
        self.limit, self.file_limit, self.total = limit, file_limit, total
        self.calls = Counter()
        self.failures = Counter()
        self.counts = Counter()
        self.seconds = Counter()
        self.finished = Counter()
        self.wait_seconds = self.http_seconds = 0.0
        self.active = self.peak = 0

    def add(self, key, delta=1):
        with self.lock:
            self.counts[key] += delta

    @contextmanager
    def during(self, key):
        self.add(key)
        try:
            yield
        finally:
            self.add(key, -1)

    @contextmanager
    def sending(self, kind, queued):
        began = monotonic()
        with self.lock:
            self.wait_seconds += began - queued
            self.calls[kind] += 1
            self.active += 1
            self.counts[kind] += 1
            self.peak = max(self.active, self.peak)
        try:
            yield
        except Exception as exc:
            with self.lock:
                self.failures[type(exc).__name__] += 1
                if isinstance(exc, (Timeout, TimeoutError)):
                    self.counts["timeout"] += 1
            raise
        finally:
            with self.lock:
                self.active -= 1
                self.counts[kind] -= 1
                duration = monotonic() - began
                self.http_seconds += duration
                self.seconds[kind] += duration
                self.finished[kind] += 1

    def image_window(self, maximum):
        # Share about two waves of look-ahead across active files. A lone
        # long scan can still use every available image worker.
        with self.lock:
            files = max(1, self.counts["files"])
            return min(maximum, self.limit, (2 * self.limit + files - 1) // files)

    def summary(self):
        with self.lock:
            stats = {k: self.counts[k] for k in (
                "image", "text", "rate_wait", "slot_wait", "waiting", "queued", "files",
                "completed", "timeout", "retries", "recovered", "backoff")}
            for kind in ("image", "text"):
                n = self.finished[kind]
                stats["avg_" + kind] = round(self.seconds[kind] / n, 1) if n else None
            return dict(**stats, calls=dict(self.calls), transport_errors=dict(self.failures), peak=self.peak,
                        limit=self.limit, file_limit=self.file_limit, total=self.total, active=self.active,
                        elapsed=int(monotonic() - self.started), sampled_at=int(time()),
                        summed_wait_s=round(self.wait_seconds, 2), summed_http_s=round(self.http_seconds, 2))

    def _save(self, job_id, *, initial=False):
        # An older database can still run evaluations before migration 018.
        with job_write_connection(job_id) as conn:
            if initial and not conn.execute(
                """SELECT 1 FROM pg_attribute WHERE attrelid='contract_evaluation_jobs'::regclass
                   AND attname='api_metrics' AND NOT attisdropped"""
            ).fetchone():
                logging.warning("계약평가 실시간 통계 비활성 · 018 마이그레이션 미적용")
                return False
            conn.execute("UPDATE contract_evaluation_jobs SET api_metrics=%s::jsonb WHERE id=%s",
                         (json.dumps(self.summary()), job_id))
        return True

    @contextmanager
    def reporting(self, job_id):
        stop = Event()

        def publish(initial=False):
            try:
                return self._save(job_id, initial=initial)
            except RunOwnershipLost:
                stop.set()
                return False
            except Exception:
                logging.exception("계약평가 호출 통계 저장 실패 job=%s", job_id)
                return True

        def run():
            while not stop.wait(5):
                if not publish():
                    return

        enabled = publish(initial=True)
        if enabled:
            thread = Thread(target=copy_context().run, args=(run,), daemon=True,
                            name=f"contract-metrics-{job_id}")
            thread.start()
        try:
            yield
        finally:
            stop.set()
            if enabled:
                thread.join(timeout=1)
                if not thread.is_alive():
                    publish()
            logging.info("계약평가 job=%s api=%s", job_id, self.summary())
