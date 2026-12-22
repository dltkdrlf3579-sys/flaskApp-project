"""Connection policy scoped to the contract board and its workers."""
from contextlib import contextmanager
import logging
from threading import BoundedSemaphore, Lock
import time
from time import monotonic

import db_connection
from db.postgres import psycopg, psycopg2


CONNECT_TIMEOUT = 30
RETRY_DELAY = 2
CONNECT_WINDOW = 2 * CONNECT_TIMEOUT + RETRY_DELAY
_CONNECTION_ERRORS = (TimeoutError, ConnectionError) + tuple(
    driver.OperationalError for driver in (psycopg, psycopg2) if driver is not None
)


def _temporary(exc):
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if code:
        return code in {"08000", "08001", "08006", "53300", "57P01", "57P02", "57P03"}
    # libpq often reports connection errors without a SQLSTATE.
    message = str(exc).lower()
    return any(marker in message for marker in (
        "timeout expired", "timed out", "connection timeout", "connection refused",
        "connection reset", "server closed the connection unexpectedly", "too many clients",
        "network is unreachable", "no route to host", "database system is starting up",
        "연결 시간 초과", "연결이 거부",
    ))


def get_db_connection():
    # Retry opening the connection only. The caller owns all SQL and commits.
    try:
        return db_connection.get_db_connection(timeout=CONNECT_TIMEOUT)
    except _CONNECTION_ERRORS as exc:
        if not _temporary(exc):
            raise
    time.sleep(RETRY_DELAY)
    return db_connection.get_db_connection(timeout=CONNECT_TIMEOUT)


# Only short worker transactions use this pool. Session advisory locks for
# file leases and API capacity MUST keep their own physical connections.
_pool = None


def _discard(conn):
    try:
        conn.close()
    except Exception:
        logging.warning("계약평가 DB 연결 정리 실패")


class _TransactionPool:
    def __init__(self, size):
        self.slots = BoundedSemaphore(size)
        self.lock = Lock()
        self.idle = []
        self.closed = False

    def checkout(self):
        started = monotonic()
        if not self.slots.acquire(timeout=CONNECT_WINDOW):
            raise TimeoutError("계약평가 DB 연결 풀 대기 시간 초과")
        try:
            with self.lock:
                conn = self.idle.pop() if self.idle else None
            if conn is not None:
                try:
                    # Detect a server-side disconnect before any user SQL.
                    conn.execute("SELECT 1").close()
                except Exception:
                    _discard(conn)
                    conn = None
                    logging.warning("계약평가 DB 유휴 연결 교체")
            if conn is None:
                conn = get_db_connection()
            if monotonic() - started >= 2:
                logging.warning("계약평가 DB 연결 확보 지연 elapsed=%.2fs", monotonic() - started)
            return _Lease(self, conn)
        except BaseException:
            self.slots.release()
            raise

    def release(self, conn):
        try:
            try:
                conn.rollback()
            except Exception:
                _discard(conn)
                return
            with self.lock:
                if not self.closed:
                    self.idle.append(conn)
                    return
            _discard(conn)
        finally:
            self.slots.release()

    def close(self):
        with self.lock:
            self.closed = True
            idle, self.idle = self.idle, []
        for conn in idle:
            _discard(conn)


class _Lease:
    def __init__(self, pool, conn):
        self.pool, self.conn = pool, conn

    def __getattr__(self, key):
        if self.conn is None:
            raise RuntimeError("이미 반환한 계약평가 DB 연결입니다.")
        return getattr(self.conn, key)

    def close(self):
        if self.conn is not None:
            conn, self.conn = self.conn, None
            self.pool.release(conn)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.conn.commit()
        finally:
            self.close()


@contextmanager
def worker_pool(size):
    global _pool
    pool = _TransactionPool(size) if size > 0 else None
    previous, _pool = _pool, pool
    try:
        yield
    finally:
        _pool = previous
        if pool is not None:
            pool.close()


def worker_connection():
    pool = _pool
    return pool.checkout() if pool is not None else get_db_connection()
