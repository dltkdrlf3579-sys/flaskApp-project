"""Exercise the real web connection path, independently of the evaluation worker."""
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4
import os

from flask import Flask
import pytest

import db_connection
from db import portal_pool as pools
from db import postgres
from contract_evaluation_ai import database as evaluation


def test_defaults_and_configuration():
    config = ConfigParser()
    assert pools.Settings.read(config) == pools.Settings(5, 20, 10, 300)
    config["PORTAL_DB_POOL"] = {"max_size": "1", "acquire_timeout": "3"}
    assert pools.Settings.read(config) == pools.Settings(1, 1, 3, 300)
    section = config["PORTAL_DB_POOL"]
    section["min_size"] = "2"
    with pytest.raises(ValueError):
        pools.Settings.read(config)
    section["enabled"] = "false"
    assert pools.Settings.read(config) is None


def test_wait_timeout_double_close_and_failed_connect(monkeypatch):
    pool = pools.PortalPool("unused", pools.Settings(0, 1, 0.03, 60))
    opened = Mock()
    connect = Mock(side_effect=[ConnectionError(), opened, Mock()])
    monkeypatch.setattr(pool, "_open", connect)
    try:
        with pytest.raises(ConnectionError):
            pool.checkout(1, set())
        lease = pool.checkout(1, set())
        with pytest.raises(TimeoutError):
            pool.checkout(1, set())
        opened.rollback.side_effect = RuntimeError("connection lost")
        lease.close()
        lease.close()
        opened.close.assert_called_once()
        assert pool._total == 0
        with pool.checkout(1, set()):
            pass
        assert connect.call_count == 3
    finally:
        pool.close()


def test_commit_failure_not_replayed_and_handle_disposed(monkeypatch):
    pool = pools.PortalPool("unused", pools.Settings(0, 1))
    conn = Mock()
    monkeypatch.setattr(pool, "_open", Mock(return_value=conn))
    conn._conn.commit.side_effect = ConnectionError("unknown outcome")
    try:
        with pytest.raises(ConnectionError, match="unknown outcome"):
            with pool.checkout(1, set()) as lease:
                lease.execute("SELECT 1")
        conn._conn.commit.assert_called_once()
        conn._conn.cursor.return_value.execute.assert_called_once()
        with pytest.raises(RuntimeError):
            lease.cursor()
    finally:
        pool.close()


@pytest.fixture
def web(monkeypatch):
    if os.environ.get("EHS_TEST_POSTGRES") != "1":
        pytest.skip("requires isolated local PostgreSQL")
    pools.shutdown()
    app = Flask(__name__)
    app.testing = True
    schema = "web_pool_" + uuid4().hex
    admin = db_connection.get_db_connection()
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.commit()
    try:
        monkeypatch.setenv("PGOPTIONS", "-c search_path=" + schema)
        config = db_connection._load_config()
        config["PORTAL_DB_POOL"] = dict(enabled="true", min_size="0", max_size="1")
        monkeypatch.setattr(db_connection, "_load_config", lambda: config)
        with db_connection.get_db_connection() as conn:
            assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == schema
            conn.execute("CREATE TABLE events (name text)")
        yield app, config["PORTAL_DB_POOL"]
    finally:
        pools.shutdown()
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.commit()
        admin.close()


def pid(conn):
    return conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]


@pytest.mark.parametrize("fallback", [False, True])
def test_reuse_reset_and_stale_cursor(web, monkeypatch, fallback):
    app, _ = web
    if fallback:
        if not postgres.psycopg2:
            pytest.skip("optional psycopg2 driver")
        monkeypatch.setattr(postgres, "psycopg", None)
    with app.test_request_context("/first"), db_connection.get_db_connection() as first:
        backend = pid(first)
        first.execute("INSERT INTO events VALUES ('saved')")
        first.execute("CREATE TEMP TABLE transient (id int)")
        first.execute("SET search_path TO pg_temp")
        first.execute("SELECT pg_advisory_lock(pg_backend_pid()::bigint)")
        cursor = first.cursor()
        cursor.execute("SELECT 'previous'")
    with app.test_request_context("/second"), db_connection.get_db_connection() as other:
        assert pid(other) == backend
        assert other.execute("SHOW application_name").fetchone()[0] == "flask-portal-web"
        assert other.execute("SELECT name FROM events").fetchone()[0] == "saved"
        assert other.execute("SELECT to_regclass('pg_temp.transient') AS t").fetchone()[0] is None
        assert not other.execute("""SELECT EXISTS (SELECT 1 FROM pg_locks
            WHERE pid=pg_backend_pid() AND locktype='advisory')""").fetchone()[0]
        with pytest.raises(RuntimeError):
            first.execute("SELECT 1")
        assert cursor._cursor.closed
        for _ in range(12):
            assert pid(other) == backend
    with app.test_request_context("/third"), db_connection.get_db_connection() as last:
        assert pid(last) == backend


def test_request_cleanup_rollback_and_broken_sql(web, caplog):
    app, _ = web
    with app.test_request_context("/forgotten"):
        forgotten = db_connection.get_db_connection()
        backend = pid(forgotten)
        forgotten.execute("INSERT INTO events VALUES ('forgotten')")
    assert "unreturned portal DB" in caplog.text
    with pytest.raises(RuntimeError):
        forgotten.commit()
    with app.test_request_context("/next"):
        with pytest.raises(ValueError):
            with db_connection.get_db_connection() as conn:
                conn.execute("INSERT INTO events VALUES ('exception')")
                raise ValueError("cancel")
        with pytest.raises(Exception) as sql_error:
            with db_connection.get_db_connection() as conn:
                conn.execute("SELECT 1/0")
        exc = sql_error.value
        assert (getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)) == "22012"
        with db_connection.get_db_connection() as conn:
            assert pid(conn) == backend
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


def test_stale_socket_and_configuration_switch(web):
    app, options = web
    with app.test_request_context("/"), db_connection.get_db_connection() as conn:
        backend = pid(conn)
        original = conn._physical
    original.close()
    with app.test_request_context("/"), db_connection.get_db_connection() as conn:
        assert pid(conn) != backend
        physical = conn._physical
    options["enabled"] = "false"
    with app.test_request_context("/"), db_connection.get_db_connection() as direct:
        assert type(direct) is postgres.PostgresConnection
        assert physical._conn.closed
    options["enabled"] = "true"
    with app.test_request_context("/"), db_connection.get_db_connection() as lease:
        assert isinstance(lease, pools._Lease)


def test_worker_and_background_do_not_use_web_slots(web):
    app, _ = web
    with app.test_request_context("/"), db_connection.get_db_connection() as conn:
        web_pid = pid(conn)
        def background():
            with evaluation.worker_pool(1):
                with evaluation.worker_connection() as first:
                    first_pid = pid(first)
                with evaluation.worker_connection() as second, evaluation.get_db_connection() as dedicated:
                    assert pid(second) == first_pid
                    assert len({pid(dedicated), first_pid, web_pid}) == 3
        with ThreadPoolExecutor(1) as executor:
            executor.submit(background).result(timeout=10)
    with db_connection.get_db_connection() as direct:
        assert type(direct) is postgres.PostgresConnection


def test_multiple_requests_share_bound_and_no_write_bleed(web):
    app, opts = web
    opts["max_size"] = "3"
    barrier = Barrier(12)
    def simulate(i):
        with app.test_request_context(f"/{i}"):
            barrier.wait(10)
            conn = db_connection.get_db_connection()
            try:
                backend = pid(conn)
                conn.execute("INSERT INTO events VALUES (%s)", (str(i),))
                sleep(0.01)
                if i % 2 == 0:
                    conn.commit()
                return backend
            finally:
                conn.close()
    with ThreadPoolExecutor(12) as executor:
        ids = list(executor.map(simulate, range(36)))
    assert len(set(ids)) == 3
    with db_connection.get_db_connection() as conn:
        assert {row[0] for row in conn.execute("SELECT name FROM events").fetchall()} == {
            str(i) for i in range(0, 36, 2)
        }


def test_warmup_idle_shrink_and_shutdown(web):
    app, options = web
    options.update(min_size="2", max_size="3", idle_timeout="1")
    def wait_for(predicate):
        end = monotonic() + 6
        while not predicate() and monotonic() < end:
            sleep(0.02)
        assert predicate()
    with app.test_request_context("/"):
        db_connection.get_db_connection().close()
        pool = pools._pool
        wait_for(lambda: len(pool._idle) == 2)
        leases = [db_connection.get_db_connection() for _ in range(3)]
        for lease in leases:
            lease.close()
        assert len(pool._idle) == 3
        wait_for(lambda: len(pool._idle) == 2 and pool._total == 2)
        active = db_connection.get_db_connection()
        physical = active._physical
        pools.shutdown()
        assert pid(active)
        active.close()
        assert physical._conn.closed
        pool._maintenance.join(3)
        assert not pool._maintenance.is_alive() and pool._total == 0
