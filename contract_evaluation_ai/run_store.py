"""Immutable inputs for evaluation runs and ownership checks for worker writes."""
from __future__ import annotations

import sys
from concurrent.futures import thread as futures_thread
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from db.rows import row_to_dict
from .database import get_db_connection, worker_connection
from .manual import parse_active_manual_items

from .settings import ALLOWED_EXTENSIONS, project_path


class JobRevisionConflict(ValueError):
    pass


class RunOwnershipLost(RuntimeError):
    pass


_active_claim = ContextVar("contract_evaluation_claim", default=None)
_cancelled = ContextVar("contract_evaluation_cancelled", default=None)
_current_file = ContextVar("contract_evaluation_file", default=None)


@contextmanager
def file_scope(progress):
    token = _current_file.set(progress)
    try:
        yield
    finally:
        _current_file.reset(token)


@contextmanager
def file_request():
    """HTTP, capacity waits and bounded retry sleeps are accounted separately."""
    progress = _current_file.get()
    if progress is not None:
        progress.touch(busy=1)
    try:
        check_cancelled()
        yield
    finally:
        if progress is not None:
            progress.touch(busy=-1)


def file_progress(step=None):
    check_cancelled()
    progress = _current_file.get()
    if progress is not None:
        progress.touch(step)


def file_identity():
    claim = _active_claim.get()
    progress = _current_file.get()
    return f"job={claim[0] if claim else '-'} attachment={progress.fid if progress else '-'}"


def file_cancel_event():
    progress = _current_file.get()
    return progress.expired if progress else None


@contextmanager
def run_claim(job_id, claim_id, stop=None):
    token = _active_claim.set((job_id, claim_id))
    stopped = _cancelled.set(stop)
    try:
        yield
    finally:
        _cancelled.reset(stopped)
        _active_claim.reset(token)


def shutting_down():
    # CPython closes the executor queue before sys.is_finalizing() becomes
    # true. Nested submits during that window can look like reader failures.
    return sys.is_finalizing() or getattr(futures_thread, "_shutdown", False)


def check_cancelled():
    if shutting_down():
        raise RunOwnershipLost("포털 종료로 중단된 평가는 다음 실행 시 이어서 처리합니다.")
    progress = _current_file.get()
    if progress is not None and progress.expired.is_set():
        raise RunOwnershipLost("진행이 멈춘 첨부의 이전 작업을 중단했습니다.")
    stop = _cancelled.get()
    if stop is not None and stop.is_set():
        raise RunOwnershipLost("중지된 평가의 남은 판독을 취소했습니다.")


def wait_for_retry(seconds, sleep):
    stop = _cancelled.get()
    if stop is None:
        sleep(seconds)
    elif stop.wait(seconds):
        raise RunOwnershipLost("중지된 평가의 재시도를 취소했습니다.")


def check_active_request(conn):
    """Do not start another HTTP request for a cancelled or reassigned run."""
    check_cancelled()
    claim = _active_claim.get()
    if claim and not conn.execute(
        "SELECT 1 FROM contract_evaluation_jobs WHERE id=%s AND worker_id=%s AND status='running'",
        claim,
    ).fetchone():
        stop = _cancelled.get()
        if stop is not None:
            stop.set()
        raise RunOwnershipLost("평가가 중지되었거나 다른 워커에 할당되었습니다.")


def job_write_connection(job_id):
    """Lock the owned run for the full duration of the caller's transaction."""
    check_cancelled()
    claim = _active_claim.get()
    if not claim or claim[0] != job_id:
        raise RunOwnershipLost("평가 작업의 실행 권한이 만료됐습니다.")
    conn = worker_connection()
    try:
        conn.execute("SET LOCAL lock_timeout = '30s'")
        owned = conn.execute(
            """SELECT id FROM contract_evaluation_jobs
               WHERE id = %s AND status = 'running' AND worker_id = %s FOR UPDATE""",
            (job_id, claim[1]),
        ).fetchone()
        if not owned:
            raise RunOwnershipLost("다른 워커가 이 평가를 이어서 처리합니다.")
        check_cancelled()
        return conn
    except Exception:
        conn.close()
        raise


def image_call_reserver(job_id):
    """Capture the worker's claim before dispatching image tasks to other threads."""
    claim = _active_claim.get()
    if not claim or claim[0] != job_id:
        raise RunOwnershipLost("이미지 판독 작업의 실행 권한이 없습니다.")
    def reserve(limit):
        return reserve_image_call(job_id, claim[1], limit)
    return reserve


def reserve_image_call(job_id, claim_id, limit):
    with worker_connection() as conn:
        changed = conn.execute(
            """UPDATE contract_evaluation_jobs SET image_api_calls = image_api_calls + 1
               WHERE id = %s AND worker_id = %s AND status = 'running'
                 AND (%s = 0 OR image_api_calls < %s)""",
            (job_id, claim_id, limit, limit),
        ).rowcount
        if changed:
            return True
        owned = conn.execute(
            """SELECT id FROM contract_evaluation_jobs
               WHERE id = %s AND worker_id = %s AND status = 'running'""",
            (job_id, claim_id),
        ).fetchone()
        if not owned:
            raise RunOwnershipLost("다른 워커가 이 평가를 이어서 처리합니다.")
        return False


def runtime_settings(config):
    from .evidence_extraction import EVIDENCE_VERSION

    # Whitelist model identity and limits. Credentials and URLs stay in config.
    options = {
        "CONTRACT_TEXT_EXTRACTOR": (
            "max_excel_rows_per_sheet",
            "max_excel_columns", "max_cell_chars", "max_api_calls_per_file",
            "max_output_chars", "mock_max_chars",
            "unit_chars", "image_tile_side", "office_expanded_mib", "office_converter_path",
            "office_convert_seconds", "image_parallelism", "max_api_calls_per_run",
        ),
        "CONTRACT_LLM": ("mode", "model_name", "temperature", "max_input_bytes", "max_attempts"),
    }
    result = {}
    for section, keys in options.items():
        result[section] = {
            key: config.get(section, key, fallback="mock" if key == "mode" else "").strip()
            for key in keys
        }
    endpoint = config.get("CONTRACT_LLM", "base_url", fallback="").strip()
    result["CONTRACT_LLM"]["endpoint_fingerprint"] = sha256(endpoint.encode("utf-8")).hexdigest()
    result["CONTRACT_TEXT_EXTRACTOR"].update(result["CONTRACT_LLM"])
    result["CONTRACT_TEXT_EXTRACTOR"]["reader_version"] = EVIDENCE_VERSION
    return result


def _snapshot_settings(config):
    runtime = runtime_settings(config)
    modes = {settings["mode"].lower() for settings in runtime.values()}
    if modes - {"mock", "internal"}:
        raise ValueError("지원하지 않는 계약평가 API 모드입니다.")
    mode = next(iter(modes)) if len(modes) == 1 else "mixed"
    result = {"execution_mode": mode, "runtime": runtime}
    # Store the selection policy separately. A full original transcription remains
    # reusable regardless of which page-selection method a later request chooses.
    from .montage import GROUPS, SECTION
    result["montage"] = {"image_montage_mode": config.get(SECTION, "image_montage_mode", fallback="off")}
    for kind, (_, default, _) in GROUPS.items():
        result["montage"][kind + "_grid"] = config.get(SECTION, kind + "_grid", fallback=default)
    for key, option, filename in (
        ("manual_text", "manual_path", "evaluation_manual.md"),
        ("routing_prompt", "routing_prompt_path", "routing_prompt.md"),
        ("classification_prompt", "classification_prompt_path", "classification_prompt.md"),
        ("scoring_prompt", "scoring_prompt_path", "scoring_prompt.md"),
        ("risk_scoring_prompt", "risk_scoring_prompt_path", "risk_scoring_prompt.md"),
    ):
        path = project_path(config, option, f"prompts/contract_evaluation/{filename}")
        result[key] = path.read_text(encoding="utf-8")
    return result


def _check_existing_scope(conn, job_id, item_ids):
    row = conn.execute("SELECT settings FROM contract_evaluation_run_settings WHERE job_id=%s", (job_id,)).fetchone()
    settings = row["settings"] if row else {}
    all_ids = {item["item_id"] for item in parse_active_manual_items(settings.get("manual_text", ""))}
    if set(settings.get("selected_ids", all_ids)) != (all_ids if item_ids is None else set(item_ids)):
        raise JobRevisionConflict("다른 항목으로 접수된 평가 요청입니다. 결과를 확인하고 다시 선택해 주세요.")


def _prepare_item_rows(conn, job_id, evaluation_id, settings, item_ids, revision):
    sheet_items = parse_active_manual_items(settings["manual_text"], include_fixed_na=True)
    items = [item for item in sheet_items if not item.get("fixed_na")]
    all_ids = {item["item_id"] for item in items}
    if not items or len(sheet_items) != len({item["item_id"] for item in sheet_items}):
        raise ValueError("평가 기준에 고유한 활성 항목이 필요합니다.")
    selected = all_ids if item_ids is None else set(item_ids)
    if not selected.issubset(all_ids):
        raise ValueError("현재 평가 기준에 없는 항목입니다. 화면을 새로 열어 주세요.")
    settings["selected_ids"] = sorted(selected)
    retained = {}
    if selected != all_ids:
        previous = conn.execute(
            """SELECT j.id, j.input_revision, s.settings->'retained' AS retained,
                      s.settings->>'manual_text' AS manual_text
               FROM contract_evaluation_jobs j LEFT JOIN contract_evaluation_run_settings s ON s.job_id=j.id
               WHERE j.evaluation_id=%s AND j.id < %s ORDER BY j.id DESC LIMIT 1""",
            (evaluation_id, job_id),
        ).fetchone()
        if previous:
            previous_rules = {item["item_id"]: item["manual_text"]
                              for item in parse_active_manual_items(previous["manual_text"] or "")}
            reusable = [item["item_id"] for item in items if item["item_id"] not in selected
                        and previous_rules.get(item["item_id"]) == item["manual_text"]]
            copied = conn.execute(
                """INSERT INTO contract_evaluation_item_results
                   (job_id,evaluation_id,item_id,item_name,max_score,score,status,reason,evidence,
                    satisfied_requirements,missing_requirements,confidence,prompt_version,created_at,updated_at)
                   SELECT %s,evaluation_id,item_id,item_name,max_score,score,status,reason,evidence,
                          satisfied_requirements,missing_requirements,confidence,prompt_version,created_at,updated_at
                   FROM contract_evaluation_item_results WHERE job_id=%s
                     AND item_id IN (SELECT jsonb_array_elements_text(%s::jsonb))
                   RETURNING item_id,status""", (job_id, previous["id"], reusable),
            ).fetchall()
            for row in copied:
                origin = (previous["retained"] or {}).get(row["item_id"]) or {
                    "job_id": previous["id"], "revision": previous["input_revision"]}
                retained[row["item_id"]] = origin
                if origin["revision"] != revision or row["status"] not in ("scored", "not_applicable"):
                    settings["retained_needs_review"] = True
    settings["retained"] = retained
    for item in sheet_items:
        if item["item_id"] in retained:
            continue
        chosen = item["item_id"] in selected
        if item.get("fixed_na"):
            status = "not_applicable"
        elif chosen:
            status = "grading"
        else:
            status = "not_evaluated"
            settings["retained_needs_review"] = True
        conn.execute(
            """INSERT INTO contract_evaluation_item_results(job_id,evaluation_id,item_id,item_name,max_score,status)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (job_id, evaluation_id, item["item_id"], item["item_name"], item["max_score"],
             status),
        )


def create_run(evaluation_id, requested_by, config, request_key=None, expected_revision=None, *, connection=None, item_ids=None):
    request_key = uuid4().hex if request_key is None else request_key
    if not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 100:
        raise ValueError("유효한 평가 실행 요청 키가 필요합니다.")
    if item_ids is not None and (not isinstance(item_ids, list) or not item_ids or
                                 not all(isinstance(value, str) and value.strip() for value in item_ids) or
                                 len(set(item_ids)) != len(item_ids)):
        raise ValueError("평가할 항목을 하나 이상 선택해 주세요.")
    if expected_revision is not None:
        try:
            expected_revision = int(expected_revision)
        except (ValueError, TypeError) as exc:
            raise ValueError("첨부 목록 버전을 확인해 주세요.") from exc
    with (nullcontext(connection) if connection is not None else get_db_connection()) as conn:
        evaluation = conn.execute(
            """SELECT *, to_jsonb(ce) AS snapshot FROM contract_evaluations ce
               WHERE evaluation_id = %s AND is_deleted = 0 FOR UPDATE""",
            (evaluation_id,),
        ).fetchone()
        if not evaluation:
            raise LookupError("계약평가 정보를 찾을 수 없습니다.")
        previous = conn.execute(
            """SELECT j.* FROM contract_evaluation_run_requests r
               JOIN contract_evaluation_jobs j ON j.id = r.job_id
               WHERE r.evaluation_id = %s AND r.request_key = %s""",
            (evaluation_id, request_key),
        ).fetchone()
        if previous:
            _check_existing_scope(conn, previous["id"], item_ids)
            return row_to_dict(previous), False
        revision = int(evaluation["revision"])
        if expected_revision is not None and revision != expected_revision:
            raise JobRevisionConflict("첨부파일이 변경되었습니다. 새 목록을 확인하고 평가를 실행해 주세요.")
        active = conn.execute(
            """SELECT * FROM contract_evaluation_jobs
               WHERE evaluation_id = %s AND status IN ('queued', 'running')""",
            (evaluation_id,),
        ).fetchone()
        if active:
            if active["input_revision"] != revision:
                raise JobRevisionConflict("이전 첨부 목록을 평가 중입니다. 변경한 파일은 완료 후 새로 평가해 주세요.")
            _check_existing_scope(conn, active["id"], item_ids)
            _record_request(conn, evaluation_id, request_key, active["id"])
            return row_to_dict(active), False
        if not config.getboolean("CONTRACT_EVALUATION_AI", "enabled", fallback=False):
            raise ValueError("계약평가 처리가 비활성화되어 있습니다.")
        if not config.getboolean("CONTRACT_EVALUATION_AI", "worker_enabled", fallback=False):
            raise ValueError("계약평가 워커가 비활성화되어 있습니다.")
        mode = config.get("CONTRACT_EVALUATION_AI", "worker_mode", fallback="embedded").strip().lower()
        if mode not in {"external", "embedded"}:
            raise ValueError("계약평가 워커 모드 설정을 확인해 주세요.")
        if mode == "external" and not conn.execute(
            """SELECT 1 FROM contract_evaluation_worker_heartbeat WHERE worker_kind = 'external'
               AND last_seen_at >= CURRENT_TIMESTAMP - INTERVAL '60 seconds'"""
        ).fetchone():
            raise ValueError("계약평가 워커가 응답하지 않습니다. 잠시 후 다시 실행해 주세요.")
        settings = _snapshot_settings(config)
        job = conn.execute(
            """INSERT INTO contract_evaluation_jobs (
                   evaluation_id, attempt, request_key, input_revision, execution_mode,
                   requested_by, progress_message
               )
               SELECT %s, COALESCE(MAX(attempt), 0) + 1, %s, %s, %s, %s, %s
               FROM contract_evaluation_jobs WHERE evaluation_id = %s
               RETURNING *""",
            (evaluation_id, request_key, revision, settings["execution_mode"], requested_by,
             "평가 작업을 접수했습니다.", evaluation_id),
        ).fetchone()
        job_id = job["id"]
        inserted = conn.execute(
            """INSERT INTO contract_evaluation_job_inputs
                   (job_id, attachment_id, file_name, file_path, mime_type, description, file_sha256)
               SELECT %s, id, file_name, file_path, mime_type, description, file_sha256 FROM attachments
               WHERE board_type = 'contract_evaluation' AND item_key = %s AND COALESCE(is_deleted, 0) = 0
               RETURNING file_name""",
            (job_id, evaluation_id),
        )
        inputs = inserted.fetchall()
        if not inputs:
            raise ValueError("평가할 첨부파일이 없습니다.")
        unsupported = [row["file_name"] for row in inputs
                       if Path(row["file_name"]).suffix.lower().lstrip(".") not in ALLOWED_EXTENSIONS]
        if unsupported:
            raise ValueError("지원 형식으로 교체하거나 제외할 파일: " + ", ".join(unsupported))
        _prepare_item_rows(conn, job_id, evaluation_id, settings, item_ids, revision)
        conn.execute(
            """INSERT INTO contract_evaluation_run_settings(job_id, evaluation, settings)
               VALUES (%s, %s, %s)""",
            (job_id, evaluation["snapshot"], settings),
        )
        conn.execute("UPDATE contract_evaluations SET status = 'queued' WHERE evaluation_id = %s", (evaluation_id,))
        _record_request(conn, evaluation_id, request_key, job_id)
        return row_to_dict(job), True


def _record_request(conn, evaluation_id, request_key, job_id):
    conn.execute(
        """INSERT INTO contract_evaluation_run_requests(evaluation_id, request_key, job_id)
           VALUES (%s, %s, %s)""",
        (evaluation_id, request_key, job_id),
    )


def load_run_inputs(job_id, evaluation_id):
    with worker_connection() as conn:
        snapshot = conn.execute(
            """SELECT s.evaluation, s.settings, j.created_at::date::text AS assessment_date,
                      ARRAY(SELECT r.item_id FROM contract_evaluation_item_results r
                            WHERE r.job_id = j.id AND r.evaluation_id = j.evaluation_id
                              AND ((r.status = 'scored' AND r.score IS NOT NULL)
                                   OR r.status = 'not_applicable')) AS saved_items
               FROM contract_evaluation_run_settings s
               JOIN contract_evaluation_jobs j ON j.id = s.job_id
               WHERE s.job_id = %s AND j.evaluation_id = %s""",
            (job_id, evaluation_id),
        ).fetchone()
        if not snapshot:
            raise ValueError("접수 당시의 첨부 목록이 없습니다. 새 회차에서 평가해 주세요.")
        attachments = conn.execute(
            """SELECT i.attachment_id AS id, i.file_name, i.file_path, i.mime_type, i.description,
                      i.file_sha256, prior.classification_result AS previous_routes
               FROM contract_evaluation_job_inputs i
               LEFT JOIN LATERAL (
                   SELECT d.classification_result FROM contract_evaluation_documents d
                   WHERE d.evaluation_id = %s AND d.attachment_id = i.attachment_id
                     AND d.job_id < i.job_id AND d.file_sha256 = i.file_sha256
                     AND d.file_name = i.file_name AND d.extraction_status = 'completed'
                     AND d.classification_status = 'indexed'
                   ORDER BY d.job_id DESC LIMIT 1
               ) prior ON TRUE
               WHERE i.job_id = %s ORDER BY i.attachment_id""",
            (evaluation_id, job_id),
        ).fetchall()
        # The saved list belongs to this job only. Never mutate the
        # immutable submission or reuse another job's scores for regrading.
        settings = dict(snapshot["settings"], saved_items=snapshot["saved_items"])
        return (dict(snapshot["evaluation"], assessment_date=snapshot["assessment_date"]),
                [row_to_dict(row) for row in attachments], settings)


def finish_run(job_id, evaluation_id, status, error=None):
    messages = {
        "completed": "평가가 완료되었습니다.",
        "review_required": "평가가 종료되었습니다. 확인이 필요한 근거가 있습니다.",
        "failed": "평가 처리 중 오류가 발생했습니다.",
    }
    with job_write_connection(job_id) as conn:
        job = conn.execute(
            """UPDATE contract_evaluation_jobs SET status = %s, stage = %s, progress_message = %s,
                      error_message = %s, finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
               WHERE id = %s AND evaluation_id = %s RETURNING execution_mode, requested_by""",
            (status, status, messages[status], str(error)[:4000] if error else None, job_id, evaluation_id),
        ).fetchone()
        if not job:
            raise LookupError("평가 회차가 일치하지 않습니다.")
        if status == "failed":
            conn.execute("""UPDATE contract_evaluation_item_results SET status='grading_failed'
                            WHERE job_id=%s AND status='grading'""", (job_id,))
        conn.execute(
            "UPDATE contract_evaluations SET status = %s WHERE evaluation_id = %s",
            (status, evaluation_id),
        )
        recipient = (job["requested_by"] or "").strip()
        delivery = "pending"
        if job["execution_mode"] != "internal":
            delivery = "mock"
        elif not recipient or recipient.upper() == "SYSTEM":
            delivery = "recipient_missing"
        conn.execute(
            """INSERT INTO contract_evaluation_notification_outbox(job_id, recipient, status)
               VALUES (%s, %s, %s) ON CONFLICT (job_id) DO NOTHING""",
            (job_id, recipient, delivery),
        )
