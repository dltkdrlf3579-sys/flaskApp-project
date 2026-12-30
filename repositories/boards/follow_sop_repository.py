"""Repository implementation for dynamic boards following the Follow SOP pattern."""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple

from werkzeug.datastructures import FileStorage

from db.upsert import insert_new
from repositories.common.board_submission import BoardSubmission, InvalidSubmission
from repositories.common.board_edit import detail_content, edit_post
from repositories.common.board_config import get_board_config
from repositories.common.board_repository import BoardRepository
from upload_utils import validate_uploaded_files
from id_generator import generate_followsop_number
from timezone_config import get_korean_time
from list_schema_utils import resolve_child_schema
from repositories.common.board_lists import BoardListEditorMixin


class DynamicBoardRepository(BoardListEditorMixin, BoardRepository):
    """Encapsulates database operations used by dynamic, section-driven boards."""

    board_type = "follow_sop"
    default_sections: List[Tuple[str, str, int]] = [
        ("basic_info", "기본정보", 1),
        ("work_info", "작업정보", 2),
        ("additional", "추가기입정보", 3),
    ]
    identifier_column = "work_req_no"
    identifier_label = "점검번호"
    created_at_label = "등록일"

    def __init__(self, db_path: str, board_type: Optional[str] = None) -> None:
        super().__init__(db_path)
        if board_type:
            self.board_type = board_type
        config = get_board_config(self.board_type)
        self.primary_table: str = config.get("primary_table", self.board_type)
        table_candidates = config.get("table_candidates") or ()
        self.table_candidates: Tuple[str, ...] = tuple(str(candidate) for candidate in table_candidates)
        self.section_table: str = config.get("section_table", f"{self.board_type}_sections")
        self.column_table: str = config.get("column_table", f"{self.board_type}_column_config")
        self.detail_table: str = config.get("detail_table", f"{self.board_type}_details")
        self.identifier_column = config.get("identifier_column", self.identifier_column)
        self.identifier_label = config.get("identifier_label", self.identifier_label)
        self.created_at_label = config.get("created_at_label", self.created_at_label)
        self.default_sections = list(config.get("default_sections", self.default_sections))
        self.display_name: str = config.get("display_name", self.board_type.replace("_", " ").title())
        generator = config.get("id_generator") or generate_followsop_number
        self.id_generator = generator if callable(generator) else generate_followsop_number
        self.log_prefix = f"[{self.board_type.upper()}]"

    def _generate_identifier(self, created_at_dt):
        try:
            return self.id_generator(self.db_path, created_at_dt)
        except TypeError:
            return self.id_generator(self.db_path)

    def _inline_options(self, column):
        return self._parse_inline_dropdown_options(
            column['column_key'], self._extract_inline_dropdown_source(column)
        )

    def _extract_inline_dropdown_source(self, column: Mapping[str, Any]):
        """Return the raw inline dropdown payload, if any."""
        raw = column.get('dropdown_options')
        if raw in (None, '', 'null', 'NULL'):
            raw = column.get('dropdown_values')
        return raw

    def _parse_inline_dropdown_options(
        self,
        column_key: str,
        raw_options,
    ) -> List[Dict[str, Any]]:
        """Build dropdown options from inline JSON/list definitions."""
        if raw_options in (None, '', [], {}):
            return []

        payload = raw_options
        if isinstance(payload, str):
            stripped = payload.strip()
            if not stripped:
                return []
            try:
                payload = json.loads(stripped)
            except Exception:
                candidates = [segment.strip() for segment in stripped.replace('\r', '\n').split('\n') if segment.strip()]
                if len(candidates) <= 1:
                    candidates = [segment.strip() for segment in stripped.split(',') if segment.strip()]
                if not candidates:
                    return []
                payload = candidates

        if isinstance(payload, dict):
            items: List[Dict[str, Any]] = []
            for idx, (code, value) in enumerate(payload.items()):
                option_code = str(code) if code is not None else f"{column_key.upper()}_{idx + 1:03d}"
                option_value = value
                if isinstance(option_value, (dict, list)):
                    option_value = json.dumps(option_value, ensure_ascii=False)
                if option_value in (None, ''):
                    option_value = option_code
                items.append({'code': option_code, 'value': str(option_value)})
            return items

        if isinstance(payload, (list, tuple, set)):
            result: List[Dict[str, Any]] = []
            for index, item in enumerate(list(payload)):
                option_code = None
                option_value = None
                if isinstance(item, dict):
                    option_code = (
                        item.get('code')
                        or item.get('option_code')
                        or item.get('key')
                        or item.get('value')
                    )
                    option_value = (
                        item.get('value')
                        or item.get('label')
                        or item.get('option_value')
                        or item.get('name')
                    )
                else:
                    option_value = item
                code = (
                    str(option_code)
                    if option_code not in (None, '')
                    else f"{column_key.upper()}_{index + 1:03d}"
                )
                value = option_value
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                if value in (None, ''):
                    value = code
                result.append({'code': code, 'value': str(value)})
            return result

        if isinstance(payload, (int, float)):
            payload = [payload]

        if isinstance(payload, str):
            tokens = [token.strip() for token in payload.replace('\r', '\n').split('\n') if token.strip()]
            if len(tokens) <= 1:
                tokens = [token.strip() for token in payload.split(',') if token.strip()]
            return [
                {'code': f"{column_key.upper()}_{idx + 1:03d}", 'value': token}
                for idx, token in enumerate(tokens)
            ]

        return []

    def _clean_custom_values(self, payload):
        """Normalize placeholder strings like 'None' to actual None."""
        if isinstance(payload, dict):
            cleaned: Dict[str, Any] = {}
            for key, value in payload.items():
                cleaned[key] = self._clean_custom_values(value)
            return cleaned

        if isinstance(payload, list):
            return [self._clean_custom_values(item) for item in payload]

        if isinstance(payload, str):
            stripped = payload.strip()
            if not stripped or stripped.lower() in ('none', 'null'):
                return None
            return stripped

        return payload

    def _coerce_display_values(self, payload):
        """Convert None/placeholder values to blanks for safer rendering."""
        if isinstance(payload, dict):
            return {
                key: self._coerce_display_values(value)
                for key, value in payload.items()
            }
        if isinstance(payload, list):
            return [self._coerce_display_values(item) for item in payload]
        if payload is None:
            return ''
        if isinstance(payload, str):
            stripped = payload.strip()
            if not stripped or stripped.lower() in ('none', 'null', 'undefined'):
                return ''
            return stripped
        if isinstance(payload, (int, float)):
            if isinstance(payload, float):
                if math.isnan(payload) or math.isinf(payload):
                    return ''
                if payload.is_integer():
                    return str(int(payload))
                text = format(payload, 'f').rstrip('0').rstrip('.')
                return text or '0'
            return str(payload)
        return payload

    # ------------------------------------------------------------------
    # List helpers

    def _load_list_columns(self, conn) -> Dict[str, Dict[str, Any]]:
        cursor = conn.cursor()
        try:
            cursor.execute(
                f"""
                SELECT *
                FROM {self.column_table}
                WHERE COALESCE(is_active, 1) = 1
                  AND COALESCE(is_deleted, 0) = 0
                  AND LOWER(COALESCE(column_type, '')) = 'list'
                ORDER BY column_order
                """
            )
            rows = [dict(row) for row in cursor.fetchall()]
        except Exception:
            logging.debug("%s list column lookup failed", self.log_prefix, exc_info=True)
            return {}

        return self._list_columns_by_key(rows)

    # ------------------------------------------------------------------
    # Detail / register context

    def fetch_detail_context(self, identifier: str, is_popup: bool) -> Dict[str, Any]:
        base_context = self.fetch_register_context(is_popup=False, existing_id=identifier)
        sections = base_context['sections']
        dynamic_columns = base_context['dynamic_columns']

        record: Dict[str, Any] = {}
        attachments: List[Dict[str, Any]] = []

        with self.connection() as conn:
            table = self._resolve_table_name(conn)
            cursor = conn.cursor()

            try:
                cursor.execute(
                    f"""
                    SELECT *
                    FROM {table}
                    WHERE {self.identifier_column} = %s
                      AND COALESCE(is_deleted, 0) = 0
                    """,
                    (identifier,),
                )
            except Exception as exc:
                logging.error("%s detail query failed: %s", self.log_prefix, exc)
                return {}

            row = cursor.fetchone()
            if not row:
                return {}
            record = dict(row)
            record = self._clean_custom_values(record)

            try:
                cursor.execute(
                    f"""
                    SELECT detailed_content
                    FROM {self.detail_table}
                    WHERE {self.identifier_column} = %s
                    """,
                    (identifier,),
                )
                detail_row = cursor.fetchone()
                detail_value = self._extract_detail_row_value(detail_row)

                if detail_value is not None:
                    if isinstance(detail_value, (dict, list)):
                        try:
                            record['detailed_content'] = json.dumps(detail_value, ensure_ascii=False)
                        except Exception:
                            record['detailed_content'] = str(detail_value)
                    else:
                        record['detailed_content'] = str(detail_value)
            except Exception:
                logging.debug("%s detail content lookup skipped", self.log_prefix, exc_info=True)

            try:
                from board_services import AttachmentService

                attachment_service = AttachmentService(self.board_type, self._db_path, conn)
                attachments = attachment_service.list(identifier)
            except Exception:
                logging.debug("%s attachment lookup skipped", self.log_prefix, exc_info=True)

        custom_data = self._normalise_custom_data(record.get('custom_data'))
        if custom_data:
            record.update(custom_data)
        record['custom_data'] = custom_data

        list_payloads = self._build_list_payloads(dynamic_columns, custom_data)
        if list_payloads:
            record['list_payloads'] = list_payloads

        display_record = self._coerce_display_values(record)
        display_custom_data = self._coerce_display_values(custom_data or {})
        detail_context = dict(base_context)
        detail_context.update({
            'record': display_record,
            'sop': display_record,
            'instruction': display_record,
            'custom_data': display_custom_data,
            'section_data': {},
            'attachments': attachments,
            self.identifier_column: identifier,
            'identifier_column': self.identifier_column,
            'identifier_value': identifier,
            'all_column_keys': [
                column.get('column_key')
                for column in dynamic_columns
                if column.get('column_key')
            ],
            'is_popup': is_popup,
        })
        if list_payloads:
            detail_context['list_payloads'] = list_payloads
        detail_context.setdefault(
            'feature_toggles',
            {'child_schema_renderer': self._is_child_schema_renderer_enabled()},
        )
        return detail_context

    def fetch_register_context(self, is_popup: bool, *, existing_id=None) -> Dict[str, Any]:
        sections, dynamic_columns = self.fetch_layout()
        renderer_enabled = self._is_child_schema_renderer_enabled()
        for column in dynamic_columns:
            if not isinstance(column, dict):
                continue
            if column.get('column_type') != 'list':
                continue
            schema, generated = resolve_child_schema(column, allow_generate=renderer_enabled)
            if schema is not None:
                column['child_schema'] = schema
            if generated:
                column['_child_schema_generated'] = True

        created_at_dt = get_korean_time()
        created_at = created_at_dt.strftime('%Y-%m-%d %H:%M:%S')
        identifier_value = existing_id if existing_id is not None else self._generate_identifier(created_at_dt)

        basic_fields = [
            {
                'column_key': self.identifier_column,
                'column_name': self.identifier_label,
                'column_type': 'text',
                'is_required': 1,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': identifier_value,
            },
            {
                'column_key': 'created_at',
                'column_name': self.created_at_label,
                'column_type': 'datetime',
                'is_required': 1,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': created_at,
            },
        ]

        basic_info_dynamic = [
            col
            for col in dynamic_columns
            if col.get('tab') == 'basic_info'
            and col.get('column_key') not in [self.identifier_column, 'created_at']
        ]
        basic_fields.extend(basic_info_dynamic)

        section_columns = {'basic_info': basic_fields}
        for section in sections:
            if section['section_key'] != 'basic_info':
                section_columns[section['section_key']] = [
                    col for col in dynamic_columns if col.get('tab') == section['section_key']
                ]

        basic_options = self._popup_options(dynamic_columns)

        today_date = get_korean_time().strftime('%Y-%m-%d')

        return {
            'dynamic_columns': dynamic_columns,
            'sections': sections,
            'section_columns': section_columns,
            'basic_options': basic_options,
            'today_date': today_date,
            'is_popup': is_popup,
            'identifier_column': self.identifier_column,
            'identifier_label': self.identifier_label,
            'identifier_value': identifier_value,
            'feature_toggles': {
                'child_schema_renderer': renderer_enabled,
            },
        }

    # ------------------------------------------------------------------
    # Detail content helpers

    def save_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')
        detailed_content = detail_content(data, '')

        try:
            submission = BoardSubmission.parse(data, self.identifier_column)
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400

        created_at_dt = get_korean_time()

        custom_data = self._clean_custom_values(custom_data)

        with self.connection() as conn:
            table = self._resolve_table_name(conn)
            table_columns = set(self._get_columns(conn, table))

            custom_data, list_errors = self._normalize_list_custom_data(conn, custom_data)
            if list_errors:
                try:
                    conn.rollback()
                except Exception:
                    logging.debug("%s rollback after list validation failed", self.log_prefix, exc_info=True)
                return {
                    'success': False,
                    'message': list_errors[0],
                    'errors': list_errors,
                }, 400

            identifier_value = self.id_generator(
                self._db_path, created_at_dt, cursor=conn.cursor(), table=table
            )
            if self.identifier_column in custom_data:
                custom_data[self.identifier_column] = identifier_value
            custom_data_json = json.dumps(custom_data, ensure_ascii=False)

            upsert_data: Dict[str, Any] = {
                self.identifier_column: identifier_value,
                'custom_data': custom_data_json,
            }

            actor_label = self._resolve_actor_label(data)

            if 'created_at' in table_columns:
                upsert_data['created_at'] = created_at_dt.strftime('%Y-%m-%d %H:%M:%S')
            if actor_label and 'created_by' in table_columns:
                upsert_data['created_by'] = actor_label
            if actor_label and 'updated_by' in table_columns:
                upsert_data['updated_by'] = actor_label
            if 'is_deleted' in table_columns:
                upsert_data['is_deleted'] = 0

            insert_new(conn, table, upsert_data)
            insert_new(conn, self.detail_table, {
                self.identifier_column: identifier_value,
                'detailed_content': detailed_content,
            })

            submission.save_attachments(
                conn, self._db_path, self.board_type, identifier_value, valid_files,
                actor_label or data.get('user_id'), editing=False,
            )
            conn.commit()

        return {
            'success': True,
            'message': f'{self.display_name}가 등록되었습니다.',
            self.identifier_column: identifier_value,
            'identifier_value': identifier_value,
        }, 200

    def update_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')

        identifier_value = (data.get(self.identifier_column) or '').strip()
        if not identifier_value:
            return {'success': False, 'message': f'{self.identifier_label}가 필요합니다.'}, 400

        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400

        try:
            submission = BoardSubmission.parse(data, self.identifier_column)
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        custom_data = self._clean_custom_values(custom_data)
        with self.connection() as conn:
            detailed_content = detail_content(data)
            table = self._resolve_table_name(conn)
            table_columns = set(self._get_columns(conn, table))

            custom_data, list_errors = self._normalize_list_custom_data(conn, custom_data)
            if list_errors:
                try:
                    conn.rollback()
                except Exception:
                    logging.debug("%s rollback after list validation failed (update)", self.log_prefix, exc_info=True)
                return {
                    'success': False,
                    'message': list_errors[0],
                    'errors': list_errors,
                }, 400

            actor_label = self._resolve_actor_label(data)
            if not edit_post(
                conn, table, table_columns, self.identifier_column, identifier_value, custom_data,
                actor_label, detail_table=self.detail_table,
                detail_columns=self._get_columns(conn, self.detail_table),
                content=detailed_content, fallback_creator=True,
            ):
                return {'success': False, 'message': '수정할 게시글을 찾을 수 없습니다.'}, 404

            submission.save_attachments(
                conn, self._db_path, self.board_type, identifier_value, valid_files,
                actor_label or data.get('user_id'), editing=True,
            )
            conn.commit()

        return {
            'success': True,
            'message': f'{self.display_name}가 수정되었습니다.',
            self.identifier_column: identifier_value,
            'identifier_value': identifier_value,
        }, 200


class FollowSopRepository(DynamicBoardRepository):
    """Backwards-compatible repository for the Follow SOP board."""

    board_type = "follow_sop"
