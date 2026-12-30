"""Import accident rows with isolated failures and conservative duplicate detection."""
from datetime import date, datetime
import json
import logging

from db.schema import visible_column_names
from id_generator import next_number
from timezone_config import get_korean_time
from utils.sql_filters import sql_is_active_true, sql_is_deleted_false

HEADERS = {
    '사고명': 'accident_name',
    '재해날짜': 'accident_date',
    '시간': 'accident_time',
    '사고등급': 'accident_grade',
    '사고분류': 'major_category',
    '재해유형': 'injury_type',
    '재해형태': 'injury_form',
    '사업장': 'workplace',
    '건물': 'building',
    '층': 'floor',
    '세부위치': 'location_detail',
    '요일': 'day_of_week',
    '처리상태': 'processing_status',
    '조치사항': 'measures',
    '재발방지대책': 'prevention_measures',
    '담당부서': 'department',
    '담당자': 'manager',
    '완료예정일': 'completion_date',
    '원인분석': 'cause_analysis',
    '첨부문서': 'attachment',
    '발생위치': 'occurrence_location'
}
ALIASES = {"accident_level": "accident_grade", "accident_classification": "major_category",
           "disaster_type": "injury_type", "disaster_form": "injury_form"}
FIELDS = ("accident_name", "workplace", "accident_grade", "major_category", "injury_form",
          "injury_type", "accident_date", "day_of_week", "building", "floor", "location_category",
          "location_detail")
RESERVED = {"accident_number", "created_at", "updated_at", "report_date", "is_deleted",
            "_portal_submission_id", "created_by", "updated_by"}


def _enabled(value):
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def _map_row(headers, row, validate, today):
    data = {}
    for key, value in zip(headers, row):
        if not key or key in RESERVED or value is None:
            continue
        if key == "accident_date" and isinstance(value, date):
            value = value.strftime("%Y-%m-%d")
        text = str(value).strip()
        if text:
            data[ALIASES.get(key, key)] = text
    if not data:
        raise ValueError("등록할 열이 없습니다.")
    if validate and not data.get("accident_name"):
        raise ValueError("사고명이 없습니다.")
    raw_date = data.get("accident_date", "")
    try:
        dt = datetime.strptime(raw_date.replace("/", "-").replace(".", "-"), "%Y-%m-%d")
    except ValueError:
        if validate:
            raise ValueError("재해날짜를 확인하세요.") from None
        dt = today
    else:
        data["accident_date"] = dt.strftime("%Y-%m-%d")
    data.setdefault("accident_date", today.strftime("%Y-%m-%d"))
    top = {key: data.pop(key, "") for key in FIELDS}
    return top, data, dt


def _duplicate(cursor, top, extra, active):
    # Only skip complete matches. The name and date alone can describe different accidents.
    if not top["accident_name"]:
        return False
    cursor.execute(f"""
        SELECT {', '.join(FIELDS)}, custom_data FROM accidents_cache
        WHERE accident_name = %s AND accident_date = %s AND {active}
    """, (top["accident_name"], top["accident_date"]))
    for row in cursor.fetchall():
        if any(str(row[key] if row[key] is not None else "").strip() != value
               for key, value in top.items()):
            continue
        previous = row["custom_data"] or {}
        if isinstance(previous, str):
            try:
                previous = json.loads(previous)
            except ValueError:
                continue
        if not isinstance(previous, dict):
            continue
        previous = dict(previous)
        previous.pop("_portal_submission_id", None)
        if previous == extra:
            return True
    return False


def import_rows(conn, worksheet, form, actor=None):
    """Caller owns commit and may return the counts only after commit succeeds."""
    validate = _enabled(form.get("validate_data"))
    skip = _enabled(form.get("skip_duplicates", form.get("skip_duplicate")))
    mapping = dict(HEADERS)
    if visible_column_names(conn, "accident_column_config"):
        rows = conn.execute(f"""
            SELECT column_name, column_key FROM accident_column_config
            WHERE {sql_is_active_true('is_active', conn)} AND {sql_is_deleted_false('is_deleted', conn)}
            ORDER BY column_order
        """).fetchall()
        mapping.update((r["column_name"], r["column_key"]) for r in rows)
    values = worksheet.iter_rows(values_only=True)
    headers = [mapping.get(str(h).strip()) for h in next(values, ())]
    if not any(headers):
        raise ValueError("사고 등록 양식의 열 제목을 확인하세요.")
    columns = visible_column_names(conn, "accidents_cache")
    scope = {k: v for k, v in (actor or {}).items() if k in columns and k in {
        "created_by_login", "created_by_dept_id", "created_by_dept_name"}}
    active = sql_is_deleted_false("is_deleted", conn) if "is_deleted" in columns else "true"
    today = get_korean_time()
    cursor = conn.cursor()
    saved = skipped = failed = 0
    errors = []
    for index, row in enumerate(values, 2):
        if not any(v is not None and str(v).strip() for v in row):
            continue
        cursor.execute("SAVEPOINT accident_import_row")
        try:
            top, extra, dt = _map_row(headers, row, validate, today)
            number = next_number(cursor, "accidents_cache", "accident_number", dt.strftime("ACC%y%m%d"), 2)
            if skip and _duplicate(cursor, top, extra, active):
                skipped += 1
            else:
                record = dict(top, accident_number=number, report_date=top["accident_date"],
                              created_at=today.strftime("%Y-%m-%d"),
                              custom_data=json.dumps(extra, ensure_ascii=False), **scope)
                cursor.execute(
                    f"INSERT INTO accidents_cache ({', '.join(record)}) "
                    f"VALUES ({', '.join(['%s'] * len(record))})", tuple(record.values()))
                saved += 1
        except Exception as exc:
            cursor.execute("ROLLBACK TO SAVEPOINT accident_import_row")
            state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or ""
            if not isinstance(exc, ValueError) and not state.startswith(("22", "23")):
                raise
            failed += 1
            if len(errors) < 10:
                reason = str(exc) if isinstance(exc, ValueError) else "입력값 또는 DB 제약조건을 확인하세요."
                errors.append(f"행 {index}: {reason}")
            logging.warning("사고 엑셀 등록 실패 row=%d type=%s", index, type(exc).__name__)
        finally:
            cursor.execute("RELEASE SAVEPOINT accident_import_row")
    return dict(success=True, success_count=saved, skipped_count=skipped, error_count=failed, errors=errors)
