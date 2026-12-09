"""Remove only temporary files whose database rows are still pending."""
import logging

from .settings import PROJECT_ROOT


def cleanup_pending_uploads(conn, *, ids=None, owner=None):
    if ids is None:
        condition = "p.created_at < CURRENT_TIMESTAMP - INTERVAL '48 hours'"
        params = ()
        lock = "FOR UPDATE OF p SKIP LOCKED"
    else:
        if not ids or not owner:
            return
        condition = "p.id = ANY(%s::uuid[]) AND p.owner_id = %s"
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
