#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
환경안전 특화 권한 체크 시스템
데이터 범위(Scope) 기반 권한 관리
"""

from contextlib import closing
import logging
from typing import NamedTuple

from flask import has_request_context, request, session

from db_connection import get_db_connection


logger = logging.getLogger(__name__)


class _Grant(NamedTuple):
    read: int = 0
    write: int = 0
    delete: bool = False
    null_read: bool = False
    null_write: bool = False


_NONE = _Grant()

# Some installations lack the personal can_delete column. Keep their read/write
# grants usable, but don't infer deletion rights when its lookup was unavailable.
_PERSONAL = """
    SELECT p.menu_code, p.read_level, p.write_level,
           (to_jsonb(p)->>'can_delete')::boolean AS can_delete
    FROM user_menu_permissions p
    WHERE p.login_id = %s AND p.is_active = true AND p.menu_code IS NOT NULL
"""

# Pick ONE department per menu before combining it with personal grants. A direct
# zero overrides the ancestor, even when the ancestor has higher levels.
_DEPARTMENT = r"""
    UNION ALL
    (
        WITH current_dept AS (
            SELECT dept_code, COALESCE(dept_full_path, dept_code) AS dept_full_path
            FROM departments_external
            WHERE dept_id = %s AND is_active = true
            LIMIT 1
        ), path_codes AS (
            SELECT dept_code FROM current_dept WHERE dept_code <> ''
            UNION
            SELECT btrim(code, E' \t\r\n')
            FROM current_dept, unnest(string_to_array(dept_full_path, '|')) AS path(code)
            WHERE btrim(code, E' \t\r\n') <> ''
        )
        SELECT DISTINCT ON (d.menu_code) d.menu_code,
               COALESCE(d.read_level, 0), COALESCE(d.write_level, 0),
               (to_jsonb(d)->>'can_delete')::boolean AND EXISTS (
                   SELECT 1 FROM pg_catalog.pg_attribute
                   WHERE attrelid = 'user_menu_permissions'::regclass
                     AND attname = 'can_delete' AND NOT attisdropped
               ) AS can_delete
        FROM dept_menu_roles d
        WHERE d.is_active = true AND d.menu_code IS NOT NULL
          AND (d.dept_id = %s OR d.dept_code IN (SELECT dept_code FROM path_codes))
          AND EXISTS (
              SELECT 1 FROM pg_catalog.pg_attribute
              WHERE attrelid = 'dept_menu_roles'::regclass
                AND attname = 'can_delete' AND NOT attisdropped
          )
        ORDER BY d.menu_code, CASE WHEN d.dept_id = %s THEN 0 ELSE 1 END,
                 COALESCE(length(d.dept_full_path), 0) DESC, d.updated_at DESC
    )
"""


def _load_grants(login_id, dept_id):
    sql, params = _PERSONAL, (login_id,)
    if dept_id:
        sql += _DEPARTMENT
        params += (dept_id, dept_id, dept_id)
    with closing(get_db_connection()) as conn, closing(conn.cursor()) as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    grants = {}
    for row in rows:
        code = row["menu_code"]
        prior = grants.get(code, _NONE)
        # Legacy summaries treated NULL as zero. A NULL personal level, however,
        # denied that specific action even if the department had a higher grant.
        grants[code] = _Grant(
            max(prior.read, row["read_level"] or 0),
            max(prior.write, row["write_level"] or 0),
            prior.delete or bool(row["can_delete"]),
            prior.null_read or row["read_level"] is None,
            prior.null_write or row["write_level"] is None,
        )
    return grants


def _grants(login_id, dept_id):
    if not login_id:
        return {}
    # Request lifetime, even when several requests share one Flask app context.
    # Never retain a connection, a menu filtered by the UI, or a previous user's grants.
    identity = (login_id, dept_id or None)
    cached = getattr(request, "_portal_grants", None) if has_request_context() else None
    if cached is not None and cached[0] == identity:
        return cached[1]
    try:
        result = _load_grants(*identity)
    except Exception:
        logger.exception("Permission lookup failed")
        result = {}
    if has_request_context():
        request._portal_grants = identity, result
    return result


class PermissionLevel:
    """권한 레벨 상수"""
    NONE = 0      # 권한 없음
    SELF = 1      # 본인 관련
    DEPT = 2      # 부서 관련
    ALL = 3       # 전체

    @staticmethod
    def get_name(level, action='read'):
        """레벨 이름 반환"""
        if action == 'read':
            return {
                0: '권한없음',
                1: '본인 관련',
                2: '부서 관련',
                3: '전체 조회'
            }.get(level, '알수없음')
        else:  # write
            return {
                0: '권한없음',
                1: '본인 글만',
                2: '부서 글',
                3: '전체 수정'
            }.get(level, '알수없음')


def get_permission_level(login_id, dept_id, menu_code, action='read', *, allow_personal_only=False):
    """Scoped APIs require a department. Portal menus also support personal-only users."""
    if not login_id or not menu_code or (not dept_id and not allow_personal_only):
        return PermissionLevel.NONE
    grant = _grants(login_id, dept_id).get(menu_code, _NONE)
    if action == 'read':
        return PermissionLevel.NONE if grant.null_read else grant.read
    return PermissionLevel.NONE if grant.null_write else grant.write


def check_data_access(login_id, dept_id, menu_code, action, data_owner=None, data_dept=None):
    """
    데이터 접근 권한 체크

    Args:
        login_id: 사용자 ID
        dept_id: 사용자 부서 ID
        menu_code: 메뉴 코드
        action: 'read', 'write', or 'delete'
        data_owner: 데이터 소유자 ID
        data_dept: 데이터 소속 부서 ID

    Returns:
        bool: 접근 가능 여부
    """
    # 삭제는 별도 체크
    if action == 'delete':
        return check_delete_permission(login_id, dept_id, menu_code)

    # 권한 레벨 확인
    level = get_permission_level(login_id, dept_id, menu_code, action)

    if level == PermissionLevel.NONE:
        return False
    elif level == PermissionLevel.SELF:
        # 본인 데이터만 접근 가능
        return data_owner == login_id
    elif level == PermissionLevel.DEPT:
        # 본인 또는 부서 데이터 접근 가능
        return data_owner == login_id or data_dept == dept_id
    elif level >= PermissionLevel.ALL:
        # 모든 데이터 접근 가능
        return True

    return False

def check_delete_permission(login_id, dept_id, menu_code):
    if not login_id or not dept_id or not menu_code:
        return False
    return _grants(login_id, dept_id).get(menu_code, _NONE).delete


def get_data_filter_condition(login_id, dept_id, menu_code):
    """
    SQL WHERE 조건 생성 (데이터 필터링용)

    Returns:
        tuple: (where_clause, params)
    """
    level = get_permission_level(login_id, dept_id, menu_code, 'read')

    if level == PermissionLevel.NONE:
        return "1=0", []  # 아무것도 볼 수 없음
    elif level == PermissionLevel.SELF:
        # 사고 테이블의 경우 reporter_id, accident_manager_id 사용
        # 다른 테이블은 created_by 사용
        if menu_code == 'ACCIDENT_MGT':
            return "(reporter_id = %s OR accident_manager_id = %s)", [login_id, login_id]
        else:
            return "(created_by = %s)", [login_id]
    elif level == PermissionLevel.DEPT:
        if menu_code == 'ACCIDENT_MGT':
            return "(reporter_id = %s OR accident_manager_id = %s OR dept_id = %s OR accident_dept_id = %s)", [login_id, login_id, dept_id, dept_id]
        else:
            return "(created_by = %s OR dept_id = %s)", [login_id, dept_id]
    else:  # ALL
        return "1=1", []  # 모든 데이터

def get_user_permission_summary(login_id, dept_id, *, menu_only=False):
    """Return a fresh projection so template/API changes cannot mutate authorization."""
    return {
        code: {
            'read_level': grant.read,
            'read_level_name': PermissionLevel.get_name(grant.read, 'read'),
            'write_level': grant.write,
            'write_level_name': PermissionLevel.get_name(grant.write, 'write'),
            'can_delete': False if menu_only else grant.delete,
        }
        for code, grant in _grants(login_id, dept_id).items()
    }


# Flask decorator용 함수들
def require_read_permission(menu_code, level=PermissionLevel.SELF):
    """읽기 권한 체크 decorator"""
    from functools import wraps
    from flask import jsonify

    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            login_id = session.get('user_id')
            dept_id = session.get('deptid')

            user_level = get_permission_level(login_id, dept_id, menu_code, 'read')
            if user_level < level:
                return jsonify({'error': 'Insufficient read permission'}), 403

            return f(*args, **kwargs)
        return decorated_function
    return decorator

def require_write_permission(menu_code, level=PermissionLevel.SELF):
    """쓰기 권한 체크 decorator"""
    from functools import wraps
    from flask import jsonify

    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            login_id = session.get('user_id')
            dept_id = session.get('deptid')

            user_level = get_permission_level(login_id, dept_id, menu_code, 'write')
            if user_level < level:
                return jsonify({'error': 'Insufficient write permission'}), 403

            return f(*args, **kwargs)
        return decorated_function
    return decorator
