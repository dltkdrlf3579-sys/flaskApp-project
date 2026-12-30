"""Shared export selection. Each board owns its list filters, order and data source."""
import io
import json
import logging

from flask import jsonify, send_file

from timezone_config import get_korean_time
from db.schema import quote_identifier
from utils.sql_filters import sql_is_active_true, sql_is_deleted_false


def select_for_export(controller, request, limit):
    repo = controller.repository
    filters = controller._extract_filters(request)
    board = controller.config.board_type
    with repo.connection() as conn:
        section_table = getattr(repo, "section_table", board + "_sections")
        columns = quote_identifier(getattr(repo, "column_table", board + "_column_config"))
        active = sql_is_active_true("is_active", conn)
        visible = sql_is_deleted_false("is_deleted", conn)
        order = {}
        shared = False
        if not conn.execute("SELECT to_regclass(%s) AS t", (section_table,)).fetchone()["t"]:
            shared = bool(conn.execute("SELECT to_regclass('section_config') AS t").fetchone()["t"])
            section_table = "section_config" if shared else None
        if section_table:
            condition = " AND board_type=%s" if shared else ""
            sections = conn.execute(
                f"SELECT section_key FROM {quote_identifier(section_table)} "
                f"WHERE {active} AND {visible}{condition} ORDER BY section_order",
                (board,) if shared else (),
            ).fetchall()
            order = {r["section_key"]: i for i, r in enumerate(sections)}
        fields = [dict(row) for row in conn.execute(
            f"SELECT * FROM {columns} WHERE {active} AND {visible} ORDER BY column_order"
        ).fetchall()]
        fields.sort(key=lambda col: order.get(col.get("tab"), len(order)))
        if board == "safety_instruction":
            total, rows = repo._fetch_rows(conn, filters, 1, limit)
            return fields, total, rows
        total, rows = repo.fetch_list_on(conn, filters, (1, limit))
        return fields, total, rows


def note_limit(workbook, total, exported):
    if total > exported:
        # Keep worksheet zero stable for existing imports while showing the notice in Excel.
        sheet = workbook.create_sheet("다운로드 안내")
        sheet.column_dimensions["A"].width = 95
        sheet["A1"] = f"검색 결과 {total:,}건 중 다운로드 한도에 따라 앞 {exported:,}건만 저장했습니다."
        sheet["A2"] = "전체 결과가 필요하면 검색 조건을 나누어 다시 다운로드하세요."
        workbook.active = sheet


def workbook_sheet(title, headers):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    sheet = Workbook().active
    sheet.title = title
    sheet.append(headers)
    font = Font(bold=True, color="FFFFFF")
    fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    align = Alignment(horizontal="center", vertical="center")
    for cell in sheet[1]:
        cell.font, cell.fill, cell.alignment = font, fill, align
    return sheet


def download_sheet(sheet, prefix, *, scale=1, total=None):
    for column in sheet.columns:
        width = max(len(str(cell.value)) for cell in column) + 2
        sheet.column_dimensions[column[0].column_letter].width = min(width * scale, 50)
    if total is not None:
        note_limit(sheet.parent, total, sheet.max_row - 1)
    output = io.BytesIO()
    sheet.parent.save(output)
    output.seek(0)
    return send_file(
        output, as_attachment=True,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        download_name=f"{prefix}_{get_korean_time():%Y%m%d_%H%M%S}.xlsx",
    )


_TITLES = {
    "follow_sop": "Follow SOP",
    "subcontract_approval": "도급승인",
    "subcontract_report": "도급신고",
    "safe_workplace": "Safe Workplace",
    "full_process": "Full Process",
}


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _included_groups(board, config, groups):
    """Keep each board's existing rule for explicit keys and implicit totals."""
    keys = config.get("include_keys") or []
    if keys and board in ("safe_workplace", "full_process"):
        return [key for key in keys if key in groups]
    if not keys and board == "full_process":
        keys = groups.keys()
    target = config.get("total_key") or "default"
    return [key for key in keys if key in groups and (groups[key].get("total_key") or "default") == target]


def _score(base, terms, counts):
    try:
        score = base
        for key, item_id, delta in terms:
            try:
                count = int(counts[key].get(item_id) or 0)
            except (TypeError, ValueError, OverflowError):
                count = 0
            score += count * float(delta or 0)
        return score
    except (TypeError, ValueError, OverflowError):
        return ""


def _display_value(board, display, key, kind, value):
    if isinstance(value, dict):
        return value.get("name", str(value)) if board == "full_process" else value.get("name") or str(value)
    if isinstance(value, list) and (kind == "list" or board == "safe_workplace"):
        if kind == "dropdown":
            mapped = (display(key, item) for item in value)
            return ", ".join(str(item) for item in mapped if item not in (None, ""))
        return json.dumps(value, ensure_ascii=False) if value else ""
    if board == "safe_workplace" and value in (None, ""):
        return ""
    return display(key, value) if kind == "dropdown" else value


def _dynamic_sheet(board, repo, columns, data, display):
    if board == "full_process":
        identifier, headers = "fullprocess_number", ["프로세스 번호", "작성일", "작성자"]
    elif board == "safe_workplace":
        identifier, headers = "safeplace_no", ["점검번호", "등록일", "작성자"]
    else:
        identifier, headers = repo.identifier_column, [repo.identifier_label, "등록일", "작성자"]

    # Compile the column layout and total formulas once, outside the data loop.
    groups = {c["column_key"]: _object(c.get("scoring_config"))
              for c in columns if c.get("column_type") == "scoring"}
    fields = []
    for col in columns:
        key, kind = col["column_key"], col.get("column_type")
        label = col.get("column_name", key)
        if kind == "scoring":
            for item in groups[key].get("items") or []:
                item_id = item.get("id")
                if item_id:
                    headers.append(f"{label} - {item.get('label') or item_id}")
                    fields.append((kind, key, item_id))
        elif kind == "score_total":
            config = _object(col.get("scoring_config"))
            terms = [(group, item.get("id"), item.get("per_unit_delta"))
                     for group in _included_groups(board, config, groups)
                     for item in groups[group].get("items") or []]
            headers.append(label)
            fields.append((kind, config.get("base_score", 100), terms))
        else:
            headers.append(label)
            fields.append((kind, key, None))

    sheet = workbook_sheet(_TITLES[board], headers)
    for row in data:
        record = dict(row)
        custom = _object(record.get("custom_data"))
        counts = {key: _object(custom.get(key)) for key in groups}
        values = [record.get(key, "") for key in (identifier, "created_at", "created_by")]
        for kind, key, detail in fields:
            if kind == "scoring":
                values.append(counts[key].get(detail, 0))
            elif kind == "score_total":
                values.append(_score(key, detail, counts))
            else:
                values.append(_display_value(board, display, key, kind, custom.get(key, "")))
        sheet.append(values)
    return sheet


def export_dynamic_board(controller, request, limit, db_path, enforce_permission):
    board = controller.config.board_type
    guard = enforce_permission(board.upper(), "view", response_type="json")
    if guard:
        return guard
    try:
        from common_mapping import export_mapper

        columns, row_count, rows = select_for_export(controller, request, limit)
        display = export_mapper(board, columns, db_path)
        sheet = _dynamic_sheet(board, controller.repository, columns, rows, display)
        return download_sheet(sheet, board, scale=1.2, total=row_count)
    except Exception as exc:
        logging.exception("%s 엑셀 다운로드 중 오류", board)
        return jsonify({"success": False, "message": str(exc)}), 500
