"""Repository implementation for the Full Process board."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

import json
import logging

from werkzeug.datastructures import FileStorage

from db.upsert import insert_new
from repositories.common.board_submission import BoardSubmission, InvalidSubmission
from repositories.common.board_edit import detail_content, edit_post
from repositories.common.board_repository import BoardRepository
from upload_utils import validate_uploaded_files
from id_generator import generate_fullprocess_number
from timezone_config import get_korean_time


class FullProcessRepository(BoardRepository):
    """Encapsulates database operations used by the Full Process controller."""

    board_type = primary_table = "full_process"
    table_candidates = ("full_process_cache", "fullprocess_cache")
    primary_company_key = "company_1cha"
    identifier_column = "fullprocess_number"

    def _secondary_order(self, columns):
        # Keep the existing created_at-only ordering for this board.
        return None

    def _clean_custom_values(self, payload):
        """Normalize placeholder strings like 'None' to actual None."""
        if not isinstance(payload, dict):
            return payload
        cleaned = {}
        for key, value in payload.items():
            if isinstance(value, str):
                stripped = value.strip()
                if stripped.lower() in ('none', 'null'):
                    cleaned[key] = None
                elif stripped == '':
                    cleaned[key] = None
                else:
                    cleaned[key] = stripped
            elif isinstance(value, dict):
                cleaned[key] = self._clean_custom_values(value)
            else:
                cleaned[key] = value
        return cleaned

    # ------------------------------------------------------------------
    # Scoring helpers

    def _extract_total_score_value(self, value: Any) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Return a printable total_score and optional meta map."""

        meta: Optional[Dict[str, Any]] = None

        if value is None:
            return None, None

        if isinstance(value, (int, float)):
            return str(value), None

        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return '', None
            try:
                parsed = json.loads(stripped)
            except Exception:
                return stripped, None

            if isinstance(parsed, (int, float)):
                return str(parsed), None

            if isinstance(parsed, dict):
                meta = parsed
                total = parsed.get('total')
                if total is None:
                    return '', meta
                return str(total), meta

            return stripped, None

        if isinstance(value, dict):
            meta = value
            total = value.get('total')
            if total is None:
                return '', meta
            return str(total), meta

        try:
            return str(value), None
        except Exception:
            return None, None

    def _inject_score_totals(
        self,
        process: Dict[str, Any],
        custom_data: Dict[str, Any],
        dynamic_columns: Iterable[Dict[str, Any]],
    ) -> None:
        """Ensure score_total columns surface their stored totals for templates."""

        if not isinstance(process, dict) or not isinstance(custom_data, dict):
            return

        totals_meta: Dict[str, Any] = {}

        for column in dynamic_columns:
            if column.get('column_type') != 'score_total':
                continue
            key = column.get('column_key')
            if not key:
                continue

            raw_value = custom_data.get(key)
            if raw_value is None and key in process:
                raw_value = process.get(key)

            display_value, meta = self._extract_total_score_value(raw_value)

            if display_value is not None:
                process[key] = display_value
                custom_data[key] = display_value
            if meta:
                totals_meta[key] = meta

        if totals_meta:
            process.setdefault('_score_total_meta', {}).update(totals_meta)

    # ------------------------------------------------------------------
    # Section / column metadata

    section_table = "full_process_sections"
    column_table = "full_process_column_config"
    default_sections = [
        ("basic_info", "기본정보", 1),
        ("process_info", "프로세스 정보", 2),
    ]

    # ------------------------------------------------------------------
    # Placeholder detail/save operations (to be implemented in later steps)

    def fetch_detail_context(self, fullprocess_number: str, is_popup: bool) -> Dict[str, Any]:
        base_context = self.fetch_register_context(is_popup=False, existing_id=fullprocess_number)
        sections = base_context['sections']
        dynamic_columns = base_context['dynamic_columns']

        process: Dict[str, Any] = {}
        attachments: List[Dict[str, Any]] = []

        with self.connection() as conn:
            table = self._resolve_table_name(conn)
            cursor = conn.cursor()

            try:
                cursor.execute(
                    f"""
                    SELECT *
                    FROM {table}
                    WHERE fullprocess_number = %s
                      AND COALESCE(is_deleted, 0) = 0
                    """,
                    (fullprocess_number,),
                )
            except Exception as exc:
                logging.error("[FULL_PROCESS] detail query failed: %s", exc)
                return {}

            row = cursor.fetchone()
            if not row:
                return {}
            process = dict(row)

            try:
                cursor.execute(
                    """
                    SELECT detailed_content
                    FROM full_process_details
                    WHERE fullprocess_number = %s
                    """,
                    (fullprocess_number,),
                )
                detail_row = cursor.fetchone()
                detail_value = self._extract_detail_row_value(detail_row)

                if detail_value is not None:
                    if isinstance(detail_value, (dict, list)):
                        try:
                            process['detailed_content'] = json.dumps(detail_value, ensure_ascii=False)
                        except Exception:
                            process['detailed_content'] = str(detail_value)
                    else:
                        process['detailed_content'] = str(detail_value)
            except Exception:
                logging.debug("[FULL_PROCESS] detail content lookup skipped", exc_info=True)

            try:
                from board_services import AttachmentService

                attachment_service = AttachmentService('full_process', self._db_path, conn)
                attachments = attachment_service.list(fullprocess_number)
            except Exception:
                logging.debug("[FULL_PROCESS] attachment lookup skipped", exc_info=True)

        custom_data = self._normalise_custom_data(process.get('custom_data'))
        if custom_data:
            process.update(custom_data)

        self._inject_score_totals(process, custom_data, dynamic_columns)
        process['custom_data'] = custom_data

        detail_context = dict(base_context)
        detail_context.update({
            'process': process,
            'instruction': process,
            'custom_data': custom_data,
            'section_data': {},
            'attachments': attachments,
            'fullprocess_number': fullprocess_number,
            'all_column_keys': [
                column.get('column_key')
                for column in dynamic_columns
                if column.get('column_key')
            ],
            'external_scoring_data': None,
            'is_popup': is_popup,
        })
        return detail_context

    def fetch_register_context(self, is_popup: bool, *, existing_id=None) -> Dict[str, Any]:
        sections, dynamic_columns = self.fetch_layout()

        from timezone_config import get_korean_time

        created_at_dt = get_korean_time()
        created_at = created_at_dt.strftime('%Y-%m-%d %H:%M:%S')
        fullprocess_number = existing_id if existing_id is not None else generate_fullprocess_number(self.db_path, created_at_dt)

        basic_fields = [
            {
                'column_key': 'fullprocess_number',
                'column_name': '평가번호',
                'column_type': 'text',
                'is_required': 1,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': fullprocess_number,
            },
            {
                'column_key': 'created_at',
                'column_name': '등록일',
                'column_type': 'datetime',
                'is_required': 1,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': created_at,
            },
        ]

        basic_info_dynamic = [
            col for col in dynamic_columns
            if col.get('tab') == 'basic_info'
            and col.get('column_key') not in ['fullprocess_number', 'created_at']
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
        }

    # ------------------------------------------------------------------
    # Detail content helpers

    def save_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')
        detailed_content = detail_content(data, '')

        try:
            submission = BoardSubmission.parse(data, 'fullprocess_number')
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400

        created_at_dt = get_korean_time()

        with self.connection() as conn:
            table = self._resolve_table_name(conn)
            table_columns = set(self._get_columns(conn, table))
            fullprocess_number = generate_fullprocess_number(
                self._db_path, created_at_dt, cursor=conn.cursor(), table=table
            )
            if 'fullprocess_number' in custom_data:
                custom_data['fullprocess_number'] = fullprocess_number
            custom_data_json = json.dumps(custom_data, ensure_ascii=False)
            upsert_data: Dict[str, Any] = {
                'fullprocess_number': fullprocess_number,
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
            insert_new(conn, 'full_process_details', {
                'fullprocess_number': fullprocess_number,
                'detailed_content': detailed_content,
            })

            submission.save_attachments(
                conn, self._db_path, 'full_process', fullprocess_number, valid_files,
                actor_label or data.get('user_id'), editing=False,
            )
            conn.commit()

        return {
            'success': True,
            'message': 'Full Process가 등록되었습니다.',
            'fullprocess_number': fullprocess_number,
        }, 200

    def update_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')

        fullprocess_number = (data.get('fullprocess_number') or '').strip()
        if not fullprocess_number:
            return {'success': False, 'message': '평가번호가 필요합니다.'}, 400

        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400

        try:
            submission = BoardSubmission.parse(data, 'fullprocess_number')
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        with self.connection() as conn:
            detailed_content = detail_content(data)
            table = self._resolve_table_name(conn)
            table_columns = set(self._get_columns(conn, table))
            actor_label = self._resolve_actor_label(data)
            if not edit_post(
                conn, table, table_columns, 'fullprocess_number', fullprocess_number, custom_data,
                actor_label, detail_table='full_process_details',
                detail_columns=self._get_columns(conn, 'full_process_details'),
                content=detailed_content, fallback_creator=True,
            ):
                return {'success': False, 'message': '수정할 게시글을 찾을 수 없습니다.'}, 404

            submission.save_attachments(
                conn, self._db_path, 'full_process', fullprocess_number, valid_files,
                actor_label or data.get('user_id'), editing=True,
            )
            conn.commit()

        return {
            'success': True,
            'message': 'Full Process가 수정되었습니다.',
            'fullprocess_number': fullprocess_number,
        }, 200
