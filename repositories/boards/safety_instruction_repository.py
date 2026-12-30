"""Repository implementation for the Safety Instruction board."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from werkzeug.datastructures import FileStorage

from db_connection import get_db_connection
from repositories.common.board_edit import detail_content, board_columns, edit_post, require_columns
from db.upsert import insert_new
from repositories.common.board_submission import BoardSubmission, InvalidSubmission
from id_generator import next_number
from upload_utils import validate_uploaded_files
from utils.pagination import Pagination
from utils.sql_filters import sql_is_active_true, sql_is_deleted_false
from column_utils import normalize_column_types
from repositories.common.board_lists import BoardListEditorMixin
from section_service import SectionConfigService
from timezone_config import get_korean_time


class SafetyInstructionRepository(BoardListEditorMixin):
    """Encapsulates database operations for safety instruction board."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._columns_cache: Dict[str, List[str]] = {}

    @property
    def db_path(self) -> str:
        return self._db_path

    # ------------------------------------------------------------------
    # Connection helper

    @contextmanager
    def connection(self):
        conn = get_db_connection(self._db_path)
        try:
            yield conn
        finally:
            conn.close()

    def _resolve_actor_label(self, data: Mapping[str, Any]) -> str:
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

    # ------------------------------------------------------------------
    # Metadata helpers

    def _get_table_columns(self, conn, table_name: str) -> List[str]:
        return board_columns(conn, self._columns_cache, table_name, 'issue_number')

    def _deserialize_custom_data(self, value: Any) -> Dict[str, Any]:
        """Normalize stored custom_data into a plain dict."""
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return {}
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                logging.debug("[SAFETY_INSTRUCTION] custom_data deserialize failed", exc_info=True)
        elif hasattr(value, 'items'):
            try:
                return dict(value)
            except Exception:
                logging.debug("[SAFETY_INSTRUCTION] custom_data mapping coercion failed", exc_info=True)
        return {}

    # ------------------------------------------------------------------
    # List context

    def fetch_list_context(
        self,
        filters: Mapping[str, Any],
        pagination: Tuple[int, int],
    ) -> Dict[str, Any]:
        from common_mapping import smart_apply_mappings

        page, per_page = pagination

        with self.connection() as conn:
            sections = self._load_sections(conn)
            dynamic_columns = normalize_column_types(self._load_dynamic_columns(conn))
            self._attach_list_child_schemas(conn, dynamic_columns)
            section_columns = self._build_section_columns(dynamic_columns, sections)

            total_count, items = self._fetch_rows(conn, filters, page, per_page)
            items = self._process_rows(items, dynamic_columns, total_count, page, per_page)

            try:
                items = smart_apply_mappings(items, 'safety_instruction', dynamic_columns, self.db_path)
            except Exception as exc:
                logging.error(f"[SAFETY INSTRUCTION] mapping error: {exc}")

            pagination_obj = Pagination(page, per_page, total_count)

            return {
                'safety_instructions': items,
                'dynamic_columns': dynamic_columns,
                'sections': sections,
                'section_columns': section_columns,
                'pagination': pagination_obj,
                'search_params': dict(filters),
                'filters': dict(filters),
                'total_count': total_count,
            }

    # ------------------------------------------------------------------
    # Detail context

    def fetch_detail_context(self, issue_number: str, is_popup: bool) -> Dict[str, Any]:
        with self.connection() as conn:
            sections = self._load_sections(conn)
            dynamic_columns = normalize_column_types(self._load_dynamic_columns(conn))
            self._attach_list_child_schemas(conn, dynamic_columns)
            section_columns = self._build_section_columns(dynamic_columns, sections)
            basic_options = self._load_basic_options(conn)

            instruction = self._load_instruction(conn, issue_number)
            if not instruction:
                return {}

            attachments = self._load_attachments(conn, issue_number)
            custom_data = instruction.get('custom_data', {}) or {}
            list_payloads = self._build_list_payloads(dynamic_columns, custom_data)

            context = {
                'instruction': instruction,
                'custom_data': custom_data,
                'sections': sections,
                'section_columns': section_columns,
                'attachments': attachments,
                'basic_options': basic_options,
                'is_popup': is_popup,
                'feature_toggles': {
                    'child_schema_renderer': self._is_child_schema_renderer_enabled(),
                },
            }
            if list_payloads:
                context['list_payloads'] = list_payloads

            return context

    # ------------------------------------------------------------------
    # Register context

    def fetch_register_context(self, is_popup: bool) -> Dict[str, Any]:
        with self.connection() as conn:
            dynamic_columns = normalize_column_types(self._load_dynamic_columns(conn))
            sections = self._load_sections(conn)
            self._attach_list_child_schemas(conn, dynamic_columns)
            section_columns = self._build_section_columns(dynamic_columns, sections)
            basic_options = self._load_basic_options(conn)

            today_date = get_korean_time().strftime('%Y-%m-%d')

            return {
                'dynamic_columns': dynamic_columns,
                'sections': sections,
                'section_columns': section_columns,
                'basic_info_columns': section_columns.get('basic_info', []),
                'violation_info_columns': section_columns.get('violation_info', []),
                'additional_columns': section_columns.get('additional', []),
                'basic_options': basic_options,
                'today_date': today_date,
                'is_popup': is_popup,
                'feature_toggles': {
                    'child_schema_renderer': self._is_child_schema_renderer_enabled(),
                },
            }

    # ------------------------------------------------------------------
    # Save / Update

    def save_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')
        actor_label = self._resolve_actor_label(data)
        try:
            submission = BoardSubmission.parse(data, 'issue_number')
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400

        with self.connection() as conn:
            normalized_custom_data, list_errors = self._normalize_list_custom_data(conn, custom_data)
            if list_errors:
                try:
                    conn.rollback()
                except Exception:
                    logging.debug("[SAFETY_INSTRUCTION] rollback after list validation failed", exc_info=True)
                return {
                    'success': False,
                    'message': list_errors[0],
                    'errors': list_errors,
                }, 400

            issue_number = next_number(conn.cursor(), "safety_instructions", "issue_number",
                                       get_korean_time().strftime("%Y-%m-"), 2)
            payload = self._prepare_save_payload(request, issue_number, normalized_custom_data)

            table_columns = set(self._get_table_columns(conn, 'safety_instructions'))
            require_columns(table_columns, 'safety_instructions', 'issue_number', 'custom_data')
            filtered_payload = {
                key: value for key, value in payload.items() if key in table_columns
            }

            insert_new(conn, 'safety_instructions', filtered_payload)

            detail_columns = set(self._get_table_columns(conn, 'safety_instruction_details'))
            require_columns(detail_columns, 'safety_instruction_details', 'issue_number', 'detailed_content')
            detail_payload = {
                'issue_number': issue_number,
                'detailed_content': request.form.get('detailed_content', ''),
                'updated_at': None,
            }
            detail_payload = {
                key: value for key, value in detail_payload.items() if key in detail_columns
            }
            if detail_payload:
                insert_new(conn, 'safety_instruction_details', detail_payload)

            submission.save_attachments(
                conn, self._db_path, 'safety_instruction', issue_number, valid_files,
                actor_label or data.get('user_id'), editing=False,
            )
            conn.commit()

        return {
            'success': True,
            'issue_number': issue_number,
            'message': '환경안전 지시서가 등록되었습니다.',
        }, 200

    def update_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')
        actor_label = self._resolve_actor_label(data)
        issue_number = data.get('issue_number')
        if not issue_number:
            return {'success': False, 'message': '발부번호가 필요합니다.'}, 400
        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400
        detailed_content = detail_content(data)
        try:
            submission = BoardSubmission.parse(data, 'issue_number')
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        with self.connection() as conn:
            normalized_custom_data, list_errors = self._normalize_list_custom_data(conn, custom_data)
            if list_errors:
                try:
                    conn.rollback()
                except Exception:
                    logging.debug("[SAFETY_INSTRUCTION] rollback after list validation failed (update)", exc_info=True)
                return {
                    'success': False,
                    'message': list_errors[0],
                    'errors': list_errors,
                }, 400
            custom_data = normalized_custom_data

            if not edit_post(
                conn, 'safety_instructions', self._get_table_columns(conn, 'safety_instructions'),
                'issue_number', issue_number, custom_data,
                actor_label or data.get('user_id', 'system'),
                detail_table='safety_instruction_details',
                detail_columns=self._get_table_columns(conn, 'safety_instruction_details'),
                content=detailed_content,
            ):
                return {'success': False, 'message': '수정할 게시글을 찾을 수 없습니다.'}, 404

            submission.save_attachments(
                conn, self._db_path, 'safety_instruction', issue_number, valid_files,
                actor_label or data.get('user_id'), editing=True,
            )
            conn.commit()
        return {'success': True, 'message': '환경안전 지시서가 수정되었습니다.'}

    # ------------------------------------------------------------------
    # Internal helpers (list)

    def _load_list_columns(self, conn) -> Dict[str, Dict[str, Any]]:
        cursor = None
        try:
            cursor = conn.cursor()
            where_active = sql_is_active_true('is_active', conn)
            where_deleted = sql_is_deleted_false('is_deleted', conn)
            cursor.execute(
                f"""
                SELECT *
                FROM safety_instruction_column_config
                WHERE {where_active}
                  AND {where_deleted}
                  AND LOWER(COALESCE(column_type, '')) = 'list'
                ORDER BY column_order
                """
            )
            rows = [dict(row) for row in cursor.fetchall()]
        except Exception:
            logging.debug("[SAFETY_INSTRUCTION] list column lookup failed", exc_info=True)
            return {}
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass

        return self._list_columns_by_key(rows)

    def _attach_list_child_schemas(
        self,
        conn,
        dynamic_columns: Iterable[Dict[str, Any]],
    ) -> None:
        if not dynamic_columns:
            return
        list_columns = self._load_list_columns(conn)
        if not list_columns:
            return
        for column in dynamic_columns:
            if not column:
                continue
            key = column.get('column_key')
            if not key:
                continue
            info = list_columns.get(key)
            if not info:
                continue
            if info.get('child_schema') is not None:
                column['child_schema'] = info['child_schema']
            if '_child_schema_generated' in info:
                column['_child_schema_generated'] = info['_child_schema_generated']

    def _load_sections(self, conn) -> List[Dict[str, Any]]:
        try:
            where_active = sql_is_active_true('is_active', conn)
            where_deleted = sql_is_deleted_false('is_deleted', conn)
            rows = conn.execute(
                f"""
                SELECT *
                FROM safety_instruction_sections
                WHERE {where_active}
                  AND {where_deleted}
                ORDER BY section_order
                """
            ).fetchall()
            sections = [dict(row) for row in rows]
        except Exception:
            section_service = SectionConfigService('safety_instruction', self.db_path)
            sections = section_service.get_sections()

        if not sections:
            sections = [
                {'section_key': 'basic_info', 'section_name': '기본정보', 'section_order': 1},
                {'section_key': 'violation_info', 'section_name': '위반정보', 'section_order': 2},
                {'section_key': 'additional', 'section_name': '추가기입정보', 'section_order': 3},
            ]

        return sections

    def _load_dynamic_columns(self, conn) -> List[Dict[str, Any]]:
        where_active = sql_is_active_true('is_active', conn)
        where_deleted = sql_is_deleted_false('is_deleted', conn)
        rows = conn.execute(
            f"""
            SELECT *
            FROM safety_instruction_column_config
            WHERE {where_active}
              AND {where_deleted}
            ORDER BY column_order
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def _build_section_columns(
        self,
        dynamic_columns: Iterable[Dict[str, Any]],
        sections: Iterable[Mapping[str, Any]],
    ) -> Dict[str, List[Dict[str, Any]]]:
        return {
            section['section_key']: [
                column
                for column in dynamic_columns
                if column.get('tab') == section['section_key']
                and column.get('column_key') not in ['detailed_content']
            ]
            for section in sections
        }

    def _fetch_rows(
        self,
        conn,
        filters: Mapping[str, Any],
        page: int,
        per_page: int,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        table_name = 'safety_instructions'
        table_columns = set(self._get_table_columns(conn, table_name))
        where_deleted = sql_is_deleted_false('is_deleted', conn)
        query = f"SELECT * FROM {table_name} WHERE {where_deleted}"
        params: List[Any] = []

        if filters.get('company_name'):
            query += " AND (primary_company LIKE %s OR subcontractor LIKE %s)"
            params.extend([
                f"%{filters['company_name']}%",
                f"%{filters['company_name']}%",
            ])

        if filters.get('business_number'):
            query += " AND (primary_business_number LIKE %s OR subcontractor_business_number LIKE %s)"
            params.extend([
                f"%{filters['business_number']}%",
                f"%{filters['business_number']}%",
            ])

        if filters.get('violation_date_from'):
            query += " AND (custom_data->>'violation_date') >= %s"
            params.append(filters['violation_date_from'])

        if filters.get('violation_date_to'):
            query += " AND (custom_data->>'violation_date') <= %s"
            params.append(filters['violation_date_to'])

        count_query = f"SELECT COUNT(*) FROM ({query}) AS total"
        count_row = conn.execute(count_query, params).fetchone()
        if count_row is None:
            total_count = 0
        else:
            try:
                total_count = int(count_row[0])
            except Exception:
                try:
                    total_count = int(next(iter(count_row.values())))
                except Exception:
                    total_count = 0

        offset = (page - 1) * per_page

        has_created_at = 'created_at' in table_columns
        has_violation_date = 'violation_date' in table_columns

        if has_created_at:
            order_clause = " ORDER BY created_at DESC NULLS LAST, issue_number DESC"
        elif has_violation_date:
            order_clause = " ORDER BY violation_date DESC NULLS LAST, issue_number DESC"
        else:
            order_clause = (
                " ORDER BY (custom_data->>'violation_date') DESC NULLS LAST, issue_number DESC"
            )
        query += f"{order_clause} LIMIT %s OFFSET %s"
        items = conn.execute(query, (*params, per_page, offset)).fetchall()
        return total_count, [dict(row) for row in items]

    def _process_rows(
        self,
        items: List[Dict[str, Any]],
        dynamic_columns: List[Dict[str, Any]],
        total_count: int,
        page: int,
        per_page: int,
    ) -> List[Dict[str, Any]]:
        offset = (page - 1) * per_page

        for idx, item in enumerate(items):
            item['no'] = total_count - offset - idx
            custom_data = self._deserialize_custom_data(item.get('custom_data'))
            item['custom_data'] = custom_data

            if custom_data:
                for key, value in custom_data.items():
                    if key not in item or item[key] in (None, '', 'null'):
                        item[key] = value

        return items

    def _load_instruction(self, conn, issue_number: str) -> Optional[Dict[str, Any]]:
        where_deleted = sql_is_deleted_false('is_deleted', conn)
        row = conn.execute(
            f"""
            SELECT *
            FROM safety_instructions
            WHERE issue_number = %s
              AND {where_deleted}
            """,
            (issue_number,),
        ).fetchone()
        if not row:
            return None

        instruction = dict(row)
        custom_raw = instruction.get('custom_data')
        if custom_raw:
            try:
                if isinstance(custom_raw, dict):
                    instruction['custom_data'] = custom_raw
                else:
                    instruction['custom_data'] = json.loads(custom_raw) if custom_raw else {}
            except Exception:
                instruction['custom_data'] = {}
        else:
            instruction['custom_data'] = {}

        detailed_row = conn.execute(
            """
            SELECT detailed_content
            FROM safety_instruction_details
            WHERE issue_number = %s
            """,
            (issue_number,),
        ).fetchone()
        if detailed_row and detailed_row[0]:
            instruction['detailed_content'] = detailed_row[0]
        else:
            instruction['detailed_content'] = ''

        return instruction

    def _load_attachments(self, conn, issue_number: str):
        from board_services import AttachmentService

        try:
            service = AttachmentService('safety_instruction', self.db_path, conn)
            return service.list(issue_number)
        except Exception:
            return []

    def _load_basic_options(self, conn):
        from board_services import CodeService

        code_service = CodeService('safety_instruction', self.db_path)
        basic_fields = ['discipline_type', 'accident_type', 'accident_grade', 'safety_violation_grade']

        options = {}
        for field, codes in code_service.list_many(basic_fields).items():
            if codes and 'option_code' in codes[0]:
                codes = [{'code': c['option_code'], 'value': c['option_value']} for c in codes]
            options[field] = codes
        return options

    def _prepare_save_payload(self, request, issue_number, custom_data_override=None):
        form = request.form
        if custom_data_override is not None:
            custom_data = dict(custom_data_override)
        else:
            custom_data_raw = form.get('custom_data', '{}')
            try:
                custom_data = json.loads(custom_data_raw) if isinstance(custom_data_raw, str) else custom_data_raw
            except Exception:
                custom_data = {}

        if 'issue_number' in custom_data:
            custom_data['issue_number'] = issue_number

        def pick(*keys, default=''):
            for key in keys:
                if not key:
                    continue
                value = custom_data.get(key)
                if value not in (None, ''):
                    return value
                value = form.get(key)
                if value not in (None, ''):
                    return value
            return default

        actor_label = self._resolve_actor_label(form)
        timestamp = get_korean_time().strftime('%Y-%m-%d %H:%M:%S')

        payload = {
            'issue_number': issue_number,
            'issuer': pick('issuer'),
            'issuer_department': pick('issuer_department', 'department'),
            'classification': pick('classification'),
            'employment_type': pick('employment_type'),
            'primary_company': pick('primary_company', 'company_name'),
            'primary_business_number': pick('primary_business_number', 'business_number'),
            'subcontractor': pick('subcontractor', 'subcontractor_name'),
            'subcontractor_business_number': pick('subcontractor_business_number', 'subcontractor_bizno', 'subcontractor_business_number'),
            'disciplined_person': pick('disciplined_person'),
            'gbm': pick('gbm'),
            'business_division': pick('business_division'),
            'team': pick('team'),
            'department': pick('department'),
            'violation_date': pick('violation_date'),
            'discipline_date': pick('discipline_date'),
            'discipline_department': pick('discipline_department'),
            'discipline_type': pick('discipline_type'),
            'accident_type': pick('accident_type'),
            'accident_grade': pick('accident_grade'),
            'safety_violation_grade': pick('safety_violation_grade'),
            'violation_type': pick('violation_type'),
            'custom_data': json.dumps(custom_data, ensure_ascii=False),
            'created_at': timestamp,
            'updated_at': timestamp,
        }
        if actor_label:
            payload['created_by'] = actor_label
            payload['updated_by'] = actor_label

        return payload
