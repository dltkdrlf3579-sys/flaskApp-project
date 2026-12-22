"""Exercise the real manual and evidence path with controlled model responses."""
import json
from configparser import ConfigParser

import pytest

from contract_evaluation_ai.applicability import item_scope, read_declaration
from contract_evaluation_ai.clients import InternalContractLlmClient
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.key_fields import FIELDS
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.run_store import _snapshot_settings


SAMPLES = {
    1: "A ISO 45001 유효기간 2025-01-01 ~ 2028-01-01",
    2: "생명과 안전 우선, 위험 통제 인력과 예산 지원, 공급자도 수칙 적용",
    3: "예산과 인력, 법규, TBM 실시율, 위험성평가, 경영자 검토 계획",
    4: "대표이사 결재 서명 및 이행 실적",
    5: "A 안전보건 조직도 책임자 및 관리감독자",
    6: "안전보건관리책임자 선임증 및 교육수료증",
    7: "관리감독자 선임증 및 교육이수증",
    8: "안전관리자 선임증 및 수료증",
    9: "위험성평가 교육 참여와 점검결과, 감소대책 현장사진",
    10: "조직도 안전보건관리책임자 시험자A, 현장점검일지 점검자 시험자A",
    11: "관리감독자 현장점검일지 2026-12-01",
    13: "신규 입사자 이수자 명단, 채점된 답안 및 작업별 교안",
    14: "정기교육 대상 3인 전원 교육 이수 시간 기록",
    15: "특별교육 제4호 대상 전원 이수, 채점 답안과 현장 교안",
    16: "수의계약 하도사 명단 및 선정 평가 기록",
    17: "도급 협의체 회의록 및 합동점검 실적",
    18: "2025년 일반검진 대상 20인 수검 20인",
    19: "소음 작업 대상자 특수건강검진 실시",
    20: "화재 시나리오 대피훈련 기록 연락체계 역할 및 후속조치",
    21: "비상연락망 소속별 담당자와 전화번호",
    23: "최근 3년 연도별 재해율 모두 동종 평균 미만, 사망 없음",
}


@pytest.fixture(scope="module")
def sheet():
    settings = _snapshot_settings(ConfigParser())
    items = parse_active_manual_items(settings["manual_text"], include_fixed_na=True)
    assert len(items) == 25
    return settings, {i["item_id"]: i for i in items}


@pytest.mark.parametrize("number", range(1, 26))
def test_each_sheet_row(number, sheet, tmp_path, monkeypatch):
    settings, items = sheet
    key = f"EHS-{number:02d}"
    item = items[key]
    if number in (12, 22, 24, 25):
        assert item["fixed_na"] and key not in FIELDS
        return
    assert key in FIELDS and not item.get("evidence_only")
    client = object.__new__(InternalContractLlmClient)
    picture = tmp_path / "sample.png"
    picture.write_bytes(b"mock")
    reason = "성명 흐림" if number in (6, 7, 8) else "하단 직인 및 문서번호 흐림"

    def respond(system, payload, *args):
        if isinstance(payload, list):
            return dict(text=SAMPLES[number], unreadable=True, unreadable_reason=reason)
        if system.startswith("R"):
            return dict(grade="pass", sources=["0", "1"], reason="실적 확인")
        if key in system:
            assert FIELDS[key] in system
            text = json.loads(payload)[0]["text"]
            roles = ["inspection", "photo"] if number == 9 else ["other"]
            return dict(facts=[dict(source=0, quote=text, role=role,
                                    work="" if number == 9 else "해당 없음") for role in roles])
        assert FIELDS[key] in payload and SAMPLES[number] in payload
        return dict(item_id=key, status="scored", score=str(item["max_score"]),
                    organization_person="시험자A", inspector_person="시험자A",
                    reason="핵심값 확인", evidence=[dict(file_id=0)],
                    certificates=[dict(system="ISO 45001", expiry_text="2028-01-01", file_id=0)])

    monkeypatch.setattr(client, "_invoke_json", respond)
    read = client.analyze(picture, picture.name, "image/png", {})
    assert read["status"] == "ok"
    if number in (6, 7, 8):
        assert "성명 흐림" in read["markdown"]
    row = dict(file_id="A", file_name="첨부.pdf", unit_key="1", location="1쪽",
               preview="sample.png", kind="image", text=read["markdown"])
    result = evaluate_item(item, [row], client, settings, 16000, True,
                           metadata={"assessment_date": "2026-12-16"})
    assert result["status"] == "scored" and result["score"] == item["max_score"], result
    assert result["evidence"][0]["file_id"] == "A"


def test_bad_declaration_row_does_not_discard_other_decisions(tmp_path):
    body = "법적 대상 여부 확인서\n하도사 비 대상\n특별안전보건교육 대상 제4호\n특수건강검진 비대상"
    path = tmp_path / "form.jsonl"
    path.write_text(json.dumps(dict(status="ok", unit_key="1", kind="image",
                                    text=body, location="1쪽")), encoding="utf-8")

    class Reader:
        def read_facts(self, *args):
            return dict(rows=[
                None, dict(row=1, id="missing"),
                dict(row="5", id=0, quote="하도사 비대상", selection="비대상", state="no"),
                dict(row=4, id=0, quote="특별안전보건교육 대상 제4호", selection="대상",
                     training_numbers_text="제4호", state="yes"),
                dict(row=6, id=0, quote="특수건강검진 비대상", selection="대상", state="yes"),
            ])

    rows = read_declaration([dict(file_id="1", file_name="form", extracted_text_path=path)],
                            Reader(), "test", 16000, {})
    assert item_scope("EHS-16", rows)[0] == item_scope("EHS-17", rows)[0] == "not_applicable"
    assert "제4호" in item_scope("EHS-15", rows)[1]
    # The literal single choice beats a model that copied only '대상' from '비대상'.
    assert item_scope("EHS-19", rows)[0] == "not_applicable"


def test_same_page_mark_resolves_printed_choices_but_not_conflicts():
    page = dict(file_id="1", location="1쪽")
    entries = [("unclear", (), dict(page, unit_key="text")), ("no", (), dict(page, unit_key="image"))]
    assert item_scope("EHS-06", {1: entries})[0] == "not_applicable"
    entries.append(("yes", (), dict(page, unit_key="other")))
    assert item_scope("EHS-06", {1: entries})[0] == "review_required"


@pytest.mark.parametrize("reason", ["선임일자 및 문서번호 흐림", "직책 판독 불가", "서명 유무 불명확"])
def test_core_fields_still_flagged(reason):
    from contract_evaluation_ai.key_fields import incidental_blur
    assert not incidental_blur("관리감독자 선임증", reason)
