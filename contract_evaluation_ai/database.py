"""Connection policy scoped to the contract board and its workers."""
import time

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
