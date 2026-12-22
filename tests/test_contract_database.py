"""Contract-only connection retries and notification polling without network calls."""
from configparser import ConfigParser
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call
import sys

import pytest

import contract_evaluation
from contract_evaluation_ai import api_capacity, database, pending_uploads, run_notifications, run_store, worker


def settings():
    config = ConfigParser()
    config["CONTRACT_EVALUATION_AI"] = dict(enabled="true", worker_enabled="true")
    config["CONTRACT_LLM"] = dict(mode="internal")
    return config


def fake_connections(monkeypatch, responses):
    connect = Mock(side_effect=responses)
    pause = Mock()
    monkeypatch.setattr(database.db_connection, "get_db_connection", connect)
    monkeypatch.setattr(database, "time", SimpleNamespace(sleep=pause))
    return connect, pause


def test_contract_entry_points_share_policy():
    for module in (contract_evaluation, api_capacity, pending_uploads, run_notifications, run_store, worker):
        assert module.get_db_connection is database.get_db_connection
    assert database.db_connection.get_db_connection is not database.get_db_connection


@pytest.mark.parametrize("driver", [d for d in (database.psycopg, database.psycopg2) if d])
def test_timeout_reconnects_once(monkeypatch, driver):
    error = driver.OperationalError("connection to server failed: timeout expired")
    connected = object()
    connect, pause = fake_connections(monkeypatch, [error, connected, error, error])
    assert database.get_db_connection() is connected
    with pytest.raises(driver.OperationalError):
        database.get_db_connection()
    assert connect.call_args_list == [call(timeout=30)] * 4
    assert pause.call_args_list == [call(2), call(2)]


def test_bad_credentials_fail_immediately(monkeypatch):
    driver = database.psycopg or database.psycopg2
    connect, pause = fake_connections(monkeypatch, [driver.OperationalError("password authentication failed")])
    with pytest.raises(driver.OperationalError):
        database.get_db_connection()
    connect.assert_called_once_with(timeout=30)
    pause.assert_not_called()


def test_worker_pool_replaces_disconnected_session_and_never_replays_a_commit(monkeypatch):
    stale, fresh, dedicated = Mock(), Mock(), Mock()
    connect, _ = fake_connections(monkeypatch, [stale, fresh, dedicated])
    with database.worker_pool(1):
        with database.worker_connection():
            pass
        stale.execute.side_effect = ConnectionError("server restart")
        fresh.commit.side_effect = ConnectionError("unknown commit result")
        with pytest.raises(ConnectionError, match="unknown commit"):
            with database.worker_connection() as conn:
                conn.execute("SELECT 2")
        fresh.execute.assert_called_once_with("SELECT 2")
        fresh.commit.assert_called_once()
        stale.close.assert_called_once()
        assert database.get_db_connection() is dedicated
        assert connect.call_count == 3
    fresh.close.assert_called_once()
    dedicated.close.assert_not_called()


def test_notification_polls_after_idle_and_error_but_drains_backlog(monkeypatch):
    config = settings()
    load = Mock(side_effect=[config] * 5 + [ConfigParser()])
    send = Mock(side_effect=[TimeoutError(), TimeoutError(), True, True, False])
    pause, log = Mock(), Mock()
    monkeypatch.setattr(run_notifications, "time", SimpleNamespace(sleep=pause, monotonic=lambda: 0))
    monkeypatch.setattr(run_notifications, "logging", SimpleNamespace(exception=log))
    monkeypatch.setattr(run_notifications, "load_contract_ai_config", load)
    monkeypatch.setattr(run_notifications, "deliver_next_notification", send)
    run_notifications.notification_loop()
    assert send.call_count == 5
    assert pause.call_args_list == [call(30)] * 3
    log.assert_called_once()


def test_reconnect_after_chatbot_response_does_not_repeat_send(monkeypatch):
    claim, record = Mock(), Mock()
    claim.execute.return_value.fetchone.return_value = dict(
        evaluation_id="E1", job_id=1, recipient="test", attempt=1, run_number=1, run_status="completed")
    connect, pause = fake_connections(monkeypatch, [
        nullcontext(claim), TimeoutError(), nullcontext(record),
    ])
    send = Mock(return_value=dict(response_code=200))
    service = SimpleNamespace(send_event_notification=send)
    monkeypatch.setitem(sys.modules, "notification_service", SimpleNamespace(get_notification_service=lambda: service))
    assert run_notifications.deliver_next_notification(settings())
    send.assert_called_once()
    assert connect.call_count == 3
    pause.assert_called_once_with(2)
    token, lease = claim.execute.call_args.args[1]
    assert lease > database.CONNECT_WINDOW + 5
    assert record.execute.call_args.args[1] == ("accepted", 30, 1, token)


def test_sql_failure_never_replays_transaction(monkeypatch):
    broken = Mock()
    broken.execute.side_effect = TimeoutError()
    connect, pause = fake_connections(monkeypatch, [nullcontext(broken)])
    with pytest.raises(TimeoutError):
        run_notifications.deliver_next_notification(settings())
    connect.assert_called_once_with(timeout=30)
    broken.execute.assert_called_once()
    pause.assert_not_called()
