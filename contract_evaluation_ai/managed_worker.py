"""Keep processing outside Waitress. Only the portal owns the pipe's write end."""
import hashlib
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from .pending_uploads import cleanup_requested
from .settings import PROJECT_ROOT, load_contract_ai_config


def _enabled():
    config = load_contract_ai_config()
    section = "CONTRACT_EVALUATION_AI"
    return (config.get(section, "worker_mode", fallback="embedded").strip().lower() == "embedded"
            and config.getboolean(section, "worker_process", fallback=True)
            and all(config.getboolean(section, k, fallback=False) for k in ("enabled", "worker_enabled")))


def _launch():
    flags = 0
    if os.name == "nt":
        # A below-normal worker also lowers the priority of its PDF renderers.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.NORMAL_PRIORITY_CLASS
    return subprocess.Popen(
        [sys.executable, "-u", "-m", "contract_evaluation_ai", "--managed"],
        stdin=subprocess.PIPE, cwd=PROJECT_ROOT, creationflags=flags, close_fds=True,
    )


def supervise():
    # Never launch, sleep or wait for a child on a request thread.
    delay = 2
    while True:
        started = time.monotonic()
        try:
            if not _enabled():
                return
            with _launch() as child:
                logging.info("계약평가 별도 워커 시작 pid=%s", child.pid)
                while child.poll() is None:
                    if cleanup_requested.wait(2):
                        cleanup_requested.clear()
                        child.stdin.write(b"C")
                        child.stdin.flush()
                logging.warning("계약평가 워커 종료 pid=%s exit=%s", child.pid, child.returncode)
        except Exception:
            logging.exception("계약평가 별도 워커 실행 오류")
        if time.monotonic() - started > 60:
            delay = 2
        time.sleep(delay)
        delay = min(60, delay * 2)


def _watch_parent(fd, stop):
    try:
        while os.read(fd, 1):
            cleanup_requested.set()
    finally:
        # EOF also occurs on an abrupt Waitress exit. Drain claimed jobs with
        # their heartbeats intact, but do not take another job.
        stop.set()


def _acquire(lock, stop):
    # Multiple WSGI loaders/reloaders can overlap. OS releases the lock on
    # process exit, including a crash. Never delete a live worker's lock file.
    if os.name == "nt":
        import msvcrt
    else:
        import fcntl
    while not stop.is_set():
        try:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, PermissionError):
            stop.wait(2)
    return False


def run_managed_worker():
    from .worker import _cleanup_loop, _worker_loop, notification_loop

    stop = threading.Event()
    threading.Thread(target=_watch_parent, args=(sys.stdin.fileno(), stop), daemon=True).start()
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(PROJECT_ROOT)))).hexdigest()[:20]
    path = Path(tempfile.gettempdir()) / f"contract-worker-{key}.lock"
    with path.open("a+b") as lock:
        if not _acquire(lock, stop) or stop.is_set() or not _enabled():
            return
        from .worker_log import configure_worker_log
        configure_worker_log(load_contract_ai_config())
        logging.info("계약평가 워커 준비 pid=%s", os.getpid())
        threading.Thread(target=_cleanup_loop, name="contract-evaluation-cleanup", daemon=True).start()
        threading.Thread(target=notification_loop, name="contract-evaluation-notifications", daemon=True).start()
        _worker_loop(stop=stop)
