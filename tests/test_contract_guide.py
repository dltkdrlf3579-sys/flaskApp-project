"""Synthetic submissions. No company files, credentials or live model calls."""
from configparser import ConfigParser
import json

import pytest
from requests.exceptions import ReadTimeout

from contract_evaluation_ai import routing
from contract_evaluation_ai.aggregation import decide, resolve
from contract_evaluation_ai.applicability import read_declaration, item_scope
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.guide import DOCUMENTS, SEPARATE, guide_ids
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.run_store import RunOwnershipLost, _snapshot_settings


NAMES = {
    1: "2 안전보건경영시스템 인증서", 2: "3.1. 안전보건 경영방침", 3: "3-2 안전보건목표 및 추진계획",
    4: "4 경영책임자의 안전보건 의무 이행 여부", 5: "5-1 환경안전조직도",
    6: "5-2 안전보건관리책임자 선임증", 7: "5-3 관리감독자 교육수료증",
    8: "5-4 안전·보건관리자 선임계", 9: "6 위험성평가 결과서",
    10: "7-1 안전보건관리책임자 현장점검일지", 11: "7-2 관리감독자 현장점검일지",
    13: "8-1 신규채용자 안전보건교육 일지", 14: "8-2 정기안전보건교육",
    15: "8-3 특별안전보건교육 교안", 16: "9-1 하도사리스트", 17: "9-3 도급협의체 회의록",
    18: "10-1 일반건강검진", 19: "10-2 특수건강진단 결과표", 20: "11-2 비상대피훈련교육 및 결과보고서",
    21: "11-3 비상 연락망", 23: "12 산업재해율 확인서",
}


@pytest.fixture(scope="module")
def manual():
    settings = _snapshot_settings(ConfigParser())
    settings["execution_mode"] = "internal"
    items = parse_active_manual_items(settings["manual_text"], include_fixed_na=True)
    return settings, {int(i["item_id"][-2:]): i for i in items}


def unit(text, n=1, **kwargs):
    return dict(dict(file_id="1", file_name="첨부.pdf", location=f"{n}쪽", unit_key=f"page-{n}-body-0",
                     kind="text", text=text, status="ok"), **kwargs)


class Stub:
    mode = "internal"

    def __init__(self):
        self.calls = []
        self.scores = []

    def route_sources(self, prompt, payload):
        raise ReadTimeout("simulated")

    def read_facts(self, prompt, payload):
        rows = json.loads(payload)
        self.calls.append(rows)
        if "시간초과" in payload:
            raise ReadTimeout()
        if "응답누락" in payload:
            return {}
        return dict(facts=[dict(source=r["source"], quote=r["text"], role="other") for r in rows])

    def score_item(self, item, metadata, sources, prompt):
        self.scores.append(sources)
        return dict(item_id=item["item_id"], score=item["max_score"], status="scored", reason="확인",
                    evidence=[dict(file_id=r["file_id"]) for r in sources])


def manifest(folder, model, settings, idx, name, texts):
    p = folder / f"{idx}.jsonl"
    p.write_text("\n".join(json.dumps(unit(text, n)) for n, text in enumerate(texts, 1)), encoding="utf-8")
    doc = dict(file_name=name, file_id=str(idx), extracted_text_path=str(p))
    hints = routing.filename_candidates(model, [dict(id=idx, file_name=name)], settings["routing_prompt"], 16000)
    routing.index_document(model, doc, hints[str(idx)], [], settings, 16000)
    return doc


def grade(manual, number, rows, model, incomplete=False, **kw):
    return evaluate_item(manual[1][number], rows, model, dict(manual[0], **kw), 16000, incomplete,
                         metadata=dict(company_name="가상시험기연(주)", assessment_date="2026-12-17"))


@pytest.mark.parametrize("number", range(1, 26))
def test_guide_and_sheet_match(manual, number):
    key = f"EHS-{number:02d}"
    item = manual[1][number]
    if number in (12, 22, 24, 25):
        assert key in SEPARATE and item["fixed_na"] and number not in DOCUMENTS
        assert not list(routing.item_records([{}], key, secondary=True))
    else:
        assert key in guide_ids(NAMES[number]) and number in DOCUMENTS and not item.get("fixed_na")
        assert key not in guide_ids(f"{number}.pdf")


def test_35_files_and_merged_pdf_only_send_primary_to_scoring(tmp_path, manual):
    model = Stub()
    docs = [manifest(tmp_path, model, manual[0], n, title + ".pdf", [title]) for n, title in NAMES.items()]
    docs.extend(manifest(tmp_path, model, manual[0], n, f"첨부{n}.pdf", ["미분류"])
                for n in range(30, 43))
    docs.append(manifest(tmp_path, model, manual[0], 50, "첨부50.pdf",
                         ["안전보건경영방침", "환경안전 조직도", "특수건강진단 결과표"]))
    assert len(docs) == 35
    for n in (2, 4, 5, 19):
        key = f"EHS-{n:02d}"
        result = grade(manual, n, routing.item_records(docs, key), model,
                       _supplement=lambda: routing.item_records(docs, key, secondary=True))
        assert result["status"] == "scored"
        assert [e["file_id"] for e in result["evidence"]] == ([str(n)] if n == 4 else [str(n), "50"])
    assert len(model.calls) == 4
    assert all("미분류" not in str(r) for r in model.calls)


def test_secondary_search_keeps_primary_and_does_not_extract_twice(manual):
    class More(Stub):
        def score_item(self, *args):
            answer = super().score_item(*args)
            if len(self.scores) == 1:
                answer.update(status="review_required", score=None)
            return answer
    model = More()
    result = grade(manual, 4, [unit("상반기")], model, _supplement=lambda: [unit("하반기", 2)])
    assert [r["text"] for batch in model.calls for r in batch] == ["상반기", "하반기"]
    assert len(model.scores) == 2 and result["score"] == 3 and len(result["evidence"]) == 2


def test_renamed_roster_preserves_22_pages_without_spreading_to_other_items(tmp_path, manual):
    model = Stub()
    pages = ["신규채용자 안전보건교육"] + [f"수강생 {n} 이수" for n in range(2, 23)]
    doc = manifest(tmp_path, model, manual[0], 1, "첨부01.pdf", pages)
    assert [r["text"] for r in routing.item_records([doc], "EHS-13")] == pages
    assert not list(routing.item_records([doc], "EHS-14"))
    assert not list(routing.item_records([doc], "EHS-01"))


def test_explicit_new_certificate_makes_extra_lookup_unnecessary(manual):
    def lookup():
        pytest.fail("이미 유효한 인증서 확인")
    result = grade(manual, 1, [unit("ISO45001 유효기간 2028-10-28")], Stub(), _supplement=lookup)
    assert result["score"] == 5
    result = grade(manual, 1, [unit("ISO45001 만료일 2024-10-28")], Stub(),
                   _supplement=lambda: [unit("KOSHA-MS 만료일 2028-11-10", 2)])
    assert result["score"] == 5 and "KOSHA-MS" in result["reason"]


def test_issue_date_and_wrong_expiry_never_award_points(manual):
    class Misread(Stub):
        def score_item(self, *args):
            return dict(super().score_item(*args), certificates=[
                dict(system="ISO45001", expiry_text="2028-12-01", file_id="0")])
    for label in ("ISO45001 최초인증일 2028-12-01", "ISO45001 만료일자 불명"):
        assert grade(manual, 1, [unit(label)], Misread())["score"] is None


@pytest.mark.parametrize("number,count,failed", [(2, 12, 1), (4, 20, 2), (5, 12, 1)])
@pytest.mark.parametrize("fault", ["시간초과", "응답누락"])
def test_reported_failures(manual, number, count, failed, fault):
    class LengthLimited(Stub):
        def read_facts(self, prompt, payload):
            # Long records exceed the gateway limit when combined with other pages.
            if len(json.loads(payload)) > 1 and len(payload.encode()) > 5900:
                raise ValueError("maximum context length")
            return super().read_facts(prompt, payload)

    model = LengthLimited()
    rows = [unit(f"정상 {i}", i) for i in range(count)]
    rows += [unit(fault + "x"*5900, i+count) for i in range(failed)]
    result = grade(manual, number, rows, model)
    assert result["score"] == manual[1][number]["max_score"]
    assert len(result["evidence"]) == count and len(model.scores) == 1
    assert len(result["missing_requirements"]) == failed
    assert all(("ReadTimeout" if fault == "시간초과" else "ValueError") in e
               for e in result["missing_requirements"])


def test_timeout_does_not_resubmit_parts_or_invent_a_score(manual):
    rows = [unit("서명"), unit("시간초과", 2), unit("실적", 3)]
    model = Stub()
    result = grade(manual, 4, rows, model, _inventory_complete=True)
    assert len(model.calls) == 1 and len(model.calls[0]) == 3
    assert result["score"] is None and not model.scores
    assert result["status"] == "review_required" and "ReadTimeout" in result["reason"]


def test_split_bad_unit_and_no_unsupported_deduction(manual):
    class SinglePage(Stub):
        def read_facts(self, prompt, payload):
            if len(json.loads(payload)) > 1:
                raise ValueError("context_length")
            return super().read_facts(prompt, payload)

    rows = [unit("서명"), unit("시간초과", 2), unit("실적", 3)]
    result = grade(manual, 4, rows, SinglePage())
    assert [e["location"] for e in result["evidence"]] == ["1쪽", "3쪽"]
    model = Stub()
    assert grade(manual, 4, [rows[1]], model)["score"] is None and not model.scores

    class Zero(SinglePage):
        def score_item(self, *args):
            return dict(super().score_item(*args), score=0)
    assert grade(manual, 4, rows, Zero())["score"] is None


@pytest.mark.parametrize("fault", [RunOwnershipLost(), RuntimeError()])
def test_stop_on_worker_loss_and_auth(manual, fault):
    class Stop(Stub):
        def read_facts(self, *a):
            fault.status_code = 403
            raise fault
    with pytest.raises(type(fault)):
        grade(manual, 2, [unit("문서1"), unit("문서2", 2)], Stop())


@pytest.mark.parametrize("system", ["ISO 45001:2018", "KOSHA-MS"])
@pytest.mark.parametrize("dates,score", [
    ("만료일 2026년 12월 16일", 0), ("유효기간 : 2026-12-17", 5),
    ("인증기간 2026.01.01 ~ 2028.10.27", 5), ("유효기간 2027-10-01 ~ 2028-10-01", 0),
])
def test_certificate_no_holder_check_or_second_call(manual, system, dates, score):
    model = Stub()
    text = f"인증조직: 가상시험기업(주) {system} 최초발급일 2020-01-01 {dates}"
    result = grade(manual, 1, [unit(text)], model)
    assert result["score"] == score and "만료기한" in result["reason"]
    assert "2020" not in result["reason"] and not model.calls and not model.scores


def test_missing_unreadable_renewal_and_sample_certificates(manual):
    def check(rows, limited=False):
        return grade(manual, 1, rows, Stub(), limited, _inventory_complete=True)
    assert check([])["score"] == 0
    assert check([], True)["score"] is None
    assert check([unit("ISO45001 유효기간 미상")])["score"] is None
    assert check([unit("ISO45001 유효기간 2025-01-01 ~ 판독 불가")])["score"] is None
    assert check([unit("ISO45001 최초 인증일 2025-01-01")])["score"] is None
    old = unit("ISO45001 유효기간 2024-05-01")
    new = unit("ISO45001 만료일 2028-10-27", 2)
    assert check([old], True)["score"] is None
    assert check([old, dict(new, reference_only=True)])["score"] == 0
    assert check([old, dict(new, file_name="인증서 작성예시.pdf")])["score"] == 0
    result = check([old, new], True)
    assert result["score"] == 5 and [e["location"] for e in result["evidence"]] == ["2쪽"]


def test_partly_failed_reduction_preserves_raw_sources():
    class Summary(Stub):
        def read_facts(self, instruction, payload):
            rows = json.loads(payload)
            if "fail" in payload:
                raise ReadTimeout()
            return dict(summary="인용", sources=[r["file_id"] for r in rows])
    rows = [dict(file_id=str(n), evidence_summary="A"*380) for n in range(11)]
    rows[-1]["evidence_summary"] += "fail"
    data, packets = decide(Summary(), rows, budget=4000, limit=16000, focus="방침",
                           final=lambda data, reduced: data)
    assert "fail" in str(data) and len(data) < len(rows)
    assert resolve([r["file_id"] for r in data], packets) == tuple(str(n) for n in range(11))


def test_declaration_partial_error_keeps_other_rows(tmp_path, manual):
    class Form(Stub):
        def read_facts(self, instruction, payload):
            if "시간초과" in payload:
                raise ReadTimeout()
            return dict(rows=[dict(row=5, id="0", state="no", selection="비대상", quote="하도사 비대상")])
    model = Form()
    doc = manifest(tmp_path, model, manual[0], 1, "법적 대상 여부 확인서.pdf", ["하도사 비대상", "시간초과"])
    rows = read_declaration([doc], model, "확인", 16000, {})
    for key in ("EHS-16", "EHS-17", "EHS-09:R10"):
        assert item_scope(key, rows)[0] == "not_applicable"
    assert item_scope("EHS-19", rows)[0] == "review_required"
