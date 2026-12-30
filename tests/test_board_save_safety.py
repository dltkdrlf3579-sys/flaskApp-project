"""Exercise real PostgreSQL saves in a disposable, local-only schema."""
import ast
import io
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask import Flask, jsonify, request, session
from werkzeug.datastructures import FileStorage

import board_services
from db_connection import get_db_connection
from repositories.boards.accident_repository import AccidentRepository
from timezone_config import get_korean_time

ATTACHMENT_SCHEMA = (Path(__file__).parents[1] / "migrations" / "019_board_attachments.sql").read_text(encoding="utf-8")


@pytest.fixture
def db(monkeypatch):
    if os.environ.get("EHS_TEST_POSTGRES") != "1":
        pytest.skip("requires isolated PostgreSQL test")
    schema = "board_test_" + uuid4().hex
    with get_db_connection() as control:
        assert control.execute(
            "SELECT inet_server_addr() IS NULL OR inet_server_addr() IN "
            "('127.0.0.1'::inet,'::1'::inet) AS ok"
        ).fetchone()["ok"]
        control.execute(f'CREATE SCHEMA "{schema}"')
        control.commit()
        try:
            monkeypatch.setenv("PGOPTIONS", "-c search_path=" + schema)
            with get_db_connection() as conn:
                assert conn.execute("SELECT current_schema() AS s").fetchone()["s"] == schema
                yield conn
        finally:
            control.execute(f'DROP SCHEMA "{schema}" CASCADE')
            control.commit()


@pytest.fixture
def app():
    app = Flask(__name__)
    app.secret_key = "test"
    return app


@pytest.fixture
def register(db, app):
    fields = ("accident_name workplace accident_grade major_category injury_form injury_type "
              "accident_date created_at updated_at report_date day_of_week building floor "
              "location_category location_detail created_by updated_by").split()
    fields.extend(AccidentRepository("test").scope_columns)
    db.execute("CREATE TABLE accidents_cache(accident_number text PRIMARY KEY,custom_data jsonb,"
               + ",".join(n + " text" for n in fields) + ")")
    db.execute("CREATE TABLE accident_details(accident_number text PRIMARY KEY, "
               "detailed_content text,updated_at timestamp)")
    db.commit()

    def submit(conn, name, expected=200, **extra):
        repo = AccidentRepository("test")
        data = {"base_fields": json.dumps({"accident_name": name}), "detailed_content": name, **extra}
        with patch.object(repo, "connection", return_value=nullcontext(conn)), \
                app.test_request_context("/", method="POST", data=data):
            session["user_id"] = "tester"
            result, status = repo.save_from_request(request)
            assert status == expected
            return result["accident_number"]
    return submit


def test_accident_counter_and_stale_preview(db, register):
    keys = [register(db, str(i)) for i in range(1, 102)]
    assert len(set(keys)) == 101
    assert keys[-3:] == ["ACC" + get_korean_time().strftime("%y%m%d") + n for n in ("99","100","101")]
    assert register(db, "new", accident_number=keys[0]) not in keys
    assert db.execute("SELECT count(*) AS n FROM accidents_cache JOIN accident_details "
                      "USING(accident_number) WHERE accident_name = detailed_content").fetchone()["n"] == 102
    assert db.execute("SELECT accident_name FROM accidents_cache WHERE accident_number=%s",
                      (keys[0],)).fetchone()["accident_name"] == "1"


def test_concurrent_registrations(db, register):
    def submit(i):
        with get_db_connection() as conn:
            return register(conn, str(i))
    with ThreadPoolExecutor(20) as pool:
        numbers = list(pool.map(submit, range(20)))
    assert len(set(numbers)) == 20
    assert db.execute("SELECT count(*) AS n FROM accident_details").fetchone()["n"] == 20


@pytest.fixture
def attachments(db, tmp_path, monkeypatch):
    db.execute(ATTACHMENT_SCHEMA)
    db.commit()
    monkeypatch.setattr(board_services, "get_board_config", lambda _: {"upload_path": str(tmp_path)})
    return board_services.AttachmentService("accident", None, db)


def upload(value):
    return FileStorage(io.BytesIO(value), filename="같은파일.pdf", content_type="application/pdf")


def test_simultaneous_names_and_delete(attachments):
    with patch("time.time", return_value=1234567890):
        ids = [attachments.add("A", upload(b"a")), attachments.add("B", upload(b"b"))]
        ids.extend(attachments.bulk_add("A", [upload(b"c"), upload(b"d")]))
    assert len(ids) == 4
    for key, data in zip(ids, [b"a", b"b", b"c", b"d"]):
        info = attachments.download(key)
        assert info["name"] == "같은파일.pdf"
        assert Path(info["path"]).read_bytes() == data
    assert attachments.delete([ids[0]], hard_delete=True) == 1
    assert attachments.download(ids[0]) is None
    assert Path(attachments.download(ids[1])["path"]).read_bytes() == b"b"


def test_failed_upload_does_not_truncate_previous_file(attachments, tmp_path):
    with patch("time.time", return_value=1234567890):
        key = attachments.add("A", upload(b"keep"))
        with patch.object(FileStorage, "save", side_effect=OSError("write failed")), pytest.raises(OSError):
            attachments.add("B", upload(b"other"))
    assert list(tmp_path.iterdir()) == [Path(attachments.download(key)["path"])]


def route(name, **deps):
    # Importing app starts background services. Load only the route body under test.
    tree = ast.parse((Path(__file__).parents[1] / "app.py").read_text(encoding="utf-8-sig"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    node.decorator_list = []
    ns = dict(globals(), **deps)
    exec(compile(ast.Module([node], type_ignores=[]), "app.py", "exec"), ns)
    return ns[name]


@pytest.fixture
def replace(db, app, tmp_path):
    db.execute("CREATE TABLE partner_attachments(business_number text, description text, "
               "file_name text CHECK(file_name <> 'reject.pdf'), file_path text, file_size bigint, upload_date timestamp)")
    root = tmp_path / "uploads"
    root.mkdir()
    old = root / "old.pdf"
    old.write_bytes(b"old")
    db.execute("INSERT INTO partner_attachments(business_number,description,file_path) VALUES('QA','test',%s)",
               (str(old),))
    db.commit()
    handler = route("auto_upload_partner_files", get_db_connection=lambda: db,
                    partner_manager=SimpleNamespace(get_partner_by_business_number=lambda _: {"company_name": "QA"}))

    def call(paths, **extra):
        with app.test_request_context("/", method="POST", json=dict(
                business_number="QA", description="test", file_paths=list(map(str, paths)), **extra)), \
                patch.object(db, "close"), patch.object(os, "getcwd", return_value=str(tmp_path)):
            resp, status = handler()
            return status, resp.json
    return call


@pytest.mark.parametrize("case", ["missing", "partial", "sql"])
def test_replacement_failure_keeps_previous(replace, tmp_path, db, case):
    src = tmp_path / "input.pdf"
    src.write_bytes(b"new")
    missing = tmp_path / "missing.pdf"
    paths = {"missing": [missing], "partial": [src, missing], "sql": [src, src]}[case]
    status, _ = replace(paths, file_name=["valid.pdf", "reject.pdf"])
    assert status >= 400
    old = tmp_path / "uploads" / "old.pdf"
    assert old.read_bytes() == b"old"
    assert list(old.parent.iterdir()) == [old]
    assert db.execute("SELECT file_path FROM partner_attachments").fetchall()[0]["file_path"] == str(old)


@pytest.mark.parametrize("shared", [True, False])
def test_replacement_preserves_names_and_shared_files(replace, tmp_path, db, shared):
    old = tmp_path / "uploads" / "old.pdf"
    if shared:
        db.execute("INSERT INTO partner_attachments(business_number,description,file_path) VALUES('B','test',%s)",
                   (str(old),))
        db.commit()
    src = tmp_path / "input.pdf"
    src.write_bytes(b"new")
    status, result = replace([src, src], file_name=["one", "two"])
    assert status == 200
    assert result["deleted_count"] == 1
    assert old.exists() == shared
    rows = db.execute("SELECT * FROM partner_attachments WHERE business_number='QA' ORDER BY file_name").fetchall()
    assert [r["file_name"] for r in rows] == ["one.pdf", "two.pdf"]
    assert len(set(r["file_path"] for r in rows)) == 2
    assert all(Path(r["file_path"]).read_bytes() == b"new" for r in rows)


def test_existing_accident_can_still_be_edited(db, register, app, attachments):
    token = uuid4().hex
    first = register(db, "first", submission_id=token)
    second = register(db, "second")
    key = attachments.add(second, upload(b"unchanged"))
    repo = AccidentRepository("test")
    data = {"accident_number": first, "accident_name": "edited", "detailed_content": "edited detail"}
    with patch.object(repo, "connection", return_value=nullcontext(db)), \
            patch.object(repo, "_record_matches_scope", return_value=True), \
            app.test_request_context("/", method="POST", data=data):
        session["user_id"] = "tester"
        result, status = repo.update_from_request(request)
        assert status == 200 and result["success"]
    rows = db.execute("SELECT accident_number, accident_name, detailed_content FROM accidents_cache "
                      "JOIN accident_details USING(accident_number) ORDER BY accident_number").fetchall()
    assert [(r["accident_number"], r["accident_name"], r["detailed_content"]) for r in rows] == [
        (first, "edited", "edited detail"), (second, "second", "second")]
    assert Path(attachments.download(key)["path"]).read_bytes() == b"unchanged"
    assert register(db, "first", expected=409, submission_id=token) == first


def test_conflict_never_overwrites_details(db, register):
    number = get_korean_time().strftime("ACC%y%m%d01")
    db.execute("INSERT INTO accident_details VALUES (%s,'earlier',now())", (number,))
    db.commit()
    with pytest.raises(Exception, match="accident_details_pkey"):
        register(db, "other")
    db.rollback()
    assert db.execute("SELECT detailed_content FROM accident_details").fetchone()["detailed_content"] == "earlier"
    assert not db.execute("SELECT * FROM accidents_cache").fetchall()


def test_existing_shared_attachment_path(db, attachments):
    key = attachments.add("A", upload(b"keep"))
    path = Path(attachments.download(key)["path"])
    other = db.execute("INSERT INTO accident_attachments (accident_number,file_name,file_path) "
                       "VALUES ('B','legacy.pdf',%s) RETURNING id", (path.as_posix(),)).fetchone()["id"]
    db.commit()
    assert attachments.delete([key], hard_delete=True) == 1
    assert path.exists()
    db.commit()
    assert Path(attachments.download(other)["path"]).read_bytes() == b"keep"
    assert attachments.delete([other], hard_delete=True) == 1
    assert path.exists()
    db.commit()
    assert not path.exists()


def test_partial_disk_write_is_cleaned_up(replace, tmp_path):
    import attachment_storage

    def fail(_, out):
        out.write(b"partial")
        raise OSError("out of space")
    src = tmp_path / "input.pdf"
    src.write_bytes(b"data")
    with patch.object(attachment_storage.shutil, "copyfileobj", side_effect=fail):
        status, _ = replace([src])
    assert status >= 400
    old = tmp_path / "uploads" / "old.pdf"
    assert list(old.parent.iterdir()) == [old]
    assert old.read_bytes() == b"old"


def test_old_file_outside_upload_root_is_not_removed(db, replace, tmp_path):
    src = tmp_path / "outside.pdf"
    src.write_bytes(b"keep")
    db.execute("UPDATE partner_attachments SET file_path=%s", (str(src),))
    db.commit()
    assert replace([src])[0] == 200
    assert src.read_bytes() == b"keep"


def test_change_request_max_across_tables_and_rollover(db):
    number = route("generate_change_request_number")
    stem = get_korean_time().strftime("CR%y%m")
    for name in ["partner_change_requests", "change_requests_cache"]:
        db.execute(f"CREATE TABLE {name}(request_number text UNIQUE)")
    db.execute("INSERT INTO partner_change_requests VALUES (%s), (%s)", (stem+"001", stem+"invalid"))
    db.execute("INSERT INTO change_requests_cache VALUES (%s)", (stem+"999",))
    assert number(db, preview=True) == stem+"1000"
    assert number(db) == stem+"1000"
    db.execute("INSERT INTO partner_change_requests VALUES (%s)", (stem+"1000",))
    assert number(db) == stem+"1001"


def test_import_gap_and_non_numeric_suffix(db, register):
    generate = route("generate_manual_accident_number")
    for suffix in ["01", "03", "other", "00A99"]:
        db.execute("INSERT INTO accidents_cache(accident_number) VALUES(%s)", ("ACC250201"+suffix,))
    assert generate(db.cursor(), datetime(2025, 2, 1)) == "ACC25020104"
    assert generate(db.cursor(), datetime(2025, 2, 2)) == "ACC25020201"


BOARD_CASES = [
    ("follow_sop", "work_req_no", "FS", 4),
    ("subcontract_approval", "approval_number", "SA", 3),
    ("subcontract_report", "report_number", "SR", 3),
    ("safe_workplace", "safeplace_no", "SP", 4),
    ("full_process", "fullprocess_number", "FP", 5),
    ("safety_instruction", "issue_number", "", 2),
]


def _dynamic_board(db, monkeypatch, board, column, prefix, digits):
    from repositories.boards.follow_sop_repository import FollowSopRepository
    from repositories.boards.full_process_repository import FullProcessRepository
    from repositories.boards.safe_workplace_repository import SafeWorkplaceRepository
    from repositories.boards.safety_instruction_repository import SafetyInstructionRepository
    from repositories.boards.subcontract_repository import SubcontractApprovalRepository, SubcontractReportRepository

    repo = dict(follow_sop=FollowSopRepository, subcontract_approval=SubcontractApprovalRepository,
                subcontract_report=SubcontractReportRepository, safe_workplace=SafeWorkplaceRepository,
                full_process=FullProcessRepository, safety_instruction=SafetyInstructionRepository)[board]("test")
    table = board if prefix else "safety_instructions"
    detail = board + "_details"
    db.execute(f"CREATE TABLE {table}({column} text PRIMARY KEY,custom_data jsonb)")
    db.execute(f"CREATE TABLE {detail}({column} text PRIMARY KEY,detailed_content text)")
    stem = prefix + get_korean_time().strftime("%y%m%d" if prefix else "%Y-%m-")
    previous = stem + "9"*digits
    db.execute(f"INSERT INTO {table}({column}) VALUES (%s)", (previous,))
    db.commit()
    monkeypatch.setattr(repo, "connection", lambda: nullcontext(db))
    if prefix:
        monkeypatch.setattr(repo, "_resolve_table_name", lambda conn: table)
        monkeypatch.setattr(repo, "_get_columns", lambda *_: [column, "custom_data"])
    else:
        monkeypatch.setattr(repo, "_get_table_columns",
                            lambda conn, t: [column, "custom_data" if t == table else "detailed_content"])
    if hasattr(repo, "_normalize_list_custom_data"):
        monkeypatch.setattr(repo, "_normalize_list_custom_data", lambda conn, data: (data, []))
    return repo, table, detail, stem, previous


@pytest.mark.parametrize("board, column, prefix, digits", BOARD_CASES)
def test_board_save_with_stale_number(db, app, monkeypatch, board, column, prefix, digits):
    repo, table, detail, stem, previous = _dynamic_board(db, monkeypatch, board, column, prefix, digits)
    for i in range(2):
        expected = stem + str(10**digits+i)
        data = {column: previous, "detailed_content": "new", "custom_data": json.dumps({column: previous})}
        with app.test_request_context("/", method="POST", data=data):
            session["user_id"] = "tester"
            result, status = repo.save_from_request(request)
        assert status == 200 and result[column] == expected
        assert db.execute(f"SELECT detailed_content FROM {detail} WHERE {column}=%s",
                          (expected,)).fetchone()["detailed_content"] == "new"
    assert db.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 3
    assert db.execute(f"SELECT custom_data FROM {table} WHERE {column}=%s",
                      (previous,)).fetchone()["custom_data"] is None


@pytest.mark.parametrize("board, column, prefix, digits", BOARD_CASES)
def test_dynamic_board_second_file_failure_rolls_back(db, app, tmp_path, monkeypatch, board, column, prefix, digits):
    repo, table, detail, _, previous = _dynamic_board(db, monkeypatch, board, column, prefix, digits)
    db.execute(ATTACHMENT_SCHEMA)
    db.commit()
    # Keep the actual board transaction, including pooled close on failure.
    monkeypatch.delattr(repo, "connection")
    monkeypatch.setattr(board_services, "get_board_config", lambda _: {"upload_path": str(tmp_path)})
    second = upload(b"second")
    data = {"detailed_content": "new", "files": [upload(b"first"), second]}
    calls = []
    original = FileStorage.save

    def fail_second(file, stream):
        calls.append(file.filename)
        if len(calls) == 2:
            raise OSError("disk full")
        return original(file, stream)

    with app.test_request_context("/", method="POST", data=data), patch.object(FileStorage, "save", fail_second):
        session["user_id"] = "tester"
        with pytest.raises(OSError, match="disk full"):
            repo.save_from_request(request)
    assert len(calls) == 2
    assert not list(tmp_path.iterdir())
    assert [r[column] for r in db.execute(f"SELECT {column} FROM {table}").fetchall()] == [previous]
    assert not db.execute(f"SELECT * FROM {detail}").fetchall()
    assert not db.execute(f"SELECT * FROM {board}_attachments").fetchall()


@pytest.mark.parametrize("field_type", ["text", "jsonb"])
def test_retry_same_form_and_new_identical_submission(db, register, attachments, field_type):
    if field_type == "text":
        db.execute("ALTER TABLE accidents_cache ALTER COLUMN custom_data TYPE text")
        db.commit()
    token = uuid4().hex
    original = register(db, "one", submission_id=token, files=upload(b"a"))
    assert register(db, "one", expected=409, submission_id=token, files=upload(b"a")) == original
    assert register(db, "one", submission_id=uuid4().hex) != original
    assert db.execute("SELECT count(*) AS n FROM accident_attachments").fetchone()["n"] == 1
    assert db.execute("SELECT count(*) AS n FROM accidents_cache").fetchone()["n"] == 2


def test_unique_file_creation_is_exclusive(tmp_path, monkeypatch):
    import attachment_storage
    existing = tmp_path / "clash.pdf"
    existing.write_bytes(b"old")
    values = iter([SimpleNamespace(hex="clash"), SimpleNamespace(hex="new")])
    monkeypatch.setattr(attachment_storage, "uuid4", lambda: next(values))
    path = attachment_storage.save_upload(tmp_path, "test.pdf", upload(b"new"))
    assert existing.read_bytes() == b"old"
    assert Path(path).read_bytes() == b"new"


def test_replacement_protects_existing_file_used_as_source(replace, tmp_path, db):
    old = tmp_path / "uploads" / "old.pdf"
    assert replace([old])[0] == 200
    assert old.read_bytes() == b"old"
    dest = Path(db.execute("SELECT file_path FROM partner_attachments").fetchone()["file_path"])
    assert dest != old and dest.read_bytes() == b"old"


def test_excel_import_uses_highest_number_not_count(db, register, app):
    import openpyxl
    for n in ["01", "03"]:
        db.execute("INSERT INTO accidents_cache(accident_number,accident_name) VALUES (%s,'keep')",
                   ("ACC250201" + n,))
    db.commit()
    book = openpyxl.Workbook()
    book.active.append(["사고명", "재해날짜"])
    book.active.append(["first", "2025-02-01"])
    book.active.append(["second", "2025-02-01"])
    stream = io.BytesIO()
    book.save(stream)
    stream.seek(0)
    handler = route("import_accidents", get_db_connection=lambda: db, table_exists=lambda *_: False,
                    pyjson=json, generate_manual_accident_number=route("generate_manual_accident_number"))
    with app.test_request_context("/", method="POST", data={"file": (stream, "data.xlsx"),
                                  "skip_duplicates": "on", "validate_data": "on"}), patch.object(db, "close"):
        result = handler()
    assert result.json["success_count"] == 2, result.json
    rows = db.execute("SELECT accident_number, accident_name FROM accidents_cache ORDER BY accident_number").fetchall()
    assert [(r["accident_number"], r["accident_name"]) for r in rows] == [
        ("ACC25020101", "keep"), ("ACC25020103", "keep"), ("ACC25020104", "first"), ("ACC25020105", "second")]


def test_two_simultaneous_replacements_never_mix_sets(db, app, replace, tmp_path):
    from threading import Barrier

    ready = Barrier(2)
    ns = SimpleNamespace(getcwd=lambda: str(tmp_path))
    handler = route("auto_upload_partner_files", os=ns,
                    partner_manager=SimpleNamespace(get_partner_by_business_number=lambda _: {"company_name": "QA"}))

    def submit(batch):
        paths = []
        for i in range(2):
            src = tmp_path / f"{batch}{i}.pdf"
            src.write_bytes(batch.encode())
            paths.append(str(src))
        with app.test_request_context("/", method="POST", json={
                "business_number": "QA", "description": "test", "file_paths": paths}):
            ready.wait(timeout=10)
            return handler()[1]

    from db import portal_pool
    try:
        with ThreadPoolExecutor(2) as pool:
            assert list(pool.map(submit, ["a", "b"])) == [200, 200]
    finally:
        portal_pool.shutdown()
    rows = db.execute("SELECT file_path FROM partner_attachments").fetchall()
    assert len(rows) == 2
    paths = {Path(r["file_path"]) for r in rows}
    assert paths == set((tmp_path / "uploads").iterdir())
    assert len({p.read_bytes() for p in paths}) == 1


def test_parallel_form_replay_is_rejected(db, register):
    from threading import Barrier

    token = uuid4().hex
    ready = Barrier(2)

    def submit(_):
        with get_db_connection() as conn:
            repo = AccidentRepository("test")
            app = Flask(__name__)
            app.secret_key = "test"
            with patch.object(repo, "connection", return_value=nullcontext(conn)), \
                    app.test_request_context("/", method="POST", data={"submission_id": token}):
                session["user_id"] = "tester"
                ready.wait(timeout=10)
                result, status = repo.save_from_request(request)
                return result["accident_number"], status

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, range(2)))
    assert results[0][0] == results[1][0]
    assert sorted(s for _, s in results) == [200, 409]
    assert db.execute("SELECT count(*) AS n FROM accidents_cache").fetchone()["n"] == 1


def test_inline_urls_keep_both_images(app, monkeypatch, tmp_path):
    from upload_utils import sanitize_filename
    handler = route("upload_inline_image", sanitize_filename=sanitize_filename)
    monkeypatch.chdir(tmp_path)
    paths = []
    with patch("time.time", return_value=1234567890):
        for value in (b"a", b"b"):
            with app.test_request_context("/", method="POST", data={"upload": (io.BytesIO(value), "image.png")}):
                url = handler().json["url"]
            assert url.startswith("/uploads/content/") and url.endswith(".png")
            paths.append(tmp_path / url[1:])
    assert [p.read_bytes() for p in paths] == [b"a", b"b"]


def test_generic_item_counter(db, monkeypatch):
    db.execute("CREATE TABLE sample_cache(id serial primary key,sample_number text unique,sample_date date,"
               "title text,content text,custom_data jsonb,created_by text,created_at timestamp,updated_at timestamp)")
    prefix = datetime.now().strftime("EX-%Y-%m-")
    db.execute("INSERT INTO sample_cache(sample_number) VALUES (%s)", (prefix + "9999",))
    db.commit()
    monkeypatch.setattr(board_services, "get_board_config",
                        lambda _: {"number_prefix": "EX", "cache_table": "sample_cache"})
    service = board_services.ItemService("sample", None)
    for i in [10000, 10001]:
        assert service.register({"title": "test"})["number"] == prefix + str(i)


def test_registration_template_sends_submission_id(app):
    html = (Path(__file__).parents[1] / "templates" / "accident-register.html").read_text(encoding="utf-8")
    app.jinja_env.parse(html)
    line, = [s for s in html.splitlines() if "formData.append('submission_id'" in s]
    token = uuid4().hex
    assert app.jinja_env.from_string(line).render(submission_id=token).strip() == (
        f"""formData.append('submission_id', "{token}");""")


def test_change_request_binds_attachments_to_saved_number(db, app, tmp_path, monkeypatch):
    monkeypatch.setattr(board_services, "get_board_config", lambda _: {"upload_path": str(tmp_path)})
    db.execute(ATTACHMENT_SCHEMA)
    db.commit()
    handler = route("register_change_request", pyjson=json, DB_PATH=None, get_db_connection=lambda *a, **k: db,
                    generate_change_request_number=route("generate_change_request_number"),
                    _table_has_column=lambda *_: True)
    preview = get_korean_time().strftime("CR%y%m001")
    for i in (1, 2):
        form = {"data": json.dumps({"request_number": preview, "detailed_content": str(i)}),
                "files": upload(str(i).encode())}
        with app.test_request_context("/", method="POST", data=form), patch.object(db, "close"):
            session["user_id"] = "tester"
            result = handler()
            assert result.json["request_number"] == preview[:-1] + str(i)
    rows = db.execute("SELECT request_number,custom_data,detailed_content,file_path FROM partner_change_requests "
                      "JOIN change_request_details USING(request_number) "
                      "JOIN change_request_attachments USING(request_number) ORDER BY request_number").fetchall()
    assert len(rows) == 2
    for i, row in enumerate(rows, 1):
        assert row["request_number"] == json.loads(row["custom_data"])["request_number"]
        assert row["detailed_content"] == Path(row["file_path"]).read_text(encoding="utf-8") == str(i)


@pytest.mark.parametrize("level,expected", [(0, []), (1, ["A"]), (2, ["B","A"]), (3, ["C","B","A"])])
def test_accident_export_matches_filtered_list(db, register, app, monkeypatch, level, expected):
    from controllers.boards.accident_controller import AccidentController, build_accident_config

    db.execute("ALTER TABLE accidents_cache ADD COLUMN is_deleted int DEFAULT 0")
    db.execute("""
        INSERT INTO accidents_cache(accident_number,created_by_login,created_by_dept_id,created_by,
                                    workplace,accident_grade,accident_date,is_deleted)
        VALUES ('A','user_1','D',NULL,'W','G','2026-05-01',0),
               ('B','other','D',NULL,'W','G','2026-05-02',0),
               ('C','other','X','other/userX1','W','G','2026-05-03',0),
               ('D','user_1','D',NULL,'Z','G','2026-05-01',0),
               ('E','user_1','D',NULL,'W','H','2026-05-01',0),
               ('F','user_1','D',NULL,'W','G','2025-05-01',0),
               ('G','user_1','D',NULL,'W','G','2026-05-01',1)
    """)
    db.commit()
    repo = AccidentRepository("test")
    monkeypatch.setattr(repo, "_accident_permission_level", lambda action: level if action == "read" else 0)
    ctrl = AccidentController(build_accident_config(), repo)
    with app.test_request_context("/?workplace=W&accident_grade=G&accident_date_start=2026-05-01&accident_date_end=2026-05-03"):
        session.update(user_id="user_1",deptid="D")
        total, rows = repo._fetch_accident_rows(db, ctrl._extract_filters(request), 1, 20, repo._ensure_scope_columns(db))
        assert total == len(expected)
        assert [r["accident_number"] for r in rows] == expected
        assert [r["accident_number"] for r in ctrl.export_rows(request, db, 20)] == expected
        assert [r["accident_number"] for r in ctrl.export_rows(request, db, 1)] == expected[:1]


def test_post_and_uploads_rollback_together(db, register, app, attachments, tmp_path):
    db.commit()
    repo = AccidentRepository("test")
    with app.test_request_context("/", method="POST", data={
        "accident_name": "test", "files": [upload(b"a"), upload(b"b")],
        "attachment_data": json.dumps([{"description":"keep"}, {"description":"reject"}])}):
        session["user_id"] = "test"
        db.execute("ALTER TABLE accident_attachments ADD CHECK (description <> 'reject')")
        db.commit()
        with pytest.raises(Exception, match="accident_attachments_description_check"):
            repo.save_from_request(request)
    for name in ("accidents_cache", "accident_details", "accident_attachments"):
        assert db.execute(f"SELECT count(*) AS n FROM {name}").fetchone()["n"] == 0
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("skip_key,skip_val", [("skip_duplicate","true"), ("skip_duplicates","on")])
def test_import_savepoints_validation_and_duplicates(db, register, skip_key, skip_val):
    import openpyxl
    from repositories.boards.accident_import import import_rows
    db.execute("ALTER TABLE accidents_cache ADD CHECK (accident_name <> 'reject')")
    db.commit()
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["사고명", "재해날짜", "층", "시간"])
    sheet.append(["ok", datetime(2025, 1, 1), 0, 0])
    sheet.append(["reject", "2025/01/01", 1, 2])
    sheet.append(["ok", "2025.01.01", 0, 1])
    sheet.append(["ok", "2025-01-01", 0, 0])
    sheet.append(["bad", "2025-02-31", None, None])
    sheet.append(["", "2025-01-01", None, None])
    sheet.append([None]*4)
    options = {skip_key: skip_val, "validate_data": "true"}
    result = import_rows(db, sheet, options, {"created_by_login": "tester"})
    db.commit()
    assert result["success_count"] == 2 and result["error_count"] == 3 and result["skipped_count"] == 1
    rows = db.execute("SELECT * FROM accidents_cache ORDER BY accident_number").fetchall()
    assert [r["accident_number"] for r in rows] == ["ACC25010101", "ACC25010102"]
    assert all(r["floor"] == "0" and r["created_by_login"] == "tester" for r in rows)
    assert [r["custom_data"]["accident_time"] for r in rows] == ["0","1"]
    assert import_rows(db, sheet, options)["skipped_count"] == 3
    db.commit()
    options[skip_key] = "false"
    assert import_rows(db, sheet, options)["success_count"] == 3
    db.commit()
    assert db.execute("SELECT count(*) FROM accidents_cache").fetchone()[0] == 5


def test_rollback_meta_delete_and_change(db, register, app, attachments, tmp_path):
    number = register(db, "original")
    a, b = attachments.bulk_add(number, [upload(b"a"), upload(b"b")], {"description": "old"})
    db.commit()
    repo = AccidentRepository("test")
    data = {"accident_number": number, "accident_name": "changed", "detailed_content": "changed",
            "deleted_attachments": json.dumps([a]), "attachment_data": json.dumps([{"id": b, "description": "new"}]),
            "files": [upload(b"c"), upload(b"d")]}
    save = FileStorage.save
    def fail_second(file, stream):
        if file.read() == b"d":
            raise OSError("disk full")
        file.seek(0)
        return save(file, stream)
    with app.test_request_context("/", method="POST", data=data), \
            patch.object(repo, "_record_matches_scope", return_value=True), \
            patch.object(FileStorage, "save", fail_second), pytest.raises(OSError):
        session["user_id"] = "tester"
        repo.update_from_request(request)
    assert db.execute("SELECT accident_name FROM accidents_cache").fetchone()[0] == "original"
    assert db.execute("SELECT detailed_content FROM accident_details").fetchone()[0] == "original"
    assert [r["description"] for r in attachments.list(number)] == ["old", "old"]
    assert sorted(p.read_bytes() for p in tmp_path.iterdir()) == [b"a", b"b"]


def test_external_connection_owns_attachment_changes(db, attachments, tmp_path):
    key = attachments.add("A", upload(b"old"))
    db.commit()
    assert not attachments.update_meta(key, {"description":"other"}, item_id="B")
    assert attachments.delete([key], item_id="B") == 0
    attachments.delete([key], hard_delete=True)
    attachments.add("B", upload(b"new"))
    db.rollback()
    assert [p.read_bytes() for p in tmp_path.iterdir()] == [b"old"]
    assert attachments.download(key)
    assert attachments.list("B") == []


def test_standalone_bulk_is_atomic(db, attachments, tmp_path):
    db.commit()
    service = board_services.AttachmentService("accident", None)
    key = service.add("saved", upload(b"1"))
    new = upload(b"3")
    with patch.object(new, "save", side_effect=OSError("disk full")), pytest.raises(OSError):
        service.bulk_add("new", [upload(b"2"), new])
    assert [p.read_bytes() for p in tmp_path.iterdir()] == [b"1"]
    assert service.download(key) and service.list("new") == []
    assert service.update_meta(key, {"description":"edited"})
    assert service.list("saved")[0]["description"] == "edited"
    assert service.delete([key], hard_delete=True) == 1
    assert not list(tmp_path.iterdir())


def test_hard_delete_retries_locked_files(db, attachments, tmp_path):
    first, second = attachments.bulk_add("x", [upload(b"1"), upload(b"2")])
    db.commit()
    with patch("attachment_storage.discard", return_value=False):
        attachments.delete([first], hard_delete=True)
        db.commit()
    assert db.execute("SELECT count(*) FROM board_attachment_cleanup").fetchone()[0] == 1
    attachments.delete([second], hard_delete=True)
    db.commit()
    assert not db.execute("SELECT * FROM board_attachment_cleanup").fetchall()
    assert not list(tmp_path.iterdir())


def test_attachments_schema_upgrade_and_single_read(db, tmp_path, monkeypatch):
    from db.postgres import PostgresCursor

    db.execute("CREATE TABLE accident_attachments(id serial primary key, accident_number text, "
               "file_name text, file_path text, is_deleted boolean default false)")
    db.execute("INSERT INTO accident_attachments(accident_number,file_name,file_path) VALUES('A','old','p')")
    db.execute(ATTACHMENT_SCHEMA)
    db.execute(ATTACHMENT_SCHEMA)
    db.commit()
    for board, column in board_services.AttachmentService.ID_COLUMN_MAP.items():
        assert db.execute(f"SELECT {column},description,uploaded_at FROM {board}_attachments LIMIT 0")
    monkeypatch.setattr(board_services, "get_board_config", lambda _: {"upload_path": str(tmp_path)})
    calls = []
    execute = PostgresCursor.execute
    def counted(cur, sql, *args):
        calls.append(sql.strip().split()[0])
        return execute(cur, sql, *args)
    monkeypatch.setattr(PostgresCursor, "execute", counted)
    service = board_services.AttachmentService("accident", None, db)
    assert service.list("A")[0]["file_name"] == "old"
    assert calls == ["SELECT"]
    keys = service.bulk_add("A", [upload(b"a"), upload(b"b")])
    assert calls == ["SELECT", "INSERT", "INSERT"]
    service.delete(keys)
    db.commit()
    assert len(service.list("A")) == 1


@pytest.mark.parametrize("count", [20, 100])
def test_batched_mapping_does_not_cache_across_boards_or_requests(db, monkeypatch, count):
    from common_mapping import smart_apply_mappings
    from db.postgres import PostgresCursor

    db.execute("""
        CREATE TABLE dropdown_option_codes_v2(board_type text, column_key text, option_code text,
              option_value text, display_order int, is_active int);
        CREATE TABLE dropdown_option_codes(column_key text, option_code text, option_value text,
              display_order int, is_active int);
        INSERT INTO dropdown_option_codes_v2
            SELECT 'accident','k'||i,'0','zero',1,1 FROM generate_series(0,4) i;
        INSERT INTO dropdown_option_codes_v2 VALUES
            ('accident','k1','1','one',2,1), ('accident','k1','2','inactive',3,0),
            ('safe_workplace','k1','0','different',1,1),
            ('accident','json','unused','["red","blue"]',1,1);
        INSERT INTO dropdown_option_codes VALUES
            ('old','0','legacy',1,1), ('k1','0','ignore',1,1);
    """)
    db.commit()
    calls = []
    execute = PostgresCursor.execute
    def counted(cur, sql, *args):
        if "FROM dropdown_option_codes" in sql:
            calls.append(sql)
        return execute(cur, sql, *args)
    monkeypatch.setattr(PostgresCursor, "execute", counted)
    columns = [{"column_type":"dropdown", "column_key":"k"+str(i)} for i in range(5)]
    rows = [dict(k0=0,k1='["0","1","2"]',k2=["0","x"],k3=None,k4="0") for _ in range(count)]
    smart_apply_mappings(rows, "accident", columns, None)
    assert len(calls) == 1
    assert rows[-1]["custom_mapped"] == dict(k0="zero",k1="zero, one, 2",k2="zero, x",k3="-",k4="zero")
    assert rows[0]["k0_label"] == "zero"
    db.execute("UPDATE dropdown_option_codes_v2 SET option_value='changed' WHERE board_type='accident' AND option_code='0'")
    db.commit()
    calls.clear()
    mapped = smart_apply_mappings([dict(k1="0"), dict(old=0)], "accident", columns, None)
    assert len(calls) == 2
    assert mapped[0]["custom_mapped"]["k1"] == mapped[0]["k1_label"] == "changed"
    assert mapped[1]["old_label"] == "legacy"
    assert smart_apply_mappings([dict(k1="0")], "safe_workplace", columns, None)[0]["k1"] == "different"
    from common_mapping import export_mapper
    variants = [{"column_key":"json", "column_type":"dropdown"}]
    encoded = '["JSON_002","JSON_001"]'
    visible = smart_apply_mappings([{"json":encoded}], "accident", variants, None)[0]
    excel = export_mapper("accident", variants, None)
    assert visible["json_label"] == visible["custom_mapped"]["json"] == excel("json", encoded) == "blue, red"
    assert board_services.CodeService("accident", None).display_options(["json"])["json"] == [
        {"code":"JSON_001","value":"red"}, {"code":"JSON_002","value":"blue"}]
    db.execute("DROP TABLE dropdown_option_codes")
    db.commit()
    assert smart_apply_mappings([dict(k1="0")], "accident", columns, None)[0]["k1"] == "changed"


def test_attachment_stats_and_rollback_after_aborted_sql(db, attachments, tmp_path):
    db.commit()
    attachments.add("A", upload(b"123"))
    assert attachments.get_stats("A")["total_size"] == 3
    assert attachments.get_stats()["item_count"] == 1
    with pytest.raises(Exception):
        db.execute("SELECT 1 / 0")
    with pytest.raises(RuntimeError, match="failed attachment transaction"):
        db.commit()
    assert not list(tmp_path.iterdir())
    assert attachments.get_stats()["total_count"] == 0


def test_commit_with_unknown_outcome_preserves_files():
    from unittest.mock import MagicMock
    from db.postgres import PostgresConnection
    conn = PostgresConnection.__new__(PostgresConnection)
    conn._conn = MagicMock()
    conn._conn.commit.side_effect = ConnectionError("commit response not received")
    callback = MagicMock()
    conn.on_transaction_end(committed=callback, rolled_back=callback)
    with pytest.raises(ConnectionError):
        conn.commit()
    conn.close()
    callback.assert_not_called()


def test_migration_aborts_if_existing_board_identifier_is_missing(db):
    db.execute("CREATE TABLE follow_sop_attachments(id serial PRIMARY KEY, file_name text, file_path text)")
    db.execute("INSERT INTO follow_sop_attachments(file_name,file_path) VALUES ('keep.pdf','keep')")
    db.commit()
    with pytest.raises(Exception, match="work_req_no"):
        db.execute(ATTACHMENT_SCHEMA)
    db.rollback()
    assert db.execute("SELECT file_name FROM follow_sop_attachments").fetchone()[0] == "keep.pdf"
    assert db.execute("SELECT to_regclass('accident_attachments')").fetchone()[0] is None




@pytest.mark.parametrize("level,ids", [(0, []), (1, ["A"]), (2, ["B","A"]), (3, ["D","B","A"])])
def test_xlsx_download_enforces_scope_and_filters(db, register, app, monkeypatch, level, ids):
    import permission_helpers as menus
    from flask import send_file
    from openpyxl import load_workbook
    from utils.sql_filters import sql_is_active_true, sql_is_deleted_false
    from controllers.boards.accident_controller import AccidentController, build_accident_config
    db.execute("""
        CREATE TABLE user_menu_permissions(login_id text, menu_code text, read_level int, write_level int, is_active boolean);
        ALTER TABLE accidents_cache ADD COLUMN is_deleted integer DEFAULT 0;
        CREATE TABLE section_config(section_key text,section_name text,section_order integer,board_type text,is_deleted integer,is_active integer);
        CREATE TABLE accident_column_config(column_key text,column_name text,column_type text,column_order int,is_active int,is_deleted int,tab text);
        INSERT INTO accident_column_config VALUES ('workplace','site','dropdown',1,1,0,null);
        CREATE TABLE dropdown_option_codes_v2(board_type text,column_key text,option_code text,option_value text,is_active int,display_order int);
        INSERT INTO dropdown_option_codes_v2 VALUES ('accident','workplace','W','SITE-A',1,1);
        INSERT INTO accidents_cache(accident_number,accident_name,workplace,accident_grade,created_by_login)
        VALUES ('A','selected','W','A','test'),('B','not mine','W','A','other'),('C','filtered','W','B','test'), ('D','other','W','A','another');
        UPDATE accidents_cache SET created_by_dept_name='local' WHERE accident_number='B';
    """)
    db.execute("INSERT INTO user_menu_permissions VALUES ('test', 'ACCIDENT_MGT', %s, 0, true)", (level,))
    db.commit()
    repo = AccidentRepository("test")
    monkeypatch.setattr(menus, "PERMISSION_ENABLED", True)
    monkeypatch.setattr(menus, "SUPER_ADMIN_USERS", [])
    ctrl = AccidentController(build_accident_config(), repo)
    handler = route("export_accidents_excel", _accident_controller=ctrl, DB_PATH=None, pyjson=json,
                    sql_is_active_true=sql_is_active_true, sql_is_deleted_false=sql_is_deleted_false,
                    _get_export_row_limit=lambda: 100, enforce_permission=menus.enforce_permission, send_file=send_file)
    with app.test_request_context("/?workplace=W&accident_grade=A"):
        session.update(user_id="test", deptname="local")
        _, rows = repo._fetch_accident_rows(db, ctrl._extract_filters(request), 1, 20, repo._ensure_scope_columns(db))
        assert [r["accident_number"] for r in rows] == ids
        response = handler()
        if not level:
            assert response[1] == 403
            return
        assert not isinstance(response, tuple), response[0].json
        response.direct_passthrough = False
        wb = load_workbook(io.BytesIO(response.get_data()))
        saved = list(wb.active.values)[1:]
        assert [r[0] for r in saved] == ids
        assert all(r[-1] == "SITE-A" for r in saved)
        wb.close()
        response.close()


def test_import_endpoint_counts_committed_rows(db, register, app):
    import openpyxl
    db.execute("ALTER TABLE accidents_cache ADD CHECK (accident_name <> 'reject')")
    db.commit()
    book = openpyxl.Workbook()
    book.active.append(["사고명", "재해날짜"])
    for text in ["first","reject","second","first"]:
        book.active.append([text, "2025-02-01"])
    payload = io.BytesIO()
    book.save(payload)
    book.close()
    handler = route("import_accidents")
    with app.test_request_context("/", method="POST", data={"file": (io.BytesIO(payload.getvalue()), "rows.xlsx"),
                                  "skip_duplicate":"true", "validate_data":"true"}):
        session.update(user_id="local_user", deptid="dept")
        response = handler()
        result = response.json
        assert result["success_count"] == 2 and result["error_count"] == result["skipped_count"] == 1
    rows = db.execute("SELECT * FROM accidents_cache ORDER BY accident_number").fetchall()
    assert [r["accident_name"] for r in rows] == ["first", "second"]
    assert all(r["created_by_login"] == "local_user" and r["created_by_dept_id"] == "dept" for r in rows)


@pytest.mark.parametrize("board", ["follow_sop", "full_process", "safe_workplace", "change_request",
                                   "subcontract_approval", "subcontract_report", "safety_instruction"])
def test_xlsx_dropdown_exports_use_board_specific_values(db, app, board):
    from typing import Any, Dict

    from flask import send_file
    from openpyxl import load_workbook
    from utils.sql_filters import sql_is_active_true, sql_is_deleted_false

    change = board == "change_request"
    table = {"change_request": "partner_change_requests", "safety_instruction": "safety_instructions"}.get(board, board)
    sections = "section_config" if change else board + "_sections"
    db.execute(f"""
        CREATE TABLE {sections}(section_key text, section_name text, section_order int,
                                board_type text, is_active int, is_deleted int);
        CREATE TABLE {board}_column_config(column_key text, column_name text, column_type text,
                                         column_order int, is_active int, is_deleted int, tab text);
        INSERT INTO {board}_column_config VALUES ('site','Site','dropdown',1,1,0,null);
        CREATE TABLE {table}(id int, created_at timestamp, status text, is_deleted int, custom_data jsonb);
        INSERT INTO {table} VALUES (1, current_timestamp, 'OK', 0, '{{"site":"S"}}'),
                                   (2, current_timestamp, 'OK', 1, '{{"site":"hidden"}}');
        CREATE TABLE dropdown_option_codes_v2(board_type text, column_key text, option_code text,
                                            option_value text, is_active int, display_order int);
    """)
    db.execute("INSERT INTO dropdown_option_codes_v2 VALUES "
               "('another','site','S','wrong label',1,1),"
               "(%s,'site','S','site label',1,1),(%s,'status','OK','approved',1,1)", (board, board))
    db.commit()
    def permission(code, action, response_type):
        assert (code, action, response_type) == (board.upper(), "view", "json")
        if not session.get("allowed"):
            return jsonify(success=False), 403

    dependencies = dict(DB_PATH=None, Dict=Dict, Any=Any, pyjson=json, send_file=send_file,
                        sql_is_active_true=sql_is_active_true, sql_is_deleted_false=sql_is_deleted_false,
                        _get_export_row_limit=lambda: 100, enforce_permission=permission)
    if not change:
        from importlib import import_module
        prefix = "subcontract" if board.startswith("subcontract") else board
        module = import_module(f"controllers.boards.{prefix}_controller")
        repos = import_module(f"repositories.boards.{prefix}_repository")
        name = "".join(word.title() for word in board.split("_"))
        config = getattr(module, f"build_{board}_config")()
        controller = getattr(module, name + "Controller")(config, getattr(repos, name + "Repository")(None))
        dependencies["EXPORT_CONTROLLERS"] = {board: controller}
        dependencies["_safety_instruction_controller"] = controller
        identifier = {"full_process": "fullprocess_number", "safe_workplace": "safeplace_no",
                      "safety_instruction": "issue_number"}.get(board) or controller.repository.identifier_column
        db.execute(f"""
            ALTER TABLE {table} ADD COLUMN {identifier} text, ADD COLUMN primary_company text,
                ADD COLUMN subcontractor text, ADD COLUMN primary_business_number text,
                ADD COLUMN subcontractor_business_number text;
            INSERT INTO {table}(id,created_at,is_deleted,custom_data)
            VALUES (3,now(),0,'{{"site":"other"}}'), (4,now(),0,'{{"site":"other"}}');
            UPDATE {table} SET {identifier}=id::text, primary_company=CASE WHEN id=3 THEN 'other' ELSE 'target' END,
                primary_business_number=CASE WHEN id=4 THEN '999' ELSE '123' END,
                custom_data=custom_data || '{{"violation_date":"2026-01-01"}}'::jsonb;
        """)
        db.commit()
    def handler():
        if board.startswith("subcontract"):
            dependencies["export_follow_sop_excel"] = route("export_follow_sop_excel", **dependencies)
        return route("export_change_requests_excel" if change else f"export_{board}_excel", **dependencies)()

    args = "" if change else "?company_name=target&business_number=123&violation_date_from=2026-01-01"
    with app.test_request_context("/" + args):
        if not change:
            assert handler()[1] == 403
        session["allowed"] = True
        response = handler()
        assert not isinstance(response, tuple), response[0].json
        response.direct_passthrough = False
        with response:
            wb = load_workbook(io.BytesIO(response.get_data()))
            try:
                header, row = wb.active.values
                assert header[-1] == "Site" and row[-1] == "site label"
                if change:
                    assert row[3] == "approved"
            finally:
                wb.close()

    if not change:
        with app.test_request_context("/"):
            session["allowed"] = True
            dependencies["_get_export_row_limit"] = lambda: 1
            with handler() as response:
                response.direct_passthrough = False
                wb = load_workbook(io.BytesIO(response.get_data()))
                assert len(wb.worksheets) == 2 and "3" in wb.active["A1"].value
                assert wb.worksheets[0].max_row == 2 and wb.worksheets[1] == wb.active
                wb.close()


def test_master_partial_failure_lock_retry_and_force(db):
    from configparser import ConfigParser
    from db.master_sync import refresh, count_rows

    calls = []
    config = ConfigParser()
    config.read_dict({"MASTER_DATA_QUERIES": {"PARTNERS_QUERY": "ok", "DEPARTMENT_QUERY": "ok",
                                               "EMPLOYEE_QUERY": "must never run"}})
    manager = SimpleNamespace(config=config, init_local_tables=lambda: None)
    fails = [True]

    def run(name):
        def target():
            calls.append(name)
            count_rows(fetched=8, applied=7)
            if name == "department" and fails[0]:
                return False
            return True
        return target

    manager.sync_partners_from_external_db = run("partners")
    manager.sync_departments_from_external_db = run("department")
    db.execute("CREATE TABLE master_sync_state(id int PRIMARY KEY, last_master_sync timestamp)")
    db.commit()
    with get_db_connection() as blocker:
        blocker.execute("SELECT pg_advisory_xact_lock(hashtextextended('portal:master-daily',0))")
        assert refresh(db, manager)["busy"] and not calls
    assert refresh(db, manager)["failed"] == ["departments"]
    assert db.execute("SELECT * FROM master_sync_state").fetchone() is None
    rows = db.execute("SELECT * FROM master_sync_targets ORDER BY name").fetchall()
    assert rows[0]["last_success"] is None and rows[0]["applied"] == 0
    assert rows[1]["fetched"] == 8 and rows[1]["applied"] == 7
    fails[0] = False
    assert refresh(db, manager)["success"]
    assert refresh(db, manager)["updated"] == []
    assert calls == ["partners", "department", "department"]
    stamp = db.execute("SELECT last_master_sync FROM master_sync_state").fetchone()[0]
    assert stamp is not None
    fails[0] = True
    assert not refresh(db, manager, force=True)["success"]
    assert db.execute("SELECT last_master_sync FROM master_sync_state").fetchone()[0] == stamp
    row = db.execute("SELECT * FROM master_sync_targets WHERE name='departments'").fetchone()
    assert not row["succeeded"] and row["last_success"]
    fails[0] = False
    assert refresh(db, manager)["updated"] == ["departments"]


def test_partner_snapshot_rollback_preserves_flags(db):
    from db.master_sync import replace_partners
    db.execute("""CREATE TABLE partners_cache (
        business_number text primary key, company_name text not null check(company_name <> 'reject'),
        partner_class text, business_type_major text, business_type_minor text, hazard_work_flag text,
        representative text, address text, average_age float, annual_revenue float,
        transaction_count int, permanent_workers int, is_deleted int);
        INSERT INTO partners_cache (business_number,company_name,is_deleted)
        SELECT n::text,'before',n%2 FROM generate_series(1,5) AS n""")
    db.commit()

    def row(n, label="after"):
        return (str(n), label, *([None] * 10))

    complete = [row(n) for n in range(1, 6)]
    for batch, received in [([], 5), (complete[:2], 2), (complete, 10), (complete + [row(2, "conflict")], 6)]:
        with pytest.raises(ValueError), get_db_connection() as write:
            replace_partners(write, batch, received, 80)
    with pytest.raises(Exception, match="partners_cache_company_name_check"), get_db_connection() as write:
        replace_partners(write, complete + [row(6, "reject")], 6, 80)
    assert db.execute("SELECT count(*) FROM partners_cache WHERE company_name='before'").fetchone()[0] == 5
    with get_db_connection() as write:
        assert replace_partners(write, complete + [row(2)], 6, 80) == 5
    rows = db.execute("SELECT * FROM partners_cache ORDER BY business_number").fetchall()
    assert all(r["company_name"] == "after" for r in rows)
    assert [r["is_deleted"] for r in rows] == [1, 0, 1, 0, 1]


@pytest.mark.parametrize("with_board", [True, False])
def test_dropdown_history_postgres_date(db, app, with_board):
    db.execute("CREATE TABLE dropdown_code_audit(column_key text,changed_at timestamp,board_type text)")
    db.execute("""INSERT INTO dropdown_code_audit VALUES ('item',now(),'follow_sop'),
        ('old',now()-INTERVAL '8 days','follow_sop'), ('other',now(),'safe_workplace')""")
    if not with_board:
        db.execute("ALTER TABLE dropdown_code_audit DROP COLUMN board_type")
    db.commit()
    with app.test_request_context("/"):
        response = route("board_dropdown_audit_summary")("follow-sop")
        assert response.json["recent_changes"][0]["total_changes"] == (1 if with_board else 2)


def test_change_request_columns_routes(db, app):
    from column_service import ColumnConfigService

    def call(name, method="GET", payload=None, *args):
        with app.test_request_context("/api/change-request/columns", method=method, json=payload):
            response = route(name, DB_PATH=None, ColumnConfigService=ColumnConfigService)(*args)
            assert not isinstance(response, tuple), response[0].json
            return response.json

    assert call("get_change_request_columns") == []
    field = dict(column_key="testing", column_name="test title", column_type="text", is_active=1)
    added = call("add_change_request_column", "POST", field)
    assert added["success"]
    assert call("get_change_request_columns")[0]["column_name"] == "test title"
    field["column_name"] = "revision"
    assert call("update_change_request_column", "PUT", field, added["id"])["success"]
    assert call("get_change_request_columns")[0]["column_name"] == "revision"
    assert call("delete_change_request_column", "DELETE", {}, added["id"])["success"]
    assert call("get_change_request_columns") == []


def test_startup_retries_once_then_queues_in_background(app):
    import threading
    from unittest.mock import Mock

    init = Mock(side_effect=[RuntimeError("retry"), None])
    worker, sync, background = Mock(), Mock(), Mock()
    config = SimpleNamespace(external_db_enabled=True)
    boot = route("boot_sync_once", _boot_lock=threading.Lock(), boot_sync_done=False,
                 init_db=init, start_contract_evaluation_worker=worker, db_config=config,
                 _initial_data_sync=sync, threading=SimpleNamespace(Thread=background))
    boot()
    assert not boot.__globals__["boot_sync_done"] and not worker.called
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: boot(), range(8)))
    assert init.call_count == 2 and worker.call_count == 1
    assert background.call_args.kwargs["target"] is sync and not sync.called
    background.return_value.start.assert_called_once()


def test_master_refresh_with_stub_sources(db):
    # Avoid database_config module-level initialization against any default schema.
    from configparser import ConfigParser
    import pandas as pd
    import numpy as np
    import traceback
    from db.master_sync import refresh, count_rows, replace_partners

    source = Path(__file__).parents[1] / "database_config.py"
    tree = ast.parse(source.read_text(encoding="utf-8-sig"))
    names = {"PartnerDataManager", "_normalize_df", "_ensure_boot_sync_tables", "maybe_daily_sync_master",
             "maybe_one_time_sync_content", "_safe_int"}
    definitions = [n for n in tree.body if getattr(n, "name", None) in names]
    config = ConfigParser()
    config.read_dict({"MASTER_DATA_QUERIES": {"PARTNERS_QUERY": "partners", "EMPLOYEE_QUERY": "external"},
                      "LOCAL_DATA_QUERIES": {"EMPLOYEE_QUERY": "employees"},
                      "CONTENT_DATA_QUERIES": {"SAFETY_INSTRUCTIONS_QUERY": "one"}})
    sources = {"partners": pd.DataFrame([{"business_number": str(n), "company_name": "ok"} for n in range(5)]),
               "employees": pd.DataFrame([{"employee_id": "emp", "employee_name": "sample"}])}
    ns = dict(globals(), **locals(), IQADB_AVAILABLE=True,
              execute_SQL=lambda key: sources[key].copy() if key == "partners" else pytest.fail(key),
              execute_local_query=lambda key: sources[key].copy(),
              db_config=SimpleNamespace(local_db_path=None))
    exec(compile(ast.Module(body=definitions, type_ignores=[]), str(source), "exec"), ns)
    manager = ns["partner_manager"] = object.__new__(ns["PartnerDataManager"])
    manager.config, manager.local_db_path = config, None
    manager.init_local_tables = lambda: None
    db.execute("""CREATE TABLE partners_cache(business_number text primary key,company_name text not null,
        partner_class text,business_type_major text,business_type_minor text,hazard_work_flag text,
        representative text,address text,average_age int,annual_revenue bigint,transaction_count text,
        permanent_workers int,is_deleted int);
        CREATE TABLE employees_cache(employee_id text primary key,employee_name text,department_name text);
    """)
    db.commit()
    run = ns["maybe_daily_sync_master"]
    assert run()["updated"] == ["partners", "employees"]
    sources["partners"] = pd.DataFrame([{"business_number": None, "company_name": "bad"}])
    assert run(force=True)["failed"] == ["partners"]
    assert db.execute("SELECT count(*) FROM partners_cache").fetchone()[0] == 5
    assert db.execute("SELECT employee_id FROM employees_cache").fetchone()[0] == "emp"
    assert run()["failed"] == ["partners"]
    once = ns["maybe_one_time_sync_content"]
    manager.sync_safety_instructions_from_external_db = lambda: False
    assert not once(force=True)["success"]
    assert db.execute("SELECT count(*) FROM content_sync_state").fetchone()[0] == 0
    manager.sync_safety_instructions_from_external_db = lambda: True
    assert once()["success"]
    assert db.execute("SELECT first_sync_at FROM content_sync_state").fetchone()[0] is not None
    manager.sync_safety_instructions_from_external_db = lambda: pytest.fail("not due")
    assert once()["success"]


@pytest.mark.parametrize("board", [
    "follow_sop", "subcontract_approval", "subcontract_report", "safe_workplace", "full_process"
])
def test_shared_list_json_and_page_order(db, board, monkeypatch):
    from importlib import import_module
    from repositories.common.board_repository import BoardRepository
    from controllers.board_exports import select_for_export

    module = "subcontract" if board.startswith("subcontract") else board
    name = "".join(part.title() for part in board.split("_"))
    repo = getattr(import_module(f"repositories.boards.{module}_repository"), name + "Repository")(None)
    assert type(repo).fetch_list is BoardRepository.fetch_list
    primary = "company_1cha" if board == "full_process" else "company_name_1cha"
    column = repo.identifier_column
    identifier = f", {column} text" if column else ""
    db.execute(f"""
        CREATE TABLE {board}(id int, created_at timestamp, is_deleted int, custom_data jsonb{identifier});
        CREATE TABLE {board}_column_config(column_key text, column_order int, is_active int, is_deleted int);
        CREATE TABLE {board}_sections(section_key text, section_order int, is_active int, is_deleted int);
    """)
    for num, deleted, custom in [
        (1, 0, {"company_name":"Testing", "business_number":"123"}),
        (2, 0, {primary:"testing", primary + "_bizno":"123"}),
        (3, 1, {"company_name":"Testing", "business_number":"123"}),
        (4, 0, {"company_name":"testing", "business_number":"456"}),
        (5, 0, {"company_name":"other", "business_number":"123"}),
    ]:
        db.execute(f"INSERT INTO {board}(id,created_at,is_deleted,custom_data) VALUES(%s,%s,%s,%s)",
                   (num, f"2026-01-0{num if board == 'full_process' else 1}", deleted, json.dumps(custom)))
    if column:
        db.execute(f"UPDATE {board} SET {column}=id::text")
    db.commit()
    filters = {"company_name": " Test ", "business_number": " 23 "}
    for page, expected in [(1, [2]), (2, [1]), (3, [])]:
        total, rows = repo.fetch_list(filters, (page, 1))
        assert total == 2 and [r["id"] for r in rows] == expected
    assert repo.fetch_list({"company_name":"Test"}, (1, 10))[0] == 3
    assert repo.fetch_list({"business_number":"23"}, (1, 10))[0] == 3
    calls = []
    original = repo.connection

    def track():
        calls.append(board)
        return original()

    monkeypatch.setattr(repo, "connection", track)
    controller = SimpleNamespace(repository=repo, config=SimpleNamespace(board_type=board),
                                 _extract_filters=lambda req: filters)
    _, total, rows = select_for_export(controller, None, 10)
    assert total == 2 and [r["id"] for r in rows] == [2, 1]
    assert calls == [board]


def test_shared_partner_export_no_sample_on_failure(db, app):
    from openpyxl import load_workbook
    from utils.sql_filters import sql_is_deleted_false

    handler = route("export_partners_to_excel", sql_is_deleted_false=sql_is_deleted_false,
                    _get_export_row_limit=lambda: 100)
    with app.test_request_context("/?company_name=Visible"):
        response, code = handler()
        assert code == 500 and response.json["success"] is False
        db.execute("""
            CREATE TABLE partners_cache(company_name text, business_number text, permanent_workers int, is_deleted int);
            INSERT INTO partners_cache VALUES ('Visible', '01234', 23, 0), ('VisibleDeleted','234',2,1),
                                              ('Other','345',1,0);
        """)
        db.commit()
        with handler() as response:
            response.direct_passthrough = False
            wb = load_workbook(io.BytesIO(response.get_data()))
            headers, record = wb.active.values
            assert len(headers) == 12 and record[:2] == ("Visible", "01234")
            assert record[-1] == "23명"
            wb.close()
