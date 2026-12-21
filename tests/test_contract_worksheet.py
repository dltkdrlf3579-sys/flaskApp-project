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


@pytest.mark.parametrize("n, records, score", [
    (1, {CERT: []}, 5),
    (2, {"근로자의 생명과 안전 우선": [1], "위험 제거에 자원 지원": [2]}, 0),
    (3, {"목표 위험성평가 연 1회": [1], "목표 TBM 매일": [2], "안전보건 예산 집행 100%": [3]}, 0),
    (4, {"결재 서명": [1], "점검 항목 Y/N": [3]}, 1),
    (5, {"환경안전 조직도 관리감독자": [1]}, 1),
    (6, {"책임자 선임증 성명: 시험가": [1]}, 0.5),
    (7, {"관리감독자 선임증": [1], "관리감독자 교육 수료증 성명 흐림": [2]}, 1),
    (8, {"안전관리자 선임증": [1], "안전관리자 수료증": [2]}, 0.5),
    (10, {"조직도 안전보건관리책임자 시험가": [1], "현장점검일지 점검자 시험가": [2]}, 1),
    (11, {"관리감독자 현장점검일지 점검일 2026-10-11 점검결과 적합": []}, 3),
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
