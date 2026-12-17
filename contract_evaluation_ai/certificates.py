"""Read clearly labelled certificate validity periods without a second AI decision."""
from datetime import date
import re


SYSTEM = re.compile(r"(?<![a-z0-9])(?:ISO[\s-]*45001(?!\d)|KOSHA[\s-]*MS(?![a-z]))", re.I)
DATE = r"\d{4}\s*[년./-]\s*\d{1,2}\s*[월./-]\s*\d{1,2}(?!\d)\s*일?"
PERIOD = re.compile(
    rf"(?:인증\s*유효\s*기간|인증\s*기간|유효\s*기간|만료\s*(?:기한|일자?|일시)|유효\s*기한|"
    rf"valid\s*(?:until|through|to)|expir(?:es|y|ation)(?:\s*date)?)"
    rf"[\s:：|]*(?P<first>{DATE})(?:\s*(?:~|～|∼|–|—|-|부터|to)\s*(?P<end>{DATE}))?", re.I)
EXAMPLE = re.compile(r"작성\s*예시|수검\s*가이드|견본|sample|예시\s*인증서|준비\s*가이드|인증서\s*예시|인증서\s*양식", re.I)
OTHER = re.compile(r"ISO[\s-]*(?!45001\b)\d{4,5}\b", re.I)
ISSUE = re.compile(r"(?:발급일|발행일|최초\s*인증일|등록일|issued?\s*(?:on|date)?)[\s:：|]*$", re.I)


def iso_day(raw):
    return date(*map(int, re.findall(r"\d+", raw)))


def period(text):
    systems = {"ISO45001" if m[0].upper().startswith("ISO") else "KOSHA-MS"
               for m in SYSTEM.finditer(text)}
    hits = list(PERIOD.finditer(text))
    if len(systems) != 1 or len(hits) != 1 or EXAMPLE.search(text) or OTHER.search(text):
        return None
    match = hits[0]
    # Never interpret a truncated range or a date of issue as the expiry.
    if re.match(r"[\s~～∼–—-]*(?:~|～|∼|–|—|-|부터|to\b)", text[match.end():], re.I):
        return None
    try:
        first = iso_day(match["first"])
        start, end = (first, iso_day(match["end"])) if match["end"] else (None, first)
    except ValueError:
        return None
    if start and start > end:
        return None
    return next(iter(systems)), start, end


def supports_expiry(text, raw, system):
    """Reject quoted issue/start dates even when the model calls them expiry."""
    text = "".join(text.split())
    raw = "".join(raw.split())
    if not raw or raw not in text or system.replace("-", "") not in text.replace("-", "").upper():
        return False
    prefix, _, tail = text.partition(raw)
    if ISSUE.search(prefix) or re.match(r"(?:일)?(?:~|～|∼|–|—|-|부터|to\b)", tail, re.I):
        return False
    return not EXAMPLE.search(text)


def certificate_result(item, rows, as_of, limited):
    """Only one unambiguous period on a real page is needed to establish validity."""
    if not as_of or set(item.get("allowed_scores", ())) != {0, 5}:
        return None
    day = date.fromisoformat(str(as_of)[:10])
    pages = {}
    uncertain = False
    for row in rows:
        text = row["text"]
        if row.get("reference_only") or "(참조)" in row["location"] or EXAMPLE.search(text):
            continue
        match = period(text)
        if not match:
            uncertain |= bool(SYSTEM.search(text))
            continue
        key = (row["file_id"], row["location"].partition(" · 영역")[0], match[0])
        pages.setdefault(key, []).append((match, row))
    confirmed = []
    for entries in pages.values():
        # Searchable PDF text takes precedence over a different reading of the same image.
        choices = [v for v in entries if v[1]["kind"] == "text"] or entries
        if len({v[0][2] for v in choices}) > 1:
            uncertain = True
            continue
        (system, start, end), row = max(choices, key=lambda v: bool(v[0][1]))
        valid = (not start or start <= day) and day <= end
        confirmed.append((valid, end, system, start, row))
    if not confirmed:
        return None
    valid, end, system, start, row = max(confirmed, key=lambda v: (v[0], v[1]))
    if not valid and (limited or uncertain):
        return None
    evidence = {k: row[k] for k in ("file_id", "file_name", "location", "unit_key")}
    text = row["text"]
    proof = " · ".join((SYSTEM.search(text)[0], PERIOD.search(text)[0].strip()))
    evidence.update(condition="인증규격·유효기간", role="other", evidence_summary=proof)
    reason = f"{system} 만료기한 : {end.isoformat()}"
    if not valid:
        reason += " · 인증기간 만료" if end < day else f" · 인증 시작일 {start} 이전"
    return dict(item_id=item["item_id"], item_name=item["item_name"], max_score=5,
                score=5 if valid else 0, status="scored", reason=reason, evidence=[evidence],
                satisfied_requirements=[], missing_requirements=[], confidence=None)
