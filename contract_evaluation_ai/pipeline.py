from __future__ import annotations

import logging
from time import monotonic
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from contextlib import ExitStack, nullcontext
from threading import Lock
from typing import Any

from .api_capacity import MAX_PARALLELISM, llm_parallelism
from .assessment_documents import prepare_document
from .applicability import ITEM_ROWS, RISK_SUBCONTRACT, item_scope, read_declaration
from .clients import InternalContractLlmClient, create_llm_client, create_text_extractor
from .packets import PacketPool
from .shared_pool import SharedPool
from .supervisor_logs import chart_sample
from .evidence import evaluate_item
from .manual import parse_active_manual_items
from .item_plan import DocumentBank, dispatch, incomplete_for
from .guide import filename_ids
from .timing import RequestTimes
from .request_trace import trace_scope
from .key_fields import image_instructions
from .routing import (filename_candidates, index_document, item_records, overlap_records,
                      recheck_filenames, routing_summary)
from .run_store import (
    check_cancelled, file_progress, finish_run, image_call_reserver, job_write_connection, load_run_inputs,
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
    if not config.has_section("CONTRACT_TEXT_EXTRACTOR"):
        config.add_section("CONTRACT_TEXT_EXTRACTOR")
    for name, value in settings.get("montage", {"image_montage_mode":"off"}).items():
        if name in {"image_montage_mode", "training_grid", "inspection_grid", "risk_grid", "emergency_grid"}:
            config.set("CONTRACT_TEXT_EXTRACTOR", name, value)
    items = parse_active_manual_items(settings["manual_text"])
    if not items or len({item["item_id"] for item in items}) != len(items):
        raise ValueError("평가 기준에 고유한 활성 항목이 필요합니다.")
    partial_run = "selected_ids" in settings and len(settings["selected_ids"]) < len(items)
    if "selected_ids" in settings:
        items = [item for item in items if item["item_id"] in settings["selected_ids"]]
    # Preserve the original selection for routing and evidence coverage.
    # Only the unfinished coordinators should be dispatched again.
    saved = set(settings.get("saved_items", ()))
    pending_items = [item for item in items if item["item_id"] not in saved]
    resumed = completed_items = len(items) - len(pending_items)
    mode = settings["execution_mode"]
    review = mode != "internal" or settings.get("retained_needs_review", False)
    if resumed:
        logging.info("계약평가 이어서 처리 job=%s 저장=%d 남음=%d", job_id, resumed, len(pending_items))
        _update_progress(job_id, evaluation_id, "scoring", resumed, len(items),
                         f"평가 자동 복구 · {resumed}/{len(items)}개 결과 유지")
        if not pending_items:
            # The previous process committed its last item, but not finish_run.
            status = "review_required" if review else "completed"
            finish_run(job_id, evaluation_id, status)
            return status
    extractor = create_text_extractor(config)
    extractor.reserve_run_call = image_call_reserver(job_id)
    client = create_llm_client(config)
    concurrency = llm_parallelism(config)
    # Document preparation also does local I/O. Throttle HTTP separately at admission.
    file_workers = min(MAX_PARALLELISM, positive_int(
        config, "CONTRACT_TEXT_EXTRACTOR", "file_parallelism", concurrency))
    packet_width = min(concurrency, positive_int(config, "CONTRACT_LLM", "packet_parallelism", concurrency))
    progress_lock = Lock()
    completed = 0
    reused = 0
    total = len(attachments)
    limit = positive_int(config, "CONTRACT_LLM", "max_input_bytes", 16000)
    if not resumed:
        _update_progress(job_id, evaluation_id, "classifying", 0, total, "파일명으로 체크시트 후보 항목을 찾고 있습니다.")
    started = monotonic()
    hints = {str(a["id"]): sorted(filename_ids(a["file_name"])) for a in attachments}
    selective = settings["execution_mode"] == "internal" and client.mode == "internal"
    timing = RequestTimes(concurrency, file_workers, len(items))
    timing.add("completed", resumed)
    timing.job_id = job_id
    if selective:
        extractor.item_first = True
        extractor.request_times = timing
        extractor.assessment_date = metadata.get("assessment_date")
        for gateway in (client, getattr(extractor, "analysis_client", None)):
            if gateway is not None:
                gateway.request_times = timing
                if getattr(gateway, "capacity", None) is not None:
                    gateway.capacity.metrics = timing
                    timing.pressure = getattr(gateway.capacity, "pressure", None) or timing.pressure
        if getattr(extractor, "analysis_client", None):
            extractor.analysis_client.image_instructions = image_instructions(settings["classification_prompt"])

    prepared_docs = {}

    def process_file(attachment, attempt):
        with timing.file(attempt), trace_scope(phase="file", file_id=attachment["id"], item=""):
            file_progress("start")
            if attempt.retry:
                timing.add("file_retries")
                logging.warning("계약평가 job=%s attachment=%s 정체 후 재시도 %d/%d",
                                job_id, attachment["id"], attempt.retry, retry_count)
            return read_file(attachment, attempt.retry)

    def on_stall(attachment, step):
        fid = str(attachment["id"])
        stage = {"format": "형식 확인", "checksum": "파일 읽기", "cache": "기존 판독본 열기",
                 "metadata": "파일 정보 저장", "render": "이미지 변환", "pdf": "PDF 페이지 처리",
                 "excel": "엑셀 변환", "extract": "본문 추출", "route": "항목 분류", "save": "판독본 저장"}
        message = f"{stage.get(step, '첨부 확인')} 중 {idle_seconds}초간 진행 없음"
        if retry_count:
            message += f" · 재시도 {retry_count}회 소진"
        timing.add("stalled_files")
        # An exhausted classifier can still supply the completed extraction.
        doc = prepared_docs.get(fid)
        if doc:
            fallback = dict(doc, counts={**doc["counts"], "partial": 1},
                            warnings=[message + " · 기존 판독본 사용", *doc.get("warnings", [])],
                            filename_candidates=hints[fid] or sorted(bank.previous[fid]),
                            unit_routes={}, secondary_routes={})
            _upsert_document_success(job_id, evaluation_id, fallback)
            return fallback
        _upsert_document_failure(job_id, evaluation_id, attachment, message)
        return None

    def read_file(attachment, retry):
        nonlocal completed, reused
        check_cancelled()
        file_started = monotonic()
        def report(stage, detail, starting=False):
            with progress_lock:
                _update_progress(job_id, evaluation_id, "scoring" if completed_items else stage,
                                 completed_items, len(items),
                                 f"평가 {completed_items}/{len(items)} · 첨부 {total}개 중 {len(bank.pending)}개 요청"
                                 f" · 처리 {completed}개(재사용 {reused}개) · {attachment['file_name']} · {detail}",
                                 attachment["id"] if starting else None)

        def progress(units):
            file_progress("extract" if units else "inspect")
            detail = f"{units}개 영역 판독" if units else "판독본 확인"
            report("extracting", f"재시도 {retry}/{retry_count} · {detail}" if retry else detail, not units)
        progress(0)
        fid = str(attachment["id"])
        try:
            if retry and fid in prepared_docs:
                doc = dict(prepared_docs[fid])
            else:
                doc = prepare_document(extractor, attachment, evaluation_id,
                                       settings["runtime"]["CONTRACT_TEXT_EXTRACTOR"], progress)
            file_progress("metadata")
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
            check_cancelled()
            logging.exception("계약평가 첨부 판독 실패: %s", attachment["id"])
            _upsert_document_failure(job_id, evaluation_id, attachment, str(exc))
            return None
        file_progress("route")
        prepared_docs[doc["file_id"]] = dict(doc)
        routing = hints.get(doc["file_id"], [])
        if not routing:
            routing = sorted(bank.previous[doc["file_id"]])
        if not routing and doc["file_id"] not in bank.forms:
            routing = bank.inferred().get(doc["file_id"], [])
        check_cancelled()
        index_document(client, doc, routing, items, settings, limit)
        file_progress("save")
        _upsert_document_success(job_id, evaluation_id, doc)
        with progress_lock:
            check_cancelled()
            completed += 1
            reused += int(bool(doc.get("reused")))
        logging.info("계약평가 job=%s attachment=%s elapsed=%.2fs reused=%s stopped=%s",
                     job_id, attachment["id"], monotonic()-file_started, doc.get("reused"), doc.get("sampled"))
        return doc

    scope_prompt = settings["classification_prompt"].partition("## 법적 대상 여부 선판정")[2].partition("## 근거 단위 대조")[0].strip()
    needs_form = selective and any(i["item_id"] in ITEM_ROWS or i.get("risk_rows") for i in pending_items)

    def declaration():
        forms = bank.get(bank.form_files())
        docs = [d for d in forms.values() if d]
        try:
            wanted = {row for i in pending_items for row in ITEM_ROWS.get(i["item_id"], ())}
            if any(i.get("risk_rows") for i in pending_items):
                wanted.add(5)
            with trace_scope(phase="declaration"):
                rows = read_declaration(docs, client, scope_prompt, limit, metadata,
                                        extractor, wanted)
            return rows, ""
        except RunOwnershipLost:
            raise
        except Exception as exc:
            if getattr(exc, "status_code", None) in (401, 403):
                raise RuntimeError("사내 평가 API 인증 설정을 확인하세요.") from exc
            logging.exception("계약평가 법적 대상 여부 확인서 판독 실패")
            return {}, " · 확인서 판독 실패"

    def scope_for(key):
        rows, error = form_task.result()
        state, reason, proof = item_scope(key, rows)
        return state, reason + error, proof

    def risk_progress(key, count, maximum):
        with progress_lock:
            _update_progress(job_id, evaluation_id, "scoring", completed_items, len(items),
                             f"위험성평가 {count}/{maximum} · {key} 대조 종료")

    def evaluate(item, scope):
        key = item["item_id"]
        context = dict(metadata, legal_scope=scope[1]) if scope else metadata
        selected = bank.primary(key)
        recovered = [] if selected else bank.recheck(key, overlaps, recheck)
        opened = bank.get(selected or recovered)
        if (not recovered and scope and scope[0] == "applicable" and 0 in item.get("allowed_scores", ())
                and not item.get("evidence_only") and bank.missing_submission(key, opened)):
            return dict(item_id=key, item_name=item["item_name"], max_score=item["max_score"],
                        score=0, status="scored", reason="미제출", evidence=list(scope[2]),
                        satisfied_requirements=[], missing_requirements=["미제출"], confidence=None)
        options = dict(settings, _item_first=selective)
        documents = [doc for doc in opened.values() if doc]
        limited = incomplete_for(key, opened, hints)
        if recovered:
            logging.info("계약평가 job=%s item=%s 파일명 추가 대조 attachment=%s", job_id, key, recovered[0])
            limited |= any(not doc or set(doc["counts"]) != {"ok"} for doc in opened.values())
        options["_full_search_files"] = total
        options["_inventory_complete"] = False

        def supplement():
            # This branch is never opened when primary evidence already suffices.
            extra = bank.extra(key, opened, exhaustive=not partial_run and key in {"EHS-01", "EHS-23"})
            more = bank.get(extra)
            opened.update(more)
            options["_no_candidates"] = not opened
            docs = [d for d in opened.values() if d]
            options["_late_incomplete"] = incomplete_for(key, more, hints)
            covered = set(bank.files) <= set(opened) | bank.indexed | bank.forms
            options["_inventory_complete"] = covered and bool(docs or bank.indexed) and not (limited or options["_late_incomplete"]) and all(
                d.get("extracted_char_count") and d.get("unit_routes")
                and all(ids or d.get("secondary_routes", {}).get(k) for k, ids in d["unit_routes"].items())
                for d in docs) and len(docs) == len(opened)
            options["_all_indexed"] = options["_inventory_complete"]
            yield from item_records([d for d in more.values() if d], key)
            yield from item_records(docs, key, secondary=True, include_unrouted=not selective or key == "EHS-09")

        if not recovered:
            options["_supplement"] = supplement
        if item.get("risk_rows"):
            # Gather related files once. Never re-run the ten risk checks for a second pass.
            options["_risk_progress"] = risk_progress
            if needs_form:
                options["_r10_scope"] = lambda: scope_for(RISK_SUBCONTRACT)
        source = overlap_records if recovered else item_records
        result = evaluate_item(item, source(documents, key), client, options, limit,
                               limited, metadata=context)
        if (selective and key == "EHS-11" and result.get("score")
                and any(i["item_id"] == "EHS-05" for i in items)):
            # Share the chart already requested by item 5, never open unrelated
            # attachments on an inspection-only reassessment.
            try:
                charts = bank.get([fid for fid in bank.files if "EHS-05" in bank.strong[fid] and fid not in bank.forms])
                sample = chart_sample(item_records([d for d in charts.values() if d], "EHS-05"), result["evidence"])
                if sample:
                    result["evidence"].append(sample)
            except RunOwnershipLost:
                raise
            except Exception:
                logging.warning("계약평가 job=%s 조직도 표본 대조 생략", job_id)
        if scope:
            if result["status"] == "not_applicable" and key not in ("EHS-16", "EHS-17"):
                result.update(status="review_required", score=None, reason="확인서의 대상 표시와 평가 응답이 상충합니다.")
            if key == "EHS-15" or result["status"] != "scored":
                result["reason"] = scope[1] + " · " + result["reason"]
            result["evidence"].extend(scope[2])
        return result

    def score(item):
        scope = None
        try:
            if needs_form and item["item_id"] in ITEM_ROWS:
                scope = scope_for(item["item_id"])
            if scope and scope[0] == "not_applicable":
                result = dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                              score=None, status=scope[0], evidence=scope[2], reason=scope[1],
                              satisfied_requirements=[], missing_requirements=[], confidence=None)
            else:
                with trace_scope(phase="assessment", item=item["item_id"]):
                    result = evaluate(item, scope)
                if scope and scope[0] == "review_required" and result["status"] == "scored":
                    # Without a confirmed exemption, score the submitted proof.
                    # Do not assert a legal obligation or silently infer NA.
                    result["missing_requirements"].append(scope[1])
                    result["reason"] = result["reason"].removeprefix(scope[1] + " · ")
        except RunOwnershipLost:
            raise
        except Exception as exc:
            logging.exception("계약평가 항목 대조 실패: %s", item["item_id"])
            if getattr(exc, "status_code", None) in (401, 403) or "인증 설정" in str(exc):
                raise
            result = dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                          score=None, status="review_required", evidence=scope[2] if scope else [],
                          reason=(scope[1] + " · " if scope else "") + "항목 처리 실패 · 담당자 확인 필요",
                          satisfied_requirements=[], missing_requirements=["근거 대조를 마치지 못했습니다."], confidence=None)
        if mode != "internal":
            result.update(status="review_required", score=None)
        if item["item_id"] == "EHS-18":
            logging.info("계약평가 job=%s EHS-18 general-roster-v5 facts-v11 status=%s score=%s",
                         job_id, result["status"], result["score"])
        return result

    # Item coordinators wait only for their own documents. Separate executor
    # pools prevent a blocked item from taking a file or image execution slot.
    monitor = selective and isinstance(client, InternalContractLlmClient)
    with (timing.reporting(job_id) if monitor else nullcontext(),
          PacketPool(concurrency, timing) as packets,
          SharedPool("contract-image", concurrency) as images,
          SharedPool("contract-file", file_workers) as files,
          ExitStack() as retry_stack,
          ThreadPoolExecutor(max_workers=2) as lookup):
        extractor.image_pool = images
        if selective:
            client.packet_pool = packets
            client.packet_parallelism = packet_width
        def names():
            ambiguous = [a for a in attachments if str(a["id"]) in bank.anonymous]
            return dispatch(lookup, filename_candidates, client, ambiguous, settings.get("routing_prompt"), limit)
        idle_seconds = positive_int(config, "CONTRACT_EVALUATION_AI", "file_idle_seconds", 300)
        retry_count = max(0, config.getint("CONTRACT_EVALUATION_AI", "file_retry_count", fallback=2))
        retry_pools = {}
        def retry_pool(number):
            # Created under the document bank lock only after a real stall.
            # Even a single blocked file worker must not starve its replacement.
            if number not in retry_pools:
                retry_pools[number] = retry_stack.enter_context(SharedPool(f"contract-file-retry-{number}", file_workers))
            return retry_pools[number]
        bank = DocumentBank(attachments, files, process_file, names, selective=selective,
                            retry_count=retry_count, retry_pool=retry_pool,
                            idle_seconds=idle_seconds, on_stall=on_stall if selective else None)
        overlaps = bank.overlap_candidates(i["item_id"] for i in pending_items)

        def recheck():
            return dispatch(lookup, recheck_filenames, client, bank.files, overlaps,
                            settings.get("routing_prompt"), limit)

        form_task = dispatch(lookup, declaration) if needs_form else None
        if not selective:
            bank.get(list(bank.files))
        workers = max(1, len(pending_items)) if selective else concurrency
        for index, result in _completed_tasks(pending_items, workers, score):
            review |= result["status"] == "review_required"
            _save_item_result(job_id, evaluation_id, result)
            timing.add("completed")
            with progress_lock:
                completed_items += 1
                _update_progress(job_id, evaluation_id, "scoring", completed_items, len(items),
                                 f"{pending_items[index]['item_name']} 평가 완료 · 첨부 {total}개 중 {len(bank.pending)}개 요청"
                                 f" · 처리 {completed}개(재사용 {reused}개)")
            logging.info("계약평가 job=%s item=%s elapsed=%.2fs status=%s",
                         job_id, result["item_id"], monotonic()-started, result["status"])
    prepared = bank.ready()
    usable = bool(resumed) or any(d and d["extracted_char_count"] for d in prepared.values()) or (
        selective and len(prepared) < total)
    # File warnings stay on the attachment. Only unresolved items need a
    # review action once the requested scores have all been calculated.
    if not selective:
        review |= any(not d or set(d["counts"]) != {"ok"} for d in prepared.values())
    status = "review_required" if review else "completed"
    if not usable:
        status = "failed"
    logging.info("계약평가 job=%s elapsed=%.2fs prepared=%d/%d image_calls=%s api=%s", job_id,
                 monotonic()-started, len(prepared), total, getattr(extractor, "run_image_calls", 0),
                 timing.summary())
    finish_run(job_id, evaluation_id, status, error="판독 가능한 자료가 없습니다." if not usable else None)
    return status


def _update_progress(
    job_id: int,
    evaluation_id: str,
    stage: str,
    current: int,
    total: int,
    message: str,
    starting_attachment=None,
) -> None:
    conn = job_write_connection(job_id)
    try:
        if starting_attachment is not None:
            conn.execute(
                """INSERT INTO contract_evaluation_documents
                   (job_id, evaluation_id, attachment_id, file_name, file_path, file_sha256, extraction_status)
                   SELECT job_id, %s, attachment_id, file_name, file_path, file_sha256, 'reading'
                   FROM contract_evaluation_job_inputs WHERE job_id=%s AND attachment_id=%s
                   ON CONFLICT (job_id, attachment_id) DO NOTHING""",
                (evaluation_id, job_id, starting_attachment))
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
                {"counts": document["counts"], "reused": document["reused"],
                 "sampled": document.get("sampled", False), "montage": document.get("montage", {}),
                 **routing_summary(document)},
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
                [{k: v for k, v in source.items() if k != "hire_sessions"}
                 if isinstance(source, dict) and "hire_sessions" in source else source
                 for source in result["evidence"]],
                result["satisfied_requirements"],
                result["missing_requirements"],
                result["confidence"],
                "contract-ehs-facts-v11",
            ),
        )
        conn.commit()
    finally:
        conn.close()
