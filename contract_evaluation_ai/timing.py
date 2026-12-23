"""Per-run timing, with no prompts, filenames or employee details in log fields."""
from collections import Counter
from contextlib import contextmanager
from contextvars import copy_context
import json
import logging
import sys
from threading import Event, Lock, Thread, get_ident
from time import monotonic, time

from requests.exceptions import Timeout

from .request_trace import log_summary, read_timeout
from .run_store import RunOwnershipLost, job_write_connection, file_scope


class FileProgress:
    """Track work, not the age of a job or the liveness of its heartbeat."""
    def __init__(self, fid, retry=0):
        self.fid = str(fid)
        self.retry = retry
        self.ident = None
        self.lock = Lock()
        self.expired = Event()
        self.busy = 0
        self.step = "queued"
        self.changed = monotonic()

    def touch(self, step=None, *, busy=0):
        with self.lock:
            if step:
                self.step = step
                self.ident = get_ident()
            self.busy += busy
            self.changed = monotonic()

    def snapshot(self):
        with self.lock:
            return dict(step=self.step, idle=int(monotonic()-self.changed), busy=self.busy)

    def expire(self, seconds, *, stranded=False):
        with self.lock:
            if (self.busy or (self.step == "queued" and not stranded) or self.expired.is_set()
                    or monotonic() - self.changed < seconds):
                return False
            self.expired.set()
        # Only names and line numbers from our own code. No frame locals.
        frame = sys._current_frames().get(self.ident)
        stack = []
        while frame:
            if "contract_evaluation_ai" in frame.f_code.co_filename:
                stack.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
            frame = frame.f_back
        logging.warning("계약평가 첨부 %s 진행 정체 · %s · %s", self.fid, self.step, " <- ".join(stack))
        return True


class RequestTimes:
    def __init__(self, limit=1, file_limit=1, total=0):
        self.lock = Lock()
        self.started = monotonic()
        self.limit, self.file_limit, self.total = limit, file_limit, total
        self.calls = Counter()
        self.failures = Counter()
        self.diagnostics = {"text": Counter(), "image": Counter()}
        self.counts = Counter()
        self.seconds = Counter()
        self.finished = Counter()
        self.wait_seconds = self.http_seconds = 0.0
        self.active = self.peak = 0
        self.file_tasks = {}
        self.pressure = None

    @contextmanager
    def file(self, progress):
        with self.lock:
            self.file_tasks[progress.fid] = progress
        try:
            with file_scope(progress), self.during("files"):
                yield
        finally:
            with self.lock:
                if self.file_tasks.get(progress.fid) is progress:
                    self.file_tasks.pop(progress.fid)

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
                is_read_timeout = read_timeout(exc)
                self.failures["ReadTimeout" if is_read_timeout else type(exc).__name__] += 1
                if is_read_timeout or isinstance(exc, (Timeout, TimeoutError)):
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

    def record_attempt(self, event):
        # Keep failed attempts out of the successful response latency.
        with self.lock:
            stats = self.diagnostics[event["kind"]]
            if event["result"] == "ok":
                stats["ok"] += 1
                stats["ok_ms"] += event["http_ms"]
                stats["ok_over_180s"] += int(event["http_ms"] > 180000)
            elif event["result"] == "ReadTimeout":
                stats["timeout_" + event["stage"]] += 1
            else:
                stats["other_errors"] += 1

    def image_window(self, maximum):
        # Share about two waves of look-ahead across active files. A lone
        # long scan can still use every available image worker.
        with self.lock:
            files = max(1, self.counts["files"])
            return min(maximum, self.limit, (2 * self.limit + files - 1) // files)

    def summary(self):
        limits = (self.pressure.snapshot(self.limit) if self.pressure else
                  dict(effective_limit=self.limit, cooldown_s=0))
        with self.lock:
            stats = {k: self.counts[k] for k in (
                "image", "text", "rate_wait", "gateway_wait", "fair_wait", "slot_wait", "waiting", "queued", "files",
                "completed", "timeout", "retries", "recovered", "backoff", "stalled_files", "file_retries")}
            for kind in ("image", "text"):
                n = self.finished[kind]
                stats["avg_" + kind] = round(self.seconds[kind] / n, 1) if n else None
                timing = self.diagnostics[kind]
                if timing:
                    stats[kind + "_http"] = {
                        "ok": timing["ok"],
                        "ok_avg_s": round(timing["ok_ms"] / timing["ok"] / 1000, 1) if timing["ok"] else None,
                        "ok_over_180s": timing["ok_over_180s"],
                        "timeout_before_headers": timing["timeout_before_headers"],
                        "timeout_body": timing["timeout_body"],
                        "other_errors": timing["other_errors"],
                    }
            files = {fid: task.snapshot() for fid, task in self.file_tasks.items() if not task.expired.is_set()}
            if self.file_tasks:
                stats["files"] = len(files)
            return dict(**stats, **limits, file_steps=files, calls=dict(self.calls), transport_errors=dict(self.failures), peak=self.peak,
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
            stats = self.summary()
            log_summary(job_id, stats)
            logging.info("계약평가 job=%s api=%s", job_id, stats)
