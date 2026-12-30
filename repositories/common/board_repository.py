"""Shared PostgreSQL access for the five dynamic boards with company search."""
from __future__ import annotations

import json
from contextlib import closing
from typing import Any, Dict, List, Mapping, Tuple

from db.schema import quote_identifier
from repositories.common.board_edit import board_columns
from db_connection import get_db_connection
from repositories.common.board_layout_repository import BoardLayoutMixin


class BoardRepository(BoardLayoutMixin):
    primary_company_key = "company_name_1cha"
    identifier_column = None

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._resolved_table = None
        self._columns_cache = {}

    def connection(self):
        return closing(get_db_connection(self._db_path))

    @property
    def db_path(self) -> str:
        return self._db_path

    def _resolve_actor_label(self, data: Mapping[str, Any]) -> str:
        """Best-effort resolver for the current actor based on request payload."""
        def _extract(keys):
            for key in keys:
                value = data.get(key)
                if value not in (None, ''):
                    return str(value)
            return ''

        primary = _extract(('updated_by', 'created_by', 'actor_label'))
        if primary:
            return primary

        user_name = _extract(('user_name',))
        emp_id = _extract(('user_id', 'emp_id', 'userid'))
        login_id = _extract(('login_id', 'user_id'))

        if user_name and emp_id:
            return f"{user_name}/{emp_id}"
        if user_name:
            return user_name
        if emp_id:
            return emp_id
        if login_id:
            return login_id
        return 'SYSTEM'

    def _table_exists(self, conn, table_name: str) -> bool:
        return conn.execute("SELECT to_regclass(%s) AS t", (table_name,)).fetchone()["t"] is not None

    def _resolve_table_name(self, conn) -> str:
        if self._resolved_table:
            return self._resolved_table

        candidates = [self.primary_table]
        candidates.extend(self.table_candidates)
        for candidate in candidates:
            if self._table_exists(conn, candidate):
                self._resolved_table = candidate
                return candidate

        raise RuntimeError(f"Cannot resolve board table {self.primary_table}")

    def _first_value(self, row, default=None):
        if row is None:
            return default
        if isinstance(row, dict):
            try:
                return next(iter(row.values()))
            except StopIteration:
                return default
        if isinstance(row, (list, tuple)):
            return row[0] if row else default
        if hasattr(row, '__getitem__') and not isinstance(row, (str, bytes)):
            try:
                return row[0]
            except Exception:
                pass
        if hasattr(row, 'values'):
            try:
                values = list(row.values())
                return values[0] if values else default
            except Exception:
                pass
        return row

    def _get_columns(self, conn, table_name: str) -> List[str]:
        return board_columns(conn, self._columns_cache, table_name, self.identifier_column)

    def _popup_options(self, columns):
        from board_services import CodeService

        dropdowns = [col for col in columns
                     if col.get('column_type') == 'dropdown' and col.get('column_key')]
        if not dropdowns:
            return {}
        with self.connection() as conn:
            grouped = CodeService(self.board_type, self.db_path).popup_options(
                (col['column_key'] for col in dropdowns), connection=conn
            )
        result = {}
        for column in dropdowns:
            key = column['column_key']
            options = grouped[key] or self._inline_options(column)
            if options:
                result[key] = column['dropdown_options_mapped'] = options
        return result

    def _inline_options(self, column):
        return []

    @staticmethod
    def _extract_detail_row_value(row):
        if row is None:
            return None
        if isinstance(row, dict):
            return row.get('detailed_content')
        try:
            return row['detailed_content']
        except (TypeError, KeyError):
            try:
                return row[0]
            except Exception:
                return None

    def _normalise_custom_data(self, value) -> Dict[str, Any]:
        if isinstance(value, dict):
            return self._clean_custom_values(value)
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return {}
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    return self._clean_custom_values(parsed)
            except Exception:
                return {}
            return {}
        if hasattr(value, 'items'):
            try:
                return dict(value)
            except Exception:
                pass
        return {}

    def _secondary_order(self, columns):
        return self.identifier_column

    def _list_conditions(self, filters, columns):
        conditions = ["COALESCE(s.is_deleted, 0) = 0"]
        params = []
        for field, primary_key, direct in (
            ("company_name", self.primary_company_key, "primary_company"),
            ("business_number", self.primary_company_key + "_bizno", "primary_business_number"),
        ):
            value = (filters.get(field) or "").strip()
            if not value:
                continue
            # Only the search value comes from the request.
            matches = [f"(s.custom_data->>'{key}') ILIKE %s" for key in (field, primary_key)]
            matches.extend(f"COALESCE(s.{quote_identifier(col)}, '') ILIKE %s"
                           for col in (field, direct) if col in columns)
            conditions.append("(" + " OR ".join(matches) + ")")
            params.extend([f"%{value}%"] * len(matches))
        return " AND ".join(conditions), params

    def fetch_list(
        self, filters: Mapping[str, Any], pagination: Tuple[int, int],
    ) -> Tuple[int, List[Dict[str, Any]]]:
        with self.connection() as conn:
            return self.fetch_list_on(conn, filters, pagination)

    def fetch_list_on(self, conn, filters, pagination):
        """Exports reuse the connection already reading the column layout."""
        page, per_page = pagination
        table = self._resolve_table_name(conn)
        columns = set(self._get_columns(conn, table))
        where, params = self._list_conditions(filters, columns)
        source = f"FROM {quote_identifier(table)} s WHERE {where}"
        order = "s.created_at DESC"
        secondary = self._secondary_order(columns)
        if secondary:
            order += f", s.{quote_identifier(secondary)} DESC"
        cursor = conn.cursor()
        cursor.execute(f"SELECT COUNT(*) {source}", params)
        total = int(self._first_value(cursor.fetchone(), 0) or 0)
        cursor.execute(
            f"SELECT s.* {source} ORDER BY {order} LIMIT %s OFFSET %s",
            [*params, per_page, (page - 1) * per_page],
        )
        return total, [dict(row) for row in cursor.fetchall()]
