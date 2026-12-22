"""Parallel extraction, order, ownership and call statistics. No network traffic."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import monotonic
from types import SimpleNamespace
import json

import pytest
from requests.exceptions import ReadTimeout

from contract_evaluation_ai import evidence, pipeline, routing, risk_score
from contract_evaluation_ai.aggregation import decide, resolve
from contract_evaluation_ai.packets import PacketPool, ordered_packets
from contract_evaluation_ai.run_store import _active_claim, run_claim, RunOwnershipLost
from contract_evaluation_ai.timing import RequestTimes
from test_contract_aggregation import Model
from test_contract_item_first import cases, key, setup_run, unit, FakeAI
from test_contract_retry import gateway, response


def test_shared_limit_order_and_claim():
    times = RequestTimes(4)
    started = Barrier(4, timeout=4)
    def one(i):
        with times.sending("text", monotonic()):
            if i < 2:
                started.wait()
            return i, _active_claim.get()
    def group(job):
        with run_claim(job, "owner"):
            return list(ordered_packets(client, range(9), one))
    with PacketPool(4, times) as pool, ThreadPoolExecutor(2) as callers:
        client = SimpleNamespace(packet_pool=pool, packet_parallelism=2)
        for job, results in enumerate(callers.map(group, [0, 1])):
            assert results == [(i, (job, "owner")) for i in range(9)]
    assert times.peak == 4 and times.summary()["queued"] == 0


def test_no_prefetch_first_and_cancel():
    times, stop = RequestTimes(2), Event()
    called = []
    def cancel(i):
        called.append(i)
        stop.set()
        return i
    with PacketPool(2, times) as pool, run_claim(8, "owner", stop):
        client = SimpleNamespace(packet_pool=pool, packet_parallelism=2)
        packets = ordered_packets(client, range(100), cancel, first_alone=True)
        assert next(packets) == 0 and called == [0]
        with pytest.raises(RunOwnershipLost):
            next(packets)
        assert called == [0]


@pytest.mark.parametrize("fail", [False, True])
def test_out_of_order_evidence_keeps_original_locations(cases, fail):
    cfg, sheet = cases
    rows = [unit(f"doc{i:02}" + "가"*1000, i) for i in range(1, 23)]
    client, times, joined = FakeAI(), RequestTimes(3), Barrier(3, timeout=4)
    second = Event()
    claims, lost, issues, facts = [], [], [], []
    def read(prompt, payload):
        assert len((prompt+payload).encode()) <= 16000
        part = json.loads(payload)
        with times.sending("text", monotonic()):
            claims.append(_active_claim.get())
            if len(claims) <= 3:
                joined.wait()
            if part[0]["text"].startswith("doc01"):
                assert second.wait(3)
            elif not second.is_set():
                second.set()
                if fail:
                    lost.extend(r["text"][:5] for r in part)
                    raise ReadTimeout()
            return dict(facts=[dict(source=r["source"], quote=r["text"][:5], role="other", met=[]) for r in part])
    client.read_facts = read
    with PacketPool(4, times) as pool, run_claim(8, "owner"):
        client.packet_pool, client.packet_parallelism = pool, 3
        evidence._extract(sheet[key(13)], rows, client, cfg, 16000, {}, facts, issues, set())
    assert set(claims) == {(8, "owner")} and times.peak == 3
    assert bool(issues) == bool(lost) == fail
    assert [r["location"] for r in facts] == [r["location"] for r in rows if r["text"][:5] not in lost]
    assert times.summary()["timeout"] == int(fail)


def test_duplicate_source_only():
    a = unit("교육 이수")
    b = dict(a, unit_key="page-1-body-1")
    assert list(evidence._distinct_units([a, dict(a), b])) == [a, b]


def test_only_sent_fields_consume_prompt_budget():
    rows = [unit("문서", i, preview="local/"+"x"*4096) for i in range(3)]
    batches = list(evidence._pack(rows, 512, project=evidence._fact_input))
    assert batches == [rows]
    assert len(evidence._wire([evidence._fact_input(r, i) for i, r in enumerate(rows)]).encode()) <= 512


@pytest.mark.parametrize("risk", [False, True])
def test_parallel_routing_keeps_failed_rows_available(risk):
    times, joined = RequestTimes(2), Barrier(2, timeout=4)
    def route(prompt, payload):
        with times.sending("text", monotonic()):
            rows = json.loads(payload)
            joined.wait()
            if "doc32" in payload:
                raise ReadTimeout()
            if risk:
                return dict(routes=[dict(id=r["id"], checks=["R1"]) for r in rows])
            return dict(routes=[dict(source=r["source"], items=[2]) for r in rows])
    with PacketPool(2, times) as pool:
        client = SimpleNamespace(packet_pool=pool, packet_parallelism=2, route_sources=route)
        if risk:
            facts = [dict(role="other", evidence_summary=f"doc{i}") for i in range(64)]
            risk_score._assign_unmarked(facts, [("R1", 1, "training", "")], client, 16000)
            assert all(r.get("checks") == ("R1",) for r in facts[:32])
            assert all("checks" not in r for r in facts[32:])
        else:
            rows = [dict(source=str(i), text=f"doc{i}") for i in range(64)]
            routes, complete = routing._route(client, "test", rows, 16000)
            assert not complete and len(routes) == 64
            assert routes["31"] == ["EHS-02"] and routes["32"] == []
    assert times.peak == 2 and times.summary()["timeout"] == 1


def test_parallel_summaries_resolve_every_source():
    times, model, joined = RequestTimes(2), Model(), Barrier(2, timeout=4)
    original = model.read_facts
    def merge(prompt, payload):
        with times.sending("text", monotonic()):
            if times.calls["text"] <= 2:
                joined.wait()
            return original(prompt, payload)
    model.read_facts = merge
    rows = [dict(file_id=str(i), evidence_summary="가"*250) for i in range(90)]
    with PacketPool(2, times) as pool:
        model.packet_pool, model.packet_parallelism = pool, 2
        ids, index = decide(model, rows, budget=6000, limit=16000, focus="training",
                            final=lambda data, reduced: [r["file_id"] for r in data])
    assert times.peak == 2 and model.reduced > 2
    assert list(resolve(ids, index)) == [r["file_id"] for r in rows]


@pytest.mark.parametrize("count,requested,api_limit,expected", [
    (35, 80, 80, 80), (80, 80, 80, 80), (35, 80, 10, 80),
    (8, 8, 80, 8), (35, None, 80, 80), (8, None, 8, 8), (80, 500, 80, 100),
    (100, 100, 100, 100), (100, None, 100, 100),
])
def test_file_workers_above_old_limit(monkeypatch, tmp_path, cases, count, requested, api_limit, expected):
    joined, model = Barrier(count, timeout=10), FakeAI()
    names = [(f"안전보건경영방침{i}.pdf", ["안전보건방침"]) for i in range(count)]
    run, calls, _, _ = setup_run(monkeypatch, tmp_path, cases, names, [2], lambda _: joined.wait(), model)
    cfg = pipeline.load_contract_ai_config()
    cfg["CONTRACT_LLM"]["parallelism"] = str(api_limit)
    if requested is None:
        cfg.remove_option("CONTRACT_TEXT_EXTRACTOR", "file_parallelism")
    else:
        cfg["CONTRACT_TEXT_EXTRACTOR"]["file_parallelism"] = str(requested)
    run()
    assert not joined.broken and len(calls) == count and all(n == 1 for n in calls.values())
    assert model.request_times.summary()["file_limit"] == expected
    assert model.request_times.summary()["limit"] == api_limit
    assert model.packet_parallelism == api_limit


@pytest.mark.parametrize("api,requested,expected", [
    (80, 12, 12), (80, 80, 80), (80, 120, 80), (100, 100, 100), (200, 200, 100)])
def test_single_item_parallel_setting(monkeypatch, tmp_path, cases, api, requested, expected):
    model = FakeAI()
    run, _, _, _ = setup_run(monkeypatch, tmp_path, cases, [("안전보건방침.pdf", ["방침"])], [2], model=model)
    pipeline.load_contract_ai_config()["CONTRACT_LLM"].update(
        parallelism=str(api), packet_parallelism=str(requested))
    run()
    assert model.packet_parallelism == expected
    joined = Barrier(expected, timeout=10)
    with PacketPool(model.request_times.limit, model.request_times) as pool:
        model.packet_pool = pool
        assert sorted(ordered_packets(model, range(expected), lambda _: joined.wait())) == list(range(expected))


def test_image_lookahead_with_many_files():
    stats = RequestTimes(80, 24)
    stats.add("files", 24)
    assert stats.image_window(80) == 7 and stats.image_window(4) == 4
    stats.add("files", -23)
    assert stats.image_window(80) == 80


@pytest.mark.parametrize("configured,limit", [(None, 100), (80, 80), (100, 100), (101, 100)])
def test_image_preparation_ceiling(tmp_path, configured, limit):
    from configparser import ConfigParser
    from contract_evaluation_ai.document_extraction import HybridDocumentTextExtractor
    from contract_evaluation_ai.evidence_extraction import EvidenceReader
    cfg = ConfigParser()
    cfg["CONTRACT_LLM"] = dict(parallelism="100", calls_per_minute="200")
    cfg["CONTRACT_TEXT_EXTRACTOR"] = {} if configured is None else dict(image_parallelism=str(configured))
    reader = EvidenceReader(HybridDocumentTextExtractor(cfg, FakeAI()), tmp_path, None)
    assert reader.parallelism == limit
    assert RequestTimes(100).image_window(reader.parallelism) == limit


def test_retry_metrics_and_separate_timeouts(gateway):
    client, post, _ = gateway
    client.request_times = RequestTimes(80)
    client.text_timeout = 240
    post.side_effect = [ReadTimeout(), response(), response()]
    client._invoke_json("test", "text")
    client._invoke_json("test", [{"type":"text", "text":"image"}])
    assert [c.kwargs["timeout"] for c in post.call_args_list] == [240, 240, 180]
    stats = client.request_times.summary()
    assert stats["calls"] == {"text":2, "image":1}
    assert stats["retries"] == stats["recovered"] == stats["timeout"] == stats["peak"] == 1
    assert stats["active"] == stats["backoff"] == 0


def test_cancel_during_retry(gateway):
    client, post, _ = gateway
    stop = Event()
    def timeout(*args, **kwargs):
        stop.set()
        raise ReadTimeout()
    post.side_effect = timeout
    with run_claim(1, "owner", stop), pytest.raises(RunOwnershipLost):
        client._invoke_json("test", "text")
    assert post.call_count == 1
