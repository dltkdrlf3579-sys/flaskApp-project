"""Deliver completed-run notifications independently of evaluation processing."""
from __future__ import annotations

import logging
import time
from urllib.parse import quote
from uuid import uuid4

from .database import CONNECT_WINDOW, get_db_connection
from .settings import load_contract_ai_config


POLL_SECONDS = 30


def notification_loop(worker_mode="embedded"):
    last_error = None
    next_log = 0
    while True:
        try:
            config = load_contract_ai_config()
            if config.get("CONTRACT_EVALUATION_AI", "worker_mode", fallback="embedded").strip().lower() != worker_mode:
                return
            if not all(config.getboolean("CONTRACT_EVALUATION_AI", key, fallback=False)
                       for key in ("enabled", "worker_enabled")):
                return
            delivered = deliver_next_notification(config)
            last_error = None
            if delivered:
                continue
        except Exception as exc:
            now = time.monotonic()
            signature = (type(exc), str(exc))
            if signature != last_error or now >= next_log:
                logging.exception("계약평가 완료 알림 대기열 처리 실패 · %s초 후 다시 확인합니다.", POLL_SECONDS)
                last_error = signature
                next_log = now + 300
        time.sleep(POLL_SECONDS)


def deliver_next_notification(config):
    # A machine switched back to mock mode might still have real runs in its outbox.
    if config.get("CONTRACT_LLM", "mode", fallback="mock").strip().lower() != "internal":
        return False

    token = uuid4().hex
    # Keep the claim while recording the webhook response, including a DB reconnect.
    chatbot_timeout = config.getint("NOTIFICATION", "chatbot_timeout", fallback=5)
    timeout = max(60, chatbot_timeout * 2) + CONNECT_WINDOW
    with get_db_connection() as conn:
        conn.execute(
            """UPDATE contract_evaluation_notification_outbox
               SET status = 'unconfirmed', claim_token = NULL, updated_at = CURRENT_TIMESTAMP
               WHERE status = 'sending' AND attempt >= 3 AND next_attempt_at <= CURRENT_TIMESTAMP"""
        )
        row = conn.execute(
            """WITH due AS (
                   SELECT o.job_id FROM contract_evaluation_notification_outbox o
                   JOIN contract_evaluation_jobs j ON j.id = o.job_id
                   WHERE j.execution_mode = 'internal' AND o.status IN ('pending','sending')
                     AND o.attempt < 3 AND o.next_attempt_at <= CURRENT_TIMESTAMP
                   ORDER BY o.next_attempt_at, o.job_id LIMIT 1 FOR UPDATE OF o SKIP LOCKED
               )
               UPDATE contract_evaluation_notification_outbox o SET status = 'sending',
                      claim_token = %s, attempt = o.attempt + 1, updated_at = CURRENT_TIMESTAMP,
                      next_attempt_at = CURRENT_TIMESTAMP + %s * INTERVAL '1 second'
               FROM due, contract_evaluation_jobs j WHERE o.job_id = due.job_id AND j.id = o.job_id
               RETURNING o.job_id, o.recipient, o.attempt, j.evaluation_id, j.attempt AS run_number,
                         j.status AS run_status""",
            (token, timeout),
        ).fetchone()
    if not row:
        return False
    path = f"/contract-evaluation/{quote(row['evaluation_id'], safe='')}?job_id={row['job_id']}"
    base = config.get("NOTIFICATION", "portal_base_url", fallback="").strip().rstrip("/")
    try:
        from notification_service import get_notification_service

        response = get_notification_service().send_event_notification(
            channel="chatbot",
            event="contract_evaluation_finished",
            recipients=[row["recipient"]],
            context={
                "evaluation_id": row["evaluation_id"], "attempt": row["run_number"],
                "status": row["run_status"], "result_url": base + path,
            },
            metadata={"event_id": f"contract_evaluation_finished:{row['job_id']}"},
        )
        if not (200 <= response["response_code"] < 300):
            raise ValueError("웹훅 응답 상태를 확인해야 합니다.")
        state = "accepted"
    except Exception:
        logging.warning("계약평가 알림 응답을 확인하지 못했습니다: job=%s attempt=%s", row["job_id"], row["attempt"])
        state = "unconfirmed" if row["attempt"] >= 3 else "pending"
    with get_db_connection() as conn:
        conn.execute(
            """UPDATE contract_evaluation_notification_outbox SET status = %s, claim_token = NULL,
                      next_attempt_at = CURRENT_TIMESTAMP + %s * INTERVAL '1 second',
                      updated_at = CURRENT_TIMESTAMP WHERE job_id = %s AND claim_token = %s""",
            (state, row["attempt"] * 30, row["job_id"], token),
        )
    return True
