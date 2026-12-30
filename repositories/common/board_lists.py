"""Dynamic list rows shared by the accident, instruction and SOP forms."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from list_schema_utils import deserialize_list_rows, resolve_child_schema


class BoardListDisplayMixin:
    """Give the form both its original JSON and its normalized display rows."""

    def _build_list_payloads(
        self,
        dynamic_columns: Iterable[Mapping[str, Any]],
        custom_data: Optional[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        if not isinstance(custom_data, Mapping):
            return {}
        payloads: Dict[str, Any] = {}
        for column in dynamic_columns or []:
            if not column or column.get('column_type') != 'list':
                continue
            key = column.get('column_key')
            if not key:
                continue

            schema, generated = resolve_child_schema(column)
            if schema is not None:
                column['child_schema'] = schema
            if generated:
                column['_child_schema_generated'] = True

            raw_value = custom_data.get(key)
            info = deserialize_list_rows(column, column.get('child_schema'), raw_value)
            payloads[key] = {
                'raw': self._ensure_raw_json(raw_value),
                'rows': info.get('rows', []),
                'raw_list': info.get('raw', []),
                'schema': column.get('child_schema'),
                'preset': info.get('preset'),
                'warnings': info.get('warnings', []),
                'errors': info.get('errors', []),
                'generated_schema': bool(column.get('_child_schema_generated')),
            }
        return payloads

    @staticmethod
    def _ensure_raw_json(value: Any) -> str:
        if value is None:
            return '[]'
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return '[]'

    @staticmethod
    def _is_child_schema_renderer_enabled() -> bool:
        flag = os.getenv('USE_CHILD_SCHEMA_RENDERER', '')
        if flag:
            return flag.lower() in {'1', 'true', 'y', 'yes'}
        # 기본값은 활성화
        return True


class BoardListEditorMixin(BoardListDisplayMixin):
    """Repositories supply the active list columns for their own board."""

    @staticmethod
    def _list_columns_by_key(rows):
        list_columns: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            key = row.get('column_key')
            if not key:
                continue
            schema, generated = resolve_child_schema(row)
            if schema is not None:
                row['child_schema'] = schema
            if generated:
                row['_child_schema_generated'] = True
            list_columns[key] = row
        return list_columns

    def _normalize_list_custom_data(
        self,
        conn,
        custom_data: Optional[Mapping[str, Any]],
    ) -> Tuple[Dict[str, Any], List[str]]:
        if not custom_data or not isinstance(custom_data, Mapping):
            return {}, []

        normalized: Dict[str, Any] = dict(custom_data)
        errors: List[str] = []

        list_columns = self._load_list_columns(conn)
        if not list_columns:
            return normalized, errors

        for key, column in list_columns.items():
            if key not in custom_data:
                continue

            label = column.get('column_name') or key
            raw_value = custom_data.get(key)

            if raw_value in (None, '', []):
                normalized[key] = []
                continue

            if isinstance(raw_value, str):
                stripped = raw_value.strip()
                if not stripped:
                    normalized[key] = []
                    continue
                try:
                    parsed_value = json.loads(stripped)
                except json.JSONDecodeError:
                    errors.append(f"[{label}] JSON 형식이 올바르지 않습니다.")
                    normalized[key] = []
                    continue
                raw_list = parsed_value
            else:
                raw_list = raw_value

            if not isinstance(raw_list, list):
                errors.append(f"[{label}] 리스트 형식의 데이터를 기대합니다.")
                normalized[key] = []
                continue

            info = deserialize_list_rows(column, column.get('child_schema'), raw_list)

            for warning in info.get('warnings') or []:
                errors.append(f"[{label}] {warning}")

            for row_error in info.get('errors') or []:
                row_index = row_error.get('row')
                messages = row_error.get('messages') or []
                for message in messages:
                    if row_index is None:
                        errors.append(f"[{label}] {message}")
                    else:
                        errors.append(f"[{label}] 행 {row_index + 1}: {message}")

            normalized[key] = info.get('rows', raw_list)

        return normalized, errors
