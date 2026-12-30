"""Bounded PostgreSQL connections for Flask requests only, per server process."""
from __future__ import annotations

import atexit
from collections import deque
from dataclasses import dataclass
import logging
import os
from threading import Condition, Lock, Thread
from time import monotonic
from weakref import WeakSet

from flask import has_request_context, request, request_tearing_down

from db.postgres import PostgresConnection


log = logging.getLogger(__name__)
SECTION = "PORTAL_DB_POOL"


@dataclass(frozen=True)
class Settings:
    min_size: int = 5
    max_size: int = 20
    acquire_timeout: float = 10
    idle_timeout: float = 300

    @classmethod
    def read(cls, config):
        if not config.getboolean(SECTION, "enabled", fallback=True):
            return None
        maximum = config.getint(SECTION, "max_size", fallback=cls.max_size)
        minimum = config.getint(SECTION, "min_size", fallback=min(cls.min_size, maximum))
        wait = config.getint(SECTION, "acquire_timeout", fallback=cls.acquire_timeout)
        idle = config.getint(SECTION, "idle_timeout", fallback=cls.idle_timeout)
        if not (0 <= minimum <= maximum and maximum > 0 and wait > 0 and idle > 0):
            raise ValueError("Invalid PORTAL_DB_POOL limits or timeouts")
        return cls(minimum, maximum, wait, idle)


def _discard(conn):
    try:
        conn.close()
    except Exception:
        log.warning("Portal DB session close failed")


class _Lease(PostgresConnection):
    """A closed handle and its cursors must never reach the next borrower."""
    def __init__(self, pool, physical, outstanding):
        self._pool = pool
        self._physical = physical
        self._outstanding = outstanding
        self._cursors = WeakSet()
        self._close_lock = Lock()
        outstanding.add(self)

    @property
    def _conn(self):
        if self._physical is None:
            raise RuntimeError("Portal DB connection already returned")
        return self._physical._conn

    def cursor(self):
        cur = super().cursor()
        self._cursors.add(cur)
        return cur

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self.commit()
        finally:
            # Failed SQL and uncertain commits are never replayed.
            self.close()

    def close(self):
        with self._close_lock:
            physical, self._physical = self._physical, None
            if physical is None:
                return
            self._outstanding.discard(self)
        self._finish_actions(False)
        try:
            for cursor in list(self._cursors):
                cursor.close()
            physical.rollback()
            # DISCARD ALL must run outside a transaction. It clears SET/ROLE,
            # temp tables, prepared statements, LISTEN and session locks.
            physical._conn.autocommit = True
            with physical.cursor() as cur:
                cur.execute("DISCARD ALL")
        except Exception:
            log.warning("Discarding portal DB session after reset failure")
            self._pool.drop(physical)
        else:
            self._pool.release(physical)


class PortalPool:
    def __init__(self, dsn, settings):
        self.dsn = dsn
        self.settings = settings
        self._condition = Condition()
        self._idle = deque()
        self._total = 0  # Includes reservations still connecting.
        self._closed = False
        self._maintenance = None

    def _open(self, timeout):
        conn = PostgresConnection(self.dsn, timeout, application_name="flask-portal-web")
        # Server-side prepared statements disappear on DISCARD ALL.
        if hasattr(conn._conn, "prepare_threshold"):
            conn._conn.prepare_threshold = None
        return conn

    def checkout(self, timeout, outstanding):
        deadline = monotonic() + self.settings.acquire_timeout
        with self._condition:
            while not self._closed and not self._idle and self._total >= self.settings.max_size:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Portal DB connection pool exhausted")
                self._condition.wait(remaining)
            if self._closed:
                raise RuntimeError("Portal DB pool closed")
            if self._idle:
                _, conn = self._idle.pop()
            else:
                conn = None
                self._total += 1

        try:
            if conn is not None:
                try:
                    # Idle sockets can be closed by PostgreSQL or a firewall.
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    conn._conn.autocommit = False
                except Exception:
                    _discard(conn)
                    conn = None
                    log.warning("Replacing disconnected portal DB session")
            if conn is None:
                conn = self._open(timeout)
            with self._condition:
                if self._closed:
                    raise RuntimeError("Portal DB pool closed during checkout")
                if self._maintenance is None:
                    thread = Thread(target=self._maintain, name="portal-db-pool", daemon=True)
                    thread.start()
                    self._maintenance = thread
            return _Lease(self, conn, outstanding)
        except BaseException:
            self.drop(conn)
            raise

    def drop(self, conn):
        if conn is not None:
            _discard(conn)
        with self._condition:
            self._total -= 1
            self._condition.notify_all()

    def release(self, conn):
        with self._condition:
            if not self._closed:
                self._idle.append((monotonic(), conn))
                self._condition.notify_all()
                return
        self.drop(conn)

    def _maintain(self):
        # Only start after the first successful request checkout. Never hold
        # the pool lock while connecting, resetting or closing a socket.
        retry_at = 0.0
        while True:
            with self._condition:
                if self._closed:
                    return
                now = monotonic()
                if self._total < self.settings.min_size:
                    if now < retry_at:
                        self._condition.wait(retry_at - now)
                        continue
                    self._total += 1
                    retired = None
                elif self._idle and self._total > self.settings.min_size:
                    remaining = self._idle[0][0] + self.settings.idle_timeout - now
                    if remaining > 0:
                        self._condition.wait(remaining)
                        continue
                    _, retired = self._idle.popleft()
                    self._total -= 1
                else:
                    self._condition.wait()
                    continue
            if retired is not None:
                _discard(retired)
                continue
            conn = None
            try:
                conn = self._open(10)
                conn._conn.autocommit = True
                self.release(conn)
            except Exception:
                self.drop(conn)
                retry_at = monotonic() + 30
                log.warning("Portal DB pool warm-up delayed")

    def close(self):
        with self._condition:
            self._closed = True
            idle = self._idle
            self._idle = deque()
            self._total -= len(idle)
            self._condition.notify_all()
        for _, conn in idle:
            _discard(conn)


_lock = Lock()
_key = _pool = None


def shutdown():
    global _key, _pool
    with _lock:
        previous, _pool, _key = _pool, None, None
    if previous is not None:
        previous.close()


atexit.register(shutdown)


def request_connection(config, dsn, timeout):
    global _pool, _key
    if not has_request_context():
        return None
    try:
        settings = Settings.read(config)
    except ValueError:
        log.warning("Invalid PORTAL_DB_POOL configuration, using direct connections")
        settings = None
    key = (os.getpid(), dsn, os.getenv("PGOPTIONS"), settings)
    previous = None
    with _lock:
        if key != _key:
            previous = _pool
            _pool = PortalPool(dsn, settings) if settings else None
            _key = key
            log.info("Portal DB pool: %s", settings or "disabled")
        pool = _pool
    if previous is not None:
        previous.close()
    if pool is None:
        return None
    if not hasattr(request, "_portal_db_leases"):
        request._portal_db_leases = set()
    return pool.checkout(timeout, request._portal_db_leases)


@request_tearing_down.connect
def _reclaim_connections(sender, **kwargs):
    outstanding = getattr(request, "_portal_db_leases", ())
    if outstanding:
        log.warning("Reclaiming %d unreturned portal DB connection(s)", len(outstanding))
        for lease in tuple(outstanding):
            lease.close()
