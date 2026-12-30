"""Contract EHS regression tests. Set EHS_TEST_POSTGRES=1 for the isolated DB scenario."""
from io import BytesIO
import hashlib
import os
from uuid import uuid4

import pytest
from flask import Flask
from openpyxl import Workbook

import contract_evaluation as board
from contract_evaluation_ai import worker
from contract_evaluation_ai.assessment_documents import inspect_saved_attachment
from contract_evaluation_ai.pdf_render import PdfReaderUnavailable
from contract_evaluation_ai.evidence import _assess_links, _pack, _validated_facts, evaluate_item
from contract_evaluation_ai.settings import PROJECT_ROOT
from db_connection import get_db_connection


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute")
def test_cleanup_windows_read_only_and_changed_file(tmp_path):
    import stat
    from contract_evaluation_ai.pending_uploads import _remove_attachment
    root = tmp_path.resolve()
    original = root / (uuid4().hex + "_sample.pdf")
    folder = root / "extracted" / ("a" * 64)
    folder.mkdir(parents=True)
    preview = folder / "preview.png"
    preview.write_bytes(b"image")
    preview.chmod(stat.S_IREAD)
    original.write_bytes(b"changed")
    row = dict(id=1, file_path=str(original), file_sha256=hashlib.sha256(b"original").hexdigest(),
               extracted_text_path=str(folder / "test.jsonl"), shared=False)
    errors = []
    _remove_attachment([row], "E", {}, {root}, errors)
    assert errors and original.exists() and not folder.exists()
    original.write_bytes(b"original")
    original.chmod(stat.S_IREAD)
    errors.clear()
    _remove_attachment([row], "E", {}, {root}, errors)
    assert not errors and not original.exists()


def test_cancellation_stops_new_pages_across_threads():
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Event
    from contract_evaluation_ai.run_store import run_claim, check_cancelled, RunOwnershipLost
    event = Event()
    with run_claim(1, "worker", event), ThreadPoolExecutor(1) as pool:
        ctx = copy_context()
        pool.submit(ctx.run, check_cancelled).result()
        event.set()
        with pytest.raises(RunOwnershipLost):
            pool.submit(ctx.run, check_cancelled).result()
    check_cancelled()


@pytest.mark.parametrize("large", [False, True], ids=["memory", "disk"])
def test_pdf_upload_with_legacy_spooled_stream(large, tmp_path):
    import tempfile
    from PIL import Image
    from werkzeug.datastructures import FileStorage

    class SpooledTemporaryFile(tempfile.SpooledTemporaryFile):
        # Older Python versions did not expose readinto on this wrapper.
        readinto = None

    image = Image.effect_noise((1500, 1500), 64) if large else Image.new("L", (10, 10))
    pdf = BytesIO()
    image.save(pdf, format="PDF")
    content = pdf.getvalue()
    threshold = 512 * 1024
    assert (len(content) > threshold) == large
    with SpooledTemporaryFile(max_size=threshold, mode="w+b") as stream:
        stream.write(content)
        stream.seek(0)
        upload = FileStorage(stream, filename="evidence.pdf")
        files, errors = board._validate_contract_evaluation_files([upload], {
            "allowed_extensions": ["pdf"], "max_upload_size_mb": 10})
        assert not errors
        info = board._store_upload(files[0], {"upload_root": tmp_path}, "objects", [])
    digest, size, kind = inspect_saved_attachment(info)
    assert kind == "pdf"
    assert digest == hashlib.sha256(content).hexdigest()
    assert size == len(content)


def test_pdf_upload_reports_missing_reader_and_schema(tmp_path, monkeypatch, caplog):
    import sys
    from unittest.mock import Mock
    from PIL import Image

    app = Flask(__name__)
    app.secret_key = "local-test"
    app.register_blueprint(board.contract_evaluation_bp)
    client = app.test_client()
    monkeypatch.setattr(board, "enforce_permission", lambda *a, **kw: None)
    monkeypatch.setattr(board, "_load_upload_settings", lambda: {
        "allowed_extensions": ["pdf"], "max_upload_size_mb": 1, "upload_root": tmp_path})
    pdf = BytesIO()
    Image.new("RGB", (10, 10), "white").save(pdf, format="PDF")

    def upload(data):
        return client.post("/api/contract-evaluations/uploads", data={"file": (BytesIO(data), "evidence.pdf")})

    path = tmp_path / "saved.pdf"
    path.write_bytes(pdf.getvalue())
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "pypdfium2", None)
        with pytest.raises(PdfReaderUnavailable):
            inspect_saved_attachment(dict(file_path=str(path), file_name="evidence.pdf"))
    assert upload(b"").status_code == 400
    connection = Mock()
    error = RuntimeError("private DB error")
    error.sqlstate = "42P01"
    connection.execute.side_effect = error
    monkeypatch.setattr(board, "get_db_connection", lambda: connection)
    response = upload(pdf.getvalue())
    assert response.status_code == 500 and "012" in response.json["message"]
    assert "private DB error" not in response.get_data(as_text=True)
    assert response.json["reference"] in caplog.text
    connection.close.assert_called_once()


def test_citations_must_belong_to_input_and_contain_quote():
    row = {"file_id": "1", "file_name": "sample.xlsx", "location": "시트!A2",
           "unit_key": "r2", "kind": "cells", "text": "혼합기 끼임 방호덮개 설치 예정"}
    fact = {"source": "0", "quote": "방호덮개 설치 예정", "role": "measure", "work": "혼합기"}
    assert list(_validated_facts({"facts": [fact]}, [row]))[0]["location"] == "시트!A2"
    for changes in ({"source": "1"}, {"quote": "설치 완료"}, {"work": "다른 작업"}):
        with pytest.raises(ValueError):
            list(_validated_facts({"facts": [dict(fact, **changes)]}, [row]))


def test_bounded_units_keep_tail_and_work_scope():
    original = "가나다" * 3000 + "마지막 근거"
    batches = list(_pack([{"text": original}], 512))
    assert len(batches) > 1
    assert "".join(r["text"] for batch in batches for r in batch) == original
    facts = [dict(role=k, work="설비A", risk="끼임", measure="덮개")
             for k in ("representative", "hazard", "measure", "inspection")]
    facts.append(dict(role="photo", work="설비B", risk="끼임", measure="덮개"))
    assert "완료사진 확인 필요" in _assess_links(facts)[0]


def test_internal_evidence_comparison_keeps_examples_and_other_work_separate():
    import json

    class FixtureClient:
        mode = "internal"

        def read_facts(self, instruction, payload):
            facts = []
            for row in json.loads(payload):
                role, work, risk, measure = row["text"].split(" / ")
                facts.append(dict(source=row["source"], role=role, work=work, risk=risk,
                                  measure=measure, quote=row["text"]))
            return {"facts": facts}

    rows = []
    for i, (role, work, ref) in enumerate([
        ("representative", "A설비", False), ("hazard", "A설비", False),
        ("measure", "A설비", False), ("inspection", "A설비", False),
        ("photo", "B설비", False), ("photo", "A설비", True),
    ]):
        rows.append(dict(file_id=str(i), file_name=f"첨부{i}", unit_key=f"unit-{i}",
                         location="2쪽", kind="image" if role == "photo" else "cells",
                         preview="preview.png", reference_only=ref,
                         text=" / ".join([role, work, "끼임", "덮개"])))
    item = dict(item_id="EHS-09", item_name="위험성평가", manual_text="대표 작업을 대조한다.",
                evidence_only=True, max_score=None)
    result = evaluate_item(item, rows, FixtureClient(), {"classification_prompt": "근거를 추출한다."}, 4096, False)
    assert result["score"] is None and result["status"] == "review_required"
    assert any("완료사진 확인 필요" in note for note in result["missing_requirements"])
    assert result["evidence"][-1]["role"] == "reference"


def _workbook(marker):
    book = Workbook()
    sheet = book.active
    sheet.title = "점검기록"
    sheet.append(["작업명", "위험요인", "감소대책"])
    sheet.append(["혼합기", "끼임 위험", marker])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


@pytest.mark.skipif(os.environ.get("EHS_TEST_POSTGRES") != "1", reason="explicit local PostgreSQL test")
def test_upload_run_replace_cleanup_and_reregister(tmp_path, monkeypatch):
    schema = "ehs_test_" + uuid4().hex
    control = get_db_connection()
    control.execute(f'CREATE SCHEMA "{schema}"')
    control.commit()
    try:
        monkeypatch.setenv("PGOPTIONS", "-c search_path=" + schema)
        with get_db_connection() as database:
            assert database.execute("SELECT current_schema() AS s").fetchone()["s"] == schema
            for prefix in ("004", "006", "007", "012", "013", "014", "015", "017"):
                script, = (PROJECT_ROOT / "migrations").glob(prefix + "_*.sql")
                database.execute(script.read_text(encoding="utf-8"))
            database.execute("CREATE TABLE partners_cache (business_number TEXT PRIMARY KEY, company_name TEXT, is_deleted INTEGER)")
            database.execute("""INSERT INTO partners_cache VALUES
                ('012-34-56789','동명업체',0),('222-22-22222','동명업체',0),('999-99-99999','삭제업체',1)""")
        app = Flask(__name__, template_folder=str(PROJECT_ROOT / "templates"))
        app.jinja_env.filters["date_only"] = lambda d: str(d)[:10] if d else ""
        app.config.update(TESTING=True, SECRET_KEY="local-test-only")
        app.register_blueprint(board.contract_evaluation_bp)
        rendered_pages = []

        @app.context_processor
        def count_navigation_builds():
            rendered_pages.append(True)
            return {}

        client = app.test_client()
        monkeypatch.setattr(board, "enforce_permission", lambda *a, **k: None)
        monkeypatch.setattr(board, "get_user_permission_level", lambda *a: 3)
        vm_folder = tmp_path / "vm-documents"
        from configparser import ConfigParser
        folder_config = ConfigParser()
        folder_config["CONTRACT_EVALUATION"] = {"vm_upload_folder": str(vm_folder)}
        with monkeypatch.context() as patch:
            patch.setattr(board, "load_contract_ai_config", lambda: folder_config)
            upload_settings = dict(board._load_upload_settings(), upload_root=tmp_path / "common")
        assert upload_settings["vm_folder"] == vm_folder
        monkeypatch.setattr(board, "_load_upload_settings", lambda: upload_settings)
        monkeypatch.setattr(worker, "storage_settings", lambda config: upload_settings)
        monkeypatch.setattr(worker, "start_contract_evaluation_worker", lambda: False)
        config = worker.load_contract_ai_config()
        for section in ("CONTRACT_TEXT_EXTRACTOR", "CONTRACT_LLM"):
            config.set(section, "mode", "mock")
        config.set("CONTRACT_EVALUATION_AI", "enabled", "true")
        config.set("CONTRACT_LLM", "parallelism", "8")
        monkeypatch.setattr(worker, "load_contract_ai_config", lambda: config)
        from contract_evaluation_ai import pipeline
        monkeypatch.setattr(pipeline, "load_contract_ai_config", lambda: config)
        with client.session_transaction() as session:
            session["user_id"] = "ehs_test"
        base = "/api/contract-evaluations"

        def stage(name, data):
            return client.post(base + "/uploads", data={"file": (BytesIO(data), name)})

        def run(payload, status):
            response = client.post(endpoint + "/ai-jobs", json=payload)
            assert response.status_code == status, response.get_data(as_text=True)
            return response.json["job"]["id"]

        def state(run_id):
            return client.get(endpoint + f"/ai-status?job_id={run_id}").get_json()

        originals = [_workbook(f"설치 예정 {i:02d}") for i in range(30)]
        from concurrent.futures import ThreadPoolExecutor

        def stage_original(i):
            with app.test_client() as uploader:
                with uploader.session_transaction() as session:
                    session["user_id"] = "ehs_test"
                data = originals[i] if i else b"protected upload"
                return uploader.post(base + "/uploads", data={"file": (BytesIO(data), f"첨부{i:02d}.xlsx")})

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=5) as pool:
            patch.setattr(board, "cleanup_pending_uploads", lambda *a, **kw: pytest.fail("unexpected cleanup"))
            uploads = list(pool.map(stage_original, range(len(originals))))
        assert all(r.status_code == 201 for r in uploads)
        assert len({r.json["upload_id"] for r in uploads}) == len(originals)
        assert len(list(vm_folder.glob("*.xlsx"))) == len(uploads)
        assert not (tmp_path / "common").exists()
        assert stage("묶음.zip", originals[0]).status_code == 400
        create = {"title": "모의 평가", "upload_ids": [r.json["upload_id"] for r in uploads],
                  "request_key": str(uuid4())}
        assert client.post(base, data=dict(create, title=" ")).status_code == 400
        assert client.post(base, data=dict(create, upload_ids=[])).status_code == 400
        assert client.post(base, data=dict(create, business_number="999-99-99999")).status_code == 400
        create.update(business_number="012-34-56789", company_name="잘못 입력된 이름")
        with get_db_connection() as database:
            saved = database.execute("SELECT file_path FROM contract_evaluation_pending_uploads WHERE id=%s",
                                     (uploads[0].json["upload_id"],)).fetchone()
        config.set("CONTRACT_EVALUATION_AI", "worker_enabled", "false")
        assert client.post(base, data=create).status_code == 503
        with get_db_connection() as database:
            for table in ("contract_evaluations", "contract_evaluation_jobs", "attachments"):
                assert database.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 0
            assert database.execute("SELECT COUNT(*) AS n FROM contract_evaluation_pending_uploads").fetchone()["n"] == 30
        config.set("CONTRACT_EVALUATION_AI", "worker_enabled", "true")
        post = client.post(base, data=create)
        assert post.status_code == 201, post.get_data(as_text=True)
        # The post exists even before the VM can read the protected document.
        (PROJECT_ROOT / saved["file_path"]).write_bytes(originals[0])
        evaluation = post.json["evaluation_id"]
        endpoint = base + "/" + evaluation
        first = post.json["job_id"]
        assert first and post.json["redirect_url"].endswith("/" + evaluation)
        replay = client.post(base, data=create)
        assert replay.status_code == 200 and replay.json == post.json
        launch = {"expected_revision": 1, "request_key": str(uuid4())}
        assert run(launch, 200) == first
        before = state(first)
        fixed_na = {"EHS-12", "EHS-22", "EHS-24", "EHS-25"}
        fixed_rows = [r for r in before["item_results"] if r["status"] == "not_applicable"]
        assert {r["item_id"] for r in fixed_rows} == fixed_na
        assert all(r["score"] is None and not r["evidence"] for r in fixed_rows)
        assert sum(r["status"] == "grading" for r in before["item_results"]) == 21
        assert before["job"]["company_name"] == "동명업체"
        assert before["job"]["business_number"] == "012-34-56789"
        old_ids = [r["id"] for r in before["inputs"]][-2:]
        with get_db_connection() as database:
            old_files = [PROJECT_ROOT / r["file_path"] for r in database.execute(
                "SELECT file_path FROM attachments WHERE id IN (%s,%s)", tuple(old_ids)).fetchall()]
        assert len(old_files) == 2
        replacements = [stage(f"보완{i}.xlsx", _workbook(f"설치 완료 {i}")) for i in range(2)]
        edit = {"title": "보완", "edit_revision": 1, "business_number": "222-22-22222", "remove_attachment_ids": old_ids,
                "upload_ids": [r.json["upload_id"] for r in replacements]}
        assert client.post(endpoint + "/edit", data=dict(edit, regrade="1")).status_code == 409
        assert all(p.is_file() for p in old_files)
        assert client.post(endpoint + "/edit", data=edit).status_code == 200
        assert all(p.is_file() for p in old_files)  # queued job still needs its snapshot
        assert client.get(endpoint + f"/attachments/{old_ids[-1]}/download?job_id={first}").status_code == 404
        assert client.post(endpoint + "/edit", data=edit).status_code == 409
        from pathlib import Path
        real_unlink = Path.unlink
        def locked(file, **kw):
            if file == path:
                raise PermissionError()
            return real_unlink(file, **kw)
        path = old_files[0]
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            worker._execute_claim(worker._claim_next_job())
        assert path.exists() and not old_files[1].exists()
        worker.cleanup_removed_attachments(upload_settings)
        one = state(first)
        assert all(not p.exists() for p in old_files)
        assert len(list(vm_folder.glob("*.xlsx"))) == 30
        assert client.post(base, data=create).json["job_id"] == first
        assert one["job"]["status"] == "review_required", one["job"]
        first_risk = next(row for row in one["item_results"] if row["item_id"] == "EHS-09")
        assert first_risk["score"] is None
        first_evidence = first_risk["evidence"]
        assert any("설치 예정 29" in e["evidence_summary"] for e in first_evidence)
        assert not any("설치 완료" in e["evidence_summary"] for e in first_evidence)
        assert run(launch, 200) == first
        assert all(a["assessment_status"] == "미평가" for a in one["attachments"])
        updated = {"title": "보완 완료", "edit_revision": 2, "request_key": str(uuid4()), "regrade": "1"}
        saved = client.post(endpoint + "/edit", data=updated)
        assert saved.status_code == 200
        second = saved.json["job_id"]
        assert second != first and client.post(endpoint + "/edit", data=updated).json["job_id"] == second
        assert all(a["assessment_status"] == "평가 대기" for a in state(second)["attachments"])
        poll_url = f"/contract-evaluation/{evaluation}?panel=grading"
        snapshot = client.get(poll_url, headers={"X-Grading-Version": "initial"}).json
        assert snapshot["version"] and snapshot["html"]
        headers = {"X-Grading-Version": snapshot["version"]}
        with monkeypatch.context() as patches:
            def no_reload(*args):
                raise AssertionError("An unchanged panel loaded full evidence")
            patches.setattr(board, "_load_contract_evaluation_detail", no_reload)
            pulse = client.get(poll_url, headers=headers).json
            assert pulse["activity"] and "html" not in pulse and "files" not in pulse
        with get_db_connection() as database:
            database.execute("UPDATE attachments SET description=description WHERE id=%s",
                             (state(second)["attachments"][0]["id"],))
        assert client.get(poll_url, headers=headers).json["version"] != snapshot["version"]
        worker._execute_claim(worker._claim_next_job())
        assert "html" in client.get(poll_url, headers=headers).json
        two = state(second)
        assert two["job"]["business_number"] == "222-22-22222"
        assert one["job"]["business_number"] == "012-34-56789"
        from openpyxl import load_workbook
        for query, count in (("2222222222", 2), ("0123456789", 1)):
            exported = client.get(base + "/export", query_string={"partner": query})
            assert exported.status_code == 200
            wb = load_workbook(BytesIO(exported.data), read_only=True)
            assert wb.active.max_row == count
            wb.close()
        assert two["job"]["status"] == "review_required", two["job"]
        assert sum(d["classification_result"]["reused"] for d in two["documents"]) == 28
        assert {a["id"] for a in two["inputs"]}.isdisjoint(old_ids)
        assert len(two["inputs"]) == 30
        cited = next(row["evidence"] for row in two["item_results"] if row["item_id"] == "EHS-09")
        assert any("설치 완료 1" in e["evidence_summary"] for e in cited)
        assert not any("설치 예정 29" in e["evidence_summary"] for e in cited)
        assert client.get(endpoint + f"/attachments/{old_ids[-1]}/download?job_id={first}").status_code == 404
        assert client.get(endpoint + f"/attachments/{old_ids[-1]}/download?job_id={second}").status_code == 404
        html = client.get(f"/contract-evaluation/{evaluation}?job_id={first}&popup=1")
        page = html.get_data(as_text=True)
        assert html.status_code == 200 and "설치 완료 1" in page and "설치 예정 29" not in page
        assert page.count('class="separate-check">별도확인</strong>') == 4
        assert page.count('대시보드 등에서 별도로 확인 필요') == 4
        assert all(f'value="{item_id}" checked' not in page for item_id in fixed_na)
        assert 'id="attempt-select"' not in page and page.count('class="attachments-table ') == 1
        assert rendered_pages
        rendered_pages.clear()
        panel = client.get(f"/contract-evaluation/{evaluation}?panel=grading").json
        assert not rendered_pages  # no rebuilding the entire menu on each poll
        assert all(f["status"] == "평가 완료" for f in panel["files"])
        # Add a test item without duplicating the following active catalogue entries.
        from contract_evaluation_ai.settings import project_path
        manual = project_path(config, "manual_path", "prompts/contract_evaluation/evaluation_manual.md").read_text(encoding="utf-8")
        extra = manual[manual.index("### [EHS-09]"):manual.index("### [EHS-10]")].replace("[EHS-09]", "[TEST-02]", 1)
        manual_path = tmp_path / "two-items.md"
        manual_path.write_text(manual + "\n" + extra, encoding="utf-8")
        config.set("CONTRACT_EVALUATION_AI", "manual_path", str(manual_path))
        monkeypatch.setattr(board, "load_contract_ai_config", lambda: config)
        with get_db_connection() as database:
            removed = database.execute("""SELECT a.file_path, d.extracted_text_path FROM attachments a
                JOIN contract_evaluation_documents d ON d.attachment_id=a.id
                WHERE d.job_id=%s AND a.id=%s""", (second, two["inputs"][-1]["id"])).fetchone()
        removed_file = PROJECT_ROOT / removed["file_path"]
        removed_render = (PROJECT_ROOT / removed["extracted_text_path"]).parent
        assert removed_file.is_file() and removed_render.is_dir()
        assert client.post(endpoint + "/edit", data={"title":"변경", "business_number":"012-34-56789",
                            "edit_revision":3, "remove_attachment_ids":[two["inputs"][-1]["id"]]}).status_code == 200
        assert not removed_file.exists() and not removed_render.exists()
        partial = {"request_key":str(uuid4()), "expected_revision":3, "item_ids":["TEST-02"]}
        for invalid in ([], ["MISSING"], ["TEST-02", "TEST-02"], "TEST-02", ["EHS-25"], ["EHS-09", "EHS-12"]):
            assert client.post(endpoint + "/ai-jobs", json=dict(partial, item_ids=invalid)).status_code == 400
        third = run(partial, 202)
        assert run(partial, 200) == third
        for key in (partial["request_key"], str(uuid4())):
            assert client.post(endpoint + "/ai-jobs", json=dict(partial, request_key=key, item_ids=["EHS-09"])).status_code == 409
        pending_items = {row["item_id"]:row for row in state(third)["item_results"]}
        assert pending_items["TEST-02"]["status"] == "grading"
        assert all(pending_items[k]["status"] == "not_applicable" and pending_items[k]["score"] is None for k in fixed_na)
        assert pending_items["EHS-09"]["evidence"] == cited
        observed = []
        original_evaluate = pipeline.evaluate_item
        def observe(item, *args, **kwargs):
            observed.append(item["item_id"])
            return original_evaluate(item, *args, **kwargs)
        monkeypatch.setattr(pipeline, "evaluate_item", observe)
        worker._execute_claim(worker._claim_next_job())
        assert observed == ["TEST-02"]
        partial_page = client.get(f"/contract-evaluation/{evaluation}?panel=grading").json["html"]
        assert f"/jobs/{second}/attachments/" in partial_page and "이전 자료 기준" in partial_page
        assert state(third)["job"]["retained"]["EHS-09"]["job_id"] == second
        old_reason = "점검기록 미제출. 회사명 표기에 차이가 있으나 점수 판정에는 영향이 없습니다."
        with get_db_connection() as database:
            database.execute("UPDATE contract_evaluation_item_results SET score=14.625,status='scored',reason=%s "
                             "WHERE job_id=%s AND item_id='EHS-09'", (old_reason, third))
        scored_panel = client.get(f"/contract-evaluation/{evaluation}?panel=grading").json["html"]
        assert 'class="sheet-allocation">15</td><td class="sheet-score">14.625</td>' in scored_panel
        assert "점검기록 미제출" in scored_panel and "회사명 표기에" not in scored_panel
        with get_db_connection() as database:
            stored = database.execute("SELECT reason FROM contract_evaluation_item_results "
                                      "WHERE job_id=%s AND item_id='EHS-09'", (third,)).fetchone()
            assert stored["reason"] == old_reason
        monkeypatch.setattr(board, "get_user_permission_level", lambda *a: 0)
        reader = client.get(f"/contract-evaluation/{evaluation}?popup=1").get_data(as_text=True)
        assert 'id="save-button"' not in reader and 'id="add-file-button"' not in reader
        with get_db_connection() as database:
            assert database.execute("SELECT COUNT(*) AS n FROM contract_evaluation_notification_outbox WHERE status='mock'").fetchone()["n"] == 3
        from pptx import Presentation
        from contract_evaluation_ai import assessment_documents
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[0])
        slide.shapes.title.text = "VM reader test"
        pptx = BytesIO()
        presentation.save(pptx)
        failed = stage("판독시험.pptx", pptx.getvalue())
        mixed = client.post(base, data={"title": "혼합 첨부", "business_number": "012-34-56789",
                                        "upload_ids": [failed.json["upload_id"]],
                                        "files": (BytesIO(originals[0]), "정상.xlsx")})
        assert mixed.status_code == 201
        mixed_id = mixed.json["evaluation_id"]
        monkeypatch.setattr(board, "get_user_permission_level", lambda *a: 3)
        assert client.delete(base, json={mixed_id: 1}).status_code == 409
        read_saved_file = assessment_documents._validate_file_contents
        def unavailable_to_reader(path, extension):
            if extension == "pptx":
                raise PermissionError("test service account")
            return read_saved_file(path, extension)
        with monkeypatch.context() as patch:
            patch.setattr(assessment_documents, "_validate_file_contents", unavailable_to_reader)
            worker._execute_claim(worker._claim_next_job())
        panel = client.get(f"/contract-evaluation/{mixed.json['evaluation_id']}?panel=grading").json
        assert {f["status"] for f in panel["files"]} == {"판독 실패", "평가 완료"}
        assert any("PermissionError" in (f["note"] or "") for f in panel["files"])
        original_pptx, = vm_folder.glob("*판독시험.pptx")
        assert original_pptx.read_bytes() == pptx.getvalue()
        read_saved_file(original_pptx, "pptx")

        abandoned = stage("abandoned.pdf", b"unused")
        pending_id = abandoned.json["upload_id"]
        with get_db_connection() as database:
            pending = database.execute("""UPDATE contract_evaluation_pending_uploads SET created_at =
                CURRENT_TIMESTAMP - INTERVAL '49 hours' WHERE id=%s RETURNING file_path""",
                (pending_id,)).fetchone()
        path = PROJECT_ROOT / pending["file_path"]
        with get_db_connection() as database, monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            worker.cleanup_pending_uploads(database)
            assert database.execute("SELECT id FROM contract_evaluation_pending_uploads WHERE id=%s",
                                    (pending_id,)).fetchone()
        with get_db_connection() as database:
            worker.cleanup_pending_uploads(database)
            assert not database.execute("SELECT id FROM contract_evaluation_pending_uploads WHERE id=%s",
                                        (pending_id,)).fetchone()
        assert not path.exists()
        cancelled = stage("cancelled.pdf", b"cancelled")
        assert client.post(base + "/uploads/discard", data={"upload_ids": cancelled.json["upload_id"]}).status_code == 200
        assert not list(vm_folder.glob("*cancelled.pdf"))
        assert len(list(vm_folder.glob("*판독시험.pptx"))) == 1
        detail = client.get(f"/contract-evaluation/{mixed_id}?popup=1")
        assert detail.status_code == 200
        assert 'id="delete-evaluation"' not in detail.get_data(as_text=True)
        with client.session_transaction() as session:
            session["user_id"] = "other"
        assert client.delete(base, json={mixed_id: 1}).status_code == 403
        with client.session_transaction() as session:
            session["user_id"] = "ehs_test"
        assert client.delete(base, json={mixed_id: 2}).status_code == 409
        assert client.delete(base, json={mixed_id: 1, evaluation: 3}).status_code == 409
        assert original_pptx.exists()
        with get_db_connection() as database:
            files = database.execute("SELECT file_path FROM attachments WHERE item_key=%s AND is_deleted=0", (evaluation,)).fetchall()
            assert len(files) == 29
            renders = database.execute("""SELECT extracted_text_path FROM contract_evaluation_documents
                                        WHERE evaluation_id=%s AND extracted_text_path IS NOT NULL""", (evaluation,)).fetchall()
        assert renders and files
        path = original_pptx
        original_bytes = path.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            assert client.delete(base, json={mixed_id: 1}).status_code == 202
        assert original_pptx.exists()
        assert client.get(f"/contract-evaluation/{mixed_id}").status_code == 404
        with get_db_connection() as database:
            cleanup = database.execute("SELECT * FROM contract_evaluation_cleanup WHERE evaluation_id=%s",
                                       (mixed_id,)).fetchone()
            assert cleanup["resolved_at"] is None and "PermissionError" in cleanup["last_error"]
            other = database.execute("SELECT file_path FROM attachments WHERE item_key=%s AND file_name=%s",
                                     (mixed_id, "정상.xlsx")).fetchone()
            assert not (PROJECT_ROOT / other["file_path"]).exists()
        # Simulate restarting the independent worker with an old cleanup_pending post.
        class OneTick:
            done = False
            def is_set(self):
                return self.done
            def wait(self, seconds):
                assert seconds == 60
                self.done = True
        worker._cleanup_loop(stop=OneTick())
        assert not original_pptx.exists()
        with get_db_connection() as database:
            assert database.execute("SELECT resolved_at FROM contract_evaluation_cleanup WHERE evaluation_id=%s",
                                    (mixed_id,)).fetchone()["resolved_at"]
        assert all((PROJECT_ROOT / row["file_path"]).is_file() for row in files)
        # A filesystem that reports success without removing a file must not complete deletion.
        stuck = PROJECT_ROOT / files[0]["file_path"]
        stuck_folder = next(Path(r["extracted_text_path"]).parent for r in renders
                            if Path(r["extracted_text_path"]).parent.exists())
        import shutil
        real_rmtree = shutil.rmtree
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", lambda p, **kw: None if p == stuck else real_unlink(p, **kw))
            patch.setattr(shutil, "rmtree", lambda p: None if p == stuck_folder else real_rmtree(p))
            assert client.delete(base, json={evaluation: 4}).status_code == 202
        assert stuck.is_file() and stuck_folder.is_dir()
        assert all(not (PROJECT_ROOT / row["file_path"]).exists() for row in files[1:])
        with get_db_connection() as database:
            error = database.execute("SELECT last_error FROM contract_evaluation_cleanup WHERE evaluation_id=%s AND attachment_id=0",
                                     (evaluation,)).fetchone()["last_error"]
            assert "판독 폴더 삭제" in error and "원본 삭제" in error
        worker.cleanup_deleted_evaluations(upload_settings)
        assert client.delete(base, json={evaluation: 4}).status_code == 200
        assert all(not (PROJECT_ROOT / row["file_path"]).exists() for row in files)
        assert all(not Path(row["extracted_text_path"]).parent.exists() for row in renders)
        assert client.get(endpoint + f"/attachments/{old_ids[-1]}/download?job_id={first}").status_code == 404
        # Old releases could leave both kinds of files behind after marking a post deleted.
        # Simulate delayed reappearance of a preview and a temporarily locked original.
        stuck_folder.mkdir(parents=True)
        (stuck_folder / "late.png").write_bytes(b"preview")
        original_pptx.write_bytes(original_bytes)
        unowned = original_pptx.parent / (uuid4().hex + "_unrelated.pdf")
        unowned.write_bytes(b"keep")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            assert worker.recheck_deleted_batch(upload_settings, limit=50) == 0
        assert not stuck_folder.exists() and original_pptx.exists()
        with get_db_connection() as database:
            assert database.execute("SELECT status FROM contract_evaluations WHERE evaluation_id=%s",
                                    (mixed_id,)).fetchone()["status"] == "cleanup_pending"
        assert worker.cleanup_deleted_evaluations(upload_settings) == 0
        assert not original_pptx.exists() and unowned.read_bytes() == b"keep"
        recreated = client.post(base, data={"title":"재등록",
                                "files": (BytesIO(originals[0]), "첨부00.xlsx")})
        assert recreated.status_code == 201 and recreated.json["evaluation_id"] not in (evaluation, mixed_id)
        stop_url = base + "?stop_grading=1"
        queued = recreated.json["evaluation_id"]
        assert client.delete(stop_url, json={queued: 1}).status_code == 200
        assert worker._claim_next_job() is None

        # Registration, automatic evaluation and later edits work without a partner.
        unassigned = client.post(base, data={"title":"업체 미선택", "business_number":"  ",
                                 "files": (BytesIO(originals[0]), "증빙.xlsx")})
        assert unassigned.status_code == 201
        unassigned_id = unassigned.json["evaluation_id"]
        edit_url = f"{base}/{unassigned_id}/edit"
        claim = worker._claim_next_job()
        assert claim["id"] == unassigned.json["job_id"]
        worker._execute_claim(claim)
        assert client.post(edit_url, data={"title":"제목 변경", "business_number":"", "edit_revision":1}).status_code == 200
        with get_db_connection() as database:
            row = database.execute("SELECT company_name,business_number,revision,status FROM contract_evaluations "
                                   "WHERE evaluation_id=%s", (unassigned_id,)).fetchone()
            assert row["company_name"] is None and row["business_number"] is None
            assert row["revision"] == 1 and row["status"] == "review_required"  # mock mode
        assert client.post(edit_url, data={"title":"업체 지정", "business_number":"012-34-56789", "edit_revision":2}).status_code == 200
        assert client.post(edit_url, data={"title":"업체 유지", "edit_revision":3}).status_code == 200
        with get_db_connection() as database:
            row = database.execute("SELECT company_name,business_number,revision FROM contract_evaluations "
                                   "WHERE evaluation_id=%s", (unassigned_id,)).fetchone()
            assert row["company_name"] == "동명업체" and row["business_number"] == "012-34-56789"
            assert row["revision"] == 2
        assert client.delete(base, json={unassigned_id: 4}).status_code == 200

        # Real PDF rendering, job snapshot, worker claim and JSONB persistence. Only AI is simulated.
        from PIL import Image
        from test_contract_aggregation import Model
        from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
        import json

        class Gateway(Model):
            fact_batches = 0

            def route_sources(self, instruction, payload):
                return dict(routes=[dict(source=r["source"], items=[13]) for r in json.loads(payload)])

            def read_facts(self, instruction, payload):
                if "평가 업체: " in instruction:
                    return dict(rows=[])
                if "분할교육" in instruction:
                    self.fact_batches += 1
                facts = []
                for r in json.loads(payload):
                    quote = r["text"]
                    tags = [2] if "시험지" in quote else [3] if "교안" in quote else [1]
                    facts.append(dict(source=r["source"], quote=quote, met=tags, observed=[]))
                return dict(facts=facts)

            def score_item(self, *args):
                pytest.fail("No model score in the internal worker")

            def analyze(self, path, name, mime, context):
                with Image.open(path) as image:
                    image.verify()
                position = context["location"]
                page = int(position.removesuffix("쪽"))
                text = {21:"신규교육 시험지 채점 95점",22:"신규교육 현장 맞춤 교안 제작"}.get(
                    page, f"신규교육 교육일지 2026-01-{page:02} 8시간 이수 " + "교육" * 60)
                return dict(markdown=text, status="ok")

        gateway = Gateway()
        pdf = BytesIO()
        pictures = [Image.new("RGB", (120, 80), (i * 10, 30, 60)) for i in range(22)]
        pictures[0].save(pdf, "PDF", save_all=True, append_images=pictures[1:])
        pdf.seek(0)
        with monkeypatch.context() as patch:
            for section in ("CONTRACT_TEXT_EXTRACTOR", "CONTRACT_LLM"):
                patch.setitem(config[section], "mode", "internal")
            patch.setattr(pipeline, "create_text_extractor", lambda cfg: HybridDocumentTextExtractor(cfg, gateway))
            patch.setattr(pipeline, "create_llm_client", lambda cfg: gateway)
            submitted = client.post(base, data={"title": "분할 통합", "business_number": "012-34-56789",
                                               "files": (pdf, "첨부.pdf")})
            assert submitted.status_code == 201
            worker._execute_claim(worker._claim_next_job())
            job = submitted.json["job_id"]
            key = submitted.json["evaluation_id"]
            data = client.get(f"{base}/{key}/ai-status?job_id={job}").json
            training = next(r for r in data["item_results"] if r["item_id"] == "EHS-13")
            assert training["status"] == "scored" and float(training["score"]) == 3, training["reason"]
            assert gateway.fact_batches >= 2 and not gateway.grades and len(training["evidence"]) == 22
            assert {e["location"] for e in training["evidence"]} == {f"{i}쪽" for i in range(1, 23)}
            assert client.delete(stop_url, json={key: 1}).status_code == 200

        # Logging failures (e.g. a missing INSERT grant after migration) must not
        # abort the rest of the transaction after successful filesystem changes.
        from contract_evaluation_ai import pending_uploads
        with get_db_connection() as database:
            database.execute("ALTER TABLE contract_evaluation_cleanup RENAME TO cleanup_offline")
            pending_uploads._record_cleanup(database, queued, ["test"])
            database.execute("ALTER TABLE cleanup_offline RENAME TO contract_evaluation_cleanup")
            with monkeypatch.context() as patch:
                def broken_log(conn, *args):
                    conn.execute("SELECT 1/0")
                patch.setattr(pending_uploads, "_write_cleanup_log", broken_log)
                pending_uploads._record_cleanup(database, queued, ["test"])
            assert database.execute("SELECT 1 AS ok").fetchone()["ok"] == 1

        running = client.post(base, data={"title":"실행 중 삭제", "business_number":"012-34-56789",
                              "files": (BytesIO(originals[0]), "단일.xlsx")}).json
        active_id = running["evaluation_id"]
        from contract_evaluation_ai import run_store
        from contract_evaluation_ai.api_capacity import SharedApiCapacity
        removed = []
        def cancel_before_document_saved(job_id, key):
            assert key == active_id
            _, inputs, snapshot = run_store.load_run_inputs(job_id, key)
            source = PROJECT_ROOT / inputs[0]["file_path"]
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            fingerprint = assessment_documents.artifact_key(
                key, inputs[0]["id"], inputs[0]["file_name"], digest, "xlsx",
                snapshot["runtime"]["CONTRACT_TEXT_EXTRACTOR"])
            folder = source.parent / "extracted" / fingerprint
            folder.mkdir(parents=True)
            (folder / "partial.jsonl").touch()
            assert client.delete(stop_url, json={key: 2}).status_code == 409
            assert client.delete(stop_url, json={key: 1}).status_code == 202
            assert client.get(f"/contract-evaluation/{key}").status_code == 404
            assert source.is_file() and folder.is_dir()
            with pytest.raises(run_store.RunOwnershipLost):
                with SharedApiCapacity("stopped", 1, 1).acquire():
                    pytest.fail("cancelled worker started an API request")
            removed.extend([source, folder])
            run_store.finish_run(job_id, key, "completed")
        monkeypatch.setattr(worker, "run_contract_evaluation_job", cancel_before_document_saved)
        worker._execute_claim(worker._claim_next_job())
        assert removed and not any(p.exists() for p in removed)
        with get_db_connection() as database:
            assert database.execute("SELECT status FROM contract_evaluation_jobs WHERE id=%s",
                                    (running["job_id"],)).fetchone()["status"] == "cancelled"
            assert not database.execute("SELECT 1 FROM contract_evaluation_notification_outbox WHERE job_id=%s",
                                        (running["job_id"],)).fetchone()
    finally:
        control.execute(f'DROP SCHEMA "{schema}" CASCADE')
        control.commit()
        control.close()
