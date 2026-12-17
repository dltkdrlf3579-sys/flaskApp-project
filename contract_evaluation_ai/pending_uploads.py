"""Clean up staged uploads and files owned by deleted contract evaluations."""
import logging
import os
import re
import shutil
import stat
import threading
from itertools import groupby
from pathlib import Path

from .database import get_db_connection
from .assessment_documents import artifact_key, stream_sha256
from .settings import ALLOWED_EXTENSIONS, PROJECT_ROOT


cleanup_requested = threading.Event()


def _linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _verify_absent(path):
    # Unlike exists(), lstat does not silently treat permission failures as absence.
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ValueError("삭제 후 파일 또는 폴더가 남아 있음")


def _retry_readonly(operation, name, error):
    """Windows refuses unlink on read-only files. Never modify a link, ACL or directory."""
    if (os.name != "nt" or not isinstance(error, PermissionError)
            or operation not in (os.remove, os.unlink)):
        raise error
    path = Path(name)
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
            or meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not meta.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
        raise error
    path.chmod(stat.S_IWRITE)
    try:
        operation(name)
    except OSError:
        path.chmod(stat.S_IREAD)
        raise


def _delete_tree(folder):
    try:
        shutil.rmtree(folder)
    except PermissionError:
        if os.name != "nt" or _linked(folder):
            raise
        shutil.rmtree(folder, onerror=lambda op, path, exc: _retry_readonly(op, path, exc[1]))
    except FileNotFoundError:
        pass
    _verify_absent(folder)


def _failure(attachment_id, stage, exc):
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None) or exc.errno
        reason = f"{type(exc).__name__} (OS {code})"
    else:
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    return f"첨부 {attachment_id} · {stage} · {reason}"


def _record_cleanup(conn, key, errors, attachment_id=0):
    if errors:
        logging.warning("계약평가 파일 정리 재시도 예정 (%s): %s", key, errors)
    # Allow rolling deployment before the optional diagnostics migration is applied.
    if not conn.execute("SELECT to_regclass('contract_evaluation_cleanup') AS tbl").fetchone()["tbl"]:
        return
    # A missing grant on the diagnostics table must not undo the cleanup status.
    conn.execute("SAVEPOINT cleanup_log")
    try:
        _write_cleanup_log(conn, key, errors, attachment_id)
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT cleanup_log")
        logging.exception("계약평가 파일 정리 이력 저장 실패 (%s)", key)
    finally:
        conn.execute("RELEASE SAVEPOINT cleanup_log")


def _write_cleanup_log(conn, key, errors, attachment_id):
    if errors:
        conn.execute(
            """INSERT INTO contract_evaluation_cleanup(evaluation_id, attachment_id, last_error)
               VALUES (%s, %s, %s)
               ON CONFLICT (evaluation_id, attachment_id) DO UPDATE
               SET failures=contract_evaluation_cleanup.failures+1, last_error=EXCLUDED.last_error,
                   last_failed_at=clock_timestamp(), resolved_at=NULL""",
            (key, attachment_id, "\n".join(errors)[:8000]),
        )
    else:
        conn.execute(
            """UPDATE contract_evaluation_cleanup SET resolved_at=clock_timestamp()
               WHERE evaluation_id=%s AND (%s=0 OR attachment_id=%s) AND resolved_at IS NULL""",
            (key, attachment_id, attachment_id),
        )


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
             AND (%s::bigint IS NULL OR (a.id=%s AND a.is_deleted=2))
           ORDER BY a.id""",
        (attachment_id, evaluation_id, attachment_id, attachment_id),
    ).fetchall()
    if not rows:
        return ["등록된 첨부 경로가 없어 삭제 여부를 확인할 수 없습니다."]
    errors = []
    for ident, group in groupby(rows, key=lambda row: row["id"]):
        try:
            _remove_attachment(list(group), evaluation_id, settings, allowed, errors)
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(_failure(ident, "저장 경로 및 판독 정보 확인", exc))
    return errors


def _remove_attachment(rows, evaluation_id, settings, allowed, errors):
    first = rows[0]
    source = PROJECT_ROOT / first["file_path"]
    parent = source.parent.resolve()
    if (parent not in allowed or _linked(source)
            or not re.fullmatch(r"[a-f0-9]{32}(?:_.+)?[.][a-zA-Z0-9]+", source.name)
            or source.suffix.lower()[1:] not in ALLOWED_EXTENSIONS):
        raise ValueError("첨부 저장 경로 확인 필요")
    if parent == settings.get("vm_folder") and not parent.is_dir():
        raise ValueError("VM 저장 폴더 접근 불가")
    roots = {parent / "extracted"}
    if settings.get("render_folder"):
        roots.add(settings["render_folder"])
    if any(_linked(root) for root in roots):
        raise ValueError("판독 폴더 연결 경로 확인 필요")
    folders = set()
    digest = first["file_sha256"]
    original_needed = False
    for row in rows:
        if row["extracted_text_path"]:
            folder = (PROJECT_ROOT / row["extracted_text_path"]).parent
            if folder.parent.resolve() not in roots or not re.fullmatch("[a-f0-9]{64}", folder.name):
                raise ValueError("판독 폴더 경로 확인 필요")
            folders.add(folder)
        elif row["options"] is not None:
            # Cancellation may precede the first document row, leaving a partial manifest.
            if not digest:
                try:
                    with source.open("rb") as stream:
                        digest = stream_sha256(stream)
                    original_needed = True
                except FileNotFoundError:
                    continue
            for kind in (*ALLOWED_EXTENSIONS, "pdf-native", "xlsx-native"):
                key = artifact_key(evaluation_id, row["id"], row["file_name"], digest, kind, row["options"])
                folders.update(base / key for base in roots if base.resolve() == base)
    failed = False
    for folder in sorted(folders):
        try:
            if _linked(folder) or folder.resolve().parent != folder.parent.resolve():
                raise ValueError("판독 폴더 연결 경로 확인 필요")
            _delete_tree(folder)
        except (OSError, ValueError, RuntimeError) as exc:
            failed = True
            errors.append(_failure(first["id"], "판독 폴더 삭제", exc))
    # An unfinished run may require the original to reconstruct its artifact key on retry.
    if not first["shared"] and not (failed and original_needed):
        try:
            if first["file_sha256"]:
                try:
                    with source.open("rb") as stream:
                        if stream_sha256(stream) != first["file_sha256"]:
                            raise ValueError("등록된 원본과 내용이 달라 삭제 보류")
                except FileNotFoundError:
                    return
            try:
                source.unlink(missing_ok=True)
            except PermissionError as exc:
                _retry_readonly(os.unlink, source, exc)
            _verify_absent(source)
        except (OSError, ValueError) as exc:
            errors.append(_failure(first["id"], "원본 삭제", exc))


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
                errors = _remove_evaluation_files(conn, row["item_key"], settings, row["id"])
                _record_cleanup(conn, row["item_key"], errors, row["id"])
                if errors:
                    continue
                conn.execute("UPDATE attachments SET is_deleted=1 WHERE id=%s AND is_deleted=2", (row["id"],))
    except Exception:
        # The edit or job already committed. Never report it as a failed save.
        logging.exception("계약평가 삭제 첨부 정리 실패, 워커에서 재시도 예정")


def _clean_post(conn, key, settings):
    # Workers hold a shared session lock until rendering and HTTP threads exit.
    if not conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('ce-files:' || %s, 0)) AS ready",
        (key,),
    ).fetchone()["ready"]:
        errors = ["평가 워커가 파일을 사용 중입니다."]
    else:
        errors = _remove_evaluation_files(conn, key, settings)
    _record_cleanup(conn, key, errors)
    status = "cleanup_pending" if errors else "deleted"
    conn.execute("""UPDATE contract_evaluations SET status=%s
                    WHERE evaluation_id=%s AND is_deleted=1 AND status<>%s""", (status, key, status))
    return bool(errors)


def recheck_deleted_batch(settings, before=None, limit=5):
    """Revisit old completed deletes once per worker start, never walk the storage root."""
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT e.id, e.evaluation_id FROM contract_evaluations e
               WHERE e.is_deleted=1 AND e.status='deleted'
                 AND (%s::bigint IS NULL OR e.id < %s)
                 AND EXISTS (SELECT FROM attachments a WHERE a.board_type='contract_evaluation'
                             AND a.item_key=e.evaluation_id AND a.is_deleted=1)
                 AND NOT EXISTS (SELECT FROM attachments a WHERE a.board_type='contract_evaluation'
                                 AND a.item_key=e.evaluation_id AND a.is_deleted IS DISTINCT FROM 1)
                 AND NOT EXISTS (SELECT FROM contract_evaluation_jobs j WHERE j.evaluation_id=e.evaluation_id
                                 AND j.status IN ('queued','running'))
               ORDER BY e.id DESC LIMIT %s FOR UPDATE OF e SKIP LOCKED""",
            (before, before, limit),
        ).fetchall()
        for row in rows:
            _clean_post(conn, row["evaluation_id"], settings)
        return rows[-1]["id"] if len(rows) == limit else 0


def cleanup_deleted_evaluations(settings, ids=None):
    # Commit the deletion request first. Locked files can then be retried even after restart.
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT evaluation_id FROM contract_evaluations
               WHERE is_deleted=1 AND status='cleanup_pending'
                 AND (%s::jsonb IS NULL OR evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)))
               ORDER BY evaluation_id FOR UPDATE SKIP LOCKED""", (ids, ids),
        ).fetchall()
        pending = sum(_clean_post(conn, row["evaluation_id"], settings) for row in rows)
        if ids:
            pending = conn.execute(
                """SELECT count(*) AS n FROM contract_evaluations
                   WHERE evaluation_id IN (SELECT jsonb_array_elements_text(%s::jsonb)) AND status='cleanup_pending'""", (ids,),
            ).fetchone()["n"]
    if ids and pending:
        cleanup_requested.set()
    return pending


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
