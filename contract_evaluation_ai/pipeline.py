from __future__ import annotations

import logging
from pathlib import Path
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from threading import Lock
from typing import Any

from .api_capacity import llm_parallelism
from .assessment_documents import prepare_document
from .applicability import ITEM_ROWS, RISK_SUBCONTRACT, item_scope, read_declaration
from .clients import create_llm_client, create_text_extractor
from .evidence import evaluate_item
from .manual import parse_active_manual_items
from .routing import filename_candidates, index_document, item_records, routing_summary
from .run_store import (
    finish_run, image_call_reserver, job_write_connection, load_run_inputs,
    RunOwnershipLost, runtime_settings,
)
from .settings import load_contract_ai_config, positive_int


def _completed_tasks(values, workers, process):
    """Limit outstanding work and copy the worker claim separately for each thread."""
    if workers == 1:
        for index, value in enumerate(values):
            yield index, process(value)
        return
    remaining = iter(enumerate(values))
    pending = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            while len(pending) < workers:
                entry = next(remaining, None)
                if entry is None:
                    break
                index, value = entry
                pending[pool.submit(copy_context().run, process, value)] = index
            if not pending:
                return
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for task in done:
                yield pending.pop(task), task.result()


def run_contract_evaluation_job(job_id: int, evaluation_id: str) -> str:
    config = load_contract_ai_config()
    evaluation, attachments, settings = load_run_inputs(job_id, evaluation_id)
    metadata = {key: evaluation.get(key) for key in ("company_name", "business_number", "assessment_date")}
    if runtime_settings(config) != settings["runtime"]:
        raise ValueError("접수 후 판독 설정이 변경되었습니다. 현재 설정으로 새 회차를 실행하세요.")
    items = parse_active_manual_items(settings["manual_text"])
    if not items or len({item["item_id"] for item in items}) != len(items):
        raise ValueError("평가 기준에 고유한 활성 항목이 필요합니다.")
    if "selected_ids" in settings:
        items = [item for item in items if item["item_id"] in settings["selected_ids"]]
    extractor = create_text_extractor(config)
    extractor.reserve_run_call = image_call_reserver(job_id)
    client = create_llm_client(config)
    concurrency = llm_parallelism(config)
    file_workers = min(concurrency, 8, positive_int(config, "CONTRACT_TEXT_EXTRACTOR", "file_parallelism", 8))
    progress_lock = Lock()
    completed = 0
    total = len(attachments)
    limit = positive_int(config, "CONTRACT_LLM", "max_input_bytes", 16000)
    _update_progress(job_id, evaluation_id, "classifying", 0, total, "파일명으로 체크시트 후보 항목을 찾고 있습니다.")
    hints = filename_candidates(client, attachments, settings.get("routing_prompt"), limit)
    def process_file(attachment):
        def report(stage, detail):
            with progress_lock:
                _update_progress(job_id, evaluation_id, stage, completed, total,
                                 f"처리 완료 {completed}/{total} · {attachment['file_name']} · {detail}")

        def progress(units):
            report("extracting", f"{units}개 영역 판독")
        progress(0)
        try:
            doc = prepare_document(extractor, attachment, evaluation_id,
                                   settings["runtime"]["CONTRACT_TEXT_EXTRACTOR"], progress)
            mime = doc.get("mime_type") or attachment.get("mime_type")
            if not attachment.get("file_sha256") or mime != attachment.get("mime_type"):
                with job_write_connection(job_id) as conn:
                    pinned = conn.execute(
                        """UPDATE attachments SET file_sha256=%s, file_size=%s, mime_type=%s WHERE id=%s
                           AND (file_sha256 IS NULL OR file_sha256=%s) RETURNING id""",
                        (doc["file_sha256"], doc["file_size"], mime, attachment["id"], doc["file_sha256"]),
                    ).fetchone()
                    if not pinned:
                        raise ValueError("첨부 원본이 변경되었습니다. 파일을 교체하고 재평가해 주세요.")
                    conn.execute("""UPDATE contract_evaluation_job_inputs SET file_sha256=%s, mime_type=%s
                                    WHERE job_id=%s AND attachment_id=%s""",
                                 (doc["file_sha256"], mime, job_id, attachment["id"]))
        except RunOwnershipLost:
            raise
        except Exception as exc:
            logging.exception("계약평가 첨부 판독 실패: %s", attachment["id"])
            _upsert_document_failure(job_id, evaluation_id, attachment, str(exc))
            return None
        report("classifying", "본문 대조 준비")
        index_document(client, doc, hints.get(doc["file_id"], []), items, settings, limit)
        _upsert_document_success(job_id, evaluation_id, doc)
        return doc

    # A single image pool for the run, not one pool of 80 per file.
    ordered = [None] * total
    with ThreadPoolExecutor(max_workers=concurrency) as image_pool:
        extractor.image_pool = image_pool
        for index, doc in _completed_tasks(attachments, file_workers, process_file):
            ordered[index] = doc
            with progress_lock:
                completed += 1
                _update_progress(job_id, evaluation_id, "extracting", completed, total,
                                 f"첨부 처리 완료 {completed}/{total} · {attachments[index]['file_name']}")
    documents = [doc for doc in ordered if doc is not None]
    partial = len(documents) != total or any(set(doc["counts"]) != {"ok"} for doc in documents)
    # An unread file can hide evidence of compliance, but cannot invalidate a positive citation.
    uncertain = set()
    unknown = False
    for attachment, doc in zip(attachments, ordered):
        if doc is not None and set(doc["counts"]) == {"ok"} and not doc.get("sampled"):
            continue
        candidates = set(hints.get(str(attachment.get("id")), []))
        if doc:
            for ids in doc.get("unit_routes", {}).values():
                candidates.update(ids)
        uncertain.update(candidates)
        unknown |= not candidates
    _update_progress(job_id, evaluation_id, "extracting", total, total, "첨부 판독 처리를 마쳤습니다.")
    usable = any(doc["extracted_char_count"] for doc in documents)
    mode = settings["execution_mode"]
    review = partial or mode != "internal" or settings.get("retained_needs_review", False)
    scope_prompt = settings["classification_prompt"].partition("## 법적 대상 여부 선판정")[2].partition("## 근거 단위 대조")[0].strip()
    declarations = {}
    declaration_error = ""
    use_scope = mode == "internal" and bool(scope_prompt)
    if use_scope and any(item["item_id"] in ITEM_ROWS or item.get("risk_rows") for item in items):
        _update_progress(job_id, evaluation_id, "classifying", total, total, "법적 대상 여부 확인서를 대조합니다.")
        try:
            declarations = read_declaration(documents, client, scope_prompt, limit, metadata)
        except RunOwnershipLost:
            raise
        except Exception as exc:
            if getattr(exc, "status_code", None) in (401, 403):
                raise
            logging.exception("계약평가 법적 대상 여부 확인서 판독 실패")
            declaration_error = " · 확인서 판독 실패"
    completed_items = 0

    def risk_progress(key, count, maximum):
        with progress_lock:
            _update_progress(job_id, evaluation_id, "scoring", completed_items, len(items),
                             f"위험성평가 {count}/{maximum} · {key} 대조 종료")

    def score(item):
        scope = None
        try:
            scope = item_scope(item["item_id"], declarations) if use_scope and item["item_id"] in ITEM_ROWS else None
            if scope and scope[0] != "applicable":
                result = dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                              score=None, status=scope[0], evidence=scope[2], reason=scope[1] + declaration_error,
                              satisfied_requirements=[], missing_requirements=[], confidence=None)
            else:
                context = dict(metadata, legal_scope=scope[1]) if scope else metadata
                key = item["item_id"]
                options = dict(settings, _supplement=lambda: item_records(documents, key, secondary=True),
                               _inventory_complete=bool(documents) and usable)
                limited = unknown or item["item_id"] in uncertain
                if item["item_id"] == "EHS-11":
                    limited |= partial or any(doc.get("sampled") for doc in documents)
                    options["_full_search_files"] = total
                    options["_all_indexed"] = bool(documents) and all(
                        d.get("unit_routes") and d["extracted_char_count"] for d in documents)
                if item.get("risk_rows"):
                    manifest = next((d.get("extracted_text_path") for d in documents if d.get("extracted_text_path")), None)
                    options.update(_risk_progress=risk_progress, _risk_workers=concurrency,
                                   _risk_cache=(Path(manifest).parent, job_id) if manifest else None)
                    if use_scope:
                        # Row 5 controls R10 only. Never skip the whole 15-point item.
                        options["_r10_scope"] = item_scope(RISK_SUBCONTRACT, declarations)
                result = evaluate_item(item, item_records(documents, item["item_id"]), client, options, limit,
                                       limited, metadata=context)
                if scope:
                    if result["status"] == "not_applicable" and item["item_id"] not in ("EHS-16", "EHS-17"):
                        result.update(status="review_required", score=None, reason="확인서의 대상 표시와 평가 응답이 상충합니다.")
                    result["reason"] = scope[1] + " · " + result["reason"]
                    result["evidence"].extend(scope[2])
        except RunOwnershipLost:
            raise
        except Exception as exc:
            logging.exception("계약평가 항목 대조 실패: %s", item["item_id"])
            if isinstance(exc, RuntimeError) and "인증" in str(exc):
                raise
            result = dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                          score=None, status="review_required", evidence=scope[2] if scope else [],
                          reason=(scope[1] + " · " if scope else "") + "항목 처리 실패 · 담당자 확인 필요",
                          satisfied_requirements=[], missing_requirements=["근거 대조를 마치지 못했습니다."],
                          confidence=None)
        if mode != "internal":
            result.update(status="review_required", score=None)
        return result

    _update_progress(job_id, evaluation_id, "scoring", 0, len(items), "항목별 근거 대조 중")
    for done, (index, result) in enumerate(_completed_tasks(items, concurrency, score), 1):
        review |= result["status"] == "review_required"
        _save_item_result(job_id, evaluation_id, result)
        with progress_lock:
            completed_items = done
            _update_progress(job_id, evaluation_id, "scoring", done, len(items),
                             f"{items[index]['item_name']} 근거 대조 종료")
    status = "review_required" if review else "completed"
    if not documents or (not usable and mode == "internal"):
        status = "failed"
    finish_run(job_id, evaluation_id, status, error="판독 가능한 자료가 없습니다." if status == "failed" else None)
    return status


def _update_progress(
    job_id: int,
    evaluation_id: str,
    stage: str,
    current: int,
    total: int,
    message: str,
) -> None:
    conn = job_write_connection(job_id)
    try:
        conn.execute(
            """
            UPDATE contract_evaluation_jobs
            SET status = 'running',
                stage = %s,
                progress_current = %s,
                progress_total = %s,
                progress_message = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (stage, current, total, message, job_id),
        )
        conn.execute(
            """
            UPDATE contract_evaluations
            SET status = %s
            WHERE evaluation_id = %s
            """,
            (stage, evaluation_id),
        )
        conn.commit()
    finally:
        conn.close()


def _upsert_document_success(
    job_id: int,
    evaluation_id: str,
    document: dict[str, Any],
) -> None:
    conn = job_write_connection(job_id)
    try:
        conn.execute(
            """
            INSERT INTO contract_evaluation_documents (
                job_id, evaluation_id, attachment_id, file_name, file_path,
                file_sha256, extraction_status, extracted_text_path,
                extracted_char_count, classification_status, classification_result, error_message
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'indexed', %s, %s)
            ON CONFLICT (job_id, attachment_id) DO UPDATE SET
                file_name = EXCLUDED.file_name,
                file_path = EXCLUDED.file_path,
                file_sha256 = EXCLUDED.file_sha256,
                extraction_status = EXCLUDED.extraction_status,
                extracted_text_path = EXCLUDED.extracted_text_path,
                extracted_char_count = EXCLUDED.extracted_char_count,
                classification_status = EXCLUDED.classification_status,
                classification_result = EXCLUDED.classification_result,
                error_message = EXCLUDED.error_message,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                job_id,
                evaluation_id,
                document["attachment_id"],
                document["file_name"],
                document["file_path"],
                document["file_sha256"],
                "completed" if set(document["counts"]) == {"ok"} else "partial",
                document["extracted_text_path"],
                document["extracted_char_count"],
                {"counts": document["counts"], "reused": document["reused"], **routing_summary(document)},
                "\n".join(document["warnings"]) or None,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _upsert_document_failure(
    job_id: int,
    evaluation_id: str,
    attachment: dict[str, Any],
    error_message: str,
) -> None:
    conn = job_write_connection(job_id)
    try:
        conn.execute(
            """
            INSERT INTO contract_evaluation_documents (
                job_id, evaluation_id, attachment_id, file_name, file_path,
                extraction_status, classification_status, error_message
            )
            VALUES (%s, %s, %s, %s, %s, 'failed', 'skipped', %s)
            ON CONFLICT (job_id, attachment_id) DO UPDATE SET
                extraction_status = 'failed',
                classification_status = 'skipped',
                error_message = EXCLUDED.error_message,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                job_id,
                evaluation_id,
                attachment["id"],
                str(attachment.get("file_name") or ""),
                str(attachment.get("file_path") or ""),
                error_message[:4000],
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _save_item_result(
    job_id: int,
    evaluation_id: str,
    result: dict[str, Any],
) -> None:
    conn = job_write_connection(job_id)
    try:
        conn.execute(
            """
            INSERT INTO contract_evaluation_item_results (
                job_id, evaluation_id, item_id, item_name, max_score, score,
                status, reason, evidence, satisfied_requirements,
                missing_requirements, confidence, prompt_version
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (job_id, item_id) DO UPDATE SET
                item_name = EXCLUDED.item_name,
                max_score = EXCLUDED.max_score,
                score = EXCLUDED.score,
                status = EXCLUDED.status,
                reason = EXCLUDED.reason,
                evidence = EXCLUDED.evidence,
                satisfied_requirements = EXCLUDED.satisfied_requirements,
                missing_requirements = EXCLUDED.missing_requirements,
                confidence = EXCLUDED.confidence,
                prompt_version = EXCLUDED.prompt_version,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                job_id,
                evaluation_id,
                result["item_id"],
                result["item_name"],
                result["max_score"],
                result["score"],
                result["status"],
                result["reason"],
                result["evidence"],
                result["satisfied_requirements"],
                result["missing_requirements"],
                result["confidence"],
                "contract-ehs-evidence-v2",
            ),
        )
        conn.commit()
    finally:
        conn.close()
