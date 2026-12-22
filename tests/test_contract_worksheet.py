"""Portal facts-v6. The model can identify observations, never choose the points."""
from decimal import Decimal
import json

import pytest

from contract_evaluation_ai import risk_facts
from contract_evaluation_ai.item_plan import incomplete_for
from contract_evaluation_ai.evidence import evaluate_item
from test_contract_item_first import cases, key, unit, grade, FakeAI, CERT, SPECIAL, setup_run


class Facts(FakeAI):
    def __init__(self, tags, broken=False):
        super().__init__()
        self.tags = tags
        self.broken = broken

    def score_item(self, *args):
        pytest.fail("The portal must not request a score")

    def read_facts(self, prompt, payload):
        assert len((prompt + payload).encode()) <= 16000
        self.calls.append(prompt)
        if self.broken:
            raise TimeoutError()
        rows = json.loads(payload)
        if "평가 업체: " in prompt:
            return dict(rows=[])
        facts = []
        for row in rows:
            quote = row["text"]
            data = self.tags.get(quote, [])
            values = data if isinstance(data, dict) else {"met": data}
            facts.append(dict(source=row["source"], quote=quote, **values))
        # Invented top-level grading fields are deliberately hostile to the worksheet.
        return dict(facts=facts, status="review_required", score=999, grade="pass")


def assess(cases, n, tags, **options):
    return grade(cases, n, [unit(q, i) for i, q in enumerate(tags, 1)], Facts(tags), **options)


@pytest.mark.parametrize("tags,points", [
    ({"대표이사 서명 확인": [], "의무 이행 여부 | 아니오 ☑": [4],
      "세부 내용 | 5월 현장점검 4회 실시": []}, 3),
    ({"대표이사 날인 확인": [1], "안전·보건 관계 법령에 따른 의무 이행 여부 | 아니오 ☑": [3, 4],
      "세부 내용 | 5월 현장점검 4회 실시, 방호덮개 교체 완료": [2]}, 3),
    ({"대표이사 전자결재": [1], "의무 이행 여부 | 아니오 ☑": [3, 4],
      "해당 이행 내용에 대한 파일 첨부 또는 자체 실적 내용 작성": [2]}, 2),
    ({"대표이사 서명란 공란": [1], "점검 결과 | 예 ☑": [3], "세부 내용 | 설비 2건 개선": [2]}, 0),
    ({"경영책임자 서명 확인": [1], "점검 미실시": [3, 4]}, 0),
    ({"서명 확인": [1], "법적 요구사항 위반": [4]}, 0),
])
def test_guide_p12_approval_check_details_not_a_legal_opinion(cases, tags, points):
    model = Facts(tags)
    result = grade(cases, 4, [unit(q, i) for i, q in enumerate(tags, 1)], model)
    assert result["score"] == points
    assert "법적 요구사항 위반" not in result["reason"]
    assert "법적 요구사항 위반" not in model.calls[0]


@pytest.mark.parametrize("approval,tags,score", [
    ("대표이사 도장 확인, 서명 없음", [], 2),
    ("대표자 도장이 찍혀 있음. 별도 결재본 미확인", [], 2),
    ("사업장명 (인) 법인 직인 날인, 서명란 공란", [], 2),
    ("대표자 서명 없음, 도장 확인, 인영 글자 판독 불가", [], 2),
    ("대표자 자필 서명 확인, 직인 없음", [], 2),
    ("대표이사 전자승인 완료. 자필서명 없음", [], 2),
    ("대표이사 확인 완료", [], 2),
    ("대표자 확인 필요", [1], 0),
    ("대표이사 도장", [], 2),
    ("대표자 도장 미확인, 서명 없음", [1], 0),
    ("대표이사 도장 확인 불가", [1], 0),
    ("사업장명 (인)", [1], 0),
    ("대표자 서명란 공란, 담당자 도장 확인", [1], 0),
    ("대표이사 서명 또는 날인 필요", [1], 0),
    ("대표자 도장 없음", [1], 0),
])
def test_approval_methods_are_alternatives(cases, approval, tags, score):
    result = assess(cases, 4, {approval: tags, "점검 결과 | 예 ☑": [3]})
    assert result["score"] == score, result


def test_seal_from_image_survives_second_pass_omission(cases):
    class MissedSeal(Facts):
        def read_facts(self, prompt, payload):
            result = super().read_facts(prompt, payload)
            for fact in result["facts"]:
                if "도장" in fact["quote"]:
                    fact["quote"] = "자필 서명 없음"
            return result
    records = [unit("자필 서명 없음, 사업장명 (인) 도장 확인", kind="image"),
               unit("점검 결과 | 예 ☑", 2), unit("세부내용 | 방호덮개 3건 설치", 3)]
    result = grade(cases, 4, records, MissedSeal({}))
    assert result["score"] == 3 and any("도장" in r["evidence_summary"] for r in result["evidence"])
    records[0]["reference_only"] = True
    assert grade(cases, 4, records, MissedSeal({}))["score"] == 0


@pytest.mark.parametrize("bad", ["개인 검진이력", "업체 자체관리", "미실시", "실시인원 0명"])
def test_guide_p27_no_credit_for_personal_or_empty_special_exam(cases, bad):
    assert assess(cases, 19, {SPECIAL + " " + bad: [1]})["score"] == 0


def test_unrelated_not_examined_does_not_cancel_hospital_report(cases):
    assert assess(cases, 19, {"특수검진 실시 결과표 검진기관 기재 및 수검인원 확인": [1],
                              "다른 서류의 검사 미실시": []})["score"] == 1


def test_short_lesson_is_not_individually_required_to_earn_a_full_attendance_tag(cases):
    records = {"신규채용 교육일지 성명: 가나다 2026-09-21 4시간 이수": [],
               "신규채용 교육일지 성명: 가나다 2026-09-22 4시간 이수": []}
    assert assess(cases, 13, records)["score"] == 1


@pytest.mark.parametrize("n, records, score", [
    (1, {CERT: []}, 5),
    (2, {"근로자의 생명과 안전 우선": [1], "위험 제거에 자원 지원": [2]}, 0),
    (3, {"목표 위험성평가 연 1회": [1], "목표 TBM 매일": [2], "안전보건 예산 집행 100%": [3]}, 0),
    (4, {"결재 서명": [1], "점검 항목 Y/N": [3]}, 2),
    (5, {"환경안전 조직도 관리감독자": [1]}, 1),
    (6, {"책임자 선임증 성명: 시험가": [1]}, 0.5),
    (7, {"관리감독자 선임증": [1], "관리감독자 교육 수료증 성명 흐림": [2]}, 1),
    (8, {"안전관리자 선임증": [1], "안전관리자 수료증": [2]}, 0.5),
    (10, {"조직도 안전보건관리책임자 시험가": [1], "현장점검일지 점검자 시험가": [2]}, 1),
    (11, {"관리감독자 현장점검일지 점검일 2026-10-11 점검결과 적합": []}, 1),
    (13, {"신규채용교육 교육일지 2026-10-17 8시간 이수": [1]}, 1),
    (14, {"정기교육 명단 2026-08-05 교육실시 4시간": [1]}, 1),
    (15, {"특별교육 16시간 이수율 100%": [1], "시험지 채점 90점": [2]}, 2),
    (16, {"수의계약 재하도사 평가 후 선정": [1, 4]}, 1),
    (17, {"수의계약 합동점검": [2, 4]}, 0),
    (18, {"2026년 일반검진 실시여부: 수검완료,대상아님": []}, 1),
    (19, {SPECIAL: []}, 1),
    (20, {"화재 시나리오": [1], "소방서 병원 연락처": [3], "대응절차와 책임": [4,5], "사고경위서": [6]}, 0),
    (21, {"비상연락망 000-1111-2222": [1]}, 1),
    (23, {"근로복지공단 산업재해율 확인서\n2025년 당사 재해율 1% 동종 평균 1% 사망 0명\n"
           "2024년 당사 재해율 0% 동종 평균 1% 사망 0명\n2023년 당사 재해율 0% 동종 평균 1% 사망 0명": []}, -5),
])
def test_only_server_points(cases, n, records, score):
    result = assess(cases, n, records)
    assert (result["status"], result["score"]) == ("scored", score), result
    assert "999" not in result["reason"]


@pytest.mark.parametrize("training, tags, expected", [
    ("연 1회 실시 예정", [2], 0), ("소방훈련 실시 결과", [7], 1),
    ("대피훈련 실시 실적, 병원 연락처", [7, 3], 2),
    ("연 1회 실제 훈련, 소방서·병원 연락처, 책임·대응절차, 사후평가", [2, 3, 4, 5, 6], 3),
])
def test_drill_tiers(cases, training, tags, expected):
    result = assess(cases, 20, {"화재 시나리오": [1], training: tags})
    assert result["score"] == expected
    if expected < 3:
        assert "시나리오" not in result["reason"]
        assert "미확인" in result["reason"]


@pytest.mark.parametrize("n, facts, expected", [
    (4, {"결재": [1], "Y/N": [3]}, "점검 항목별 관리 실적 미확인"),
    (8, {"안전관리자 선임, 수료": [1,2], "보건관리자 선임": [3]}, "보건관리자 교육수료증 미확인"),
    (15, {"특별교육 이수": [1], "시험지": [2]}, "현장 맞춤 교안 미확인"),
    (16, {"수의계약 및 선정": [1,4]}, "적격수급 평가표 미확인"),
    (20, {"화재 대응 훈련 및 사후 조치": [1,2,3,4,6]}, "대응 절차 미확인"),
])
def test_only_missing_criteria_on_partial_credit(cases, n, facts, expected):
    result = assess(cases, n, facts)
    assert result["reason"] == expected
    assert 0 < result["score"] < result["max_score"]


@pytest.mark.parametrize("comment", [
    "회사명 표기에 씨엔비/세앤비 등 사소한 차이가 있으나 점수 판정에는 영향이 없습니다.",
    "상호가 다르게 보이지만 평가에 영향을 주지 않습니다.",
    "직인 일부가 흐리지만 최종 판정에 영향을 미치지 않음.",
    "일련번호 오독은 감점 사유가 아닙니다.",
    "업체명 표기 차이는 점수와 무관합니다.",
])
def test_old_result_display_only_hides_irrelevant_comments(comment):
    from contract_evaluation import _display_result
    why = "수검률 82.50%로 기준 미달"
    row = dict(reason=why + ". " + comment, missing_requirements=[why, comment],
               satisfied_requirements=[comment], evidence=[dict(file_id="2", location="슬라이드 1",
                                                               evidence_summary=comment)])
    out = _display_result(row)
    assert out["reason"] == why and not out["missing_requirements"]
    assert not out["satisfied_requirements"] and out["evidence"][0]["evidence_summary"] == ""
    assert out["evidence"][0]["location"] == "슬라이드 1"
    assert row["evidence"][0]["evidence_summary"] == comment


def test_real_deduction_and_technical_error_survive():
    from contract_evaluation import _score_text
    assert _score_text("교육일지 미제출 (상호 차이는 평가에 영향 없음)") == "교육일지 미제출"
    assert _score_text("표기 차이는 판정에 영향이 없으나 훈련 기록 미제출") == "훈련 기록 미제출"
    for why in ("사업자번호 불일치", "직책과 점검자 불일치", "판정에 영향을 주는 누락", "필수 근거 판독 실패"):
        assert _score_text(why) == why


def test_stored_scores_hide_old_provisional_phrases_without_losing_errors():
    from contract_evaluation import _display_result
    prefix = "일부 판독 실패 · 확인된 자료 기준 잠정 점수"
    row = _display_result(dict(reason=prefix + " · 적용 배점 100 · 총 감점 5점",
                               satisfied_requirements=[prefix, "R2 실시규정 · 적합"],
                               missing_requirements=["파일 판독 실패 (ReadTimeout)"]))
    assert row["reason"] == "적용 배점 100 · 총 감점 5점"
    assert row["satisfied_requirements"] == ["R2 실시규정 · 적합"]
    assert row["missing_requirements"] == ["파일 판독 실패 (ReadTimeout)"]
    for suffix in (" · 잠정 점수", " · 대상 여부 미확정, 대상 가정 잠정 점수", " · 확인된 자료 기준 잠정 점수"):
        assert _display_result(dict(reason="교육시간 부족" + suffix))["reason"] == "교육시간 부족"


def test_extra_source_before_deduction(cases):
    docs = {"화재 시나리오":[1], "대피훈련 결과":[7]}
    result = grade(cases, 20, [unit("화재 시나리오")], Facts(docs),
                   _supplement=lambda: iter([unit("대피훈련 결과", file_id="b")]))
    assert result["score"] == 1
    assert {r["file_id"] for r in result["evidence"]} == {"1", "b"}


def test_risk_controlled_partial_exemption_and_cross_file_links(cases):
    rows = [unit("작업A 이행사진",kind="image",preview="preview.png"),
            unit("작업A 이행점검",file_id="log"),unit("위험성평가 실시규정",file_id="rule")]
    tags = {"작업A 이행사진":dict(observed=["R8.1"],role="photo",work="작업A"),
            "작업A 이행점검":dict(observed=["R8.2"],role="inspection",work="작업A"),
            "위험성평가 실시규정":dict(observed=["R2.1"])}
    opts = dict(_r10_scope=lambda: ("not_applicable", "하도사 비대상", [dict(file_id="f")]))
    result = grade(cases,9,rows,Facts(tags),**opts)
    assert result["score"] == Decimal("17.5") * 15 / 90
    assert "R8 개선대책 현장 이행조치 · 적합" in result["satisfied_requirements"]
    rows[1]["text"] = "작업B 이행점검"
    tags["작업B 이행점검"] = dict(tags["작업A 이행점검"],work="작업B")
    assert grade(cases,9,rows,Facts(tags),**opts)["score"] == Decimal("10") * 15 / 90


def test_all_risk_facts_and_no_implicit_credit(cases):
    codes = [f"{k}.{i+1}" for k, labels in risk_facts.FIELDS.items() for i in range(len(labels)) if k != "R8"]
    tags = {"전체 사실 합성":dict(observed=codes),
            "작업A 사진":dict(role="photo",work="작업A",observed=["R8.1"]),
            "작업A 점검":dict(role="inspection",work="작업A",observed=["R8.2"])}
    rows = [unit(q,i,kind="image",preview="p") for i,q in enumerate(tags,1)]
    assert grade(cases,9,rows,Facts(tags))["score"] == 15
    assert assess(cases,9,{"판단 불충분":dict(observed=[],checks=["R1"])})["score"] == 0
    assert assess(cases,9,{"형식 오류":dict(grade="pass")})["score"] is None


@pytest.mark.parametrize("n", [9,13,20])
def test_no_deduction_on_failed_read(cases, n):
    result = grade(cases,n,[unit("원본")],Facts({},broken=True))
    assert result["status"] == "review_required" and result["score"] is None
    docs = {"a":dict(counts={"ok":5},extracted_char_count=120,montage={"skipped":2},sampled=True)}
    assert not incomplete_for(key(n),docs,{"a":[key(n)]})
    docs["a"]["counts"]["failed"] = 1
    assert incomplete_for(key(n),docs,{"a":[key(n)]})


def test_applicable_role_only(cases):
    cfg, sheet = cases
    tags = {"안전관리자 선임증": [1], "안전관리자 수료증": [2]}
    result = evaluate_item(sheet[key(8)], [unit(q,i) for i,q in enumerate(tags)], Facts(tags), cfg, 16000, False,
                           metadata=dict(legal_scope="안전관리자 대상, 보건관리자 비대상"))
    assert result["score"] == 1


def test_worker_only_uses_observations(monkeypatch, tmp_path, cases):
    run, _, saved, _ = setup_run(monkeypatch,tmp_path,cases,[
        ("비상대응.pdf",["화재 시나리오"]),
        ("신규채용교육.pdf",["신규채용교육 2026년 8시간 이수"]),
        ("위험성평가표.pdf",["작업A 개선대책"]),
        ("법적대상여부확인서.pdf",["하도사 비대상"]),
    ], [9,13,20], model=Facts({"화재 시나리오":[1], "신규채용교육 2026년 8시간 이수":[1],
                              "작업A 개선대책":dict(observed=["R7.1"])}))
    run()
    assert saved[key(20)]["score"] == 0
    assert saved[key(13)]["score"] == 1
    assert saved[key(9)]["score"] == Decimal("1.25"), saved[key(9)]
