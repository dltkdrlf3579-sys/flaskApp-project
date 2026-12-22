"""Real isolated renderers and a deliberately wedged child, no external API."""
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import closing
import logging
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from contract_evaluation_ai import pdf_process as pdf
from contract_evaluation_ai.worker_log import configure_worker_log
from contract_evaluation_ai.run_store import run_claim, RunOwnershipLost
from test_contract_evidence import make_pdf

OPTIONS = dict(slides=False, order=None, sheets=None, item_first=True, target=None, persistent=True)


def config(retries=1):
    cfg = ConfigParser()
    cfg["CONTRACT_TEXT_EXTRACTOR"] = dict(pdf_parallelism="2", pdf_page_timeout_seconds="10")
    cfg["CONTRACT_EVALUATION_AI"] = dict(file_retry_count=str(retries))
    return cfg


def frozen_child():
    program = """
import sys, time, json
json.loads(sys.stdin.buffer.readline())
print(json.dumps(dict(total=2, starts={})), flush=True)
assert int(sys.stdin.buffer.readline())==0
print(json.dumps(dict(native='kept', column=None, visual=False, image=False)), flush=True)
assert int(sys.stdin.buffer.readline())==1
time.sleep(90)
"""
    return subprocess.Popen([sys.executable, "-u", "-c", program],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def test_stalled_second_page_does_not_block_other_pdf_or_replay_first(monkeypatch, tmp_path):
    path = tmp_path / "sample.pdf"
    make_pdf(path, ["do not read twice", "page two"])
    children = []
    original = pdf._start
    def start():
        proc = original() if children else frozen_child()
        children.append(proc)
        return proc
    monkeypatch.setattr(pdf, "_start", start)
    def other():
        with pdf.isolated_pages(path, OPTIONS, config(), tmp_path) as (_, _, read):
            return read(0)[0]
    with pdf.isolated_pages(path, OPTIONS, config(), tmp_path) as (_, _, read):
        assert read(0)[0] == "kept"
        with ThreadPoolExecutor(2) as pool:
            blocked = pool.submit(read, 1)
            assert pool.submit(other).result(9) == "do not read twice"
            assert not blocked.done() and children[0].poll() is None
            assert blocked.result(20)[0] == "page two"
    assert len(children) == 3 and all(c.poll() is not None for c in children)
    assert children[0].returncode != 0 and children[1].returncode == children[2].returncode == 0
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("cancel", [True, False])
def test_cancel_or_exhaustion_reaps_child(monkeypatch, tmp_path, cancel):
    child = frozen_child()
    monkeypatch.setattr(pdf, "_start", lambda: child)
    cfg = config(0)
    cfg["CONTRACT_TEXT_EXTRACTOR"]["pdf_page_timeout_seconds"] = "1"
    stop = Event()
    with run_claim(1, "owner", stop):
        with pytest.raises(RunOwnershipLost if cancel else pdf.PdfProcessFailed):
            with pdf.isolated_pages(tmp_path/"dummy", OPTIONS, cfg, tmp_path) as (_, _, read):
                assert read(0)[0] == "kept"
                if cancel:
                    stop.set()
                read(1)
    assert child.poll() is not None


def test_worker_log_utf8_rotation_and_privacy(tmp_path):
    path = tmp_path / "logs"/"worker.log"
    cfg = config()
    cfg["CONTRACT_EVALUATION_AI"]["worker_log_path"] = str(path)
    log = logging.Logger("test", logging.INFO)
    configure_worker_log(cfg, log)
    configure_worker_log(cfg, log)
    handler, = log.handlers
    with closing(handler):
        log.error("unrelated portal message")
        try:
            raise ValueError("secret evidence and token")
        except ValueError:
            entry = log.makeRecord("test", logging.ERROR, pdf.__file__, 9,
                                   "계약평가 PDF job=%s", (5,), sys.exc_info())
            log.handle(entry)
        assert handler.backupCount == 5 and handler.maxBytes > 0
        handler.doRollover()
        log.handle(entry)
    for file in [path, Path(str(path)+".1")]:
        data = file.read_text(encoding="utf-8")
        assert "계약평가 PDF job=5" in data and "ValueError" in data
        assert "secret" not in data and "unrelated" not in data
