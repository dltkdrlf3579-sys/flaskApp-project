"""No external model traffic. Exercise requests itself against a loopback server."""
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import json

import pytest
from requests.exceptions import ReadTimeout, ConnectionError

from contract_evaluation_ai import request_trace
from contract_evaluation_ai.timing import RequestTimes
from test_contract_retry import gateway, response, _risk_decision, _hit


def traces(caplog):
    return [json.loads(record.getMessage().split("EHS_HTTP ", 1)[1]) for record in caplog.records
            if record.getMessage().startswith("EHS_HTTP ")]


def test_attempts_split_at_first_read_timeout_and_keep_trace(gateway, caplog):
    client, post, delay = gateway
    client.request_times = RequestTimes(100)
    client.request_times.job_id = 43
    post.side_effect = [ReadTimeout("secret"), _hit("실시규정", "R2.1"), _hit("개선대책", "R7.1")]
    result = _risk_decision(client, ["실시규정", "개선대책"])
    assert result["status"] == "scored"
    delay.assert_not_called()
    rows = traces(caplog)
    assert len(rows) == 3 and len({r["batch"] for r in rows}) == 1
    assert [r["result"] for r in rows] == ["ReadTimeout", "ok", "ok"]
    assert [r["units"] for r in rows] == [2, 1, 1]
    assert all(r["job"] == 43 and r["file"] == 1 and r["item"] == "EHS-09" for r in rows)
    assert all(r["timeout_s"] == 300 and r["attempt"] == 1 for r in rows)
    assert rows[0]["stage"] == "before_headers"
    summary = client.request_times.summary()["text_http"]
    assert summary["timeout_before_headers"] == 1 and summary["ok"] == 2
    assert summary["timeout_body"] == 0
    assert "secret" not in caplog.text and "실시규정" not in caplog.text


def test_reduction_recovers_only_once_and_preserves_source_order(gateway):
    from contract_evaluation_ai.aggregation import Packet, _merge_batch
    client, post, pause = gateway
    packets = [Packet({"id": n, "quote": "sample"}, (n,), (n,)) for n in ("1", "2", "3", "4")]
    post.side_effect = [ReadTimeout(), response(text='{"summary":"one","sources":["1","2"]}'), ReadTimeout()]
    output, failed = _merge_batch(client, "summary", packets, 500, 1, "id", "quote")
    assert failed and [p.originals for p in output] == [("1","2"), ("3",), ("4",)]
    assert [len(json.loads(c.kwargs["json"]["messages"][1]["content"])) for c in post.call_args_list] == [4,2,2]
    pause.assert_not_called()


def test_single_long_page_halves_once_preserving_all_text(gateway):
    client, post, delay = gateway
    text = "가" * 400 + "\n" + "나" * 1200
    post.side_effect = ReadTimeout()
    _risk_decision(client, [text])
    payloads = [json.loads(c.kwargs["json"]["messages"][1]["content"])[0] for c in post.call_args_list]
    assert len(payloads) == 3
    assert payloads[1]["text"] + payloads[2]["text"] == payloads[0]["text"] == text
    delay.assert_not_called()


def test_summary_keeps_successful_slow_attempts_separate_from_failures(caplog):
    metrics = RequestTimes()
    for outcome, duration in [("ok", 100000), ("ReadTimeout", 300000), ("ok", 190000)]:
        metrics.record_attempt(dict(kind="text", result=outcome, stage="body", http_ms=duration))
    request_trace.log_summary(17, metrics.summary())
    assert "EHS_DIAG job=17 kind=text ok=2 ok_avg_s=145.0 ok_over_180s=1" in caplog.text
    assert "timeout_before_headers=0 timeout_body=1" in caplog.text


def test_no_extra_call_with_retries_disabled(gateway):
    client, post, _ = gateway
    client.max_attempts = 1
    post.side_effect = ReadTimeout()
    _risk_decision(client, ["실시규정", "개선대책"])
    assert post.call_count == 1


def test_queue_headers_and_download_are_separate(gateway, monkeypatch, caplog):
    from contextlib import contextmanager
    client, post, _ = gateway
    clock = [10.0]
    monkeypatch.setattr(request_trace, "monotonic", lambda: clock[0])
    @contextmanager
    def queue(before_request):
        clock[0] += 15
        yield
    client.capacity.acquire = queue
    def reply(*args, **kwargs):
        clock[0] += 120
        resp = response()
        resp.headers = {"Server-Timing": "queue;dur=400, secret;dur=45, decode;dur=525.5",
                        "other": "secret"}
        kwargs["hooks"]["response"](resp)
        clock[0] += 10
        resp.json = lambda: {"usage":{"prompt_tokens":50,"completion_tokens":4,"other":"secret"},
                             "choices":[{"message":{"content":'{"secret":"value"}'}}]}
        return resp
    post.side_effect = reply
    client._invoke_json("secret", "secret")
    row, = traces(caplog)
    assert row["wait_ms"] == 15000 and row["http_ms"] == 130000
    assert row["headers_ms"] == 120000 and row["body_ms"] == 10000
    assert row["server_queue_ms"] == 400 and row["server_decode_ms"] == 525.5
    assert row["prompt_tokens"] == 50 and row["completion_tokens"] == 4
    assert "secret" not in caplog.text and "ticket" not in caplog.text


def test_json_retries_share_id_and_opt_out_disables_trace(gateway, caplog):
    client, post, _ = gateway
    client.text_timeout = 221
    post.side_effect = [ReadTimeout(), response(), response()]
    client.read_facts("secret", "body")
    rows = traces(caplog)
    assert [r["attempt"] for r in rows] == [1, 2]
    assert rows[0]["call"] == rows[1]["call"]
    assert all(r["timeout_s"] == 221 for r in rows)
    client.diagnostics = False
    client.read_facts("secret", "body")
    assert len(traces(caplog)) == 2


@pytest.mark.parametrize("phase", ["before_headers", "body", "response"])
def test_actual_requests_timeout_location(phase, monkeypatch, caplog):
    from configparser import ConfigParser
    from threading import Event
    from types import SimpleNamespace
    from contract_evaluation_ai.clients import InternalContractLlmClient
    finish = Event()
    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if phase == "before_headers":
                finish.wait(3)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if phase == "body":
                finish.wait(3)
                return
            self.wfile.write(b'{"choices":[{"message":{"content":"{}"}}]}')
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    thread = Thread(target=server.serve_forever, args=(.02,), daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        cfg = ConfigParser()
        cfg["CONTRACT_LLM"] = dict(base_url=f"http://127.0.0.1:{server.server_port}", model_name="test",
                                   x_dep_ticket="test", send_system_name="test", user_id="test", user_type="test",
                                   openai_proxy="", text_timeout_seconds="0.4", max_attempts="1")
        client = InternalContractLlmClient(cfg)
        client.capacity = SimpleNamespace(acquire=nullcontext)
        if phase == "response":
            assert client.read_facts("secret", "secret") == {}
        else:
            with pytest.raises((ReadTimeout, ConnectionError)):
                client.read_facts("secret", "secret")
        row, = traces(caplog)
        assert row["stage"] == phase
        assert row["result"] == ("ok" if phase == "response" else "ReadTimeout")
        assert ("headers_ms" in row) == (phase != "before_headers")
    finally:
        finish.set()
        server.shutdown()
        thread.join(5)
        server.server_close()
