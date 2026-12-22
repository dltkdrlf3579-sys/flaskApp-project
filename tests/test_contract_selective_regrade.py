from configparser import ConfigParser
from threading import Event, Lock

import pytest
from PIL import Image

from contract_evaluation_ai.assessment_documents import prepare_document
from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
from contract_evaluation_ai.item_plan import DocumentBank
from test_contract_item_first import FakeAI, cases, grade, key, setup_run, unit
from test_contract_split_hours import Attendance, EXTRAS


def roster(year, yes, no, excluded, total="", kind="image"):
    status = ["수검완료"] * yes + ["미수검"] * no + ["대상아님"] * excluded
    title = f"국민건강보험공단 사업장 건강검진 대상자 명단 {total}\n"
    if kind == "cells":
        body = "A2=성명 | B2=일반검진 실시여부 | C2=암검진\n" + "\n".join(
            f"A{i}=가** | B{i}={value} | C{i}=수검완료" for i, value in enumerate(status, 3))
    else:
        body = "|연번|성명|일반검진 (실시여부)|암검진|\n|---|---|---|---|\n" + "\n".join(
            f"|{i}|가**|{value}|수검완료|" for i, value in enumerate(status, 1))
    return unit(title+body, file_name=f"{year}년 일반건강검진.pdf", file_id=str(year), kind=kind)


@pytest.mark.parametrize("total", ["", "총인원 40명", "총검진대상자 35명"])
@pytest.mark.parametrize("kind", ["cells", "image"])
@pytest.mark.parametrize("done,score", [(15, 0), (16, 1)])
def test_latest_population_excludes_non_targets_once(cases, total, kind, done, score):
    rows = [roster(2025,16,15,2,kind=kind), roster(2026,done,35-done,5,total,kind)]
    out = grade(cases, 18, rows, FakeAI())
    assert out["score"] == score, out
    assert "기준 35명" in out["reason"] and "대상아님 5명 제외" in out["reason"]
    assert f"총 {16+done}건" in out["reason"] and "가**" not in str(out)


def test_zero_eligible_is_not_previous_year(cases):
    out = grade(cases, 18, [roster(2025,10,0,0), roster(2026,0,0,10)], FakeAI())
    assert out["score"] is None and "대상 0명" in out["reason"]


def test_flattened_native_and_image_count_only_general_once(cases):
    native = unit("국민건강보험공단 2026년 일반검진 실시여부\n1 가** 미수검\n2 나** 대상아님")
    image = dict(native, kind="image", text="일반검진 실시여부: 미수검,대상아님")
    out = grade(cases,18,[native,image,roster(2025,1,1,1)],FakeAI())
    assert out["score"] == 1 and "기준 1명" in out["reason"] and "총 1건" in out["reason"]


def test_renamed_declaration_uses_previous_body_hint():
    files = [dict(id=i,file_name=f"첨부{i}.pdf",file_sha256="a"*64,
                  previous_routes=dict(contains_declaration=i==3)) for i in range(35)]
    bank = DocumentBank(files,None,None,None,selective=True)
    assert bank.form_files() == ["3"]


@pytest.mark.parametrize("rows", [
    "일반검진 실시여부\n1 | 수검완료\n2 | 수검완료\n3 | 대상아님",
    "일반 검진 (실시 여부)\n1 가** 수검 완료\n2 나** 수검완료\n3 다** 대상 아님",
    "연번 1 일반검진 실시여부: 수검완료 | 구강검진 실시여부: 미수검\n"
    "연번 2 일반검진 실시여부: 수검완료 | 구강검진 실시여부: 미수검\n"
    "연번 3 일반검진 실시여부: 대상아님 | 구강검진 실시여부: 수검완료",
])
def test_nhis_roster_without_printed_counts(cases, rows):
    record = unit("2026년도 사업장 건강검진 대상자명단(일반/암 검진)\n" + rows)
    out = grade(cases, 18, [record], FakeAI())
    assert out["score"] == 1 and "기준 2명" in out["reason"] and "총 2건" in out["reason"], out


def test_scan_general_statuses_from_image_reader_across_pages(tmp_path, cases):
    from contract_evaluation_ai.clients import InternalContractLlmClient
    client = object.__new__(InternalContractLlmClient)
    image = tmp_path / "scan.png"
    Image.new("RGB", (40, 20)).save(image)
    def read(prompt, *_):
        assert "general_rows" in prompt and "구강검진" in prompt
        return dict(text="검진연도 2026\n일반검진 실시여부: 수검완료,수검완료,미수검,대상아님",
                    general_rows=["수검완료", "수검완료", {"status":"미수검"}, "대상아님"])
    client._invoke_json = read
    result = client.analyze(image, image.name, "image/png", {"target": "EHS-18"})
    rows = [unit(result["markdown"], i, kind="image") for i in (1, 2)]
    rows.append(unit("2025년 일반검진 실시여부: 수검완료,수검완료", file_id="old"))
    out = grade(cases, 18, rows, FakeAI())
    assert out["score"] == 1 and "기준 6명" in out["reason"] and "총 6건" in out["reason"], out
    assert "대상아님 2명 제외" in out["reason"]


@pytest.mark.parametrize("physical,flag", [(0,0), (0,90), (90,0), (180,0), (270,0), (90,270)])
def test_pdfium_coordinates_count_nhis_without_ai_or_total(cases, tmp_path, physical, flag):
    pymupdf = pytest.importorskip("pymupdf")
    from test_contract_evidence import ReaderAPI
    path = tmp_path / "건강검진대상자.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=842 if physical % 180 else 595, height=595 if physical % 180 else 842)
        def put(x, y, value):
            point = {0:(x,y), 90:(842-y,x), 180:(595-x,842-y), 270:(y,595-x)}[physical]
            page.insert_text(point, value, fontname="korea", fontsize=10, rotate=(-physical)%360)
        put(40, 70, "2026년도 사업장 건강검진 대상자명단")
        for j, row in enumerate([
            ["연번", "근무구분", "일반검진", "구강검진", "위암"],
            ["", "", "실시여부", "실시여부", "실시여부"],
            ["1", "사무직", "수검완료", "미수검", "미수검"],
            ["2", "사무직", "대상아님", "수검완료", "수검완료"],
            ["3", "사무직", "수검완료", "미수검", "미수검"],
        ]):
            for i, value in enumerate(row):
                put(40+i*90, 110+j*18, value)
        page.set_rotation(flag)
        doc.save(path)
    client = ReaderAPI()
    reader = HybridDocumentTextExtractor(ConfigParser(), client)
    reader.item_first = True
    rows = [dict(row, file_id="1", file_name=path.name) for row in reader.iter_units(path, path.name)]
    assert not client.calls
    column, = [r for r in rows if "-general-column-" in r["unit_key"]]
    assert column["text"] == "일반검진 실시여부: 수검완료,대상아님,수검완료"
    out = grade(cases, 18, rows + [dict(column, kind="image")], FakeAI())
    assert out["score"] == 1 and "기준 2명" in out["reason"] and "총 2건" in out["reason"], out


@pytest.mark.parametrize("quarter_turn,expected", [(0,1), (90,2), (180,4), (270,3)])
def test_scanned_roster_rotation_stops_after_first_readable_column(cases, tmp_path, quarter_turn, expected):
    from test_contract_evidence import ReaderAPI
    class OrientationAPI(ReaderAPI):
        def analyze(self, path, name, mime, context):
            self.calls.append(context["location"])
            with Image.open(path) as picture:
                if picture.size == (60,100) and picture.getpixel((0,0)) == 0:
                    return {"text":"2026년 국민건강보험공단\n일반검진 실시여부: 수검완료,대상아님,수검완료"}
            return {"text":"2026년 국민건강보험공단 일반검진", "status":"partial", "unreadable_reason":"표 회전"}
    path = tmp_path / "건강검진대상자.png"
    with Image.new("L", (60,100), 255) as source:
        source.putpixel((0,0), 0)
        with source.rotate(-quarter_turn, expand=True) as rotated:
            rotated.save(path)
    original = path.read_bytes()
    api = OrientationAPI()
    reader = HybridDocumentTextExtractor(ConfigParser(), api)
    reader.item_first = True
    def extract():
        return [dict(row, file_id="1", file_name=path.name)
                for row in reader.iter_units(path, path.name, artifact_dir=tmp_path/"output")]
    rows = extract()
    assert len(api.calls) == expected and len(rows) == 1
    out = grade(cases, 18, rows, FakeAI())
    assert out["score"] == 1 and "기준 2명" in out["reason"]
    assert path.read_bytes() == original
    assert extract()[0]["text"] == rows[0]["text"] and len(api.calls) == expected


def test_two_level_general_column(cases):
    text = ("2026년 국민건강보험공단 일반검진\n성명|일반검진||암검진\n"
            "성명|대상여부|실시여부|실시여부\n가**|대상|수검완료|미수검\n나**|대상|대상아님|수검완료")
    out = grade(cases,18,[unit(text)],FakeAI())
    assert out["score"] == 1 and "기준 1명" in out["reason"]


def test_selected_rosters_do_not_read_other_33_files(monkeypatch, tmp_path, cases):
    names = [(f"{y}년 일반건강검진.pdf", [roster(y,4,6,1)["text"]]) for y in [2025,2026]]
    names += [(f"특수건강진단 결과표{i}.pdf", ["확인"]) for i in range(17)]
    names += [(f"신규교육일지{i}.pdf", ["확인"]) for i in range(16)]
    run, calls, saved, _ = setup_run(monkeypatch,tmp_path,cases,names,[18])
    run()
    assert calls == {0:1, 1:1} and saved[key(18)]["score"] == 0


def test_only_relevant_prior_routes_and_replacements():
    files = [dict(id=i,file_name=f"첨부{i}.pdf",file_sha256="a"*64,
                  previous_routes=dict(unit_candidates={key(13 if i==2 else 14):2}, unclassified_units=0))
             for i in range(35)]
    files[3].update(previous_routes=None,file_name="신규입사자 시험지.pdf")
    bank = DocumentBank(files,None,None,None,selective=True)
    chosen = bank.primary(key(13))
    assert set(chosen) == {"2","3"} and not bank.extra(key(13), chosen)


def test_explicit_education_records_skip_repeated_model_extraction(cases):
    rows = [unit(f"신규채용교육 성명: 가나다 2026-09-{day} 4시간 이수완료 교육내용: 안전수칙", day)
            for day in [21,22]]
    ai = Attendance()
    out = grade(cases,13,rows + EXTRAS,ai)
    assert out["score"] == 3 and "8시간" in out["reason"]
    assert all("4시간" not in r["text"] for batch in ai.calls for r in batch)


def test_education_scan_uses_configured_parallelism(tmp_path):
    class Vision:
        mode = "internal"
        count = 0
        def analyze(self,path,name,mime,context):
            with lock:
                self.count += 1
                if self.count == 8:
                    ready.set()
            assert ready.wait(3)
            return dict(markdown="신규교육 4시간 이수", status="ok")
    lock, ready = Lock(), Event()
    config = ConfigParser()
    config["CONTRACT_TEXT_EXTRACTOR"] = {"image_parallelism":"8"}
    reader = HybridDocumentTextExtractor(config, Vision())
    reader.item_first = True
    path = tmp_path / "신규채용자 교육일지.pdf"
    pages = [Image.new("RGB",(80,65),(i*24,11,55)) for i in range(8)]
    pages[0].save(path,"PDF",save_all=True,append_images=pages[1:])
    doc = prepare_document(reader,dict(id=2,file_path=str(path),file_name=path.name),"e",{},lambda _:None)
    assert ready.is_set() and doc["counts"] == {"ok":8}
