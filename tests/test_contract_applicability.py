import json
from configparser import ConfigParser

import pytest

from contract_evaluation_ai.applicability import read_declaration, item_scope
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.run_store import _snapshot_settings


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
    ("2025년 5월 5일", 0, "scored"), ("2025년 5월 5일", 5, "review_required"),
    ("2031-01-01", 5, "review_required"),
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
    assert ("ISO45001 만료기한 : 2025-05-05" in result["reason"]) == (expiry != "2031-01-01")
    assert "2031-01-01" not in result["reason"]


@pytest.mark.parametrize("score, expected", [(5, 5), (0, None)])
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
