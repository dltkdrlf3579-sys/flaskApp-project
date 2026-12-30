"""Embedded portal restart tests. Only use the isolated PostgreSQL fixture."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from contract_evaluation_ai import pipeline, run_store, worker
from contract_evaluation_ai.settings import PROJECT_ROOT
from db_connection import get_db_connection
from test_contract_api_capacity import db, run_store_config
from test_contract_ehs import _workbook


@pytest.fixture
def setup_run(db, tmp_path, monkeypatch):
    config = run_store_config()
    config["CONTRACT_EVALUATION_AI"].update(
        worker_process="false", job_parallelism="4", poll_seconds="1", stale_job_minutes="30")
    config["CONTRACT_LLM"].update(mode="internal", parallelism="4")
    config["CONTRACT_EVALUATION"]["render_output_folder"] = str(tmp_path / "renders")
    monkeypatch.setattr(worker, "load_contract_ai_config", lambda: config)
    monkeypatch.setattr(pipeline, "load_contract_ai_config", lambda: config)
    monkeypatch.setattr(worker, "cleanup_deleted_evaluations", lambda *_: None)
    monkeypatch.setattr(worker, "cleanup_removed_attachments", lambda *_: None)
    calls = []
    renders = []

    def units(path, *args, **kwargs):
        renders.append(path)
        yield dict(unit_key="sheet1", location="A1", kind="cell", status="ok", text="test")

    def score(item, *args, **kwargs):
        calls.append(item["item_id"])
        return dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                    score=1, status="scored", reason="assessed", evidence=[],
                    satisfied_requirements=[], missing_requirements=[], confidence=None)

    monkeypatch.setattr(pipeline, "create_text_extractor", lambda c: SimpleNamespace(config=c, iter_units=units))
    monkeypatch.setattr(pipeline, "create_llm_client", lambda _: SimpleNamespace(mode="internal"))
    monkeypatch.setattr(pipeline, "index_document", lambda client, doc, hints, *a: doc.update(filename_candidates=hints))
    monkeypatch.setattr(pipeline, "read_declaration", lambda *a: {})
    monkeypatch.setattr(pipeline, "evaluate_item", score)

    def enqueue(key):
        path = tmp_path / (key + ".xlsx")
        path.write_bytes(_workbook(key))
        with get_db_connection() as conn:
            conn.execute("INSERT INTO contract_evaluations(evaluation_id,contract_name) VALUES (%s,'test')", (key,))
            conn.execute("""INSERT INTO attachments(board_type,item_key,file_name,file_path)
                            VALUES ('contract_evaluation',%s,'안전보건 경영방침.xlsx',%s)""", (key, str(path)))
        return run_store.create_run(key, "tester", config)[0]["id"]

    return SimpleNamespace(config=config, enqueue=enqueue, calls=calls, renders=renders)


def _rows(sql, params=()):
    with get_db_connection() as conn:
        return conn.execute(sql, params).fetchall()


def _age():
    with get_db_connection() as conn:
        conn.execute("UPDATE contract_evaluation_jobs SET heartbeat_at=now()-interval '25 seconds' WHERE status='running'")


def _until(condition, timeout=12):
    end = monotonic() + timeout
    while not condition():
        assert monotonic() < end, "worker did not reach expected checkpoint"
        sleep(.1)


def test_kill_live_process_resume_four_and_drain_queue(setup_run, tmp_path):
    state = setup_run
    ids = [state.enqueue("QA" + str(i)) for i in range(5)]
    # The child inherits the test schema only. It holds real session leases
    # and commits two results per job before blocking in the next step.
    code = """
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import sys
from contract_evaluation_ai import pipeline, worker
from db_connection import get_db_connection
with get_db_connection() as conn:
    assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == sys.argv[2]
def interrupt(job_id, key):
    for item, status, score in [('EHS-01','scored',0),('EHS-06','not_applicable',None)]:
        pipeline._save_item_result(job_id, key, dict(item_id=item, item_name=item, max_score=5,
            status=status, score=score, reason='saved', evidence=[{'quote':key}],
            satisfied_requirements=[], missing_requirements=[], confidence=None))
    (Path(sys.argv[1]) / key).touch()
    Event().wait(90)
worker.run_contract_evaluation_job = interrupt
with ThreadPoolExecutor(4) as pool:
    futures = [pool.submit(worker._with_file_lease, worker._claim_next_job(4)) for i in range(4)]
    for task in futures:
        task.result()
"""
    schema = _rows("SELECT current_schema() AS s")[0]["s"]
    assert schema.startswith("ehs_capacity_")
    child = subprocess.Popen([sys.executable, "-B", "-c", code, str(tmp_path), schema],
                             cwd=PROJECT_ROOT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        _until(lambda: all((tmp_path / f"QA{i}").exists() for i in range(4)), 25)
        _age()
        worker._recover_stale_jobs(state.config)
        jobs = _rows("SELECT id,worker_id,status FROM contract_evaluation_jobs ORDER BY id")
        assert [j["status"] for j in jobs] == ["running"] * 4 + ["queued"]
        # A real immediate restart must recover without manual aging or a
        # second user action, even if the last heartbeat was just committed.
        with get_db_connection() as conn:
            conn.execute("UPDATE contract_evaluation_jobs SET heartbeat_at=now() WHERE status='running'")
    finally:
        child.kill()
        child.wait(timeout=10)
    assert not _rows("SELECT job_id FROM contract_evaluation_notification_outbox")
    stop = Event()
    with ThreadPoolExecutor(1) as pool:
        loop = pool.submit(worker._worker_loop, stop=stop)
        try:
            _until(lambda: len(_rows("SELECT id FROM contract_evaluation_jobs WHERE status='completed'")) == 5, 55)
        finally:
            stop.set()
        loop.result(timeout=10)
    worker._recover_stale_jobs(state.config)
    assert worker._claim_next_job() is None
    finished = _rows("SELECT id,progress_current,progress_total FROM contract_evaluation_jobs ORDER BY id")
    assert [j["id"] for j in finished] == ids
    assert all(j["progress_current"] == j["progress_total"] == 21 for j in finished)
    assert len(state.calls) == 4 * 19 + 21
    assert Counter(state.calls)["EHS-01"] == Counter(state.calls)["EHS-06"] == 1
    saved = _rows("SELECT * FROM contract_evaluation_item_results WHERE reason='saved'")
    assert len(saved) == 8
    for row in saved:
        assert row["evidence"] == [{"quote":row["evaluation_id"]}]
        if row["item_id"] == "EHS-01":
            assert row["score"] == 0
        else:
            assert row["status"] == "not_applicable"
    assert [r["job_id"] for r in _rows("SELECT job_id FROM contract_evaluation_notification_outbox ORDER BY job_id")] == ids
    with run_store.run_claim(ids[0], jobs[0]["worker_id"]), pytest.raises(run_store.RunOwnershipLost):
        run_store.finish_run(ids[0], "QA0", "failed")


def test_resume_reassessment_with_cache_and_final_commit_gap(setup_run, monkeypatch):
    state = setup_run
    state.enqueue("QA")
    worker._with_file_lease(worker._claim_next_job())
    assert len(state.calls) == 21 and len(state.renders) == 1
    state.calls.clear()
    job, _ = run_store.create_run("QA", "tester", state.config, item_ids=["EHS-02", "EHS-03"])
    first = worker._claim_next_job()
    worker._recover_stale_jobs(state.config)
    assert worker._claim_next_job() is None  # claim-to-lease grace period
    with get_db_connection() as conn:
        conn.execute("""UPDATE contract_evaluation_item_results SET status='scored',score=0,reason='saved'
                        WHERE job_id=%s AND item_id='EHS-03'""", (job["id"],))
    _age()
    worker._recover_stale_jobs(state.config)
    second = worker._claim_next_job()
    assert second["worker_id"] != first["worker_id"]
    worker._with_file_lease(first)
    assert state.calls == []
    with monkeypatch.context() as patch:
        def stop_before_finish(*args, **kwargs):
            raise run_store.RunOwnershipLost("stopped after last score")
        patch.setattr(pipeline, "finish_run", stop_before_finish)
        worker._with_file_lease(second)
    assert state.calls == ["EHS-02"] and len(state.renders) == 1
    assert _rows("SELECT status FROM contract_evaluation_jobs WHERE id=%s", (job["id"],))[0]["status"] == "running"
    _age()
    worker._recover_stale_jobs(state.config)
    monkeypatch.setattr(pipeline, "create_text_extractor", lambda *_: pytest.fail("all items already committed"))
    worker._with_file_lease(worker._claim_next_job())
    assert len(_rows("SELECT id FROM contract_evaluation_jobs WHERE status='completed'")) == 2
    assert len(_rows("SELECT job_id FROM contract_evaluation_notification_outbox")) == 2
    assert len(_rows("SELECT id FROM contract_evaluation_item_results WHERE reason='saved'")) == 1


def test_shutdown_does_not_publish_review_or_failure(setup_run):
    state = setup_run
    state.enqueue("QA")
    schema = _rows("SELECT current_schema() AS s")[0]["s"]
    assert schema.startswith("ehs_capacity_")
    # Let the main thread exit normally while a worker still has an active
    # claim. Exercise the real executor shutdown sequence, not a fake flag.
    code = """
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
import sys
from contract_evaluation_ai import run_store, worker
from db_connection import get_db_connection
with get_db_connection() as conn:
    assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == sys.argv[1]
started = Event()
def shutdown(job_id, key):
    started.set()
    end = monotonic() + 6
    while not run_store.shutting_down() and monotonic() < end:
        sleep(.01)
    try:
        run_store.finish_run(job_id, key, "review_required")
    except run_store.RunOwnershipLost:
        raise RuntimeError("cannot schedule new futures after interpreter shutdown")
worker.run_contract_evaluation_job = shutdown
pool = ThreadPoolExecutor(1)
pool.submit(worker._with_file_lease, worker._claim_next_job())
assert started.wait(10)
"""
    subprocess.run([sys.executable, "-B", "-c", code, schema], cwd=PROJECT_ROOT,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True, timeout=25)
    assert _rows("SELECT status FROM contract_evaluation_jobs")[0]["status"] == "running"
    assert not _rows("SELECT job_id FROM contract_evaluation_notification_outbox")
    _age()
    worker._recover_stale_jobs(state.config)
    worker._with_file_lease(worker._claim_next_job())
    assert _rows("SELECT status FROM contract_evaluation_jobs")[0]["status"] == "completed"


def test_resume_only_unresolved_items_never_reopens_terminal_posts(setup_run):
    state = setup_run
    for key in ("active", "cancelled", "failed", "review_required", "completed"):
        state.enqueue(key)
    with get_db_connection() as conn:
        conn.execute("""UPDATE contract_evaluation_jobs
                        SET status=CASE WHEN evaluation_id='active' THEN 'running' ELSE evaluation_id END,
                            worker_id='old', heartbeat_at=now()-interval '1 day'""")
        conn.execute("""UPDATE contract_evaluation_item_results SET status='scored', score=0
                        WHERE evaluation_id='active' AND status='grading'""")
        conn.execute("""UPDATE contract_evaluation_item_results SET status='review_required', score=NULL
                        WHERE evaluation_id='active' AND item_id='EHS-02'""")
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(worker._recover_stale_jobs, [state.config] * 2))
    assert len(_rows("SELECT id FROM contract_evaluation_jobs WHERE status='queued'")) == 1
    worker._with_file_lease(worker._claim_next_job())
    assert state.calls == ["EHS-02"]
    assert not _rows("SELECT id FROM contract_evaluation_jobs WHERE evaluation_id <> 'active' AND status<>evaluation_id")
    assert worker._claim_next_job() is None
