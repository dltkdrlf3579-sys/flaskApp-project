"""Synthetic cases matching the four supplier runs. No supplier data or live calls."""
from decimal import Decimal

import pytest

from contract_evaluation_ai.applicability import read_declaration, item_scope
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.risk_facts import observed
from test_contract_item_first import cases, key, DAY, grade, setup_run, unit
from test_contract_worksheet import Facts
from test_contract_applicability import MissingRow, _form


def assess(cases, n, rows, model, incomplete=False):
    cfg, sheet = cases
    return evaluate_item(sheet[key(n)], rows, model, cfg, 16000, incomplete, metadata={"assessment_date": DAY})


@pytest.mark.parametrize("text,points", [
    ("관리감독자 선임장 성명 가나연", .5),
    ("관리감독자 교육 수료증 성명 가나연", .5),
    ("관리감독자 선임증 확인, 교육수료증 미확인", .5),
    ("관리감독자 선임증 없음, 교육수료증 확인", .5),
    ("관리감독자 선임증 미확인, 수료증 미제출", 0),
])
def test_supervisor_partial_document(cases, text, points):
    out = assess(cases, 7, [unit(text)], Facts({}), incomplete=bool(points))
    assert out["status"] == "scored" and out["score"] == points, out
    if points:
        assert "잠정" in out["reason"]
    assert assess(cases, 7, [], Facts({}))["score"] == 0
    assert assess(cases, 7, [], Facts({}), incomplete=True)["score"] is None


def log(month, who="가나다", year=2026):
    return f"관리감독자 현장점검일지 점검자 {who} 점검일 {year}-{month:02d}-05 점검결과 양호"


@pytest.mark.parametrize("months,score", [
    ([], 0), ([10], 1), ([6,7,8,9,10,11], 3), ([7,8,9,10,11,12], 3),
    ([7,7,7,8,9,10,11], 1), ([6,7,8,9,11,12], 1), ([1,2,3,4,5,6], 1),
])
def test_inspections_distinct_recent_months(cases, months, score):
    data = [unit(log(m), i, file_id=str(i)) for i,m in enumerate(months,1)]
    out = assess(cases, 11, data, Facts({},broken=True), incomplete=bool(months))
    assert out["status"] == "scored" and out["score"] == score, out
    if score == 3:
        assert "6/6" in out["reason"] and len(out["evidence"]) >= 6


def test_supervisor_spans_year_and_excludes_plans_examples_and_future(cases):
    cfg, sheet = cases
    rows = [unit(log(m, year=y), i) for i, (y,m) in enumerate(
        [(2025,10), (2025,11), (2025,12), (2026,1), (2026,2), (2026,3)])]
    def run():
        return evaluate_item(sheet[key(11)], rows, Facts({}), cfg, 16000, False,
                             metadata={"assessment_date":"2026-03-10"})
    assert run()["score"] == 3
    rows[-1]["reference_only"] = True
    rows.extend([unit(log(3).replace("03-05","03-20"),7), unit("점검계획 "+log(3),8)])
    assert run()["score"] == 1


def test_worker_opens_six_files_and_chart_has_no_score_effect(cases, monkeypatch, tmp_path):
    files = [(f"관리감독자 점검일지 {m}월.pdf", [log(m)]) for m in range(6,12)]
    files.append(("환경안전 조직도.pdf",["안전보건 조직도\n관리감독자 나다라\n관리감독자 라마바"]))
    run, calls, results, _ = setup_run(monkeypatch,tmp_path,cases,files,[5,11],model=Facts({}))
    run()
    result = results[key(11)]
    assert result["score"] == 3 and len(calls) == 7
    assert any("표본 2명 중 점검자 성명 일치 0명" in e["evidence_summary"] for e in result["evidence"])
    run, calls, results, _ = setup_run(monkeypatch,tmp_path,cases,files,[11],model=Facts({}))
    run()
    assert results[key(11)]["score"] == 3 and 6 not in calls


@pytest.mark.parametrize("source,confirmation,points", [
    ("1","정기교육 교육이수확인서 성명: 가나다 2026-11-01 8시간 이수",1),
    ("2","정기교육 교육이수확인서 성명: 가나다 2026-11-01 8시간 이수",0),
    ("1","정기교육 교육이수확인서 성명: 다라마 2026-11-01 8시간 이수",0),
    ("1","정기교육 교육일지 성명: 가나다 2026-11-01 8시간 이수",0),
    ("1","정기교육 교육이수확인서 성명: 가나다 2026-11-01 4시간 이수",0),
    ("1","정기교육 교육이수확인서 성명: 가나다 2026-11-01 8시간 미이수",0),
])
def test_hire_confirmation_title_with_original_cover(cases,source,confirmation,points):
    rows = [unit("신규채용교육 교육생 명단 성명: 가나다"),unit(confirmation,3,file_id=source)]
    out = grade(cases,13,rows,Facts({}))
    assert out["status"] == "scored" and out["score"] == points, out
    if points:
        assert {f["location"] for f in out["evidence"]} == {"1쪽","3쪽"}
        assert any("정기교육" in f["evidence_summary"] for f in out["evidence"])


@pytest.mark.parametrize("detail,state", [
    ("하도사 운영하나 DS와의 계약과 무관함", "not_applicable"),
    ("삼성전자 DS 부문 계약과는 관련이 없음", "not_applicable"),
    ("하도사 운영하나 DS와 계약과 무관함", "not_applicable"),
    ("DS와의 계약과 무관하지 않음", "applicable"),
    ("다른 고객 계약과 무관함", "applicable"),
    ("", "applicable"),
    ("하도사 운영 중\n6 | 특수건강진단 | 대상 | DS와의 계약과 무관함", "applicable"),
])
def test_ds_specific_scope_for_shared_row(tmp_path, detail, state):
    text = "5 | 하도사 재해예방 적격성 평가 여부 및 도급협의체 회의록/합동점검\n하도사 운영 여부 | 대상 | " + detail
    rows = read_declaration([_form(tmp_path,text)],MissingRow(),"확인",16000,{})
    for item in (key(16),key(17),"EHS-09:R10"):
        actual, why, proof = item_scope(item, rows)
        assert actual == state, (why, proof)
        if state == "not_applicable":
            assert "DS 계약" in why and detail in proof[0]["evidence_summary"]


def test_risk_keeps_supported_codes_and_partial_score(cases):
    assert observed({"observed":["R7.1", "R9.99", "r7-2", "R7.1", None]}) == ("R7.1","R7.2")
    assert observed({"observed":"R10.N/A"}) == ("R10.na",)
    rows = [unit("공학적 대책"),unit("기타",2)]
    model = Facts({"공학적 대책":dict(observed=["R7.1","R7.2","R20.1"]),"기타":dict(observed=["R2.90"])})
    out = assess(cases, 9, rows, model, True)
    assert out["status"] == "scored" and Decimal(0) < out["score"] < 15
    assert "잠정" in out["reason"] and any("범위 오류" in e for e in out["missing_requirements"])
    assert out["evidence"][0]["evidence_summary"] == "공학적 대책"
    assert assess(cases,9,rows[1:],model)["score"] is None


def test_ds_scope_overrides_same_page_short_answer_and_excludes_only_r10(tmp_path,cases):
    class Short(MissingRow):
        def read_facts(self, prompt, payload):
            return dict(rows=[dict(id="0",row=5,state="yes",selection="대상",quote="하도사 운영 여부 | 대상")])
    rows = read_declaration([_form(tmp_path, "하도사 운영 여부 | 대상 | DS와의 계약과 무관함")],
                            Short(),"확인",16000,{})
    scope = item_scope("EHS-09:R10",rows)
    assert scope[0] == "not_applicable"
    model = Facts({"개선대책":dict(observed=["R7.1"])})
    out = grade(cases,9,[unit("개선대책")],model,_r10_scope=scope)
    assert "적용 배점 90" in out["reason"] and out["score"] == Decimal("1.25")
