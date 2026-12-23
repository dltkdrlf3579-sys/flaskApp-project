"""Use filenames to find candidates and check individual units of mixed submissions."""
from collections import Counter
from hashlib import sha256
from itertools import islice
import json
import logging
from pathlib import Path
import re
from uuid import uuid4

from .assessment_documents import evidence_records
from .applicability import _form_record
from .evidence import _pack, _wire
from .guide import SEPARATE, compact, filename_ids, guide_ids, supplementary_ids
from .packets import ordered_packets
from .run_store import RunOwnershipLost


CATALOG = {f"EHS-{number:02d}" for number in range(1, 26)}
NAME_TASK = "\n파일명만 보고 유력한 후보를 고른다. 오타·약어·확장자를 고려한다."
BODY_TASK = "\n각 영역의 실제 내용으로 후보를 다시 고른다. 파일명 후보 밖의 항목도 모두 고려한다. 파일명 후보: "


def _matches(answer, size):
    if not isinstance(answer, dict) or not isinstance(answer.get("routes"), list):
        return None
    expected = {str(i) for i in range(size)}
    matches = {}
    for row in answer["routes"]:
        if not isinstance(row, dict):
            return None
        source, items = str(row.get("source")), row.get("items")
        if source not in expected or source in matches or not isinstance(items, list):
            return None
        if any(type(n) is not int or not 1 <= n <= 25 for n in items):
            return None
        matches[source] = {f"EHS-{n:02d}" for n in items}
    return matches if matches.keys() == expected else None


def _route(client, instruction, rows, limit):
    # Empty matches remain available for a second pass, never as universal proof.
    budget = limit - len(instruction.encode("utf-8")) - 512
    if budget < 512:
        return {}, False
    routes = {}
    complete = True

    def batches():
        for packed in _pack(rows, budget):
            remaining = iter(packed)
            while batch := list(islice(remaining, 32)):
                yield batch

    def classify(batch):
        payload = [dict(row, source=str(i)) for i, row in enumerate(batch)]
        try:
            return batch, _matches(client.route_sources(instruction, _wire(payload)), len(batch))
        except RunOwnershipLost:
            raise
        except Exception as exc:
            if getattr(exc, "status_code", None) in (401, 403):
                raise RuntimeError("사내 분류 API 인증 설정을 확인하세요.") from exc
            logging.warning("계약평가 분류 응답 실패 (%s), 가이드와 보조 후보로 대조합니다.", type(exc).__name__)
            return batch, None

    for batch, matches in ordered_packets(client, batches(), classify):
        complete &= matches is not None
        for i, row in enumerate(batch):
            key = row["source"]
            ids = matches[str(i)] if matches is not None else set()
            # _pack can split a long unit. Any uncertain fragment reopens the whole unit.
            if key not in routes:
                routes[key] = ids
            elif not ids or not routes[key]:
                routes[key] = set()
            else:
                routes[key].update(ids)
    return {key: sorted(ids) for key, ids in routes.items()}, complete


def filename_candidates(client, attachments, prompt, limit):
    hints = {str(a["id"]): sorted(filename_ids(a["file_name"])) for a in attachments}
    if prompt and client.mode != "mock":
        rows = (dict(source=str(a["id"]), text=a["file_name"]) for a in attachments
                if not hints[str(a["id"])])
        hints.update(_route(client, prompt + NAME_TASK, rows, limit)[0])
    return hints


def recheck_filenames(client, files, candidates, prompt, limit):
    """One optional call. Neither a classification nor the filename is evidence."""
    check = getattr(client, "recheck_filenames", None)
    if not prompt or not callable(check):
        return {}
    instruction = (prompt + NAME_TASK +
                   "\n이미 다른 항목에 분류된 파일이다. 파일명에 별도 증빙을 함께 담은 단서가 있을 때만 "
                   "각 source의 candidates 중 가장 유력한 추가 항목 하나를 items에 넣는다. "
                   "단순 관련성만 있으면 빈 배열로 답한다. 같은 항목은 가장 유력한 파일 하나만 선택한다.")
    budget = limit - len(instruction.encode()) - 512
    payload, ids = [], []
    for fid, keys in candidates.items():
        row = dict(source=str(len(ids)), text=files[fid]["file_name"],
                   candidates=sorted(int(k[-2:]) for k in keys))
        if len(_wire(payload + [row]).encode()) <= budget:
            payload.append(row)
            ids.append(fid)
    if not ids:
        return {}
    try:
        answer = _matches(check(instruction, _wire(payload)), len(ids))
    except RunOwnershipLost:
        raise
    except Exception as exc:
        if getattr(exc, "status_code", None) in (401, 403):
            raise RuntimeError("사내 분류 API 인증 설정을 확인하세요.") from exc
        logging.warning("계약평가 파일명 추가 분류 실패 (%s)", type(exc).__name__)
        return {}
    if not answer:
        return {}
    selected = {}
    for i, fid in enumerate(ids):
        valid = candidates[fid] & answer[str(i)]
        if len(valid) == 1:
            selected[fid] = valid
    return selected


def _contacts(row):
    text = row["text"]
    return (bool(re.search(r"연락망|연락처|비상연락|긴급연락|전화번호|비상전화|내선[0-9]", compact(text)))
            or bool(re.search(r"(?<!\d)0\d{1,2}[-. )]*[0-9*]{3,4}[-. ]*[0-9*]{4}(?!\d)", text)))


def overlap_records(documents, item_id):
    """A second title match can open one document, not every unrelated page."""
    for row in evidence_records(documents):
        if row.get("reference_only"):
            continue
        if item_id == "EHS-21":
            if _contacts(row):
                yield row
        elif item_id in guide_ids(row["text"]) or item_id in supplementary_ids(row["text"]):
            yield row


def index_document(client, doc, hints, items, settings, limit):
    prompt = settings.get("routing_prompt")
    doc["filename_candidates"] = hints
    if client.mode == "mock":
        return
    manifest = Path(doc["extracted_text_path"])
    instruction = (prompt or "") + BODY_TASK + _wire(hints)
    named = filename_ids(doc["file_name"])
    identity = ["guide-rev4-contacts-v1" if "EHS-21" in named else "guide-rev4-v6",
                instruction, settings["runtime"]["CONTRACT_LLM"], manifest.name]
    cache = manifest.with_suffix("." + sha256(_wire(identity).encode()).hexdigest() + ".routes")
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(saved, dict) and all(isinstance(saved.get(group), dict) and all(
                isinstance(ids, list) and all(isinstance(i, str) and i in CATALOG for i in ids)
                for ids in saved[group].values()) for group in ("primary", "secondary")):
            doc.update(unit_routes=saved["primary"], secondary_routes=saved["secondary"])
            doc["contains_declaration"] = saved.get("contains_declaration")
            if doc["contains_declaration"] is None and not named:
                doc["contains_declaration"] = any(_form_record(r) for r in evidence_records([doc])
                                                  if not r.get("reference_only"))
            return
    except (OSError, ValueError, KeyError):
        pass
    routes, secondary = {}, {}
    shared_contacts = "EHS-21" in named and len(named) > 1
    contacts = set()
    mentions = set()
    order = []

    def ambiguous():
        for r in evidence_records([doc]):
            if not r.get("reference_only") and _form_record(r):
                doc["contains_declaration"] = True
            key = r["unit_key"]
            text = r["text"]
            if shared_contacts and not r.get("reference_only"):
                if _contacts(r):
                    contacts.add(key)
                elif "연락" in compact(text):
                    mentions.add(key)
            continuation = bool(r.get("context") or re.search(
                r"서명란|서명지|참석자|참석명단|참여자|교육생|계속|[0-9]+[.)]\s*|합계|이수자", text[:160]))
            order.append((key, continuation, r.get("reference_only", False)))
            title = guide_ids(text[:160])
            body = guide_ids(text)
            if not key.startswith(("page-", "xl-print-")):
                title |= guide_ids(r["location"].partition("!")[0])
            # Recognise separate sections of a merged file, and inherit a known
            # document title on continuation pages without a repeated heading.
            primary = set(title or body or named)
            # A planning row mentioning a risk assessment or training is still
            # evidence for the plan. Do not send it as proof that work was done.
            if ("EHS-03" in named and re.search(r"목표|지표|추진계획", text + (r.get("context") or ""))
                    and re.search(r"위험성\s*평가|TBM|작업\s*전|예산|경영\s*자?\s*검토", text, re.I)):
                primary = {"EHS-03"}
            if named and (not title or not (title - {"EHS-06", "EHS-07", "EHS-08"})):
                primary |= named
            if "EHS-20" in named and "EHS-21" in primary:
                primary.add("EHS-20")
            secondary[key] = sorted((body | set(hints) | supplementary_ids(text + doc["file_name"])) - primary)
            if "EHS-21" in primary and "EHS-20" not in primary:
                secondary[key] = sorted(set(secondary[key]) | {"EHS-20"})
            if primary or not prompt:
                routes[key] = sorted(primary or hints)
            else:
                yield dict(source=key, location=r["location"][:120], text=text, context=r["context"])

    if prompt:
        inferred, complete = _route(client, instruction, ambiguous(), limit)
        routes.update(inferred)
    else:
        for _ in ambiguous():
            pass
        complete = True
    previous = []
    for key, continuation, reference in order:
        if reference:
            previous = []
            continue
        if continuation and previous and (not routes[key] or routes[key] == sorted(named)):
            routes[key] = previous
        if not routes[key] and previous:
            # Keep unlabelled follow-up records in the same file, particularly
            # anonymous training rosters, inspection photos and later table rows.
            if not secondary[key] or set(previous).intersection(secondary[key]):
                routes[key] = previous
            else:
                secondary[key] = sorted(set(previous).union(secondary[key]))
        routes[key] = routes[key] or hints
        previous = routes[key]
    if shared_contacts:
        # Continuation and filename inheritance can otherwise tag every drill
        # photo as a contact list, including on the secondary pass.
        relevant = contacts or mentions
        for key, ids in routes.items():
            direct = set(ids)
            if key in relevant:
                direct.add("EHS-21")
            else:
                direct.discard("EHS-21")
            routes[key] = sorted(direct or named - {"EHS-21"})
            secondary[key] = sorted(set(secondary[key]) - direct - {"EHS-21"})
    doc.update(unit_routes=routes, secondary_routes=secondary)
    if complete:
        tmp = cache.with_suffix(f".{uuid4().hex}.tmp")
        try:
            tmp.write_text(_wire(dict(primary=routes, secondary=secondary,
                                      contains_declaration=bool(doc.get("contains_declaration")))), encoding="utf-8")
            tmp.replace(cache)
        except OSError:
            logging.warning("계약평가 영역 분류 캐시 저장 실패")
        finally:
            tmp.unlink(missing_ok=True)


def routing_summary(doc):
    routes = doc.get("unit_routes", {})
    return dict(filename_candidates=doc["filename_candidates"],
                contains_declaration=bool(doc.get("contains_declaration")),
                unit_candidates=dict(Counter(item for ids in routes.values() for item in ids)),
                unclassified_units=sum(not ids for ids in routes.values()))


def item_records(documents, item_id, *, secondary=False, include_unrouted=True):
    if item_id in SEPARATE:
        return
    for doc in documents:
        routes = doc.get("unit_routes", {})
        extra = doc.get("secondary_routes", {})
        if (item_id in CATALOG and not secondary and item_id not in doc.get("filename_candidates", [])
                and not any(item_id in ids for ids in routes.values())):
            continue
        if secondary and routes and not any(item_id in ids for ids in extra.values()) and (
                item_id == "EHS-01" or all(ids or extra.get(k) for k, ids in routes.items())):
            continue
        for row in evidence_records([doc]):
            key = row["unit_key"]
            ids = routes.get(key) or doc.get("filename_candidates", [])
            direct = item_id not in CATALOG or item_id in ids
            supplement = extra.get(key, [])
            if not secondary and direct:
                yield row
            elif secondary and not direct and (
                    item_id in supplement or
                    (include_unrouted and not ids and not supplement and item_id != "EHS-01")):
                yield row
