"""Verify bounded per-post scheduling without contacting an AI service."""
from contextlib import ExitStack, nullcontext
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from flask import Flask, render_template

from contract_evaluation_ai import api_capacity
from contract_evaluation_ai.packets import PacketPool
from contract_evaluation_ai.run_store import RunOwnershipLost
from contract_evaluation_ai.settings import PROJECT_ROOT
from contract_evaluation_ai.shared_pool import SharedPool
from contract_evaluation_ai.timing import RequestTimes
from test_contract_retry import gateway, response


def _gate(group, job):
    gate = api_capacity.SharedApiCapacity(group, 100, 200)
    gate.metrics = RequestTimes(100, 100, 21)
    gate.metrics.job_id = job
    gate.metrics.pressure = gate.pressure
    return gate


@pytest.mark.parametrize("kind", ["file", "image", "text"])
def test_new_posts_get_next_available_workers_before_older_backlog(kind):
    # One post fills four threads and queues a backlog. Keep one thread
    # occupied, then release the other three in turn.
    ready = [Event() for _ in range(4)]
    release = [Event() for _ in range(4)]
    late = [Event() for _ in range(3)]
    drain = Event()
    older = Event()
    metrics = [RequestTimes() for _ in range(4)]

    def block(entered, done):
        entered.set()
        assert done.wait(10)

    with ExitStack() as stack:
        pools = [stack.enter_context(PacketPool(4, m) if kind == "text" else SharedPool(kind, 4))
                 for m in metrics]
        try:
            current = [pools[0].submit(block, start, end) for start, end in zip(ready, release)]
            assert all(start.wait(3) for start in ready)
            old = [pools[0].submit(older.set) for _ in range(100)]
            assert old.pop().cancel()
            added = [p.submit(block, start, drain) for p, start in zip(pools[1:], late)]
            for i in range(3):
                release[i].set()
                assert late[i].wait(2) and not older.is_set()
            assert all(f.running() for f in added) and current[3].running()
        finally:
            for end in release:
                end.set()
            drain.set()
        for f in current + old + added:
            f.result(timeout=5)
    assert older.is_set() and all(m.summary()["queued"] == 0 for m in metrics)


def test_single_thread_rotates_waiting_posts_and_propagates_errors():
    ready, release = Event(), Event()
    order = []
    with SharedPool("single", 1) as first, SharedPool("single", 1) as second:
        try:
            first.submit(lambda: (ready.set(), release.wait(5)))
            assert ready.wait(2)
            for i in range(3):
                first.submit(order.append, ("A", i))
                second.submit(order.append, ("B", i))
            failed = first.submit(int, "x")
            after = second.submit(lambda: 42)
        finally:
            release.set()
        with pytest.raises(ValueError):
            failed.result(timeout=3)
        assert after.result(timeout=3) == 42
    assert order == [(post, i) for i in range(3) for post in ("B", "A")]


def test_429_without_header_only_pauses_group_briefly(gateway, monkeypatch):
    client, post, sleep = gateway
    gate = _gate(uuid4().hex, 1)
    client.capacity = gate
    monkeypatch.setattr(gate, "acquire", nullcontext)
    clock = [100.]
    monkeypatch.setattr(api_capacity, "monotonic", lambda: clock[0])
    post.side_effect = [response(429), response(200)]
    client.route_sources("test", "[]")
    assert post.call_count == 2 and 30 <= sleep.call_args.args[0] <= 35
    assert gate.metrics.summary()["cooldown_s"] == 1
    assert gate.metrics.summary()["effective_limit"] == 75
    clock[0] += 31
    assert gate.metrics.summary()["effective_limit"] == 100


def test_longest_429_hint_wins_and_504_never_extends_it(monkeypatch):
    now = [200.]
    monkeypatch.setattr(api_capacity, "monotonic", lambda: now[0])
    gate = _gate(uuid4().hex, 1)
    for status, delay in [(429, 45), (429, 90), (429, 3), (504, 200)]:
        gate.pressure.feedback(status, delay, 100)
    assert gate.pressure.snapshot(100) == dict(effective_limit=75, cooldown_s=90)
    now[0] += 89
    assert gate.metrics.summary()["cooldown_s"] == 1
    now[0] += 1
    assert gate.metrics.summary()["cooldown_s"] == 0
    assert gate.metrics.summary()["effective_limit"] == 75


def test_repeated_429_does_not_compound_or_prevent_automatic_recovery(monkeypatch):
    now = [100.]
    monkeypatch.setattr(api_capacity, "monotonic", lambda: now[0])
    gate = _gate(uuid4().hex, 1)
    for _ in range(12):
        now[0] += 16
        gate.pressure.feedback(429, 0, 100)
        assert gate.metrics.summary()["effective_limit"] == 75
    assert gate.metrics.summary()["cooldown_s"] == 10
    now[0] += 10
    for _ in range(8):
        gate.pressure.feedback(200, 0, 100)
    assert gate.metrics.summary()["effective_limit"] == 87
    now[0] += 15
    assert gate.metrics.summary()["effective_limit"] == 100


def test_late_post_gets_turn_after_saturated_client_releases():
    group = _gate(uuid4().hex, 1).pressure
    with group.waiting_job(1):
        assert group.take_turn(1)
        with group.waiting_job(2):
            assert not group.take_turn(1)
            # The later post tried to reserve, but PostgreSQL had no free slot.
            assert group.take_turn(2)
            group.give_back(2)
            group.give_back(1, served=True)
            assert not group.take_turn(1)
            assert group.take_turn(2)
            group.give_back(2, served=True)
        assert group.take_turn(1)
        group.give_back(1, served=True)
    assert not group.active and not group.waiting


@pytest.mark.parametrize("reason", ["rate_wait", "slot_wait", "gateway_wait", "fair_wait"])
def test_wait_reasons_are_distinct_and_cancellation_releases_turn(monkeypatch, reason):
    gate = _gate(uuid4().hex, 1)
    if reason == "gateway_wait":
        gate.pressure.feedback(429, 90, 100)
    if reason == "rate_wait":
        gate.rate_limited = True
    reserve = Mock(return_value=(None, 1))
    monkeypatch.setattr(gate, "_reserve", reserve)

    def inspect(timeout):
        snapshot = gate.metrics.summary()
        assert snapshot["waiting"] == snapshot[reason] == 1
        assert sum(snapshot[k] for k in ("rate_wait", "slot_wait", "gateway_wait", "fair_wait")) == 1
        raise RunOwnershipLost()

    monkeypatch.setattr(gate.condition, "wait", inspect)
    with gate.pressure.waiting_job(2) if reason == "fair_wait" else nullcontext():
        with pytest.raises(RunOwnershipLost), gate.acquire():
            pytest.fail("cancelled before dispatch")
    assert reserve.call_count == int(reason in ("rate_wait", "slot_wait"))
    assert not gate.pressure.active and not gate.pressure.waiting
    assert gate.metrics.summary()["waiting"] == gate.metrics.summary()[reason] == 0


def test_panel_separates_local_use_shared_limit_and_legacy_metrics():
    app = Flask(__name__, template_folder=str(PROJECT_ROOT / "templates"))
    stats = RequestTimes(100, 100, 21).summary()
    stats.update(age=1, active=7, rate_wait=4, gateway_wait=9, fair_wait=2, effective_limit=75, cooldown_s=3)
    job = dict(id=1, attempt=1, status="running", api_metrics=stats)
    with app.test_request_context("/"):
        def panel():
            return render_template("includes/contract_evaluation_results.html", job=job,
                                   item_results=[], evaluation={}, results_by_id={})
        html = panel()
        for label in ("이 글 AI 동시 호출 <strong>7건", "전체 동시 한도 <strong>75건", "설정 100건",
                      "분당 한도 대기 4건", "429 대기 9건", "게시글 순서 대기 2건"):
            assert label in html
        for name in ("effective_limit", "cooldown_s", "gateway_wait", "fair_wait"):
            stats.pop(name)
        assert "분당 한도 또는 429 대기 4건" in panel() and "전체 동시 한도" not in panel()
        job["status"] = "completed"
        assert "분당 한도" not in panel() and "최대 동시 호출" in panel()
