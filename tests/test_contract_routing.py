from configparser import ConfigParser
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from contract_evaluation_ai.clients import InternalContractLlmClient
from contract_evaluation_ai.evidence import evaluate_item
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.routing import filename_candidates, index_document, item_records
from contract_evaluation_ai.run_store import _snapshot_settings


def test_filename_body_correction_and_evidence_through_gateway(tmp_path, monkeypatch):
    requests = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers["x-dep-ticket"] == "test"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            rows = json.loads(body["messages"][1]["content"])
            prompt = body["messages"][0]["content"]
            requests.append(rows)
            if "파일명만 보고 유력한" in prompt:
                assert rows == [{"source": "0", "text": "인증서.pdf"}]
                answer = {"routes": [{"source": "0", "items": [1]}]}
            elif "각 영역의 실제 내용" in prompt:
                by_text = {"인증 내용": [1], "위험요인 및 조치 점검": [9, 11], "서명란": []}
                answer = {"routes": [dict(source=r["source"], items=by_text[r["text"]]) for r in rows]}
            elif '"grade"' in prompt:
                answer = {"grade": "review", "sources": [], "reason": "근거 부족"}
            else:
                answer = {"facts": [dict(source=r["source"], quote=r["text"], role="other") for r in rows]}
            payload = json.dumps({"choices": [{"finish_reason": "stop",
                                 "message": {"content": json.dumps(answer)}}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    config = ConfigParser()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config["CONTRACT_LLM"] = dict(base_url=f"http://127.0.0.1:{server.server_port}/v1",
            openai_proxy="", model_name="test", x_dep_ticket="test", send_system_name="test",
            user_id="test", user_type="test", max_attempts="1")
        client = InternalContractLlmClient(config)
        monkeypatch.setattr(client.capacity, "acquire", nullcontext)
        settings = _snapshot_settings(config)
        item = next(i for i in parse_active_manual_items(settings["manual_text"]) if i["item_id"] == "EHS-09")
        hints = filename_candidates(client, [dict(id=7, file_name="인증서.pdf")], settings["routing_prompt"], 16000)
        manifest = tmp_path / "units.jsonl"
        manifest.write_text("\n".join(json.dumps(dict(unit_key=str(n), status="ok", kind="text",
            location=f"{n}쪽", text=text)) for n, text in enumerate(("인증 내용", "위험요인 및 조치 점검", "서명란"), 1)),
            encoding="utf-8")
        doc = dict(file_id="7", file_name="인증서.pdf", extracted_text_path=str(manifest))
        for _ in range(2):
            index_document(client, doc, hints["7"], [item], settings, 16000)
            assert [r["location"] for r in item_records([doc], "EHS-09")] == ["2쪽", "3쪽"]
        assert len(requests) == 2
        result = evaluate_item(item, item_records([doc], "EHS-09"), client, settings, 16000, False)
        assert {e["location"] for e in result["evidence"]} == {"2쪽", "3쪽"}
        assert result["status"] == "review_required" and result["score"] is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_invalid_routes_reopen_whole_batch():
    from contract_evaluation_ai.routing import _route

    class Invalid:
        def route_sources(self, instruction, payload):
            return {"routes": [{"source": "0", "items": [29]}]}

    rows = [dict(source="one", text="x" * 10000), dict(source="two", text="y")]
    assert _route(Invalid(), "test", rows, 2048) == ({"one": [], "two": []}, False)


@pytest.mark.parametrize("allowed, rules, scoreable", [
    ("", "- 2점: 완료", False), ("0, 2", "- 2점: 완료", False),
    ("0, 2", "- 0점: [미입력]\n- 2점: 완료", False),
    ("0, 2", "- 0점: 미이행\n- 2점: 완료", True),
])
def test_numeric_grading_requires_explicit_rules(allowed, rules, scoreable):
    manual = f"### [EHS-01] 인증서\n- 상태: active\n- 최대 배점: 2\n- 허용 점수: {allowed}\n#### 점수 기준\n{rules}"
    item, = parse_active_manual_items(manual)
    assert bool(item["allowed_scores"]) == scoreable


@pytest.mark.parametrize("grades, expected", [
    ({}, "15"), ({"R1": "partial"}, "14.625"),
    ({"R10": "na", "R4": "fail"}, "12.5"),
    (dict.fromkeys((f"R{i}" for i in range(1, 11)), "fail"), "0"),
    (dict.fromkeys((f"R{i}" for i in range(1, 11)), "na"), None),
    ({"R1": "review"}, "15"),
])
def test_final_risk_sheet_from_evidence_to_weighted_score(grades, expected):
    from decimal import Decimal

    class Client:
        mode = "internal"

        def read_facts(self, instruction, payload):
            rows = json.loads(payload)
            if '"grade"' in instruction:
                return dict(grade=grades.get(instruction.split()[0], "pass"),
                            sources=[r["id"] for r in rows], reason="기록 확인", deduction_quote="요건 미충족")
            return {"facts": [dict(source=r["source"], quote=r["text"], checks=[r["location"]],
                                   role="photo" if r["kind"] == "image" else "inspection") for r in rows]}

    settings = _snapshot_settings(ConfigParser())
    items = parse_active_manual_items(settings["manual_text"])
    assert [item["item_id"] for item in items] == [f"EHS-{n:02}" for n in range(1, 26)
                                                   if n not in (12, 22, 24, 25)]
    item = items[8]
    rows = [dict(file_id="1", file_name="evidence", location=f"R{n}", unit_key=f"u{n}",
                 text=f"설비A 끼임 덮개 {n}" + (" 요건 미충족" if grades.get(f"R{n}") in ("partial", "fail") else ""),
                 kind="cells") for n in range(1, 11)]
    rows.append(dict(rows[7], kind="image", unit_key="photo", preview="photo.png",
                     text="개선란에 첨부한 현장사진. 설비명 판독 불가"))
    result = evaluate_item(item, rows, Client(), settings, 16000, False)
    assert result["score"] == (Decimal(expected) if expected is not None else None)
    assert result["status"] == ("scored" if expected is not None else "review_required")
    assert len(result["satisfied_requirements"]) == 10
    if "review" in grades.values():
        assert "R1" in result["missing_requirements"][0]
    limited = evaluate_item(item, rows, Client(), settings, 16000, True)
    assert limited["score"] == result["score"] and limited["missing_requirements"]
    if not grades:
        for missing_unit in ("photo", "u8"):
            subset = [row for row in rows if row["unit_key"] != missing_unit]
            held = evaluate_item(item, subset, Client(), settings, 16000, False)
            assert held["score"] == 15
            assert any("R8" in note for note in held["missing_requirements"])


@pytest.mark.parametrize("number,value,quote,expected", [
    (6, 0.5, "교육 수료증만 보유", 0.5),
    (6, 0.25, "교육 수료증만 보유", None),
    (23, -5, "1년 동안 동종업종 평균 재해율 이상", -5),
    (12, 82, "해당 업체의 공식 SOP 원점수 82점", 24.6),
    (12, 82, "해당 업체의 공식 SOP 원점수 81점", None),
])
def test_other_final_sheet_scores(number, value, quote, expected):
    class Client:
        mode = "internal"

        def read_facts(self, instruction, payload):
            return {"facts": [dict(source="0", quote=quote, role="other")]}

        def score_item(self, item, metadata, sources, prompt):
            return dict(item_id=item["item_id"], status="scored", score=value, raw_score=value,
                        reason="판정 기준 대조", evidence=[{"file_id": "0"}])

    settings = _snapshot_settings(ConfigParser())
    if number == 12:
        # Exercise the adapter used for runs snapshotted before Rev2.5 fixed-NA handling.
        settings["manual_text"] = "### [EHS-12] SOP\n- 상태: active\n- 판정 방식: SOP 원점수 환산\n- 최대 배점: 30"
    item = next(i for i in parse_active_manual_items(settings["manual_text"]) if i["item_id"] == f"EHS-{number:02}")
    rows = [dict(file_id="1", file_name="file", unit_key="1", location="1쪽", kind="cells", text=quote)]
    got = evaluate_item(item, rows, Client(), settings, 16000, False)["score"]
    assert (None if got is None else float(got)) == expected


def test_editable_instructions_reach_the_scoring_calls(tmp_path, monkeypatch):
    path = tmp_path / "risk.md"
    path.write_text("첫 판정 지시", encoding="utf-8")
    config = ConfigParser()
    config["CONTRACT_EVALUATION_AI"] = {"risk_scoring_prompt_path": str(path)}
    settings = _snapshot_settings(config)
    path.write_text("수정된 판정 지시", encoding="utf-8")
    assert _snapshot_settings(config)["risk_scoring_prompt"] == "수정된 판정 지시"
    items = parse_active_manual_items(settings["manual_text"])
    assert all(i["manual_text"].count("#### AI 채점 지시") == 1 for i in items)
    client = object.__new__(InternalContractLlmClient)
    requests = []

    def respond(system, payload):
        requests.append((system, payload))
        if system.startswith("R1 "):
            return dict(grade="review", sources=["0"], reason="교육 대상 인원 확인 필요")
        if "근거" in system and "JSON" in system and "EHS-" in system:
            return {"facts": [dict(source="0", quote="교육 기록", role="other", checks=["R1"])]}
        return dict(item_id="EHS-06", status="review_required", reason="선임증의 명의 확인 필요",
                    evidence=[{"file_id": "0"}], score=None)

    monkeypatch.setattr(client, "_invoke_json", respond)
    rows = [dict(file_id="1", file_name="자료", unit_key="p1", location="1쪽", kind="cells", text="교육 기록")]
    risk = evaluate_item(items[8], rows, client, settings, 16000, False)
    sent, _ = requests[-1]
    assert "첫 판정 지시" in sent and "수정된 판정 지시" not in sent and "자체 평가표" in sent
    assert any("교육 대상 인원 확인 필요" in s for s in risk["satisfied_requirements"])
    assert "R1" in risk["missing_requirements"][0]
    result = evaluate_item(items[5], rows, client, settings, 16000, False)
    _, sent = requests[-1]
    assert "성명·직책으로 연결" in sent and "교육 기록" in sent and "{{manual_item}}" not in sent
    assert result["score"] is None and result["reason"] == "선임증의 명의 확인 필요"
