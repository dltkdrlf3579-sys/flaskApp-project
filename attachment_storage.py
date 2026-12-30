"""Store new uploads without ever opening an existing file for writing."""
import logging
from pathlib import Path
import shutil
from uuid import uuid4


def _write_unique(folder, name, write):
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    for _ in range(5):
        path = root / (uuid4().hex + Path(name).suffix)
        try:
            stream = path.open("xb")
        except FileExistsError:
            continue
        try:
            with stream:
                write(stream)
            return str(path)
        except Exception:
            discard(path)
            raise
    raise FileExistsError("Could not allocate a unique upload path")


def save_upload(folder, name, file):
    return _write_unique(folder, name, file.save)


def copy_source(folder, source):
    with source.open("rb") as stream:
        return _write_unique(folder, source.name, lambda out: shutil.copyfileobj(stream, out))


def discard(path):
    try:
        Path(path).unlink(missing_ok=True)
        return True
    except OSError:
        logging.warning("첨부파일 정리 실패", exc_info=True)
        return False


def remove_unreferenced(conn, table, folder, paths, protected=()):
    """Only clean managed files after commit. Keep legacy shared paths and sources."""
    from db.schema import quote_identifier

    try:
        root = Path(folder).resolve()
        keep = {Path(p).resolve() for p in protected}
        candidates = set()
        for value in paths:
            if not value:
                continue
            path = Path(value)
            if path.is_symlink():
                continue
            path = path.resolve()
            if path.parent == root and path not in keep:
                candidates.add(path)
        if not candidates:
            return True
        # Match legacy relative/absolute spellings, even across Windows slash styles.
        cursor = conn.cursor()
        names = {p.name.lower() for p in candidates}
        placeholders = ", ".join(["%s"] * len(names))
        cursor.execute(
            f"SELECT file_path FROM {quote_identifier(table)} "
            f"WHERE lower(regexp_replace(replace(file_path, chr(92), '/'), '^.*/', '')) IN ({placeholders})",
            tuple(names),
        )
        for row in cursor.fetchall():
            keep.add(Path(row["file_path"]).resolve())
        conn.rollback()  # End the post-commit read transaction before filesystem cleanup.
        return all([discard(path) for path in candidates - keep])
    except Exception:
        logging.warning("첨부 참조 확인 실패로 기존 파일 보존", exc_info=True)
        try:
            conn.rollback()
        except Exception:
            logging.warning("첨부 참조 조회 연결 종료 실패", exc_info=True)

        return False


def queue_removal(conn, table, folder, paths):
    """Persist a cleanup request in the same transaction as the hard delete."""
    if not paths:
        return
    for path in set(paths):
        conn.execute("INSERT INTO board_attachment_cleanup(source_table, file_path) VALUES (%s,%s)",
                     (table, path))
    conn.on_transaction_end(committed=lambda: retry_removals(conn, table, folder))


def retry_removals(conn, table, folder):
    """Retry older failures on the next hard delete. Use only after commit."""
    try:
        rows = conn.execute(
            "SELECT id, file_path FROM board_attachment_cleanup "
            "WHERE source_table = %s ORDER BY id", (table,)
        ).fetchall()
        for row in rows:
            if remove_unreferenced(conn, table, folder, [row["file_path"]]):
                conn.execute("DELETE FROM board_attachment_cleanup WHERE id = %s", (row["id"],))
                conn.commit()
    finally:
        conn.rollback()
