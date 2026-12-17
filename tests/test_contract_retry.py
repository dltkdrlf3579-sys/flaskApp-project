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
                                     TimeoutError(), 408, 429, 500, 502, 503, 504])
def test_transient_failure_never_creates_child_batches(gateway, route, failure):
    client, post, sleep = gateway
    if isinstance(failure, int):
        post.return_value = response(failure)
    else:
        post.side_effect = failure
    assert len(extract(client, route)) == 1
    assert post.call_count == 3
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
