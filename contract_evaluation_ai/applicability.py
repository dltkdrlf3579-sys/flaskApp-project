"""Read the supplier's declaration once and share its cited decisions across items."""
import logging
import re

from .assessment_documents import evidence_records
from .aggregation import overflow
from .evidence import _original_quote, _pack, _wire
from .run_store import RunOwnershipLost


RISK_SUBCONTRACT = "EHS-09:R10"
SUBCONTRACT_ROWS = (5,)
ITEM_ROWS = {
    "EHS-06": (1,), "EHS-10": (1,), "EHS-08": (2, 3), "EHS-15": (4,),
    RISK_SUBCONTRACT: SUBCONTRACT_ROWS,
    "EHS-16": SUBCONTRACT_ROWS, "EHS-17": SUBCONTRACT_ROWS, "EHS-19": (6,),
}
LABELS = {1: "안전보건관리책임자", 2: "안전관리자", 3: "보건관리자",
          4: "특별안전보건교육", 5: "하도사", 6: "특수건강검진"}
ROW_NAMES = {1: ("안전보건관리책임자",), 2: ("안전관리자", "안전보건관리담당자"),
             3: ("보건관리자",), 4: ("특별안전보건교육", "특별교육"),
             5: ("하도사", "재하도", "도급협의체"), 6: ("특수건강검진", "특수건강진단")}


def _candidate(row):
    text = re.sub(r"\s+", "", row["text"])
    return (not row.get("reference_only") and "(참조)" not in row["location"] and
            ("대상여부확인" in text or "대상여부확인" in re.sub(r"\s+", "", row["file_name"])
             or any(term in text for term in ("검토결과", "비대상", "위탁선임", "자체선임"))
             or ("대상" in text and any(s in text for names in ROW_NAMES.values() for s in names))))


def _declaration_records(documents):
    for doc in documents:
        name = re.sub(r"\s+", "", doc["file_name"])
        if not any(s in name for s in ("법적대상여부", "법적용대상여부", "별첨2-1")):
            # Mixed/renamed files are recognised by the form itself, including its second page.
            for row in evidence_records([doc]):
                text = re.sub(r"\s+", "", row["text"])
                if "법적대상여부확인" in text or ("검토결과" in text and "판정기준" in text):
                    break
            else:
                continue
        yield from (row for row in evidence_records([doc]) if _candidate(row))


def _training_numbers(text):
    # A range must not silently become just its final number.
    numbers = set()
    for match in re.finditer(r"(\d+)\s*(?:호?\s*[~～–-]\s*제?\s*(\d+)\s*호|(?=호|[,·，]))", text):
        first = int(match[1])
        last = int(match[2] or first)
        if first < 1 or last < first or last - first > 100:
            return ()
        numbers.update(range(first, last + 1))
    return tuple(sorted(numbers))


def _read_batches(client, instruction, batches):
    for group in batches:
        pending = [(group, 0)]
        while pending:
            batch, depth = pending.pop()
            payload = [dict(id=str(i), text=r["text"], location=r["location"], file=r["file_name"])
                       for i, r in enumerate(batch)]
            try:
                response = client.read_facts(instruction, _wire(payload))
                if not isinstance(response, dict) or not isinstance(response.get("rows"), list):
                    raise ValueError("확인서의 대상 여부 응답 누락")
            except RunOwnershipLost:
                raise
            except Exception as exc:
                code = getattr(exc, "status_code", None)
                if code in (401, 403):
                    raise
                if len(batch) > 1 and (overflow(exc) or (depth < 2 and code not in (400, 429))):
                    mid = len(batch) // 2
                    pending.extend([(batch[mid:], depth+1), (batch[:mid], depth+1)])
                elif overflow(exc) and len(batch[0]["text"]) > 64:
                    row = batch[0]
                    text = row["text"]
                    mid = text.rfind("\n", len(text) // 4, 3 * len(text) // 4)
                    mid = mid if mid > 0 else len(text) // 2
                    pending.extend([([dict(row, text=text[mid:])], depth+1),
                                    ([dict(row, text=text[:mid])], depth+1)])
                else:
                    logging.warning("계약평가 확인서 일부 응답 실패 (%s), 첨부 ID %s",
                                    type(exc).__name__, batch[0]["file_id"])
                continue
            yield batch, payload, response


def read_declaration(documents, client, prompt, limit, company):
    rows = {}
    instruction = prompt + "\n평가 업체: " + _wire(company)
    budget = limit - len(instruction.encode("utf-8")) - 512
    if budget < 512:
        raise ValueError("법적 대상 여부 확인서 판독 요청 한도가 부족합니다.")
    for batch, payload, response in _read_batches(client, instruction, _pack(_declaration_records(documents), budget)):
        for entry in response["rows"]:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("row")).strip()
            source = str(entry.get("id")).strip()
            if key not in {str(k) for k in LABELS} or source not in {r["id"] for r in payload}:
                continue
            key = int(key)
            record = batch[int(source)]
            quote = _original_quote(record["text"], entry.get("quote"))
            if not quote:
                continue
            value = _original_quote(quote, entry.get("selection"))
            compact = re.sub(r"\s+", "", quote)
            if not any(s in compact for s in ROW_NAMES[key]):
                continue
            state = entry.get("state")
            numbers = ()
            if state not in ("yes", "no", "unclear"):
                continue
            if state != "unclear":
                # An excerpt may stop before the rest of a printed list of choices.
                pos = record["text"].index(quote) + len(quote)
                following = record["text"][pos:pos + 48].lstrip(" \n\t|　")
                if not isinstance(value, str) or not value.strip() or value not in quote:
                    state = "unclear"
                elif (re.match(r"[/／]\s*(?:비대상|위탁선임)", following)
                      or (key == 1 and value.strip() == "대상" and
                          ("예시)" in quote or following.startswith("예시)")))):
                    state = "unclear"
                elif state == "no" and not re.search(r"비\s*대상|해당\s*없|미해당|대상\s*아님|[Xx✗☒]", value):
                    state = "unclear"
                elif state == "yes" and ("비대상" in "".join(value.split()) or
                      ("비대상" in compact and "대상" not in compact.replace("비대상", "")) or
                      not re.search(r"대상|선임|[○Oo✓☑]|\d+\s*호", "".join(value.split()))):
                    state = "unclear"
                elif ("예시)" in value or "00호" in value or
                      (re.search(r"(?:대상(?:\([^)]*\))?|위탁선임)[/／]비대상", compact)
                       and not re.search(r"[☑✓✔■●]", value))):
                    state = "unclear"
                elif state == "yes" and key == 4:
                    # A supplier can enter the codes in the adjacent detailed-results cell.
                    detail = _original_quote(quote.partition("예시)")[0], entry.get("training_numbers_text"))
                    if detail and re.fullmatch(r"[\s\d제호,·，~～–-]+", detail):
                        numbers = _training_numbers(detail)
                    numbers = tuple(sorted(set(numbers) | set(_training_numbers(value))))
            evidence = dict(file_id=record["file_id"], file_name=record["file_name"],
                            location=record["location"], unit_key=record["unit_key"],
                            condition="법적 대상 여부 확인서", evidence_summary=quote)
            rows.setdefault(key, []).append((state, numbers, evidence))
    return rows


def item_scope(item_id, rows):
    evidence, statuses, descriptions = [], [], []
    for key in ITEM_ROWS[item_id]:
        entries = rows.get(key, [])
        # PDF text often shows the printed alternatives while the image shows the mark.
        resolved = {(e["file_id"], e["location"]) for state, _, e in entries
                    if state in ("yes", "no") and e and "location" in e}
        entries = [(state, codes, e) for state, codes, e in entries
                   if state != "unclear" or (e.get("file_id"), e.get("location")) not in resolved]
        evidence.extend(e for _, _, e in entries if e and e not in evidence)
        decisions = {(state, nums) for state, nums, _ in entries}
        state, nums = next(iter(decisions)) if len(decisions) == 1 else ("unclear", ())
        if key == 4 and entries and all(s == "yes" and n for s, n, _ in entries):
            by_file = {}
            for _, codes, source in entries:
                by_file.setdefault(source["file_id"], set()).update(codes)
            groups = {tuple(sorted(codes)) for codes in by_file.values()}
            if len(groups) == 1:
                state, nums = "yes", groups.pop()
        missing_numbers = key == 4 and state == "yes" and not nums
        if missing_numbers:
            state = "unclear"
        statuses.append(state)
        label = {"unclear": "검토 결과 확인 필요", "yes": "대상", "no": "비대상"}[state]
        if not entries:
            label = "작성된 검토 결과 미확인"
        if missing_numbers:
            label = "대상 (특별교육 대상 호수 확인 필요)"
        if nums:
            label += " (" + ", ".join(f"제{n}호" for n in nums) + ")"
        descriptions.append(f"{LABELS[key]} {label}")
    status = ("review_required" if "unclear" in statuses else
              "not_applicable" if all(s == "no" for s in statuses) else "applicable")
    return status, "법적 대상 여부 확인서 · " + ", ".join(descriptions), evidence
