"""Exercise the real LLM request loop without sending traffic or sleeping."""
from configparser import ConfigParser
from contextlib import nullcontext
import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from requests.exceptions import ConnectTimeout, ReadTimeout

from contract_evaluation_ai import applicability, clients, evidence
from contract_evaluation_ai.manual import parse_active_manual_items
from contract_evaluation_ai.run_store import _snapshot_settings


@pytest.fixture
def gateway(monkeypatch):
    config = ConfigParser()
    config["CONTRACT_LLM"] = dict(base_url="http://localhost", model_name="test", x_dep_ticket="test",
                                  send_system_name="test", user_id="test", user_type="test",
                                  max_attempts="3", json_parse_retries="1", retry_wait_seconds="30")
    client = clients.InternalContractLlmClient(config)
    client.capacity = SimpleNamespace(acquire=nullcontext)
    post, sleep = Mock(), Mock()
    monkeypatch.setattr(clients.requests, "post", post)
    monkeypatch.setattr(clients, "time", SimpleNamespace(sleep=sleep))
    return client, post, sleep


def response(status=200, text='{"facts":[],"rows":[]}', reason="stop"):
    choice = {"message": {"content": text}, "finish_reason": reason}
    return SimpleNamespace(status_code=status, text=text, json=lambda: {"choices": [choice]})


def extract(client, route, count=12):
    units = [dict(file_id="1", file_name="test.pdf", location=str(i), text="sample", kind="text",
                  unit_key=str(i)) for i in range(count)]
    if route == "declaration":
        rows = applicability.DeclarationRows()
        list(applicability._read_batches(client, "test", [units], rows))
        return [rows.failure] if rows.failure else []
    settings = _snapshot_settings(ConfigParser())
    item = next(i for i in parse_active_manual_items(settings["manual_text"]) if i["item_id"] == "EHS-02")
    issues = []
    evidence._extract(item, units, client, settings, 16000, {}, [], issues, set())
    return issues


@pytest.mark.parametrize("route", ["evidence", "declaration"])
@pytest.mark.parametrize("failure", [ReadTimeout("Read timed out."), ReadTimeout(), ConnectTimeout(),
                                     TimeoutError(), 408, 429, 500, 502, 503, 504, 605])
def test_only_declaration_read_timeout_uses_bounded_split_here(gateway, route, failure):
    client, post, sleep = gateway
    if isinstance(failure, int):
        post.return_value = response(failure)
    else:
        post.side_effect = failure
    assert len(extract(client, route)) == 1
    assert post.call_count == 3
    if route == "declaration" and isinstance(failure, ReadTimeout):
        sleep.assert_not_called()
        assert [len(json.loads(c.kwargs["json"]["messages"][1]["content"]))
                for c in post.call_args_list] == [12, 6, 6]
        return
    if failure in (429, 504, 605):
        assert 30 <= sleep.call_args_list[0].args[0] <= 35
        assert 60 <= sleep.call_args_list[1].args[0] <= 65
    else:
        assert sleep.call_args_list == [call(30), call(30)]
    for attempt in post.call_args_list:
        assert len(json.loads(attempt.kwargs["json"]["messages"][1]["content"])) == 12


@pytest.mark.parametrize("route", ["evidence", "declaration"])
@pytest.mark.parametrize("limit", [response(413), response(400, "maximum context length"),
                                    response(reason="length")])
def test_only_size_failures_split_and_keep_both_halves(gateway, route, limit):
    client, post, sleep = gateway
    post.side_effect = [limit, response(), response()]
    assert extract(client, route, 2) == []
    payloads = [json.loads(c.kwargs["json"]["messages"][1]["content"]) for c in post.call_args_list]
    assert [[r["location"] for r in group] for group in payloads] == [["0", "1"], ["0"], ["1"]]
    sleep.assert_not_called()


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_timeout_and_json_correction_share_configured_attempts(gateway, limit):
    client, post, sleep = gateway
    client.max_attempts = limit
    post.side_effect = [response(text="invalid"), ReadTimeout(), response()]
    assert bool(extract(client, "evidence")) == (limit < 3)
    assert post.call_count == limit
    assert sleep.call_count == int(limit == 3)


def test_timeout_then_recovery(gateway):
    client, post, sleep = gateway
    post.side_effect = [ReadTimeout(), response()]
    assert not extract(client, "evidence")
    assert post.call_count == 2
    sleep.assert_called_once_with(30)


def _risk_decision(client, raw):
    settings = _snapshot_settings(ConfigParser())
    settings.update(_item_first=True, execution_mode="internal")
    item = next(i for i in parse_active_manual_items(settings["manual_text"]) if i["item_id"] == "EHS-09")
    units = [dict(file_id="1", file_name="SOP.pdf", location=f"{i}쪽", text=text, kind="text",
                  unit_key=str(i)) for i, text in enumerate(raw, 1)]
    return evidence.evaluate_item(item, units, client, settings, 16000, False)


def _hit(text, code):
    return response(text=json.dumps({"facts":[{"source":"0","quote":text,"observed":[code]}]}))


def test_504_recovery_splits_only_failed_packet_and_keeps_citations(gateway):
    client, post, _ = gateway
    post.side_effect = [response(504)]*3 + [_hit("실시규정", "R2.1"), _hit("개선대책", "R7.1")]
    result = _risk_decision(client, ["실시규정", "개선대책"])
    assert result["status"] == "scored" and "잠정" not in result["reason"], result
    assert {e["location"] for e in result["evidence"]} == {"1쪽","2쪽"}
    batches = [json.loads(c.kwargs["json"]["messages"][1]["content"]) for c in post.call_args_list]
    assert [len(b) for b in batches] == [2,2,2,1,1]


@pytest.mark.parametrize("recover", [False, True])
def test_read_timeout_recovery_is_bounded_per_attachment(gateway, recover):
    client, post, _ = gateway
    first = _hit("실시규정", "R2.1") if recover else ReadTimeout()
    post.side_effect = [ReadTimeout(), first, ReadTimeout()]
    result = _risk_decision(client, ["실시규정", "개선대책"])
    requests = [json.loads(c.kwargs["json"]["messages"][1]["content"]) for c in post.call_args_list]
    assert [len(payload) for payload in requests] == [2, 1, 1]
    assert [group[0]["location"] for group in requests[1:]] == ["1쪽", "2쪽"]
    assert (result["score"] is not None) == recover
    assert any("ReadTimeout" in s for s in result["missing_requirements"])


def test_training_and_emergency_recover_only_failed_attachment(gateway):
    client, post, _ = gateway
    cfg = _snapshot_settings(ConfigParser())
    cfg.update(_item_first=True, execution_mode="internal")
    sheet = {i["item_id"]: i for i in parse_active_manual_items(cfg["manual_text"])}
    def row(fid, name, text):
        return dict(file_id=fid, file_name=name, location="1쪽", text=text, kind="text", unit_key="1")
    training = row("1", "정기교육.pdf", "2026-11-27 정기교육 실시")
    answer = response(text=json.dumps(dict(facts=[dict(source="0", quote=training["text"], met=[1])])))
    post.side_effect = [ReadTimeout(), answer]
    result = evidence.evaluate_item(sheet["EHS-14"], [training], client, cfg, 16000, False,
                                    metadata={"assessment_date": "2026-12-17"})
    assert post.call_count == 2 and result["score"] == 1, result
    post.reset_mock()
    sop = row("2", "SOP.pdf", "비상대응 절차")
    actual = row("3", "11 비상대응시나리오 비상훈련 연락망.pdf", "화재 시나리오 대피훈련 실시")
    answer = response(text=json.dumps(dict(facts=[dict(source="0", quote=actual["text"], met=[1,7])])))
    post.side_effect = [ReadTimeout(), ReadTimeout(), answer]
    result = evidence.evaluate_item(sheet["EHS-20"], [sop, actual], client, cfg, 16000, False)
    calls = [json.loads(c.kwargs["json"]["messages"][1]["content"]) for c in post.call_args_list]
    assert [[r["file_id"] for r in payload] for payload in calls] == [["2"], ["2"], ["3"]]
    assert result["score"] == 1 and result["evidence"][0]["file_id"] == "3", result
    assert "잠정" not in result["reason"]


def test_invalid_risk_code_reclassifies_only_original_quote(gateway):
    client, post, _ = gateway
    first = [{"source":"0", "quote":"실시규정", "observed":["R2.1"]},
             {"source":"1", "quote":"개선대책", "observed":["R7.92"]}]
    correction = [{"source":"1","quote":"대체할 수 없는 원문","observed":["R7.1"]},
                  {"source":"0","observed":["R9.1"]}]
    post.side_effect = [response(text=json.dumps(dict(facts=f))) for f in (first,correction)]
    out = _risk_decision(client, ["실시규정","개선대책"])
    retry = json.loads(post.call_args_list[1].kwargs["json"]["messages"][1]["content"])
    assert retry == [dict(source="1",quote="개선대책",kind="text")]
    assert {f["evidence_summary"] for f in out["evidence"]} == {"실시규정","개선대책"}
    assert "잠정" not in out["reason"] and not any("R9" in f["condition"] for f in out["evidence"])


def test_one_half_fails_without_recursive_retry_or_losing_other_points(gateway):
    client, post, _ = gateway
    post.side_effect = [response(504)]*3 + [_hit("개선대책", "R7.1"),response(504)]
    result = _risk_decision(client, ["개선대책","기타"])
    assert post.call_count == 5 and result["score"] > 0 and "잠정" not in result["reason"]
    assert any("2쪽" in m and "504" in m for m in result["missing_requirements"])
    assert result["evidence"][0]["location"] == "1쪽"


@pytest.mark.parametrize("code,count", [(429,4),(504,5),(605,4),(403,1)])
def test_persistent_gateway_failure_is_bounded_never_a_false_zero(gateway,code,count):
    client, post, _ = gateway
    post.return_value = response(code)
    if code == 403:
        with pytest.raises(RuntimeError, match="인증"):
            _risk_decision(client, ["항목1","항목2"])
    else:
        out = _risk_decision(client, ["항목1","항목2"])
        assert out["score"] is None and out["status"] == "review_required"
    assert post.call_count == count


def test_rate_limit_respects_retry_after_and_reuses_packet(gateway):
    client, post, sleep = gateway
    busy = response(429)
    busy.headers = {"Retry-After":"90"}
    post.side_effect = [busy]*3 + [_hit("실시규정","R2.1")]
    out = _risk_decision(client, ["실시규정","참여표"])
    assert out["score"] > 0 and post.call_count == 4
    assert all(c.args[0] >= 90 for c in sleep.call_args_list)
    assert len({c.kwargs["json"]["messages"][1]["content"] for c in post.call_args_list}) == 1


def test_rate_response_shared_across_jobs_then_recovers(monkeypatch):
    from contract_evaluation_ai import api_capacity
    now = [10.0]
    monkeypatch.setattr(api_capacity, "monotonic", lambda: now[0])
    gates = [api_capacity.SharedApiCapacity("shared-api",80,200) for _ in range(4)]
    other = api_capacity.SharedApiCapacity("separate-api",80,200)
    for gate in gates:
        gate.pressure.feedback(429,45,80)
    assert all(g.pressure.until == 55 and g.pressure.factor == .75 for g in gates)
    assert other.pressure.until == 0 and other.pressure.factor == 1
    assert gates[-1].pressure.snapshot(80) == {"effective_limit":60, "cooldown_s":45}
    for _ in range(20):
        gates[0].pressure.feedback(200,0,80)
    assert gates[1].pressure.factor == .75
    now[0] = 56
    for _ in range(16):
        gates[0].pressure.feedback(200,0,80)
    assert gates[-1].pressure.factor == 1
    for _ in range(6):
        now[0] += 16
        gates[1].pressure.feedback(504,0,80)
        assert gates[2].pressure.snapshot(80) == {"effective_limit":80, "cooldown_s":0}
