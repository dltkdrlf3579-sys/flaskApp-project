"""Rotating UTF-8 diagnostics for contract workers, separate from portal requests."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
from copy import copy

from .settings import PROJECT_ROOT

_guard = threading.Lock()
_folder = Path(__file__).resolve().parent


class _WorkerHandler(RotatingFileHandler):
    def filter(self, record):
        return (Path(record.pathname).parent == _folder and
                record.module not in {"assessment_documents", "evidence_extraction"})

    def format(self, record):
        # Never append arbitrary driver messages, evidence paths or model responses.
        entry = copy(record)
        if entry.exc_info:
            error, _, frame = entry.exc_info
            while frame and frame.tb_next:
                frame = frame.tb_next
            where = f" {frame.tb_frame.f_code.co_name}:{frame.tb_lineno}" if frame else ""
            entry.msg = f"{entry.getMessage()} ({error.__name__}{where})"
            entry.args = ()
        entry.exc_info = entry.exc_text = entry.stack_info = None
        return super().format(entry)


def configure_worker_log(config, root=None):
    logger = root or logging.getLogger()
    with _guard:
        if any(isinstance(h, _WorkerHandler) for h in logger.handlers):
            return
        raw = config.get("CONTRACT_EVALUATION_AI", "worker_log_path", fallback="").strip()
        path = PROJECT_ROOT / (raw or "logs/contract-evaluation-worker.log")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = _WorkerHandler(path, maxBytes=10*1024*1024, backupCount=5, encoding="utf-8")
        except OSError:
            logging.exception("계약평가 워커 로그 파일 열기 실패")
            return
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s pid=%(process)d %(module)s:%(lineno)d %(message)s"))
        logger.addHandler(handler)
