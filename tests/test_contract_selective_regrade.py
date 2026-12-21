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
