"""Compatibility checks for the shared board code without starting real workers."""
import ast
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, render_template, request
from jinja2 import ChainableUndefined
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
BOARDS = ("accident", "change-request", "safety-instruction", "follow-sop", "subcontract-approval",
          "subcontract-report", "full-process", "safe-workplace")
PAGES = [f"{board}-{action}" for board in BOARDS for action in ("register", "detail")] + ["partner-detail"]


def render_form(name, popup):
    portal = Flask("check", root_path=str(ROOT))
    portal.secret_key = "test-only"
    portal.jinja_env.undefined = ChainableUndefined
    portal.jinja_env.filters["date_only"] = str
    portal.jinja_env.globals["url_for"] = lambda key, **kw: "/static/" + kw["filename"] if key == "static" else "/" + key
    base = {k: {} for k in ("accident", "partner", "change_request", "workplace", "instruction", "full_process",
                              "follow_sop", "record", "custom_data", "request_data", "request_dict", "data",
                              "base_fields", "dynamic_data", "existing_data")}
    with portal.test_request_context("/"):
        return render_template(name + ".html", is_popup=popup, sections=[], section_columns={},
                               dynamic_columns=[], menu=[], submission_id="demo", **base,
                               attachments=[dict(id=31, file_name="existing.pdf", file_size=1048576)]
                               if name == "partner-detail" else [])


@pytest.mark.parametrize("name", PAGES)
@pytest.mark.parametrize("popup", (True, False))
def test_form_assets_loaded_once(name, popup):
    html = render_form(name, popup)
    assert html.count("function handleFileUpload(") == 1
    assert html.count("function isNumberKey(") == int(name.startswith(("follow-sop-", "subcontract-")))
    form = name != "change-request-register"
    scoring = not name.startswith(("change-request-", "accident-", "partner-"))
    for asset, needed in {
        "js/board-form.js": form, "js/board-detail.js": form, "css/board-form.css": form,
        "js/scoring-system.js": scoring, "css/scoring-system.css": scoring,
        "js/scoring-external.js": name.startswith("full-process-"),
        "js/ckeditor-simple.js": popup or not name.startswith("safe-workplace-"),
    }.items():
        assert html.count("/static/" + asset) == int(needed), asset


def test_accident_and_sync_handlers_still_active():
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8-sig"))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert "_legacy_update_accident" not in funcs and "sync_all_master_data" not in funcs
    assert "_accident_controller.update(request)" in ast.unparse(funcs["update_accident"])
    assert "maybe_daily_sync_master" in ast.unparse(funcs["_run_background_master_sync_loop"])


def test_master_daily_gate_rechecks_after_restart_failure_or_kst_rollover(monkeypatch):
    from datetime import datetime, timedelta
    from unittest.mock import Mock
    from db import master_sync

    now = datetime(2026, 12, 31, 23, 50)
    monkeypatch.setattr(master_sync, "get_korean_time", lambda: now)
    success = {"success": True, "updated": [], "failed": []}
    failed = {"success": False, "failed": ["employees"]}
    busy = {"success": False, "busy": True, "failed": []}
    sync = Mock(side_effect=[success, success, failed, busy, TimeoutError(), success, success])
    gate = master_sync.DailyMasterSync()
    gate.run(sync)
    for _ in range(126):
        gate.run(sync)
    sync.assert_called_once_with(force=False)
    gate = master_sync.DailyMasterSync()
    gate.run(sync)
    assert sync.call_count == 2
    assert gate.run(sync, force=True) == failed
    sync.assert_called_with(force=True)
    assert gate.run(sync) == busy
    with pytest.raises(TimeoutError):
        gate.run(sync)
    gate.run(sync)
    gate.run(sync)
    assert sync.call_count == 6
    now += timedelta(minutes=10)
    gate.run(sync)
    assert sync.call_count == 7


def test_simultaneous_startup_and_scheduler_share_one_master_check():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import Mock
    from db.master_sync import DailyMasterSync

    gate = DailyMasterSync()
    started, release = Event(), Event()

    def check(force):
        started.set()
        assert release.wait(5)
        return {"success": True, "updated": ["employees"], "failed": []}

    sync = Mock(side_effect=check)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(gate.run, sync)
        assert started.wait(3)
        second = workers.submit(gate.run, sync)
        try:
            assert gate.run(sync, force=True)["busy"]
        finally:
            release.set()
        assert first.result()["updated"] == ["employees"]
        assert second.result()["updated"] == []
    sync.assert_called_once_with(force=False)


def test_portal_log_with_existing_console_and_rotation(monkeypatch, tmp_path):
    import configparser
    import logging
    from datetime import datetime
    from logging.handlers import RotatingFileHandler
    from timezone_config import KST

    source = ROOT / "app.py"
    tree = ast.parse(source.read_text(encoding="utf-8-sig"))
    setup = next(node for node in tree.body if getattr(node, "name", "") == "_configure_portal_logging")
    namespace = dict(globals(), **locals(), __file__=str(tmp_path / "app.py"))
    exec(compile(ast.Module(body=[setup], type_ignores=[]), str(source), "exec"), namespace)
    root = logging.Logger("portal-test")
    console = io.StringIO()
    root.addHandler(logging.StreamHandler(console))
    monkeypatch.setattr(logging, "getLogger", lambda: root)
    monkeypatch.setattr(logging, "info", root.info)
    try:
        namespace["_configure_portal_logging"]()
        namespace["_configure_portal_logging"]()
        assert len(root.handlers) == 2
        handler = root.handlers[-1]
        assert handler.maxBytes == 10 * 1024 * 1024 and handler.backupCount == 5
        root.info("한글 로그")
        handler.maxBytes = 1
        try:
            raise TimeoutError("test failure")
        except TimeoutError:
            root.exception("[MASTER SYNC] Background scheduler error")
        assert "한글 로그" in (tmp_path / "app.log.1").read_text(encoding="utf-8")
        log = (tmp_path / "app.log").read_text(encoding="utf-8")
        assert "KST ERROR [MainThread] test_portal_shared.py:" in log
        assert "TimeoutError: test failure" in log and "[MASTER SYNC]" in console.getvalue()
    finally:
        for handler in root.handlers:
            handler.close()


def test_direct_postgres_failure_logs_caller_and_elapsed_time(monkeypatch, caplog):
    import db_connection
    from unittest.mock import Mock

    monkeypatch.setattr(db_connection, "request_connection", lambda *args: None)
    monkeypatch.setattr(db_connection, "_require_postgres_backend", lambda config: "private-dsn")
    monkeypatch.setattr(db_connection, "PostgresConnection", Mock(side_effect=TimeoutError()))
    monkeypatch.setattr(db_connection, "monotonic", Mock(side_effect=[1, 11]))
    with pytest.raises(TimeoutError):
        db_connection.get_db_connection()
    assert "elapsed=10.00s" in caplog.text and "private-dsn" not in caplog.text
    assert caplog.records[-1].filename == "test_portal_shared.py"


@pytest.mark.parametrize("board,expected", [
    ("follow_sop", (-4, 0)), ("full_process", (-19, -4)), ("safe_workplace", (-19, 0)),
    ("subcontract_approval", (-4, 0)), ("subcontract_report", (-4, 0))
])
@pytest.mark.parametrize("base", [0, 100])
def test_export_score_policies(board, expected, base, monkeypatch):
    from flask import jsonify, send_file
    from typing import Any, Dict
    import logging
    import controllers.board_exports as exports
    import common_mapping
    from timezone_config import get_korean_time

    columns = [
        dict(column_name="A", column_key="a", column_type="scoring",
             scoring_config=json.dumps({"items": [{"id": "item", "label": "alpha", "per_unit_delta": -2}]})),
        dict(column_name="B", column_key="b", column_type="scoring",
             scoring_config={"total_key": "other", "items": [{"id": "x", "per_unit_delta": -5}]}),
        dict(column_name="Explicit", column_key="total", column_type="score_total",
             scoring_config={"base_score": base, "include_keys": ["a", "b"]}),
        dict(column_name="Implicit", column_key="total2", column_type="score_total",
             scoring_config=json.dumps({"base_score":base})),
        dict(column_name="Values", column_key="data", column_type="list"),
        dict(column_name="Person", column_key="name", column_type="popup_person")
    ]
    values = {"a": '{"item":2}', "b": {"x":3}, "data": ["x","y"], "name":{"name":"tester"}}
    row = {"custom_data": json.dumps(values), "id": "ID", "fullprocess_number":"ID", "safeplace_no":"ID"}
    repo = SimpleNamespace(identifier_column="id", identifier_label="Number")
    controller = SimpleNamespace(repository=repo, config=SimpleNamespace(board_type=board))
    monkeypatch.setattr(exports, "select_for_export", lambda *_: (columns, 1, [row]))
    monkeypatch.setattr(common_mapping, "export_mapper", lambda *_: None)
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8-sig"))
    name = "export_" + ("follow_sop" if board.startswith("subcontract") else board) + "_excel"
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    node.decorator_list = []
    env = dict(globals(), **locals(), DB_PATH=None, EXPORT_CONTROLLERS={board:controller},
               enforce_permission=lambda *a, **kw: None, _get_export_row_limit=lambda: 5000)
    exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), env)
    with Flask(__name__).test_request_context("/"):
        with env[name](*([board] if board.startswith("subcontract") else [])) as response:
            response.direct_passthrough = False
            wb = load_workbook(io.BytesIO(response.get_data()))
            assert len(wb.worksheets) == 1
            header, result = wb.active.values
            assert header[3:7] == ("A - alpha", "B - x", "Explicit", "Implicit")
            assert result[0] == "ID"
            assert result[3:] == (2, 3, base + expected[0], base + expected[1], '["x", "y"]', "tester")
            assert wb.active["A1"].font.bold
            wb.close()
