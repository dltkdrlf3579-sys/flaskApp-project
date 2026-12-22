"""HTTP attempt diagnostics. Never serialize prompts, paths, headers or error text."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from requests.exceptions import ConnectionError, ConnectTimeout, ReadTimeout


_log = logging.getLogger(__name__)
_log.setLevel(logging.INFO)
_scope = ContextVar("contract_http_scope", default={})
_counts = {"text": 0, "image": 0}
_lock = Lock()


def call_id():
    return uuid4().hex[:16]


def log_summary(job_id, stats):
    for kind in ("text", "image"):
        data = stats.get(kind + "_http")
        if data:
            _log.info("EHS_DIAG job=%s kind=%s %s", job_id, kind,
                      " ".join(f"{k}={v}" for k, v in data.items()))


@contextmanager
def trace_scope(*, phase=None, item=None, file_id=None, units=None, batch=None):
    fields = _scope.get().copy()
    if phase:
        fields["phase"] = phase  # internal constants only
    if item is not None:
        fields["item"] = item if re.fullmatch(r"EHS-[0-9]{2}", str(item)) else None
    if file_id is not None:
        fields["file"] = int(file_id) if re.fullmatch(r"[0-9]{1,19}", str(file_id)) else None
    if units is not None:
        fields["units"] = units
    if batch:
        fields["batch"] = batch
    token = _scope.set(fields)
    try:
        yield
    finally:
        _scope.reset(token)


def read_timeout(exc):
    # Requests can wrap a read timeout after the headers in ConnectionError.
    if not isinstance(exc, (ReadTimeout, ConnectionError)) or isinstance(exc, ConnectTimeout):
        return False
    for _ in range(4):
        if isinstance(exc, ReadTimeout) or type(exc).__name__ == "ReadTimeoutError":
            return True
        if exc is None:
            break
        exc = exc.__cause__ or exc.__context__
    return False


class Attempt:
    """One dispatch, independent of retries. Response hook runs before body download."""

    def __init__(self, metrics, kind, timeout, system, user, call, attempt):
        self.metrics = metrics
        self.kind = kind
        self.sent = self.headers = self.received = None
        self.fields = dict(job=getattr(metrics, "job_id", None), kind=kind, call=call or call_id(), attempt=attempt,
                           timeout_s=timeout, system_bytes=len(system.encode("utf-8", errors="replace")),
                           **_scope.get())
        if kind == "text":
            self.fields["input_bytes"] = len(user.encode("utf-8", errors="replace"))
        self.queued = monotonic()

    def __enter__(self):
        return self

    def dispatch(self):
        with _lock:
            _counts[self.kind] += 1
            self.fields.update(active_text=_counts["text"], active_image=_counts["image"])
        self.sent = monotonic()
        self.fields["sent_utc"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    def on_headers(self, response, **kwargs):
        self.headers = monotonic()
        self.fields["status"] = response.status_code
        # Optional upstream durations, in milliseconds. Never copy free-form headers.
        timing = response.headers.get("Server-Timing", "")[:1024]
        for stage, ms in re.findall(
                r"(?:^|,)\s*(queue|prefill|inference|decode|ttft)\s*;\s*dur=([0-9]{1,9}(?:\.[0-9]+)?)\s*(?=,|;|$)",
                timing, re.I):
            self.fields["server_" + stage.lower() + "_ms"] = round(float(ms), 2)

    def downloaded(self, response):
        self.received = monotonic()
        self.fields["status"] = response.status_code

    def tokens(self, data):
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict):
            for key in ("prompt_tokens", "completion_tokens"):
                count = usage.get(key)
                if type(count) is int and 0 <= count < 10**9:
                    self.fields[key] = count

    def __exit__(self, exc_type, error, tb):
        ended = self.received or monotonic()
        if self.sent is not None:
            with _lock:
                _counts[self.kind] -= 1
        try:
            fields = self.fields
            fields["wait_ms"] = round(((self.sent or ended) - self.queued) * 1000)
            if self.sent is None:
                stage = "local"
            else:
                fields["http_ms"] = round((ended - self.sent) * 1000)
                stage = "connect" if isinstance(error, ConnectTimeout) else "before_headers"
                if self.headers is not None:
                    fields["headers_ms"] = round((self.headers - self.sent) * 1000)
                    fields["body_ms"] = round((ended - self.headers) * 1000)
                    stage = "body"
                if self.received is not None:
                    stage = "response"
            fields["stage"] = stage
            fields["result"] = ("ok" if error is None else
                                "ReadTimeout" if self.sent and read_timeout(error) else exc_type.__name__)
            _log.info("EHS_HTTP %s", json.dumps(fields, separators=(",", ":")))
            if self.metrics is not None:
                self.metrics.record_attempt(fields)
        except Exception:
            # A diagnostic sink must not change the outcome of an evaluation.
            pass
