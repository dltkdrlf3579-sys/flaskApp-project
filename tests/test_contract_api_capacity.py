"""Regression coverage for shared API admission and persistent run budgets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from contract_evaluation_ai import run_store, worker
from contract_evaluation_ai.api_capacity import SharedApiCapacity
from contract_evaluation_ai.clients import InternalContractLlmClient
from contract_evaluation_ai.settings import PROJECT_ROOT
from db_connection import get_db_connection


@pytest.fixture
def db(monkeypatch):
    if os.environ.get("EHS_TEST_POSTGRES") != "1":
        pytest.skip("explicit isolated PostgreSQL test")
    schema = "ehs_capacity_" + uuid4().hex
    control = get_db_connection()
    control.execute(f'CREATE SCHEMA "{schema}"')
    control.commit()
    try:
        monkeypatch.setenv("PGOPTIONS", "-c search_path=" + schema)
        with get_db_connection() as conn:
            assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == schema
            for prefix in ("004", "006", "007", "012", "013"):
                script, = (PROJECT_ROOT / "migrations").glob(prefix + "_*.sql")
                conn.execute(script.read_text(encoding="utf-8"))
        yield
    finally:
        control.execute(f'DROP SCHEMA "{schema}" CASCADE')
        control.commit()
        control.close()


@pytest.mark.parametrize("dept", ["leaf", ""])
def test_navigation_matches_individual_checks_with_one_connection(db, monkeypatch, dept):
    from flask import Flask, session
    import permission_helpers as menus
    import scoped_permission_check as scoped

    with get_db_connection() as conn:
        conn.execute("""CREATE TABLE user_menu_permissions
            (menu_code text, login_id text, read_level int, write_level int, is_active boolean);
            CREATE TABLE departments_external
            (dept_id text, dept_code text, dept_full_path text, is_active boolean);
            CREATE TABLE dept_menu_roles
            (menu_code text, dept_id text, dept_code text, dept_full_path text, read_level int,
             write_level int, is_active boolean, can_delete boolean, updated_at timestamp);
            INSERT INTO departments_external VALUES ('leaf','B','A|B',true);
            INSERT INTO user_menu_permissions VALUES
            ('CONTRACT_EVALUATION','test-user',1,2,true),
            ('ACCIDENT_MGT','test-user',3,3,false),('ACCIDENT_MGT','other-user',3,3,true);
            INSERT INTO dept_menu_roles VALUES
            ('CONTRACT_EVALUATION','parent','A','A',3,3,true,false,now()),
            ('CONTRACT_EVALUATION','leaf','B','A|B',2,1,true,false,now()),
            ('ACCIDENT_MGT','parent','A','A',1,0,true,false,now())""")
    monkeypatch.setattr(menus, "PERMISSION_ENABLED", True)
    monkeypatch.setattr(menus, "is_super_admin", lambda: False)
    connections = []
    def connect():
        connections.append(True)
        return get_db_connection()
    monkeypatch.setattr(scoped, "get_db_connection", connect)
    monkeypatch.setattr(menus, "get_db_connection", connect)
    app = Flask(__name__)
    app.secret_key = "local-tests"
    with app.test_request_context("/"):
        session.update(user_id="test-user", deptid=dept)
        expected = {}
        for section in menus.MENU_CONFIG:
            for link in section.get("submenu", []):
                code = menus.resolve_menu_code(link.get("url", ""))
                if code:
                    levels = tuple(menus.get_user_permission_level(code, a) for a in ("read", "write"))
                    if levels[0]:
                        expected[code] = levels
        assert expected["CONTRACT_EVALUATION"] == (2 if dept else 1, 2)
        assert ("ACCIDENT_MGT" in expected) == bool(dept)
        assert len(connections) > 1
        connections.clear()
        actual = menus.get_user_accessible_menus()
        assert {r["code"]: (r["read_level"], r["write_level"]) for r in actual} == expected
        assert len(connections) == 1


@pytest.mark.parametrize("mode", ["embedded", "external"])
@pytest.mark.parametrize("configured,limit", [(None, 2), (1, 1), (2, 2), (4, 4), (8, 4)])
def test_posts_run_while_next_waits_for_capacity(monkeypatch, mode, configured, limit):
    from configparser import ConfigParser
    from threading import Event
    config = ConfigParser()
    config["CONTRACT_EVALUATION_AI"] = {"worker_mode": mode, "enabled": "true", "worker_enabled": "true"}
    if configured is not None:
        config["CONTRACT_EVALUATION_AI"]["job_parallelism"] = str(configured)
    config["CONTRACT_EVALUATION_AI"]["poll_seconds"] = "1"
    release, stop = Event(), Event()
    started = [Event() for _ in range(limit + 1)]
    pending = list(range(1, limit + 2))
    def claim(configured_limit):
        assert configured_limit == limit
        if pending:
            return pending.pop(0)
        stop.set()
    def execute(number):
        started[number - 1].set()
        if number <= limit:
            release.wait(5)
    def settings():
        if stop.is_set():
            config["CONTRACT_EVALUATION_AI"]["worker_enabled"] = "false"
        return config
    monkeypatch.setattr(worker, "load_contract_ai_config", settings)
    monkeypatch.setattr(worker, "_recover_stale_jobs", lambda _: None)
    monkeypatch.setattr(worker, "_claim_next_job", claim)
    monkeypatch.setattr(worker, "_execute_claim", execute)
    with ThreadPoolExecutor(1) as executor:
        run = executor.submit(worker._worker_loop, mode)
        try:
            assert all(event.wait(2) for event in started[:limit])
            assert pending == [limit + 1] and not started[-1].is_set()
        finally:
            release.set()
        assert started[-1].wait(3)
        run.result(timeout=5)


def test_saturated_client_rechecks_once_for_all_waiting_pages(monkeypatch):
    from threading import Event
    gate = SharedApiCapacity("test", 1, 100)
    attempts = []
    waiting = Event()
    blocked = []
    normal_wait = gate.condition.wait
    def wait_for_slot(timeout):
        blocked.append(True)
        if len(blocked) == 20:
            waiting.set()
        return normal_wait(timeout)
    monkeypatch.setattr(gate.condition, "wait", wait_for_slot)
    def reserve(before_request):
        attempts.append(True)
        if gate.active:
            return None, 3.0
        gate.active += 1
        return 1, 0
    monkeypatch.setattr(gate, "_reserve", reserve)
    monkeypatch.setattr(gate, "_unlock", lambda slot: None)
    def request():
        with gate.acquire():
            return True
    with ThreadPoolExecutor(20) as pool:
        with gate.acquire():
            pending = [pool.submit(request) for _ in range(20)]
            assert waiting.wait(1)
            assert len(attempts) == 2
        assert all(t.result(2) for t in pending)
    assert len(attempts) == 22


def test_capacity_reclaims_crashed_process_but_counts_its_request(db):
    group = uuid4().hex
    script = """
import os, sys
from contract_evaluation_ai.api_capacity import SharedApiCapacity
with SharedApiCapacity(sys.argv[1], 1, 2).acquire():
    print('ready', flush=True)
    sys.stdin.readline()
    os._exit(0)
"""
    gate = SharedApiCapacity(group, 1, 2)
    child = subprocess.Popen([sys.executable, "-c", script, group], cwd=PROJECT_ROOT,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        assert gate._reserve()[0] is None
        child.communicate("exit\n", timeout=10)
        def over_budget():
            raise ValueError("no remaining run budget")
        with pytest.raises(ValueError, match="no remaining"):
            with gate.acquire(before_request=over_budget):
                pytest.fail("a declined reservation cannot dispatch")
        with gate.acquire():
            assert gate.active == 1
        slot, delay = gate._reserve()
        assert slot is None and delay > 0
        with get_db_connection() as conn:
            assert conn.execute("SELECT count(*) AS n FROM contract_evaluation_api_calls").fetchone()["n"] == 2
            conn.execute("UPDATE contract_evaluation_api_calls SET started_at = now() - INTERVAL '61 seconds'")
        with gate.acquire():
            assert gate.active == 1
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def test_reduced_cap_counts_already_busy_high_numbered_slots(db, monkeypatch):
    from contextlib import ExitStack
    from contract_evaluation_ai import api_capacity
    group = uuid4().hex
    first = SharedApiCapacity(group, 4, 50)
    other = SharedApiCapacity(group, 4, 50)
    now = [100.]
    monkeypatch.setattr(api_capacity, "monotonic", lambda: now[0])
    with ExitStack() as stack:
        with first.acquire():
            for _ in range(3):
                stack.enter_context(first.acquire())
            first.pressure.feedback(429, 5, 4)
        # Slot 1 is free, but slots 2, 3 and 4 already use the reduced limit.
        now[0] += 6
        assert other.pressure.snapshot(4)["effective_limit"] == 3
        assert other._reserve()[0] is None and not other.rate_limited
    with other.acquire():
        assert other.active == 1
    assert not other.pressure.active and not other.pressure.waiting


def test_multiple_posts_may_run_together_but_never_exceed_single_quota(db):
    from threading import Barrier, Lock
    from contract_evaluation_ai.timing import RequestTimes
    group = uuid4().hex
    barrier = Barrier(8, timeout=15)
    held, lock = set(), Lock()
    clients = []
    for job in range(4):
        for _ in ("text", "image"):
            gate = SharedApiCapacity(group, 8, 100)
            gate.metrics = RequestTimes(8)
            gate.metrics.job_id = job + 1
            clients.append(gate)

    def use(gate):
        with gate.acquire():
            with lock:
                held.add(gate.metrics.job_id)
            barrier.wait()
            if gate is clients[0]:
                assert held == {1, 2, 3, 4}
                assert SharedApiCapacity(group, 8, 100)._reserve()[0] is None
            barrier.wait()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(use, clients))
    assert not clients[0].pressure.active and not clients[0].pressure.waiting


def test_metrics_optional_migration_and_worker_ownership(db):
    from contract_evaluation_ai.timing import RequestTimes
    from time import monotonic
    with get_db_connection() as conn:
        conn.execute("INSERT INTO contract_evaluations(evaluation_id, contract_name) VALUES ('QA','Example')")
        conn.execute(
            """INSERT INTO attachments(board_type,item_key,file_name,file_path,file_sha256)
               VALUES ('contract_evaluation','QA','example.pdf','example.pdf',%s)""", ("a" * 64,)
        )
    job, _ = run_store.create_run("QA", "tester", run_store_config())
    job_id = job["id"]
    first = worker._claim_next_job()
    metrics = RequestTimes(80, 24, 21)
    with run_store.run_claim(job_id, first["worker_id"]):
        assert not metrics._save(job_id, initial=True)
        with get_db_connection() as conn:
            sql = (PROJECT_ROOT / "migrations/018_contract_evaluation_metrics.sql").read_text(encoding="utf-8")
            conn.execute(sql)
            conn.execute(sql)
        with metrics.reporting(job_id):
            with metrics.sending("text", monotonic()):
                assert metrics._save(job_id)
                with get_db_connection() as conn:
                    row = conn.execute("SELECT to_jsonb(j)->'api_metrics' AS m FROM contract_evaluation_jobs j").fetchone()
                    assert row["m"]["active"] == 1
            metrics.add("completed")
    with run_store.run_claim(job_id, "wrong"), pytest.raises(run_store.RunOwnershipLost):
        metrics._save(job_id)
    with get_db_connection() as conn:
        stats = conn.execute("SELECT api_metrics FROM contract_evaluation_jobs").fetchone()["api_metrics"]
        assert stats["active"] == 0 and stats["peak"] == stats["completed"] == 1
        assert stats["calls"] == {"text": 1} and stats["limit"] == 80


def test_image_budget_survives_reclaim_and_rejects_late_writer(db):
    config = run_store_config()
    with get_db_connection() as conn:
        conn.execute("INSERT INTO contract_evaluations(evaluation_id, contract_name) VALUES ('QA','Example')")
        conn.execute(
            """INSERT INTO attachments(board_type,item_key,file_name,file_path,file_sha256)
               VALUES ('contract_evaluation','QA','example.pdf','example.pdf',%s)""", ("a" * 64,)
        )
    job, _ = run_store.create_run("QA", "tester", config)
    job_id = job["id"]
    _, inputs, _ = run_store.load_run_inputs(job_id, "QA")
    assert inputs[0]["file_sha256"] == "a" * 64
    first = worker._claim_next_job()
    with run_store.run_claim(job_id, first["worker_id"]):
        reserve = run_store.image_call_reserver(job_id)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, (1, 1))) == [False, True]
    with get_db_connection() as conn:
        conn.execute("UPDATE contract_evaluation_jobs SET heartbeat_at = now() - INTERVAL '1 day'")
    worker._recover_stale_jobs(config)
    second = worker._claim_next_job()
    with pytest.raises(run_store.RunOwnershipLost):
        reserve(1)
    with run_store.run_claim(job_id, second["worker_id"]):
        assert not run_store.image_call_reserver(job_id)(1)


def _enqueue_posts(config, count):
    for i in range(count):
        key = f"QA{i}"
        with get_db_connection() as conn:
            conn.execute("INSERT INTO contract_evaluations(evaluation_id, contract_name) VALUES (%s,'Test')", (key,))
            conn.execute(
                """INSERT INTO attachments(board_type,item_key,file_name,file_path,file_sha256)
                   VALUES ('contract_evaluation',%s,'test.pdf','test.pdf',%s)""", (key, "b"*64))
        run_store.create_run(key, "tester", config)


def test_live_worker_dispatches_four_posts_and_keeps_fifth_queued(db, monkeypatch):
    from threading import Event
    config = run_store_config()
    config["CONTRACT_EVALUATION_AI"].update(job_parallelism="4", db_pool_size="2")
    _enqueue_posts(config, 5)
    stop = Event()
    started = {f"QA{i}": Event() for i in range(5)}

    def evaluate(job_id, evaluation_id):
        started[evaluation_id].set()
        stop.wait(15)

    monkeypatch.setattr(worker, "load_contract_ai_config", lambda: config)
    monkeypatch.setattr(worker, "run_contract_evaluation_job", evaluate)
    monkeypatch.setattr(worker, "cleanup_deleted_evaluations", lambda *_: None)
    monkeypatch.setattr(worker, "cleanup_removed_attachments", lambda *_: None)
    with ThreadPoolExecutor(1) as executor:
        run = executor.submit(worker._worker_loop, stop=stop)
        try:
            assert all(started[f"QA{i}"].wait(6) for i in range(4))
            assert not started["QA4"].is_set()
            with get_db_connection() as conn:
                statuses = conn.execute("SELECT status FROM contract_evaluation_jobs ORDER BY id").fetchall()
            assert [row["status"] for row in statuses] == ["running"] * 4 + ["queued"]
        finally:
            stop.set()
        run.result(timeout=10)


@pytest.mark.parametrize("limit", [2, 4])
def test_worker_pool_reuse_rollback_and_shared_job_limit(db, limit):
    from contract_evaluation_ai.database import worker_connection, worker_pool
    _enqueue_posts(run_store_config(), limit + 1)
    with worker_pool(2):
        with pytest.raises(RuntimeError):
            with worker_connection() as conn:
                pid = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
                conn.execute("UPDATE contract_evaluations SET contract_name='unexpected'")
                raise RuntimeError("rollback")
        with worker_connection() as reused:
            assert reused.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"] == pid
            assert reused.execute("SELECT count(*) AS n FROM contract_evaluations WHERE contract_name='Test'").fetchone()["n"] == limit + 1
        for _ in range(limit - 1):
            assert worker._claim_next_job(limit)
        with ThreadPoolExecutor(4) as threads:
            jobs = list(threads.map(worker._claim_next_job, [limit] * 4))
        assert sum(bool(job) for job in jobs) == 1
        assert worker._claim_next_job(limit) is None
        with worker_connection() as conn:
            counts = conn.execute("SELECT status, count(*) AS total FROM contract_evaluation_jobs GROUP BY status").fetchall()
            assert {row["status"]: row["total"] for row in counts} == {"running": limit, "queued": 1}
            conn.execute("UPDATE contract_evaluation_jobs SET status='failed' WHERE status='running'")
        assert worker._claim_next_job(limit)


def run_store_config():
    from contract_evaluation_ai.settings import load_contract_ai_config

    config = load_contract_ai_config()
    for section in ("CONTRACT_TEXT_EXTRACTOR", "CONTRACT_LLM"):
        config.set(section, "mode", "mock")
    config["CONTRACT_EVALUATION_AI"].update(enabled="true", worker_enabled="true", worker_mode="embedded")
    return config


def test_live_capacity_100_images_across_files(db, tmp_path, monkeypatch):
    import json
    import threading
    from PIL import Image
    from contract_evaluation_ai.api_capacity import llm_parallelism
    from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
    from contract_evaluation_ai.evidence_extraction import EvidenceReader
    from contract_evaluation_ai.pipeline import _completed_tasks

    config = run_store_config()
    config["CONTRACT_LLM"].update(mode="internal", base_url="http://localhost", model_name="test",
        x_dep_ticket="test", send_system_name="test", user_id="test", user_type="test",
        parallelism="80", calls_per_minute="25", max_attempts="1")
    assert llm_parallelism(config) == 25
    config["CONTRACT_LLM"].update(parallelism="100", calls_per_minute="200")
    assert llm_parallelism(config) == 100
    config["CONTRACT_TEXT_EXTRACTOR"].update(image_parallelism="10", max_api_calls_per_run="0")
    client = InternalContractLlmClient(config)
    extractor = HybridDocumentTextExtractor(config, client)
    # A separate text client shares the same quota with the 100 images.
    other = InternalContractLlmClient(config)
    def verify_full():
        assert client.capacity.active == 100
        slot, _ = other.capacity._reserve()
        assert slot is None and not other.capacity.rate_limited
    barrier = threading.Barrier(100, action=verify_full, timeout=30)
    lock = threading.Lock()
    count = 0

    def respond(*args, **kwargs):
        nonlocal count
        with lock:
            count += 1
        barrier.wait()
        data = {"content": json.dumps({"text": "ok", "unreadable": False})}
        return SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": data}]})

    monkeypatch.setattr("contract_evaluation_ai.clients.requests.post", respond)
    def images(self, path, name, fmt):
        for i in range(10):
            with Image.new("RGB", (4, 4), (i, 0, 0)) as image:
                yield from self._read_image(image, str(i), name)
    monkeypatch.setattr(EvidenceReader, "_source_units", images)
    def process(index):
        folder = tmp_path / str(index)
        folder.mkdir()
        return list(extractor.iter_units(folder / "file.png", str(index), artifact_dir=folder))
    with ThreadPoolExecutor(max_workers=llm_parallelism(config)) as pool:
        extractor.image_pool = pool
        results = dict(_completed_tasks(range(10), 10, process))
    assert not barrier.broken and count == 100 and client.capacity.active == 0
    assert len(results) == 10
    with other.capacity.acquire():
        assert other.capacity.active == 1
    for i, units in results.items():
        assert [(r["location"], r["status"]) for r in units] == [(str(i), "ok")] * 10


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_truncated_valid_json_cannot_be_accepted(reason, monkeypatch):
    config = run_store_config()
    config["CONTRACT_LLM"].update(base_url="http://localhost", model_name="test", x_dep_ticket="test",
                                  send_system_name="test", user_id="test", user_type="test")
    client = InternalContractLlmClient(config)
    client.max_attempts = 1
    client.capacity = SimpleNamespace(acquire=nullcontext)
    response = SimpleNamespace(status_code=200, json=lambda: {"choices": [
        {"message": {"content": '{"facts":[]}'}, "finish_reason": reason}]})
    monkeypatch.setattr("contract_evaluation_ai.clients.requests.post", lambda *a, **k: response)
    with pytest.raises(ValueError):
        client._invoke_json("rules", "input")
