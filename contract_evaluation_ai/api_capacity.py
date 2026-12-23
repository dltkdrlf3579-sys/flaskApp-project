"""PostgreSQL-backed admission for actual outbound requests across portal workers."""
from __future__ import annotations

from collections import Counter, OrderedDict
from contextlib import contextmanager, nullcontext
import hashlib
import logging
import math
import threading
from time import monotonic
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from .database import get_db_connection

from .settings import positive_int
from .run_store import check_active_request, check_cancelled


MAX_PARALLELISM = 100


def llm_parallelism(config):
    return min(MAX_PARALLELISM, positive_int(config, "CONTRACT_LLM", "parallelism", 1),
               positive_int(config, "CONTRACT_LLM", "calls_per_minute", 25))


class _GatewayPressure:
    """Shared by all in-process jobs using one PostgreSQL quota group."""
    _groups = WeakValueDictionary()
    _registry = threading.Lock()

    @classmethod
    def for_group(cls, key):
        with cls._registry:
            group = cls._groups.get(key)
            if group is None:
                group = cls._groups[key] = cls()
            return group

    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0
        self.factor = 1.0
        self.successes = 0
        self.next_recovery = 0.0
        self.fallback_delay = 1.0
        self.waiting = OrderedDict()
        self.active = Counter()

    def _recover(self, now, maximum, success=False):
        # Never require a full wave of slow responses to reopen the quota.
        # A quiet worker also forgets a previous incident without a restart.
        if self.factor >= 1 or now < self.until:
            return
        self.successes += int(success)
        steps = 0
        if now >= self.next_recovery:
            steps = 1 + int((now - self.next_recovery) // 15)
        elif self.successes >= max(1, min(8, int(maximum * self.factor))):
            steps = 1
        if steps:
            self.factor = min(1.0, self.factor + .125 * steps)
            self.next_recovery = now + 15
            self.successes = 0
            if self.factor >= 1:
                self.fallback_delay = 1.0
            logging.info("계약평가 429 회복 · 동시 호출 목표 %d/%d",
                         max(1, int(maximum * self.factor)), maximum)

    def snapshot(self, maximum):
        with self.lock:
            now = monotonic()
            self._recover(now, maximum)
            return dict(effective_limit=max(1, int(maximum * self.factor)),
                        cooldown_s=max(0, math.ceil(self.until - now)))

    def feedback(self, status, delay, maximum):
        # A 504 belongs to one request. Retry/split that packet in the client;
        # only an explicit rate-limit response may slow down unrelated posts.
        if status not in (200, 429):
            return
        now = monotonic()
        with self.lock:
            if status == 200:
                self._recover(now, maximum, success=True)
                return
            self._recover(now, maximum)
            # Honour every Retry-After. Without it, only the failed request
            # takes the full retry delay; do not renew a pause for every reply.
            if delay > 0:
                self.until = max(self.until, now + delay)
            elif now >= self.until:
                self.until = now + self.fallback_delay
                self.fallback_delay = min(10.0, 2 * self.fallback_delay)
            # Use the configured ceiling as the baseline, never the target
            # left by the last failure. Repeated 429s extend the time penalty
            # instead of multiplying the shared capacity down towards one.
            if self.factor > .75:
                self.factor = .75
                logging.warning("계약평가 HTTP 429 · 동시 호출 목표 %d/%d · 공통 대기 %.1f초",
                                max(1, int(maximum * self.factor)), maximum, self.until - now)
            self.successes = 0
            self.next_recovery = self.until + 15

    @contextmanager
    def waiting_job(self, job):
        with self.lock:
            self.waiting[job] = self.waiting.get(job, 0) + 1
        try:
            yield
        finally:
            with self.lock:
                self.waiting[job] -= 1
                if not self.waiting[job]:
                    del self.waiting[job]

    def take_turn(self, job):
        # Image and text clients of a job share one turn. Reserve provisionally
        # and release the registry lock before any database or network I/O.
        with self.lock:
            if min(self.waiting, key=self.active.__getitem__) != job:
                return False
            self.waiting.move_to_end(job)
            self.active[job] += 1
            return True

    def give_back(self, job, *, served=False):
        with self.lock:
            self.active[job] -= 1
            if not self.active[job]:
                del self.active[job]
            # A new post may have joined after the last grant. Especially
            # with one free slot, the previous owner must not jump its turn.
            if served and job in self.waiting:
                self.waiting.move_to_end(job)


class SharedApiCapacity:
    def __init__(self, group, parallelism, calls_per_minute):
        digest = hashlib.sha256(("contract-evaluation:" + group).encode("utf-8")).digest()
        self.quota_key = int.from_bytes(digest[:8], "big", signed=True)
        self.pressure = _GatewayPressure.for_group(self.quota_key)
        self.slot_group = int.from_bytes(digest[:4], "big") & 0x7fffffff
        self.parallelism = min(MAX_PARALLELISM, parallelism)
        self.calls_per_minute = calls_per_minute
        self.condition = threading.Condition()
        # One connection per client with in-flight requests, including concurrent image threads.
        self.connection = None
        self.active = 0
        self._retry_at = 0.0
        self.rate_limited = False

    @classmethod
    def from_config(cls, config, section, endpoint):
        parts = urlsplit(endpoint)
        host = (parts.hostname or "").lower()
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        group = config.get(section, "quota_group", fallback="").strip()
        if not group:
            group = f"{parts.scheme.lower()}://{host}:{port}{parts.path.rstrip('/')}"
        image = section == "CONTRACT_TEXT_EXTRACTOR"
        parallelism = positive_int(config, section, "image_parallelism", 4) if image else llm_parallelism(config)
        return cls(group, parallelism, positive_int(config, section, "calls_per_minute", 10 if image else 25))

    @contextmanager
    def acquire(self, before_request=None):
        metrics = getattr(self, "metrics", None)
        job = getattr(metrics, "job_id", None) or self
        with (metrics.during("waiting") if metrics else nullcontext(),
              self.pressure.waiting_job(job), self.condition):
            while True:
                check_cancelled()
                cooldown = self.pressure.snapshot(self.parallelism)["cooldown_s"]
                if cooldown > 0:
                    with metrics.during("gateway_wait") if metrics else nullcontext():
                        self.condition.wait(timeout=min(cooldown, 1.0))
                    continue
                # All waiters on this client would see the same saturated
                # quota. Let one recheck instead of polling PostgreSQL per page.
                delay = self._retry_at - monotonic()
                if delay <= 0:
                    if not self.pressure.take_turn(job):
                        with metrics.during("fair_wait") if metrics else nullcontext():
                            self.condition.wait(timeout=.1)
                        continue
                    slot = None
                    try:
                        slot, delay = self._reserve(before_request)
                    finally:
                        if slot is None:
                            self.pressure.give_back(job)
                    if slot is not None:
                        break
                    delay = min(delay, 3.0)
                    self._retry_at = monotonic() + delay
                key = "rate_wait" if self.rate_limited else "slot_wait"
                with metrics.during(key) if metrics else nullcontext():
                    self.condition.wait(timeout=delay)
        try:
            yield
        finally:
            with self.condition:
                try:
                    self._unlock(slot)
                except Exception:
                    # Session locks also disappear when this connection closes.
                    logging.exception("계약평가 API 호출 슬롯 반납 실패")
                finally:
                    self.pressure.give_back(job, served=True)
                    self.active -= 1
                    self._close_when_idle()
                    if not self.rate_limited:
                        self._retry_at = 0.0
                    self.condition.notify(1)

    def _reserve(self, before_request=None):
        self.rate_limited = False
        if self.connection is None:
            self.connection = get_db_connection()
        conn = self.connection
        locked_slot = None
        try:
            check_active_request(conn)
            conn.execute("SET LOCAL lock_timeout = '30s'")
            # Serialize only admission for this group. No transaction stays open during HTTP.
            conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (self.quota_key,))
            conn.execute(
                """DELETE FROM contract_evaluation_api_calls WHERE quota_key = %s
                   AND started_at <= clock_timestamp() - INTERVAL '60 seconds'""",
                (self.quota_key,),
            )
            window = conn.execute(
                """SELECT count(*) AS requests,
                          extract(epoch FROM min(started_at) + INTERVAL '60 seconds' - clock_timestamp()) AS wait
                   FROM contract_evaluation_api_calls WHERE quota_key = %s""",
                (self.quota_key,),
            ).fetchone()
            if window["requests"] >= self.calls_per_minute:
                self.rate_limited = True
                conn.commit()
                return None, max(0.05, float(window["wait"] or 0))
            # Inspect the shared lock table to exclude slots already owned by this session as well.
            # PostgreSQL advisory locks are reentrant; a simple try-lock loop could double-book them.
            # After a reduction, already active higher slot numbers still
            # consume capacity. Never cancel an in-flight request.
            current = self.pressure.snapshot(self.parallelism)
            if current["cooldown_s"]:
                conn.commit()
                return None, .1
            free = conn.execute(
                """WITH occupied AS (
                       SELECT l.objid::bigint AS n FROM pg_locks l WHERE l.locktype = 'advisory' AND l.granted
                         AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
                          AND l.classid::bigint = %s AND l.objsubid = 2
                   )
                   SELECT n FROM generate_series(1, %s::integer) AS slots(n)
                   WHERE (SELECT count(*) FROM occupied) < %s AND n NOT IN (SELECT n FROM occupied)
                   LIMIT 1""",
                (self.slot_group, self.parallelism, current["effective_limit"]),
            ).fetchone()
            if not free:
                conn.commit()
                return None, 1.0
            slot = free["n"]
            acquired = conn.execute(
                "SELECT pg_try_advisory_lock(%s::integer, %s::integer) AS acquired",
                (self.slot_group, slot),
            ).fetchone()
            if not acquired["acquired"]:
                conn.commit()
                return None, 1.0
            locked_slot = slot
            if before_request is not None:
                before_request()
            conn.execute("INSERT INTO contract_evaluation_api_calls(quota_key) VALUES (%s)", (self.quota_key,))
            conn.commit()
            self.active += 1
            return slot, 0.0
        except Exception:
            conn.rollback()
            if locked_slot is not None:
                self._unlock(locked_slot)
            raise
        finally:
            self._close_when_idle()

    def _unlock(self, slot):
        self.connection.execute("SELECT pg_advisory_unlock(%s::integer, %s::integer)", (self.slot_group, slot))
        self.connection.commit()

    def _close_when_idle(self):
        if not self.active and self.connection is not None:
            self.connection.close()
            self.connection = None
