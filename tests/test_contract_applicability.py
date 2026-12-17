import json
from configparser import ConfigParser

import pytest

from contract_evaluation_ai.applicability import read_declaration, item_scope
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.run_store import _snapshot_settings


class MissingRow:
    def read_facts(self, *args):
        return {"rows": []}


def _form(tmp_path, body, name="법적대상확인서.pdf", fid="1", **options):
    path = tmp_path / f"{fid}.jsonl"
    path.write_text(json.dumps(dict(status="ok", unit_key="page-2-body", kind="text",
                                    text=body, location="2쪽", **options)), encoding="utf-8")
    return dict(file_name=name, file_id=fid, extracted_text_path=path)


@pytest.mark.parametrize("failure", ["missing", "timeout", "wrong_quote"])
@pytest.mark.parametrize("name,body", [
    ("법적대상확인서.pdf", "하도사 비 대상"),
    ("법적대상여부.pdf", "하도사 운영 여부 : 비대상"),
    ("법적_대상_여부_확인서.pdf", "하도사 운영 여부 | ☐ 대상 ☑ 비대상"),
    ("별첨2-1.docx", "하도급사 | 검토 결과 : 비대상"),
    ("첨부04.pdf", "5 | 하도사 재해예방 적격성 평가 여부 및 도급협의체 회의록/합동점검\n하도사 운영 여부 | 비대상"),
])
def test_missing_model_row_recovers_literal_choice(tmp_path, name, body, failure):
    class Model:
        def read_facts(self, *args):
            if failure == "timeout":
                raise TimeoutError()
            if failure == "wrong_quote":
                return dict(rows=[dict(id="0", row=5, state="yes", selection="대상", quote="없는 인용")])
            return {"rows": []}

    rows = read_declaration([_form(tmp_path, body, name)], Model(), "확인", 16000, {})
    for item in ("EHS-16", "EHS-17", "EHS-09:R10"):
        state, reason, links = item_scope(item, rows)
        assert state == "not_applicable" and "하도사 비대상" in reason
        assert len(links) == 1 and links[0]["evidence_summary"] in body
        assert links[0]["location"] == "2쪽" and links[0]["file_id"] == "1"


@pytest.mark.parametrize("name,body", [
    ("법적대상확인서.pdf", "하도사 운영 여부 | 대상/비대상 | 예시) 2. 하도사 운영하지 않음"),
    ("법적대상확인서.pdf", "하도사 | □ 대상 □ 비대상"),
    ("법적대상확인서.pdf", "하도사 | 비대상 / 대상"),
    ("법적대상확인서.pdf", "하도사 | 대상 | 비대상"),
    ("법적대상확인서.pdf", "도급신고 안전보건 협의체 ○/X"),
    ("법적대상확인서.pdf", "예시)\n5 하도사 비대상"),
    ("법적대상확인서.pdf", "사업자등록번호 999-99-99999\n하도사 비대상"),
    ("법적대상확인서_작성예시.pdf", "하도사 비대상"),
    ("안전보건협의체.pdf", "하도사 비대상"),
])
def test_no_exemption_from_examples_or_unmarked_form(tmp_path, name, body):
    rows = read_declaration([_form(tmp_path, body, name)], MissingRow(), "", 16000,
                            {"business_number": "123-45-67890"})
    assert item_scope("EHS-16", rows)[0] == "review_required"


@pytest.mark.parametrize("text,quote", [
    ("하도사 | □ 대상 □ 비대상", "하도사 | □ 대상 □ 비대상"),
    ("하도사 | 비대상 / 대상", "하도사 | 비대상"),
    ("하도사 | 비대상 | 대상", "하도사 | 비대상"),
    ("하도사 | 대상 비대상", "하도사 | 대상 비대상"),
])
def test_model_cannot_select_unmarked_printed_options(tmp_path, text, quote):
    class Guessed:
        def read_facts(self, *args):
            return dict(rows=[dict(row=5, id="0", state="no", selection="비대상", quote=quote)])

    rows = read_declaration([_form(tmp_path, text)], Guessed(), "", 16000, {})
    assert item_scope("EHS-16", rows)[0] == "review_required"


def test_missing_form_timeout_and_misquotation_are_distinct(tmp_path):
    class Timeout:
        def read_facts(self, *args):
            raise TimeoutError()

    class Misquoted:
        def read_facts(self, *args):
            return dict(rows=[dict(row=5, id="0", state="no", selection="비대상", quote="하도사 비대상")])

    doc = _form(tmp_path, "하단 검토결과")
    for docs, reader, expected in [([], MissingRow(), "찾지 못함"), ([doc], Timeout(), "TimeoutError"),
                                   ([doc], Misquoted(), "원문 불일치")]:
        scope = item_scope("EHS-17", read_declaration(docs, reader, "", 16000, {}))
        assert scope[0] == "review_required" and expected in scope[1]


def test_each_legal_exemption_recovers_but_conflicting_forms_stay_open(tmp_path):
    body = ("안전보건관리책임자 | 산업안전보건법 시행령 별표2 | 비대상\n"
            "안전관리자 (안전보건관리담당자) | 비대상\n보건관리자 | 비대상\n"
            "특별안전보건교육 | 비대상\n하도사 운영 여부 | 비대상\n특수건강검진 | 비대상")
    docs = [_form(tmp_path, body)]
    rows = read_declaration(docs, MissingRow(), "", 16000, {})
    for num in (6, 8, 10, 15, 16, 17, 19):
        assert item_scope(f"EHS-{num:02}", rows)[0] == "not_applicable"
    docs.append(_form(tmp_path, "하도사 운영 여부 | 대상", fid="2"))
    rows = read_declaration(docs, MissingRow(), "", 16000, {})
    for item in ("EHS-16", "EHS-17", "EHS-09:R10"):
        status, reason, evidence = item_scope(item, rows)
        assert status == "review_required" and "서로 다름" in reason and len(evidence) == 2


@pytest.mark.parametrize("body,answer,expected,attempts", [
    ("하도사 비대상", "", "not_applicable", 0),
    ("하도사 대상", "", "applicable", 0),
    ("하도사 운영 여부 | 대상/비대상", "하도사 운영 여부 | 비대상", "not_applicable", 1),
    ("", "하도사 운영 여부 | 대상", "applicable", 1),
    ("하단 검토결과", "하도사 운영 여부 | 대상/비대상", "review_required", 1),
    ("하단 검토결과", "", "review_required", 1),
])
def test_recheck_only_unresolved_declaration_preview(tmp_path, body, answer, expected, attempts):
    from contract_evaluation_ai.clients import InternalContractLlmClient
    from contract_evaluation_ai.key_fields import image_instructions
    from contract_evaluation_ai.run_store import _snapshot_settings
    from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
    from contract_evaluation_ai.evidence_extraction import EvidenceReader

    class Client(InternalContractLlmClient):
        def __init__(self):
            pass

        def _invoke_json(self, instruction, content, reserve):
            assert "5행" in instruction and content[1]["type"] == "image_url"
            reserve()
            return {"text": answer, "unreadable": False}

    previews = tmp_path / "previews"
    previews.mkdir()
    (previews / "page-2.png").write_bytes(b"test")
    extractor = HybridDocumentTextExtractor(ConfigParser(), Client())
    extractor.analysis_client.image_instructions = image_instructions(_snapshot_settings(ConfigParser())["classification_prompt"])
    extractor.max_api_calls = 2
    EvidenceReader(extractor, tmp_path, previews)._reserve_attempt()
    docs = [_form(tmp_path, body, preview="page-2.png")]
    rows = read_declaration(docs, MissingRow(), "", 16000, {}, extractor)
    assert extractor.run_image_calls == 1 + attempts
    for item in ("EHS-16", "EHS-17", "EHS-09:R10"):
        assert item_scope(item, rows)[0] == expected
    if attempts:
        second = read_declaration(docs, MissingRow(), "", 16000, {}, extractor)
        assert item_scope("EHS-16", second)[0] == "review_required"
        assert "ImageBudgetReached" in item_scope("EHS-16", second)[1]
        assert extractor.run_image_calls == 2


def test_signed_form_rows_control_related_items(tmp_path):
    values = [
        (1, "안전보건관리책임자", "비대상", "no"), (2, "안전관리자", "위탁선임", "yes"),
        (3, "보건관리자", "비대상", "no"), (4, "특별안전보건교육", "대상", "yes"),
        (5, "하도사", "비대상", "no"), (6, "특수건강검진", "비대상", "no"),
    ]
    texts = [f"{name} | {choice}" for _, name, choice, _ in values]
    texts[3] += " | 제3호, 제12호"
    content = "법적 대상 여부 확인서\n" + "\n".join(texts)
    manifest = tmp_path / "form.jsonl"
    manifest.write_text(json.dumps(dict(status="ok", text=content, unit_key="p2",
                                        kind="image", location="2쪽")), encoding="utf-8")
    doc = dict(file_name="첨부04.pdf", extracted_text_path=manifest, file_id="31")

    class Model:
        def read_facts(self, prompt, payload):
            assert json.loads(payload)[0]["text"] == content
            return {"rows": [dict(id="0", row=num, state=state, selection=value, quote=text,
                                  training_numbers_text="제3호, 제12호" if num == 4 else "")
                             for (num, _, value, state), text in zip(values, texts)]}

    rows = read_declaration([doc], Model(), "확인서", 16000, {})
    for number in (6, 10, 16, 17, 19):
        state, _, links = item_scope(f"EHS-{number:02}", rows)
        assert state == "not_applicable" and links[0]["unit_key"] == "p2"
    assert item_scope("EHS-08", rows)[0] == "applicable"
    rows[2] = rows[3]
    assert item_scope("EHS-08", rows)[0] == "not_applicable"
    assert "제3호, 제12호" in item_scope("EHS-15", rows)[1]
    assert item_scope("EHS-15", {})[0] == "review_required"
    rows[4].append(("no", (), rows[4][0][2]))
    assert item_scope("EHS-15", rows)[0] == "review_required"


@pytest.mark.parametrize("name,body,state,choice", [
    ("첨부.pdf", "법적 대상 여부 확인서\n특별안전보건교육 대상(00호, 00호)/비대상", "no", "비대상"),
    ("조사표.pdf", "특별안전보건교육 비대상", "no", "비대상"),
    ("별첨2-1.pdf", "특별안전보건교육 대상", "yes", "대상"),
])
def test_default_choices_other_forms_and_unspecified_training_number(tmp_path, name, body, state, choice):
    manifest = tmp_path / "units"
    manifest.write_text(json.dumps(dict(status="ok", text=body, unit_key="page", kind="text",
                                        location="1쪽")), encoding="utf-8")

    class Model:
        def read_facts(self, prompt, payload):
            return {"rows": [dict(id="0", row=4, state=state, selection=choice, quote=body.splitlines()[-1])]}

    rows = read_declaration([dict(file_name=name, file_id="2", extracted_text_path=manifest)],
                            Model(), "확인서", 16000, {})
    assert item_scope("EHS-15", rows)[0] == "review_required"


@pytest.mark.parametrize("expiry,points,status", [
    ("2025년 5월 5일", 0, "scored"), ("2025년 5월 5일", 5, "scored"),
    ("2031-01-01", 5, "scored"),
])
def test_certificate_prints_only_cited_expiry(expiry, points, status):
    settings = _snapshot_settings(ConfigParser())
    item = parse_active_manual_items(settings["manual_text"])[0]
    quote = "ISO45001 인증 유효기간 만료일 2025년 5월 5일"

    class Model:
        mode = "internal"

        def read_facts(self, prompt, payload):
            return {"facts": [dict(source="0", role="other", quote=quote)]}

        def score_item(self, item, metadata, sources, prompt):
            return dict(item_id="EHS-01", status="scored", reason="기간 확인", score=points,
                        evidence=[{"file_id": "0"}], certificates=[dict(
                            system="ISO45001", file_id="0", expiry_text=expiry)])

    unit = dict(file_id="1", file_name="첨부", location="1쪽", kind="text", unit_key="p1", text=quote)
    result = evaluate_item(item, [unit], Model(), settings, 16000, False,
                           metadata={"assessment_date": "2026-12-09"})
    assert result["status"] == status
    assert result["score"] == 0 and "ISO45001 만료기한 : 2025-05-05" in result["reason"]
    assert "2031-01-01" not in result["reason"]


@pytest.mark.parametrize("score, expected", [(5, 5), (0, 5)])
def test_partial_read_keeps_supported_certificate_score(score, expected):
    settings = _snapshot_settings(ConfigParser())
    item = parse_active_manual_items(settings["manual_text"])[0]
    quote = "A ISO45001 2025-01-01 ~ 2028-01-01"

    class Model:
        mode = "internal"

        def read_facts(self, prompt, payload):
            return {"facts": [dict(source="0", role="other", quote="없는 인용"),
                              dict(source="0", role="other", quote=quote.replace("ISO45001", "ISO 45001"))]}

        def score_item(self, item, metadata, sources, prompt):
            assert len(sources) == 1 and sources[0]["evidence_summary"] == quote
            return dict(item_id="EHS-01", status="scored", score=score, reason="기간 확인",
                        evidence=[{"file_id": "0"}], certificates=[dict(
                            system="ISO45001", file_id="0", expiry_text="2028-01-01")])

    row = dict(file_id="1", file_name="첨부", location="1쪽", kind="image", unit_key="p1", text=quote)
    result = evaluate_item(item, [row], Model(), settings, 16000, True,
                           metadata={"assessment_date": "2026-12-09"})
    assert result["score"] == expected
    if expected:
        assert "ISO45001 만료기한 : 2028-01-01" in result["reason"]


def test_job_skips_subcontract_grading_and_displays_training_numbers(monkeypatch):
    from types import SimpleNamespace
    from contract_evaluation_ai import pipeline

    cfg = ConfigParser()
    settings = _snapshot_settings(cfg)
    settings.update(execution_mode="internal", selected_ids=["EHS-15", "EHS-16", "EHS-17"])
    form = {"id": 1, "file_id": "1", "file_name": "첨부", "unit_key": "p2", "location": "2쪽"}
    declarations = {4: [("yes", (4, 9), form)], 5: [("no", (), form)]}
    calls, results = [], {}
    monkeypatch.setattr(pipeline, "load_contract_ai_config", lambda: cfg)
    files = [dict(form, file_sha256="a" * 64),
             dict(form, id=2, file_id="2", file_name="검진.xlsx", file_sha256="b" * 64)]
    monkeypatch.setattr(pipeline, "load_run_inputs", lambda *a: ({}, files, settings))
    monkeypatch.setattr(pipeline, "prepare_document", lambda reader, attachment, *a: dict(
        attachment, counts={"ok": 1} if attachment["id"] == 1 else {"partial": 1}, extracted_char_count=50))
    monkeypatch.setattr(pipeline, "index_document", lambda *a: None)
    monkeypatch.setattr(pipeline, "_upsert_document_success", lambda *a: None)
    monkeypatch.setattr(pipeline, "create_text_extractor", lambda c: SimpleNamespace())
    monkeypatch.setattr(pipeline, "create_llm_client", lambda c: SimpleNamespace(mode="internal"))
    monkeypatch.setattr(pipeline, "image_call_reserver", lambda j: None)
    monkeypatch.setattr(pipeline, "filename_candidates", lambda *a: {"2": ["EHS-19"]})
    monkeypatch.setattr(pipeline, "_update_progress", lambda *a: None)
    monkeypatch.setattr(pipeline, "finish_run", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "read_declaration", lambda *a: calls.append("form") or declarations)

    def score(item, *args, metadata):
        assert args[-1] is False  # unrelated partial medical worksheet
        assert "제4호, 제9호" in metadata["legal_scope"]
        calls.append(item["item_id"])
        return dict(item_id=item["item_id"], score=None, status="review_required", evidence=[], reason="교육대장 확인 필요")

    monkeypatch.setattr(pipeline, "evaluate_item", score)
    monkeypatch.setattr(pipeline, "_save_item_result", lambda j, e, r: results.update(
        {r["item_id"]: r}))
    pipeline.run_contract_evaluation_job(2, "test")
    assert calls == ["form", "EHS-15"]
    assert "제4호, 제9호" in results["EHS-15"]["reason"] and form in results["EHS-15"]["evidence"]
    for key in ("EHS-16", "EHS-17"):
        assert results[key]["status"] == "not_applicable" and results[key]["score"] is None
