"""Request isolation and PostgreSQL permission rules, without starting portal workers."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock
from uuid import uuid4

from flask import Flask, session
from jinja2 import ChainableUndefined
import pytest

import contract_evaluation as board
from db_connection import get_db_connection
import permission_api
import permission_helpers as menus
import scoped_permission_check as scoped


MENU = "CONTRACT_EVALUATION"
DDL = """
CREATE TABLE user_menu_permissions (
    login_id text, menu_code text, read_level int, write_level int,
    can_delete boolean, is_active boolean, PRIMARY KEY (login_id, menu_code));
CREATE TABLE departments_external (
    dept_id text PRIMARY KEY, dept_code text, dept_full_path text, is_active boolean);
CREATE TABLE dept_menu_roles (
    dept_id text, dept_code text, dept_full_path text, menu_code text, read_level int,
    write_level int, can_delete boolean, is_active boolean, updated_at timestamp,
    PRIMARY KEY (dept_id, menu_code));
INSERT INTO departments_external VALUES
    ('leaf','C',' A | B | ',true), ('other','D','D',true), ('old','C','A|B|C',false);
INSERT INTO user_menu_permissions VALUES
    ('one','CONTRACT_EVALUATION',1,2,false,true),
    ('one','ACCIDENT_MGT',3,3,true,false),
    ('one','VENDOR_MGT',1,1,true,true),
    ('two','VENDOR_MGT',3,4,false,true);
INSERT INTO dept_menu_roles VALUES
    ('root','A','A','CONTRACT_EVALUATION',3,3,true,true,now()),
    ('leaf','C','A|B|C','CONTRACT_EVALUATION',2,0,false,true,now()),
    ('root','A','A','ACCIDENT_MGT',3,3,true,true,now()),
    ('branch','B','A|B','ACCIDENT_MGT',1,1,false,true,now()),
    ('leaf','C','A|B|C','ACCIDENT_MGT',3,3,true,false,now()),
    ('root','A','A','SAFE_WORKPLACE',3,3,true,true,now()),
    ('leaf','C','A|B|C','SAFE_WORKPLACE',0,0,false,true,now()),
    ('alias','C','C','SAFETY_INSTRUCTION',2,1,true,true,now()),
    ('prior','B','A|B','FOLLOW_SOP',3,3,true,true,'2023-01-01'),
    ('later','B','A|B','FOLLOW_SOP',2,0,false,true,'2024-01-01'),
    ('missing','Z',NULL,'FULL_PROCESS',1,1,false,true,now());
"""


@pytest.fixture
def app(monkeypatch):
    portal = Flask(__name__, template_folder=str(Path(board.__file__).parent / "templates"))
    portal.config.update(TESTING=True, SECRET_KEY="test-only")
    portal.jinja_env.undefined = ChainableUndefined
    portal.jinja_env.globals["url_for"] = lambda name, **kwargs: "/mock/" + name
    portal.jinja_env.filters["date_only"] = str
    portal.register_blueprint(board.contract_evaluation_bp)
    permission_api.register_permission_routes(portal)
    monkeypatch.setattr(menus, "PERMISSION_ENABLED", True)
    monkeypatch.setattr(menus, "SUPER_ADMIN_USERS", ["admin"])
    monkeypatch.setattr(board, "record_menu_view", lambda *args: None)
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = {"total_count": 0}
    db.execute.return_value.fetchall.return_value = []
    monkeypatch.setattr(board, "get_db_connection", lambda: db)

    @portal.context_processor
    def navigation():
        return {"user_menu": menus.build_user_menu_config()}

    return portal


@pytest.fixture
def permissions(monkeypatch):
    if os.environ.get("EHS_TEST_POSTGRES") != "1":
        pytest.skip("explicit isolated PostgreSQL test")
    schema = "perm_request_" + uuid4().hex
    control = get_db_connection()
    control.execute(f'CREATE SCHEMA "{schema}"')
    control.commit()
    try:
        monkeypatch.setenv("PGOPTIONS", "-c search_path=" + schema)
        with get_db_connection() as conn:
            assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == schema
            conn.execute(DDL)
        counts = Counter()

        def connect():
            counts["connections"] += 1
            conn = get_db_connection()
            original = conn.cursor

            def cursor():
                cur = original()
                execute = cur.execute

                def counted(*args, **kwargs):
                    counts["sql"] += 1
                    return execute(*args, **kwargs)

                cur.execute = counted
                return cur

            conn.cursor = cursor
            return conn

        monkeypatch.setattr(scoped, "get_db_connection", connect)
        monkeypatch.setattr(menus, "get_db_connection", connect)
        yield counts
    finally:
        control.execute(f'DROP SCHEMA "{schema}" CASCADE')
        control.commit()
        control.close()


def test_list_page_and_revocation_use_one_lookup_per_request(app, permissions):
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id="one", deptid="leaf")
    with app.app_context():
        assert c.get("/contract-evaluation").status_code == 200
        assert permissions == {"connections": 1, "sql": 1}
        with get_db_connection() as conn:
            conn.execute("UPDATE user_menu_permissions SET is_active=false WHERE login_id='one'")
            conn.execute("UPDATE dept_menu_roles SET read_level=0 WHERE dept_id='leaf'")
        assert c.get("/contract-evaluation").status_code == 403
        assert permissions == {"connections": 2, "sql": 2}
        assert c.post("/api/contract-evaluations", data={}).status_code == 403
        assert permissions == {"connections": 3, "sql": 3}


def test_all_levels_hierarchy_and_summary_isolation(app, permissions):
    expected = {
        MENU: (2, 2, False), "ACCIDENT_MGT": (1, 1, False),
        "SAFETY_INSTRUCTION": (2, 1, True), "SAFE_WORKPLACE": (0, 0, False),
        "FOLLOW_SOP": (2, 0, False), "VENDOR_MGT": (1, 1, True), "UNKNOWN": (0, 0, False),
    }
    with app.test_request_context("/"):
        session.update(user_id="one", deptid="leaf")
        visible = {m["code"] for m in menus.get_user_accessible_menus()}
        assert MENU in visible and "SAFE_WORKPLACE" not in visible
        masked = scoped.get_user_permission_summary("one", "leaf", menu_only=True)
        assert not any(p["can_delete"] for p in masked.values())
        summary = scoped.get_user_permission_summary("one", "leaf")
        summary[MENU].update(write_level=4, can_delete=True)
        summary.clear()
        for code, (read, write, delete) in expected.items():
            assert menus.get_user_permission_level(code) == read
            assert menus.get_user_permission_level(code, "write") == write
            assert scoped.check_delete_permission("one", "leaf", code) is delete
            assert scoped.check_data_access("one", "leaf", code, "delete") is delete
        assert not board._can_delete_others()
        assert scoped.check_data_access("one", "leaf", MENU, "write", "two", "leaf")
        assert not scoped.check_data_access("one", "leaf", MENU, "write", "two", "other")
        assert scoped.get_data_filter_condition("one", "leaf", "ACCIDENT_MGT")[1] == ["one", "one"]
        assert not menus.can_edit_data({"created_by": "two"}, "ACCIDENT_MGT")
        assert permissions == {"connections": 1, "sql": 1}


def test_identity_changes_missing_department_and_api_contract(app, permissions):
    with app.test_request_context("/"):
        session.update(user_id="one", deptid="leaf")
        assert menus.get_user_permission_level(MENU) == 2
        session["deptid"] = "old"
        assert menus.get_user_permission_level(MENU) == 1
        session["deptid"] = "missing"
        assert menus.get_user_permission_level("FULL_PROCESS") == 1
        session["deptid"] = ""
        assert menus.get_user_permission_level(MENU) == 1
        assert scoped.get_permission_level("one", "", MENU) == 0
        assert not scoped.check_delete_permission("one", "", "VENDOR_MGT")
        session["user_id"] = "two"
        assert menus.get_user_permission_level(MENU) == 0
        assert menus.get_user_permission_level("VENDOR_MGT", "write") == 4
        assert permissions == {"connections": 5, "sql": 5}
    c = app.test_client()
    assert c.get("/api/menu-roles/summary").status_code == 401
    with c.session_transaction() as s:
        s.update(user_id="one", deptid="leaf")
    assert c.get("/api/menu-roles/check?menu_code=contract-evaluation&action=write").json["level"] == 2
    assert c.get("/api/menu-roles/summary").json["permissions"]["VENDOR_MGT"]["can_delete"]


def test_two_simultaneous_users(app, permissions):
    barrier = Barrier(2)

    def run(login):
        with app.test_request_context("/"):
            session.update(user_id=login, deptid="other")
            before = menus.get_user_permission_level("VENDOR_MGT", "write")
            barrier.wait(8)
            return before, menus.get_user_permission_level("VENDOR_MGT", "write")

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(run, ["one", "two"])) == [(1, 1), (4, 4)]
    assert permissions == {"connections": 2, "sql": 2}


def test_null_levels_do_not_grant_new_access(app, permissions):
    with get_db_connection() as conn:
        conn.execute("UPDATE user_menu_permissions SET read_level=NULL WHERE menu_code=%s", (MENU,))
        conn.execute("UPDATE dept_menu_roles SET write_level=NULL WHERE menu_code=%s", (MENU,))
    with app.test_request_context("/"):
        session.update(user_id="one", deptid="leaf")
        assert menus.get_user_permission_level(MENU) == 0
        assert menus.get_user_permission_level(MENU, "write") == 2
        assert scoped.get_user_permission_summary("one", "leaf")[MENU]["read_level"] == 2
        assert not scoped.check_data_access("one", "leaf", MENU, "read", "one", "leaf")
        assert permissions == {"connections": 1, "sql": 1}


def test_legacy_personal_table_does_not_enable_department_deletes(app, permissions):
    with get_db_connection() as conn:
        conn.execute("ALTER TABLE user_menu_permissions DROP COLUMN can_delete")
    with app.test_request_context("/"):
        session.update(user_id="one", deptid="leaf")
        assert menus.get_user_permission_level("VENDOR_MGT") == 1
        assert menus.get_user_permission_level("SAFETY_INSTRUCTION") == 2
        assert not scoped.check_delete_permission("one", "leaf", "SAFETY_INSTRUCTION")
        assert permissions == {"connections": 1, "sql": 1}


def test_query_failure_closes_resources_and_recovers(app, permissions, monkeypatch):
    db = MagicMock()
    cur = db.cursor.return_value
    cur.execute.side_effect = RuntimeError("synthetic query failure")
    with app.test_request_context("/"), monkeypatch.context() as patch:
        patch.setattr(scoped, "get_db_connection", lambda: db)
        session.update(user_id="one", deptid="leaf")
        assert not menus.build_user_menu_config()
        assert not scoped.check_delete_permission("one", "leaf", "VENDOR_MGT")
        assert menus.get_user_permission_level(MENU) == 0
        cur.execute.assert_called_once()
        cur.close.assert_called_once()
        db.close.assert_called_once()
    with app.test_request_context("/"):
        assert scoped.get_permission_level("one", "leaf", MENU) == 2
        assert permissions == {"connections": 1, "sql": 1}


def test_admin_disabled_anonymous_and_failure(app, monkeypatch):
    calls = []

    def fail():
        calls.append(True)
        raise RuntimeError("synthetic connection failure")

    monkeypatch.setattr(scoped, "get_db_connection", fail)
    monkeypatch.setattr(menus, "get_db_connection", fail)
    with app.test_request_context("/"):
        assert menus.get_user_permission_level(MENU) == 0
        session.update(user_id="admin", deptid="leaf")
        assert menus.get_user_permission_level(MENU) == 3
        assert board._can_delete_others()
        assert menus.build_user_menu_config()
        session["user_id"] = "one"
        with monkeypatch.context() as patch:
            patch.setattr(menus, "PERMISSION_ENABLED", False)
            assert menus.get_user_permission_level(MENU) == 3
            assert menus.enforce_permission(MENU, "edit") is None
        assert not calls
        assert menus.enforce_permission(MENU, "edit", "json")[1] == 403
        assert not menus.get_user_accessible_menus()
        assert not board._can_delete_others()
        assert len(calls) == 1
    with app.test_request_context("/"):
        assert scoped.get_permission_level("one", "leaf", MENU) == 0
        assert len(calls) == 2
