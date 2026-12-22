"""Read the supplier's declaration once and share its cited decisions across items."""
import logging
import re
import unicodedata
from pathlib import Path

from .assessment_documents import evidence_records
from .aggregation import overflow
from .evidence import _original_quote, _pack, _wire
from .run_store import RunOwnershipLost
from .request_trace import call_id, read_timeout, trace_scope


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
             5: ("하도사", "하도급사", "하도급업체", "재하도", "도급협의체"), 6: ("특수건강검진", "특수건강진단")}


class DeclarationRows(dict):
    """Preserve the reason for missing rows without recording personal data in logs."""
    def __init__(self):
        super().__init__()
        self.found = False
        self.failure = ""
        self.recheck_failure = ""
        self.number_mismatch = False
        self.rejected = set()


def _compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _form_title(value, *, filename=False):
    name = re.sub(r"[\s_·]", "", value)
    return (re.search(r"법(?:적|적용|규적용)대상(?:여부)?확인|별첨2[-‐–]1(?!\d)", name)
            or (filename and re.search(r"법(?:적|적용)대상여부|비대상확인서", name)))


def _form_record(row):
    text = _compact(row["text"])
    return bool(_form_title(text) or ("검토결과" in text and "판정기준" in text
                                      and ("제출서류" in text or any(s in text for s in LABELS.values())))
                or ("하도사운영여부" in text and "적격성평가여부" in text and "합동점검" in text))


def _candidate(row):
    text = _compact(row["text"])
    return (not row.get("reference_only") and "(참조)" not in row["location"] and
            (_form_title(text) or _form_title(row["file_name"], filename=True)
             or any(term in text for term in ("검토결과", "비대상", "위탁선임", "자체선임"))
             or any(s in text for names in ROW_NAMES.values() for s in names)))


def _declaration_records(documents, company, rows):
    number = re.sub(r"\D", "", str(company.get("business_number") or ""))
    for doc in documents:
        name = _compact(doc["file_name"])
        if re.search(r"작성예시|견본|수검가이드|sample", name, re.I):
            continue
        if not _form_title(name, filename=True) and not any(
                _form_record(r) and _candidate(r) for r in evidence_records([doc])):
            continue
        candidates = []
        for row in evidence_records([doc], include_empty_previews=True):
            if not _candidate(row):
                continue
            text = _compact(row["text"])
            if re.search(r"^(?:작성예시|견본|sample)|수검가이드", text, re.I):
                continue
            reg = re.search(r"사업자(?:등록)?번호[:|]*(\d{3}-?\d{2}-?\d{5})(?!\d)", text)
            if reg and len(number) == 10 and reg[1].replace("-", "") != number:
                rows.number_mismatch = True
                break
            candidates.append(row)
        else:
            # In a Word fallback the same table is also emitted as a paragraph
            # per cell. Those fragments cannot link a selection to its role.
            structured = any(r["unit_key"].startswith("word-table-") for r in candidates)
            for r in candidates:
                if not (structured and r["unit_key"].startswith("word-text-")):
                    yield r


# Use the lower review table, including the supplier's first-row explanation.
# Missing attachments, form examples and the upper ○/X table are not exemptions.
_LABEL = {
    1: r"안전보건관리책임자",
    2: r"안전관리자(?:\((?:안전보건)?관리담당자(?:포함)?\))?|안전보건관리담당자",
    3: r"(?<!안전)보건관리자",
    4: r"특별(?:안전보건)?교육",
    5: r"(?:재?하도(?:급업체|급사|사))(?:운영(?:여부)?)?|도급협의체회의록/합동점검",
    6: r"특수건강(?:진단|검진)",
}
_FIELD = r"(?:[|:·=*-]|[A-Z]{1,3}\d+=)*"
_STATUTE = (r"(?:[(\[]?(?:산업안전보건법|산안법)?(?:시행(?:령|규칙))?[(\[]?"
            r"별표(?:제)?\d+(?:[~∼～–-]\d+)?[)\]]{0,2})?")
_MARK = r"(?:☑|☒|✓|✔|■|●|\[[vV✓✔xX]\])"
_EMPTY = r"(?:☐|□|○|\[\])"
_SELECTION = re.compile(
    rf"{_FIELD}{_STATUTE}{_FIELD}(?:검토결과|선택결과|판정결과)?{_FIELD}"
    rf"(?:(?:{_EMPTY}(?:대상|자체선임|위탁선임)[/|,]*)*(?P<mark>{_MARK})|(?P<empty>{_EMPTY}))?"
    r"(?P<choice>비대상|해당없음|미해당|대상|자체선임|위탁선임)")


_NEXT_ROLE = re.compile(r"(?:[1-6][.)]?\|*)?(?:" + "|".join(_LABEL.values()) + ")")
_SERVICE_NOTE = "세부 검토 결과 우선 · 서비스업 상시근로자 50명 미만"
_DS_NOTE = "세부 검토 결과 · DS 계약과 무관"


def _outside_ds(detail):
    """Only an explicit exclusion of this contract, never a missing file or another customer."""
    text = re.sub(r"[\s|:·*=,()]", "", detail).upper()
    if re.search(r"예시|예를들|가정|경우|작성방법|여부|무관하지|무관한것이아|무관하나|무관하지만|관련없지", text):
        return False
    return bool(re.search(
        r"(?:삼성전자)?DS(?:부문|사업부|사업장)?(?:와의|와|의|사)?(?:본|해당|금번|현재)?(?:도급)?계약"
        r"(?:과는|에는|과|은|에|건과|건은|건)?(?:직접)?(?:무관|관련(?:이)?없|관계(?:가)?없|해당(?:이)?없|미해당|비대상|하도사미운영)",
        text))


def _manager_detail(detail):
    """Apply the supplied worksheet convention only to a filled-in first row."""
    detail = re.sub(r"[\s|:·*=,]", "", detail)
    if re.search(r"예시|견본|작성요망|작성방법|건설업|공사금액|가구제조업|식료품제조업|경우|가정|예를들|아닌|아님", detail):
        return None
    detail = detail.removeprefix("세부검토결과")
    if not detail or re.search(r"미만이아|미만아|미만이었|미만이면|미만여부|미만이나|이상.*미만", detail):
        return None
    small = re.search(r"상시(?:근로자|종업원)수?(?:가|는)?"
                      r"(?:50(?:명|인)미만|(?:[1-9]|[1-4]\d)(?:명|인)(?!이상|초과))", detail)
    if small and "서비스업" in detail and not re.search(r"이상|초과|선임|(?<!비)대상임", detail):
        return "no"
    # A bare '대상' is printed on every blank form. Require a real affirmative entry.
    if re.search(r"선임완료|선임함|선임대상임|상시근로자수?\d+(?:명|인)이상", detail) and not re.search(
            r"미만|비대상|미선임|선임하지|예정|아님|인경우", detail):
        return "yes"
    return None


def _explicit_choices(record):
    """Keep a literal, source-located snippet, even if the text model omits the row."""
    original = record["text"]
    indices = [i for i, c in enumerate(original) if not c.isspace()]
    text = "".join(original[i] for i in indices).translate(str.maketrans("：／（）｜", ":/()|"))
    for key, label in _LABEL.items():
        for hit in re.finditer(label, text):
            result = _SELECTION.match(text, hit.end())
            if not result or result["empty"]:
                continue
            start, end = indices[hit.start()], indices[result.end()-1] + 1
            if _example(original, start):
                continue
            choice = result["choice"]
            tail = text[result.end():]
            if (re.match(r"(?:사유|기준|여부|인경우|으로|예시|자|업체|아님|이아님|확인서|일경우)", tail)
                    or re.match(r"[/|,·]*(?:비대상|대상|위탁선임|자체선임)", tail)
                    or re.match(r"[/|,·]*" + _MARK, tail)
                    or (not result["mark"] and re.match(r"[/,]|[|·]*" + _EMPTY, tail))):
                continue
            state = "no" if choice in ("비대상", "해당없음", "미해당") else "yes"
            if key == 5 and state == "yes":
                # The explanation can repeat '하도사', so do not split at its
                # second occurrence. Never read into the medical examination row.
                segment = re.split(r"(?:6[.)]?\|*)?특수(?:건강)?(?:검진|진단)|(?:[1-6][.)]?\|)", tail[:160], maxsplit=1)[0]
                if _outside_ds(segment):
                    end = indices[result.end() + len(segment) - 1] + 1
                    evidence = _evidence(record, original[start:end].rstrip(" |\t\r\n"))
                    evidence["condition"] += " · " + _DS_NOTE
                    yield key, ("no", (), evidence)
                    continue
            if key == 1 and choice == "대상":
                segment = _NEXT_ROLE.split(tail[:150], maxsplit=1)[0]
                detail = _manager_detail(segment)
                if detail:
                    end = indices[result.end() + len(segment) - 1] + 1
                    evidence = _evidence(record, original[start:end].rstrip(" |\t\r\n"))
                    if detail == "no":
                        evidence["condition"] += " · " + _SERVICE_NOTE
                    yield key, (detail, (), evidence)
                    continue
            # Row 1 is preprinted as '대상'. A single choice on row 4 is
            # sufficient even when the supplier did not add training codes.
            if state == "yes" and key == 1 and not result["mark"]:
                continue
            numbers = ()
            if key == 4 and state == "yes":
                # Stop before another row, instructions or cited legislation.
                segment = re.split(r"예시|별표|작성방법|(?:[1-6][.)]?\|)?(?:하도|재하도|특수건강)",
                                   tail[:180], maxsplit=1)[0]
                if not result["mark"] and re.match(r"(?:\([^)]*\))?[/|,·]*(?:비대상|대상)", segment):
                    continue
                codes = re.match(r"[|:·(]*(?:세부검토결과[|:]*)?((?:제?\d+(?:호)?[,，·~～–-])*제?\d+호)", segment)
                if codes:
                    numbers = _training_numbers(codes[1])
                    if numbers:
                        end = indices[result.end() + codes.end() - 1] + 1
            evidence = _evidence(record, original[start:end])
            yield key, (state, numbers, evidence)


def _example(text, start):
    prefix = text[:start].rsplit("\n", 1)[-1]
    return bool(re.search(r"예시|견본|작성방법|sample", prefix, re.I)
                or re.search(r"예시\s*[:)]?\s*(?:\d+[.)|]?\s*)?$", text[:start]))


def _evidence(record, quote):
    return dict(file_id=record["file_id"], file_name=record["file_name"],
                location=record["location"], unit_key=record["unit_key"],
                condition="법적 대상 여부 확인서", evidence_summary=quote)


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


def _read_batches(client, instruction, batches, rows):
    for group in batches:
        group_id = call_id()
        pending = [(group, False)]
        while pending:
            batch, rescue = pending.pop()
            payload = [dict(id=str(i), text=r["text"], location=r["location"], file=r["file_name"])
                       for i, r in enumerate(batch)]
            try:
                with trace_scope(phase="declaration_recovery" if rescue else "declaration",
                                 units=len(batch), batch=group_id, file_id=batch[0]["file_id"]):
                    if rescue:
                        response = client.recover_facts(instruction, _wire(payload))
                    elif callable(getattr(client, "read_packet", None)):
                        response = client.read_packet(instruction, _wire(payload), divisible=len(batch) > 1)
                    else:
                        response = client.read_facts(instruction, _wire(payload))
                if not isinstance(response, dict) or not isinstance(response.get("rows"), list):
                    raise ValueError("확인서의 대상 여부 응답 누락")
            except RunOwnershipLost:
                raise
            except Exception as exc:
                code = getattr(exc, "status_code", None)
                if code in (401, 403):
                    raise
                split_timeout = (not rescue and read_timeout(exc) and len(batch) > 1
                                 and getattr(client, "max_attempts", 1) > 1
                                 and callable(getattr(client, "recover_facts", None)))
                shrink = not rescue and overflow(exc)
                if split_timeout or (shrink and len(batch) > 1):
                    mid = len(batch) // 2
                    pending.extend([(batch[mid:], split_timeout), (batch[:mid], split_timeout)])
                elif shrink and len(batch[0]["text"]) > 64:
                    row = batch[0]
                    text = row["text"]
                    mid = text.rfind("\n", len(text) // 4, 3 * len(text) // 4)
                    mid = mid if mid > 0 else len(text) // 2
                    pending.extend([([dict(row, text=text[mid:])], False), ([dict(row, text=text[:mid])], False)])
                else:
                    rows.failure = type(exc).__name__
                    logging.warning("계약평가 확인서 일부 응답 실패 (%s), 첨부 ID %s",
                                    type(exc).__name__, batch[0]["file_id"])
                continue
            yield batch, payload, response


def _recheck_preview(rows, documents, records, extractor, wanted):
    """Revisit only the most likely declaration images, including cached partial reads."""
    if getattr(getattr(extractor, "analysis_client", None), "mode", "") != "internal":
        return
    unresolved = {k for k in wanted if not any(s != "unclear" for s, _, _ in rows.get(k, ()))}
    if not unresolved:
        return
    roles = 5 not in wanted
    from .evidence_extraction import EvidenceReader

    directories = {d["file_id"]: Path(d["extracted_text_path"]).parent / "previews" for d in documents}
    pages = {}
    for record in records:
        name = record.get("preview") or ""
        if not re.fullmatch(r"[\w-]+\.png", name):
            continue
        text = _compact(record["text"])
        rank = (any(term in text for k in unresolved for term in ROW_NAMES[k]), "검토결과" in text,
                sum(term in text for term in LABELS.values()), not text)
        page = (record["file_id"], record["location"])
        if page not in pages or rank > pages[page][0]:
            pages[page] = (rank, record)
    for _, record in sorted(pages.values(), key=lambda pair: pair[0], reverse=True)[:2]:
        path = directories[record["file_id"]] / record["preview"]
        try:
            if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
                continue
            result = EvidenceReader.recheck_declaration(extractor, path, record["location"], roles=roles)
            if result.get("status") != "ok":
                continue
            if roles:
                for k, decision in _explicit_choices(dict(record, text=result["markdown"])):
                    if k in unresolved:
                        decision[2]["condition"] += f" · 하단 {k}행 이미지 재확인"
                        rows.setdefault(k, []).append(decision)
                if all(any(s != "unclear" for s, _, _ in rows.get(k, ())) for k in unresolved):
                    return
                continue
            for k, decision in _explicit_choices(dict(record, text=result["markdown"])):
                if k == 5 and _DS_NOTE in decision[2]["condition"]:
                    rows.setdefault(5, []).append(decision)
                    return
            match = re.fullmatch(r"하도사운영여부[|:](비대상|대상)", _compact(result["markdown"]))
            if match:
                state = "no" if match[1] == "비대상" else "yes"
                evidence = _evidence(record, result["markdown"])
                evidence["condition"] += " · 하단 5행 이미지 재확인"
                rows.setdefault(5, []).append((state, (), evidence))
                return
        except RunOwnershipLost:
            raise
        except Exception as exc:
            if getattr(exc, "status_code", None) in (401, 403):
                raise
            if not roles:
                rows.recheck_failure = type(exc).__name__
            logging.warning("계약평가 확인서 %s행 재판독 실패 (%s), 첨부 ID %s",
                            sorted(unresolved), type(exc).__name__, record["file_id"])


def read_declaration(documents, client, prompt, limit, company, extractor=None, wanted=(5,)):
    rows = DeclarationRows()
    instruction = (prompt + "\n1~3행은 직책, 검토 결과와 세부 검토 결과를 같은 행에서 확인한다. "
                   "사유와 표시가 다르면 사유도 포함해 원문 그대로 인용한다. 괄호, 표 구분 기호와 열을 생략하거나 "
                   "다른 행과 섞지 않는다. 2행 안전관리자와 3행 보건관리자는 각각 읽는다. "
                   "4행 특별안전보건교육과 6행 특수건강검진은 검토 결과가 대상 또는 비대상 하나면 그 값으로 판정한다. "
                   "세부 검토 결과 공란이나 특별교육 호수 누락은 미확인이 아니다. 호수는 있는 경우만 옮긴다. "
                   "5행 하도사는 선택한 대상 여부와 DS 계약 관련 세부 검토 결과를 같은 행에서 함께 인용한다."
                   "\n평가 업체: " + _wire(company))
    budget = limit - len(instruction.encode("utf-8")) - 512
    if budget < 512:
        raise ValueError("법적 대상 여부 확인서 판독 요청 한도가 부족합니다.")
    records = list(_declaration_records(documents, company or {}, rows))
    rows.found = bool(records)
    # Keep the actual source span. A model paraphrase must not override
    # an unambiguous choice or make every dependent item wait on the API.
    explicit = [(record, key, decision) for record in records for key, decision in _explicit_choices(record)]
    resolved = {k for _, k, _ in explicit}
    batches = () if wanted and set(wanted) <= resolved else _pack(
        (r for r in records if r["text"].strip()), budget)
    for batch, payload, response in _read_batches(client, instruction, batches, rows):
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
            if not quote or _example(record["text"], record["text"].index(quote)):
                rows.rejected.add(key)
                continue
            value = _original_quote(quote, entry.get("selection"))
            compact = re.sub(r"\s+", "", quote)
            if not any(s in compact for s in ROW_NAMES[key]):
                rows.rejected.add(key)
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
                elif (re.match(r"[/／]\s*(?:비대상|대상|위탁선임)", following)
                      or (key == 5 and not re.search(_MARK, compact) and
                          (re.search(_EMPTY + r"(?:비대상|대상)", compact)
                           or re.search(r"대상비대상|비대상대상", compact)
                           or re.match(r"(?:비대상|대상)", _compact(following))))
                      or (key == 1 and state == "yes" and not re.search(_MARK, compact)
                          and not re.search(r"자체선임|위탁선임|선임완료|선임함", compact))):
                    state = "unclear"
                elif state == "no" and not re.search(r"비\s*대상|해당\s*없|미해당|대상\s*아님|[Xx✗☒]", value):
                    state = "unclear"
                elif state == "yes" and ("비대상" in "".join(value.split()) or
                      ("비대상" in compact and "대상" not in compact.replace("비대상", "")) or
                      not re.search(r"대상|선임|[○Oo✓☑]|\d+\s*호", "".join(value.split()))):
                    state = "unclear"
                elif ("예시)" in value or "00호" in value or
                      (re.search(r"(?:대상(?:\([^)]*\))?|위탁선임)[/／|]비대상|비대상[/／|]대상", compact)
                       and not re.search(r"[☑✓✔■●]", value))):
                    state = "unclear"
                elif state == "yes" and key == 4:
                    # A supplier can enter the codes in the adjacent detailed-results cell.
                    detail = _original_quote(quote.partition("예시)")[0], entry.get("training_numbers_text"))
                    if detail and re.fullmatch(r"[\s\d제호,·，~～–-]+", detail):
                        numbers = _training_numbers(detail)
                    numbers = tuple(sorted(set(numbers) | set(_training_numbers(value))))
            rows.setdefault(key, []).append((state, numbers, _evidence(record, quote)))
    for record, key, decision in explicit:
        entries = rows.setdefault(key, [])
        if not any(note in decision[2]["condition"] for note in (_SERVICE_NOTE, _DS_NOTE)) and any(
                e["file_id"] == record["file_id"] and e["unit_key"] == record["unit_key"]
                and s == decision[0] and set(decision[1]) <= set(codes)
                for s, codes, e in entries):
            continue
        entries.append(decision)
    if rows.get(5):
        corrected = {(e["file_id"], e["location"]) for _, _, e in rows[5] if _DS_NOTE in e["condition"]}
        rows[5] = [(s, n, e) for s, n, e in rows[5]
                   if (e["file_id"], e["location"]) not in corrected or _DS_NOTE in e["condition"]]
    if extractor is not None:
        for group in ({1, 2, 3, 4, 6}, {5}):
            if group.intersection(wanted):
                _recheck_preview(rows, documents, records, extractor, group.intersection(wanted))
    if rows.get(1):
        # Native text and image can repeat the preprinted choice without its detail.
        corrected = {(e["file_id"], e["location"]) for _, _, e in rows[1] if _SERVICE_NOTE in e["condition"]}
        rows[1] = [(s, n, e) for s, n, e in rows[1]
                   if (e["file_id"], e["location"]) not in corrected or _SERVICE_NOTE in e["condition"]
                   or (s == "yes" and re.search("선임완료|선임함|이상", e["evidence_summary"]))]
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
        if key == 4 and entries and all(s == "yes" for s, _, _ in entries):
            state = "yes"
            nums = tuple(sorted({n for _, codes, _ in entries for n in codes}))
        statuses.append(state)
        label = {"unclear": "검토 결과 확인 필요", "yes": "대상", "no": "비대상"}[state]
        if key == 1 and state == "no" and any(_SERVICE_NOTE in e.get("condition", "") for _, _, e in entries):
            label += f" ({_SERVICE_NOTE} · 대상 표시와 상충)"
        if key == 5 and state == "no" and any(_DS_NOTE in e.get("condition", "") for _, _, e in entries):
            label += " (DS 계약과 무관)"
        if not entries:
            label = f"하단 {key}행 검토 결과 미확인"
            if isinstance(rows, DeclarationRows):
                if not rows.found and rows.number_mismatch:
                    label = "확인서의 사업자번호가 등록 정보와 다름"
                elif not rows.found:
                    label = "확인서 또는 검토표를 찾지 못함"
                elif rows.failure:
                    label += f" (확인서 일부 판독 실패 · {rows.failure})"
                elif key in rows.rejected:
                    label += " (해당 행 인용과 원문 불일치)"
        elif {"yes", "no"} <= {s for s, _ in decisions}:
            label = "대상·비대상 표시가 서로 다름"
        if state == "unclear" and key == 5 and getattr(rows, "recheck_failure", ""):
            label += f" (이미지 재판독 실패 · {rows.recheck_failure})"
        if nums:
            label += " (" + ", ".join(f"제{n}호" for n in nums) + ")"
        descriptions.append(f"{LABELS[key]} {label}")
    status = ("review_required" if "unclear" in statuses else
              "not_applicable" if all(s == "no" for s in statuses) else "applicable")
    return status, "법적 대상 여부 확인서 · " + ", ".join(descriptions), evidence
