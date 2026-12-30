"""
보드 서비스 계층
각 보드에 대한 공통 서비스 로직을 제공합니다.
"""
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from contextlib import nullcontext
from pathlib import Path

from attachment_storage import discard, queue_removal, save_upload
from db_connection import get_db_connection
from db.upsert import safe_upsert
from list_schema_utils import resolve_child_schema, dump_child_schema
from upload_utils import validate_uploaded_files
from repositories.common.board_config import BOARD_CONFIGS, get_board_config

class ColumnService:
    """컬럼 관리 서비스"""
    
    def __init__(self, board_type: str, db_path: str):
        self.board_type = board_type
        self.db_path = db_path
        self.config = get_board_config(board_type)
    
    def list(self, active_only=True) -> List[Dict]:
        """컬럼 목록 조회 (관리 UI용 보호 컬럼 제외)

        - 시스템/보호 컬럼은 목록에서 숨긴다
        - 기본 필터: is_deleted=0, (옵션) is_active=1
        """
        conn = get_db_connection(self.db_path)

        # 보호 키: 폼 전용/기본키/등록일은 숨김
        protected_common = {"attachments","detailed_content","notes","note","created_at"}
        per_board = {
            'accident': {"accident_number"},
            'safety_instruction': {"issue_number"},
            'change_request': {"request_number"},
            'follow_sop': {"work_req_no"},
            'full_process': {"fullprocess_number"},
        }
        protected = protected_common | per_board.get(self.board_type, set())

        # f-string 내 중첩 중괄호/따옴표로 SyntaxError가 나므로, 별도로 구성
        protected_lowers = sorted({(k or '').lower() for k in protected})
        protected_sql_list = ','.join("'" + k.replace("'", "''") + "'" for k in protected_lowers)

        where_clauses = [
            "COALESCE(is_deleted, 0) = 0",
            "COALESCE(is_system, 0) = 0",
            f"LOWER(column_key) NOT IN ({protected_sql_list})",
        ]
        if active_only:
            where_clauses.append("COALESCE(is_active, 1) = 1")

        query = (
            f"SELECT * FROM {self.config['column_table']} "
            f"WHERE {' AND '.join(where_clauses)} "
            f"ORDER BY column_order"
        )

        columns = conn.execute(query).fetchall()
        conn.close()

        results = []
        for col in columns:
            column_dict = dict(col)
            raw_schema, generated = resolve_child_schema(column_dict)
            column_dict['child_schema'] = raw_schema
            if generated:
                column_dict['_child_schema_generated'] = True
            if column_dict.get('dropdown_options'):
                try:
                    column_dict['dropdown_options'] = json.loads(column_dict['dropdown_options'])
                except json.JSONDecodeError:
                    column_dict['dropdown_options'] = []
            results.append(column_dict)

        return results

    @staticmethod
    def _is_protected_key(column_key: str) -> bool:
        return column_key in {"attachments", "detailed_content", "notes"}
    
    def add(self, data: Dict) -> int:
        """컬럼 추가"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()
        
        # column_key 자동 생성 (필요시)
        column_key = data.get('column_key')
        if not column_key:
            cursor.execute(f"""
                SELECT MAX(CAST(SUBSTR(column_key, 7) AS INTEGER))
                FROM {self.config['column_table']}
                WHERE column_key LIKE 'column%'
            """)
            max_num = cursor.fetchone()[0] or 0
            column_key = f"column{max_num + 1}"
        
        # 최대 순서 번호 조회
        cursor.execute(f"SELECT MAX(column_order) FROM {self.config['column_table']}")
        max_order = cursor.fetchone()[0] or 0
        
        # 테이블에 따라 동적으로 컬럼 구성
        columns = ['column_key', 'column_name', 'column_type', 'column_order', 'is_active']
        values = [column_key, data['column_name'], data['column_type'], max_order + 1, 1]
        
        # dropdown_options 처리
        columns.append('dropdown_options')
        if data['column_type'] == 'dropdown':
            values.append(json.dumps(data.get('dropdown_options', [])))
        else:
            values.append(None)

        # table_name과 table_type이 테이블에 있는지 확인
        # PostgreSQL: information_schema를 통해 컬럼 정보 조회
        cursor.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_name = %s
        """, (self.config['column_table'],))
        existing_columns = [row[0] for row in cursor.fetchall()]

        child_schema_json = dump_child_schema(data.get('child_schema'))
        if 'child_schema' in existing_columns:
            columns.append('child_schema')
            values.append(child_schema_json)
        
        if 'table_name' in existing_columns and 'table_name' in data:
            columns.append('table_name')
            values.append(data['table_name'])
        
        if 'table_type' in existing_columns and 'table_type' in data:
            columns.append('table_type')
            values.append(data['table_type'])
        
        # created_at, updated_at 추가
        columns.extend(['created_at', 'updated_at'])
        
        # 쿼리 구성
        placeholders = ', '.join(['%s' for _ in values])
        columns_str = ', '.join(columns)
        
        cursor.execute(f"""
            INSERT INTO {self.config['column_table']}
            ({columns_str})
            VALUES ({placeholders}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            RETURNING id
        """, values)
        
        column_id = cursor.fetchone()[0]
        conn.commit()
        conn.close()
        
        return column_id
    
    def update(self, column_id: int, data: Dict) -> bool:
        """컬럼 수정"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()

        # 보호 컬럼 편집 방지
        try:
            row = cursor.execute(
                f"SELECT column_key, COALESCE(is_system,0) FROM {self.config['column_table']} WHERE id = %s",
                (column_id,)
            ).fetchone()
            if row:
                col_key = row[0]
                is_system = row[1]
                if is_system == 1 or self._is_protected_key(str(col_key)):
                    raise ValueError("Protected column cannot be modified")
        except Exception:
            # 조회 실패 시에도 안전하게 진행 차단
            raise

        update_fields = []
        params = []
        
        if 'column_name' in data:
            update_fields.append("column_name = %s")
            params.append(data['column_name'])
        
        if 'column_type' in data:
            update_fields.append("column_type = %s")
            params.append(data['column_type'])
        
        if 'dropdown_options' in data:
            update_fields.append("dropdown_options = %s")
            params.append(json.dumps(data['dropdown_options']))

        if 'child_schema' in data and 'child_schema' in existing_columns:
            update_fields.append("child_schema = %s")
            params.append(dump_child_schema(data['child_schema']))
        
        if 'is_active' in data:
            update_fields.append("is_active = %s")
            params.append(1 if data['is_active'] else 0)
        
        if 'column_order' in data:
            update_fields.append("column_order = %s")
            params.append(data['column_order'])
        
        if update_fields:
            update_fields.append("updated_at = CURRENT_TIMESTAMP")
            params.append(column_id)
            
            query = f"""
                UPDATE {self.config['column_table']}
                SET {', '.join(update_fields)}
                WHERE id = %s
            """
            cursor.execute(query, params)
            conn.commit()
        
        conn.close()
        return True
    
    def delete(self, column_id: int, hard_delete=False) -> bool:
        """컬럼 삭제 (기본: 비활성화)"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()

        # 보호 컬럼 삭제 방지
        row = cursor.execute(
            f"SELECT column_key, COALESCE(is_system,0) FROM {self.config['column_table']} WHERE id = %s",
            (column_id,)
        ).fetchone()
        if row:
            col_key = row[0]
            is_system = row[1]
            if is_system == 1 or self._is_protected_key(str(col_key)):
                conn.close()
                raise ValueError("Protected column cannot be deleted")

        if hard_delete:
            cursor.execute(f"DELETE FROM {self.config['column_table']} WHERE id = %s", (column_id,))
        else:
            cursor.execute(f"""
                UPDATE {self.config['column_table']}
                SET is_active = 0, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (column_id,))
        
        conn.commit()
        conn.close()
        return True
    
    def reorder(self, items: List[Dict]) -> bool:
        """컬럼 순서 변경"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()
        
        for item in items:
            cursor.execute(f"""
                UPDATE {self.config['column_table']}
                SET column_order = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (item['column_order'], item['id']))
        
        conn.commit()
        conn.close()
        return True


class CodeService:
    """드롭다운 코드 관리 서비스"""
    
    def __init__(self, board_type: str, db_path: str):
        self.board_type = board_type
        self.db_path = db_path
    
    def list(self, column_key: str) -> List[Dict]:
        return self.list_many([column_key]).get(column_key, [])

    def list_many(self, keys, *, include_unset=False, legacy=True, connection=None) -> Dict[str, List[Dict]]:
        """Load the board's active options and fall back by missing key only."""
        result = {key: [] for key in keys if key}
        if not result:
            return result
        active = "is_active::text IN ('1', 'true')"
        if include_unset:
            active = f"({active} OR is_active IS NULL)"
        with (nullcontext(connection) if connection is not None else get_db_connection(self.db_path)) as conn:
            placeholders = ", ".join(["%s"] * len(result))
            rows = conn.execute(f"""
                SELECT * FROM dropdown_option_codes_v2
                WHERE board_type = %s AND column_key IN ({placeholders}) AND {active}
                ORDER BY column_key, display_order
            """, (self.board_type, *result)).fetchall()
            for row in rows:
                result[row["column_key"]].append(dict(row))
            missing = [key for key, values in result.items() if not values]
            if legacy and missing:
                placeholders = ", ".join(["%s"] * len(missing))
                try:
                    rows = conn.execute(f"""
                        SELECT * FROM dropdown_option_codes d
                        WHERE column_key IN ({placeholders}) AND {active}
                          AND COALESCE(to_jsonb(d)->>'board_type', %s) = %s
                        ORDER BY column_key, display_order
                    """, (*missing, self.board_type, self.board_type)).fetchall()
                except Exception as exc:
                    if (getattr(exc, 'sqlstate', None) or getattr(exc, 'pgcode', None)) != '42P01':
                        raise
                    conn.rollback()
                    rows = ()
                for row in rows:
                    result[row["column_key"]].append(dict(row))
        return result

    def display_options(self, keys):
        """Also handle installations storing an option list in a single JSON value."""
        return self._format_options(self.list_many(keys, include_unset=True))

    def popup_options(self, keys, *, connection=None):
        """Registration and detail forms use only explicitly active v2 codes."""
        rows = self.list_many(keys, legacy=False, connection=connection)
        return self._format_options(rows, keep_empty=True)

    @staticmethod
    def _format_options(grouped, *, keep_empty=False):
        result = {}
        for key, rows in grouped.items():
            if len(rows) == 1:
                value = rows[0]['option_value']
                if isinstance(value, str) and value.strip().startswith('['):
                    try:
                        values = json.loads(value)
                    except ValueError:
                        values = None
                    if isinstance(values, list):
                        result[key] = [{"code": f"{key.upper()}_{i:03d}", "value": str(v)}
                                       for i, v in enumerate(values, 1)]
                        continue
            result[key] = [{"code": r["option_code"], "value": r["option_value"]} for r in rows
                           if keep_empty or r['option_code'] is not None or r['option_value'] is not None]
        return result

    def save(self, column_key: str, codes: List[Dict]) -> bool:
        """드롭다운 코드 일괄 저장"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()
        
        # Ensure unique index for ON CONFLICT target in PostgreSQL
        try:
            if hasattr(conn, 'is_postgres') and conn.is_postgres:
                cursor.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_v2_uniq
                    ON dropdown_option_codes_v2 (board_type, column_key, option_code)
                    """
                )
        except Exception as e:
            # If creation fails, continue; UPSERT may still work if constraint already exists
            import logging as _log
            _log.debug(f"Ensure unique index skipped/failed: {e}")

        # 기존 코드 비활성화
        cursor.execute("""
            UPDATE dropdown_option_codes_v2
            SET is_active = 0
            WHERE board_type = %s AND column_key = %s
        """, (self.board_type, column_key))
        
        # 새 코드 추가 (safe_upsert 사용)
        for i, code in enumerate(codes):
            option_data = {
                'board_type': self.board_type,
                'column_key': column_key,
                'option_code': code['code'],
                'option_value': code['value'],
                'display_order': i,
                'is_active': 1,
                'created_at': None,  # 자동으로 처리됨
                'updated_at': None   # 자동으로 처리됨
            }
            safe_upsert(conn, 'dropdown_option_codes_v2', option_data)
        
        conn.commit()
        conn.close()
        return True
    
    def delete(self, code_id: int) -> bool:
        """드롭다운 코드 삭제"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute("""
            UPDATE dropdown_option_codes_v2
            SET is_active = 0
            WHERE id = %s
        """, (code_id,))
        
        conn.commit()
        conn.close()
        return True


class ItemService:
    """보드 아이템 관리 서비스"""
    
    def __init__(self, board_type: str, db_path: str):
        self.board_type = board_type
        self.db_path = db_path
        self.config = get_board_config(board_type)
    
    def list(self, filters: Dict = None, page: int = 1, per_page: int = 10) -> Dict:
        """아이템 목록 조회"""
        conn = get_db_connection(self.db_path)
        
        # WHERE 절 구성
        where_clauses = ["is_deleted = 0"]
        params = []
        
        if filters:
            if filters.get('company_name'):
                where_clauses.append("company_name LIKE %s")
                params.append(f"%{filters['company_name']}%")
            
            if filters.get('business_number'):
                where_clauses.append("business_number LIKE %s")
                params.append(f"%{filters['business_number']}%")
            
            if filters.get('date_start'):
                where_clauses.append(f"{self.board_type}_date >= %s")
                params.append(filters['date_start'])
            
            if filters.get('date_end'):
                where_clauses.append(f"{self.board_type}_date <= %s")
                params.append(filters['date_end'])
        
        where_sql = " AND ".join(where_clauses)
        
        # 전체 개수 조회
        total_count = conn.execute(
            f"SELECT COUNT(*) FROM {self.config['cache_table']} WHERE {where_sql}",
            params
        ).fetchone()[0]
        
        # 페이징 처리
        offset = (page - 1) * per_page
        params.extend([per_page, offset])
        
        # 데이터 조회
        items = conn.execute(f"""
            SELECT * FROM {self.config['cache_table']}
            WHERE {where_sql}
            ORDER BY id DESC
            LIMIT %s OFFSET %s
        """, params).fetchall()
        
        conn.close()
        
        return {
            'items': [dict(item) for item in items],
            'total': total_count,
            'page': page,
            'per_page': per_page,
            'total_pages': (total_count + per_page - 1) // per_page
        }
    
    def detail(self, item_id: int) -> Optional[Dict]:
        """아이템 상세 조회"""
        conn = get_db_connection(self.db_path)
        
        item = conn.execute(f"""
            SELECT * FROM {self.config['cache_table']}
            WHERE id = %s AND is_deleted = 0
        """, (item_id,)).fetchone()
        
        conn.close()
        
        return dict(item) if item else None
    
    def register(self, data: Dict) -> Dict:
        """아이템 등록"""
        from id_generator import next_number

        with get_db_connection(self.db_path) as conn:
            cursor = conn.cursor()
            prefix = f"{self.config['number_prefix']}-{datetime.now():%Y-%m}-"
            number = next_number(cursor, self.config['cache_table'], f"{self.board_type}_number",
                                 prefix, 4)
            # 데이터 저장
            cursor.execute(f"""
                INSERT INTO {self.config['cache_table']}
                ({self.board_type}_number, {self.board_type}_date, title, content,
                 custom_data, created_by, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                RETURNING id
            """, (
                number,
                data.get('date'),
                data.get('title'),
                data.get('content'),
                json.dumps(data.get('custom_data', {})),
                data.get('created_by', 'system')
            ))

            item_id = cursor.fetchone()[0]

        return {
            'id': item_id,
            'number': number
        }
    
    def update(self, item_id: int, data: Dict) -> bool:
        """아이템 수정"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute(f"""
            UPDATE {self.config['cache_table']}
            SET title = %s, content = %s, custom_data = %s, 
                updated_at = CURRENT_TIMESTAMP, updated_by = %s
            WHERE id = %s
        """, (
            data.get('title'),
            data.get('content'),
            json.dumps(data.get('custom_data', {})),
            data.get('updated_by', 'system'),
            item_id
        ))
        
        conn.commit()
        conn.close()
        return True
    
    def delete(self, item_ids: List[int], hard_delete=False) -> bool:
        """아이템 삭제"""
        conn = get_db_connection(self.db_path)
        cursor = conn.cursor()
        
        if hard_delete:
            cursor.execute(
                f"DELETE FROM {self.config['cache_table']} WHERE id IN ({','.join('%s' * len(item_ids))})",
                item_ids
            )
        else:
            cursor.execute(
                f"""UPDATE {self.config['cache_table']}
                   SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
                   WHERE id IN ({','.join('%s' * len(item_ids))})""",
                item_ids
            )
        
        conn.commit()
        conn.close()
        return True


def get_board_type_from_path(path: str) -> Optional[str]:
    """경로에서 보드 타입 추출"""
    # /api/accident/columns -> accident
    # /api/safety-instruction/columns -> safety_instruction
    
    parts = path.split('/')
    if len(parts) >= 3 and parts[1] == 'api':
        board_name = parts[2]
        # 하이픈을 언더스코어로 변환
        board_type = board_name.replace('-', '_')
        return board_type if board_type in BOARD_CONFIGS else None
    return None

class AttachmentService:
    """첨부파일 관리 서비스 - 보드 격리 원칙 준수"""
    
    # 게시판별 ID 컬럼 매핑 (중앙화)
    ID_COLUMN_MAP = {
        'accident': 'accident_number',
        'safety_instruction': 'issue_number',
        'follow_sop': 'work_req_no',
        'full_process': 'fullprocess_number',
        'change_request': 'request_number',
        'safe_workplace': 'safeplace_no',
        'subcontract_approval': 'approval_number',
        'subcontract_report': 'report_number',
    }
    
    def __init__(self, board_type: str, db_path: str, conn=None):
        """
        첨부파일 서비스 초기화
        
        Args:
            board_type: 보드 타입 (accident, safety_instruction, change_request)
            db_path: 데이터베이스 경로
            conn: 기존 DB 연결 (없으면 새로 생성)
        """
        self.board_type = board_type
        self.db_path = db_path
        self.conn = conn  # 기존 연결 재사용
        self.config = get_board_config(board_type)
        
        # 보드별 첨부파일 테이블명 설정
        self.attachment_table = f"{board_type}_attachments"
        
        # ID 컬럼명 설정 (매핑 테이블 사용)
        self.id_column = self.ID_COLUMN_MAP.get(board_type, 'item_id')
        
        if board_type not in self.ID_COLUMN_MAP:
            raise ValueError(f"Unsupported attachment board: {board_type}")

    def list(self, item_id: str) -> List[Dict]:
        """Migration 019 prepares the schema before requests arrive."""
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM {self.attachment_table} WHERE {self.id_column} = %s "
                "AND NOT COALESCE(is_deleted::boolean, false) ORDER BY uploaded_at DESC, id DESC",
                (item_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_list(self, item_id: str) -> List[Dict]:
        """
        list 메서드의 별칭 (호환성 유지)
        """
        return self.list(item_id)
    
    def _connection(self):
        # Only commit/close connections opened here. The board owns a supplied transaction.
        return nullcontext(self.conn) if self.conn is not None else get_db_connection(self.db_path)

    def add(self, item_id: str, file, meta: Dict = None) -> int:
        if not file or not file.filename:
            raise ValueError("파일이 없습니다.")
        return self.bulk_add(item_id, [file], meta)[0]

    def update_meta(self, attachment_id: int, meta: Dict, *, item_id=None) -> bool:
        fields = [key for key in ("description", "uploaded_by") if key in meta]
        if not fields:
            return False
        params = [meta[key] for key in fields] + [attachment_id]
        where = "id = %s AND NOT COALESCE(is_deleted::boolean, false)"
        if item_id is not None:
            where += f" AND {self.id_column} = %s"
            params.append(item_id)
        with self._connection() as conn:
            updates = ", ".join(f"{key} = %s" for key in fields)
            return conn.execute(f"UPDATE {self.attachment_table} SET {updates} WHERE {where}", params).rowcount > 0

    def delete(self, ids: List[int], hard_delete: bool = False, *, item_id=None) -> int:
        if not ids:
            return 0
        params = list(ids)
        where = f"id IN ({', '.join(['%s'] * len(ids))})"
        if item_id is not None:
            where += f" AND {self.id_column} = %s"
            params.append(item_id)
        with self._connection() as conn:
            if hard_delete:
                rows = conn.execute(
                    f"DELETE FROM {self.attachment_table} WHERE {where} RETURNING file_path", params
                ).fetchall()
                queue_removal(conn, self.attachment_table, self.config['upload_path'],
                              [r["file_path"] for r in rows if r["file_path"]])
                return len(rows)
            return conn.execute(
                f"UPDATE {self.attachment_table} SET is_deleted = '1' WHERE {where}", params
            ).rowcount

    def download(self, attachment_id: int) -> Optional[Dict]:
        """
        첨부파일 다운로드 정보 조회
        
        Args:
            attachment_id: 첨부파일 ID
            
        Returns:
            파일 정보 (path, name, mime_type)
        """
        with self._connection() as conn:
            attachment = conn.execute(
                f"SELECT file_path, file_name, mime_type FROM {self.attachment_table} "
                "WHERE id = %s AND NOT COALESCE(is_deleted::boolean, false)",
                (attachment_id,),
            ).fetchone()

        if not attachment:
            logging.debug(
                "[%s] attachment not found: table=%s id=%s",
                self.board_type,
                self.attachment_table,
                attachment_id
            )
            return None

        file_path = attachment['file_path']
        file_name = attachment['file_name']
        mime_type = attachment['mime_type']

        import os
        if not os.path.isabs(file_path):
            file_path = os.path.join(os.getcwd(), file_path.lstrip('/\\'))

        if not os.path.exists(file_path):
            logging.debug(
                "[%s] attachment missing on disk: id=%s path=%s",
                self.board_type,
                attachment_id,
                file_path
            )
            return None

        return {
            'path': file_path,
            'name': file_name,
            'mime_type': mime_type
        }
    
    def bulk_add(self, item_id: str, files: List, meta: Dict = None) -> List[int]:
        valid_files, errors = validate_uploaded_files(files)
        if errors:
            raise ValueError(errors[0])
        meta = meta or {}
        ids = []
        with self._connection() as conn:
            for info in valid_files:
                file, name = info["file"], info["safe_filename"]
                path = save_upload(self.config["upload_path"], name, file)
                conn.on_transaction_end(rolled_back=lambda p=path: discard(p))
                row = conn.execute(f"""
                    INSERT INTO {self.attachment_table}
                    ({self.id_column}, file_name, file_path, file_size, mime_type, description, uploaded_by)
                    VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
                """, (item_id, name, path, Path(path).stat().st_size,
                      getattr(file, "content_type", None) or "application/octet-stream",
                      meta.get("description", ""), meta.get("uploaded_by", "system"))).fetchone()
                ids.append(row["id"])
        return ids

    def get_stats(self, item_id: str = None) -> Dict:
        """
        첨부파일 통계 조회
        
        Args:
            item_id: 특정 아이템만 조회 (None이면 전체)
            
        Returns:
            통계 정보
        """
        with self._connection() as conn:
            cursor = conn.cursor()
            if item_id:
                cursor.execute(f"""
                    SELECT
                        COUNT(*) as total_count,
                        SUM(file_size) as total_size,
                        AVG(file_size) as avg_size,
                        MAX(file_size) as max_size
                    FROM {self.attachment_table}
                    WHERE {self.id_column} = %s AND NOT COALESCE(is_deleted::boolean, false)
                """, (item_id,))
            else:
                cursor.execute(f"""
                    SELECT
                        COUNT(*) as total_count,
                        SUM(file_size) as total_size,
                        AVG(file_size) as avg_size,
                        MAX(file_size) as max_size,
                        COUNT(DISTINCT {self.id_column}) as item_count
                    FROM {self.attachment_table}
                    WHERE NOT COALESCE(is_deleted::boolean, false)
                """)

            stats = cursor.fetchone()

        # Convert tuple to dict
        if item_id:
            return {
                'total_count': stats[0] or 0,
                'total_size': stats[1] or 0,
                'avg_size': stats[2] or 0,
                'max_size': stats[3] or 0
            }
        else:
            return {
                'total_count': stats[0] or 0,
                'total_size': stats[1] or 0,
                'avg_size': stats[2] or 0,
                'max_size': stats[3] or 0,
                'item_count': stats[4] or 0
            }
