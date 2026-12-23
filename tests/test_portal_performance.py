"""Portal lookup counts and isolation without starting SSO or background workers."""
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
from threading import Event
from uuid import uuid4

from flask import Flask, render_template, render_template_string, request, session
import pytest

from db_connection import get_db_connection
from db.postgres import PostgresCursor
import navigator
import partner_access
from repositories.boards.accident_repository import AccidentRepository
from repositories.boards.follow_sop_repository import FollowSopRepository
from repositories.boards.full_process_repository import FullProcessRepository
from repositories.boards.safe_workplace_repository import SafeWorkplaceRepository
from repositories.boards.subcontract_repository import SubcontractApprovalRepository, SubcontractReportRepository
import section_service
from utils.lookup_cache import LookupCache


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def portal():
    app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
    app.config.update(TESTING=True, SECRET_KEY="test-only", SEND_FILE_MAX_AGE_DEFAULT=31536000)
    app.register_blueprint(partner_access.partner_access_bp)
    app.register_blueprint(navigator.navigator_bp)
    return app


@pytest.fixture
def schema(monkeypatch):
    if os.environ.get("EHS_TEST_POSTGRES") != "1":
        pytest.skip("requires isolated local PostgreSQL")
    name = "portal_speed_" + uuid4().hex
    control = get_db_connection()
    control.execute(f'CREATE SCHEMA "{name}"')
    control.commit()
    try:
        monkeypatch.setenv("PGOPTIONS", "-c search_path=" + name)
        with get_db_connection() as conn:
            assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == name
        calls = Counter()
        original = PostgresCursor.execute

        def counted(self, sql, params=None):
            calls[sql.strip().split()[0].upper()] += 1
            return original(self, sql, params)

        monkeypatch.setattr(PostgresCursor, "execute", counted)
        yield calls
    finally:
        control.execute(f'DROP SCHEMA "{name}" CASCADE')
        control.commit()
        control.close()


@pytest.mark.parametrize("repo_type", [
    SafeWorkplaceRepository, FollowSopRepository, FullProcessRepository,
    SubcontractApprovalRepository, SubcontractReportRepository,
])
def test_board_layout_queries_and_admin_changes(schema, repo_type):
    repo = repo_type("local")
    with get_db_connection() as db:
        db.execute(f"""CREATE TABLE {repo.section_table} (
            section_key text PRIMARY KEY, section_name text, section_order int, is_active int, is_deleted int);
            CREATE TABLE {repo.column_table} (
            column_key text, tab text, column_order int, is_active int, is_deleted int);
            INSERT INTO {repo.section_table} VALUES ('extra','Extra',0,NULL,NULL);
            INSERT INTO {repo.column_table} VALUES
              ('a','basic_info',1,1,0), ('b','extra',2,NULL,NULL), ('c','extra',1,0,0), ('d','extra',1,1,1)""")
    sections, columns = repo.fetch_layout()
    assert len(sections) == len(repo.default_sections) + 1
    assert [r['column_key'] for r in columns] == ['b', 'a']
    with get_db_connection() as db:
        db.execute(f"UPDATE {repo.section_table} SET is_deleted=1 WHERE section_key='basic_info'")
        db.execute(f"UPDATE {repo.column_table} SET is_active=0 WHERE column_key='a'")
    original = repo.connection

    @contextmanager
    def count_connection():
        schema["connections"] += 1
        with original() as conn:
            yield conn

    repo.connection = count_connection
    schema.clear()
    sections, columns = repo.fetch_layout()
    assert schema == {"SELECT": 2, "connections": 1}
    assert "basic_info" not in {r["section_key"] for r in sections}
    assert [r["column_key"] for r in columns] == ["b"]


@pytest.mark.parametrize("count", [1, 20])
def test_section_admin_query_count(schema, count, monkeypatch):
    with get_db_connection() as db:
        db.execute("""CREATE TABLE section_config (
            board_type text, section_key text, section_order int, is_active boolean);
            CREATE TABLE accident_column_config (tab text, column_order int, is_active int, is_deleted int);
            INSERT INTO section_config VALUES ('other','x',1,true),('accident','off',2,false)""")
        db.execute("INSERT INTO section_config SELECT 'accident', i::text,i,true FROM generate_series(1,%s) i", (count,))
        db.execute("""INSERT INTO accident_column_config SELECT section_key,n,1,0
                      FROM section_config CROSS JOIN generate_series(1,2) n;
                      INSERT INTO accident_column_config VALUES ('1',3,1,1),('1',4,0,0)""")
    schema.clear()
    def connect(*args):
        schema['connections'] += 1
        return get_db_connection()
    monkeypatch.setattr(section_service, 'get_db_connection', connect)
    result = section_service.SectionConfigService("accident", "local").get_sections_with_columns()
    assert schema == {"SELECT": 4, "connections": 1}
    assert len(result) == count
    for i, section in enumerate(result, 1):
        assert section["section_key"] == str(i)
        assert [(r['tab'], r['column_order']) for r in section['columns']] == [(str(i), 1), (str(i), 2)]


@pytest.mark.parametrize("level,expected", [(0, 0), (1, 10), (2, 20), (3, 30)])
def test_accident_company_and_visibility(schema, portal, level, expected):
    repo = AccidentRepository("local")
    repo._accident_permission_level = lambda action: level
    with portal.test_request_context("/"), get_db_connection() as db:
        session.update(user_id="owner", deptid="dept", deptname="team")
        db.execute("""CREATE TABLE accidents_cache (
            accident_number text PRIMARY KEY, created_at date, is_deleted int, created_by text,
            primary_company text, custom_data jsonb, department text)""")
        repo._ensure_scope_columns(db)
        db.execute("""INSERT INTO accidents_cache
            SELECT i::text, current_date, 0, NULL, 'original',
            CASE WHEN i=1 THEN '{"company_name":"custom"}'::jsonb ELSE '{"primary_company":"changed"}'::jsonb END,
            NULL, CASE WHEN i<=10 THEN 'owner' ELSE 'other' END,
            CASE WHEN i<=20 THEN 'dept' ELSE 'other' END, NULL, NULL, NULL, NULL
            FROM generate_series(1,30) i""")
        schema.clear()
        columns = repo._ensure_scope_columns(db)
        total, rows = repo._fetch_accident_rows(db, {}, 1, 50, columns)
        items = repo._post_process_accidents(db, rows, [], [], {}, total, 1, 50, {}, lambda r, *args: r)
        assert schema == {"SELECT": 3}
        assert total == len(items) == expected
        assert {int(row['accident_number']) for row in items} == set(range(1, expected + 1))
        for row in items:
            assert row["company_name"] == ("custom" if row["accident_number"] == "1" else "original")


def test_lookup_concurrency_bounded_and_failure():
    cache = LookupCache(1)
    started, release = Event(), Event()
    calls = []
    def slow():
        calls.append(1)
        started.set()
        assert release.wait(5)
        return "one"
    with ThreadPoolExecutor(5) as pool:
        jobs = [pool.submit(cache.get, 1, slow) for _ in range(4)]
        assert started.wait(5)
        assert pool.submit(cache.get, 2, lambda: "two").result(timeout=3) == "two"
        release.set()
        assert [job.result() for job in jobs] == ["one"] * 4
    assert len(calls) == 1
    assert cache.get(2, lambda: "updated") == "updated"
    with pytest.raises(RuntimeError):
        cache.get(3, lambda: (_ for _ in ()).throw(RuntimeError()))
    assert cache.get(3, lambda: None) is None
    assert cache.get(3, lambda: "recovered") == "recovered"


def test_location_cache_ttl_and_permission(portal, monkeypatch):
    now, reads, guards = [0], [], []
    monkeypatch.setattr("utils.lookup_cache.monotonic", lambda: now[0])
    monkeypatch.setattr(partner_access, "enforce_permission", lambda *a, **k: guards.append(1))
    monkeypatch.setattr(partner_access, "_read_location_values", lambda sql, p: reads.append(p) or [str(len(reads))])
    monkeypatch.setattr(partner_access, "_get_site", lambda key: {"label": key})
    c = portal.test_client()
    def get(query):
        return c.get("/api/partner-access/floors?" + query).json["data"]
    q = "site=A&building=B"
    assert get(q) == get(q) == ["1"]
    assert len(guards) == 2
    assert get("site=C&building=B") == ["2"]
    assert get("site=A&building=C") == ["3"]
    assert get(q + "&q=x") != get(q + "&q=x")
    now[0] = 599
    assert get(q) == ["1"]
    now[0] = 600
    assert get(q) == ["6"]
    monkeypatch.setattr(partner_access, "enforce_permission", lambda *a, **k: ("denied", 403))
    assert c.get("/api/partner-access/floors?" + q).status_code == 403
    assert len(reads) == 6


def test_navigator_reuses_only_same_scope_and_snapshot(portal, monkeypatch):
    cache = portal.extensions["navigator_snapshots"]
    calls = []
    monkeypatch.setattr(navigator, "enforce_permission", lambda *a, **kw: None)
    monkeypatch.setattr(navigator, "get_user_permission_level", lambda *a: session["level"])
    def build(settings, level, user, dept, **kw):
        calls.append((level, user, dept))
        return {"result": len(calls), "partners": ["private"], "exceptions": []}
    monkeypatch.setattr(navigator, "build_dashboard", build)
    def refresh():
        monkeypatch.setattr(navigator, "load_dashboard_snapshot", lambda: (
            {}, {}, {"work": [{"id": "a"}], "queried_at": "now", "exceptions": []}, None))
        monkeypatch.setattr(cache.stopped, "wait", lambda delay: cache.stopped.set())
        cache.stopped.clear()
        cache.run()
    refresh()
    c = portal.test_client()
    def fetch(level=1, user="alice", dept="d", suffix=""):
        with c.session_transaction() as s:
            s.update(level=level, user_id=user, deptid=dept)
        data = c.get("/api/ax-ehs-navigator/dashboard" + suffix).json
        assert "partners" not in data
        return data["result"]
    assert fetch() == fetch() == 1
    assert fetch(user="bob") == 2
    assert fetch(2) == 3
    assert fetch(2, dept="other") == 4
    assert fetch(suffix="?work=a") == 5
    refresh()
    assert fetch() == 6


def test_static_cache_headers_and_editor(portal):
    # Load the actual Flask hooks without importing app.py's startup jobs.
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    hooks = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "add_header"]
    assert len(hooks) == 1
    exec(compile(ast.Module(body=hooks, type_ignores=[]), "app.py", "exec"), {"app": portal, "request": request})
    portal.add_url_rule("/", "index", lambda: render_template("index.html", dashboard_config={"enabled": False}, menu=[]))
    portal.add_url_rule("/page/<url>", "page_view", lambda url: "private")
    c = portal.test_client()
    path = "/static/js/popup-handler.js"
    response = c.get(path)
    assert response.status_code == 200 and response.cache_control.max_age == 600
    assert response.cache_control.private and "Expires" not in response.headers
    cached = c.get(path, headers={"If-None-Match": response.headers["ETag"]})
    assert cached.status_code == 304 and cached.cache_control.max_age == 600
    response.close()
    home = c.get("/")
    assert home.cache_control.no_store and b"cdn.ckeditor.com" not in home.data
    assert c.get("/page/private.js").cache_control.no_store
    assert c.get("/static/js/nonexistent.js").cache_control.no_store
    with portal.test_request_context("/"):
        html = render_template_string("""{% extends "base.html" %}{% block content %}
            <textarea id="detailed-content">{{ value }}</textarea>{% endblock %}""", menu=[], value="<test>")
        assert html.index("cdn.ckeditor.com") < html.index("<textarea")
        assert "&lt;test&gt;" in html and html.count("<textarea") == 1
