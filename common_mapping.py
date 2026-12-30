"""
공통 매핑 모듈
모든 게시판에서 코드값을 라벨로 변환하는 공통 함수
"""
import json
import logging
from board_services import CodeService

_EXCLUDED = {
    'id', 'no', 'created_at', 'updated_at', 'custom_data',
    'is_deleted', 'synced_at', 'detailed_content', 'accident_number',
    'request_number', 'issue_number', 'business_number', 'custom_mapped',
    'accident_name', 'company_name', 'requester_name', 'requester_department',
    'change_reason', 'current_value', 'new_value', 'violation_content',
    'accident_content', 'accident_date', 'report_date', 'violation_date',
    'discipline_date', 'access_ban_start_date', 'access_ban_end_date',
    'period', 'penalty_points', 'disciplined_person_id', 'issuer',
    'issuer_department', 'primary_company', 'primary_business_number',
    'subcontractor', 'subcontractor_business_number', 'disciplined_person',
    'gbm', 'business_division', 'team', 'department', 'day_of_week',
    'location_detail'
}


def _display(value, mapping):
    if value is None or value == "":
        return "-"
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, list):
                value = decoded
        except ValueError:
            pass
    if isinstance(value, list):
        return ", ".join(str(mapping.get(str(v), v)) for v in value if v is not None and v != "") or "-"
    return mapping.get(str(value), value)


def _lookup(board_type, db_path, keys):
    """Share interpretation of ordinary rows and legacy JSON option arrays."""
    try:
        groups = CodeService(board_type, db_path).display_options(keys)
    except Exception:
        logging.exception("게시판 코드표 조회 실패 board=%s", board_type)
        return {}
    return {key: {str(row["code"]): row["value"] for row in rows}
            for key, rows in groups.items() if rows}


def smart_apply_mappings(data_list, board_type, dynamic_columns, db_path):
    """One snapshot per call for primary labels and flattened dynamic fields."""
    if not data_list:
        return data_list
    types = {c["column_key"]: c.get("column_type") for c in dynamic_columns or [] if c.get("column_key")}
    dropdowns = {key for key, kind in types.items() if kind == "dropdown"}
    keys = {key for row in data_list for key in row.keys()
            if key not in _EXCLUDED and not key.endswith("_label")}
    mappings = _lookup(board_type, db_path, keys | dropdowns)
    for item in data_list:
        for field, mapping in mappings.items():
            item[field + "_label"] = _display(item.get(field), mapping)
        custom = {}
        for key in types:
            value = item.get(key)
            if key in dropdowns:
                display = _display(value, mappings.get(key, {}))
                if value is not None and value != "" and value != []:
                    item[key] = display
                custom[key] = display
            else:
                custom[key] = "-" if value is None or value == "" or value == [] else value
        item["custom_mapped"] = custom
    return data_list


def export_mapper(board_type, columns, db_path, extra=()):
    """Resolve spreadsheet dropdown values once per export."""
    keys = {c["column_key"] for c in columns if c.get("column_type") == "dropdown"}
    by_key = _lookup(board_type, db_path, keys.union(extra))

    def display(key, value):
        if value is None or value == "" or value == []:
            return ""
        return _display(value, by_key.get(key, {}))

    return display
