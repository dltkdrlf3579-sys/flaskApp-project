"""Clean up staged uploads and files owned by deleted contract evaluations."""
import logging
import re
import shutil

from db_connection import get_db_connection
from .assessment_documents import artifact_key, stream_sha256
from .settings import ALLOWED_EXTENSIONS, PROJECT_ROOT


def _remove_evaluation_files(conn, evaluation_id, settings, attachment_id=None):
    root = (settings["upload_root"] / "contract_evaluation").resolve()
    allowed = {root / "objects", root / evaluation_id}
    if settings.get("vm_folder"):
        allowed.add(settings["vm_folder"])
    rows = conn.execute(
        """SELECT a.id, a.file_path, a.file_name, a.file_sha256, d.extracted_text_path,
                  s.settings->'runtime'->'CONTRACT_TEXT_EXTRACTOR' AS options,
                  EXISTS (SELECT 1 FROM attachments other WHERE other.file_path=a.file_path
                          AND ((other.board_type, other.item_key) IS DISTINCT FROM (a.board_type, a.item_key)
                               OR (%s::bigint IS NOT NULL AND other.id <> a.id AND COALESCE(other.is_deleted,0)=0)))
                    AS shared
           FROM attachments a
           LEFT JOIN LATERAL (
               SELECT job_id FROM contract_evaluation_job_inputs WHERE attachment_id=a.id
               UNION SELECT job_id FROM contract_evaluation_documents
                     WHERE attachment_id=a.id AND evaluation_id=a.item_key
           ) runs ON true
           LEFT JOIN contract_evaluation_documents d ON d.attachment_id=a.id AND d.job_id=runs.job_id
           LEFT JOIN contract_evaluation_run_settings s ON s.job_id=runs.job_id
           WHERE a.board_type='contract_evaluation' AND a.item_key=%s
             AND (%s::bigint IS NULL OR (a.id=%s AND a.is_deleted=2))""",
        (attachment_id, evaluation_id, attachment_id, attachment_id),
    ).fetchall()
    originals = set()
    folders = set()
    for row in rows:
        source = PROJECT_ROOT / row["file_path"]
        if (source.parent.resolve() not in allowed or source.is_symlink()
                or not re.fullmatch(r"[a-f0-9]{32}(?:_.+)?[.][a-zA-Z0-9]+", source.name)
                or source.suffix.lower()[1:] not in ALLOWED_EXTENSIONS):
            raise ValueError("첨부 저장 경로 확인 필요")
        if not row["shared"]:
            originals.add(source)
        roots = {source.parent.resolve() / "extracted"}
        if settings.get("render_folder"):
            roots.add(settings["render_folder"])
        if row["extracted_text_path"]:
            folder = (PROJECT_ROOT / row["extracted_text_path"]).parent
            if folder.parent.resolve() not in roots or not re.fullmatch("[a-f0-9]{64}", folder.name):
                raise ValueError("판독 폴더 경로 확인 필요")
            folders.add(folder)
        elif row["options"] is not None and source.is_file():
            # Cancellation may precede the first document row, leaving a partial manifest.
            digest = row["file_sha256"]
            if not digest:
                with source.open("rb") as stream:
                    digest = stream_sha256(stream)
            for kind in (*ALLOWED_EXTENSIONS, "pdf-native", "xlsx-native"):
                key = artifact_key(evaluation_id, row["id"], row["file_name"], digest, kind, row["options"])
                folders.update(base / key for base in roots if base.resolve() == base)
    for folder in folders:
        if folder.is_symlink() or folder.resolve().parent != folder.parent.resolve():
            raise ValueError("판독 폴더 연결 경로 확인 필요")
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            if folder.exists():
                raise
    for source in originals:
        source.unlink(missing_ok=True)


def cleanup_removed_attachments(settings, evaluation_id=None):
    # For edits only: 2 = hidden, pending physical cleanup; 1 = deleted.
    # Never sweep historical snapshots that were already marked 1 before this change.
    try:
        with get_db_connection() as conn:
            rows = conn.execute(
                """SELECT a.id, a.item_key FROM attachments a
                   JOIN contract_evaluations e ON e.evaluation_id=a.item_key
                   WHERE a.board_type='contract_evaluation' AND a.is_deleted=2 AND e.is_deleted=0
                     AND (%s::text IS NULL OR a.item_key=%s)
                     AND NOT EXISTS (
                         SELECT FROM contract_evaluation_jobs j
                         WHERE j.evaluation_id=a.item_key AND j.status IN ('queued','running')
                           AND (j.input_revision IS NULL OR EXISTS (
                               SELECT FROM contract_evaluation_job_inputs i
                               WHERE i.job_id=j.id AND i.attachment_id=a.id)))
                   ORDER BY a.item_key, a.id FOR UPDATE OF e,a SKIP LOCKED""",
                (evaluation_id, evaluation_id),
            ).fetchall()
            for row in rows:
                try:
                    _remove_evaluation_files(conn, row["item_key"], settings, row["id"])
                except (OSError, ValueError):
                    logging.exception("계약평가 첨부 삭제 재시도 예정 (%s)", row["id"])
                    continue
                conn.execute("UPDATE attachments SET is_deleted=1 WHERE id=%s AND is_deleted=2", (row["id"],))
    except Exception:
        # The edit or job already committed. Never report it as a failed save.
        logging.exception("계약평가 삭제 첨부 정리 실패, 워커에서 재시도 예정")


def cleanup_deleted_evaluations(settings, ids=None):
    # Commit the deletion request first. Locked files can then be retried even after restart.
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT evaluation_id FROM contract_evaluations
               WHERE is_deleted=1 AND status='cleanup_pending'
                 AND (%s::jsonb IS NULL OR evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)))
               ORDER BY evaluation_id FOR UPDATE SKIP LOCKED""", (ids, ids),
        ).fetchall()
        for row in rows:
            key = row["evaluation_id"]
            # Workers hold a shared session lock until all rendering and HTTP threads exit.
            if not conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended('ce-files:' || %s, 0)) AS ready",
                (key,),
            ).fetchone()["ready"]:
                continue
            try:
                _remove_evaluation_files(conn, key, settings)
            except (OSError, ValueError):
                logging.exception("계약평가 파일 삭제 재시도 예정 (%s)", key)
                continue
            conn.execute("UPDATE contract_evaluations SET status='deleted' WHERE evaluation_id=%s", (key,))
        if ids:
            return conn.execute(
                """SELECT count(*) AS n FROM contract_evaluations
                   WHERE evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)) AND status='cleanup_pending'""", (ids,),
            ).fetchone()["n"]


def cleanup_pending_uploads(conn, *, ids=None, owner=None):
    if ids is None:
        condition = "p.created_at < CURRENT_TIMESTAMP - INTERVAL '48 hours'"
        params = ()
        lock = "FOR UPDATE OF p SKIP LOCKED"
    else:
        if not ids or not owner:
            return
        condition = "p.id IN (SELECT jsonb_array_elements_text(%s::jsonb)::uuid) AND p.owner_id = %s"
        params = (list(ids), owner)
        lock = "FOR UPDATE OF p"
    rows = conn.execute(
        f"""SELECT p.id, p.file_path,
                   EXISTS (SELECT 1 FROM attachments a WHERE a.file_path = p.file_path)
                     OR EXISTS (SELECT 1 FROM contract_evaluation_job_inputs i
                                WHERE i.file_path = p.file_path) AS retained
              FROM contract_evaluation_pending_uploads p WHERE {condition} ORDER BY p.id {lock}""",
        params,
    ).fetchall()
    for row in rows:
        if not row["retained"]:
            try:
                (PROJECT_ROOT / row["file_path"]).unlink(missing_ok=True)
            except OSError:
                logging.warning("임시 첨부 삭제 재시도 예정 (%s)", row["id"], exc_info=True)
                continue
        conn.execute("DELETE FROM contract_evaluation_pending_uploads WHERE id=%s", (row["id"],))
