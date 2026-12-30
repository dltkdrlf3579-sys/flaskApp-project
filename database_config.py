import configparser
import os
import logging
import sys
import traceback
import pandas as pd
from datetime import datetime, timedelta, date
from decimal import Decimal
import numpy as np
import json
import re
from db_connection import get_db_connection, get_postgres_dsn
from db.master_sync import count_rows, refresh, replace_partners
from db.upsert import safe_upsert

# 설정 파일 로드
config = configparser.ConfigParser()
config_path = os.path.join(os.path.dirname(__file__), 'config.ini')

# config.ini 파일에서 module_folder 경로 가져오기
config.read(config_path, encoding='utf-8')
module_folder = config.get('DATABASE', 'IQADB_MODULE_PATH')

# IQADB_CONNECT3 모듈 로드
try:
    sys.path.insert(0, os.path.abspath(module_folder))
    from IQADB_CONNECT3 import iqadb1
    IQADB_AVAILABLE = True
    print(f"[SUCCESS] IQADB_CONNECT3 모듈 로드 성공: {module_folder}")
except ImportError as e:
    IQADB_AVAILABLE = False
    print(f"[WARNING] IQADB_CONNECT3 모듈을 가져올 수 없습니다: {e}")
except Exception as e:
    IQADB_AVAILABLE = False
    print(f"[ERROR] IQADB 모듈 로드 중 오류 발생: {e}")

def _normalize_df(df):
    """DataFrame 컬럼명 정규화 - 소문자화 & 공백 제거"""
    df.columns = [str(c).strip().lower() for c in df.columns]
    return df

_COMMON_DATE_FORMATS = [
    '%Y-%m-%d %H:%M:%S',
    '%Y-%m-%d',
    '%Y/%m/%d',
    '%Y%m%d',
    '%d-%b-%y',
    '%d/%m/%Y',
    '%Y-%m-%dT%H:%M:%S',
    '%Y-%m-%d %H:%M',
]

def _to_sqlite_safe(v):
    """SQLite에 안전하게 저장하기 위한 타입 변환"""
    if pd.isna(v):
        return None
    if isinstance(v, (pd.Timestamp, datetime, date)):
        return str(v)[:19]  # 'YYYY-MM-DD HH:MM:SS'
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (np.integer, )):
        return int(v)
    if isinstance(v, (np.floating, )):
        return float(v)
    return v


def _sanitize_external_value(value):
    """외부 데이터에서 들어오는 값 정규화"""
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass

    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return ''
        lowered = trimmed.lower()
        if lowered in ('none', 'null', 'nan', 'undefined'):
            return None
        return trimmed

    if value is None:
        return None

    if isinstance(value, (pd.Timestamp, datetime, date)) or str(type(value)).endswith(("numpy.datetime64'>", "numpy.timedelta64'>")):
        return str(value)

    if isinstance(value, Decimal):
        return float(value)

    if isinstance(value, (np.integer, )):
        return int(value)

    if isinstance(value, (np.floating, )):
        return float(value)

    return value


def _clean_row_dict(row):
    """DataFrame row → dict 변환 시 값 정리"""
    if hasattr(row, 'to_dict'):
        raw = row.to_dict()
    else:
        raw = dict(row)

    cleaned = {}
    for key, value in raw.items():
        cleaned[key] = _sanitize_external_value(value)
    return cleaned


def _safe_int(value):
    if value in (None, ''):
        return 0
    try:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return 0
            value = value.replace(',', '')
        return int(float(value))
    except Exception:
        return 0


def _safe_float(value):
    if value in (None, ''):
        return None
    try:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
            value = value.replace(',', '')
        return float(value)
    except Exception:
        return None


SYSTEM_SECTIONS = {
    'DEFAULT', 'DATABASE', 'SECURITY', 'LOGGING', 'DASHBOARD',
    'SQL_QUERIES', 'COLUMNS', 'MASTER_DATA_QUERIES', 'LOCAL_DATA_QUERIES',
    'CONTENT_DATA_QUERIES', 'SSO', 'APPLICATION', 'REDIS'
}


def _build_scoring_mappings() -> dict:
    mappings = {}
    for section_name in config.sections():
        upper = section_name.upper()
        if upper in SYSTEM_SECTIONS or upper.startswith('SCORING_MAPPING_'):
            continue

        section = config[section_name]
        item_columns = {
            key: value for key, value in section.items()
            if key.lower().startswith('item_') and value
        }
        if not item_columns:
            continue

        mappings[section_name] = {
            'items': item_columns,
            'total_column': section.get('total') or section.get('total_column') or section.get('score_total'),
            'total_key': section.get('total_key')
        }
    return mappings


SCORING_MAPPINGS = _build_scoring_mappings()


def _apply_scoring_mappings(row_dict: dict) -> dict:
    for group, info in SCORING_MAPPINGS.items():
        item_columns = info.get('items', {})
        if not item_columns:
            continue

        present = any(col in row_dict for col in item_columns.values())
        if not present:
            continue

        payload = {}
        for item_id, column_name in item_columns.items():
            raw_value = row_dict.pop(column_name, None)
            payload[item_id] = _safe_int(raw_value)

        row_dict[group] = json.dumps(payload, ensure_ascii=False)

        candidate_cols = []
        total_column = info.get('total_column')
        if total_column:
            candidate_cols.append(total_column)
        candidate_cols.extend([
            f'{group}_total',
            f'{group}_total_score',
            f'{group}_score_total',
            f'{group}_points',
        ])

        for candidate in candidate_cols:
            if not candidate or candidate not in row_dict:
                continue
            total_value = _safe_float(row_dict.pop(candidate, None))
            total_key = info.get('total_key') or candidate
            if total_value is not None:
                if isinstance(total_value, float) and total_value.is_integer():
                    total_value = int(total_value)
                row_dict[total_key] = str(total_value)
            break

    return row_dict


def _prepare_row_custom_data(row) -> dict:
    cleaned = _clean_row_dict(row)
    return _apply_scoring_mappings(cleaned)


def _row_get(row_dict: dict, key: str):
    if key in row_dict:
        return row_dict[key]
    lowered = key.lower()
    if lowered in row_dict:
        return row_dict[lowered]
    upper = key.upper()
    if upper in row_dict:
        return row_dict[upper]
    return None


def _first_non_empty(row_dict: dict, keys):
    for key in keys:
        value = _row_get(row_dict, key)
        if value not in (None, '', []):
            return value
    return None


def _coerce_datetime_value(value):
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, pd.Timestamp):
        try:
            return value.to_pydatetime()
        except Exception:
            pass
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time())

    text = str(value).strip()
    if not text:
        return None

    sanitized = text.replace('T', ' ').split('.')[0]
    for fmt in _COMMON_DATE_FORMATS:
        try:
            return datetime.strptime(sanitized, fmt)
        except ValueError:
            continue
    return None

def execute_SQL(query):
    """
    기존 성공 방식: IQADB_CONNECT3을 사용한 데이터베이스 조회
    """
    if not IQADB_AVAILABLE:
        raise Exception("IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
    
    conn = iqadb1()
    try:
        with conn.cursor() as cur:
            cur.execute(query)
            data = cur.fetchall()
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(data, columns=col_names)
            return df
    except Exception as e:
        print(f"[ERROR] execute_SQL 실행 중 오류: {e}")
        traceback.print_exc()
        raise e
    finally:
        conn.close()

def execute_local_query(query):
    """
    전용 PostgreSQL 데이터베이스에서 조회를 실행하고 DataFrame으로 반환한다.
    LOCAL_DATA_QUERIES 섹션 전용 헬퍼이며 IQADB fallback을 수행하지 않는다.
    """
    if not query or not str(query).strip():
        raise ValueError("LOCAL_DATA_QUERIES 쿼리가 비어 있습니다.")

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(query)

        if not cursor.description:
            return pd.DataFrame()

        col_names = [desc[0] for desc in cursor.description]
        records = []
        for row in cursor.fetchall():
            if isinstance(row, dict):
                records.append({col: row.get(col) for col in col_names})
            else:
                records.append({col: row[idx] for idx, col in enumerate(col_names)})
        return pd.DataFrame(records, columns=col_names)
    except Exception as e:
        print(f"[ERROR] execute_local_query 실행 중 오류: {e}")
        traceback.print_exc()
        raise
    finally:
        conn.close()

# config는 이미 위에서 로드되었음 - 중복 제거
# 설정 파일 로드 성공 메시지는 이미 위에서 출력됨

class PartnerDataManager:
    def __init__(self):
        self.config = config
        self.local_db_path = config.get('DATABASE', 'LOCAL_DB_PATH', fallback='portal.db')
        self.db_config = None  # 나중에 설정됨
        self.init_local_tables()
    
    def init_local_tables(self):
        """로컬 SQLite 테이블 초기화"""
        conn = get_db_connection(self.local_db_path)
        cursor = conn.cursor()
        
        # 기존 partners_cache 테이블의 구조 확인
        # PostgreSQL: information_schema를 통해 컬럼 정보 조회
        cursor.execute("""
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_name = 'partners_cache'
        """)
        existing_columns = {col[0]: col[1] for col in cursor.fetchall()}
        
        # 필요한 컬럼 정의
        required_columns = {
            'business_number': 'TEXT PRIMARY KEY',
            'company_name': 'TEXT NOT NULL',
            'partner_class': 'TEXT',
            'business_type_major': 'TEXT',
            'business_type_minor': 'TEXT',
            'hazard_work_flag': 'TEXT',
            'representative': 'TEXT',
            'address': 'TEXT',
            'average_age': 'INTEGER',
            'annual_revenue': 'BIGINT',
            'transaction_count': 'TEXT',
            'permanent_workers': 'INTEGER',
            'synced_at': 'TIMESTAMP DEFAULT CURRENT_TIMESTAMP',
            'is_deleted': 'INTEGER DEFAULT 0'
        }
        
        # 테이블이 없으면 생성, 있으면 부족한 컬럼만 추가
        if not existing_columns:
            print("[INFO] partners_cache 테이블이 없어 새로 생성합니다.")
            cursor.execute('''
                CREATE TABLE partners_cache (
                    business_number TEXT PRIMARY KEY,
                    company_name TEXT NOT NULL,
                    partner_class TEXT,
                    business_type_major TEXT,
                    business_type_minor TEXT,
                    hazard_work_flag TEXT,
                    representative TEXT,
                    address TEXT,
                    average_age INTEGER,
                    annual_revenue BIGINT,
                    transaction_count TEXT,
                    permanent_workers INTEGER,
                    synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_deleted INTEGER DEFAULT 0
                )
            ''')
            print("[SUCCESS] partners_cache 테이블 생성 완료")
        else:
            # 부족한 컬럼만 ALTER로 추가
            for col, ctype in required_columns.items():
                if col not in existing_columns:
                    # PRIMARY KEY나 NOT NULL은 ALTER로 추가할 수 없으므로 기본값 처리
                    if 'PRIMARY KEY' in ctype or 'NOT NULL' in ctype:
                        ctype = ctype.replace('PRIMARY KEY', '').replace('NOT NULL', '').strip()
                    print(f"[INFO] partners_cache 테이블에 {col} 컬럼 추가")
                    cursor.execute(f"ALTER TABLE partners_cache ADD COLUMN {col} {ctype}")
            print("[INFO] partners_cache 테이블 구조 확인 완료")
        
        # 협력사 상세내용 테이블 (로컬 전용)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS partner_details (
                business_number TEXT PRIMARY KEY,
                detailed_content TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        ''')
        
        # 첨부파일 테이블 (로컬 전용)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS partner_attachments (
                id SERIAL PRIMARY KEY,
                business_number TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size INTEGER,
                upload_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                description TEXT,
                uploaded_by TEXT
            )
        ''')
        
        # 사고 상세내용 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS accident_details (
                accident_number TEXT PRIMARY KEY,
                detailed_content TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_by TEXT
            )
        ''')
        
        # 사고 첨부파일 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS accident_attachments (
                id SERIAL PRIMARY KEY,
                accident_number TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size INTEGER,
                upload_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                description TEXT,
                uploaded_by TEXT
            )
        ''')
        
        # Phase 1: 사고 컬럼 설정 테이블 (동적 컬럼 관리용)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS accident_column_config (
                id SERIAL PRIMARY KEY,
                column_key VARCHAR(50) UNIQUE NOT NULL,
                column_name VARCHAR(100) NOT NULL,
                column_type VARCHAR(20) DEFAULT 'text',
                column_order INTEGER DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                dropdown_options TEXT,
                tab TEXT,
                column_span INTEGER DEFAULT 1,
                linked_columns TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # 임직원 캐시 테이블 (기존 person_master 대체)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS employees_cache (
                employee_id TEXT PRIMARY KEY,
                employee_name TEXT,
                department_name TEXT
            )
        ''')
        
        # 부서 캐시 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS departments_cache (
                dept_code TEXT PRIMARY KEY,
                dept_name TEXT,
                parent_dept_code TEXT
            )
        ''')
        
        # 건물 캐시 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS buildings_cache (
                building_code TEXT PRIMARY KEY,
                building_name TEXT,
                SITE TEXT,
                SITE_TYPE TEXT
            )
        ''')
        
        # 협력사 근로자 캐시 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS contractors_cache (
                worker_id TEXT PRIMARY KEY,
                worker_name TEXT,
                company_name TEXT,
                business_number TEXT
            )
        ''')

        # 사업부 캐시 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS divisions_cache (
                division_code TEXT PRIMARY KEY,
                division_name TEXT,
                parent_division_code TEXT,
                division_level INTEGER,
                division_manager TEXT,
                division_location TEXT
            )
        ''')
        
        # 협력사 사고 정보 캐시 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS accidents_cache (
                id SERIAL PRIMARY KEY,
                accident_number TEXT,
                accident_name TEXT,
                workplace TEXT,
                accident_grade TEXT,
                major_category TEXT,
                injury_form TEXT,
                injury_type TEXT,
                accident_date TEXT,
                day_of_week TEXT,
                created_at TEXT,
                report_date TEXT,
                building TEXT,
                floor TEXT,
                location_category TEXT,
                location_detail TEXT,
                custom_data TEXT DEFAULT '{}',
                is_deleted INTEGER DEFAULT 0,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # 누락 컬럼 보강 (report_date)
        try:
            # PostgreSQL: information_schema를 통해 컬럼 정보 조회
            cursor.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name = 'accidents_cache'
            """)
            cols_ac = [c[0] for c in cursor.fetchall()]
            if 'report_date' not in cols_ac:
                cursor.execute("ALTER TABLE accidents_cache ADD COLUMN report_date TEXT")
        except Exception:
            pass

        # 인덱스 보강 (중복 방지 및 조회 성능)
        try:
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_accidents_cache_number ON accidents_cache(accident_number)")
        except Exception:
            pass
        try:
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_accidents_cache_created_at ON accidents_cache(created_at)")
        except Exception:
            pass
        try:
            # report_date가 없을 수도 있으므로 실패해도 무시
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_accidents_cache_report_date ON accidents_cache(report_date)")
        except Exception:
            pass
        
        # 안전지시서 캐시 테이블
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS safety_instructions_cache (
                id SERIAL PRIMARY KEY,
                issue_number TEXT UNIQUE,
                created_at TIMESTAMP,
                custom_data TEXT DEFAULT '{}',
                is_deleted INTEGER DEFAULT 0,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # permanent_workers 컬럼은 위에서 이미 처리됨 (중복 제거)
        
        # 마스터 테이블은 더 이상 사용하지 않음 (캐시 테이블만 사용)
        # building_master, department_master 테이블 및 더미 데이터 제거
        
        conn.commit()
        conn.close()
    
    def sync_partners_from_external_db(self):
        """외부 DB에서 협력사 마스터 데이터 동기화"""
        if not IQADB_AVAILABLE:
            logging.error("IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 PARTNERS_QUERY 가져오기
            query = self.config.get('MASTER_DATA_QUERIES', 'PARTNERS_QUERY')
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 데이터 조회 시작...")
            df = execute_SQL(query)
            # 외부 DB 컬럼명이 대문자/혼합/한글일 수 있어 표준화 필요
            df = _normalize_df(df)
            df = df.replace({'None': None, 'null': None, 'NULL': None})
            print(f"[INFO] 데이터 조회 완료: {len(df)} 건")
            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 데이터가 없습니다.")
                return False
            
            rows = []
            for _, row in df.iterrows():
                raw_number = row.get("business_number")
                if pd.isna(raw_number):
                    continue
                business_number = str(raw_number).strip()
                if not business_number or business_number.lower() in ("nan", "none", "null"):
                    continue

                # 숫자/금액/카운트 안전 변환
                def _to_int_safe(v):
                    try:
                        if v is None or (hasattr(pd, 'isna') and pd.isna(v)):
                            return None
                        if isinstance(v, (int, np.integer)):
                            return int(v)
                        if isinstance(v, (float, np.floating)):
                            return int(v)
                        s = str(v).strip()
                        if s == '':
                            return None
                        s = re.sub(r"[^0-9-]", "", s)
                        if s in ('', '-'):
                            return None
                        return int(s)
                    except Exception:
                        return None

                def _to_float_safe(v):
                    try:
                        if v is None or (hasattr(pd, 'isna') and pd.isna(v)):
                            return None
                        if isinstance(v, (int, np.integer, float, np.floating)):
                            return float(v)
                        s = str(v).strip()
                        if s == '':
                            return None
                        s = s.replace(',', '')
                        s = re.sub(r"[^0-9+\-\.eE]", "", s)
                        return float(s)
                    except Exception:
                        return None

                avg_age = _to_float_safe(row.get('average_age', None))
                revenue = _to_float_safe(row.get('annual_revenue', None))
                trx_cnt = _to_int_safe(row.get('transaction_count', None))
                perm_workers = _to_int_safe(row.get('permanent_workers', None))
                hazard_flag = row.get('hazard_work_flag', row.get('hazard_work_fla', ''))

                rows.append((
                    business_number,
                    row.get('company_name', ''),
                    row.get('partner_class', ''),
                    row.get('business_type_major', ''),
                    row.get('business_type_minor', ''),
                    hazard_flag,
                    row.get('representative', ''),
                    row.get('address', ''),
                    avg_age,
                    revenue,
                    trx_cnt,
                    perm_workers
                ))
            
            minimum = self.config.getint("DATABASE", "PARTNER_SYNC_MIN_PERCENT", fallback=80)
            with get_db_connection(self.local_db_path, timeout=30.0) as conn:
                applied = replace_partners(conn, rows, len(df), minimum)
            count_rows(applied=applied)
            logging.info("Partners refreshed received=%d applied=%d", len(df), applied)
            return True
        except Exception as exc:
            logging.error("Partner refresh rejected (%s)", type(exc).__name__)
            return False
    
    def sync_accidents_from_external_db(self):
        """외부 DB에서 사고 데이터 동기화 (안전 업서트, 기존값 보존)

        - 전량 삭제 금지, UPSERT 기반
        - created_at/custom_data/is_deleted 보존 (UPDATE 시 미갱신)
        - 단일 백엔드(get_db_connection) 사용으로 운영/개발 일관성 보장
        """
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False

        try:
            query = self.config.get('MASTER_DATA_QUERIES', 'ACCIDENTS_QUERY')
            print(f"[INFO] 실행할 사고 쿼리: {query[:100]}...")

            print("[INFO] IQADB_CONNECT3을 사용하여 사고 데이터 조회 시작...")
            df = execute_SQL(query)
            df = _normalize_df(df)
            print(f"[INFO] 사고 데이터 조회 완료: {len(df)} 건")

            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 사고 데이터가 없습니다.")
                return False

            with get_db_connection(timeout=30.0) as conn:
                from db.upsert import safe_upsert
                from timezone_config import get_korean_time

                processed = 0
                for _, row in df.iterrows():
                    acc_no = str(row.get('accident_number') or '').strip()
                    if not acc_no:
                        continue

                    def g(k, alt=''):
                        return _to_sqlite_safe(row.get(k, alt))

                    created_val = row.get('created_at')
                    if not created_val:
                        created_val = get_korean_time().strftime('%Y-%m-%d %H:%M:%S')

                    data = {
                        'accident_number': acc_no,
                        'accident_name': g('accident_name'),
                        'workplace': g('workplace'),
                        'accident_grade': g('accident_grade'),
                        'major_category': g('major_category'),
                        'injury_form': g('injury_form') or g('unjury_form'),
                        'injury_type': g('injury_type'),
                        'accident_date': g('accident_date'),
                        'day_of_week': g('day_of_week'),
                        'report_date': g('report_date'),
                        'building': g('building'),
                        'floor': g('floor'),
                        'location_category': g('location_category'),
                        'location_detail': g('location_detail'),
                        'custom_data': '{}',
                        'is_deleted': 0,
                        'created_at': created_val
                    }

                    update_cols = [
                        'accident_name','workplace','accident_grade','major_category',
                        'injury_form','injury_type','accident_date','day_of_week','report_date',
                        'building','floor','location_category','location_detail'
                    ]

                    safe_upsert(conn, 'accidents_cache', data, conflict_cols=['accident_number'], update_cols=update_cols)
                    processed += 1

                if not processed:
                    raise ValueError("No valid accident identifiers")
            count_rows(applied=processed)

            print(f"[SUCCESS] ✅ 사고 데이터 {processed}건 업서트 완료 (기존값 보존)")
            return True

        except Exception as e:
            print(f"[ERROR] ❌ 사고 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_employees_from_external_db(self):
        """전용 PostgreSQL DB에서 임직원 데이터를 조회하여 employees_cache에 동기화"""
        try:
            if not self.config.has_option('LOCAL_DATA_QUERIES', 'EMPLOYEE_QUERY'):
                print("[WARNING] LOCAL_DATA_QUERIES.EMPLOYEE_QUERY가 config.ini에 정의되지 않았습니다.")
                return False

            query = self.config.get('LOCAL_DATA_QUERIES', 'EMPLOYEE_QUERY')
            print(f"[INFO] 실행할 임직원 쿼리: {query[:100]}...")
            
            print("[INFO] 전용 PostgreSQL DB에서 임직원 데이터 조회 시작...")
            df = execute_local_query(query)
            df = _normalize_df(df)
            print(f"[INFO] 임직원 데이터 조회 완료: {len(df)} 건")
            
            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 임직원 데이터가 없습니다.")
                return False
            
            # 전용 PostgreSQL 캐시에 저장
            with get_db_connection(self.local_db_path) as conn:
                cursor = conn.cursor()

                # 기존 캐시 데이터 삭제
                cursor.execute("DELETE FROM employees_cache")

                # DataFrame을 레코드 배열로 변환하여 캐시에 삽입
                for _, row in df.iterrows():
                    cursor.execute('''
                        INSERT INTO employees_cache (
                            employee_id, employee_name, department_name
                        ) VALUES (%s, %s, %s)
                    ''', (
                        row.get('employee_id', ''),
                        row.get('employee_name', ''),
                        row.get('department_name', '')
                    ))

            count_rows(applied=len(df))
            
            print(f"[SUCCESS] ✅ 임직원 데이터 {len(df)}건 동기화 완료")
            return True
            
        except Exception as e:
            print(f"[ERROR] ❌ 임직원 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_departments_from_external_db(self):
        """외부 DB에서 부서 데이터 동기화"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 DEPARTMENT_EXTERNAL_QUERY 가져오기 (외부 DB용)
            query = self.config.get('MASTER_DATA_QUERIES', 'DEPARTMENT_QUERY')
            print(f"[INFO] 실행할 부서 쿼리: {query[:100]}...")
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 부서 데이터 조회 시작...")
            df = execute_SQL(query)
            print(f"[INFO] 부서 데이터 조회 완료: {len(df)} 건")
            
            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 부서 데이터가 없습니다.")
                return False
            
            # SQLite에 저장
            with get_db_connection(self.local_db_path) as conn:
                cursor = conn.cursor()

                # 기존 캐시 데이터 삭제
                cursor.execute("DELETE FROM departments_cache")

                # DataFrame을 레코드 배열로 변환하여 SQLite에 삽입
                for _, row in df.iterrows():
                    cursor.execute('''
                        INSERT INTO departments_cache (
                            dept_code, dept_name, parent_dept_code
                        ) VALUES (%s, %s, %s)
                    ''', (
                        row.get('dept_code', ''),
                        row.get('dept_name', ''),
                        row.get('parent_dept_code', ''),
                    ))

            count_rows(applied=len(df))
            
            print(f"[SUCCESS] ✅ 부서 데이터 {len(df)}건 동기화 완료")
            return True
            
        except Exception as e:
            print(f"[ERROR] ❌ 부서 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_buildings_from_external_db(self):
        """외부 DB에서 건물 데이터 동기화"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 BUILDING_EXTERNAL_QUERY 가져오기 (외부 DB용)
            query = self.config.get('MASTER_DATA_QUERIES', 'BUILDING_QUERY')
            print(f"[INFO] 실행할 건물 쿼리: {query[:100]}...")
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 건물 데이터 조회 시작...")
            df = execute_SQL(query)
            print(f"[INFO] 건물 데이터 조회 완료: {len(df)} 건")
            
            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 건물 데이터가 없습니다.")
                return False
            
            # SQLite에 저장
            with get_db_connection(self.local_db_path) as conn:
                cursor = conn.cursor()

                # 기존 캐시 데이터 삭제
                cursor.execute("DELETE FROM buildings_cache")

                # DataFrame을 레코드 배열로 변환하여 SQLite에 삽입
                for _, row in df.iterrows():
                    cursor.execute('''
                        INSERT INTO buildings_cache (
                            building_code, building_name, SITE, SITE_TYPE
                        ) VALUES (%s, %s, %s, %s)
                    ''', (
                        row.get('building_code', ''),
                        row.get('building_name', ''),
                        row.get('site', row.get('SITE', '')),  # 대소문자 모두 처리
                        row.get('site_type', row.get('SITE_TYPE', ''))  # 대소문자 모두 처리
                    ))

            count_rows(applied=len(df))
            
            print(f"[SUCCESS] ✅ 건물 데이터 {len(df)}건 동기화 완료")
            return True
            
        except Exception as e:
            print(f"[ERROR] ❌ 건물 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_contractors_from_external_db(self):
        """외부 DB에서 협력사 근로자 데이터 동기화"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 CONTRACTOR_EXTERNAL_QUERY 가져오기 (외부 DB용)
            query = self.config.get('MASTER_DATA_QUERIES', 'CONTRACTOR_QUERY')
            print(f"[INFO] 실행할 협력사 근로자 쿼리: {query[:100]}...")
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 협력사 근로자 데이터 조회 시작...")
            df = execute_SQL(query)
            print(f"[INFO] 협력사 근로자 데이터 조회 완료: {len(df)} 건")
            
            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 협력사 근로자 데이터가 없습니다.")
                return False
            
            # SQLite에 저장
            with get_db_connection(self.local_db_path) as conn:
                cursor = conn.cursor()

                # 기존 캐시 데이터 삭제
                cursor.execute("DELETE FROM contractors_cache")

                # DataFrame을 레코드 배열로 변환하여 SQLite에 삽입
                for _, row in df.iterrows():
                    cursor.execute('''
                        INSERT INTO contractors_cache (
                            worker_id, worker_name, company_name, business_number
                        ) VALUES (%s, %s, %s, %s)
                    ''', (
                        row.get('worker_id', ''),
                        row.get('worker_name', ''),
                        row.get('company_name', ''),
                        row.get('business_number', '')
                    ))

            count_rows(applied=len(df))
            
            print(f"[SUCCESS] ✅ 협력사 근로자 데이터 {len(df)}건 동기화 완료")
            return True
            
        except Exception as e:
            print(f"[ERROR] ❌ 협력사 근로자 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False

    def sync_divisions_from_external_db(self):
        """외부 DB에서 사업부 데이터 동기화"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False

        try:
            query = self.config.get('MASTER_DATA_QUERIES', 'DIVISION_QUERY')
            print(f"[INFO] 실행할 사업부 쿼리: {query[:100]}...")

            df = execute_SQL(query)
            df = _normalize_df(df)
            print(f"[INFO] 사업부 데이터 조회 완료: {len(df)} 건")

            count_rows(fetched=len(df))
            if df.empty:
                print("[WARNING] 조회된 사업부 데이터가 없습니다.")
                return False

            with get_db_connection(self.local_db_path) as conn:
                cursor = conn.cursor()

                cursor.execute("DELETE FROM divisions_cache")

                rows = []
                for _, row in df.iterrows():
                    code = str(row.get('division_code') or row.get('code') or '').strip()
                    name = str(row.get('division_name') or row.get('name') or '').strip()
                    if not code or not name:
                        continue
                    parent = str(row.get('parent_division_code') or row.get('parent_code') or row.get('parent') or '').strip()
                    level = row.get('division_level', row.get('level'))
                    level_int = _safe_int(level)
                    manager = str(row.get('division_manager') or row.get('manager') or '').strip()
                    location = str(row.get('division_location') or row.get('location') or '').strip()

                    rows.append((code, name, parent, level_int, manager, location))

                if rows:
                    cursor.executemany('''
                        INSERT INTO divisions_cache (
                            division_code, division_name, parent_division_code,
                            division_level, division_manager, division_location
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (division_code)
                        DO UPDATE SET
                            division_name = EXCLUDED.division_name,
                            parent_division_code = EXCLUDED.parent_division_code,
                            division_level = EXCLUDED.division_level,
                            division_manager = EXCLUDED.division_manager,
                            division_location = EXCLUDED.division_location
                    ''', rows)

                if not rows:
                    raise ValueError("No valid divisions")
            count_rows(applied=len(rows))

            print(f"[SUCCESS] ✅ 사업부 데이터 {len(rows)}건 동기화 완료")
            return True

        except Exception as e:
            print(f"[ERROR] ❌ 사업부 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_safety_instructions_from_external_db(self):
        """외부 DB에서 안전지시서 데이터 동기화"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 외부 DB용 쿼리 가져오기
            query = self.config.get('CONTENT_DATA_QUERIES', 'SAFETY_INSTRUCTIONS_QUERY') \
                if self.config.has_option('CONTENT_DATA_QUERIES', 'SAFETY_INSTRUCTIONS_QUERY') \
                else self.config.get('MASTER_DATA_QUERIES', 'SAFETY_INSTRUCTIONS_QUERY')
            print(f"[INFO] 실행할 안전지시서 쿼리: {query[:100]}...")
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 안전지시서 데이터 조회 시작...")
            df = execute_SQL(query)
            print(f"[INFO] 안전지시서 데이터 조회 완료: {len(df)} 건")
            
            if df.empty:
                print("[WARNING] 조회된 안전지시서 데이터가 없습니다.")
                return False
            
            # SQLite에 저장
            conn = get_db_connection(self.local_db_path, timeout=30.0)
            cursor = conn.cursor()
            
            
            # 트랜잭션 시작 (캐시 없이 직접 처리)
            cursor.execute("BEGIN")

            # 배치 삽입을 위한 데이터 준비 (동적 컬럼 방식)
            rows = []
            for _, row in df.iterrows():
                row_dict = _prepare_row_custom_data(row)

                custom_data = json.dumps(row_dict, ensure_ascii=False, default=str)

                # issue_number 추출
                issue_number = str(
                    row_dict.get('issue_number') or row_dict.get('발부번호') or ''
                ).strip()
                if not issue_number:
                    # UNIQUE 키가 비어 있으면 스킵
                    continue

                # 외부 created_at 추출 (Full Process처럼)
                created_at_str = (
                    row_dict.get('created_at') or
                    row_dict.get('CREATED_AT') or
                    row_dict.get('발부일') or
                    row_dict.get('작성일') or
                    row_dict.get('issue_date') or
                    row_dict.get('ISSUE_DATE') or
                    row_dict.get('등록일') or
                    row_dict.get('REG_DATE') or
                    row_dict.get('reg_date') or
                    ''
                )

                # 날짜 파싱
                created_dt = None
                if created_at_str:
                    # 다양한 날짜 형식 파싱 시도
                    for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d', '%d-%b-%y', '%d/%m/%Y']:
                        try:
                            created_dt = datetime.strptime(str(created_at_str).split('.')[0], fmt)
                            break
                        except:
                            continue
                if not created_dt:
                    created_dt = datetime.now()

                # created_dt를 문자열로 변환
                created_at_iso = created_dt.strftime('%Y-%m-%d %H:%M:%S') if created_dt else None

                rows.append((
                    issue_number,
                    custom_data,
                    created_at_iso,
                    0  # is_deleted = 0
                ))
            
            # 캐시 없이 직접 메인 테이블에 삽입 (PostgreSQL만 사용)
            for issue_number, custom_data, created_at_iso, is_deleted in rows:
                cursor.execute('''
                    INSERT INTO safety_instructions (issue_number, custom_data, created_at, is_deleted)
                    VALUES (%s, %s, %s::timestamp, %s)
                    ON CONFLICT (issue_number)
                    DO UPDATE SET
                        custom_data = EXCLUDED.custom_data,
                        created_at = EXCLUDED.created_at,
                        is_deleted = EXCLUDED.is_deleted,
                        updated_at = CURRENT_TIMESTAMP
                ''', (issue_number, custom_data, created_at_iso, is_deleted))
            
            conn.commit()
            conn.close()
            
            print(f"[SUCCESS] ✅ 안전지시서 데이터 {len(df)}건 동기화 완료")
            return True
            
        except Exception as e:
            print(f"[ERROR] ❌ 안전지시서 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_followsop_from_external_db(self):
        """외부 DB에서 FollowSOP 데이터 동기화 (동적 컬럼 방식)"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 외부 DB용 쿼리 가져오기
            if self.config.has_option('CONTENT_DATA_QUERIES', 'FOLLOWSOP_QUERY'):
                query = self.config.get('CONTENT_DATA_QUERIES', 'FOLLOWSOP_QUERY')
            elif self.config.has_option('MASTER_DATA_QUERIES', 'FOLLOWSOP_QUERY'):
                query = self.config.get('MASTER_DATA_QUERIES', 'FOLLOWSOP_QUERY')
            else:
                print("[WARNING] FOLLOWSOP_QUERY가 config.ini에 정의되지 않았습니다.")
                return False
                
            print(f"[INFO] 실행할 FollowSOP 쿼리: {query[:100]}...")
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 FollowSOP 데이터 조회 시작...")
            df = execute_SQL(query)
            print(f"[INFO] FollowSOP 데이터 조회 완료: {len(df)} 건")
            
            if df.empty:
                print("[WARNING] 조회된 FollowSOP 데이터가 없습니다.")
                return False
            
            # SQLite에 저장
            conn = get_db_connection(self.local_db_path, timeout=30.0)
            cursor = conn.cursor()
            
            
            # 트랜잭션 시작 (캐시 없이 직접 처리)
            cursor.execute("BEGIN")
            
            # 배치 삽입을 위한 데이터 준비 (동적 컬럼 방식)
            print(f"[DEBUG] FollowSOP DataFrame 컬럼: {list(df.columns)}")
            rows = []
            date_counters = {}  # Track counters for each date within this batch
            for idx, row in df.iterrows():
                row_dict = _prepare_row_custom_data(row)
                custom_data = json.dumps(row_dict, ensure_ascii=False, default=str)

                created_at_str = (
                    row_dict.get('created_at') or
                    row_dict.get('CREATED_AT') or
                    row_dict.get('작업일자') or
                    row_dict.get('work_date') or
                    row_dict.get('WORK_DATE') or
                    row_dict.get('등록일') or
                    row_dict.get('REG_DATE') or
                    row_dict.get('reg_date') or
                    ''
                )

                # 날짜 파싱 시도
                created_dt = None
                try:
                    if created_at_str:
                        # 다양한 날짜 형식 파싱 시도
                        for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d', '%d-%b-%y', '%d/%m/%Y']:
                            try:
                                created_dt = datetime.strptime(str(created_at_str).split('.')[0], fmt)
                                break
                            except:
                                continue
                        else:
                            # 파싱 실패시 현재 시간 사용
                            print(f"[WARNING] 날짜 파싱 실패: {created_at_str}, 현재 시간 사용")
                            created_dt = datetime.now()
                    else:
                        # 날짜 필드가 없으면 현재 시간 사용
                        print(f"[WARNING] 날짜 필드 없음, 현재 시간 사용")
                        created_dt = datetime.now()

                    # FS 형식 번호 생성 - PostgreSQL에서 직접 조회
                    date_str = created_dt.strftime('%y%m%d')

                    # Check if we already have a counter for this date in current batch
                    if date_str in date_counters:
                        # Use the next counter from our batch tracking
                        new_counter = date_counters[date_str] + 1
                    else:
                        # First time seeing this date in batch, query DB for last number
                        pattern = f'FS{date_str}%'
                        cursor.execute('''
                            SELECT work_req_no FROM follow_sop
                            WHERE work_req_no LIKE %s
                            ORDER BY work_req_no DESC
                            LIMIT 1
                        ''', (pattern,))

                        last_result = cursor.fetchone()
                        if last_result and len(last_result[0]) == 12:  # FS(2) + YYMMDD(6) + NNNN(4) = 12
                            try:
                                last_counter = int(last_result[0][8:12])  # Extract exactly 4 digits
                                new_counter = last_counter + 1
                            except ValueError:
                                new_counter = 1  # Start from 1 if parsing fails
                        else:
                            new_counter = 1  # Start from 1 for new date

                    # Update counter for this date
                    date_counters[date_str] = new_counter
                    work_req_no = f'FS{date_str}{new_counter:04d}'
                except Exception as e:
                    # 번호 생성 실패시 원본 사용 또는 새 형식으로 생성
                    work_req_no = str(
                        row_dict.get('work_req_no') or
                        row_dict.get('작업요청번호') or
                        row_dict.get('work_request_number') or
                        ''
                    ).strip()
                    if not work_req_no:
                        # 새 형식으로 fallback: FSYYMMDDNNNN
                        # idx가 크면 모듈로 연산으로 제한
                        created_dt = datetime.now()
                        date_str = created_dt.strftime('%y%m%d')
                        safe_counter = (idx % 9999) + 1  # 1-9999 범위로 제한
                        work_req_no = f'FS{date_str}{safe_counter:04d}'
                    else:
                        created_dt = datetime.now()

                if idx == 0:  # 첫 번째 행만 디버깅
                    print(f"[DEBUG] work_req_no: {work_req_no}")
                    print(f"[DEBUG] custom_data 길이: {len(custom_data)}")
                    print(f"[DEBUG] created_dt: {created_dt}")

                # created_dt를 문자열로 변환하여 저장
                created_at_iso = created_dt.strftime('%Y-%m-%d %H:%M:%S') if created_dt else None
                rows.append((work_req_no, custom_data, created_at_iso))
            
            # 캐시 없이 직접 메인 테이블에 삽입 (PostgreSQL만 사용)
            for work_req_no, custom_data, created_at_iso in rows:
                cursor.execute('''
                    INSERT INTO follow_sop (work_req_no, custom_data, created_at, is_deleted)
                    VALUES (%s, %s, %s::timestamp, 0)
                    ON CONFLICT (work_req_no) DO NOTHING
                ''', (work_req_no, custom_data, created_at_iso))
            
            # 동기화된 데이터 활성화 (삭제 상태 해제)
            for work_req_no, _, _ in rows:
                cursor.execute('''
                    UPDATE follow_sop SET is_deleted = 0
                    WHERE work_req_no = %s
                ''', (work_req_no,))
            
            conn.commit()
            conn.close()
            
            print(f"[SUCCESS] ✅ FollowSOP 데이터 {len(df)}건 동기화 완료")
            return True
            
        except Exception as e:
            print(f"[ERROR] ❌ FollowSOP 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
    
    def sync_fullprocess_from_external_db(self):
        """외부 DB에서 FullProcess 데이터 동기화 (동적 컬럼 방식)"""
        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False
        
        try:
            # config.ini에서 외부 DB용 쿼리 가져오기
            if self.config.has_option('CONTENT_DATA_QUERIES', 'FULLPROCESS_QUERY'):
                query = self.config.get('CONTENT_DATA_QUERIES', 'FULLPROCESS_QUERY')
            elif self.config.has_option('MASTER_DATA_QUERIES', 'FULLPROCESS_QUERY'):
                query = self.config.get('MASTER_DATA_QUERIES', 'FULLPROCESS_QUERY')
            else:
                print("[WARNING] FULLPROCESS_QUERY가 config.ini에 정의되지 않았습니다.")
                return False
                
            print(f"[INFO] 실행할 FullProcess 쿼리: {query[:100]}...")
            
            # 외부 DB에서 데이터 조회
            print("[INFO] IQADB_CONNECT3을 사용하여 FullProcess 데이터 조회 시작...")
            df = execute_SQL(query)
            df = _normalize_df(df)
            df = df.replace({'None': None, 'null': None, 'NULL': None})
            print(f"[INFO] FullProcess 데이터 조회 완료: {len(df)} 건")
            
            if df.empty:
                print("[WARNING] 조회된 FullProcess 데이터가 없습니다.")
                return False
            
            # SQLite에 저장
            conn = get_db_connection(self.local_db_path, timeout=30.0)
            cursor = conn.cursor()
            
            
            # 트랜잭션 시작 (캐시 없이 직접 처리)
            cursor.execute("BEGIN")
            
            # 배치 삽입을 위한 데이터 준비 (동적 컬럼 방식)
            print(f"[DEBUG] FullProcess DataFrame 컬럼: {list(df.columns)}")
            rows = []
            date_counters = {}  # Track counters for each date within this batch
            for idx, row in df.iterrows():
                row_dict = _prepare_row_custom_data(row)

                custom_data = json.dumps(row_dict, ensure_ascii=False, default=str)

                created_at_str = (
                    row_dict.get('created_at') or
                    row_dict.get('CREATED_AT') or
                    row_dict.get('평가일자') or
                    row_dict.get('process_date') or
                    row_dict.get('PROCESS_DATE') or
                    row_dict.get('등록일') or
                    row_dict.get('REG_DATE') or
                    row_dict.get('reg_date') or
                    ''
                )

                # 날짜 파싱 시도
                try:
                    if created_at_str:
                        # 다양한 날짜 형식 파싱 시도
                        for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d', '%d-%b-%y', '%d/%m/%Y']:
                            try:
                                created_dt = datetime.strptime(str(created_at_str).split('.')[0], fmt)
                                break
                            except:
                                continue
                        else:
                            # 파싱 실패시 현재 시간 사용
                            print(f"[WARNING] 날짜 파싱 실패: {created_at_str}, 현재 시간 사용")
                            created_dt = datetime.now()
                    else:
                        # 날짜 필드가 없으면 현재 시간 사용
                        print(f"[WARNING] 날짜 필드 없음, 현재 시간 사용")
                        created_dt = datetime.now()

                    # FP 형식 번호 생성 - PostgreSQL에서 직접 조회
                    date_str = created_dt.strftime('%y%m%d')

                    # Check if we already have a counter for this date in current batch
                    if date_str in date_counters:
                        # Use the next counter from our batch tracking
                        new_counter = date_counters[date_str] + 1
                    else:
                        # First time seeing this date in batch, query DB for last number
                        pattern = f'FP{date_str}%'
                        cursor.execute('''
                            SELECT fullprocess_number FROM full_process
                            WHERE fullprocess_number LIKE %s
                            ORDER BY fullprocess_number DESC
                            LIMIT 1
                        ''', (pattern,))

                        last_result = cursor.fetchone()
                        if last_result and len(last_result[0]) == 13:  # FP(2) + YYMMDD(6) + NNNNN(5) = 13
                            try:
                                last_counter = int(last_result[0][8:13])  # Extract exactly 5 digits
                                new_counter = last_counter + 1
                            except ValueError:
                                new_counter = 1  # Start from 1 if parsing fails
                        else:
                            new_counter = 1  # Start from 1 for new date

                    # Update counter for this date
                    date_counters[date_str] = new_counter
                    fullprocess_number = f'FP{date_str}{new_counter:05d}'
                except Exception as e:
                    # 번호 생성 실패시 원본 사용 또는 새 형식으로 생성
                    fullprocess_number = str(
                        row_dict.get('fullprocess_number') or
                        row_dict.get('프로세스번호') or
                        row_dict.get('process_number') or
                        ''
                    ).strip()
                    if not fullprocess_number:
                        # 새 형식으로 fallback: FPYYMMDDNNNNN
                        # idx가 크면 모듈로 연산으로 제한
                        created_dt = datetime.now()
                        date_str = created_dt.strftime('%y%m%d')
                        safe_counter = (idx % 99999) + 1  # 1-99999 범위로 제한
                        fullprocess_number = f'FP{date_str}{safe_counter:05d}'
                
                if idx == 0:  # 첫 번째 행만 디버깅
                    print(f"[DEBUG] fullprocess_number: {fullprocess_number}")
                    print(f"[DEBUG] custom_data 길이: {len(custom_data)}")
                
                # created_dt를 문자열로 변환하여 저장
                created_at_iso = created_dt.strftime('%Y-%m-%d %H:%M:%S') if created_dt else None
                rows.append((fullprocess_number, custom_data, created_at_iso))
            
            # 캐시 없이 직접 메인 테이블에 삽입 (PostgreSQL만 사용)
            for idx, (fullprocess_number, custom_data, created_at_iso) in enumerate(rows):
                # 중복 체크: 이미 존재하는 번호면 새로 생성
                cursor.execute('''
                    SELECT 1 FROM full_process WHERE fullprocess_number = %s
                ''', (fullprocess_number,))

                if cursor.fetchone():
                    # 중복이면 새 번호 생성 (날짜 + 인덱스 기반)
                    from id_generator import generate_fullprocess_number
                    if created_at_iso:
                        created_dt = datetime.strptime(created_at_iso, '%Y-%m-%d %H:%M:%S')
                    else:
                        created_dt = datetime.now()

                    # PostgreSQL에서 마지막 번호 조회
                    date_str = created_dt.strftime('%y%m%d')
                    pattern = f'FP{date_str}%'
                    cursor.execute('''
                        SELECT fullprocess_number FROM full_process
                        WHERE fullprocess_number LIKE %s
                        ORDER BY fullprocess_number DESC
                        LIMIT 1
                    ''', (pattern,))

                    last_result = cursor.fetchone()
                    if last_result and len(last_result[0]) >= 13:  # FPYYMMDDNNNNN 최소 13자리
                        try:
                            last_counter = int(last_result[0][8:13])  # FP(2) + YYMMDD(6) 이후 5자리만
                            new_counter = last_counter + 1
                        except ValueError:
                            new_counter = 1
                    else:
                        new_counter = 1

                    fullprocess_number = f'FP{date_str}{new_counter:05d}'

                # INSERT (중복 체크 완료)
                cursor.execute('''
                    INSERT INTO full_process (fullprocess_number, custom_data, created_at, is_deleted)
                    VALUES (%s, %s, %s::timestamp, 0)
                ''', (fullprocess_number, custom_data, created_at_iso))
            
            # 동기화된 데이터 활성화 (삭제 상태 해제)
            for fullprocess_number, _, _ in rows:
                cursor.execute('''
                    UPDATE full_process SET is_deleted = 0
                    WHERE fullprocess_number = %s
                ''', (fullprocess_number,))
            
            conn.commit()
            conn.close()
            
            print(f"[SUCCESS] ✅ FullProcess 데이터 {len(df)}건 동기화 완료")
            return True

        except Exception as e:
            print(f"[ERROR] ❌ FullProcess 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False

    def _sync_subcontract_board_from_external(self, query_keys, table_name, id_column, date_candidates, generator_import_path, board_name):
        if not IQADB_AVAILABLE:
            print(f"[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다. ({board_name})")
            return False

        query = None
        for section in ('CONTENT_DATA_QUERIES', 'MASTER_DATA_QUERIES'):
            for key in query_keys:
                if self.config.has_option(section, key):
                    query = self.config.get(section, key)
                    break
            if query:
                break

        if not query:
            print(f"[WARNING] {board_name} 쿼리가 config.ini에 정의되지 않았습니다.")
            return False

        print(f"[INFO] 실행할 {board_name} 쿼리: {query[:100]}...")
        df = execute_SQL(query)
        df = _normalize_df(df)
        print(f"[INFO] {board_name} 데이터 조회 완료: {len(df)} 건")

        if df.empty:
            print(f"[WARNING] 조회된 {board_name} 데이터가 없습니다.")
            return False

        module_name, func_name = generator_import_path.rsplit('.', 1)
        generator_func = getattr(__import__(module_name, fromlist=[func_name]), func_name)

        conn = get_db_connection(self.local_db_path, timeout=30.0)
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN")
            processed = 0
            for _, row in df.iterrows():
                row_dict = _prepare_row_custom_data(row)

                created_value = _first_non_empty(row_dict, date_candidates)
                created_dt = _coerce_datetime_value(created_value) or datetime.now()
                created_at_iso = created_dt.strftime('%Y-%m-%d %H:%M:%S')

                identifier = _first_non_empty(row_dict, [id_column])
                identifier = (str(identifier).strip() if identifier else '')
                if not identifier:
                    identifier = generator_func(self.local_db_path, created_dt)

                row_dict[id_column] = identifier
                if not _row_get(row_dict, 'created_at'):
                    row_dict['created_at'] = created_at_iso

                custom_json = json.dumps(row_dict, ensure_ascii=False, default=str)

                cursor.execute(
                    f"""
                    INSERT INTO {table_name} ({id_column}, custom_data, created_at, is_deleted, updated_at)
                    VALUES (%s, %s, %s::timestamp, 0, %s::timestamp)
                    ON CONFLICT ({id_column}) DO UPDATE
                    SET custom_data = EXCLUDED.custom_data,
                        updated_at = EXCLUDED.updated_at,
                        is_deleted = 0
                    """,
                    (identifier, custom_json, created_at_iso, created_at_iso),
                )
                processed += 1

            conn.commit()
            print(f"[SUCCESS] ✅ {board_name} 데이터 {processed}건 동기화 완료")
            return True
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            print(f"[ERROR] ❌ {board_name} 데이터 동기화 실패: {e}")
            traceback.print_exc()
            return False
        finally:
            conn.close()

    def sync_subcontract_approval_from_external_db(self):
        return self._sync_subcontract_board_from_external(
            query_keys=['SUBCONTRACT_APPROVAL_QUERY'],
            table_name='subcontract_approval',
            id_column='approval_number',
            date_candidates=[
                'created_at',
                'application_date',
                'approval_issue_date',
                'approval_start_date',
                'approval_end_date',
                'ehs_evaluation_date',
            ],
            generator_import_path='id_generator.generate_subcontract_approval_number',
            board_name='Subcontract Approval',
        )

    def sync_subcontract_report_from_external_db(self):
        return self._sync_subcontract_board_from_external(
            query_keys=['SUBCONTRACT_REPORT_QUERY'],
            table_name='subcontract_report',
            id_column='report_number',
            date_candidates=[
                'created_at',
                'submission_date',
                'accept_date',
                'subcontract_start_date',
                'subcontract_end_date',
            ],
            generator_import_path='id_generator.generate_subcontract_report_number',
            board_name='Subcontract Report',
        )

    def sync_partner_change_requests_from_external_db(self):
        """외부 DB에서 Partner Change Requests 데이터 동기화 (동적 컬럼 방식)"""
        print("\n" + "="*80)
        print("[DEBUG] Partner Change Requests 동기화 시작")
        print("="*80)

        if not IQADB_AVAILABLE:
            print("[ERROR] IQADB_CONNECT3 모듈을 사용할 수 없습니다.")
            return False

        try:
            # config.ini에서 외부 DB용 쿼리 가져오기
            print("[DEBUG-1] config.ini에서 쿼리 찾기...")
            if self.config.has_option('CONTENT_DATA_QUERIES', 'PARTNER_CHANGE_REQUESTS_QUERY'):
                query = self.config.get('CONTENT_DATA_QUERIES', 'PARTNER_CHANGE_REQUESTS_QUERY')
                print("[DEBUG-1] CONTENT_DATA_QUERIES 섹션에서 쿼리 발견")
            elif self.config.has_option('MASTER_DATA_QUERIES', 'PARTNER_CHANGE_REQUESTS_QUERY'):
                query = self.config.get('MASTER_DATA_QUERIES', 'PARTNER_CHANGE_REQUESTS_QUERY')
                print("[DEBUG-1] MASTER_DATA_QUERIES 섹션에서 쿼리 발견")
            else:
                print("[WARNING] PARTNER_CHANGE_REQUESTS_QUERY가 config.ini에 정의되지 않았습니다.")
                return False

            print(f"[DEBUG-2] 실행할 쿼리: {query}")

            # 외부 DB에서 데이터 조회
            print("[DEBUG-3] 외부 DB 연결 시도...")
            try:
                df = execute_SQL(query)
                print(f"[DEBUG-3] 외부 DB 조회 성공: {len(df)} 건")
            except Exception as db_error:
                print(f"[ERROR] 외부 DB 조회 실패: {db_error}")
                print(f"[ERROR] 쿼리 구문: {query}")
                traceback.print_exc()
                return False

            if df.empty:
                print("[WARNING] 조회된 Partner Change Requests 데이터가 없습니다.")
                return False

            # DataFrame 컬럼 상세 분석
            print(f"[DEBUG-4] DataFrame 컬럼 목록: {list(df.columns)}")
            print(f"[DEBUG-4] DataFrame 샘플 (첫 2행):")
            for idx, row in df.head(2).iterrows():
                print(f"  Row {idx}:")
                for col in df.columns:
                    val = row[col]
                    print(f"    {col}: {val} (type: {type(val).__name__})")

            # PostgreSQL 연결
            print("[DEBUG-5] PostgreSQL 연결 시도...")
            conn = None
            cursor = None
            try:
                conn = get_db_connection()
                cursor = conn.cursor()
                print("[DEBUG-5] PostgreSQL 연결 성공")
            except Exception as pg_error:
                print(f"[ERROR] PostgreSQL 연결 실패: {pg_error}")
                traceback.print_exc()
                return False

            try:
                # partner_change_requests 본 테이블이 이미 있으면 스킵
                print("[DEBUG-6] 테이블 존재 확인...")
                cursor.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_name = 'partner_change_requests'
                    )
                """)
                table_exists = cursor.fetchone()[0]
                print(f"[DEBUG-6] 테이블 존재 여부: {table_exists}")

                if table_exists:
                    # 테이블이 이미 있으면 NOT NULL 제약 조건 제거
                    print("[DEBUG-6.5] 기존 테이블의 NOT NULL 제약 조건 제거 중...")
                    try:
                        # 모든 텍스트 컬럼의 NOT NULL 제거 (NULL 허용)
                        alter_statements = [
                            "ALTER TABLE partner_change_requests ALTER COLUMN requester_name DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN requester_department DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN company_name DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN business_number DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN change_type DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN current_value DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN new_value DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN change_reason DROP NOT NULL",
                            "ALTER TABLE partner_change_requests ALTER COLUMN other_info DROP NOT NULL"
                        ]
                        for stmt in alter_statements:
                            try:
                                cursor.execute(stmt)
                                print(f"  ✓ {stmt.split('COLUMN')[1].split('DROP')[0].strip()} NULL 허용")
                            except Exception as alter_err:
                                # 이미 NULL 허용인 경우 무시
                                pass
                        conn.commit()
                        print("[DEBUG-6.5] NOT NULL 제약 조건 제거 완료")
                    except Exception as alter_error:
                        print(f"[WARNING] ALTER 실행 중 오류 (무시): {alter_error}")
                        conn.rollback()

                if not table_exists:
                    print("[DEBUG-7] 테이블 생성 시작...")
                    try:
                        cursor.execute('''
                            CREATE TABLE partner_change_requests (
                                id SERIAL PRIMARY KEY,
                                request_number TEXT UNIQUE,
                                requester_name TEXT,
                                requester_department TEXT,
                                company_name TEXT,
                                business_number TEXT,
                                change_type TEXT,
                                current_value TEXT,
                                new_value TEXT,
                                change_reason TEXT,
                                status TEXT DEFAULT 'pending',
                                custom_data JSONB DEFAULT '{}',
                                other_info TEXT,
                                final_check_date DATE,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                is_deleted INTEGER DEFAULT 0
                            )
                        ''')
                        conn.commit()
                        print("[DEBUG-7] 테이블 생성 성공")
                    except Exception as create_error:
                        print(f"[ERROR] 테이블 생성 실패: {create_error}")
                        traceback.print_exc()
                        conn.rollback()
                        return False

                # 배치 삽입을 위한 데이터 준비 (동적 컬럼 방식)
                print(f"[DEBUG-8] 데이터 준비 시작...")
                print(f"[DEBUG-8] 총 처리할 행 수: {len(df)}")

                # DataFrame을 created_at 기준으로 오름차순 정렬 (오래된 것부터)
                # 먼저 created_at 컬럼 찾기
                date_col = None
                for col in ['created_at', 'CREATED_AT', '등록일', 'REG_DATE', 'reg_date']:
                    if col in df.columns:
                        date_col = col
                        break

                if date_col:
                    df_sorted = df.sort_values(by=date_col, ascending=True).reset_index(drop=True)
                    print(f"[DEBUG-8] DataFrame을 {date_col} 기준으로 오름차순 정렬")
                else:
                    df_sorted = df
                    print("[DEBUG-8] 날짜 컬럼을 찾을 수 없어 원본 순서 유지")

                rows = []
                for idx, row in df_sorted.iterrows():
                    if idx == 0:
                        print(f"\n[DEBUG-9] 첫 번째 행 상세 분석:")
                    # 모든 데이터를 custom_data에 JSON으로 저장
                    row_dict = row.to_dict() if hasattr(row, 'to_dict') else dict(row)
                    # 날짜 타입들을 안전하게 문자열로 변환
                    for k, v in row_dict.items():
                        if isinstance(v, (pd.Timestamp, datetime, date)) or str(type(v)).endswith(("numpy.datetime64'>", "numpy.timedelta64'>")):
                            row_dict[k] = str(v)
                        elif pd.isna(v):
                            row_dict[k] = None
                    # detailed_content 분리 (full_process 방식)
                    detailed_content = row_dict.pop('detailed_content', '') if 'detailed_content' in row_dict else ''

                    # custom_data는 detailed_content 제외한 나머지만 저장
                    custom_data = json.dumps(row_dict, ensure_ascii=False, default=str)

                    # 외부 created_at 추출 (Full Process처럼)
                    created_at_str = (row.get('created_at', '') or
                                    row.get('CREATED_AT', '') or
                                    row.get('등록일', '') or
                                    row.get('REG_DATE', '') or
                                    row.get('reg_date', ''))

                    # 날짜 파싱
                    created_dt = None
                    if created_at_str:
                        # 다양한 날짜 형식 파싱 시도
                        for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d', '%d-%b-%y', '%d/%m/%Y']:
                            try:
                                created_dt = datetime.strptime(str(created_at_str).split('.')[0], fmt)
                                break
                            except:
                                continue
                    if not created_dt:
                        created_dt = datetime.now()

                    # request_number 생성: CRYYMMNNN 형식 (외부 created_at 기준!)
                    yymm = created_dt.strftime('%y%m')  # 외부 날짜 기준!

                    # 원본에 request_number가 있으면 그대로 사용
                    if row.get('request_number'):
                        request_number = row.get('request_number')
                    else:
                        # 해당 월의 마지막 번호 찾기 (현재 row까지만 고려)
                        month_count = 0
                        for prev_idx in range(idx):
                            prev_row = df_sorted.iloc[prev_idx]
                            prev_created = prev_row.get('created_at', '') or prev_row.get('CREATED_AT', '') or prev_row.get('등록일', '')
                            if prev_created:
                                try:
                                    prev_dt = datetime.strptime(str(prev_created).split('.')[0], '%Y-%m-%d %H:%M:%S')
                                    if prev_dt.strftime('%y%m') == yymm:
                                        month_count += 1
                                except:
                                    pass

                        # DB에서도 확인 (이미 존재하는 번호)
                        cursor.execute("""
                            SELECT request_number
                            FROM partner_change_requests
                            WHERE request_number LIKE %s
                            ORDER BY request_number DESC
                            LIMIT 1
                        """, (f"CR{yymm}%",))
                        last_num = cursor.fetchone()

                        db_last_seq = 0
                        if last_num:
                            try:
                                db_last_seq = int(last_num[0][6:9])  # CR2412001 -> 001
                            except:
                                pass

                        # 더 큰 값 사용 (DB 또는 현재 카운트)
                        next_seq = max(db_last_seq, month_count) + 1
                        request_number = f"CR{yymm}{next_seq:03d}"
                    requester_name = row.get('requester_name', '')
                    requester_department = row.get('requester_department', '')
                    company_name = row.get('company_name', '')
                    business_number = row.get('business_number', '')
                    change_type = row.get('change_type', '')
                    current_value = row.get('current_value', '')
                    new_value = row.get('new_value', '')
                    change_reason = row.get('change_reason', '')
                    status = row.get('status', 'pending')
                    other_info = row.get('other_info', '')
                    final_check_date = row.get('final_check_date', None)
                    if idx == 0:
                        print(f"[DEBUG-10] final_check_date 원본: {final_check_date} (type: {type(final_check_date).__name__})")

                    if final_check_date and pd.notna(final_check_date):
                        try:
                            # 문자열을 date 객체로 변환
                            final_check_date = pd.to_datetime(final_check_date).date()
                            if idx == 0:
                                print(f"[DEBUG-10] final_check_date 변환 성공: {final_check_date} (type: {type(final_check_date).__name__})")
                        except Exception as date_error:
                            if idx == 0:
                                print(f"[DEBUG-10] final_check_date 변환 실패: {date_error}")
                            final_check_date = None

                    # created_dt를 문자열로 변환 (디버깅 전에 먼저 정의!)
                    created_at_iso = created_dt.strftime('%Y-%m-%d %H:%M:%S') if created_dt else None

                    if idx == 0:  # 첫 번째 행만 디버깅
                        print(f"[DEBUG-11] 생성된 데이터:")
                        print(f"  request_number: {request_number}")
                        print(f"  requester_name: {requester_name}")
                        print(f"  requester_department: {requester_department}")
                        print(f"  company_name: {company_name}")
                        print(f"  business_number: {business_number}")
                        print(f"  change_type: {change_type}")
                        print(f"  current_value: {current_value[:50] if current_value else 'None'}...")
                        print(f"  new_value: {new_value[:50] if new_value else 'None'}...")
                        print(f"  change_reason: {change_reason[:50] if change_reason else 'None'}...")
                        print(f"  status: {status}")
                        print(f"  other_info: {other_info[:50] if other_info else 'None'}...")
                        print(f"  final_check_date: {final_check_date}")
                        print(f"  custom_data 길이: {len(custom_data)}")
                        print(f"  created_at_iso: {created_at_iso}")

                    rows.append((
                        request_number, requester_name, requester_department,
                        company_name, business_number, change_type,
                        current_value, new_value, change_reason,
                        status, other_info, final_check_date, custom_data,
                        created_at_iso  # created_at 추가!
                    ))

                # 각 row를 개별적으로 삽입하여 에러 확인
                print(f"\n[DEBUG-12] 데이터 삽입 시작...")
                print(f"[DEBUG-12] 총 {len(rows)}개 레코드 삽입 예정")
                success_count = 0
                error_count = 0

                # 트랜잭션 상태 확인
                try:
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
                    print("[DEBUG-13] 트랜잭션 상태: 정상")
                except Exception as tx_check:
                    print(f"[ERROR] 트랜잭션 상태 이상: {tx_check}")
                    conn.rollback()
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    print("[DEBUG-13] 트랜잭션 재시작")

                for row_idx, row_data in enumerate(rows):
                    if row_idx == 0:
                        print(f"\n[DEBUG-14] 첫 번째 INSERT 시도:")
                        print(f"  row_data 개수: {len(row_data)}")
                        print(f"  request_number: {row_data[0]}")
                        print(f"  final_check_date: {row_data[11]} (type: {type(row_data[11]).__name__})")
                        print(f"  created_at: {row_data[13]} (type: {type(row_data[13]).__name__})")

                    try:
                        cursor.execute('''
                                INSERT INTO partner_change_requests
                                (request_number, requester_name, requester_department,
                                 company_name, business_number, change_type,
                                 current_value, new_value, change_reason,
                                 status, other_info, final_check_date, custom_data, created_at, is_deleted)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::timestamp, 0)
                            ON CONFLICT(request_number) DO UPDATE SET
                                requester_name = EXCLUDED.requester_name,
                                requester_department = EXCLUDED.requester_department,
                                company_name = EXCLUDED.company_name,
                                business_number = EXCLUDED.business_number,
                                change_type = EXCLUDED.change_type,
                                current_value = EXCLUDED.current_value,
                                new_value = EXCLUDED.new_value,
                                change_reason = EXCLUDED.change_reason,
                                status = EXCLUDED.status,
                                other_info = EXCLUDED.other_info,
                                final_check_date = EXCLUDED.final_check_date,
                                custom_data = EXCLUDED.custom_data,
                                created_at = EXCLUDED.created_at,
                                is_deleted = 0,
                                updated_at = CURRENT_TIMESTAMP
                        ''', row_data)
                        success_count += 1
                        if row_idx == 0:
                            print(f"[DEBUG-14] 첫 번째 INSERT 성공!")
                    except Exception as row_error:
                        error_count += 1
                        print(f"\n[ERROR-INSERT] Row {row_idx} 삽입 실패")
                        print(f"  request_number: {row_data[0]}")
                        print(f"  에러 타입: {type(row_error).__name__}")
                        print(f"  에러 메시지: {str(row_error)}")

                        if error_count <= 3:  # 처음 3개 에러만 상세 출력
                            print(f"  전체 데이터 타입 확인:")
                            for i, val in enumerate(row_data):
                                field_names = ['request_number', 'requester_name', 'requester_department',
                                             'company_name', 'business_number', 'change_type',
                                             'current_value', 'new_value', 'change_reason',
                                             'status', 'other_info', 'final_check_date',
                                             'custom_data', 'created_at']
                                if i < len(field_names):
                                    print(f"    {field_names[i]}: {type(val).__name__} = {str(val)[:50] if val else 'None'}")

                        # 트랜잭션 상태 재확인
                        try:
                            cursor.execute("SELECT 1")
                            print(f"  트랜잭션 상태: 여전히 정상")
                        except:
                            print(f"  트랜잭션 상태: ABORTED - 재시작 필요")
                            conn.rollback()
                            conn = get_db_connection()
                            cursor = conn.cursor()

                print(f"\n[DEBUG-15] 삽입 완료")
                print(f"  성공: {success_count}개")
                print(f"  실패: {error_count}개")

                # detailed_content를 partner_change_request_details 테이블에 저장 (full_process 방식)
                if success_count > 0:
                    print("[INFO] partner_change_request_details 테이블 업데이트 시작...")
                    detail_count = 0
                    for idx, row in df.iterrows():
                        # detailed_content 추출
                        row_dict = row.to_dict() if hasattr(row, 'to_dict') else dict(row)
                        detailed_content = row_dict.get('detailed_content', '')

                        if detailed_content:
                            # request_number 재생성 (외부 created_at 기준으로)
                            # 외부 created_at 추출 (위와 동일)
                            created_at_str = (row.get('created_at', '') or
                                            row.get('CREATED_AT', '') or
                                            row.get('등록일', '') or
                                            row.get('REG_DATE', '') or
                                            row.get('reg_date', ''))

                            created_dt = None
                            if created_at_str:
                                for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d']:
                                    try:
                                        created_dt = datetime.strptime(str(created_at_str).split('.')[0], fmt)
                                        break
                                    except:
                                        continue
                            if not created_dt:
                                created_dt = datetime.now()

                            yymm = created_dt.strftime('%y%m')  # 외부 날짜 기준!
                            request_number = row.get('request_number', f"CR{yymm}{idx+1:03d}")

                            try:
                                cursor.execute('''
                                    INSERT INTO partner_change_request_details
                                    (request_number, detailed_content, created_at, updated_at)
                                    VALUES (%s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                                    ON CONFLICT(request_number) DO UPDATE SET
                                        detailed_content = EXCLUDED.detailed_content,
                                        updated_at = CURRENT_TIMESTAMP
                                ''', (request_number, detailed_content))
                                detail_count += 1
                            except Exception as detail_error:
                                print(f"[WARNING] Details 저장 실패 - {request_number}: {detail_error}")

                    print(f"[INFO] partner_change_request_details: {detail_count}개 저장")

                if success_count > 0:
                    print(f"\n[DEBUG-16] 커밋 시도 (성공 {success_count}개)...")
                    try:
                        conn.commit()
                        print("[DEBUG-16] 커밋 성공!")
                    except Exception as commit_error:
                        print(f"[ERROR] 커밋 실패: {commit_error}")
                        traceback.print_exc()
                        conn.rollback()
                        return False
                else:
                    print("[DEBUG-16] 모든 삽입 실패로 롤백")
                    conn.rollback()

                conn.close()
                print("="*80)
                print(f"[FINAL] Partner Change Requests 동기화 결과:")
                print(f"  - 전체: {len(df)}건")
                print(f"  - 성공: {success_count}건")
                print(f"  - 실패: {error_count}건")
                print("="*80)
                return success_count > 0

            except Exception as e:
                print(f"\n[ERROR-MAIN] 데이터 준비 중 예외 발생")
                print(f"  에러 타입: {type(e).__name__}")
                print(f"  에러 메시지: {e}")
                traceback.print_exc()
                if conn:
                    conn.rollback()
                    conn.close()
                return False

        except Exception as e:
            print(f"\n[ERROR-OUTER] 전체 함수 레벨 예외 발생")
            print(f"  에러 타입: {type(e).__name__}")
            print(f"  에러 메시지: {e}")
            traceback.print_exc()
            return False

    def get_partner_by_business_number(self, business_number):
        """사업자번호로 협력사 정보 조회 (캐시 + 상세정보 조인)"""
        conn = get_db_connection(self.local_db_path)
        
        query = '''
            SELECT 
                pc.*,
                pd.detailed_content AS detailed_content,
                pd.updated_at as detail_updated_at
            FROM partners_cache pc
            LEFT JOIN partner_details pd ON pc.business_number = pd.business_number
            WHERE pc.business_number = %s
        '''
        
        partner = conn.execute(query, (business_number,)).fetchone()
        conn.close()
        return partner
    
    def get_all_partners(self, page=1, per_page=10, filters=None):
        """협력사 목록 조회 (필터링 포함)"""
        conn = get_db_connection(self.local_db_path)
        
        # 기본 쿼리 (삭제되지 않은 데이터만)
        query = "SELECT * FROM partners_cache WHERE (is_deleted = 0 OR is_deleted IS NULL)"
        params = []
        
        # 필터 적용
        if filters:
            if filters.get('company_name'):
                query += " AND company_name LIKE %s"
                params.append(f"%{filters['company_name']}%")
            
            if filters.get('business_number'):
                query += " AND business_number LIKE %s"
                params.append(f"%{filters['business_number']}%")
            
            if filters.get('business_type_major'):
                query += " AND business_type_major = %s"
                params.append(filters['business_type_major'])
            
            if filters.get('business_type_minor'):
                query += " AND business_type_minor LIKE %s"
                params.append(f"%{filters['business_type_minor']}%")
            
            # 상시근로자 수 범위 필터
            if filters.get('workers_min'):
                query += " AND permanent_workers >= %s"
                params.append(filters['workers_min'])
            
            if filters.get('workers_max'):
                query += " AND permanent_workers <= %s"
                params.append(filters['workers_max'])
        
        # 전체 개수 조회
        count_query = query.replace("SELECT *", "SELECT COUNT(*)")
        total_count = conn.execute(count_query, params).fetchone()[0]
        
        # 페이징 적용 - 상시근로자 수 큰 순으로 정렬 (SQLite 호환)
        query += " ORDER BY (permanent_workers IS NULL), permanent_workers DESC, company_name LIMIT %s OFFSET %s"
        params.extend([per_page, (page - 1) * per_page])
        
        partners = conn.execute(query, params).fetchall()
        conn.close()
        
        return partners, total_count

class DatabaseConfig:
    """데이터베이스 설정 관리 클래스"""
    def __init__(self):
        self.config = config
        self.local_db_path = config.get('DATABASE', 'LOCAL_DB_PATH', fallback='portal.db')
        self.external_db_enabled = config.getboolean('DATABASE', 'EXTERNAL_DB_ENABLED', fallback=False)

    def get_connection(self, timeout: float = 10.0):
        """PostgreSQL 기본 연결을 반환한다."""
        return get_db_connection(timeout=timeout)

    def get_postgres_dsn(self) -> str:
        """현재 설정된 PostgreSQL DSN을 반환한다."""
        return get_postgres_dsn()

# 전역 인스턴스
db_config = DatabaseConfig()
partner_manager = PartnerDataManager()

def maybe_daily_sync(force=False):
    """Compatibility entry point for the original master sync."""
    return maybe_daily_sync_master(force=force)


def _ensure_boot_sync_tables(conn):
    """
    부트 동기화 진행 여부를 기록할 테이블 보장.
    - master_sync_state: 마지막 마스터 동기화 시각
    - content_sync_state: 각 컨텐츠(안전지시서 등) 최초 동기화 여부
    """
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS master_sync_state(
          id INTEGER PRIMARY KEY CHECK(id=1),
          last_master_sync TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS content_sync_state(
          name TEXT PRIMARY KEY,
          first_sync_done INTEGER DEFAULT 0,
          first_sync_at TIMESTAMP
        )
    """)
    conn.commit()

def maybe_daily_sync_master(force=False):
    """Run only configured targets still due today, or all on an explicit refresh."""
    with get_db_connection(db_config.local_db_path) as conn:
        _ensure_boot_sync_tables(conn)
        return refresh(conn, partner_manager, force)


def maybe_one_time_sync_content(force=False, *, safety_only=False):
    """
    컨텐츠 데이터(환경안전지시서 등): 최초 1회만. CONTENT_DATA_QUERIES 섹션 기준.
    - 안전지시서(safety_instructions_cache): 최초 1회만 채움
    - 필요 시 FOLLOWSOP/FULLPROCESS 등 확장(키 존재하면)
    """
    with get_db_connection(db_config.local_db_path) as conn:
        _ensure_boot_sync_tables(conn)
        cur = conn.cursor()

        failed = []

        def _do_once(name, runner):
            if safety_only and name != 'safety_instructions':
                return
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("portal:once:" + name,))
            if name == 'safety_instructions' and not force:
                if cur.execute("SELECT to_regclass('safety_instructions_sync_history') AS t").fetchone()["t"]:
                    if cur.execute("SELECT 1 FROM safety_instructions_sync_history WHERE id=1 AND first_sync_done=1").fetchone():
                        conn.commit()
                        return
            # 상태 조회
            row = cur.execute("SELECT first_sync_done FROM content_sync_state WHERE name=%s", (name,)).fetchone()
            done = (row and row[0] == 1)
            if done and not force:
                conn.commit()
                print(f"[INFO] Content '{name}' already synced (once).")
                return
            # 실행
            ok = runner()
            if ok:
                conn.execute("""INSERT INTO content_sync_state(name, first_sync_done, first_sync_at)
                                VALUES (%s, 1, CURRENT_TIMESTAMP)
                                ON CONFLICT(name) DO UPDATE SET first_sync_done=1, first_sync_at=CURRENT_TIMESTAMP""",
                             (name,))
                conn.commit()
            else:
                failed.append(name)
                conn.rollback()

        if any(partner_manager.config.has_option(section, 'SAFETY_INSTRUCTIONS_QUERY')
               for section in ('CONTENT_DATA_QUERIES', 'MASTER_DATA_QUERIES')):
            def run_safety():
                try:
                    return partner_manager.sync_safety_instructions_from_external_db()
                except Exception as e:
                    print(f"[ERROR] SAFETY_INSTRUCTIONS sync: {e}")
                    return False
            _do_once('safety_instructions', run_safety)

        # FollowSOP 동기화 (쿼리 존재 시에만 수행)
        if (partner_manager.config.has_option('CONTENT_DATA_QUERIES', 'FOLLOWSOP_QUERY') or
            partner_manager.config.has_option('MASTER_DATA_QUERIES', 'FOLLOWSOP_QUERY')):
            def run_followsop():
                try:
                    return partner_manager.sync_followsop_from_external_db()
                except Exception as e:
                    print(f"[ERROR] FOLLOWSOP sync: {e}")
                    return False
            _do_once('followsop', run_followsop)

        # FullProcess 동기화 (쿼리 존재 시에만 수행)
        if (partner_manager.config.has_option('CONTENT_DATA_QUERIES', 'FULLPROCESS_QUERY') or
            partner_manager.config.has_option('MASTER_DATA_QUERIES', 'FULLPROCESS_QUERY')):
            def run_fullprocess():
                try:
                    return partner_manager.sync_fullprocess_from_external_db()
                except Exception as e:
                    print(f"[ERROR] FULLPROCESS sync: {e}")
                    return False
            _do_once('fullprocess', run_fullprocess)

        # Subcontract Approval 동기화
        if (partner_manager.config.has_option('CONTENT_DATA_QUERIES', 'SUBCONTRACT_APPROVAL_QUERY') or
            partner_manager.config.has_option('MASTER_DATA_QUERIES', 'SUBCONTRACT_APPROVAL_QUERY')):
            def run_subcontract_approval():
                try:
                    return partner_manager.sync_subcontract_approval_from_external_db()
                except Exception as e:
                    print(f"[ERROR] SUBCONTRACT_APPROVAL sync: {e}")
                    return False
            _do_once('subcontract_approval', run_subcontract_approval)

        # Subcontract Report 동기화
        if (partner_manager.config.has_option('CONTENT_DATA_QUERIES', 'SUBCONTRACT_REPORT_QUERY') or
            partner_manager.config.has_option('MASTER_DATA_QUERIES', 'SUBCONTRACT_REPORT_QUERY')):
            def run_subcontract_report():
                try:
                    return partner_manager.sync_subcontract_report_from_external_db()
                except Exception as e:
                    print(f"[ERROR] SUBCONTRACT_REPORT sync: {e}")
                    return False
            _do_once('subcontract_report', run_subcontract_report)

        # Partner Change Requests 동기화 (쿼리 존재 시에만 수행)
        if (partner_manager.config.has_option('CONTENT_DATA_QUERIES', 'PARTNER_CHANGE_REQUESTS_QUERY') or
            partner_manager.config.has_option('MASTER_DATA_QUERIES', 'PARTNER_CHANGE_REQUESTS_QUERY')):
            def run_partner_change_requests():
                try:
                    return partner_manager.sync_partner_change_requests_from_external_db()
                except Exception as e:
                    print(f"[ERROR] PARTNER_CHANGE_REQUESTS sync: {e}")
                    return False
            _do_once('partner_change_requests', run_partner_change_requests)

    return {"success": not failed, "failed": failed}

partner_manager.db_config = db_config  # 순환 참조 해결
