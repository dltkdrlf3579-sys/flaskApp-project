"""Use filenames to find candidates and check individual units of mixed submissions."""
from collections import Counter
from hashlib import sha256
from itertools import islice
import json
import logging
from pathlib import Path
from uuid import uuid4

from .assessment_documents import evidence_records
from .evidence import _pack, _wire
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
    # An empty set means this unit must remain available to every active item.
    budget = limit - len(instruction.encode("utf-8")) - 512
    if budget < 512:
        return {}, False
    routes = {}
    complete = True
    for packed in _pack(rows, budget):
        remaining = iter(packed)
        while batch := list(islice(remaining, 32)):
            payload = [dict(row, source=str(i)) for i, row in enumerate(batch)]
            matches = None
            try:
                matches = _matches(client.route_sources(instruction, _wire(payload)), len(batch))
            except RunOwnershipLost:
                raise
            except Exception as exc:
                if getattr(exc, "status_code", None) in (401, 403):
                    raise RuntimeError("사내 분류 API 인증 설정을 확인하세요.") from exc
                logging.warning("계약평가 분류 응답 실패 (%s), 전체 후보로 대조합니다.", type(exc).__name__)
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
    if not prompt or client.mode == "mock":
        return {}
    rows = (dict(source=str(a["id"]), text=a["file_name"]) for a in attachments)
    return _route(client, prompt + NAME_TASK, rows, limit)[0]


def index_document(client, doc, hints, items, settings, limit):
    prompt = settings.get("routing_prompt")
    known = {item["item_id"] for item in items} & CATALOG
    doc["filename_candidates"] = hints
    if not prompt or client.mode == "mock" or known.issubset(hints):
        # All requested catalogue items will already read the actual contents directly.
        return
    manifest = Path(doc["extracted_text_path"])
    instruction = prompt + BODY_TASK + _wire(hints)
    identity = ["routing-v2", instruction, settings["runtime"]["CONTRACT_LLM"], manifest.name]
    cache = manifest.with_suffix("." + sha256(_wire(identity).encode()).hexdigest() + ".routes")
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(saved, dict) and all(isinstance(ids, list) and all(
                isinstance(i, str) and i in CATALOG for i in ids) for ids in saved.values()):
            doc["unit_routes"] = saved
            return
    except (OSError, ValueError):
        pass
    rows = (dict(source=r["unit_key"], location=r["location"][:120], text=r["text"], context=r["context"])
            for r in evidence_records([doc]))
    routes, complete = _route(client, instruction, rows, limit)
    doc["unit_routes"] = routes
    if complete:
        tmp = cache.with_suffix(f".{uuid4().hex}.tmp")
        try:
            tmp.write_text(_wire(routes), encoding="utf-8")
            tmp.replace(cache)
        except OSError:
            logging.warning("계약평가 영역 분류 캐시 저장 실패")
        finally:
            tmp.unlink(missing_ok=True)


def routing_summary(doc):
    routes = doc.get("unit_routes", {})
    return dict(filename_candidates=doc["filename_candidates"],
                unit_candidates=dict(Counter(item for ids in routes.values() for item in ids)),
                unclassified_units=sum(not ids for ids in routes.values()))


def item_records(documents, item_id):
    for doc in documents:
        routes = doc.get("unit_routes", {})
        for row in evidence_records([doc]):
            ids = routes.get(row["unit_key"])
            if (item_id == "EHS-11" or item_id not in CATALOG or not ids or item_id in ids
                    or item_id in doc.get("filename_candidates", [])
                    or (item_id == "EHS-10" and ({"EHS-05", "EHS-06"}.intersection(ids)
                        or any(t in row["text"] for t in ("위임", "대리서명", "대리점검"))))):
                yield row
