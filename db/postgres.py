"""PostgreSQL-only connection wrapper.

This module intentionally does not translate SQLite SQL. Queries must already
use PostgreSQL syntax and `%s` placeholders before reaching this layer.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterable

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb as _JsonAdapter

    PSYCOPG_VERSION = 3
except ImportError:  # pragma: no cover - fallback for older environments
    psycopg = None
    dict_row = None
    _JsonAdapter = None
    PSYCOPG_VERSION = None

try:
    import psycopg2
    import psycopg2.extras
except ImportError:  # pragma: no cover - optional fallback
    psycopg2 = None

from db.rows import DbRow


def _json_adapter(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        if PSYCOPG_VERSION == 3 and _JsonAdapter is not None:
            return _JsonAdapter(value)
        if psycopg2 is not None:
            return psycopg2.extras.Json(value)
        return json.dumps(value, ensure_ascii=False)
    return value


def _convert_params(params: Any) -> Any:
    if params is None:
        return None
    if isinstance(params, tuple):
        return tuple(_json_adapter(value) for value in params)
    if isinstance(params, list):
        return tuple(_json_adapter(value) for value in params)
    if isinstance(params, dict):
        return {key: _json_adapter(value) for key, value in params.items()}
    return params


def _wrap_row(row: Any) -> Any:
    if row is None:
        return None
    if isinstance(row, DbRow):
        return row
    if isinstance(row, dict):
        return DbRow(row)
    if hasattr(row, "keys"):
        return DbRow({key: row[key] for key in row.keys()})
    return row


class PostgresCursor:
    """Thin cursor wrapper that returns mapping rows consistently."""

    def __init__(self, cursor: Any):
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def execute(self, sql: str, params: Any = None):
        self._cursor.execute(sql, _convert_params(params))
        return self

    def executemany(self, sql: str, params_list: Iterable[Any]):
        self._cursor.executemany(sql, [_convert_params(params) for params in params_list])
        return self

    def fetchone(self):
        return _wrap_row(self._cursor.fetchone())

    def fetchall(self):
        return [_wrap_row(row) for row in self._cursor.fetchall()]

    def fetchmany(self, size: int | None = None):
        if size is None:
            return [_wrap_row(row) for row in self._cursor.fetchmany()]
        return [_wrap_row(row) for row in self._cursor.fetchmany(size)]

    def close(self):
        return self._cursor.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class PostgresConnection:
    """Small PostgreSQL connection facade used by existing services."""

    is_postgres = True

    def __init__(self, dsn: str, timeout: float = 10.0, *, application_name: str | None = None):
        options = {"application_name": application_name} if application_name else {}
        if psycopg is not None:
            self._conn = psycopg.connect(
                dsn,
                row_factory=dict_row,
                client_encoding="UTF8",
                connect_timeout=int(timeout),
                **options,
            )
        elif psycopg2 is not None:  # pragma: no cover
            self._conn = psycopg2.connect(
                dsn,
                cursor_factory=psycopg2.extras.RealDictCursor,
                connect_timeout=int(timeout),
                **options,
            )
        else:  # pragma: no cover
            raise ImportError("psycopg is required for PostgreSQL connections")

    def cursor(self) -> PostgresCursor:
        return PostgresCursor(self._conn.cursor())

    def execute(self, sql: str, params: Any = None) -> PostgresCursor:
        cursor = self.cursor()
        return cursor.execute(sql, params)

    def on_transaction_end(self, *, committed=None, rolled_back=None):
        """Callbacks belong to this handle and this transaction, never the next borrower."""
        self.__dict__.setdefault("_transaction_actions", []).append((committed, rolled_back))

    def _finish_actions(self, committed):
        for pair in self.__dict__.pop("_transaction_actions", ()):
            action = pair[0 if committed else 1]
            if action:
                try:
                    action()
                except Exception:
                    logging.exception("PostgreSQL transaction cleanup failed")

    def commit(self):
        if not self.__dict__.get("_transaction_actions"):
            return self._conn.commit()
        # PostgreSQL turns COMMIT on an aborted transaction into a silent rollback.
        if self._conn.info.transaction_status == 3:  # libpq PQTRANS_INERROR
            self.rollback()
            raise RuntimeError("Cannot commit a failed attachment transaction")
        try:
            self._conn.commit()
        except Exception as exc:
            state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or ""
            if state.startswith(("22", "23", "40")) and state != "40003":
                self._finish_actions(False)
            else:
                # Connection lost during COMMIT: either outcome is possible.
                self.__dict__.pop("_transaction_actions", None)
                logging.exception("Attachment commit outcome unknown. Retaining files")
            raise
        self._finish_actions(True)

    def rollback(self):
        try:
            return self._conn.rollback()
        finally:
            self._finish_actions(False)

    def close(self):
        try:
            return self._conn.close()
        finally:
            self._finish_actions(False)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type:
                self.rollback()
            else:
                self.commit()
        finally:
            self.close()
