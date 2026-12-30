"""Board number previews and transaction-scoped final allocation."""
import re

from db.schema import quote_identifier
from db_connection import get_db_connection
from timezone_config import get_korean_time


def next_number(cursor, table, column, prefix, digits, *, other_tables=(), preview=False):
    """Use the INSERT transaction. Preview numbers are never reservations."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", prefix):
        raise ValueError("Invalid number prefix")
    if not preview:
        # Use one lock per board, including imports that span several dates.
        # The MAX must be a separate statement to see the previous writer's commit.
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                       (f"portal:number:{table}:{column}",))
    col = quote_identifier(column)
    highest = 0
    for source in (table, *other_tables):
        if other_tables:
            cursor.execute("SELECT to_regclass(%s) AS rel", (source,))
            if not cursor.fetchone()["rel"]:
                continue
        cursor.execute(
            f"SELECT MAX(substring({col} FROM %s)::numeric) AS last_seq "
            f"FROM {quote_identifier(source)} WHERE {col} LIKE %s",
            (f"^{prefix}([0-9]+)$", prefix + "%"),
        )
        highest = max(highest, int(cursor.fetchone()["last_seq"] or 0))
    return f"{prefix}{highest + 1:0{digits}d}"


def generate_unique_id(prefix, db_path, table_name, id_column, base_datetime=None,
                       counter_digits=4, table_candidates=None, *, cursor=None, table=None):
    stem = prefix + (base_datetime or get_korean_time()).strftime("%y%m%d")
    if cursor is not None:
        return next_number(cursor, table or table_name, id_column, stem, counter_digits)
    with get_db_connection(db_path, timeout=30.0) as conn:
        cur = conn.cursor()
        for name in (table_name, *(table_candidates or ())):
            cur.execute("SELECT to_regclass(%s) AS rel", (name,))
            if cur.fetchone()["rel"]:
                return next_number(cur, name, id_column, stem, counter_digits, preview=True)
        return f"{stem}{1:0{counter_digits}d}"


def generate_followsop_number(db_path, base_datetime=None, *, cursor=None, table=None):
    """Follow SOP 점검번호 생성 (FSYYMMDDNNNN - 4자리 순번)"""
    return generate_unique_id(
        'FS',
        db_path,
        'follow_sop',
        'work_req_no',
        base_datetime,
        counter_digits=4,
        table_candidates=('follow_sop_cache', 'followsop_cache'),
        cursor=cursor, table=table,
    )


def generate_fullprocess_number(db_path, base_datetime=None, *, cursor=None, table=None):
    """Full Process 평가번호 생성 (FPYYMMDDNNNNN - 5자리 순번)"""
    return generate_unique_id(
        'FP',
        db_path,
        'full_process',
        'fullprocess_number',
        base_datetime,
        counter_digits=5,
        table_candidates=('full_process_cache', 'fullprocess_cache'),
        cursor=cursor, table=table,
    )


def generate_subcontract_approval_number(db_path, base_datetime=None, *, cursor=None, table=None):
    """산안법 도급승인 번호 생성 (SAyyMMdd### - 3자리 순번)"""
    return generate_unique_id(
        'SA',
        db_path,
        'subcontract_approval',
        'approval_number',
        base_datetime,
        counter_digits=3,
        cursor=cursor, table=table,
    )


def generate_subcontract_report_number(db_path, base_datetime=None, *, cursor=None, table=None):
    """화관법 도급신고 번호 생성 (SRyyMMdd### - 3자리 순번)"""
    return generate_unique_id(
        'SR',
        db_path,
        'subcontract_report',
        'report_number',
        base_datetime,
        counter_digits=3,
        cursor=cursor, table=table,
    )


def generate_safeplace_number(db_path, base_datetime=None, *, cursor=None, table=None):
    return generate_unique_id(
        'SP', db_path, 'safe_workplace', 'safeplace_no', base_datetime,
        counter_digits=4, table_candidates=('safe_workplace_cache',),
        cursor=cursor, table=table,
    )
