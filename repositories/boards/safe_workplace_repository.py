"""Repository implementation for the Safe Workplace board."""

from __future__ import annotations

from typing import Any, Dict, List

import json
import logging

from werkzeug.datastructures import FileStorage

from db.upsert import insert_new
from repositories.common.board_submission import BoardSubmission, InvalidSubmission
from repositories.common.board_edit import detail_content, edit_post
from repositories.common.board_repository import BoardRepository
from upload_utils import validate_uploaded_files
from id_generator import generate_safeplace_number
from timezone_config import get_korean_time


class SafeWorkplaceRepository(BoardRepository):
    """Encapsulates database operations used by the Safe Workplace controller."""

    board_type = primary_table = "safe_workplace"
    table_candidates = ("safe_workplace_cache",)
    identifier_column = "safeplace_no"

    def _secondary_order(self, columns):
        return "safeplace_no" if "safeplace_no" in columns else "id"

    @staticmethod
    def _clean_custom_values(payload):
        # Safe Workplace preserves the original text, including whitespace.
        return payload

    # ------------------------------------------------------------------
    # Section / column metadata

    section_table = "safe_workplace_sections"
    column_table = "safe_workplace_column_config"
    default_sections = [
        ("basic_info", "기본정보", 1),
        ("workplace_info", "작업장정보", 2),
        ("safety_info", "안전정보", 3),
    ]

    # ------------------------------------------------------------------
    # Detail / register context

    def fetch_detail_context(self, safeplace_no: str, is_popup: bool) -> Dict[str, Any]:
        base_context = self.fetch_register_context(is_popup=False, existing_id=safeplace_no)
        sections = base_context['sections']
        dynamic_columns = base_context['dynamic_columns']

        workplace: Dict[str, Any] = {}
        attachments: List[Dict[str, Any]] = []

        with self.connection() as conn:
            table = self._resolve_table_name(conn)
            cursor = conn.cursor()

            try:
                cursor.execute(
                    f"""
                    SELECT *
                    FROM {table}
                    WHERE safeplace_no = %s
                      AND COALESCE(is_deleted, 0) = 0
                    """,
                    (safeplace_no,),
                )
            except Exception as exc:
                logging.error("[SAFE_WORKPLACE] detail query failed: %s", exc)
                return {}

            row = cursor.fetchone()
            if not row:
                return {}
            workplace = dict(row)

            try:
                cursor.execute(
                    """
                    SELECT detailed_content
                    FROM safe_workplace_details
                    WHERE safeplace_no = %s
                    """,
                    (safeplace_no,),
                )
                detail_row = cursor.fetchone()
                detail_value = None
                if detail_row is not None:
                    if isinstance(detail_row, dict):
                        detail_value = detail_row.get('detailed_content')
                    elif isinstance(detail_row, (list, tuple)):
                        detail_value = detail_row[0] if detail_row else None
                    elif hasattr(detail_row, 'keys'):
                        try:
                            detail_value = detail_row['detailed_content']
                        except Exception:
                            values = list(detail_row.values()) if hasattr(detail_row, 'values') else []
                            detail_value = values[0] if values else None
                    else:
                        detail_value = detail_row
                if detail_value is not None:
                    if isinstance(detail_value, (dict, list)):
                        try:
                            workplace['detailed_content'] = json.dumps(detail_value, ensure_ascii=False)
                        except Exception:
                            workplace['detailed_content'] = str(detail_value)
                    else:
                        workplace['detailed_content'] = str(detail_value)
            except Exception:
                logging.debug("[SAFE_WORKPLACE] detail content lookup skipped", exc_info=True)

            try:
                from board_services import AttachmentService

                attachment_service = AttachmentService('safe_workplace', self._db_path, conn)
                attachments = attachment_service.list(safeplace_no)
            except Exception:
                logging.debug("[SAFE_WORKPLACE] attachment lookup skipped", exc_info=True)

        custom_data = self._normalise_custom_data(workplace.get('custom_data'))
        if custom_data:
            workplace.update(custom_data)
        workplace['custom_data'] = custom_data

        detail_context = dict(base_context)
        detail_context.update({
            'workplace': workplace,
            'custom_data': custom_data,
            'attachments': attachments,
            'safeplace_no': safeplace_no,
            'all_column_keys': [
                column.get('column_key')
                for column in dynamic_columns
                if column.get('column_key')
            ],
            'is_popup': is_popup,
        })
        return detail_context

    def fetch_register_context(self, is_popup: bool, *, existing_id=None) -> Dict[str, Any]:
        sections, dynamic_columns = self.fetch_layout()

        created_at_dt = get_korean_time()
        created_at = created_at_dt.strftime('%Y-%m-%d %H:%M:%S')
        safeplace_no = existing_id if existing_id is not None else generate_safeplace_number(self.db_path, created_at_dt)

        filtered_columns = [
            col
            for col in dynamic_columns
            if col.get('column_key') not in ['safeplace_no', 'created_at', 'updated_by', 'updated_at']
        ]

        basic_fields = [
            {
                'column_key': 'safeplace_no',
                'column_name': '점검번호',
                'column_type': 'text',
                'is_required': 1,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': safeplace_no,
            },
            {
                'column_key': 'created_at',
                'column_name': '등록일',
                'column_type': 'datetime',
                'is_required': 0,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': created_at,
            },
            {
                'column_key': 'updated_by',
                'column_name': '등록자',
                'column_type': 'text',
                'is_required': 0,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': '',
            },
            {
                'column_key': 'updated_at',
                'column_name': '수정일',
                'column_type': 'datetime',
                'is_required': 0,
                'is_readonly': 1,
                'tab': 'basic_info',
                'default_value': created_at,
            },
        ]

        basic_info_dynamic = [
            col
            for col in filtered_columns
            if col.get('tab') == 'basic_info'
        ]
        basic_fields.extend(basic_info_dynamic)

        section_columns = {'basic_info': basic_fields}
        for section in sections:
            if section['section_key'] != 'basic_info':
                section_columns[section['section_key']] = [
                    col for col in filtered_columns if col.get('tab') == section['section_key']
                ]

        basic_options = self._popup_options(filtered_columns)

        today_date = get_korean_time().strftime('%Y-%m-%d')

        return {
            'dynamic_columns': filtered_columns,
            'sections': sections,
            'section_columns': section_columns,
            'basic_options': basic_options,
            'safeplace_no': safeplace_no,
            'created_at': created_at,
            'today_date': today_date,
            'is_popup': is_popup,
        }

    # ------------------------------------------------------------------
    # Save operations

    def save_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')
        actor_label = self._resolve_actor_label(data)
        detailed_content = detail_content(data, '')

        try:
            submission = BoardSubmission.parse(data, 'safeplace_no')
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
            safeplace_no = generate_safeplace_number(
                self._db_path, created_at_dt, cursor=conn.cursor(), table=table
            )
            if 'safeplace_no' in custom_data:
                custom_data['safeplace_no'] = safeplace_no
            custom_data_json = json.dumps(custom_data, ensure_ascii=False)
            upsert_data: Dict[str, Any] = {
                'safeplace_no': safeplace_no,
                'custom_data': custom_data_json,
            }

            if 'created_at' in table_columns:
                upsert_data['created_at'] = created_at_dt.strftime('%Y-%m-%d %H:%M:%S')
            if actor_label and 'created_by' in table_columns:
                upsert_data['created_by'] = actor_label
            if actor_label and 'updated_by' in table_columns:
                upsert_data['updated_by'] = actor_label
            if 'is_deleted' in table_columns:
                upsert_data['is_deleted'] = 0

            insert_new(conn, table, upsert_data)
            insert_new(conn, 'safe_workplace_details', {
                'safeplace_no': safeplace_no,
                'detailed_content': detailed_content,
            })

            submission.save_attachments(
                conn, self._db_path, 'safe_workplace', safeplace_no, valid_files,
                actor_label or data.get('user_id'), editing=False,
            )
            conn.commit()

        return {
            'success': True,
            'message': '안전한 일터가 등록되었습니다.',
            'safeplace_no': safeplace_no,
        }, 200

    def update_from_request(self, request) -> Any:
        data = request.form
        files: List[FileStorage] = request.files.getlist('files')
        actor_label = self._resolve_actor_label(data)

        safeplace_no = (data.get('safeplace_no') or '').strip()
        if not safeplace_no:
            return {'success': False, 'message': '안전한 일터 번호가 필요합니다.'}, 400

        valid_files, validation_errors = validate_uploaded_files(files)
        if validation_errors:
            return {'success': False, 'message': validation_errors[0], 'errors': validation_errors}, 400

        try:
            submission = BoardSubmission.parse(data, 'safeplace_no')
        except InvalidSubmission as exc:
            return {'success': False, 'message': str(exc)}, 400
        custom_data = submission.fields

        detailed_content = detail_content(data)
        with self.connection() as conn:
            table = self._resolve_table_name(conn)
            table_columns = set(self._get_columns(conn, table))

            if not edit_post(
                conn, table, table_columns, 'safeplace_no', safeplace_no, custom_data,
                actor_label or data.get('user_id', 'system'), detail_table='safe_workplace_details',
                detail_columns=self._get_columns(conn, 'safe_workplace_details'),
                content=detailed_content, fallback_creator=bool(data.get('updated_by')),
            ):
                return {'success': False, 'message': '수정할 게시글을 찾을 수 없습니다.'}, 404

            submission.save_attachments(
                conn, self._db_path, 'safe_workplace', safeplace_no, valid_files,
                actor_label or data.get('user_id'), editing=True,
            )
            conn.commit()

        return {
            'success': True,
            'message': '안전한 일터가 수정되었습니다.',
            'safeplace_no': safeplace_no,
        }, 200
