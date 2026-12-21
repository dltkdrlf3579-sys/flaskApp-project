"""Synthetic documents only. No vendor inputs or network calls."""
from configparser import ConfigParser
import os
from zipfile import ZipFile

import pytest
from PIL import Image

from contract_evaluation_ai import office_evidence
from contract_evaluation_ai.applicability import read_declaration, item_scope
from contract_evaluation_ai.assessment_documents import prepare_document, evidence_records
from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
from contract_evaluation_ai.routing import index_document, item_records
from test_contract_applicability import _form, MissingRow
from test_contract_item_first import FakeAI, cases, grade, key, setup_run, unit


MANAGER = "1 | 안전보건관리책임자 | 산업안전보건법 시행령 별표2 | 대상 | "
DETAIL = "상시근로자 50명 미만인 서비스업임"
ROLES = ("2 | 안전관리자 (안전보건관리담당자) | 산업안전보건법시행령 별표3∼8 | 비대상 | 서비스업\n"
         "3 | 보건관리자 | 산업안전보건법시행령 별표 3~8 | 비대상 | 서비스업")


class Model(FakeAI):
    def read_facts(self, prompt, payload):
        if "평가 업체: " not in prompt:
            return super().read_facts(prompt, payload)
        return {"rows": [
            dict(row=1, id="0", quote=MANAGER.strip("1 |"), selection="대상", state="yes"),
            dict(row=2, id="0", quote="안전관리자 비대상", selection="비대상", state="no"),
            dict(row=3, id="0", quote="보건관리자 비대상", selection="비대상", state="no")]}


@pytest.mark.parametrize("client", [Model(), MissingRow()])
@pytest.mark.parametrize("detail", [DETAIL, "서비스업, 상시 근로자 수 37명"])
def test_lower_table_wins_over_preprint_and_bad_citations(tmp_path, client, detail):
    body = MANAGER + detail + "\n" + ROLES
    rows = read_declaration([_form(tmp_path, body)], client, "", 16000, {})
    for n in (6, 8, 10):
        state, why, proof = item_scope(key(n), rows)
        assert state == "not_applicable" and all(p["evidence_summary"] in body for p in proof)
        if n == 8:
            assert len(proof) == 2
        else:
            assert detail in proof[0]["evidence_summary"] and "상충" in why


@pytest.mark.parametrize("detail", [
    "", "예시) " + DETAIL, "상시근로자 50명 미만인 가구 제조업임",
    "상시근로자 50명인 서비스업임", "상시근로자 50명 미만이 아님 서비스업",
    "근로자 수 미확인\n2 | 안전관리자 | 비대상 | " + DETAIL,
    "상시근로자 50명 미만인 서비스업인 경우 비대상",
])
def test_no_blanket_exemption(tmp_path, detail):
    rows = read_declaration([_form(tmp_path, MANAGER + detail)], MissingRow(), "", 16000, {})
    assert item_scope(key(6), rows)[0] == "review_required"


def test_different_signed_forms_conflict(tmp_path):
    docs = [_form(tmp_path, MANAGER + DETAIL), _form(tmp_path, "안전보건관리책임자 ☑ 대상", fid="2")]
    assert item_scope(key(10), read_declaration(docs, Model(), "", 16000, {}))[0] == "review_required"


def test_one_role_does_not_exempt_both(tmp_path):
    for text, expected in [
        ("안전관리자(관리담당자 포함) 비대상", "review_required"),
        ("안전관리자 자체선임/위탁선임/비대상\n보건관리자 비대상", "review_required"),
        ("안전관리자 위탁선임\n보건관리자 비대상", "applicable"),
        ("안전관리자 □ 자체선임 □ 위탁선임 ☑ 비대상\n보건관리자 비대상", "not_applicable")]:
        rows = read_declaration([_form(tmp_path, text)], MissingRow(), "", 16000, {})
        assert item_scope(key(8), rows)[0] == expected


def test_prefilled_manager_not_confirmed_even_if_model_guesses(tmp_path):
    doc = _form(tmp_path, MANAGER + "예시) * 아래의 예시는 지우고 작성요망 1. " + DETAIL)
    assert item_scope(key(6), read_declaration([doc], Model(), "", 16000, {}))[0] == "review_required"


def test_scope_shared_in_worker_and_skips_unneeded_files(monkeypatch, tmp_path, cases):
    inputs = [("법적대상여부확인서.pdf", [MANAGER + DETAIL + "\n" + ROLES]),
              ("안전관리자 위탁계약서.pdf", ["위탁계약서"]),
              ("안전보건관리책임자 선임증.pdf", ["선임증"])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, inputs, [6, 8, 10], model=Model())
    run()
    assert calls == {0:1}
    for n in (6, 8, 10):
        assert saved[key(n)]["status"] == "not_applicable" and saved[key(n)]["score"] is None


def test_revisit_ambiguous_page_once_for_all_three_rows(tmp_path):
    class Vision:
        mode = "internal"
        def analyze(self, path, name, mime, context):
            assert context["source"] == "role_recheck"
            context["_before_attempt"]()
            return dict(status="ok", markdown=MANAGER + DETAIL + "\n" + ROLES)
    folder = tmp_path / "previews"
    folder.mkdir()
    (folder/"page-2.png").write_bytes(b"test")
    ex = HybridDocumentTextExtractor(ConfigParser(), Vision())
    doc = _form(tmp_path, "안전관리자 보건관리자 검토결과 불명", preview="page-2.png")
    rows = read_declaration([doc], Model(), "", 16000, {}, ex, {1, 2, 3})
    assert ex.run_image_calls == 1
    for n in (6, 8, 10):
        assert item_scope(key(n), rows)[0] == "not_applicable"


def test_missing_confirmed_documents_only(monkeypatch, tmp_path, cases):
    body = ("안전보건관리책임자 ☑ 대상\n안전관리자 자체선임\n보건관리자 비대상\n"
            "하도사 대상\n특수건강검진 대상")
    names = [("법적대상여부확인서.pdf", [body]), ("환경안전조직도.pptx", ["환경안전조직도 책임자"]),
             ("일반건강검진.pdf", ["일반건강검진"])]
    ids = [6, 8, 10, 16, 17, 19]
    run, _, results, _ = setup_run(monkeypatch, tmp_path, cases, names, ids)
    run()
    for n in ids:
        r = results[key(n)]
        assert (r["status"], r["score"], r["reason"]) == ("scored", 0, "미제출"), r
        assert r["evidence"][0]["file_id"] == "0"


def test_failed_read_is_not_missing(monkeypatch, tmp_path, cases):
    def fail(i):
        if i:
            raise OSError()
    names = [("법적대상확인서.pdf", ["안전보건관리책임자 ☑ 대상"]), ("첨부01.pdf", [""])]
    run, _, results, _ = setup_run(monkeypatch, tmp_path, cases, names, [6, 10], before=fail)
    run()
    for n in (6, 10):
        assert results[key(n)]["score"] is None


def test_unresolved_named_log_is_not_absent(monkeypatch, tmp_path, cases):
    inputs = [("법적대상확인서.pdf", ["안전보건관리책임자 ☑ 대상"]),
              ("법적선임자 현장점검일지.pdf", ["현장점검일지 서명 불명"])]
    run, calls, saved, _ = setup_run(monkeypatch, tmp_path, cases, inputs, [10])
    run()
    assert calls[1] == 1 and saved[key(10)]["reason"] != "미제출"


def test_word_cells_form_one_review_table(tmp_path, monkeypatch):
    doc = pytest.importorskip("docx").Document()
    rows = ["No | 제출서류 | 판정 기준 | 검토 결과 | 세부 검토 결과", MANAGER + DETAIL, *ROLES.splitlines()]
    table = doc.add_table(rows=0, cols=5)
    table.add_row().cells[1].text = "법적 대상 여부 확인"
    table.add_row().cells[1].text = "자가진단 작성자"
    for line in rows:
        for cell, value in zip(table.add_row().cells, line.split("|")):
            cell.text = value.strip()
    path = tmp_path / "법적대상확인서.docx"
    doc.save(path)
    def unavailable(*args):
        raise RuntimeError("no office")
    monkeypatch.setattr(office_evidence, "office_to_pdf", unavailable)
    reader = HybridDocumentTextExtractor(ConfigParser(), FakeAI())
    reader.item_first = True
    saved = prepare_document(reader,dict(id=1,file_path=str(path),file_name=path.name),"e",{},lambda _:None)
    choices = read_declaration([saved], MissingRow(), "", 16000, {})
    for n in (6, 8, 10):
        assert item_scope(key(n), choices)[0] == "not_applicable"


def _section_deck(path, *, broken=False, strict=False):
    from xml.etree import ElementTree as ET
    deck = pytest.importorskip("pptx").Presentation()
    for title in ("추가자료", "환경안전 조직도"):
        slide = deck.slides.add_slide(deck.slide_layouts[0])
        slide.shapes.title.text = title
        slide.placeholders[1].text = "관리감독자 김가람\n안전관리자 이봄"
    base = path.with_name("base.pptx")
    deck.save(base)
    with ZipFile(base) as src, ZipFile(path, "w") as dst:
        for part in src.namelist():
            data = src.read(part)
            if part == "ppt/presentation.xml":
                root = ET.fromstring(data)
                slides = root.find("./{*}sldIdLst")
                slides[:] = list(reversed(slides))
                rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
                if broken:
                    del slides[0].attrib[rid]
                elif strict:
                    for slide in slides:
                        slide.set("{http://purl.oclc.org/ooxml/officeDocument/relationships}id",
                                  slide.attrib.pop(rid))
                root.append(ET.fromstring(b'<p:extLst xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                    b'xmlns:p14="http://schemas.microsoft.com/office/powerpoint/2010/main">'
                    b'<p:ext uri="section"><p14:sectionLst><p14:section name="A"><p14:sldIdLst>'
                    b'<p14:sldId id="256"/><p14:sldId id="257"/></p14:sldIdLst></p14:section>'
                    b'</p14:sectionLst></p:ext></p:extLst>'))
                data = ET.tostring(root, encoding="utf-8")
            dst.writestr(part, data)


@pytest.mark.parametrize("strict", [False, True])
def test_section_ids_are_not_slide_relationships(tmp_path, monkeypatch, cases, strict):
    path = tmp_path / "조직도.pptx"
    _section_deck(path, strict=strict)
    with ZipFile(path) as archive:
        assert office_evidence.slide_order(archive) == ["ppt/slides/slide2.xml", "ppt/slides/slide1.xml"]
    def unavailable(*args):
        raise RuntimeError("no renderer")
    monkeypatch.setattr(office_evidence, "render_slides", unavailable)
    monkeypatch.setattr(office_evidence, "office_to_pdf", unavailable)
    client = FakeAI()
    reader = HybridDocumentTextExtractor(ConfigParser(), client)
    reader.item_first = True
    doc = prepare_document(reader, dict(id=1, file_path=str(path), file_name=path.name), "e", {}, lambda _: None)
    index_document(client, doc, [key(5)], [cases[1][key(5)]], cases[0], 16000)
    result = grade(cases, 5, item_records([doc], key(5)), client)
    assert result["score"] == 1 and result["evidence"][0]["location"] == "슬라이드 1"


def test_missing_main_relationship_never_silently_shifts_pages(tmp_path):
    path = tmp_path / "missing.pptx"
    _section_deck(path, broken=True)
    with ZipFile(path) as archive, pytest.raises(ValueError, match="슬라이드 1의 본문 연결"):
        office_evidence.slide_order(archive)


@pytest.mark.parametrize("variant", ["direct", "fallback", "real"])
def test_full_pptx_and_cache(tmp_path, monkeypatch, variant, cases):
    if variant == "real" and not os.getenv("EHS_TEST_PPTX"):
        pytest.skip("Set EHS_TEST_PPTX with Node and @oai/artifact-tool available")
    deck = pytest.importorskip("pptx").Presentation()
    for title in ("환경안전 조직도", "추가자료"):
        slide = deck.slides.add_slide(deck.slide_layouts[0])
        slide.shapes.title.text = title
        slide.placeholders[1].text = "관리감독자"
    path = tmp_path / "source.pptx"
    deck.save(path)
    def render(src, work, cfg, count):
        assert count == 2
        if variant == "fallback":
            raise RuntimeError("no node")
        images = [work / f"full-{n}.png" for n in (1, 2)]
        for n, image in enumerate(images):
            Image.new("RGB", (640, 480), (n * 200, 0, 0)).save(image)
        return images
    def fallback(src, work, cfg, ext):
        assert variant == "fallback"
        pages = [Image.new("RGB", (640, 480), (i * 200, 0, 0)) for i in range(2)]
        pages[0].save(work / "out.pdf", save_all=True, append_images=pages[1:])
        return work / "out.pdf"
    class Vision:
        mode = "internal"
        calls = []
        def analyze(self, path, name, mime, context):
            with Image.open(path) as image:
                assert image.size == (320, 240)
                self.calls.append(context["location"])
            return dict(markdown="환경안전 조직도 관리감독자", status="ok")
    if variant != "real":
        monkeypatch.setattr(office_evidence, "render_slides", render)
    monkeypatch.setattr(office_evidence, "office_to_pdf", fallback)
    cfg = ConfigParser()
    cfg["CONTRACT_TEXT_EXTRACTOR"] = {"image_tile_side": "320"}
    reader = HybridDocumentTextExtractor(cfg, Vision())
    reader.item_first = True
    attachment = dict(id=2, file_path=str(path), file_name="환경안전조직도.pptx")
    for reused in (False, True):
        doc = prepare_document(reader, attachment, "e", {}, lambda _: None)
        assert doc["reused"] == reused and set(doc["counts"]) == {"ok"}, doc
        assert sorted(Vision.calls) == ["슬라이드 1", "슬라이드 2"]
        assert len([r for r in evidence_records([doc]) if r["kind"] == "image" and r["preview"]]) == 2
    class ChartAI(FakeAI):
        def read_facts(self, prompt, payload):
            response = super().read_facts(prompt, payload)
            response["facts"] = [dict(f, met=[1]) for f in response["facts"]
                                 if f["quote"] == "환경안전 조직도 관리감독자"]
            return response
    client = ChartAI()
    index_document(client, doc, [key(5)], [cases[1][key(5)]], cases[0], 16000)
    result = grade(cases, 5, item_records([doc], key(5)), client)
    assert result["score"] == 1 and result["evidence"][0]["location"] == "슬라이드 1", result


def test_missing_tools_still_preserves_combined_shape_text(tmp_path, monkeypatch):
    deck = pytest.importorskip("pptx").Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[0])
    slide.shapes.title.text = "환경안전 조직도"
    slide.placeholders[1].text = "관리감독자"
    path = tmp_path / "sample.pptx"
    deck.save(path)
    def fail(*args):
        raise RuntimeError("not installed")
    for method in ("render_slides", "office_to_pdf"):
        monkeypatch.setattr(office_evidence, method, fail)
    reader = HybridDocumentTextExtractor(ConfigParser(), FakeAI())
    reader.item_first = True
    units = list(reader.iter_units(path, "환경안전조직도.pptx"))
    assert any(row["text"] == "환경안전 조직도\n관리감독자" for row in units)
    assert any(row["status"] == "partial" and "변환 실패" in row["warning"] for row in units)


@pytest.mark.parametrize("source", ["text", "image"])
def test_chart_proves_itself_before_empty_facts(cases, source):
    ai = FakeAI()
    slide = unit("환경안전 조직도\n안전보건관리책임자: 김가람\n관리감독자\n이봄",
                 kind=source, file_name="첨부A.pptx", location="슬라이드 2")
    result = grade(cases, 5, [slide], ai)
    assert result["score"] == 1 and not ai.calls and not ai.scores
    assert result["evidence"][0]["location"] == "슬라이드 2"


@pytest.mark.parametrize("text", [
    "", "환경안전 조직도", "관리감독자\n안전관리자",
    "안전보건 조직도 제출 안내\n관리감독자 김가람\n안전관리자 이봄",
    "위험성평가 조직도\n관리감독자 김가람\n안전관리자 이봄",
    "환경안전조직도 작성예시\n관리감독자 김가람\n안전관리자 이봄",
    "환경안전 조직도\n관리감독자: 성명\n안전관리자: 성명",
])
def test_chart_name_does_not_award_points(cases, text):
    rows = [unit(text, file_name="환경안전조직도.pptx")] if text else []
    assert grade(cases, 5, rows, FakeAI())["score"] == 0


@pytest.mark.parametrize("pdf", [False, True])
def test_smartart_without_node(tmp_path, monkeypatch, cases, pdf):
    deck = pytest.importorskip("pptx").Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[0])
    slide.shapes.title.text = "환경안전 조직도"
    original = tmp_path / "base.pptx"
    path = tmp_path / "첨부01.pptx"
    deck.save(original)
    # The chart lives in a separate data model, not the slide's text boxes.
    with ZipFile(original) as z, ZipFile(path, "w") as out:
        for part in z.namelist():
            raw = z.read(part)
            if part == "ppt/slides/slide1.xml":
                raw = raw.replace(b"</p:spTree>", b'<a:graphic><a:graphicData>'
                    b'<dgm:relIds xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
                    b'r:dm="rIdChart"/></a:graphicData></a:graphic></p:spTree>')
            if part == "ppt/slides/_rels/slide1.xml.rels":
                raw = raw.replace(b"</Relationships>", b'<Relationship Id="rIdChart" '
                    b'Target="../diagrams/data2.xml" Type="diagramData"/></Relationships>')
            out.writestr(part, raw)
        out.writestr("ppt/diagrams/data2.xml", """<dataModel><ptLst>
            <pt><t><p><r><t>관리감독자 김가람</t></r></p></t></pt>
            <pt><t><p><r><t>안전관리자 이봄</t></r></p></t></pt>
            <pt><prSet phldr="1"/><t><p><r><t>빈자리</t></r></p></t></pt>
            </ptLst></dataModel>""")
        out.writestr("ppt/diagrams/data1.xml", "<dataModel>다른 슬라이드</dataModel>")
    def fail(*args):
        raise RuntimeError("no renderer")
    def fallback(src, work, cfg, ext):
        Image.new("RGB", (640,480)).save(work / "chart.pdf")
        return work / "chart.pdf"
    class Client(FakeAI):
        def analyze(self, *args):
            return dict(markdown="슬라이드", status="ok")
    monkeypatch.setattr(office_evidence, "render_slides", fail)
    monkeypatch.setattr(office_evidence, "office_to_pdf", fallback if pdf else fail)
    ai = Client()
    reader = HybridDocumentTextExtractor(ConfigParser(), ai)
    reader.item_first = True
    doc = prepare_document(reader, dict(id=1, file_path=str(path), file_name=path.name), "e", {}, lambda _: None)
    index_document(ai, doc, [], [cases[1][key(5)]], cases[0], 16000)
    from contract_evaluation_ai.evidence import evaluate_item
    result = evaluate_item(cases[1][key(5)], item_records([doc], key(5)), ai, cases[0], 16000, not pdf)
    assert result["score"] == 1 and not ai.calls, result
    quote = result["evidence"][0]["evidence_summary"]
    assert "이봄" in quote and "빈자리" not in quote and "다른 슬라이드" not in quote


@pytest.mark.parametrize("label", ["26년 일반검진.pdf", "2026 일반건강검진.pdf", "올해 일반검진.pdf"])
def test_roster_only_without_totals_or_person_identifiers(cases, label):
    current = unit("일반검진 실시여부\n1 김** 수검완료\n2 박** 미수검\n3 이** 대상아님",file_name=label)
    previous = unit("검진연도 2025\n일반검진 실시여부: 수검완료, 미수검",file_id="2")
    result = grade(cases,18,[current,previous],FakeAI())
    assert result["score"] == 1 and "기준 2명" in result["reason"] and "총 2건" in result["reason"], result
    assert "김**" not in str(result)


@pytest.mark.parametrize("completed,expected", [(8, 0), (9, 1)])
def test_worker_flattened_roster_at_boundary(monkeypatch, tmp_path, cases, completed, expected):
    def roster(count):
        marks = ["수검완료"] * count + ["미수검"] * (10-count) + ["대상아님"] * 2
        return "일반검진 실시여부\n" + "\n".join(f"{i} 가** {mark}" for i, mark in enumerate(marks,1))
    inputs = [("25년 일반검진.pdf", [roster(4)]), ("26년 일반검진.pdf", [roster(completed - 4)])]
    run, _, saved, _ = setup_run(monkeypatch, tmp_path, cases, inputs, [18])
    run()
    assert saved[key(18)]["score"] == expected, saved
    assert "기준 10명" in saved[key(18)]["reason"] and "대상아님 2명 제외" in saved[key(18)]["reason"]


def test_flattened_cancer_column_no_guess(cases):
    current = unit("2026년 일반검진 실시여부 암검진\n1 김** 미수검 수검완료")
    assert grade(cases,18,[current],FakeAI())["score"] is None


def test_roster_as_of_without_explicit_year(cases):
    current = unit("기준일 2026년 12월 1일\n일반검진 실시여부: 수검완료,대상아님")
    assert grade(cases,18,[current],FakeAI())["score"] == 1
