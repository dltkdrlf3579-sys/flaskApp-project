from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from uuid import uuid4

from db.rows import row_to_dict
from .database import get_db_connection, worker_connection, worker_pool

from .pipeline import run_contract_evaluation_job
from .pending_uploads import (cleanup_deleted_evaluations, cleanup_pending_uploads,
                              cleanup_removed_attachments, cleanup_requested, recheck_deleted_batch)
from .run_notifications import notification_loop
from .run_store import RunOwnershipLost, create_run, finish_run, run_claim, shutting_down
from .settings import load_contract_ai_config, positive_int, storage_settings
from .worker_log import configure_worker_log


_HEARTBEAT_SECONDS = 15
_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_notification_thread: threading.Thread | None = None
_cleanup_thread: threading.Thread | None = None


def queue_contract_evaluation_job(evaluation_id, requested_by, request_key=None, expected_revision=None, *, connection=None, item_ids=None):
    config = load_contract_ai_config()
    job, created = create_run(evaluation_id, requested_by, config, request_key, expected_revision, connection=connection, item_ids=item_ids)
    start_contract_evaluation_worker()
    return job, created


def start_contract_evaluation_worker() -> bool:
    global _worker_thread, _notification_thread, _cleanup_thread
    config = load_contract_ai_config()
    if config.get("CONTRACT_EVALUATION_AI", "worker_mode", fallback="embedded").strip().lower() != "embedded":
        return False
    if not all(config.getboolean("CONTRACT_EVALUATION_AI", key, fallback=False)
               for key in ("enabled", "worker_enabled")):
        return False
    with _worker_lock:
        if config.getboolean("CONTRACT_EVALUATION_AI", "worker_process", fallback=True):
            if _worker_thread is None or not _worker_thread.is_alive():
                from .managed_worker import supervise
                _worker_thread = threading.Thread(
                    target=supervise, name="contract-worker-supervisor", daemon=True,
                )
                _worker_thread.start()
            return True
        configure_worker_log(config)
        if _cleanup_thread is None or not _cleanup_thread.is_alive():
            _cleanup_thread = threading.Thread(
                target=_cleanup_loop, name="contract-evaluation-cleanup", daemon=True,
            )
            _cleanup_thread.start()
        if _notification_thread is None or not _notification_thread.is_alive():
            _notification_thread = threading.Thread(
                target=notification_loop, name="contract-evaluation-notifications", daemon=True,
            )
            _notification_thread.start()
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(
                target=_worker_loop, name="contract-evaluation-ai", daemon=True,
            )
            _worker_thread.start()
    return True


def _cleanup_loop(worker_mode="embedded", stop=None):
    """Retry committed deletes immediately on boot and independently of long grading runs."""
    wake = cleanup_requested if stop is None else stop
    stop = stop or threading.Event()
    next_upload_cleanup = 0.0
    history_cursor = None
    retry_delay = 5
    while not stop.is_set():
        cleanup_requested.clear()
        pending = False
        try:
            config = load_contract_ai_config()
            section = "CONTRACT_EVALUATION_AI"
            if config.get(section, "worker_mode", fallback="embedded").strip().lower() != worker_mode:
                return
            if not all(config.getboolean(section, key, fallback=False) for key in ("enabled", "worker_enabled")):
                return
            settings = storage_settings(config)
            try:
                pending = cleanup_deleted_evaluations(settings)
            except Exception:
                pending = True
                logging.exception("계약평가 게시글 정리 실패")
            cleanup_removed_attachments(settings)
            if history_cursor != 0:
                try:
                    history_cursor = recheck_deleted_batch(settings, history_cursor)
                except Exception:
                    logging.exception("계약평가 이전 삭제 건 재확인 실패")
            if time.monotonic() >= next_upload_cleanup:
                next_upload_cleanup = time.monotonic() + 600
                with get_db_connection() as conn:
                    cleanup_pending_uploads(conn)
        except Exception:
            logging.exception("계약평가 정리 워커 처리 오류")
        wake.wait(retry_delay if pending else 60)
        retry_delay = min(60, retry_delay * 2) if pending else 5


def _worker_loop(worker_mode="embedded", stop=None):
    # Claims must start immediately: a job queued inside the executor would
    # have no heartbeat. API slots remain shared across jobs via PostgreSQL.
    config = load_contract_ai_config()
    size = max(0, config.getint("CONTRACT_EVALUATION_AI", "db_pool_size", fallback=8))
    logging.info("계약평가 워커 단기 트랜잭션 db_pool_size=%d", size)
    with worker_pool(size), ThreadPoolExecutor(max_workers=4, thread_name_prefix="contract-job") as pool:
        _dispatch_jobs(worker_mode, pool, stop)


def _dispatch_jobs(worker_mode, pool, stop=None):
    next_recovery = 0.0
    last_limits = None
    active = set()
    stop = stop or threading.Event()
    while not stop.is_set() and not shutting_down():
        try:
            config = load_contract_ai_config()
            if config.get("CONTRACT_EVALUATION_AI", "worker_mode", fallback="embedded").strip().lower() != worker_mode:
                return
            if not all(config.getboolean("CONTRACT_EVALUATION_AI", key, fallback=False)
                       for key in ("enabled", "worker_enabled")):
                return
            if time.monotonic() >= next_recovery:
                _recover_stale_jobs(config)
                next_recovery = time.monotonic() + 30
            for task in list(active):
                if task.done():
                    active.remove(task)
                    task.result()
            limit = min(4, positive_int(config, "CONTRACT_EVALUATION_AI", "job_parallelism", 2))
            limits = (limit, positive_int(config, "CONTRACT_TEXT_EXTRACTOR", "pdf_parallelism", 6),
                      positive_int(config, "CONTRACT_TEXT_EXTRACTOR", "pdf_page_timeout_seconds", 60))
            if limits != last_limits:
                logging.info("계약평가 워커 설정 job_parallelism=%d pdf_parallelism=%d pdf_page_timeout_seconds=%d",
                             *limits)
                last_limits = limits
            if len(active) >= limit:
                wait(active, timeout=5, return_when=FIRST_COMPLETED)
                continue
            if stop.is_set() or shutting_down():
                break
            job = _claim_next_job(limit)
            if job:
                active.add(pool.submit(_execute_claim, job))
            else:
                stop.wait(positive_int(config, "CONTRACT_EVALUATION_AI", "poll_seconds", 2))
        except Exception:
            if shutting_down():
                return
            logging.exception("계약평가 워커 처리 오류")
            stop.wait(5)


def run_external_worker():
    """Foreground service entry point. No Flask application or browser session required."""
    config = load_contract_ai_config()
    section = "CONTRACT_EVALUATION_AI"
    if config.get(section, "worker_mode", fallback="embedded").strip().lower() != "external":
        raise SystemExit("Set CONTRACT_EVALUATION_AI.worker_mode=external to run the standalone worker.")
    if not all(config.getboolean(section, key, fallback=False) for key in ("enabled", "worker_enabled")):
        raise SystemExit("Enable CONTRACT_EVALUATION_AI.enabled and worker_enabled before starting the worker.")
    def publish_heartbeat():
        with get_db_connection() as conn:
            conn.execute(
                """INSERT INTO contract_evaluation_worker_heartbeat(worker_kind, last_seen_at)
                   VALUES ('external', CURRENT_TIMESTAMP) ON CONFLICT (worker_kind) DO UPDATE
                   SET last_seen_at = CURRENT_TIMESTAMP"""
            )

    stop = threading.Event()
    def service_heartbeat():
        while not stop.wait(15):
            try:
                publish_heartbeat()
            except Exception:
                logging.exception("계약평가 서비스 워커 생존 신호 저장 실패")

    configure_worker_log(config)
    publish_heartbeat()
    threading.Thread(target=_cleanup_loop, args=("external", stop),
                     name="contract-evaluation-cleanup", daemon=True).start()
    threading.Thread(target=service_heartbeat, name="contract-service-heartbeat", daemon=True).start()
    threading.Thread(target=notification_loop, args=("external",),
                     name="contract-evaluation-notifications", daemon=True).start()
    try:
        _worker_loop("external")
    finally:
        stop.set()


def _claim_next_job(limit=2):
    claim_id = uuid4().hex
    with worker_connection() as conn:
        # Serialize admission, not execution. A second worker sharing this DB
        # must observe the committed running count before claiming another job.
        if not conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('ce:job-admission', 0)) AS ready"
        ).fetchone()["ready"]:
            return None
        job = conn.execute(
            """UPDATE contract_evaluation_jobs SET status = 'running', stage = 'extracting',
                      worker_id = %s, heartbeat_at = CURRENT_TIMESTAMP,
                      started_at = COALESCE(started_at, CURRENT_TIMESTAMP), updated_at = CURRENT_TIMESTAMP
               WHERE id = (
                   SELECT id FROM contract_evaluation_jobs WHERE status = 'queued'
                   ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1
               ) AND (SELECT count(*) FROM contract_evaluation_jobs WHERE status = 'running') < %s
               RETURNING *""",
            (claim_id, limit),
        ).fetchone()
        return row_to_dict(job) if job else None


def _execute_claim(job):
    try:
        _with_file_lease(job)
    finally:
        # The lease must be closed before retrying even on cancellation,
        # an early return or a failure to save a result.
        if not shutting_down():
            try:
                settings = storage_settings(load_contract_ai_config())
                cleanup_deleted_evaluations(settings, [job["evaluation_id"]])
                cleanup_removed_attachments(settings, job["evaluation_id"])
            except Exception:
                cleanup_requested.set()
                logging.exception("계약평가 종료 후 정리 실패, 자동 재시도 예정")


def _with_file_lease(job):
    # Keep a session lock without an open transaction while rendering and calling the API.
    with get_db_connection() as lease:
        lease.execute("SELECT pg_advisory_lock_shared(hashtextextended('ce-files:' || %s, 0))",
                      (job["evaluation_id"],))
        owned = lease.execute(
            "SELECT 1 FROM contract_evaluation_jobs WHERE id=%s AND status='running' AND worker_id=%s",
            (job["id"], job["worker_id"]),
        ).fetchone()
        lease.commit()
        if not owned:
            return
        try:
            _process_claim(job)
        except RunOwnershipLost:
            logging.info("계약평가 중지 또는 실행 소유권 변경: %s", job["id"])


def _process_claim(job):
    job_id = job["id"]
    evaluation_id = job["evaluation_id"]
    claim_id = job["worker_id"]
    logging.info("계약평가 시작 job=%s attempt=%s", job_id, job.get("attempt"))
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_renew_claim, args=(job_id, claim_id, stop), daemon=True,
        name=f"contract-heartbeat-{job_id}",
    )
    heartbeat.start()
    try:
        with run_claim(job_id, claim_id, stop):
            try:
                run_contract_evaluation_job(job_id, evaluation_id)
            except RunOwnershipLost:
                raise
            except Exception as exc:
                if shutting_down():
                    logging.info("계약평가 종료 중단 job=%s, 다음 실행 시 자동 복구", job_id)
                    return
                logging.exception("계약평가 회차 실패: %s", job_id)
                finish_run(job_id, evaluation_id, "failed", error=str(exc))
    finally:
        stop.set()


def _renew_claim(job_id, claim_id, stop):
    while not stop.wait(_HEARTBEAT_SECONDS):
        if shutting_down():
            stop.set()
            return
        try:
            with worker_connection() as conn:
                changed = conn.execute(
                    """UPDATE contract_evaluation_jobs SET heartbeat_at = CURRENT_TIMESTAMP
                       WHERE id = %s AND status = 'running' AND worker_id = %s""",
                    (job_id, claim_id),
                ).rowcount
                if not changed:
                    stop.set()
                    return
        except Exception:
            logging.exception("계약평가 워커 생존 신호 저장 실패: %s", job_id)


def _recover_stale_jobs(config):
    stale_minutes = positive_int(config, "CONTRACT_EVALUATION_AI", "stale_job_minutes", 30)
    with worker_connection() as conn:
        # Allow a newly claimed job to acquire its session lease and send
        # its first heartbeat (15s). Older rows without a claim use the
        # configured stale interval. Lock rows before testing the lease.
        candidates = conn.execute(
            """SELECT j.id, j.evaluation_id FROM contract_evaluation_jobs j
               JOIN contract_evaluations e ON e.evaluation_id = j.evaluation_id
               WHERE j.status = 'running' AND e.is_deleted = 0
                 AND ((j.worker_id IS NOT NULL AND j.heartbeat_at < CURRENT_TIMESTAMP - %s * INTERVAL '1 second')
                      OR COALESCE(j.heartbeat_at, j.updated_at) < CURRENT_TIMESTAMP - %s * INTERVAL '1 minute')
               ORDER BY j.id FOR UPDATE OF j, e SKIP LOCKED""",
            (_HEARTBEAT_SECONDS + 5, stale_minutes),
        ).fetchall()
        for job in candidates:
            # _with_file_lease holds the matching shared lock for the entire
            # job. PostgreSQL releases it even when Windows kills the process.
            if not conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended('ce-files:' || %s, 0)) AS free",
                (job["evaluation_id"],),
            ).fetchone()["free"]:
                continue
            conn.execute(
                """UPDATE contract_evaluation_jobs SET status='queued', stage='queued',
                          worker_id=NULL, heartbeat_at=NULL, updated_at=CURRENT_TIMESTAMP,
                          progress_message='중단된 평가를 이어서 처리하기 위해 대기 중입니다.'
                   WHERE id=%s AND status='running'""", (job["id"],))
            conn.execute("UPDATE contract_evaluations SET status='queued' WHERE evaluation_id=%s",
                         (job["evaluation_id"],))
            logging.info("계약평가 자동 복구 대기 job=%s", job["id"])
