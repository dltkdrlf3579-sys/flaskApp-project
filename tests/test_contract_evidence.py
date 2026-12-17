"""Regression checks for source positions, incomplete coverage and image cache recovery."""

from configparser import ConfigParser
import os
import shutil
import threading
import time
from contextlib import contextmanager
from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.drawing.image import Image as SheetImage
from PIL import Image

from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor, MockDocumentAnalysisClient


def make_pdf(path, pages, *, drawings=None, annotations=()):
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    page_refs = " ".join(f"{4 + n * 2} 0 R" for n in range(len(pages)))
    objects.append(f"<< /Type /Pages /Kids [{page_refs}] /Count {len(pages)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for n, text in enumerate(pages):
        annots = "/Annots [<< /Type /Annot /Subtype /Text /Rect [10 10 35 35] >>]" if n in annotations else ""
        objects.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 400] {annots} "
                        f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + n*2} 0 R >>").encode())
        command = f"BT /F1 16 Tf 20 100 Td ({text}) Tj ET".encode()
        if drawings:
            command += b"\n" + drawings[n]
        objects.append(f"<< /Length {len(command)} >>\nstream\n".encode() + command + b"\nendstream")
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010} 00000 n \n".encode())
    pdf.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    path.write_bytes(pdf)


class ReaderAPI:
    mode = "test"

    def __init__(self):
        self.calls = []
        self.fail_once = False

    def analyze(self, path, name, mime, context):
        self.calls.append(context["location"])
        assert mime == "image/png"
        with Image.open(path) as picture:
            picture.verify()
        if self.fail_once:
            self.fail_once = False
            raise TimeoutError("synthetic")
        return {"result": {"markdown": "readable image text"}}


@pytest.fixture
def reader():
    cfg = ConfigParser()
    cfg.read_dict({"CONTRACT_EVALUATION_AI": {"mock_delay_seconds": "0"},
                   "CONTRACT_TEXT_EXTRACTOR": {"unit_chars": "100"}})
    return HybridDocumentTextExtractor(cfg, ReaderAPI())


def test_last_page_after_199_pages(tmp_path, reader):
    path = tmp_path / "opaque-id"
    make_pdf(path, ["ordinary"] * 199 + ["LAST PAGE EVIDENCE"])
    units = list(reader.iter_units(path, "evidence.PDF"))
    assert len(units) == 200
    assert units[-1]["location"] == "200쪽" and "LAST PAGE" in units[-1]["text"]
    assert len(reader.analysis_client.calls) == 0


def test_long_pdf_keeps_every_page_and_preview_without_sampling(tmp_path, reader):
    from pathlib import Path
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records

    source = tmp_path / "long.pdf"
    pages = [f"ordinary {n}" for n in range(100)]
    pages[72] = "ISO 45001 valid until 2030-01-01"
    make_pdf(source, pages)
    attachment = dict(id=1, file_path=str(source), file_name=source.name)
    doc = prepare_document(reader, attachment, "test", {}, lambda n: None)
    assert not doc["sampled"] and not doc["warnings"]
    assert not reader.analysis_client.calls
    previews = Path(doc["extracted_text_path"]).parent / "previews"
    assert all((previews / row["preview"]).is_file() for row in evidence_records([doc]))
    assert len([r for r in evidence_records([doc]) if r["kind"] == "text"]) == 100
    assert any(r["location"] == "73쪽" and "ISO 45001" in r["text"] for r in evidence_records([doc]))
    reused = prepare_document(reader, attachment, "test", {}, lambda n: None)
    assert reused["reused"] and not reused["sampled"]


def test_searchable_certificate_keeps_preview_without_an_image_call(tmp_path, reader):
    from pathlib import Path
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
    source = tmp_path / "certificate.pdf"
    make_pdf(source, ["ISO 45001 valid until 2030-01-01"])
    doc = prepare_document(reader, dict(id=1, file_path=str(source), file_name=source.name),
                           "test", {}, lambda n: None)
    record, = evidence_records([doc])
    assert record["text"] == "ISO 45001 valid until 2030-01-01"
    assert not reader.analysis_client.calls
    assert (Path(doc["extracted_text_path"]).parent / "previews" / record["preview"]).is_file()


INLINE_SCAN = b"q 200 0 0 150 20 180 cm BI /W 1 /H 1 /BPC 8 /CS /RGB ID \x10\x30\x80 EI Q"


def test_mixed_native_tables_marks_and_scans_use_only_visual_pages(tmp_path, reader):
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
    path = tmp_path / "신규채용자 교육일지.pdf"
    labels = ["roster", "checkup", "grid", "border", "small square", "tick", "pen",
              "scanned appendix", "", "comment", "signature", "???", "42"]
    make_pdf(path, labels, drawings=[
        b"", b"5 90 m 390 90 l S", b"10 10 200 40 re S", b"10 30 140 1 re f",
        b"10 10 14 14 re S", b"15 16 m 18 14 l 21 20 l S", b"20 30 m 40 60 80 40 10 30 c S",
        INLINE_SCAN, INLINE_SCAN, b"", b"", b"", b"",
    ], annotations=[9])
    attachment = dict(id=12, file_path=str(path), file_name=path.name)
    doc = prepare_document(reader, attachment, "test", {}, lambda n: None)
    rows = list(evidence_records([doc]))
    assert not doc["warnings"] and not doc["sampled"]
    assert [r["text"] for r in rows if r["kind"] == "text"] == [s for s in labels if s]
    assert {r["location"] for r in rows if r["kind"] == "image"} == {f"{i}쪽" for i in range(5, 14)}
    assert len(reader.analysis_client.calls) == 9
    assert prepare_document(reader, attachment, "test", {}, lambda n: None)["reused"]
    assert len(reader.analysis_client.calls) == 9


@pytest.mark.parametrize("text", [
    "경영책임자 결재", "담당자 서 명", "날인 또는 직인", "시험지 채점", "대상 여부 확인서",
    "현장 사진", "안전보건조직도", "☑ 해당", "표시 □", "출석명단 \ufffd", "본문 (cid:98)",
])
def test_sensitive_or_broken_text_preserves_image_route(text):
    from contract_evaluation_ai.evidence_extraction import _needs_image
    assert _needs_image(None, text)


def test_only_unread_image_is_retried_without_resending_text(tmp_path, reader):
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
    path = tmp_path / "mixed.pdf"
    make_pdf(path, ["plan", "roster", "evidence"], drawings=[b"", b"", INLINE_SCAN])
    reader.analysis_client.fail_once = True
    attachment = dict(id=1, file_path=str(path), file_name=path.name)
    first = prepare_document(reader, attachment, "test", {}, lambda n: None)
    assert first["counts"] == {"ok": 3, "partial": 1}
    assert [r["text"] for r in evidence_records([first])] == ["plan", "roster", "evidence"]
    second = prepare_document(reader, attachment, "test", {}, lambda n: None)
    assert second["counts"] == {"ok": 4} and reader.analysis_client.calls == ["3쪽", "3쪽"]


def test_old_sampled_manifest_rebuild_reuses_visual_cache(tmp_path, reader):
    import json
    from pathlib import Path
    from contract_evaluation_ai.assessment_documents import prepare_document
    path = tmp_path / "old.pdf"
    make_pdf(path, ["policy text", "photo"], drawings=[b"", INLINE_SCAN])
    attachment = dict(id=20, file_path=str(path), file_name=path.name)
    doc = prepare_document(reader, attachment, "test", {}, lambda n: None)
    marker = Path(doc["extracted_text_path"]).parent / "complete.json"
    old = json.loads(marker.read_text(encoding="utf-8"))
    old.update(sampled=True, warnings=["sampled"])
    marker.write_text(json.dumps(old), encoding="utf-8")
    rebuilt = prepare_document(reader, attachment, "test", {}, lambda n: None)
    assert not rebuilt["sampled"] and not rebuilt["reused"] and not rebuilt["warnings"]
    assert prepare_document(reader, attachment, "test", {}, lambda n: None)["reused"]
    assert reader.analysis_client.calls == ["2쪽"]


@pytest.mark.parametrize("ext,location", [("pptx", "슬라이드 2"), ("docx", "2쪽")])
def test_office_export_still_checks_scanned_slide_or_page(tmp_path, reader, monkeypatch, ext, location):
    from contract_evaluation_ai import office_evidence
    path = tmp_path / ("input." + ext)
    if ext == "pptx":
        deck = pytest.importorskip("pptx").Presentation()
        for i in range(2):
            deck.slides.add_slide(deck.slide_layouts[6])
        deck.save(path)
    else:
        pytest.importorskip("docx").Document().save(path)

    def export(*args):
        pdf = tmp_path / "converted.pdf"
        make_pdf(pdf, ["native plan", "scan"], drawings=[b"", INLINE_SCAN])
        return pdf

    monkeypatch.setattr(office_evidence, "office_to_pdf", export)
    units = list(reader.iter_units(path, path.name, artifact_dir=tmp_path / "out"))
    assert [u["text"] for u in units if u["kind"] == "text"] == ["native plan", "scan"]
    assert reader.analysis_client.calls == [location]


def test_saved_pdf_stream_recovers_path_open_failure(tmp_path, reader, monkeypatch):
    from pathlib import Path
    import pypdfium2
    from contract_evaluation_ai.assessment_documents import prepare_document

    source = tmp_path / "평가 자료.pdf"
    make_pdf(source, ["accounted page"])
    real_open = pypdfium2.PdfDocument
    streams = []

    def reject_native_path(value, **options):
        if isinstance(value, Path):
            raise pypdfium2.PdfiumError("File access error", err_code=2)
        streams.append(value)
        return real_open(value, **options)

    monkeypatch.setattr(pypdfium2, "PdfDocument", reject_native_path)
    doc = prepare_document(reader, dict(id=12, file_path=str(source), file_name=source.name),
                           "CE-test", {}, lambda n: None)
    assert doc["counts"] == {"ok": 1} and not reader.analysis_client.calls
    assert len(streams) == 2 and all(stream.closed for stream in streams)


def test_saved_pdf_failure_reports_both_reader_results(tmp_path):
    from contract_evaluation_ai.assessment_documents import inspect_saved_attachment, SavedAttachmentUnreadable

    source = tmp_path / "fixture.pdf"
    source.write_bytes(b"test-fixture")
    with pytest.raises(SavedAttachmentUnreadable) as error:
        inspect_saved_attachment(dict(file_name=source.name, file_path=str(source)))
    reason = str(error.value)
    assert reason.count("PDFium 3") == 2
    assert "12바이트" in reason and "PDF 헤더 없음" in reason
    assert "test-fixture" not in reason


def test_vm_pdf_cli_and_worker_render_same_pages(tmp_path, reader):
    import subprocess
    import sys
    from pathlib import Path
    from contract_evaluation_ai import pdf_render
    from contract_evaluation_ai.assessment_documents import prepare_document

    source = tmp_path / "안전보건 방침.pdf"
    make_pdf(source, ["first page", "second page"])
    output = tmp_path / "rendered"
    reader.config["CONTRACT_EVALUATION"] = {"render_output_folder": str(output)}
    attachment = {"id": 21, "file_path": str(source), "file_name": source.name}
    doc = prepare_document(reader, attachment, "CE-test", {}, lambda n: None)
    previews = Path(doc["extracted_text_path"]).parent / "previews"
    assert previews.is_relative_to(output)
    assert not reader.analysis_client.calls
    assert doc["counts"] == {"ok": 2}
    probe = tmp_path / "probe"
    subprocess.run([sys.executable, pdf_render.__file__, str(source), "--output", str(probe)], check=True)
    run, = probe.iterdir()
    for number in (1, 2):
        filename = f"page-{number}.png"
        assert (previews / filename).read_bytes() == (run / filename).read_bytes()


def test_workbook_rows_and_duplicate_image_locations(tmp_path, reader):
    png = tmp_path / "sample.png"
    Image.new("RGB", (9, 11), "red").save(png)
    book = Workbook()
    sh = book.active
    sh.title = "Survey"
    sh["A1"] = "[작성예시]"
    sh["A2"] = "example"
    sh["A3"] = "[작성양식]"
    sh["A4"] = "actual"
    sh["C5"] = "=1+1"
    sh.add_image(SheetImage(png), "D9")
    sh.add_image(SheetImage(png), "D19")
    path = tmp_path / "renamed-id"
    book.save(path)
    reader.analysis_client.fail_once = True
    store = tmp_path / "output"
    units = list(reader.iter_units(path, "sample.xlsx", artifact_dir=store))
    assert any(u["location"] == "Survey!A4:A4" and "작성양식" in u["text"] for u in units)
    assert any(u["location"] == "Survey!A2:A2" and u["reference_only"] for u in units)
    assert all(not u.get("reference_only") for u in units if u["kind"] == "cells" and "actual" in u["text"])
    assert any(u["location"] == "Survey!C5:C5" and u["status"] == "partial" for u in units)
    images = [u for u in units if u["unit_key"].startswith("xl-image-")]
    assert [u["location"] for u in images] == ["Survey!D9", "Survey!D19"]
    assert [u["status"] for u in images] == ["partial", "ok"]
    assert all((store / u["preview"]).is_file() for u in images)
    again = list(reader.iter_units(path, "sample.xlsx", artifact_dir=store))
    assert all(u["status"] == "ok" for u in again if u["kind"] == "image")
    assert sum(call in {"Survey!D9", "Survey!D19"} for call in reader.analysis_client.calls) == 2
    assert not any(u["unit_key"].startswith("xl-print") for u in units)


def test_worker_recognizes_cells_only_workbook_named_pdf(tmp_path, reader, monkeypatch):
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
    from contract_evaluation_ai.evidence_extraction import EvidenceReader

    monkeypatch.setattr(EvidenceReader, "_excel_pages", lambda *a: pytest.fail("unexpected Excel export"))
    path = tmp_path / "evidence.pdf"
    book = Workbook()
    book.active["B3"] = "first evidence"
    book.create_sheet("Second")["A1"] = "second evidence"
    book.save(path)
    doc = prepare_document(reader, dict(id=1, file_name=path.name, file_path=str(path)),
                           "test", {}, lambda n: None)
    records = list(evidence_records([doc]))
    assert not reader.analysis_client.calls and doc["counts"] == {"ok": 2}
    assert any(u["location"] == "Second!A1:A1" for u in records)
    assert any(u["location"] == "Sheet!B3:B3" for u in records)


@pytest.mark.parametrize("prefix", [b"PK\x03\x04", b"unknown storage representation"])
def test_excel_application_gets_original_path_when_zip_reader_cannot_open(tmp_path, reader, monkeypatch, prefix):
    from contract_evaluation_ai import windows_render
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records

    source = tmp_path / "upload.xlsx"
    source.write_bytes(prefix)
    def export(path, work, config):
        assert path == source
        pdf = work / "excel-export.pdf"
        make_pdf(pdf, ["first sheet", "second sheet"])
        return pdf
    monkeypatch.setattr(windows_render, "excel_to_pdf", export)
    doc = prepare_document(reader, dict(id=2, file_name=source.name, file_path=str(source)), "test", {}, lambda n: None)
    assert doc["counts"] == {"ok": 2}
    assert not reader.analysis_client.calls
    assert [r["location"] for r in evidence_records([doc])] == [
        "통합문서 · 인쇄 1쪽", "통합문서 · 인쇄 2쪽"]


@pytest.mark.skipif(os.getenv("EHS_TEST_MS_EXCEL") != "1", reason="requires installed Microsoft Excel")
def test_excel_application_exports_original_workbook_after_zip_error(tmp_path, reader, monkeypatch):
    from zipfile import BadZipFile
    from contract_evaluation_ai import assessment_documents

    book = Workbook()
    book.active["A1"] = "Page from Excel"
    book.create_sheet("Second")["B1"] = "Second printed sheet"
    path = tmp_path / "첨부 원본.xlsx"
    book.save(path)
    def reject_zip(path):
        raise BadZipFile("simulated Python reader failure")
    monkeypatch.setattr(assessment_documents, "ZipFile", reject_zip)
    doc = assessment_documents.prepare_document(
        reader, dict(id=10, file_name=path.name, file_path=str(path)), "test", {}, lambda n: None)
    records = list(assessment_documents.evidence_records([doc]))
    assert not reader.analysis_client.calls
    assert any("Page from Excel" in row["text"] for row in records)
    assert any("Second printed sheet" in row["text"] for row in records)
    assert len([row for row in records if row["kind"] == "text" and row["preview"]]) == 2


@pytest.mark.skipif(os.name != "nt", reason="Windows PDF runtime")
def test_windows_pdf_renderer_exports_png_pages(tmp_path, reader, monkeypatch):
    import json
    from pathlib import Path
    import pypdfium2
    from contract_evaluation_ai.assessment_documents import prepare_document

    source = tmp_path / "한글 문서.pdf"
    make_pdf(source, ["page one", "page two"])
    def denied(*args, **kwargs):
        raise pypdfium2.PdfiumError("format error", err_code=3)
    monkeypatch.setattr(pypdfium2, "PdfDocument", denied)
    doc = prepare_document(reader, dict(id=3, file_name=source.name, file_path=str(source)), "test", {}, lambda n: None)
    manifest = Path(doc["extracted_text_path"])
    units = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
    assert [u["location"] for u in units] == ["1쪽", "2쪽"]
    assert sorted(reader.analysis_client.calls) == ["1쪽", "2쪽"]
    for unit in units:
        with Image.open(manifest.parent / "previews" / unit["preview"]) as image:
            assert image.format == "PNG" and image.convert("L").getextrema()[0] < 200


@pytest.mark.parametrize("ext", ["jpg", "jpeg", "png"])
def test_standalone_mock_image_does_not_invent_evidence(tmp_path, reader, ext):
    reader.analysis_client = MockDocumentAnalysisClient(reader.config)
    path = tmp_path / f"photo.{ext}"
    Image.new("RGB", (12, 14)).save(path)
    unit, = reader.iter_units(path, path.name, artifact_dir=tmp_path / "out")
    assert unit["text"] == "" and unit["status"] == "partial"
    assert unit["preview"].endswith(".png")


def test_no_silent_office_success_on_missing_renderer(tmp_path, reader):
    reader.config.set("CONTRACT_TEXT_EXTRACTOR", "office_converter_path", str(tmp_path / "missing"))
    word = tmp_path / "document.docx"
    with ZipFile(word, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="urn:test"><w:body><w:p><w:r>'
                   '<w:t>WORD BODY</w:t></w:r></w:p></w:body></w:document>')
    units = list(reader.iter_units(word, word.name))
    assert any(u["kind"] == "render" and u["status"] == "partial" for u in units)
    assert any("WORD BODY" in u["text"] and "쪽 미확정" in u["location"] for u in units)

    from pptx import Presentation
    from pptx.util import Inches
    pptx = tmp_path / "slides.pptx"
    pres = Presentation()
    slide = pres.slides.add_slide(pres.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(2)).text = "SLIDE ONE"
    pres.save(pptx)
    units = list(reader.iter_units(pptx, pptx.name))
    assert any(u["kind"] == "render" and u["status"] == "partial" for u in units)
    assert any("SLIDE ONE" in u["text"] and "슬라이드 1" in u["location"] for u in units)


def test_reject_archive_and_corrupt_documents(tmp_path, reader):
    source = tmp_path / "bad"
    source.write_bytes(b"not a document")
    with pytest.raises(ValueError):
        list(reader.iter_units(source, "bad.zip"))
    with pytest.raises(Exception):
        list(reader.iter_units(source, "bad.pdf"))


def test_image_pool_and_total_budget_across_two_documents(tmp_path, reader):
    reader.config.set("CONTRACT_TEXT_EXTRACTOR", "image_parallelism", "2")
    reader.config.set("CONTRACT_TEXT_EXTRACTOR", "max_api_calls_per_run", "3")
    gate = threading.Barrier(2, timeout=3)
    active = peak = entered = 0
    lock = threading.Lock()
    api = reader.analysis_client
    analyze = api.analyze

    def slow_read(*args):
        nonlocal active, peak, entered
        with lock:
            active += 1
            entered += 1
            synchronize = entered <= 2
            peak = max(peak, active)
        try:
            if synchronize:
                gate.wait()
            time.sleep(.01)
            return analyze(*args)
        finally:
            with lock:
                active -= 1
    api.analyze = slow_read
    wb = Workbook()
    for n, color in enumerate(("red", "green", "blue", "white")):
        img = tmp_path / f"{color}.png"
        Image.new("RGB", (10, 11), color).save(img)
        wb.active.add_image(SheetImage(img), f"A{n+1}")
    path = tmp_path / "four.xlsx"
    wb.save(path)
    first = list(reader.iter_units(path, path.name))
    second = list(reader.iter_units(img, img.name))
    assert peak == 2
    assert reader.run_image_calls == 3 == len(api.calls)
    assert len([u for u in first if u["kind"] == "image" and u["status"] == "ok"]) == 3
    assert "예산" in second[0]["warning"]


def test_direct_excel_skips_print_and_keeps_cells_and_located_pictures(tmp_path, reader, monkeypatch):
    from contract_evaluation_ai import office_evidence, windows_render
    from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records

    def unavailable(*args):
        pytest.fail("unexpected LibreOffice call")
    def export_failed(*args):
        pytest.fail("unexpected Excel call")
    monkeypatch.setattr(office_evidence, "office_to_pdf", unavailable)
    monkeypatch.setattr(windows_render, "excel_to_pdf", export_failed)
    image = tmp_path / "evidence.png"
    Image.new("RGB", (8, 8), "red").save(image)
    path = tmp_path / "survey.xlsx"
    book = Workbook()
    book.active["B2"] = "cell evidence"
    book.active.add_image(SheetImage(image), "D5")
    book.save(path)
    doc = prepare_document(reader, dict(id=1, file_name=path.name, file_path=str(path)), "test", {}, lambda n: None)
    rows = list(evidence_records([doc]))
    assert any("cell evidence" in r["text"] for r in rows)
    assert any(r["location"] == "Sheet!D5" and "readable image" in r["text"] for r in rows)
    assert doc["counts"] == {"ok": 2} and not doc["warnings"]


@pytest.mark.parametrize("reason, expected", [
    ("우하단 직인 글자와 상단 연번 흐림", "ok"),
    ("인증조직 상호 일부 흐림", "ok"),
    ("업체명과 만료일 모두 흐림", "partial"),
    ("직인과 만료일이 겹쳐 날짜 판독 불가", "partial"),
])
def test_certificate_ignores_only_incidental_print(tmp_path, monkeypatch, reason, expected):
    from contract_evaluation_ai.clients import InternalContractLlmClient

    client = InternalContractLlmClient.__new__(InternalContractLlmClient)
    text = "A ISO 45001 유효기간 2025-05-05 ~ 2028-05-04"
    monkeypatch.setattr(client, "_invoke_json", lambda *a: dict(text=text, unreadable=True, unreadable_reason=reason))
    png = tmp_path / "test.png"
    Image.new("RGB", (10, 10)).save(png)
    result = client.analyze(png, png.name, "image/png", {})
    assert result["status"] == expected and result["markdown"] == text


@pytest.mark.parametrize("unreadable,status,reason", [(False, "ok", ""), (True, "partial", ""),
                                                     (True, "partial", "하단 날짜 흐림")])
def test_use_grading_model_to_read_one_image(tmp_path, monkeypatch, unreadable, status, reason):
    import base64
    import json
    from contextlib import nullcontext
    from types import SimpleNamespace
    from contract_evaluation_ai.clients import create_text_extractor

    cfg = ConfigParser()
    cfg["CONTRACT_LLM"] = dict(mode="internal", base_url="http://localhost/v1", model_name="vision",
                               x_dep_ticket="ticket", user_id="tester", user_type="test",
                               send_system_name="ehs", openai_proxy="")
    extractor = create_text_extractor(cfg)
    extractor.analysis_client.capacity = SimpleNamespace(acquire=nullcontext)
    png = tmp_path / "page.png"
    Image.new("RGB", (16, 16)).save(png)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        assert kwargs["headers"]["x-dep-ticket"] == "ticket"
        request = kwargs["json"]
        assert request["model"] == "vision"
        text, image = request["messages"][1]["content"]
        assert text["type"] == "text" and image["type"] == "image_url"
        prefix, data = image["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        assert base64.b64decode(data, validate=True).startswith(bytes.fromhex("89504e470d0a1a0a"))
        return SimpleNamespace(status_code=200, json=lambda: {"choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps({"text": "original evidence", "unreadable": unreadable,
                                               "unreadable_reason": reason})}}]})

    monkeypatch.setattr("requests.post", post)
    unit, = extractor.iter_units(png, png.name)
    assert unit["text"] == "original evidence" and unit["status"] == status
    if unreadable:
        assert (reason or "세부 위치") in unit["warning"]
    assert calls == ["http://localhost/v1/chat/completions"]


def test_failed_http_attempt_consumes_persisted_budget(tmp_path, reader, monkeypatch):
    from contract_evaluation_ai.api_capacity import SharedApiCapacity
    from contract_evaluation_ai.clients import InternalContractLlmClient
    from requests import Response

    class Capacity:
        @contextmanager
        def acquire(self, before_request=None):
            if before_request:
                before_request()
            yield

    class Unavailable:
        calls = 0

        def post(self, *args, **kwargs):
            self.calls += 1
            response = Response()
            response.status_code = 503
            response._content = b"unavailable"
            return response

    monkeypatch.setattr(SharedApiCapacity, "from_config", lambda *args: Capacity())
    cfg = reader.config
    cfg["CONTRACT_TEXT_EXTRACTOR"]["max_api_calls_per_run"] = "1"
    cfg["CONTRACT_LLM"] = dict(base_url="http://test.invalid", model_name="test", x_dep_ticket="mock",
                               send_system_name="test", user_id="test", user_type="test")
    session = Unavailable()
    monkeypatch.setattr("requests.post", session.post)
    reader.analysis_client = InternalContractLlmClient(cfg)
    reader.analysis_client.retry_wait_seconds = 0
    limits = []
    def reserve(limit):
        limits.append(limit)
        return True
    reader.reserve_run_call = reserve
    path = tmp_path / "photo.png"
    Image.new("RGB", (8, 8)).save(path)
    u, = reader.iter_units(path, path.name)
    assert session.calls == 1 and limits == [1]
    assert u["status"] == "partial" and "예산" in u["warning"]


def test_headless_office_renders_real_pages_and_slides(tmp_path, reader):
    binary = os.environ.get("EHS_TEST_SOFFICE") or shutil.which("soffice")
    if not binary:
        pytest.skip("point EHS_TEST_SOFFICE to a headless LibreOffice executable")
    docx = pytest.importorskip("docx")
    from pptx import Presentation
    from pptx.util import Inches

    reader.config.set("CONTRACT_TEXT_EXTRACTOR", "office_converter_path", binary)
    png = tmp_path / "stamp.png"
    Image.new("RGB", (20, 20), "blue").save(png)
    word = tmp_path / "word-input"
    document = docx.Document()
    document.add_paragraph("Page One")
    document.add_page_break()
    document.add_paragraph("Word Terminal Evidence")
    document.add_picture(str(png))
    document.save(word)
    ppt = tmp_path / "ppt-input"
    presentation = Presentation()
    for label in ("Slide One", "Slide Terminal Evidence"):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(2)).text = label
    slide.shapes.add_picture(str(png), Inches(1), Inches(4))
    presentation.save(ppt)
    for file, name, label, location in ((word, "첨부01.docx", "Word Terminal Evidence", "2쪽"),
                                         (ppt, "첨부02.pptx", "Slide Terminal Evidence", "슬라이드 2")):
        out = tmp_path / (file.name + "-out")
        units = list(reader.iter_units(file, name, artifact_dir=out))
        assert all(u["status"] == "ok" for u in units), units
        found, = [u for u in units if label in u["text"]]
        assert found["location"] == location and (out / found["preview"]).is_file()
        assert any(u["kind"] == "image" and u["location"] == location for u in units)
