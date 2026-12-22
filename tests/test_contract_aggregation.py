"""Real worksheet and bounded scoring pipeline, with deterministic gateway replies."""
from configparser import ConfigParser
import json

import pytest

from contract_evaluation_ai.aggregation import decide, resolve, size, wire
from contract_evaluation_ai.applicability import RISK_SUBCONTRACT, item_scope, read_declaration
from contract_evaluation_ai.assessment_documents import evidence_records
from contract_evaluation_ai.cross_checks import training_report
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.routing import item_records
from contract_evaluation_ai.run_store import RunOwnershipLost, _snapshot_settings


@pytest.fixture(scope="module")
def sheet():
    settings = _snapshot_settings(ConfigParser())
    settings["execution_mode"] = "internal"
    items = parse_active_manual_items(settings["manual_text"])
    return settings, {int(i["item_id"][-2:]): i for i in items}


def row(i, text, **extra):
    return dict(dict(file_id="1", file_name="첨부.pdf", unit_key=f"page-{i}-body-0",
                     location=f"{i}쪽", text=text, kind="text"), **extra)


class Model:
    mode = "internal"
    failure = None
    verdict = {}

    def __init__(self):
        self.reduced = self.levels = self.grades = 0
        self.risk = []
        self.seen = set()

    def read_facts(self, instruction, payload):
        assert len((instruction + payload).encode()) <= 16000
        rows = json.loads(payload)
        if instruction.startswith("부분 근거 통합"):
            self.reduced += 1
            assert "참고용" not in payload
            key = "id" if "id" in rows[0] else "file_id"
            if self.failure == "unknown":
                return dict(summary="실적", sources=["invalid"])
            if self.failure == "cancel":
                raise RunOwnershipLost()
            if self.failure == "timeout":
                raise TimeoutError()
            if self.failure == "overflow" and len(rows) > 30:
                raise ValueError("context_length")
            self.seen.update(r.get("location") for r in rows)
            self.levels += int("location" not in rows[0])
            text = "원문 요약" + (" · 마지막예외" if "마지막예외" in payload else "")
            return dict(summary=text + "가" * 100, sources=[r[key] for r in rows])
        if instruction.startswith("R"):
            key = instruction.split()[0]
            self.risk.append(key)
            return dict(grade="pass", reason="원본 확인", sources=[r["id"] for r in rows])
        facts = []
        for r in rows:
            if self.failure == "empty":
                continue
            f = dict(source=r["source"], role="photo" if r["kind"] == "image" else "inspection",
                     quote=r["text"])
            if r["text"].startswith("대상"):
                state, person, day, hours = r["text"].split("|")[:4]
                e = dict(person=person, date=day, course="신규", session="1회", hours=hours)
                f["training"] = [dict(e, state="대상"), dict(e, state="이수")]
            if r["text"].startswith("작업"):
                f["work"] = r["text"].split()[0]
            facts.append(f)
        return dict(facts=facts)

    def score_item(self, item, metadata, sources, prompt):
        assert size(sources) + len((prompt + item["manual_text"]).encode()) + size(metadata) <= 16000
        self.grades += 1
        if self.failure == "retry" and self.grades == 1:
            raise ValueError("maximum context length")
        self.last = wire(sources)
        self.prompt = prompt
        answer = dict(item_id=item["item_id"], status="scored", score=item["max_score"],
                      reason="확인", evidence=[dict(file_id=r["file_id"]) for r in sources],
                      organization_person="가상인", inspector_person="가상인",
                      certificates=[dict(file_id=sources[0]["file_id"], system="ISO45001",
                                         expiry_text="2028-10-28")])
        answer.update(self.verdict)
        return answer


def grade(sheet, n, model, rows, incomplete=False, **settings):
    config, items = sheet
    return evaluate_item(items[n], rows, model, dict(config, **settings), 16000, incomplete,
                         metadata=dict(assessment_date="2026-12-01", company_name="예시(주)"))


@pytest.mark.parametrize("n", sorted(set(range(1, 26)) - {9, 12, 22, 24, 25}))
def test_all_active_ordinary_items_full_lineage(sheet, n):
    m = Model()
    rows = [row(i, f"ISO45001 2028-10-28 조직도 안전보건관리책임자 가상인 점검일지 {i} " + "증빙" * 40)
            for i in range(100)]
    rows.insert(3, row(200, "참고용", reference_only=True))
    rows[-1]["text"] += " 마지막예외"
    result = grade(sheet, n, m, rows)
    assert m.reduced >= 2 and m.grades == 1 and "마지막예외" in m.last
    assert result["status"] == "scored", result["reason"]
    assert [e["location"] for e in result["evidence"]] == [f"{i}쪽" for i in range(100)]
    assert result["score"] == sheet[1][n]["max_score"]


def test_new_hires_22_pages_42_candidates_three_examples(sheet):
    m = Model()
    rows = [row(i, f"대상|U{i}|2026-01-02|8시간|신규 1회 이수 " + "교육" * 32) for i in range(22)]
    rows += [dict(r, kind="image", unit_key="scan" + r["unit_key"], text=r["text"] + " 스캔") for r in rows[:20]]
    rows += [row(i, "참고용", reference_only=True) for i in range(3)]
    result = grade(sheet, 13, m, rows)
    assert result["score"] == 3 and len(result["evidence"]) == 42
    assert m.grades == 1 and m.reduced and "이수 22건" in m.prompt
    rows[22]["text"] = rows[22]["text"].replace("8시간", "4시간")
    conflict = grade(sheet, 13, Model(), rows)
    assert conflict["score"] is None and "상충 1건" in conflict["reason"]


def test_multilevel_dynamic_limit_last_exception(sheet):
    m = Model()
    m.failure = "overflow"
    rows = [row(i, f"{i} " + '긴"본문\n' * 25) for i in range(1400)]
    rows[-1]["text"] += "마지막예외"
    result = grade(sheet, 2, m, rows)
    assert result["score"] == 1 and m.levels > 0 and m.grades == 1
    assert "마지막예외" in m.last and len(result["evidence"]) == 1400


@pytest.mark.parametrize("failure", ["unknown", "timeout", "cancel"])
def test_failed_reduction_cannot_award_points(sheet, failure):
    m = Model()
    m.failure = failure
    rows = [row(i, "근거" * 100) for i in range(60)]
    if failure == "cancel":
        with pytest.raises(RunOwnershipLost):
            grade(sheet, 5, m, rows)
    else:
        result = grade(sheet, 5, m, rows)
        assert result["score"] is None and len(result["evidence"]) == 60 and m.grades == 0
        assert "묶음" in result["reason"]


def test_single_oversize_source_and_lower_gateway_limit(sheet):
    m = Model()
    rows = [dict(file_id="7", evidence_summary="표\n" * 20000 + "마지막예외")]
    answer, packets = decide(m, rows, budget=8000, limit=16000, focus="기준",
                             final=lambda data, reduced: data)
    assert "마지막예외" in wire(answer)
    assert resolve([p["file_id"] for p in answer], packets) == ("7",)
    m.failure = "retry"
    result = grade(sheet, 2, m, [row(i, "증빙" * 20) for i in range(30)])
    assert result["score"] == 1 and m.grades == 2 and len(result["evidence"]) == 30


def test_risk_all_checks_reduced_and_restart(sheet, tmp_path):
    m = Model()
    rows = [row(i, "작업A " + "이행 기록" * 24) for i in range(110)]
    rows[-1].update(kind="image", preview="picture.png")
    progress = []
    options = dict(_risk_workers=2, _risk_progress=lambda *args: progress.append(args),
                   _risk_cache=(tmp_path, 7))
    result = grade(sheet, 9, m, rows, **options)
    assert result["score"] == 15 and len(m.risk) == 10 and m.reduced >= 20
    assert progress[-1][1:] == (10, 10)
    assert len(list(tmp_path.glob(".risk-*.json"))) == 10
    assert grade(sheet, 9, m, rows, **options)["score"] == 15 and len(m.risk) == 10
    rows[-1]["text"] = "작업B 사진"
    bad = grade(sheet, 9, m, rows, **options)
    assert bad["score"] == 15 and "R8" in bad["missing_requirements"][0]
    assert "감점 미적용" in bad["satisfied_requirements"][7]


def test_full_search_only_zero_and_misroute(sheet, tmp_path):
    m = Model()
    m.failure = "empty"
    manifest = tmp_path / "manifest"
    manifest.write_text(wire(dict(row(1, "기타 순찰 서류"), status="ok")), encoding="utf-8")
    doc = dict(file_name="파일", file_id="1", extracted_text_path=manifest,
               unit_routes={"page-1-body-0": ["EHS-03"]}, secondary_routes={"page-1-body-0": ["EHS-11"]})
    assert not list(item_records([doc], "EHS-11"))
    rows = list(item_records([doc], "EHS-11", secondary=True))
    assert len(rows) == 1
    assert grade(sheet, 11, m, rows, _full_search_files=1)["score"] == 0
    assert grade(sheet, 11, m, rows, True, _full_search_files=1)["score"] is None
    assert grade(sheet, 11, m, rows, _full_search_files=2)["score"] is None
    assert grade(sheet, 13, m, rows, _full_search_files=1)["score"] is None


def test_identity_and_delegation_fail_closed(sheet):
    m = Model()
    m.verdict = dict(score=0, organization_person="없는사람", reason="없는사람 불일치")
    got = grade(sheet, 10, m, [row(1, "총괄책임자 위임장"), row(2, "점검일지")])
    assert got["score"] is None and "위임" in got["reason"] and "없는사람" not in got["reason"]
    doc = row(1, "인증조직: (주)예시 ISO45001 2028-10-28")
    assert grade(sheet, 1, Model(), [doc])["score"] == 5
    mismatch = grade(sheet, 1, Model(), [doc, dict(doc, text="인증조직: 예서(주) ISO45001 2028-10-28")])
    assert mismatch["score"] == 5 and "2028-10-28" in mismatch["reason"]


def test_many_unassigned_risk_records_classified_once(sheet):
    class Router(Model):
        assigned = 0

        def route_sources(self, instruction, payload):
            entries = json.loads(payload)
            self.assigned += len(entries)
            return dict(routes=[dict(id=e["id"], checks=[f"R{int(e['id']) % 10 + 1}"]) for e in entries])

    m = Router()
    rows = [row(i, "작업A " + "기록" * 30) for i in range(100)]
    rows[7].update(kind="image", preview="photo.png")
    result = grade(sheet, 9, m, rows)
    assert result["score"] == 15 and m.assigned == 100 and len(m.risk) == 10
    assert m.reduced == 0


def test_declaration_gateway_overflow_retains_both_results(tmp_path):
    class Reader:
        def read_facts(self, instruction, payload):
            data = json.loads(payload)
            if len(data) > 1:
                exc = RuntimeError("413")
                exc.status_code = 413
                raise exc
            text = data[0]["text"]
            return dict(rows=[dict(id="0", row=1 if "책임자" in text else 5, quote=text,
                                   selection="비대상", state="no")])

    manifest = tmp_path / "form.jsonl"
    manifest.write_text("\n".join(wire(dict(row(i, text), status="ok")) for i, text in enumerate(
        ("안전보건관리책임자 비대상", "하도사 비대상"))), encoding="utf-8")
    doc = dict(file_name="법적대상여부확인서.pdf", extracted_text_path=manifest, file_id="1")
    result = read_declaration([doc], Reader(), "판정", 16000, {})
    for number in (6, 10, 16, 17):
        assert item_scope(f"EHS-{number:02}", result)[0] == "not_applicable"


def test_header_context_never_becomes_a_quote_or_crosses_a_file(tmp_path):
    docs = []
    for i, texts in enumerate((["항목 | 목표 | 담당", "1. 교육 | 90%", "2. 평가 | 95%", "3. 검토 | 100%"],
                               ["4. 다른 표 | 30%"])):
        manifest = tmp_path / f"{i}.jsonl"
        manifest.write_text("\n".join(wire(dict(row(n, text), status="ok"))
                                      for n, text in enumerate(texts, 1)), encoding="utf-8")
        docs.append(dict(file_name=f"{i}.pdf", file_id=str(i), extracted_text_path=manifest))
    rows = list(evidence_records(docs))
    assert all("1쪽" in r["context"] and "목표" not in r["text"] for r in rows[1:4])
    assert not rows[-1]["context"]


def test_training_roster_missing_last_person_and_separate_sessions():
    facts = [dict(role="other", training=[(f"U{i}", "신규", "", "", "", "대상")]) for i in range(22)]
    facts += [dict(role="other", training=[(f"U{i}", "신규", "11월2일", "1회", "4", "이수")])
              for i in range(21)]
    facts += [facts[-1], dict(role="other", training=[("U2", "신규", "11월2일", "2회", "4", "이수")])]
    report, conflict = training_report(facts)
    assert "이수 미확인 1건" in report and "중복 제거 후 22건" in report and not conflict


def test_extraction_batch_failure_grades_supported_evidence(sheet):
    class Partial(Model):
        def read_facts(self, instruction, payload):
            if "중단" in payload:
                raise TimeoutError()
            return super().read_facts(instruction, payload)

    m = Partial()
    rows = [row(i, "계획" * 50) for i in range(100)] + [row(100, "중단")]
    result = grade(sheet, 3, m, rows)
    assert result["score"] == 1 and result["evidence"] and m.grades == 1
    assert "TimeoutError" in result["missing_requirements"][0]
    assert "중단" not in m.last


@pytest.mark.parametrize("number", sorted(set(range(1, 26)) - {12, 22, 24, 25}))
def test_isolated_failure_does_not_block_an_active_row(sheet, number, monkeypatch):
    # The last record belongs to a separate planned request. A timeout must
    # neither discard the preceding results nor trigger new, smaller requests.
    from contract_evaluation_ai import evidence
    pack = evidence._pack

    def separate_last(records, budget):
        records = list(records)
        yield from pack(records[:-1], budget)
        yield from pack(records[-1:], budget)

    monkeypatch.setattr(evidence, "_pack", separate_last)

    class Partial(Model):
        failed_calls = 0

        def read_facts(self, instruction, payload):
            if "실패영역" in payload:
                self.failed_calls += 1
                raise TimeoutError()
            return super().read_facts(instruction, payload)

    model = Partial()
    good = {
        1: "인증조직: 예서 ISO45001 2028-10-28",
        10: "조직도 안전보건관리책임자 가상인 현장점검일지 가상인",
    }
    rows = risk_records() if number == 9 else [row(1, good.get(number, "필수 사실 확인"))]
    result = grade(sheet, number, model, rows + [row(3, "실패영역")])
    assert model.failed_calls == 1
    assert result["status"] == "scored", result
    assert result["score"] == sheet[1][number]["max_score"]
    assert "TimeoutError" in result["missing_requirements"][0]
    assert not any("실패영역" in e["evidence_summary"] for e in result["evidence"])
    assert len(model.risk) == 10 if number == 9 else model.grades == 1


def test_grading_retry_respects_original_response_ids(sheet):
    m = Model()
    m.verdict = dict(evidence=[dict(file_id="0")])
    result = grade(sheet, 2, m, [row(i, "업체 방침" * 45) for i in range(100)])
    assert m.reduced and result["score"] is None and "근거 ID" in result["reason"]


def test_certificate_holder_is_not_a_grading_gate(sheet):
    model = Model()
    model.verdict = dict(status="review_required", score=None, reason="상호 불일치")
    result = grade(sheet, 1, model, [row(1, "인증조직: 예서(주) ISO45001 2028-10-28")])
    assert result["score"] == 5 and "상호" not in result["reason"]
    assert "company_name" not in model.last


def risk_records():
    return [row(1, "작업A 점검기록"), row(2, "작업A 현장사진", kind="image", preview="p.png")]


@pytest.mark.parametrize("only_risk", [True, False])
@pytest.mark.parametrize("omit_form_row", [False, True])
def test_legal_form_skips_r10_only_and_excludes_its_weight(sheet, tmp_path, monkeypatch, only_risk, omit_form_row):
    from types import SimpleNamespace
    from contract_evaluation_ai import pipeline

    # A literal choice needs no model. A prose answer still goes through it.
    answer = "하도사 비대상" if omit_form_row else "하도사 검토 의견은 비대상"
    class Reader(Model):
        forms = 0

        def read_facts(self, instruction, payload):
            if "평가 업체: " in instruction and "rows" in instruction:
                self.forms += 1
                if omit_form_row:
                    return dict(rows=[])
                return dict(rows=[dict(row=5, state="no", quote=answer, selection="비대상", id="0")])
            response = super().read_facts(instruction, payload)
            for fact in response.get("facts", []):
                fact["observed"] = ["R8.1" if fact["role"] == "photo" else "R8.2"]
            return response

    model = Reader()
    cfg = ConfigParser()
    keys = ["EHS-09"] if only_risk else ["EHS-09", "EHS-16", "EHS-17"]
    settings = dict(sheet[0], selected_ids=keys, routing_prompt="")
    docs = []
    for fid, records in [("1", risk_records()), ("2", [row(3, "법적 대상 여부 확인서\n" + answer)])]:
        manifest = tmp_path / (fid + ".jsonl")
        manifest.write_text("\n".join(wire(dict(r, status="ok")) for r in records), encoding="utf-8")
        docs.append(dict(id=int(fid), file_id=fid, file_name=fid + ".pdf", file_sha256="a" * 64,
                         extracted_text_path=str(manifest), extracted_char_count=40, counts={"ok": 1}))
    results, progress = {}, []
    monkeypatch.setattr(pipeline, "load_contract_ai_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "load_run_inputs", lambda *a: ({}, docs, settings))
    monkeypatch.setattr(pipeline, "create_text_extractor", lambda cfg: SimpleNamespace())
    monkeypatch.setattr(pipeline, "create_llm_client", lambda cfg: model)
    monkeypatch.setattr(pipeline, "image_call_reserver", lambda *a: None)
    monkeypatch.setattr(pipeline, "prepare_document", lambda reader, doc, *a: doc)
    monkeypatch.setattr(pipeline, "_upsert_document_success", lambda *a: None)
    monkeypatch.setattr(pipeline, "_update_progress", lambda *a: progress.append(a[5]))
    monkeypatch.setattr(pipeline, "finish_run", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_save_item_result", lambda j, e, r: results.update({r["item_id"]: r}))
    assert pipeline.run_contract_evaluation_job(7, "sample") == "completed"
    assert model.forms == (0 if omit_form_row else 1) and model.risk == []
    assert any("10/10" in p for p in progress)
    risk = results["EHS-09"]
    # Only R8 is documented. R10 is exempt. The other 75 points are absent.
    assert risk["score"] == 2.5 and "적용 배점 90" in risk["reason"]
    assert "N/A" in risk["satisfied_requirements"][-1] and "하도사 비대상" in risk["satisfied_requirements"][-1]
    assert any(e["file_id"] == "2" and e["condition"].startswith("R10") and e["location"] == "3쪽"
               for e in risk["evidence"])
    assert all(results[k]["status"] == "not_applicable" for k in keys[1:])


@pytest.mark.parametrize("states", [("yes",), ("yes", "no"), ("unclear",)])
def test_r10_conflicting_or_positive_form_never_auto_exempt(sheet, states):
    class Reader(Model):
        def read_facts(self, instruction, payload):
            answer = super().read_facts(instruction, payload)
            if instruction.startswith("R10 "):
                answer["grade"] = "na"
            return answer

    evidence = row(1, "하도사")
    scope = item_scope(RISK_SUBCONTRACT, {5: [(s, (), evidence) for s in states]})
    m = Reader()
    result = grade(sheet, 9, m, risk_records(), _r10_scope=scope)
    assert result["score"] == 15 and "R10" in result["missing_requirements"][0]
    assert "적용 배점 100" in result["reason"]
    assert ("R10" in m.risk) == (states == ("yes",))


@pytest.mark.parametrize("number, count, examples", [(18, 41, 0), (20, 110, 4)])
def test_onsite_counts_and_bad_quote_keep_valid_sources(sheet, number, count, examples):
    class Reader(Model):
        def read_facts(self, instruction, payload):
            answer = super().read_facts(instruction, payload)
            if number == 20 and "facts" in answer and json.loads(payload)[0]["location"] == "1쪽":
                answer["facts"].append(dict(source="1", role="other", quote="검증할 수 없는 문장"))
            return answer

    m = Reader()
    text = "일반건강검진 대상자 수검 완료 " if number == 18 else "비상대피훈련 실시 결과 "
    rows = [row(i + 1, text * 10, file_name=f"첨부{i}.pdf") for i in range(count)]
    rows.extend(row(n, "참고용", reference_only=True) for n in range(examples))
    result = grade(sheet, number, m, rows)
    assert result["status"] == "scored" and m.reduced >= 2 and m.grades == 1
    assert len(result["evidence"]) == count
    if number == 20:
        assert "첨부1.pdf 2쪽" in result["missing_requirements"][0]


@pytest.mark.parametrize("grade_value,expected", [("fail", "15"), ("partial", "13.75")])
def test_r4_partial_read_with_r10_exempt(sheet, grade_value, expected):
    class Reader(Model):
        def read_facts(self, instruction, payload):
            answer = super().read_facts(instruction, payload)
            if instruction.startswith("R4 "):
                assert "참여 서명 기록" in instruction
                answer["grade"] = grade_value
                if grade_value == "partial":
                    answer.update(deduction_quote="참여대상 3명 중 2명 참여", reason="근로자 1명 미참여")
            return answer

    scope = item_scope(RISK_SUBCONTRACT, {5: [("no", (), row(5, "하도사 비대상"))]})
    result = grade(sheet, 9, Reader(), risk_records() + [row(3, "참여대상 3명 중 2명 참여")], True, _r10_scope=scope)
    assert "N/A" in result["satisfied_requirements"][-1]
    assert str(result["score"]) == expected
    if grade_value == "fail":
        assert "R4" in result["missing_requirements"][0]
    else:
        assert "근로자 1명 미참여" in result["reason"]
