"""Regression checks for board metadata, updates and popup reads."""
import json
from unittest.mock import Mock

import pytest
from flask import request
from test_board_save_safety import BOARD_CASES, _dynamic_board, app, db
from repositories.boards.follow_sop_repository import DynamicBoardRepository, FollowSopRepository
from repositories.boards.safety_instruction_repository import SafetyInstructionRepository


@pytest.mark.parametrize("repository, lookup", [
    (FollowSopRepository, "_get_columns"),
    (SafetyInstructionRepository, "_get_table_columns"),
])
def test_column_cache_recovers_after_failure(repository, lookup):
    instance = repository("test")
    get_columns = getattr(instance, lookup)
    expected = sorted(["company_name", "custom_data", getattr(instance, "identifier_column", "issue_number")])
    conn = Mock()
    conn.execute.side_effect = [TimeoutError("temporary"),
                                Mock(fetchall=lambda: []),
                                Mock(fetchall=lambda: [{"attname": name} for name in expected])]
    with pytest.raises(TimeoutError):
        get_columns(conn, "demo")
    with pytest.raises(RuntimeError):
        get_columns(conn, "demo")
    assert get_columns(conn, "demo") == expected
    assert get_columns(conn, "demo") == expected
    assert conn.execute.call_count == 3


def test_retry_table_resolution():
    repo = FollowSopRepository("test")
    repo.table_candidates = ("second_table",)
    conn = Mock()
    missing = Mock(fetchone=lambda: {"t": None})
    present = Mock(fetchone=lambda: {"t": "second_table"})
    conn.execute.side_effect = [TimeoutError(), missing, missing, missing, present]
    with pytest.raises(TimeoutError):
        repo._resolve_table_name(conn)
    with pytest.raises(RuntimeError):
        repo._resolve_table_name(conn)
    assert repo._resolve_table_name(conn) == "second_table"


@pytest.fixture(params=BOARD_CASES, ids=[case[0] for case in BOARD_CASES])
def post(db, monkeypatch, request):
    board, key, prefix, digits = request.param
    repo, table, detail, _, previous = _dynamic_board(db, monkeypatch, board, key, prefix, digits)
    for name in ("connection", "_get_table_columns", "_get_columns", "_resolve_table_name"):
        if name in vars(repo):
            monkeypatch.delattr(repo, name)
    db.execute(f"ALTER TABLE {table} ADD is_deleted int DEFAULT 0")
    db.execute(f"UPDATE {table} SET custom_data = %s", (json.dumps({"hidden": "keep", "name": "old"}),))
    db.commit()
    return repo, table, key, previous, detail


def edit(app, post, **data):
    repo, _, key, previous, _ = post
    with app.test_request_context("/", method="POST", data={key: previous, **data}):
        result = repo.update_from_request(request)
        return result if isinstance(result, tuple) else (result, 200)


def test_edit_does_not_recreate_post(db, app, post):
    repo, table, key, previous, detail = post
    data = {"custom_data": '{"name":"edited"}', "detailed_content": "new"}
    assert edit(app, post, **{key: "ABSENT"}, **data)[1] == 404
    db.execute(f"UPDATE {table} SET is_deleted = 1")
    db.commit()
    assert edit(app, post, **data)[1] == 404
    assert not db.execute(f"SELECT * FROM {detail}").fetchall()
    rows = db.execute(f"SELECT * FROM {table}").fetchall()
    assert len(rows) == 1 and rows[0]["custom_data"]["name"] == "old"


def test_existing_post_without_detail_can_be_edited(db, app, post):
    repo, table, key, previous, detail = post
    for text in ("added", "updated"):
        result, status = edit(app, post, custom_data=json.dumps({"name": text}), detailed_content=text)
        assert status == 200 and result["success"]
        assert db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]["name"] == text
        rows = db.execute(f"SELECT * FROM {detail}").fetchall()
        assert len(rows) == 1 and rows[0]["detailed_content"] == text


def test_edit_detail_failure_rolls_back_parent(db, app, post):
    repo, table, key, previous, detail = post
    db.execute(f"ALTER TABLE {detail} ADD CHECK (detailed_content <> 'fail')")
    db.commit()
    with pytest.raises(Exception, match="(?i)check|23514"):
        edit(app, post, custom_data='{"name":"bad"}', detailed_content="fail")
    assert db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]["name"] == "old"


def test_instruction_metadata_failure_retries_both_writes(db, app, monkeypatch):
    from repositories.common import board_edit
    args = BOARD_CASES[-1]
    repo, table, detail, _, previous = _dynamic_board(db, monkeypatch, *args)
    for name in ("connection", "_get_table_columns"):
        monkeypatch.delattr(repo, name)
    post = repo, table, args[1], previous, detail
    lookup = board_edit.visible_column_names
    attempts = []

    def fail_once(conn, name):
        attempts.append(name)
        if len(attempts) == 1:
            raise TimeoutError("transient")
        return lookup(conn, name)

    monkeypatch.setattr(board_edit, "visible_column_names", fail_once)
    data = dict(custom_data='{"field":"value"}', detailed_content="changed")
    with pytest.raises(TimeoutError):
        edit(app, post, **data)
    assert not db.execute(f"SELECT * FROM {detail}").fetchall()
    assert edit(app, post, **data)[1] == 200
    assert db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]["field"] == "value"
    assert db.execute(f"SELECT detailed_content FROM {detail}").fetchone()["detailed_content"] == "changed"
    assert attempts.count(table) == 2


def test_required_detail_column_failure(db, app, post):
    _, table, _, _, detail = post
    db.execute(f"ALTER TABLE {detail} DROP COLUMN detailed_content")
    db.commit()
    with pytest.raises(RuntimeError, match="detailed_content"):
        edit(app, post, custom_data='{"name":"discard"}', detailed_content="discard")
    assert db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]["name"] == "old"
    db.execute(f"ALTER TABLE {detail} ADD COLUMN detailed_content text")
    db.commit()
    assert edit(app, post, detailed_content="restored")[1] == 200
    assert db.execute(f"SELECT detailed_content FROM {detail}").fetchone()["detailed_content"] == "restored"


def test_partial_input_and_legacy_fields(db, app, post):
    _, table, key, previous, detail = post
    data = {"basic_info": '{"legacy":true,"name":"legacy"}',
            "custom_data": '{"name":"current","count":0}', "user_name": "ordinary text",
            "detailed_content": "keep"}
    assert edit(app, post, **data)[1] == 200

    def fetch():
        return db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]

    expected = dict(hidden="keep", name="current", legacy=True, count=0)
    assert fetch() == expected
    assert edit(app, post, attachment_data="[]")[1] == 200
    assert fetch() == expected
    assert edit(app, post, sections='{"name":"","rows":[]}', custom_data='{}')[1] == 200
    # Follow SOP and the two subcontract forms have always normalized blanks to null.
    empty = None if table in ("follow_sop", "subcontract_approval", "subcontract_report") else ""
    assert fetch() == dict(expected, name=empty, rows=[])
    assert db.execute(f"SELECT detailed_content FROM {detail}").fetchone()["detailed_content"] == "keep"
    assert edit(app, post, detailed_content="")[1] == 200
    assert db.execute(f"SELECT detailed_content FROM {detail}").fetchone()["detailed_content"] == ""


def test_invalid_inputs_do_not_save(db, app, post):
    repo, table, key, previous, detail = post
    for field, value in (("basic_info", "{"), ("additional", "broken"), ("sections", "[1]"), ("custom_data", "broken"),
                         ("custom_data", "null"), ("attachment_data", "[1]"),
                         ("deleted_attachments", '["x"]')):
        data = {field: value, "detailed_content": "should not persist"}
        assert edit(app, post, **data)[1] == 400
        with app.test_request_context("/", method="POST", data=data):
            assert repo.save_from_request(request)[1] == 400
    assert not db.execute(f"SELECT * FROM {detail}").fetchall()
    rows = db.execute(f"SELECT * FROM {table}").fetchall()
    assert len(rows) == 1 and rows[0]["custom_data"]["name"] == "old"


def test_attachment_edit_keeps_fields_and_scopes_changes(db, app, post, tmp_path, monkeypatch):
    import board_services
    from test_board_save_safety import ATTACHMENT_SCHEMA, upload
    _, table, _, identifier, _ = post
    db.execute(ATTACHMENT_SCHEMA)
    monkeypatch.setattr(board_services, "get_board_config", lambda _: {"upload_path": str(tmp_path)})
    board = "safety_instruction" if table == "safety_instructions" else table
    service = board_services.AttachmentService(board, "test", db)
    first, second = service.bulk_add(identifier, [upload(b"first"), upload(b"second")])
    other = service.add("other", upload(b"other"))
    db.commit()
    meta = [{"id": second, "description": "existing"}, {"isNew": True, "description": "new"}]
    data = dict(deleted_attachments=json.dumps([first, other]), attachment_data=json.dumps(meta),
                files=[upload(b"fresh")])
    assert edit(app, post, **data)[1] == 200
    assert len(service.list("other")) == 1
    assert {row["description"] for row in service.list(identifier)} == {"existing", "new"}
    assert db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]["hidden"] == "keep"


def test_postgres_text_fields_and_disjoint_edits(db, app, post):
    from concurrent.futures import ThreadPoolExecutor
    _, table, _, _, _ = post
    db.execute(f"ALTER TABLE {table} ALTER COLUMN custom_data TYPE text")
    db.commit()

    def patch_one(i):
        return edit(app, post, custom_data=json.dumps({f"field{i}": i}))[1]
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(patch_one, [1, 2])) == [200, 200]
    stored = db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]
    assert json.loads(stored) == dict(field1=1, field2=2, name="old", hidden="keep")


def popup_columns(size):
    return [dict(column_key=f"k{i}", column_type="dropdown", tab="basic_info",
                 dropdown_options='{"inline":"local"}') for i in range(size)]


def seed_popup_options(db, board):
    db.execute("CREATE TABLE dropdown_option_codes_v2(board_type text, column_key text,"
               " option_code text, option_value text, display_order int, is_active int)")
    for key, code, value, order, flag in [
        ("k0", "b", "second", 2, 1), ("k0", "a", "first", 1, 1),
        ("k0", "c", "disabled", 3, 0), ("k0", "d", "unset", 4, None),
        ("k1", "old", '["red", "blue"]', 1, 1), ("k2", "e", "[bad]", 1, 1),
    ]:
        db.execute("INSERT INTO dropdown_option_codes_v2 VALUES (%s,%s,%s,%s,%s,%s)",
                   (board, key, code, value, order, flag))
    db.execute("INSERT INTO dropdown_option_codes_v2 VALUES ('other','k0','x','foreign',1,1)")
    db.execute("CREATE TABLE dropdown_option_codes AS SELECT * FROM dropdown_option_codes_v2")
    db.execute("INSERT INTO dropdown_option_codes VALUES (%s,'k3','x','obsolete',1,1)", (board,))
    db.commit()


def check_popup_values(options):
    assert options["k0"] == [dict(code="a", value="first"), dict(code="b", value="second")]
    assert options["k1"] == [dict(code="K1_001", value="red"), dict(code="K1_002", value="blue")]
    assert options["k2"] == [dict(code="e", value="[bad]")]


@pytest.mark.parametrize("board,key,prefix,digits", [c for c in BOARD_CASES if c[2]])
def test_popup_query_budget(db, app, monkeypatch, board, key, prefix, digits):
    import board_services
    repo, table, _, _, existing = _dynamic_board(db, monkeypatch, board, key, prefix, digits)
    db.execute(f"ALTER TABLE {table} ADD is_deleted int DEFAULT 0")
    seed_popup_options(db, board)
    monkeypatch.setattr(board_services.AttachmentService, "list", lambda *args, **kwargs: [])
    query = Mock(wraps=db.execute)
    monkeypatch.setattr(db, "execute", query)
    preview = Mock(return_value="NEW")
    if isinstance(repo, DynamicBoardRepository):
        monkeypatch.setattr(repo, "id_generator", preview)
    else:
        generator = "generate_safeplace_number" if board == "safe_workplace" else "generate_fullprocess_number"
        monkeypatch.setattr(type(repo).__module__ + "." + generator, preview)
    with app.test_request_context("/"):
        for size in (0, 1, 12, 30):
            monkeypatch.setattr(repo, "fetch_layout", lambda: ([], popup_columns(size)))
            for register in (False, True):
                preview.reset_mock()
                query.reset_mock()
                context = (repo.fetch_register_context(True) if register else
                           repo.fetch_detail_context(existing, True))
                assert context["is_popup"]
                assert preview.call_count == int(register)
                fields = context["section_columns"]["basic_info"]
                assert fields[0]["default_value"] == ("NEW" if register else existing)
                sql = [call.args[0] for call in query.call_args_list if "dropdown_option" in call.args[0]]
                assert len(sql) == int(size > 0)
                if size >= 12:
                    options = context["basic_options"]
                    check_popup_values(options)
                    if isinstance(repo, DynamicBoardRepository):
                        assert options["k3"] == [dict(code="inline", value="local")]
                    else:
                        assert "k3" not in options
                    assert context["dynamic_columns"][0]["dropdown_options_mapped"] == options["k0"]


def test_accident_dynamic_options_use_existing_connection(db):
    from repositories.boards.accident_repository import AccidentRepository
    seed_popup_options(db, "accident")
    repo = AccidentRepository("test")
    repo.connection = Mock(side_effect=AssertionError("extra checkout"))
    for size in (0, 1, 12, 30):
        columns = popup_columns(size)
        conn = Mock(wraps=db)
        repo._prepare_register_columns(conn, columns)
        assert conn.execute.call_count == int(size > 0)
        if size >= 12:
            check_popup_values({col["column_key"]: col["dropdown_options_mapped"] for col in columns})
            assert columns[3]["dropdown_options_mapped"] == []


@pytest.mark.parametrize("page,total,window,expected,prev_page,next_page,windows", [
    (1, 0, 10, [1], None, None, (False, False, 1, 1)),
    (10, 102, 10, list(range(1, 11)), 9, 11, (False, True, 1, 11)),
    (11, 102, 10, [11], 10, None, (True, False, 1, 11)),
    (11, 211, 10, list(range(11, 21)), 10, 12, (True, True, 1, 21)),
    (6, 99, 5, list(range(6, 11)), 5, 7, (True, False, 1, 10)),
])
def test_list_pagination(page, total, window, expected, prev_page, next_page, windows):
    from utils.pagination import Pagination
    pagination = Pagination(page, 10, total)
    assert list(pagination.iter_pages(window)) == expected
    assert (pagination.prev_num, pagination.next_num) == (prev_page, next_page)
    assert (pagination.has_prev, pagination.has_next) == (bool(prev_page), bool(next_page))
    assert pagination.get_window_info(window) == {
        "start": expected[0], "end": expected[-1],
        "has_prev_window": windows[0], "has_next_window": windows[1],
        "prev_window_start": windows[2], "next_window_start": windows[3],
    }


def list_repositories():
    from repositories.boards.accident_repository import AccidentRepository
    from repositories.boards.subcontract_repository import SubcontractApprovalRepository, SubcontractReportRepository
    return (FollowSopRepository, SubcontractApprovalRepository, SubcontractReportRepository,
            SafetyInstructionRepository, AccidentRepository)


def worker_column():
    return dict(column_type="list", column_key="people", column_name="근로자",
                list_item_type="partner_worker",
                child_schema={"childFields": [{"key": "name", "label": "성명", "required": True}]})


@pytest.mark.parametrize("cls", list_repositories())
def test_list_display_payload(cls, monkeypatch):
    repo = cls("test")
    row = dict(name="홍길동", bizno="10")
    raw = json.dumps([row], ensure_ascii=False)
    for data in (raw, [row]):
        payload = repo._build_list_payloads([worker_column(), {"column_type": "text"}],
                                            {"people": data, "other": [1]})
        assert list(payload) == ["people"]
        entry = payload["people"]
        assert entry["raw"] == raw and entry["raw_list"] == [row]
        assert entry["rows"] == [dict(row, worker={"label": row["name"]}, business_no="10")]
        assert entry["errors"] == [] and entry["warnings"] == []
        assert entry["schema"] == worker_column()["child_schema"]
    assert repo._build_list_payloads([worker_column()], {})["people"]["raw"] == "[]"
    assert repo._build_list_payloads([], None) == {}
    monkeypatch.setenv("USE_CHILD_SCHEMA_RENDERER", "0")
    assert not repo._is_child_schema_renderer_enabled()
    monkeypatch.delenv("USE_CHILD_SCHEMA_RENDERER")
    assert repo._is_child_schema_renderer_enabled()


@pytest.mark.parametrize("cls", list_repositories()[:-1])
def test_list_edit_validation(cls):
    repo = cls("test")
    repo._load_list_columns = Mock(return_value={"people": worker_column()})
    assert repo._normalize_list_custom_data(None, {}) == ({}, [])
    repo._load_list_columns.assert_not_called()

    def normalize(value):
        return repo._normalize_list_custom_data(None, {"people": value, "other": "keep"})

    assert normalize(None) == ({"people": [], "other": "keep"}, [])
    for invalid in ("bad", "{}", {}, [1]):
        assert normalize(invalid)[1][0].startswith("[근로자]")
    assert normalize([{"name": "OK"}, {}])[1] == ["[근로자] 행 2: 필수 값 누락: 성명"]
    data, errors = normalize('[{"name":"OK"}]')
    assert not errors and data["people"][0]["worker"]["label"] == "OK"
    assert repo._normalize_list_custom_data(None, {"other": 1}) == ({"other": 1}, [])


DROPDOWN_BOARDS = ("follow-sop", "subcontract-approval", "subcontract-report", "full-process",
                   "safe-workplace", "safety-instruction", "accident")


def dropdown_page(name):
    from pathlib import Path
    from flask import Flask, render_template
    from jinja2 import ChainableUndefined
    portal = Flask("choice", root_path=str(Path(__file__).parents[1]))
    portal.secret_key = "test-only"
    portal.jinja_env.undefined = ChainableUndefined
    portal.jinja_env.filters["date_only"] = str
    portal.jinja_env.globals["url_for"] = lambda key, **kw: "/static/" + kw["filename"] if key == "static" else "/" + key
    record = {"teams": ["T1", "South", "T1"], "work_req_no": "A1", "approval_number": "A2",
              "report_number": "A3", "fullprocess_number": "A4", "issue_number": "A5", "safeplace_no": "A6"}
    col = {"column_key": "teams", "column_name": "Teams", "tab": "basic_info",
           "column_type": "dropdown", "input_type": "dropdown_multi", "column_span": 8}
    options = [dict(code="T1", value="North"), dict(code="T2", value="South"), dict(code="T3", value="West")]
    records = {k: record for k in ("accident", "workplace", "instruction", "process", "sop", "record",
                                     "custom_data", "existing_data", "dynamic_data")}
    with portal.test_request_context("/"):
        return render_template(name + ".html", menu=[], is_popup=True, can_write=True,
                               sections=[dict(section_key="basic_info", section_name="Info", is_active=1)],
                               section_columns={"basic_info": [col]}, dynamic_columns=[col],
                               basic_options={"teams": options}, attachments=[], **records)


def test_search_recovers_on_same_repository(db, post, monkeypatch):
    from repositories.common import board_edit
    repo, table, key, existing, _ = post
    db.execute(f"ALTER TABLE {table} ADD COLUMN created_at timestamp DEFAULT NOW(),"
               " ADD COLUMN company_name text, ADD COLUMN business_number text,"
               " ADD COLUMN primary_company text, ADD COLUMN primary_business_number text,"
               " ADD COLUMN subcontractor text, ADD COLUMN subcontractor_business_number text")
    db.execute(f"UPDATE {table} SET company_name='First', business_number='123',"
               " primary_company='First', primary_business_number='123'")
    db.execute(f"INSERT INTO {table} ({key}, custom_data) VALUES ('second', %s)",
               (json.dumps({"company_name": "Second", "business_number": "456"}),))
    db.commit()
    actual = board_edit.visible_column_names
    calls = []

    def fail_then_recover(conn, name):
        calls.append(name)
        if len(calls) == 1:
            raise TimeoutError("temporary")
        return actual(conn, name)

    def search(company, number):
        filters = dict(company_name=company, business_number=number)
        if table == "safety_instructions":
            return repo._fetch_rows(db, filters, 1, 10)
        return repo.fetch_list_on(db, filters, (1, 10))

    monkeypatch.setattr(board_edit, "visible_column_names", fail_then_recover)
    with pytest.raises(TimeoutError):
        search("First", "123")
    count, rows = search("First", "123")
    assert count == 1 and rows[0][key] == existing
    if table != "safety_instructions":
        count, rows = search("Second", "456")
        assert count == 1 and rows[0][key] == "second"
    assert search("First", "456") == (0, [])
    assert calls == [table, table]


def test_boolean_deleted_flag(db, app, post):
    _, table, _, _, _ = post
    db.execute(f"ALTER TABLE {table} ALTER COLUMN is_deleted DROP DEFAULT,"
               " ALTER COLUMN is_deleted TYPE boolean USING is_deleted = 1")
    db.commit()
    assert edit(app, post, custom_data='{"visible":1}')[1] == 200
    db.execute(f"UPDATE {table} SET is_deleted = true")
    db.commit()
    assert edit(app, post, custom_data='{"visible":2}')[1] == 404
    assert db.execute(f"SELECT custom_data FROM {table}").fetchone()["custom_data"]["visible"] == 1


def test_controller_round_trip(db, app, post, monkeypatch):
    """Real Flask controller and database, without SSO, external services or menu middleware."""
    from controllers.boards import (follow_sop_controller as sop, full_process_controller as full,
                                    safe_workplace_controller as safe, safety_instruction_controller as instruction,
                                    subcontract_controller as sub)
    repo, table, key, existing, detail = post
    controller, config = {
        "follow_sop": (sop.FollowSopController, sop.build_follow_sop_config),
        "subcontract_approval": (sub.SubcontractApprovalController, sub.build_subcontract_approval_config),
        "subcontract_report": (sub.SubcontractReportController, sub.build_subcontract_report_config),
        "safe_workplace": (safe.SafeWorkplaceController, safe.build_safe_workplace_config),
        "full_process": (full.FullProcessController, full.build_full_process_config),
        "safety_instructions": (instruction.SafetyInstructionController, instruction.build_safety_instruction_config),
    }[table]
    if "_normalize_list_custom_data" in vars(repo):
        monkeypatch.delattr(repo, "_normalize_list_custom_data")
        columns = getattr(repo, "column_table", "safety_instruction_column_config")
        db.execute(f"CREATE TABLE {columns}(column_key text,column_name text,column_type text,"
                   "child_schema jsonb,column_order int,is_active int,is_deleted int)")
        db.execute(f"INSERT INTO {columns} VALUES ('people','People','list',%s,1,1,0)",
                   (json.dumps(worker_column()["child_schema"]),))
        db.commit()
    view = controller(config(), repo)
    app.config["TESTING"] = True
    app.add_url_rule("/new", "new", lambda: view.save(request), methods=["POST"])
    app.add_url_rule("/edit", "edit", lambda: view.update(request), methods=["POST"])
    client = app.test_client()
    fields = {"teams": ["T1", "T2"], "people": [{"name": "OK"}]}
    registered = client.post("/new", data={"custom_data": json.dumps(fields),
                                           "detailed_content": "body", "attachment_data": "[]"},
                             content_type="multipart/form-data")
    assert registered.status_code == 200 and registered.json["success"]
    identifier = registered.json[key]
    assert identifier and identifier != existing
    change = {key: identifier, "detailed_content": "edit"}
    if hasattr(repo, "_normalize_list_custom_data"):
        bad = client.post("/edit", data={**change, "custom_data": '{"people":[{}]}'})
        assert bad.status_code == 400 and not bad.json["success"]
        assert db.execute(f"SELECT detailed_content FROM {detail} WHERE {key}=%s",
                          (identifier,)).fetchone()["detailed_content"] == "body"
    edited = client.post("/edit", data=change, content_type="multipart/form-data")
    assert edited.status_code == 200 and edited.json["success"]
    stored = db.execute(f"SELECT custom_data FROM {table} WHERE {key}=%s", (identifier,)).fetchone()
    assert stored["custom_data"] == fields
    assert db.execute(f"SELECT detailed_content FROM {detail} WHERE {key}=%s",
                      (identifier,)).fetchone()["detailed_content"] == "edit"
    assert client.post("/edit", data={key: "missing"}).status_code == 404
