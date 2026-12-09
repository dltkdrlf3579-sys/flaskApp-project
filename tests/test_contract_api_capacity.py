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


def run_store_config():
    from contract_evaluation_ai.settings import load_contract_ai_config

    config = load_contract_ai_config()
    for section in ("CONTRACT_TEXT_EXTRACTOR", "CONTRACT_LLM"):
        config.set(section, "mode", "mock")
    config["CONTRACT_EVALUATION_AI"].update(enabled="true", worker_enabled="true", worker_mode="embedded")
    return config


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
