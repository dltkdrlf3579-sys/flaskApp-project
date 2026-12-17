"""One run, one future per attachment. An item opens its next source only on demand."""
from contextvars import copy_context
from threading import Lock
import re

from .applicability import _form_title
from .guide import compact, guide_ids, supplementary_ids
from .quick_checks import SINGLE


def dispatch(pool, fn, *args):
    return pool.submit(copy_context().run, fn, *args)


def form_name(name):
    return bool(_form_title(name, filename=True))


def is_combined(name):
    return bool(re.search(r"합본|통합본|일괄|전체자료|전체증빙|모음|일체", compact(name)))


def primary_keys(name):
    ids = guide_ids(name)
    # An organisation chart gives names for inspection matching. It does not
    # establish an appointment by itself, nor should it block a certificate pair.
    if "EHS-05" in ids and not re.search(r"선임|수료|위탁", name):
        ids -= {"EHS-06", "EHS-07", "EHS-08"}
    if "EHS-21" in ids:
        ids.add("EHS-20")
    return ids


class DocumentBank:
    def __init__(self, attachments, pool, process, hints, *, selective):
        self.files = {str(a["id"]): a for a in attachments}
        self.lock = Lock()
        self.pool = pool
        self.process = process
        self.pending = {}
        self.selective = selective
        self.hints = hints
        self._inferred = None
        self.strong = {k: primary_keys(a["file_name"]) for k, a in self.files.items()}
        self.weak = {k: supplementary_ids(a["file_name"]) for k, a in self.files.items()}
        self.forms = {k for k, a in self.files.items() if form_name(a["file_name"])}
        self.mixed = {k for k, a in self.files.items() if is_combined(a["file_name"])}
        self.anonymous = {k for k in self.files if not self.strong[k]} - self.forms

    def inferred(self):
        # No filename LLM call at all on a successful, already named selection.
        with self.lock:
            if self._inferred is None:
                self._inferred = self.hints()
            pending = self._inferred
        return pending.result()

    def get(self, ids):
        with self.lock:
            for k in ids:
                if k not in self.pending:
                    self.pending[k] = dispatch(self.pool, self.process, self.files[k])
            tasks = [(k, self.pending[k]) for k in ids]
        return {k: task.result() for k, task in tasks}

    def ordered(self, ids):
        return [k for k in self.files if k in ids]

    def form_files(self):
        if not self.selective:
            return list(self.files)
        return self.ordered(self.forms | self.mixed | (set() if self.forms else self.anonymous))

    def primary(self, key):
        if not self.selective:
            return list(self.files)
        chosen = [k for k in self.files if key in self.strong[k] and k not in self.forms]
        if not chosen and self.anonymous:
            hints = self.inferred()
            chosen = [k for k in self.anonymous if key in hints.get(k, ())]
            chosen = self.ordered(set(chosen))
        return chosen[:1] if key in SINGLE else chosen

    def extra(self, key, used, exhaustive=False):
        if not self.selective:
            return []
        # An AI filename guess is never sufficient to exclude a renamed/merged file.
        # Use a stable candidate list: a different I/O completion order must
        # not change which proofs are considered.
        return [k for k in self.files if k not in used and (
            k in self.anonymous or k in self.mixed or key in self.weak[k] or
            key in self.strong[k] or (exhaustive and k not in self.forms))]

    def ready(self):
        with self.lock:
            return {k: t.result() for k, t in self.pending.items() if t.done()}


def incomplete_for(key, documents, hints):
    for fid, doc in documents.items():
        if doc and set(doc["counts"]) == {"ok"} and not doc.get("sampled"):
            continue
        possible = set(hints.get(fid, ()))
        if doc:
            for group in ("unit_routes", "secondary_routes"):
                for ids in doc.get(group, {}).values():
                    possible.update(ids)
        if not possible or key in possible:
            return True
    return False
