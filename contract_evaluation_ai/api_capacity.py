"""PostgreSQL-backed admission for actual outbound requests across portal workers."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import logging
import threading
from urllib.parse import urlsplit

from .database import get_db_connection

from .settings import positive_int
from .run_store import check_active_request


def llm_parallelism(config):
    return min(80, positive_int(config, "CONTRACT_LLM", "parallelism", 1),
               positive_int(config, "CONTRACT_LLM", "calls_per_minute", 25))


class SharedApiCapacity:
    def __init__(self, group, parallelism, calls_per_minute):
        digest = hashlib.sha256(("contract-evaluation:" + group).encode("utf-8")).digest()
        self.quota_key = int.from_bytes(digest[:8], "big", signed=True)
        self.slot_group = int.from_bytes(digest[:4], "big") & 0x7fffffff
        self.parallelism = parallelism
        self.calls_per_minute = calls_per_minute
        self.condition = threading.Condition()
        # One connection per client with in-flight requests, including concurrent image threads.
        self.connection = None
        self.active = 0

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
        with metrics.during("waiting") if metrics else nullcontext(), self.condition:
            while True:
                slot, delay = self._reserve(before_request)
                if slot is not None:
                    break
                key = "rate_wait" if self.rate_limited else "slot_wait"
                with metrics.during(key) if metrics else nullcontext():
                    self.condition.wait(timeout=min(delay, 3.0))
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
                    self.active -= 1
                    self._close_when_idle()
                    self.condition.notify(1)

    def _reserve(self, before_request=None):
        self.rate_limited = False
        if self.connection is None:
            self.connection = get_db_connection()
        conn = self.connection
        locked_slot = None
        try:
            check_active_request(conn)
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
            free = conn.execute(
                """SELECT n FROM generate_series(1, %s::integer) AS slots(n)
                   WHERE NOT EXISTS (
                       SELECT 1 FROM pg_locks l WHERE l.locktype = 'advisory' AND l.granted
                         AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
                         AND l.classid::bigint = %s AND l.objid::bigint = n AND l.objsubid = 2
                   ) LIMIT 1""",
                (self.parallelism, self.slot_group),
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
