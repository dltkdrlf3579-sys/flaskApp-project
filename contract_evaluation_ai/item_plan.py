"""One run, one future per attachment. An item opens its next source only on demand."""
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextvars import copy_context
from threading import Lock
import re

from .applicability import _form_title
from .guide import compact, filename_ids, guide_ids, supplementary_ids
from .quick_checks import SINGLE
from .run_store import check_cancelled, file_scope
from .timing import FileProgress


def dispatch(pool, fn, *args):
    return pool.submit(copy_context().run, fn, *args)


def form_name(name):
    return bool(_form_title(name, filename=True))


def is_combined(name):
    return bool(re.search(r"합본|통합본|일괄|전체자료|전체증빙|모음|일체", compact(name)))


IMAGE_PROFILES = {
    "EHS-04": "-executive-check-v2",
    "EHS-07": "-supervisor-appointment-v2",
    "EHS-11": "-supervisor-months-v1",
    "EHS-13": "-hire-sessions-v3",
    "EHS-18": "-general-roster-v6",
    "EHS-19": "-special-table-v1",
    "EHS-23": "-accident-table-v3",
}


def image_profile(name):
    """Use the same version for the saved manifest and the per-image response."""
    if form_name(name):
        return None, "-scope-detail-v4"
    if is_combined(name):
        return None, ""
    ids = filename_ids(name)
    # The word 점검표 by itself adds both inspection routes to the CEO form.
    if "EHS-04" in ids and ids <= {"EHS-04", "EHS-10", "EHS-11"}:
        ids = {"EHS-04"}
    if ids == {"EHS-10", "EHS-11"}:
        return None, "-inspection-months-v1"
    if "EHS-21" in ids and ids <= {"EHS-20", "EHS-21"}:
        return "EHS-21", "-emergency-contacts-v1"
    target = next(iter(ids)) if len(ids) == 1 and ids <= IMAGE_PROFILES.keys() else None
    return target, IMAGE_PROFILES.get(target, "")


def primary_keys(name):
    ids = filename_ids(name)
    # An organisation chart gives names for inspection matching. It does not
    # establish an appointment by itself, nor should it block a certificate pair.
    if "EHS-05" in ids and not re.search(r"선임|수료|위탁", name):
        ids -= {"EHS-06", "EHS-07", "EHS-08"}
    if "EHS-21" in ids and "EHS-21" in guide_ids(name):
        ids.add("EHS-20")
    return ids


def previous_keys(attachment):
    """Only a routing hint for the same immutable input, never a stored score."""
    info = attachment.get("previous_routes")
    if not isinstance(info, dict) or not attachment.get("file_sha256"):
        return set()
    ids = info.get("unit_candidates")
    if not isinstance(ids, dict):
        return set()
    return {key for key, count in ids.items() if re.fullmatch(r"EHS-\d\d", key)
            and isinstance(count, int) and count > 0}


class DocumentBank:
    def __init__(self, attachments, pool, process, hints, *, selective, idle_seconds=300, on_stall=None,
                 retry_count=0, retry_pool=None):
        self.files = {str(a["id"]): a for a in attachments}
        self.lock = Lock()
        self.pool = pool
        self.process = process
        self.pending = {}
        self.idle_seconds = idle_seconds
        self.on_stall = on_stall
        self.retry_count = retry_count
        self.retry_pool = retry_pool
        self.attempt_pool = {}
        self.progress = {k: FileProgress(k) for k in self.files}
        self.stalled = {}
        self.selective = selective
        self.hints = hints
        self._inferred = None
        self._recheck = None
        self.strong = {k: primary_keys(a["file_name"]) for k, a in self.files.items()}
        self.previous = {k: previous_keys(a) for k, a in self.files.items()}
        self.indexed = {k for k, a in self.files.items() if self.previous[k] and
                        a["previous_routes"].get("unclassified_units") == 0 and
                        not a["previous_routes"].get("sampled")}
        self.weak = {k: supplementary_ids(a["file_name"]) for k, a in self.files.items()}
        self.forms = {k for k, a in self.files.items() if form_name(a["file_name"])
                      and not is_combined(a["file_name"])}
        self.prior_forms = {k for k, a in self.files.items() if a.get("file_sha256") and
                            isinstance(a.get("previous_routes"), dict) and a["previous_routes"].get("contains_declaration")}
        self.mixed = {k for k, a in self.files.items() if is_combined(a["file_name"])}
        self.anonymous = {k for k in self.files if not self.strong[k]} - self.forms - self.indexed

    def overlap_candidates(self, selected):
        """Only unexplained cues for items without ordinary candidate files."""
        if not self.selective:
            return {}
        missing = set(selected) - set().union(*self.strong.values(), *self.previous.values())
        missing = {key for key in missing if not self.extra(key, ())}
        choices = {}
        for fid, attachment in self.files.items():
            if not self.strong[fid] or fid in self.forms or fid in self.prior_forms or fid in self.mixed:
                continue
            other = supplementary_ids(attachment["file_name"], covered=self.strong[fid]) & missing
            if other:
                choices[fid] = other
        return choices

    def recheck(self, key, candidates, lookup):
        if not any(key in ids for ids in candidates.values()):
            return []
        # One filename-only request shared by all missing items, including
        # concurrent ones. Do not hold the document lock while waiting on HTTP.
        with self.lock:
            if self._recheck is None:
                with file_scope(None):
                    self._recheck = lookup()
            pending = self._recheck
        accepted = pending.result()
        return [fid for fid, ids in candidates.items()
                if key in ids and key in accepted.get(fid, ())][:1]

    def inferred(self):
        # No filename LLM call at all on a successful, already named selection.
        with self.lock:
            if self._inferred is None:
                # One shared lookup must not inherit one late file's cancellation.
                with file_scope(None):
                    self._inferred = self.hints()
            pending = self._inferred
        return pending.result()

    def _start(self, k, pool, retry):
        progress = FileProgress(k, retry)
        self.progress[k] = progress
        self.attempt_pool[k] = pool
        # Bind the attempt at submission. A delayed thread must never borrow
        # the cancellation token of its successor.
        self.pending[k] = dispatch(pool, self.process, self.files[k], progress)

    def get(self, ids):
        ids = list(ids)
        with self.lock:
            for k in ids:
                if k not in self.pending:
                    self._start(k, self.pool, 0)
        # Do not tie every item to the slowest secondary candidate forever.
        # Time since a real step, not since submit. API calls run on other
        # threads and report activity against this same file.
        if self.on_stall:
            self._wait_for_files(ids)
        return {k: self._resolve(k) for k in ids}

    def _wait_for_files(self, ids):
        while True:
            check_cancelled()
            with self.lock:
                remaining = {self.pending[k]: k for k in ids if k not in self.stalled and not self.pending[k].done()}
            if not remaining:
                return
            _, pending = wait(remaining, timeout=min(2, self.idle_seconds), return_when=FIRST_COMPLETED)
            for task in pending:
                k = remaining[task]
                with self.lock:
                    if self.pending[k] is not task or k in self.stalled or task.done():
                        continue
                    check_cancelled()
                    progress = self.progress[k]
                    pool = self.attempt_pool[k]
                    stranded = progress.step == "queued" and (self.stalled or any(
                        p.retry for p in self.progress.values())) and not any(
                        not t.done() and self.attempt_pool[i] is pool and i not in self.stalled and self.progress[i].step != "queued"
                        for i, t in self.pending.items())
                    if not progress.expire(self.idle_seconds, stranded=stranded):
                        continue
                    pool.detach(task)
                    if progress.retry < self.retry_count:
                        retry = progress.retry + 1
                        self._start(k, self.retry_pool(retry), retry)
                        continue
                    fallback = self.stalled[k] = Future()
                try:
                    fallback.set_result(self.on_stall(self.files[k], progress.step))
                except BaseException as exc:
                    fallback.set_exception(exc)
                    raise

    def _resolve(self, k):
        # All callers use the same result even if a late task notices the
        # cancellation and exits before the fallback has finished saving.
        with self.lock:
            selected = self.stalled.get(k, self.pending[k])
        return selected.result()

    def ordered(self, ids):
        return [k for k in self.files if k in ids]

    def form_files(self):
        if not self.selective:
            return list(self.files)
        named = self.forms | {k for k in self.mixed if form_name(self.files[k]["file_name"])}
        if named or self.prior_forms:
            return self.ordered(named | self.prior_forms)
        return self.ordered(self.mixed | {k for k in self.files if not self.strong[k] and
                            (not self.weak[k] or re.search("확인|법적|대상여부", self.files[k]["file_name"]))})

    def primary(self, key):
        if not self.selective:
            return list(self.files)
        chosen = [k for k in self.files if key in self.strong[k] and k not in self.forms]
        if key == "EHS-21":
            dedicated = [k for k in chosen if filename_ids(self.files[k]["file_name"]) == {key}]
            if dedicated:
                return dedicated
        if chosen and key in {"EHS-14", "EHS-20"}:
            # Historical matches in e.g. an SOP stay eligible via extra().
            return chosen
        chosen += [k for k in self.files if key in self.previous[k] and not self.strong[k] and k not in self.forms]
        if not chosen:
            chosen = [k for k in self.files if k in self.anonymous and key in self.weak[k]]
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
        candidates = []
        for k in self.files:
            if k in used or k in self.forms:
                continue
            if k in self.mixed or key in self.strong[k] or key in self.previous[k]:
                candidates.append(k)
            elif k in self.indexed:
                continue
            elif k in self.anonymous and (not self.weak[k] or key in self.weak[k]):
                candidates.append(k)
            elif exhaustive and not used and not self.indexed and not self.anonymous and not self.mixed:
                # No candidate at all on a first run. Verify absence before a missing-file penalty.
                candidates.append(k)
        return candidates

    def ready(self):
        with self.lock:
            keys = [k for k, t in self.pending.items() if t.done() or k in self.stalled]
        return {k: self._resolve(k) for k in keys}

    def missing_submission(self, key, opened):
        """Called only after a positive declaration. Never penalise an unreadable candidate."""
        if not self.files or not self.forms or not self.selective or any(
                key in self.strong[fid] or key in self.previous[fid] for fid in self.forms):
            return False
        # A letter of appointment or a chart helps check the inspector's name,
        # but by itself is not a site inspection log.
        def supporting_only(fid, doc):
            if key != "EHS-10" or fid in self.mixed:
                return False
            name = compact(self.files[fid]["file_name"])
            if not re.search("조직도|선임|위임장|수료증", name) or key in self.weak[fid]:
                return False
            from .assessment_documents import evidence_records
            return not any(key in supplementary_ids(row["text"]) for row in evidence_records([doc]))

        def absent(group):
            for fid, doc in group.items():
                if (not doc or doc.get("sampled") or set(doc["counts"]) != {"ok"}
                        or not doc.get("extracted_char_count") or not doc.get("unit_routes")):
                    return False
                if supporting_only(fid, doc):
                    continue
                if key in self.strong[fid] or key in self.weak[fid] or key in self.previous[fid]:
                    return False
                for unit, ids in doc["unit_routes"].items():
                    if not ids or key in ids or key in doc.get("secondary_routes", {}).get(unit, ()):
                        return False
            return True

        if not absent(opened):
            return False
        # Extra files are shared with the ordinary evidence search, even if this
        # check cannot decide. An unknown filename must not be a zero by itself.
        more = self.get(self.extra(key, opened))
        opened.update(more)
        return absent(more)


def incomplete_for(key, documents, hints):
    for fid, doc in documents.items():
        # A validated montage decision skipped irrelevant pages deliberately.
        # A different item's early stop is not complete coverage of this one.
        if doc and set(doc["counts"]) == {"ok"} and (
                not doc.get("sampled") or (doc.get("montage", {}).get("skipped")
                                          and doc.get("extracted_char_count") and key in hints.get(fid, ()))):
            continue
        possible = set(hints.get(fid, ()))
        if doc:
            for group in ("unit_routes", "secondary_routes"):
                for ids in doc.get(group, {}).values():
                    possible.update(ids)
        if not possible or key in possible:
            return True
    return False
