from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import math
import re
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4


from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_file, session, url_for

from audit_logger import record_menu_view
from db.rows import row_to_dict
from contract_evaluation_ai.database import get_db_connection
from contract_evaluation_ai.pending_uploads import cleanup_deleted_evaluations, cleanup_pending_uploads, cleanup_removed_attachments
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.risk_score import deduction_lines
from contract_evaluation_ai.settings import ALLOWED_EXTENSIONS, load_contract_ai_config, project_path, storage_settings
from contract_evaluation_ai import JobRevisionConflict, queue_contract_evaluation_job
from permission_helpers import enforce_permission, get_user_permission_level, is_super_admin
from upload_utils import sanitize_filename


contract_evaluation_bp = Blueprint("contract_evaluation", __name__)

CONTRACT_EVALUATION_MENU_CODE = "CONTRACT_EVALUATION"
ATTACHMENT_BOARD_TYPE = "contract_evaluation"
ARCHIVE_EXTENSIONS = {"zip", "7z", "rar", "tar", "gz", "alz", "egg"}
ALLOWED_PER_PAGE = {10, 25, 50, 100}
PROJECT_ROOT = Path(__file__).resolve().parent

STATUS_LABELS = {
    "draft": "작성 중",
    "registered": "평가 전",
    "queued": "처리 대기",
    "extracting": "텍스트 추출 중",
    "classifying": "항목 분류 중",
    "scoring": "AI 평가 중",
    "review_required": "확인 필요",
    "completed": "평가 완료",
    "failed": "처리 실패",
}


def _load_upload_settings() -> dict[str, Any]:
    config = load_contract_ai_config()

    default_max_upload_size_mb = config.getint(
        "SECURITY",
        "max_upload_size_mb",
        fallback=10,
    )
    max_upload_size_mb = config.getint(
        "CONTRACT_EVALUATION",
        "max_upload_size_mb",
        fallback=default_max_upload_size_mb,
    )
    return {
        **storage_settings(config),
        "max_upload_size_mb": max(1, max_upload_size_mb),
        "allowed_extensions": list(ALLOWED_EXTENSIONS),
    }


def _upload_server_error(message, status=500):
    reference = uuid4().hex[:12]
    logging.exception("계약평가 업로드 오류 [%s] %s", reference, message)
    return jsonify(success=False, message=message, reference=reference), status


def _validate_contract_evaluation_files(
    files,
    upload_settings: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    allowed_extensions = set(upload_settings["allowed_extensions"])
    max_upload_size_mb = int(upload_settings["max_upload_size_mb"])
    max_upload_size_bytes = max_upload_size_mb * 1024 * 1024
    valid_files: list[dict[str, Any]] = []
    errors: list[str] = []

    for index, file in enumerate(files):
        original_filename = str(getattr(file, "filename", "") or "").strip()
        if not original_filename:
            continue

        # Keep the portal's numbered downloads recognizable when uploaded again.
        numbered = re.fullmatch(r"(.+)( \([1-9][0-9]*\))(\.[a-zA-Z0-9]+)", original_filename)
        safe_filename = sanitize_filename(
            numbered[1] + numbered[3] if numbered else original_filename,
            fallback_prefix="contract_evaluation",
        )
        if numbered and "." in safe_filename:
            stem, ext = safe_filename.rsplit(".", 1)
            safe_filename = stem + numbered[2] + "." + ext
        extension = (
            safe_filename.rsplit(".", 1)[1].lower()
            if "." in safe_filename
            else ""
        )
        if extension not in allowed_extensions:
            if extension in ARCHIVE_EXTENSIONS:
                errors.append(f"{original_filename}: 압축을 푼 뒤 안에 있는 증빙파일을 선택해 주세요.")
            else:
                errors.append(f"{original_filename}: 지원 형식은 {', '.join(ALLOWED_EXTENSIONS)}입니다.")
            continue

        try:
            file.seek(0, 2)
            file_size = file.tell()
            file.seek(0)
        except (AttributeError, OSError, ValueError):
            errors.append(f"{original_filename}: 파일 크기를 확인할 수 없습니다.")
            continue

        if file_size > max_upload_size_bytes:
            size_mb = file_size / (1024 * 1024)
            errors.append(
                f"{original_filename}: 파일당 최대 {max_upload_size_mb}MB를 "
                f"초과했습니다. 현재 크기: {size_mb:.2f}MB"
            )
            continue

        if file_size == 0:
            errors.append(f"{original_filename}: 빈 파일은 등록할 수 없습니다.")
            continue
        valid_files.append({
            "file": file,
            "safe_filename": safe_filename,
            "extension": extension,
            "file_size": file_size,
            "size_mb": file_size / (1024 * 1024),
            "index": index,
        })

    return valid_files, errors


def _current_evaluator() -> dict[str, str]:
    evaluator_id = str(
        session.get("user_id")
        or session.get("login_id")
        or session.get("loginid")
        or "SYSTEM"
    ).strip()
    evaluator_name = str(session.get("user_name") or evaluator_id).strip()
    evaluator_dept_id = str(
        session.get("deptid")
        or session.get("dept_id")
        or ""
    ).strip()
    evaluator_dept_name = str(
        session.get("deptname")
        or session.get("dept_name")
        or session.get("department")
        or ""
    ).strip()
    return {
        "id": evaluator_id,
        "name": evaluator_name,
        "dept_id": evaluator_dept_id,
        "dept_name": evaluator_dept_name,
    }


def _next_evaluation_identity(conn) -> tuple[int, str]:
    row = conn.execute(
        "SELECT nextval(pg_get_serial_sequence('contract_evaluations', 'id')) AS id"
    ).fetchone()
    if not row or row.get("id") is None:
        raise RuntimeError("평가ID 생성용 시퀀스를 확인할 수 없습니다.")
    record_id = int(row["id"])
    return record_id, f"CE{date.today().year}-{record_id:06d}"


def _attachment_storage_path(path: Path) -> str:
    try:
        return path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def _cleanup_saved_files(saved_paths: list[Path], evaluation_dir: Path | None) -> None:
    for saved_path in saved_paths:
        try:
            saved_path.unlink(missing_ok=True)
        except OSError:
            logging.exception("계약평가 등록 실패 파일 정리 오류: %s", saved_path)
    if evaluation_dir:
        try:
            evaluation_dir.rmdir()
        except OSError:
            pass


def _parse_positive_int(raw_value: Any, default: int) -> int:
    try:
        return max(1, int(raw_value))
    except (TypeError, ValueError):
        return default


def _parse_per_page(raw_value: Any) -> int:
    value = _parse_positive_int(raw_value, 10)
    return value if value in ALLOWED_PER_PAGE else 10


def _valid_iso_date(raw_value: Any) -> str | None:
    value = str(raw_value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _build_filters(args) -> tuple[str, list[Any]]:
    conditions = ["ce.is_deleted = 0"]
    params: list[Any] = []

    contract_name = str(args.get("contract_name", "")).strip()
    if contract_name:
        conditions.append("ce.contract_name ILIKE %s")
        params.append(f"%{contract_name}%")

    company_name = str(args.get("company_name", "")).strip()
    if company_name:
        conditions.append("ce.company_name ILIKE %s")
        params.append(f"%{company_name}%")

    business_number = str(args.get("business_number", "")).strip()
    if business_number:
        conditions.append("strpos(replace(ce.business_number, '-', ''), %s) > 0")
        params.append(business_number.replace("-", "") or business_number)

    start = _valid_iso_date(args.get("created_at_start"))
    end = _valid_iso_date(args.get("created_at_end"))
    if (args.get("created_at_start") and not start) or (args.get("created_at_end") and not end):
        abort(400, description="등록일을 올바른 날짜로 입력해 주세요.")
    if start and end and start > end:
        abort(400, description="등록일 종료일은 시작일과 같거나 이후여야 합니다.")
    if start:
        conditions.append("ce.created_at >= %s::date")
        params.append(start)
    if end:
        conditions.append("ce.created_at < (%s::date + 1)")
        params.append(end)

    reference = str(args.get("evaluation_id", "")).strip()
    partner = str(args.get("partner", "")).strip()
    if partner:
        conditions.append("(ce.company_name ILIKE %s OR replace(ce.business_number, '-', '') ILIKE %s)")
        params.extend((f"%{partner}%", f"%{partner.replace('-', '')}%"))
    if reference:
        conditions.append("ce.evaluation_id ILIKE %s")
        params.append(f"%{reference}%")

    evaluation_number = str(args.get("evaluation_number", "")).strip()
    if evaluation_number:
        conditions.append("COALESCE(ce.evaluation_number, '') ILIKE %s")
        params.append(f"%{evaluation_number}%")

    contract_start_date = _valid_iso_date(args.get("contract_start_date"))
    if contract_start_date:
        conditions.append("ce.contract_start_date >= %s")
        params.append(contract_start_date)

    contract_end_date = _valid_iso_date(args.get("contract_end_date"))
    if contract_end_date:
        conditions.append("ce.contract_end_date <= %s")
        params.append(contract_end_date)

    evaluator = str(args.get("evaluator", "")).strip()
    if evaluator:
        conditions.append(
            "(COALESCE(ce.evaluator_name, '') ILIKE %s "
            "OR COALESCE(ce.evaluator_id, '') ILIKE %s)"
        )
        params.extend((f"%{evaluator}%", f"%{evaluator}%"))

    return " AND ".join(conditions), params


def _list_query(where_sql: str) -> str:
    return f"""
        SELECT
            ce.id,
            ce.evaluation_id,
            ce.edit_revision,
            ce.created_by,
            ce.evaluation_number,
            ce.contract_name,
            ce.company_name, ce.business_number,
            ce.contract_start_date,
            ce.contract_end_date,
            ce.evaluator_id,
            ce.evaluator_name,
            ce.status,
            ce.created_at,
            COALESCE(ce.modified_at, ce.created_at) AS modified_at,
            EXISTS (
                SELECT 1 FROM contract_evaluation_jobs j
                WHERE j.id = (SELECT MAX(last_job.id) FROM contract_evaluation_jobs last_job
                              WHERE last_job.evaluation_id = ce.evaluation_id)
                  AND j.input_revision <> ce.revision
            ) AS unevaluated_changes,
            COALESCE(att.attachment_count, 0) AS attachment_count
        FROM contract_evaluations ce
        LEFT JOIN (
            SELECT item_key, COUNT(*) AS attachment_count
            FROM attachments
            WHERE board_type = %s
              AND COALESCE(is_deleted, 0) = 0
            GROUP BY item_key
        ) att ON att.item_key = ce.evaluation_id
        WHERE {where_sql}
    """


def _serialize_rows(rows) -> list[dict[str, Any]]:
    items = []
    for row in rows:
        item = row_to_dict(row)
        status = str(item.get("status") or "draft")
        item["status"] = status
        item["status_label"] = STATUS_LABELS.get(status, status)
        items.append(item)
    return items


def _page_numbers(current_page: int, total_pages: int) -> list[int]:
    start = max(1, current_page - 2)
    end = min(total_pages, start + 4)
    start = max(1, end - 4)
    return list(range(start, end + 1))


def _attachment_status(job, document, included: bool, same_company: bool) -> str:
    if not job or not included or not same_company:
        return "미평가"
    if document and document["extraction_status"] in ("failed", "partial"):
        return "판독 실패" if document["extraction_status"] == "failed" else "확인 필요"
    if job["status"] in ("queued", "running"):
        if not document:
            return "평가 대기" if job["status"] == "queued" else "판독 대기"
        if document["extraction_status"] == "reading":
            return "판독 중"
        info = document["classification_result"] or {}
        return "판독본 재사용" if info.get("reused") else "판독 완료"
    if job["status"] == "failed":
        return "평가 중단"
    if not document and job["status"] in ("completed", "review_required"):
        return "판독 생략"
    return "평가 완료" if document and document["extraction_status"] == "completed" else "확인 필요"


_NO_EFFECT = re.compile(
    r"(?:점수|평가|판정|채점|등급|감점|배점)(?:결과|산정|여부|기준|결정|판정)?(?:에|에는|엔|과|와|의|상)?"
    r"(?:별다른|직접적인|아무런|아무|큰|실질적인|유의미한)?"
    r"(?:영향(?:이|은|을|도)?(?:없|미치지않|주지않|끼치지않|미치지못|미치지아니)|무관|관련없)"
    r"|(?:점수|평가|판정|채점|등급|배점)(?:에|에는)?(?:반영되지않|반영하지않|변동없)"
    r"|감점(?:사유|요인|대상)(?:에해당하지않|[이가]아[님니닙])")
_NOTE_SPLIT = re.compile(r"\.(?=\s|$)|[!?\n;]+|\s+·\s+")


def _score_text(value):
    """Suppress incidental model commentary on read, including retained older results."""
    if not isinstance(value, str):
        return value
    if "잠정" in value:
        value = re.sub(r"(?:일부 판독 실패\s*·\s*)?(?:확인된 자료 기준 |대상 여부 미확정, 대상 가정 )?"
                       r"잠정\s*점수(?=\s*·|\s*$)", "", value).strip(" ·")
    if not _NO_EFFECT.search("".join(value.split())):
        return value
    value = re.sub(r"[(（][^()（）\n]*[)）]",
                   lambda m: "" if _NO_EFFECT.search("".join(m[0].split())) else m[0], value)
    kept = []
    for part in _NOTE_SPLIT.split(value):
        part = part.strip()
        if not part:
            continue
        if _NO_EFFECT.search("".join(part.split())):
            # A remark can follow the finding in parentheses or after a comma.
            prefix = re.split(r",\s*|(?:\s+다만\s+)", part, maxsplit=1)[0].strip()
            if (prefix != part and not _NO_EFFECT.search("".join(prefix.split()))
                    and re.search(r"미확인|미제출|미충족|미흡|미실시|누락|부족|확인$|만료|미만|\d[%점]$", prefix)):
                kept.append(prefix)
            for pivot in re.finditer(r"(?:없|않|아니|무관)(?:으나|지만|고|하며|으며|하나|하지만|습니다만)[, ]*", part):
                if _NO_EFFECT.search("".join(part[:pivot.end()].split())):
                    suffix = part[pivot.end():].strip()
                    if suffix:
                        kept.append(suffix)
                    break
            continue
        kept.append(part)
    return " · ".join(kept)


def _display_result(row):
    item = dict(row)
    item["reason"] = _score_text(item.get("reason"))
    for key in ("satisfied_requirements", "missing_requirements"):
        values = item.get(key)
        if isinstance(values, list):
            item[key] = [s for s in map(_score_text, values) if s and
                         not (key == "missing_requirements" and isinstance(s, str) and s in (item["reason"] or ""))]
    if isinstance(item.get("evidence"), list):
        fields = {"condition", "evidence_summary", "summary", "status"}
        item["evidence"] = [
            {k: _score_text(v) if k in fields else v for k, v in ev.items()}
            if isinstance(ev, dict) else _score_text(ev) for ev in item["evidence"]]
    return item


def _load_contract_evaluation_detail(evaluation_id: str, job_id: int | None = None) -> dict[str, Any] | None:
    conn = get_db_connection()
    try:
        evaluation_row = conn.execute(
            """
            SELECT *
            FROM contract_evaluations
            WHERE evaluation_id = %s
              AND is_deleted = 0
            """,
            (evaluation_id,),
        ).fetchone()
        if not evaluation_row:
            return None

        attachment_rows = conn.execute(
            """
            SELECT id, file_name, mime_type, file_size, description, created_at
            FROM attachments
            WHERE board_type = %s
              AND item_key = %s
              AND COALESCE(is_deleted, 0) = 0
            ORDER BY id
            """,
            (ATTACHMENT_BOARD_TYPE, evaluation_id),
        ).fetchall()
        history = conn.execute(
            """SELECT id, attempt, status FROM contract_evaluation_jobs
               WHERE evaluation_id = %s ORDER BY attempt DESC""", (evaluation_id,),
        ).fetchall()
        if job_id is None and history:
            job_id = history[0]["id"]
        job_row = conn.execute(
            """SELECT j.id, j.attempt, j.input_revision, j.status, j.stage, j.execution_mode, j.progress_current,
                      j.progress_total, j.progress_message, j.error_message, o.status AS notification_status,
                      s.evaluation->>'company_name' AS company_name, s.evaluation->>'business_number' AS business_number,
                      s.settings->'retained' AS retained,
                      to_jsonb(j)->'api_metrics' AS api_metrics,
                      EXTRACT(EPOCH FROM clock_timestamp())::bigint AS sampled_now
               FROM contract_evaluation_jobs j LEFT JOIN contract_evaluation_notification_outbox o ON o.job_id=j.id
               LEFT JOIN contract_evaluation_run_settings s ON s.job_id=j.id
               WHERE j.id = %s AND j.evaluation_id = %s""",
            (job_id, evaluation_id),
        ).fetchone() if job_id is not None else None
        if job_id is not None and not job_row:
            return None

        document_rows = []
        item_rows = []
        input_rows = []
        previous_inputs = []
        if job_row:
            input_rows = conn.execute(
                """SELECT i.attachment_id AS id, i.file_name, a.file_size, i.description
                   FROM contract_evaluation_job_inputs i JOIN attachments a ON a.id = i.attachment_id
                   WHERE i.job_id = %s ORDER BY i.attachment_id""", (job_id,),
            ).fetchall()
            document_rows = conn.execute(
                """
                SELECT attachment_id, file_name, extraction_status, extracted_char_count, classification_status,
                       classification_result, error_message
                FROM contract_evaluation_documents
                WHERE job_id = %s
                ORDER BY attachment_id
                """,
                (job_row["id"],),
            ).fetchall()
            item_rows = conn.execute(
                """SELECT * FROM contract_evaluation_item_results WHERE job_id = %s ORDER BY item_id""",
                (job_id,),
            ).fetchall()
            source_jobs = sorted({v["job_id"] for v in (job_row["retained"] or {}).values()})
            if source_jobs:
                previous_inputs = conn.execute(
                    """WITH origins AS (SELECT id FROM contract_evaluation_jobs WHERE evaluation_id=%s
                          AND id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint))
                       SELECT job_id, attachment_id AS id, file_name FROM contract_evaluation_job_inputs
                       WHERE job_id IN (SELECT id FROM origins)
                       UNION SELECT job_id, attachment_id AS id, file_name FROM contract_evaluation_documents
                       WHERE job_id IN (SELECT id FROM origins)""", (evaluation_id, source_jobs),
                ).fetchall()
    finally:
        conn.close()

    evaluation = row_to_dict(evaluation_row)
    evaluation_status = str(evaluation.get("status") or "registered")
    evaluation["status_label"] = STATUS_LABELS.get(evaluation_status, evaluation_status)
    attachments = [row_to_dict(row) for row in attachment_rows]
    for attachment in attachments:
        attachment["download_url"] = url_for(
            "contract_evaluation.contract_evaluation_attachment_download",
            evaluation_id=evaluation_id,
            attachment_id=attachment["id"],
        )

    inputs = [row_to_dict(row) for row in input_rows]
    if not inputs and job_row and job_row.get("input_revision") is None:
        inputs = [dict(id=row["attachment_id"], file_name=row["file_name"]) for row in document_rows]
    for source in inputs:
        source["download_url"] = url_for(
            "contract_evaluation.contract_evaluation_attachment_download",
            evaluation_id=evaluation_id, attachment_id=source["id"], job_id=job_id,
        )

    job = row_to_dict(job_row) if job_row else None
    evidence_inputs = {job_id: inputs} if job_id is not None else {}
    for row in previous_inputs:
        source = row_to_dict(row)
        source["download_url"] = url_for("contract_evaluation.contract_evaluation_attachment_download",
                                         evaluation_id=evaluation_id, attachment_id=source["id"], job_id=source["job_id"])
        evidence_inputs.setdefault(source["job_id"], []).append(source)
    current_ids = {a["id"] for a in attachments}
    for sources in evidence_inputs.values():
        for source in sources:
            if source["id"] not in current_ids:
                source["download_url"] = None
    if job:
        job_status = str(job.get("stage") or job.get("status") or "queued")
        job["status_label"] = STATUS_LABELS.get(job_status, job_status)
        metrics = job.get("api_metrics")
        if isinstance(metrics, dict):
            metrics["age"] = max(0, job["sampled_now"] - metrics.get("sampled_at", 0))
        job.pop("sampled_now", None)
    included_ids = {row["id"] for row in inputs}
    documents_by_id = {row["attachment_id"]: row for row in document_rows}
    same_company = not job or not job["input_revision"] or job["business_number"] == evaluation["business_number"]
    for attachment in attachments:
        document = documents_by_id.get(attachment["id"])
        attachment["assessment_status"] = _attachment_status(job, document, attachment["id"] in included_ids, same_company)
        attachment["assessment_note"] = document["error_message"] if document and same_company else ""
        info = (document["classification_result"] or {}) if document and same_company else {}
        stats = info.get("montage")
        if stats:
            note = (f"모아보기 {stats['grid']} · {stats['batches']}묶음 {stats['pages']}쪽 중 "
                    f"원본 판독 대상 {stats['pages'] - stats['skipped']}쪽 · 생략 {stats['skipped']}쪽")
            if stats.get("fallback"):
                note += f" · 선별 실패로 원본 전환 {stats['fallback']}묶음"
            attachment["assessment_note"] = "\n".join(filter(None, (note, attachment["assessment_note"])))
        elif info.get("reused"):
            attachment["assessment_note"] = "기존 판독본 재사용"

    results = [_display_result(row_to_dict(row)) for row in item_rows]
    for item in results:
        if item["item_id"] == "EHS-09" and item["status"] == "scored":
            item["deductions"] = deduction_lines(item.get("satisfied_requirements"))
    return {
        "evaluation": evaluation,
        "attachments": attachments,
        "job": job,
        "jobs": [row_to_dict(row) for row in history],
        "inputs": inputs,
        "evidence_inputs": evidence_inputs,
        "documents": [row_to_dict(row) for row in document_rows],
        "item_results": results,
    }


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "as_tuple"):
        return float(value)
    return value


@contract_evaluation_bp.route("/contract-evaluation")
def contract_evaluation_page():
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "view")
    if guard:
        return guard

    page = _parse_positive_int(request.args.get("page"), 1)
    per_page = _parse_per_page(request.args.get("per_page"))
    where_sql, filter_params = _build_filters(request.args)

    conn = get_db_connection()
    try:
        count_row = conn.execute(
            f"SELECT COUNT(*) AS total_count FROM contract_evaluations ce WHERE {where_sql}",
            tuple(filter_params),
        ).fetchone()
        total_count = int(count_row["total_count"] if count_row else 0)
        total_pages = max(1, math.ceil(total_count / per_page))
        page = min(page, total_pages)
        offset = (page - 1) * per_page

        rows = conn.execute(
            _list_query(where_sql)
            + " ORDER BY ce.created_at DESC, ce.id DESC LIMIT %s OFFSET %s",
            tuple([ATTACHMENT_BOARD_TYPE, *filter_params, per_page, offset]),
        ).fetchall()
    finally:
        conn.close()

    evaluations = _serialize_rows(rows)
    record_menu_view(CONTRACT_EVALUATION_MENU_CODE)

    return render_template(
        "contract-evaluation.html",
        evaluations=evaluations,
        delete_all=_can_delete_others(),
        actor_id=_current_evaluator()["id"],
        total_count=total_count,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        page_numbers=_page_numbers(page, total_pages),
        can_write=get_user_permission_level(CONTRACT_EVALUATION_MENU_CODE, "write") > 0,
    )


@contract_evaluation_bp.route("/contract-evaluation/register")
@contract_evaluation_bp.route("/contract-evaluation/<evaluation_id>/edit")
def contract_evaluation_register_page(evaluation_id: str | None = None):
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "edit")
    if guard:
        return guard

    detail = _load_contract_evaluation_detail(evaluation_id) if evaluation_id else {}
    if detail is None:
        abort(404)
    return _render_evaluation_form(detail, can_edit=True)


def _render_evaluation_form(detail, can_edit):
    upload_settings = _load_upload_settings()
    evaluator = _current_evaluator()
    is_popup = request.args.get("popup") == "1"
    token = session.setdefault("contract_form_scope", uuid4().hex)
    draft_scope = hashlib.sha256((str(token) + "|" + evaluator["id"]).encode("utf-8")).hexdigest()
    grading_choices = []
    if can_edit and detail:
        manual = project_path(load_contract_ai_config(), "manual_path", "prompts/contract_evaluation/evaluation_manual.md")
        try:
            grading_choices = parse_active_manual_items(manual.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            logging.exception("계약평가 기준을 열 수 없습니다.")
    return render_template(
        "contract-evaluation-register.html",
        today_date=date.today().isoformat(),
        evaluator=evaluator,
        **({"evaluation": {}, "attachments": [], "job": None} | detail),
        can_edit=can_edit,
        grading_choices=grading_choices,
        grading_key=str(uuid4()),
        draft_scope=draft_scope,
        save_request_key=str(uuid4()),
        is_popup=is_popup,
        max_upload_size_mb=upload_settings["max_upload_size_mb"],
        allowed_extensions=upload_settings["allowed_extensions"],
    )


def _owns_evaluation(created_by):
    actor = _current_evaluator()["id"]
    return bool(actor and actor != "SYSTEM" and actor == created_by)


def _can_delete_others():
    from scoped_permission_check import check_delete_permission
    return (is_super_admin() or get_user_permission_level(CONTRACT_EVALUATION_MENU_CODE, "write") >= 4
            or check_delete_permission(session.get("user_id"), session.get("deptid"), CONTRACT_EVALUATION_MENU_CODE))


@contract_evaluation_bp.delete("/api/contract-evaluations")
def delete_contract_evaluations():
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "edit", response_type="json")
    if guard:
        return guard
    revisions = request.get_json(silent=True)
    if (not isinstance(revisions, dict) or not 1 <= len(revisions) <= 100
            or any(not key or type(value) is not int for key, value in revisions.items())):
        return jsonify(success=False, message="삭제할 게시글을 선택해 주세요."), 400
    ids = sorted(revisions)
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT evaluation_id, edit_revision, created_by FROM contract_evaluations
               WHERE evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)) ORDER BY evaluation_id FOR UPDATE""", (ids,),
        ).fetchall()
        if any(not _owns_evaluation(row["created_by"]) for row in rows) and not _can_delete_others():
            return jsonify(success=False, message="다른 등록자의 게시글을 삭제할 권한이 없습니다."), 403
        if {row["evaluation_id"]: row["edit_revision"] for row in rows} != revisions:
            return jsonify(success=False, message="목록이 변경됐습니다. 새로고침 후 다시 확인해 주세요."), 409
        # Progress writes take the job lock before the post lock. Never wait in reverse order.
        try:
            active = conn.execute(
                """SELECT id FROM contract_evaluation_jobs
                   WHERE evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb))
                   AND status IN ('queued','running') ORDER BY id FOR UPDATE NOWAIT""", (ids,),
            ).fetchall()
        except Exception as exc:
            if (getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)) != "55P03":
                raise
            conn.rollback()
            return jsonify(success=False, message="평가 상태를 저장 중입니다. 잠시 후 다시 삭제해 주세요."), 409
        if active:
            if request.args.get("stop_grading") != "1":
                return jsonify(success=False, message="평가 중지와 삭제를 확인하려면 목록을 새로고침해 주세요."), 409
            job_ids = [job["id"] for job in active]
            conn.execute("""UPDATE contract_evaluation_jobs
                            SET status='cancelled', stage='cancelled', worker_id=NULL,
                                progress_message='게시글 삭제로 평가를 중지했습니다.',
                                updated_at=CURRENT_TIMESTAMP, finished_at=CURRENT_TIMESTAMP
                            WHERE id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)""", (job_ids,))
            conn.execute("""UPDATE contract_evaluation_item_results SET status='cancelled'
                            WHERE status='grading' AND job_id IN
                            (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)""", (job_ids,))
        conn.execute("""UPDATE contract_evaluations SET is_deleted=1, status='cleanup_pending',
                        updated_at=CURRENT_TIMESTAMP WHERE evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)) AND is_deleted=0""", (ids,))
        conn.execute("""UPDATE attachments SET is_deleted=1
                        WHERE board_type=%s AND item_key IN (SELECT jsonb_array_elements_text(%s::jsonb))""", (ATTACHMENT_BOARD_TYPE, ids))
        conn.execute("""UPDATE contract_evaluation_notification_outbox SET status='cancelled'
                        WHERE status IN ('pending','sending') AND job_id IN
                        (SELECT id FROM contract_evaluation_jobs WHERE evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)))""", (ids,))
    try:
        pending = cleanup_deleted_evaluations(_load_upload_settings(), ids)
    except Exception:
        logging.exception("계약평가 삭제 후 파일 정리 실패")
        pending = len(ids)
    message = (f"게시글을 삭제했습니다. 작업 종료 또는 잠금 해제 후 {pending}건의 파일을 자동 정리합니다."
               if pending else "게시글과 첨부파일을 삭제했습니다.")
    return jsonify(success=True, pending=pending, message=message), 202 if pending else 200


def _grading_snapshot(evaluation_id, can_edit):
    """Fetch progress with a change token, without fetching evidence or filenames.

    Sample BEFORE loading a full panel. A concurrent update can cause one extra
    reload, but cannot leave an old panel marked as current.
    """
    with get_db_connection() as conn:
        row = conn.execute("""
            SELECT j.id, j.status, j.stage, j.progress_message, j.progress_current, j.progress_total,
                   to_jsonb(j)->'api_metrics' AS api_metrics,
                   EXTRACT(EPOCH FROM clock_timestamp())::bigint AS sampled_now,
                   jsonb_build_array(e.revision, j.id, j.status, j.stage, j.attempt, j.execution_mode,
                     (SELECT array_agg(ROW(r.item_id,r.xmin::text,r.ctid::text) ORDER BY r.item_id)
                        FROM contract_evaluation_item_results r WHERE r.job_id=j.id),
                     (SELECT array_agg(ROW(d.attachment_id,d.xmin::text,d.ctid::text) ORDER BY d.attachment_id)
                        FROM contract_evaluation_documents d WHERE d.job_id=j.id),
                     (SELECT array_agg(ROW(a.id,a.xmin::text,a.ctid::text) ORDER BY a.id)
                        FROM attachments a WHERE a.board_type=%s AND a.item_key=e.evaluation_id
                        AND COALESCE(a.is_deleted,0)=0))::text AS marker
              FROM contract_evaluations e JOIN contract_evaluation_jobs j ON j.evaluation_id=e.evaluation_id
             WHERE e.evaluation_id=%s AND e.is_deleted=0
             ORDER BY j.attempt DESC LIMIT 1
        """, (ATTACHMENT_BOARD_TYPE, evaluation_id)).fetchone()
    if not row or row["status"] not in ("running", "queued"):
        return None, None
    job = row_to_dict(row)
    marker = job.pop("marker") + str(can_edit)
    metrics = job.get("api_metrics")
    if isinstance(metrics, dict):
        metrics["age"] = max(0, job["sampled_now"] - metrics.get("sampled_at", 0))
    return hashlib.sha256(marker.encode("utf-8")).hexdigest(), job


@contract_evaluation_bp.route("/contract-evaluation/<evaluation_id>")
def contract_evaluation_detail_page(evaluation_id: str):
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "view")
    if guard:
        return guard

    panel_request = request.args.get("panel") == "grading"
    can_edit = get_user_permission_level(CONTRACT_EVALUATION_MENU_CODE, "write") > 0
    revision = None
    if panel_request and request.headers.get("X-Grading-Version"):
        revision, activity = _grading_snapshot(evaluation_id, can_edit)
        if activity and revision == request.headers["X-Grading-Version"]:
            fragment = current_app.jinja_env.get_template("includes/contract_evaluation_activity.html")
            return jsonify(version=revision, activity=fragment.render(job=activity, active=True))

    detail = _load_contract_evaluation_detail(evaluation_id)
    if not detail:
        abort(404)
    if panel_request:
        # The fragment has no navigation. Keep Flask's Jinja environment (including
        # autoescape and url_for) without running whole-page menu processors.
        panel = current_app.jinja_env.get_template("includes/contract_evaluation_results.html")
        return jsonify(html=panel.render(**detail, can_edit=can_edit),
                       version=revision, grading_key=str(uuid4()),
                       files=[{"id": a["id"], "status": a["assessment_status"], "note": a["assessment_note"]}
                              for a in detail["attachments"]])
    return _render_evaluation_form(detail, can_edit=can_edit)


@contract_evaluation_bp.route(
    "/api/contract-evaluations/<evaluation_id>/ai-jobs",
    methods=["POST"],
)
def contract_evaluation_ai_job_create(evaluation_id: str):
    guard = enforce_permission(
        CONTRACT_EVALUATION_MENU_CODE,
        "edit",
        response_type="json",
    )
    if guard:
        return guard

    evaluator = _current_evaluator()
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify(success=False, message="잘못된 평가 요청입니다."), 400
    if "item_ids" in payload and payload["item_ids"] is None:
        return jsonify(success=False, message="평가할 항목을 선택해 주세요."), 400
    try:
        request_key = str(UUID(str(payload["request_key"]))) if payload.get("request_key") else None
        expected_revision = int(payload["expected_revision"]) if "expected_revision" in payload else None
        job, created = queue_contract_evaluation_job(
            evaluation_id=evaluation_id,
            requested_by=evaluator["id"],
            request_key=request_key,
            expected_revision=expected_revision,
            item_ids=payload.get("item_ids"),
        )
    except JobRevisionConflict as exc:
        return jsonify(success=False, message=str(exc)), 409
    except LookupError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception:
        logging.exception("계약평가 AI 작업 등록 실패: %s", evaluation_id)
        return jsonify({
            "success": False,
            "message": "AI 평가 작업 등록 중 오류가 발생했습니다.",
        }), 500

    return jsonify({
        "success": True,
        "created": created,
        "message": (
            "AI 평가 작업을 등록했습니다."
            if created
            else "이미 처리 중인 AI 평가 작업이 있습니다."
        ),
        "job": {key: _json_safe(job.get(key)) for key in ("id", "attempt", "status", "stage", "execution_mode")},
    }), 202 if created else 200


@contract_evaluation_bp.route(
    "/api/contract-evaluations/<evaluation_id>/ai-status"
)
def contract_evaluation_ai_status(evaluation_id: str):
    guard = enforce_permission(
        CONTRACT_EVALUATION_MENU_CODE,
        "view",
        response_type="json",
    )
    if guard:
        return guard

    requested_job = request.args.get("job_id")
    job_id = request.args.get("job_id", type=int)
    if requested_job is not None and job_id is None:
        return jsonify(success=False, message="회차를 찾을 수 없습니다."), 404
    if request.args.get("progress_only") == "1" and job_id is not None:
        conn = get_db_connection()
        try:
            row = conn.execute(
                """SELECT j.status,j.stage,j.progress_current,j.progress_total,j.progress_message
                   FROM contract_evaluation_jobs j JOIN contract_evaluations ce ON ce.evaluation_id=j.evaluation_id
                   WHERE ce.evaluation_id=%s AND ce.is_deleted=0 AND j.id=%s""", (evaluation_id, job_id),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return jsonify(success=False,message="회차를 찾을 수 없습니다."), 404
        job = row_to_dict(row)
        job["status_label"] = STATUS_LABELS.get(job["stage"], job["stage"])
        return jsonify(success=True,job=job)
    detail = _load_contract_evaluation_detail(evaluation_id, request.args.get("job_id", type=int))
    if not detail:
        return jsonify({"success": False, "message": "계약평가 정보를 찾을 수 없습니다."}), 404
    return jsonify({
        "success": True,
        **_json_safe(detail),
    })


@contract_evaluation_bp.route(
    "/api/contract-evaluations/<evaluation_id>/attachments/<int:attachment_id>/download"
)
def contract_evaluation_attachment_download(evaluation_id: str, attachment_id: int):
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "view")
    if guard:
        return guard

    conn = get_db_connection()
    try:
        job_id = request.args.get("job_id", type=int)
        if "job_id" in request.args and job_id is None:
            abort(404)
        attachment = conn.execute(
            """
            SELECT a.file_name, a.file_path, a.mime_type, a.file_sha256
            FROM attachments a JOIN contract_evaluations ce ON ce.evaluation_id = a.item_key
            WHERE a.id = %s AND a.board_type = %s AND a.item_key = %s AND ce.is_deleted = 0
            AND COALESCE(a.is_deleted, 0) = 0 AND (%s::bigint IS NULL
              OR EXISTS (SELECT 1 FROM contract_evaluation_jobs j
                         WHERE j.id = %s AND j.evaluation_id = a.item_key AND (
                           EXISTS (SELECT 1 FROM contract_evaluation_job_inputs i
                                   WHERE i.job_id = j.id AND i.attachment_id = a.id)
                           OR (j.input_revision IS NULL AND EXISTS (
                                SELECT 1 FROM contract_evaluation_documents d
                                WHERE d.job_id = j.id AND d.attachment_id = a.id)))))
            """, (attachment_id, ATTACHMENT_BOARD_TYPE, evaluation_id, job_id, job_id),
        ).fetchone()
    finally:
        conn.close()
    if not attachment:
        abort(404)

    file_path = Path(str(attachment["file_path"] or ""))
    if not file_path.is_absolute():
        file_path = PROJECT_ROOT / file_path
    if not file_path.is_file():
        abort(404)
    inline_type = mimetypes.guess_type(attachment["file_name"])[0]
    inline = (job_id is not None and attachment["file_sha256"] and inline_type == attachment["mime_type"]
              and inline_type in {"application/pdf", "image/jpeg", "image/png"})
    response = send_file(
        file_path, as_attachment=not inline, download_name=attachment["file_name"],
        mimetype=inline_type if inline else "application/octet-stream",
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@contract_evaluation_bp.get("/api/contract-evaluations/<evaluation_id>/jobs/<int:job_id>/attachments/<int:attachment_id>/units/<unit_key>")
def contract_evaluation_unit(evaluation_id: str, job_id: int, attachment_id: int, unit_key: str):
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "view")
    if guard:
        return guard
    conn = get_db_connection()
    try:
        row = conn.execute(
            """SELECT d.extracted_text_path, d.file_name, j.attempt
               FROM contract_evaluation_documents d JOIN contract_evaluation_jobs j ON j.id = d.job_id
               JOIN contract_evaluations e ON e.evaluation_id = j.evaluation_id
               JOIN contract_evaluation_job_inputs i ON i.job_id = j.id AND i.attachment_id = d.attachment_id
               JOIN attachments a ON a.id = i.attachment_id AND COALESCE(a.is_deleted,0)=0
               WHERE e.is_deleted = 0 AND e.evaluation_id = %s AND j.id = %s AND d.attachment_id = %s""",
            (evaluation_id, job_id, attachment_id),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row["extracted_text_path"]:
        abort(404)
    manifest = Path(row["extracted_text_path"])
    if not manifest.is_file():
        abort(404)
    with manifest.open(encoding="utf-8") as stream:
        for line in stream:
            unit = json.loads(line)
            if str(unit.get("unit_key")) != unit_key:
                continue
            if unit.get("preview"):
                root = (manifest.parent / "previews").resolve()
                image = (root / unit["preview"]).resolve()
                if image.is_relative_to(root) and image.suffix.lower() == ".png" and image.is_file():
                    return send_file(image, mimetype="image/png")
            return render_template(
                "contract-evaluation-source.html", source=row, unit=unit, evaluation_id=evaluation_id,
                original_url=url_for("contract_evaluation.contract_evaluation_attachment_download",
                                     evaluation_id=evaluation_id, attachment_id=attachment_id, job_id=job_id),
            )
    abort(404)


def _attachment_digest(info):
    """Compare colliding uploads only. Never reuse this digest for evaluation."""
    if "_digest" not in info:
        digest = hashlib.sha256()
        try:
            if "file" in info:
                stream = info["file"]
                stream.seek(0)
            else:
                stream = (PROJECT_ROOT / info["file_path"]).open("rb")
            try:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            finally:
                if "file" in info:
                    stream.seek(0)
                else:
                    stream.close()
            info["_digest"] = digest.digest()
        except (OSError, ValueError):
            # A locked VM file is not proof of a duplicate. Keep both.
            info["_digest"] = None
    return info["_digest"]


def _plan_attachments(existing, additions):
    """Reserve display names in selection order, independent of upload completion."""
    used = {row["file_name"].casefold() for row in existing}
    by_name_size = {}

    def remember(info, source_name):
        used.add(info["file_name"].casefold())
        key = (source_name.casefold(), info["file_size"])
        by_name_size.setdefault(key, []).append(info)

    for row in existing:
        info = dict(row)
        remember(info, info["file_name"])
        # A previous save may already have numbered a second copy of this name.
        base = re.sub(r" \([1-9][0-9]*\)(?=\.[^.]+$)", "", info["file_name"])
        if base != info["file_name"] and base.casefold() in used:
            remember(info, base)

    accepted, skipped = [], []
    renamed = 0
    for info in additions:
        name = info["file_name"]
        matches = by_name_size.get((name.casefold(), info["file_size"]))
        if matches:
            digest = _attachment_digest(info)
            if digest and any(_attachment_digest(prior) == digest for prior in matches):
                skipped.append(info)
                continue
        if name.casefold() in used:
            stem, ext = name.rsplit(".", 1)
            stem = re.sub(r" \([1-9][0-9]*\)$", "", stem)
            number = 1
            while f"{stem} ({number}).{ext}".casefold() in used:
                number += 1
            info["file_name"] = f"{stem} ({number}).{ext}"
            renamed += 1
        remember(info, name)
        if info["file_name"] != name:
            remember(info, info["file_name"])
        accepted.append(info)
    return accepted, skipped, renamed


def _store_upload(file_info, settings, group, paths: list[Path], *, reserve=None):
    vm_folder = settings.get("vm_folder")
    directory = vm_folder or settings["upload_root"] / ATTACHMENT_BOARD_TYPE / group
    directory.mkdir(parents=True, exist_ok=True)
    extension = file_info["extension"]
    name = uuid4().hex
    if vm_folder:
        stem = Path(file_info["safe_filename"]).stem.encode("utf-8")[:180].decode("utf-8", errors="ignore")
        name += "_" + stem
    path = directory / f"{name}.{extension}"
    info = {
        "file_name": file_info["safe_filename"], "file_path": _attachment_storage_path(path),
        "mime_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
    }
    with path.open("xb") as target:
        paths.append(path)
        if reserve:
            reserve(info)
        file_info["file"].save(target, buffer_size=1024 * 1024)
    return dict(info, file_size=path.stat().st_size)


@contract_evaluation_bp.post("/api/contract-evaluations/uploads")
def contract_evaluation_stage_upload():
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "edit", response_type="json")
    if guard:
        return guard
    settings = _load_upload_settings()
    actor = _current_evaluator()["id"]
    file = request.files.get("file")
    files, errors = _validate_contract_evaluation_files([file], settings) if file else ([], [])
    if not files or errors:
        return jsonify(success=False, message=(errors or ["첨부할 파일을 선택해 주세요."])[0]), 400
    paths = []
    committing = False
    try:
        conn = get_db_connection()
    except Exception:
        return _upload_server_error("업로드 정보를 저장할 데이터베이스에 연결하지 못했습니다.", 503)
    try:
        # The cleanup worker expires abandoned uploads independently.
        upload_id = str(uuid4())
        def reserve(info):
            conn.execute(
                """INSERT INTO contract_evaluation_pending_uploads
                   (id, owner_id, file_name, file_path, mime_type, file_size)
                   VALUES (%s,%s,%s,%s,%s,0)""",
                (upload_id, actor, info["file_name"], info["file_path"], info["mime_type"]),
            )
            conn.commit()
        try:
            info = _store_upload(files[0], settings, "objects", paths, reserve=reserve)
        except OSError as exc:
            _cleanup_saved_files(paths, None)
            if isinstance(exc, PermissionError):
                return _upload_server_error("첨부 저장 폴더에 쓰기 권한이 없습니다. 포털 실행 계정의 폴더 권한을 확인해 주세요.")
            return _upload_server_error("첨부파일을 디스크에 저장하지 못했습니다. 저장 경로와 남은 공간을 확인해 주세요.")
        conn.execute(
            "UPDATE contract_evaluation_pending_uploads SET file_size=%s WHERE id=%s",
            (info["file_size"], upload_id),
        )
        committing = True
        conn.commit()
    except Exception as exc:
        if not committing:
            _cleanup_saved_files(paths, None)
        sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if sqlstate in ("42P01", "42703"):
            return _upload_server_error("임시 업로드 테이블 또는 열을 찾지 못했습니다. DB 스키마와 012번 마이그레이션 적용 여부를 확인해 주세요.")
        if sqlstate == "42501":
            return _upload_server_error("DB 계정에 임시 업로드 정보를 처리할 권한이 없습니다.")
        return _upload_server_error("임시 업로드 정보를 처리하지 못했습니다. 서버 로그에서 오류 번호를 확인해 주세요.")
    finally:
        conn.close()
    return jsonify(success=True, upload_id=upload_id), 201


@contract_evaluation_bp.post("/api/contract-evaluations/uploads/discard")
def contract_evaluation_discard_uploads():
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "edit", response_type="json")
    if guard:
        return guard
    try:
        ids = [str(UUID(value)) for value in request.form.getlist("upload_ids")]
    except ValueError:
        return jsonify(success=False, message="첨부 목록을 확인해 주세요."), 400
    with get_db_connection() as conn:
        cleanup_pending_uploads(conn, ids=ids, owner=_current_evaluator()["id"])
    return jsonify(success=True)


@contract_evaluation_bp.post("/api/contract-evaluations")
@contract_evaluation_bp.post("/api/contract-evaluations/<evaluation_id>/edit")
def contract_evaluation_create(evaluation_id: str | None = None):
    guard = enforce_permission(CONTRACT_EVALUATION_MENU_CODE, "edit", response_type="json")
    if guard:
        return guard
    title = str(request.form.get("title") or request.form.get("contract_name") or "").strip()
    description = str(request.form.get("description") or "").strip()
    if not title or len(title) > 1000 or len(description) > 10000:
        return jsonify(success=False, message="제목(1~1000자)과 상세설명(최대 10000자)을 확인해 주세요."), 400
    settings = _load_upload_settings()
    direct, errors = _validate_contract_evaluation_files(request.files.getlist("files"), settings)
    if errors:
        return jsonify(success=False, message=errors[0], errors=errors), 400
    try:
        pending_ids = [str(UUID(value)) for value in request.form.getlist("upload_ids")]
        removed_ids = {int(value) for value in request.form.getlist("remove_attachment_ids")}
        revision = int(request.form["edit_revision"]) if evaluation_id else None
        key = str(UUID(request.form["request_key"])) if request.form.get("request_key") else None
        dates = [date.fromisoformat(v) if v else None for v in (
            request.form.get("contract_start_date"), request.form.get("contract_end_date"))]
        if dates[0] and dates[1] and dates[0] > dates[1]:
            raise ValueError()
        number = (request.form.get("evaluation_number") or "").strip()
        if len(number) > 100:
            raise ValueError()
        descriptions = json.loads(request.form.get("file_descriptions", "[]"))
        if not isinstance(descriptions, list):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        return jsonify(success=False, message="첨부 목록 또는 입력값이 유효하지 않습니다."), 400

    actor = _current_evaluator()
    conn = get_db_connection()
    paths = []
    editing = evaluation_id is not None
    committing = False
    job_id = None
    existing = []
    try:
        if editing:
            current = conn.execute(
                """SELECT edit_revision, company_name, business_number FROM contract_evaluations
                   WHERE evaluation_id = %s AND is_deleted = 0 FOR UPDATE""", (evaluation_id,),
            ).fetchone()
            if not current:
                return jsonify(success=False, message="평가를 찾을 수 없습니다."), 404
            seen = key and conn.execute(
                """SELECT r.job_id FROM contract_evaluation_edit_requests e
                   LEFT JOIN contract_evaluation_run_requests r ON r.evaluation_id=e.evaluation_id
                     AND r.request_key=e.request_key::text
                   WHERE e.evaluation_id=%s AND e.owner_id=%s AND e.request_key=%s""",
                (evaluation_id, actor["id"], key),
            ).fetchone()
            if seen:
                return _saved_response(evaluation_id, 200, seen["job_id"])
            if revision != current["edit_revision"]:
                return jsonify(success=False, message="다른 변경이 저장되었습니다. 화면을 새로 열어 확인해 주세요."), 409
            rows = conn.execute(
                """SELECT id, file_name, file_path, file_size FROM attachments
                   WHERE item_key = %s AND board_type = %s AND is_deleted = 0 ORDER BY id""",
                (evaluation_id, ATTACHMENT_BOARD_TYPE),
            ).fetchall()
            if not removed_ids.issubset({r["id"] for r in rows}):
                return jsonify(success=False, message="첨부 목록이 변경되었습니다. 새로고침해 주세요."), 409
            existing = [r for r in rows if r["id"] not in removed_ids]
        else:
            if key:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (actor["id"] + key,))
                seen = conn.execute(
                    """SELECT ce.evaluation_id, ce.is_deleted, r.job_id FROM contract_evaluations ce
                       LEFT JOIN contract_evaluation_run_requests r
                         ON r.evaluation_id = ce.evaluation_id AND r.request_key = %s
                       WHERE ce.created_by = %s AND ce.client_request_key = %s""",
                    (key, actor["id"], key),
                ).fetchone()
                if seen:
                    if seen["is_deleted"]:
                        return jsonify(success=False, message="이미 삭제된 게시글입니다."), 409
                    return _saved_response(seen["evaluation_id"], 200, seen["job_id"])
        prior_number = (current["business_number"] or None) if editing else None
        business_number = request.form.get("business_number", prior_number or "").strip() or None
        if editing and business_number == prior_number and current["company_name"]:
            company_name = current["company_name"]
        elif not business_number:
            company_name = None
        else:
            partner = conn.execute(
                """SELECT company_name FROM partners_cache WHERE business_number = %s
                   AND (is_deleted = 0 OR is_deleted IS NULL)""", (business_number,),
            ).fetchone()
            if not partner or not partner["company_name"]:
                return jsonify(success=False, message="협력사 기준정보에서 업체를 다시 선택해 주세요."), 400
            company_name = partner["company_name"]
        if not existing and not pending_ids and not direct:
            return jsonify(success=False, message="평가할 첨부파일을 1개 이상 추가해 주세요."), 400
        additions = []
        positions = {}
        for i, upload_id in enumerate(pending_ids):
            positions.setdefault(upload_id, i)
        staged = {}
        if positions:
            # Lock in a consistent order and restore the user's order for names/descriptions.
            staged = conn.execute(
                """SELECT id, file_name, file_path, mime_type, file_size
                   FROM contract_evaluation_pending_uploads
                   WHERE id IN (SELECT jsonb_array_elements_text(%s::jsonb)::uuid)
                     AND owner_id = %s AND file_size > 0
                     AND created_at >= CURRENT_TIMESTAMP - INTERVAL '48 hours'
                   ORDER BY id FOR UPDATE""", (list(positions), actor["id"]),
            ).fetchall()
            staged = {str(row["id"]): row for row in staged}
        for upload_id, i in positions.items():
            pending = staged.get(upload_id)
            if not pending or not (PROJECT_ROOT / pending["file_path"]).is_file():
                return jsonify(success=False, missing_upload_id=upload_id,
                               message="임시 업로드가 만료되었습니다. 표시된 파일을 다시 선택해 주세요."), 409
            if settings.get("vm_folder") and (PROJECT_ROOT / pending["file_path"]).resolve().parent != settings["vm_folder"]:
                return jsonify(success=False, missing_upload_id=upload_id,
                               message=f"{pending['file_name']}: 첨부 저장 폴더가 변경되었습니다. 새 경로에 업로드하려면 파일을 다시 선택해 주세요."), 409
            additions.append(dict(pending, upload_id=upload_id, position=i))
        for i, info in enumerate(direct, start=len(pending_ids)):
            additions.append(dict(info, file_name=info["safe_filename"], position=i))
        incoming, skipped, renamed = _plan_attachments(existing, additions)
        accepted_ids = [info["upload_id"] for info in incoming if "upload_id" in info]
        if accepted_ids:
            conn.execute(
                """DELETE FROM contract_evaluation_pending_uploads
                   WHERE id IN (SELECT jsonb_array_elements_text(%s::jsonb)::uuid) AND owner_id = %s""",
                (accepted_ids, actor["id"]),
            )
        if editing:
            conn.execute(
                """UPDATE contract_evaluations SET contract_name = %s, description = %s, company_name = %s, business_number = %s,
                   modified_at = CURRENT_TIMESTAMP, edit_revision = edit_revision + 1, revision = revision + %s
                   WHERE evaluation_id = %s""",
                (title, description, company_name, business_number,
                 int(bool(removed_ids or incoming or business_number != prior_number)), evaluation_id),
            )
            if key:
                conn.execute(
                    "INSERT INTO contract_evaluation_edit_requests(evaluation_id,owner_id,request_key) VALUES (%s,%s,%s)",
                    (evaluation_id, actor["id"], key),
                )
            for old_id in removed_ids:
                # Persist the cleanup request with the edit; only unlink after commit.
                conn.execute("UPDATE attachments SET is_deleted = 2 WHERE id = %s", (old_id,))
        else:
            record_id, evaluation_id = _next_evaluation_identity(conn)
            conn.execute(
                """INSERT INTO contract_evaluations
                   (id, evaluation_id, evaluation_number, contract_name, contract_start_date, contract_end_date,
                    evaluator_id, evaluator_name, evaluator_dept_id, evaluator_dept_name, status, created_by,
                    description, modified_at, client_request_key, company_name, business_number)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'registered',%s,%s,CURRENT_TIMESTAMP,%s,%s,%s)""",
                (record_id, evaluation_id, number or None, title, *dates, actor["id"], actor["name"],
                 actor["dept_id"], actor["dept_name"], actor["id"], description, key, company_name, business_number),
            )
        for info in incoming:
            i = info["position"]
            if "file" in info:
                info["safe_filename"] = info["file_name"]
                info = _store_upload(info, settings, evaluation_id, paths)
            annotation = str(descriptions[i] or "")[:1000] if i < len(descriptions) else ""
            conn.execute(
                """INSERT INTO attachments (board_type,item_key,file_name,file_path,mime_type,file_size,description,uploaded_by,file_sha256)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (ATTACHMENT_BOARD_TYPE, evaluation_id, info["file_name"], info["file_path"], info["mime_type"],
                 info["file_size"], annotation, actor["id"], None),
            )
        if not editing or request.form.get("regrade") == "1":
            try:
                job, _ = queue_contract_evaluation_job(evaluation_id, actor["id"], key, connection=conn)
            except ValueError as exc:
                _cleanup_saved_files(paths, None)
                status = 409 if isinstance(exc, JobRevisionConflict) else 503
                return jsonify(success=False, message=f"평가를 접수할 수 없습니다. {exc}"), status
            job_id = job["id"]
        committing = True
        conn.commit()
    except Exception:
        if not committing:
            _cleanup_saved_files(paths, None)
        logging.exception("계약평가 저장 실패")
        return jsonify(success=False, message="계약평가 저장 중 오류가 발생했습니다."), 500
    finally:
        conn.close()
    if editing and removed_ids:
        cleanup_removed_attachments(settings, evaluation_id)
    discarded_ids = [info["upload_id"] for info in skipped if "upload_id" in info]
    if discarded_ids:
        # A failed registration must leave its staged files available for retry.
        try:
            with get_db_connection() as cleanup_conn:
                cleanup_pending_uploads(cleanup_conn, ids=discarded_ids, owner=actor["id"])
        except Exception:
            logging.exception("계약평가 중복 임시 첨부 정리 실패, 만료 시 재시도")
    duplicates = len(skipped) + len(pending_ids) - len(positions)
    return _saved_response(evaluation_id, 200 if editing else 201, job_id,
                           duplicates=duplicates, renamed=renamed)


def _saved_response(evaluation_id: str, status_code: int, job_id: int | None = None, *,
                    duplicates: int = 0, renamed: int = 0):
    return jsonify(success=True, evaluation_id=evaluation_id, job_id=job_id,
                   duplicate_count=duplicates, renamed_count=renamed,
                   message="등록하고 AI 평가를 접수했습니다." if job_id else "저장되었습니다.",
                   redirect_url=url_for("contract_evaluation.contract_evaluation_detail_page",
                                        evaluation_id=evaluation_id)), status_code


@contract_evaluation_bp.route("/api/contract-evaluations/export")
def contract_evaluation_export():
    guard = enforce_permission(
        CONTRACT_EVALUATION_MENU_CODE,
        "view",
        response_type="json",
    )
    if guard:
        return guard

    where_sql, filter_params = _build_filters(request.args)
    conn = get_db_connection()
    try:
        rows = conn.execute(
            _list_query(where_sql) + " ORDER BY ce.created_at DESC, ce.id DESC",
            tuple([ATTACHMENT_BOARD_TYPE, *filter_params]),
        ).fetchall()
    finally:
        conn.close()

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "계약평가"

    headers = [
        "기준번호",
        "등록일",
        "기존 평가번호",
        "제목",
        "업체명",
        "사업자번호",
        "기존 계약시작일",
        "기존 계약종료일",
        "등록자",
        "수정일",
        "첨부파일 수",
        "AI 평가 상태",
    ]
    worksheet.append(headers)

    header_fill = PatternFill("solid", fgColor="DCE6F1")
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for item in _serialize_rows(rows):
        created_at = item.get("created_at")
        if isinstance(created_at, datetime):
            created_at = created_at.date()
        worksheet.append(
            [
                item.get("evaluation_id"),
                created_at,
                item.get("evaluation_number"),
                item.get("contract_name"),
                item.get("company_name"),
                item.get("business_number"),
                item.get("contract_start_date"),
                item.get("contract_end_date"),
                item.get("evaluator_name") or item.get("evaluator_id"),
                item.get("modified_at"),
                int(item.get("attachment_count") or 0),
                item.get("status_label"),
            ]
        )

    widths = [20, 14, 22, 42, 28, 18, 15, 15, 16, 20, 14, 18]
    for index, width in enumerate(widths, 1):
        worksheet.column_dimensions[chr(64 + index)].width = width

    for row in worksheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="center")

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    filename = f"계약평가_목록_{datetime.now().strftime('%Y%m%d')}.xlsx"
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
