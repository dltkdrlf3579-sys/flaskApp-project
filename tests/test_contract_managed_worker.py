"""Portal startup, process lifetime, and cross-post resource limits."""
from configparser import ConfigParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import subprocess
import sys
from threading import Event
import time
from unittest.mock import Mock

import pytest

from contract_evaluation_ai import managed_worker as managed, worker
from contract_evaluation_ai.shared_pool import SharedPool


@pytest.mark.parametrize("options,expected", [
    ({}, ["contract-worker-supervisor"]),
    ({"worker_process": "false"}, ["contract-evaluation-cleanup", "contract-evaluation-notifications",
                                   "contract-evaluation-ai"]),
    ({"worker_mode": "external"}, []),
    ({"worker_enabled": "false"}, []),
    ({"enabled": "false"}, []),
])
def test_portal_owns_only_one_supervisor(monkeypatch, options, expected):
    config = ConfigParser()
    config["CONTRACT_EVALUATION_AI"] = {"enabled": "true", "worker_enabled": "true", **options}
    monkeypatch.setattr(worker, "load_contract_ai_config", lambda: config)
    for name in ("_worker_thread", "_notification_thread", "_cleanup_thread"):
        monkeypatch.setattr(worker, name, None)
    names = []
    def spawn(**kw):
        names.append(kw["name"])
        return Mock(is_alive=lambda: True)
    monkeypatch.setattr(worker.threading, "Thread", spawn)
    for _ in range(3):
        assert worker.start_contract_evaluation_worker() == bool(expected)
    assert names == expected


def test_supervisor_restarts_crashed_process_after_backoff(monkeypatch):
    enabled = iter([True, True, False])
    monkeypatch.setattr(managed, "_enabled", lambda: next(enabled))
    sleeps = []
    monkeypatch.setattr(managed.time, "sleep", sleeps.append)
    from unittest.mock import MagicMock
    start = MagicMock()
    start.return_value.__enter__.return_value.poll.return_value = 1
    monkeypatch.setattr(managed, "_launch", start)
    managed.supervise()
    assert start.call_count == 2 and sleeps == [2, 4]


def test_launch_uses_portal_python_and_normal_priority_without_console(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(managed.subprocess, "Popen", launch)
    managed._launch()
    args, options = launch.call_args
    assert args[0] == [sys.executable, "-u", "-m", "contract_evaluation_ai", "--managed"]
    assert options["cwd"] == managed.PROJECT_ROOT and options["stdin"] == subprocess.PIPE
    if os.name == "nt":
        assert options["creationflags"] == (subprocess.CREATE_NO_WINDOW | subprocess.NORMAL_PRIORITY_CLASS)
    else:
        assert options["creationflags"] == 0


@pytest.mark.parametrize("unavailable", [False, True])
def test_wsgi_starts_without_a_request_even_if_worker_unavailable(monkeypatch, unavailable):
    import runpy
    from types import SimpleNamespace
    from flask import Flask
    import contract_evaluation_ai
    portal = Flask(__name__)
    start = Mock(side_effect=RuntimeError("worker failed") if unavailable else None)
    monkeypatch.setattr(contract_evaluation_ai, "start_contract_evaluation_worker", start)
    monkeypatch.setitem(sys.modules, "app", SimpleNamespace(app=portal))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("FLASK_ENV", "test")
    result = runpy.run_path(str(managed.PROJECT_ROOT / "wsgi.py"))
    assert result["app"] is portal
    start.assert_called_once_with()


def test_managed_process_is_singleton_and_stops_claiming_on_pipe_eof(tmp_path):
    # Real OS processes and real lock, isolated from portal jobs and production settings.
    program = """
from pathlib import Path
import sys
from contract_evaluation_ai import managed_worker as m, worker as w
m.PROJECT_ROOT = Path(sys.argv[1])
m._enabled = lambda: True
w._cleanup_loop = w.notification_loop = lambda: None
w._recover_stale_jobs = lambda config: None
from configparser import ConfigParser
config = ConfigParser()
config["CONTRACT_EVALUATION_AI"] = dict(worker_enabled='true',enabled='true',poll_seconds='1')
w.load_contract_ai_config = lambda: config
dest = m.PROJECT_ROOT / sys.argv[2]
def claim(limit):
    dest.touch()
w._claim_next_job = claim
(m.PROJECT_ROOT / (sys.argv[2] + '.ready')).touch()
import runpy
sys.argv = ["contract_evaluation_ai", "--managed"]
runpy.run_module("contract_evaluation_ai", run_name="__main__")
"""
    def await_file(name, child):
        limit = time.monotonic() + 15
        while not (tmp_path / name).exists():
            assert child.poll() is None and time.monotonic() < limit
            time.sleep(.05)

    processes = []
    def launch(name):
        p = subprocess.Popen([sys.executable, "-B", "-c", program, str(tmp_path), name],
                             stdin=subprocess.PIPE, cwd=managed.PROJECT_ROOT,
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        processes.append(p)
        return p
    try:
        first = launch("first")
        await_file("first", first)
        second = launch("second")
        await_file("second.ready", second)
        time.sleep(.4)
        assert not (tmp_path / "second").exists() and second.poll() is None
        first.stdin.close()
        assert first.wait(10) == 0
        await_file("second", second)
        second.stdin.close()
        assert second.wait(10) == 0
    finally:
        for child in processes:
            child.stdin.close()
            child.wait(10)


def test_worker_finishes_claim_before_exit(monkeypatch):
    stop, started, release = Event(), Event(), Event()
    cfg = ConfigParser()
    cfg["CONTRACT_EVALUATION_AI"] = dict(worker_enabled="true", enabled="true", job_parallelism="1")
    monkeypatch.setattr(worker, "load_contract_ai_config", lambda: cfg)
    monkeypatch.setattr(worker, "_recover_stale_jobs", lambda config: None)
    claim = Mock(return_value=42)
    monkeypatch.setattr(worker, "_claim_next_job", claim)
    monkeypatch.setattr(worker, "_execute_claim", lambda job: (started.set(), release.wait(5)))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(worker._worker_loop, stop=stop)
        assert started.wait(3)
        stop.set()
        assert not future.done()
        release.set()
        future.result(5)
        assert claim.call_count == 1


def test_four_posts_share_threads_and_each_waits_only_for_its_own_tasks():
    release, last = Event(), Event()
    running = [Event(), Event()]
    def work(event):
        event.set()
        release.wait(4)
    with ExitStack() as stack:
        pools = [stack.enter_context(SharedPool("test-files", 2)) for _ in range(3)]
        try:
            for pool, event in zip(pools, running):
                pool.submit(work, event)
            assert all(event.wait(2) for event in running)
            with SharedPool("test-files", 2):
                pools[2].submit(last.set)
                assert not last.wait(.2)
            assert not last.is_set()
        finally:
            release.set()
    assert last.is_set() and "test-files" not in SharedPool._pools
