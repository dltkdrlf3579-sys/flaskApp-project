"""Consolidate cited new-hire sessions across pages before deciding item 13."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
import re
import unicodedata

from dateutil.relativedelta import relativedelta

from .cross_checks import compact
from .quick_checks import eligible


COURSE = re.compile(r"신규|채용|입사")
OTHER = re.compile(r"정기(?:안전보건|안전)?교육|특별(?:안전보건|안전)?교육|작업내용변경")
REGULAR = re.compile(r"정기(?:안전보건|안전)?교육|안전보건정기교육")
CONFIRMATION = re.compile(r"(?:교육)?(?:이수|수료)확인서|교육이수증|교육수료증")
HIRE_TITLE = re.compile(r"(?:신규|채용|입사자|신입).{0,12}교육")
NEGATIVE = re.compile(r"미이수|불참|결석|미수료|교육예정|계획시간|미실시|시간부족|미충족")
DATE = re.compile(r"(?<!\d)(?:(20\d\d)[년./-])?(\d{1,2})[월./-](\d{1,2})(?:일|(?!\d|시간|분))")
HOURS = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)(?:시간|[hH](?![a-zA-Z]))(?:(\d{1,2})분)?")
GROUP = re.compile(r"(?:제?\d{1,3}기|[A-Za-z0-9]{1,6}(?:반|조|팀)|(?:20\d\d년)?\d{1,2}월(?:신규)?(?:채용자|입사자))")
SESSION = re.compile(r"(?:제)?(\d+)(?:회차|차시|회|일차|차)(?!량)")
PERSON = re.compile(r"(?:교육생|성명|수강자|이름)\s*[:：|]\s*([가-힣A-Za-z0-9*○-]+)")
NOT_ID = re.compile(r"[*○●□×]|미상|불명|흐림|미확인|마스킹|판독|^없음$|^대상자?$|^(?:신규)?(?:채용|입사)(?:자|근로자)?(?:전원)?$")


def _lesson_text(quote):
    # Rev4 p.20 prints every course option on the same sheet. An unchecked
    # option and an explicit zero count of absentees are not negative records.
    text = compact(quote)
    text = re.sub(r"(?:미이수|미수료|불참|결석)자?(?:수|인원)?[:：]?(?:0명|없음)", "", text)
    return re.sub(r"(?:□|☐|\[\s*\])(?:\d+[.)])?(?:" + OTHER.pattern + r")", "", text)


def title_or_confirmation(text):
    q = _lesson_text(text)
    if re.search(r"작성안내|예시|예정|계획|미실시|대상자없음|□신규|☐신규", q):
        return False
    return bool((HIRE_TITLE.search(q) and not OTHER.search(q))
                or (REGULAR.search(q) and CONFIRMATION.search(q) and HOURS.search(q)))


def reconcile(facts):
    """Allow a mislabeled completion sheet only within its own new-hire document."""
    headers = defaultdict(list)
    for fact in facts:
        q = _lesson_text(fact["evidence_summary"])
        if HIRE_TITLE.search(q) and not OTHER.search(q) and title_or_confirmation(q):
            headers[fact["file_id"]].append(fact)
    for fact in facts:
        raw = fact["evidence_summary"]
        text = _lesson_text(raw)
        if (not REGULAR.search(text) or not CONFIRMATION.search(text)
                or re.search("특별교육|특별안전보건|작업내용변경|미이수|불참|미수료|예정|계획", text)):
            continue
        sources = headers.get(fact["file_id"], [])
        if not sources:
            continue
        names = {name for f in sources for name in PERSON.findall(f["evidence_summary"]) if _identifier(name)}
        people = {name for name in PERSON.findall(raw) if _identifier(name)}
        if names and people and not any(a == b or (len(a) == len(b) >= 3 and
                sum(x != y for x, y in zip(a, b)) == 1) for a in names for b in people):
            continue
        # Parse the actual hours and dates, preserving the original quote for display.
        events = sessions({}, re.sub(r"정기\s*(?:안전\s*(?:보건\s*)?)?교육|안전보건\s*정기\s*교육", "교육", raw))
        if not events or not all(day for _, day, *_ in events):
            continue
        fact.update(hire_context=True, hire_sessions=events, met=tuple(sorted({1, *fact.get("met", ())})))
        sources[0]["hire_header"] = True


def _minutes(value):
    hits = list(HOURS.finditer(value))
    if len(hits) != 1:
        return None
    extra = int(hits[0][2] or 0)
    minutes = Decimal(hits[0][1]) * 60 + extra
    return int(minutes) if extra < 60 and 0 < minutes <= 1440 and minutes == int(minutes) else None


def _day(value, year):
    days = set()
    for y, m, d in DATE.findall(value):
        try:
            datestr = date(int(y or year or 2000), int(m), int(d)).isoformat()
            days.add(datestr if y or year else datestr[4:])
        except ValueError:
            return None
    return days.pop() if len(days) == 1 else None


def _identifier(value):
    value = compact(value)
    return "" if len(value) < 2 or NOT_ID.search(value) else value


def documented_session(fact):
    """An observed short session is evidence even when it was not tagged as 8h."""
    text = _lesson_text(fact["evidence_summary"])
    return bool(COURSE.search(text) and "교육" in text and not OTHER.search(text)
                and not re.search(r"예정|계획|취소|불참|미이수", text)
                and re.search(r"이수|수료|교육실시|출석확인|참석서명|참석완료", text)
                and any(identity and day for identity, day, *_ in fact.get("hire_sessions", ())))


def sessions(candidate, quote):
    """Accept only identifiers and time values supported by the same quotation."""
    text = _lesson_text(quote)
    spaced = re.sub(r"(?<=\d)\s+(?=\d)", "|", unicodedata.normalize("NFKC", quote))
    spaced = compact(spaced)
    years = set(re.findall(r"(20\d\d)년", spaced))
    year = next(iter(years)) if len(years) == 1 else ""
    if OTHER.search(text) or NEGATIVE.search(text):
        return ()
    values = candidate.get("training")
    # Recover consecutive dated rows even if the reader collapsed them into
    # one fact. Never pair the date of one row with the hours of another.
    lines = quote.splitlines()
    dated = [line for line in lines if DATE.search(line) and HOURS.search(line.replace(" 시간", "시간"))]
    if len(dated) > 1:
        names = set(PERSON.findall(quote))
        shared = next(iter(names)) if len(names) == 1 and not any(PERSON.search(line) for line in dated) else ""
        combined = []
        for line in dated:
            events = sessions({}, line)
            for identity, day, slot, minutes, daily in events:
                if shared and _identifier(shared) and not identity:
                    identity = ("", _identifier(shared))
                if day:
                    combined.append((identity, day, slot, minutes, daily))
        if combined:
            return tuple(dict.fromkeys(combined))
    records = []
    for event in values if isinstance(values, list) and values else [{}]:
        if not isinstance(event, dict):
            continue
        def field(name):
            value = compact(str(event.get(name) or ""))
            return value if value in text else ""

        raw_hours = field("hours")
        if raw_hours.isdigit():
            raw_hours += "시간"
        minutes = (_minutes(raw_hours) if raw_hours and re.search(r"(?<![\d.])" + re.escape(raw_hours), spaced)
                   else _minutes(spaced))
        if not minutes:
            continue
        day = _day(field("date") or spaced, year)
        labels = PERSON.findall(quote)
        person = _identifier(field("person") or (labels[0] if len(labels) == 1 else ""))
        if re.search(r"\d", person):
            person = ""
        # A named trainee does not need a matching class label on every page.
        cohort = ""
        if not person and not labels:
            groups = set(GROUP.findall(text))
            if len(groups) == 1:
                cohort = groups.pop()
        slot = SESSION.search(field("session") or spaced)
        # Prevent accidentally joining separate individual records in one class.
        identity = (cohort, person) if cohort or person else None
        records.append((identity, day or "", slot[1] if slot else "",
                        minutes, bool(re.search(r"(?<!비)일용근로자", text) and "제외" not in text)))
    return tuple(dict.fromkeys(records))


def explicit_lesson(row):
    """A short transcribed record with attendance and content needs no second extraction."""
    quote = row["text"].strip()
    if len(quote) > 480 or row.get("reference_only") or row.get("status", "ok") != "ok":
        return ()
    text = _lesson_text(quote)
    if (not COURSE.search(text) or "교육" not in text
            or not re.search("이수완료|교육완료|수료완료|참석완료|교육실시|참석서명|출석확인", text)
            or not re.search(r"교육내용[:：|].{2}", text)
            or re.search("시험|교안|미달|부족|미참석|취소|예정|계획|명단|누적|총시간|합계|강사|결재|미확인", text)
            or not PERSON.search(quote) or not eligible(quote, row["file_name"], row["location"])):
        return ()
    records = sessions({}, quote)
    if records and all(identity and identity[1] and day for identity, day, *_ in records):
        return records
    return ()


def _jamo(syllable):
    block, final = divmod(ord(syllable) - 0xAC00, 28)
    initial, vowel = divmod(block, 21)
    return initial, vowel, final


def _close_pair(names):
    """For two misread syllables require a single jamo change in each."""
    if len(names) != 2:
        return False
    a, b = names
    if len(a) != len(b) or not all(re.fullmatch("[가-힣]{3,5}", n) for n in names):
        return False
    changes = [sum(x != y for x, y in zip(_jamo(i), _jamo(j))) for i, j in zip(a, b) if i != j]
    return changes == [1, 1]


def _aliases(events, suggested=()):
    # One changed Hangul syllable, mutually unique. No transitive joins,
    # no merging two names on the same roster.
    buckets, seen = defaultdict(set), defaultdict(set)
    for (identity, day, slot, minutes, daily), fact in events:
        if not identity or not day:
            continue
        cohort, name = identity
        if not re.fullmatch("[가-힣]{3,5}", name):
            continue
        key = (identity, daily)
        seen[key].update([day, (fact["file_id"], fact["location"])])
        for i in range(len(name)):
            buckets[cohort, daily, name[:i] + "*" + name[i+1:]].add(key)
    peers = defaultdict(set)
    for bucket in buckets.values():
        if len(bucket) > 2:
            for key in bucket:
                peers[key].add(None)
        elif len(bucket) == 2:
            for key in bucket:
                peers[key].update(bucket - {key})
    if suggested:
        a, b = suggested
        if a in seen and b in seen:
            peers[a].add(b)
            peers[b].add(a)
    aliases = {}
    for key, options in peers.items():
        if len(options) == 1 and None not in options:
            other = next(iter(options))
            if peers[other] == {key} and not seen[other].intersection(seen[key]):
                aliases[key] = min(key, other)
    return aliases


def confirmed_failure(cited):
    for fact in cited:
        q = _lesson_text(fact["evidence_summary"])
        if OTHER.search(q) or re.search("미이수자?[:：]?0명|미이수자?없음|판독불가|불명확|확인불가|미이수여부|미수료여부", q):
            continue
        if re.search("미이수|미수료|교육미실시|교육미제출|시간미달|교육시간부족|교육누락", q):
            return True
        if re.search("최종(?:이수|교육|수료)?시간|최종(?:이수|교육)합계", q):
            actual = _minutes(q)
            if actual and actual < 480 and "일용" not in q:
                return True
    return False


def _hours(minutes):
    return f"{minutes // 60}시간" + (f" {minutes % 60}분" if minutes % 60 else "")


def duration(facts, *, roster=False, suggested=()):
    """Return (time verified, short public explanation, source rows). No names in explanations."""
    groups = defaultdict(dict)
    conflicts = set()
    uncertain = False
    rows = []
    for fact in facts:
        if fact["role"] == "reference":
            continue
        quote = fact["evidence_summary"]
        text = _lesson_text(quote)
        if not (COURSE.search(text) or 1 in fact.get("met", ()) or
                (COURSE.search(fact["file_name"]) and "교육" in text)):
            continue
        if OTHER.search(text) and not fact.get("hire_context"):
            uncertain = True
            continue
        if not eligible(quote, fact["file_name"], fact["location"]):
            continue
        if NEGATIVE.search(text):
            uncertain = True
            continue
        if not re.search("이수|수료|교육일지|교육실시|교육대장|참석|교육완료|출석", text):
            continue
        events = fact.get("hire_sessions", ())
        if not events and HOURS.search(text):
            uncertain = True
        rows.extend((event, fact) for event in events)
    aliases = _aliases(rows, suggested)
    for i, ((identity, day, slot, minutes, daily), fact) in enumerate(rows):
        group = (identity, daily) if identity and day else (i, daily)
        group = aliases.get(group, group)
        if roster:
            if not day:
                return False, "", []
            group = ((identity[0] if identity else "", "명단"), daily)
        if not day and not re.search(r"20\d{2}년", compact(fact["evidence_summary"])):
            uncertain = True
            continue
        key = (day, slot)
        old = groups[group].get(key)
        if old and old[0] != minutes:
            conflicts.add(group)
            uncertain = True
        groups[group][key] = (minutes, fact)
    if not groups:
        return False, "교육일·시간 확인 필요" if uncertain else "", []
    best = None
    similar = False
    unmatched = False
    if roster and len(groups) != 1:
        return False, "", []
    for group, entries in groups.items():
        if group in conflicts:
            continue
        _, daily = group
        entries = sorted(entries.items())
        threshold = 60 if daily else 480
        if len(entries) > 1:
            first, last = (date.fromisoformat(("2000" if day.startswith("-") else "") + day)
                           for day in (entries[0][0][0], entries[-1][0][0]))
            if last > first + relativedelta(months=3):
                uncertain = True
                continue
            # An unnumbered daily total may repeat a numbered session.
            days = [day for (day, _), _ in entries]
            if any(not slot and days.count(day) > 1 for (day, slot), _ in entries):
                uncertain = True
                continue
        total = sum(m for _, (m, _) in entries)
        if total < threshold:
            unmatched = True
            continue
        if best is None or len(entries) > len(best):
            best = entries
            similar = group in aliases
    # One unrelated, incomplete attendance record must not invalidate an
    # independent completed sample. A proposed roster link is checked as a set.
    if (roster and uncertain) or best is None:
        return False, "분할교육 성명·명단 대조 필요" if len(groups) > 1 else "추가 교육시간 확인 필요", []
    times = [m for _, (m, _) in best]
    detail = " + ".join(_hours(m) for m in times) if len(times) <= 4 else f"{len(times)}회"
    note = ("분할교육 " + detail + " = " + _hours(sum(times)) if len(times) > 1
            else "신규교육 " + detail)
    if similar:
        note += " · 유사 성명 연결"
    if unmatched:
        note += " · 대표 이수 근거 기준, 일부 기록 연결 불명"
    if roster:
        note += " · 동일 교육 명단 기준"
    return True, note, [f for _, (_, f) in best]


def linked_person(verdict, by_id):
    """Require model corroboration and original records for a two-syllable variation."""
    ids = verdict.get("same_trainee")
    if not isinstance(ids, list) or len(ids) < 2 or any(str(k) not in by_id for k in ids):
        return False, "", []
    keys = set()
    for k in ids:
        events = by_id[str(k)].get("hire_sessions", ())
        if len(events) != 1:
            return False, "", []
        identity, day, _, _, daily = events[0]
        if not identity or not day:
            return False, "", []
        keys.add((identity, daily))
    if (len(keys) != 2 or len({(identity[0], daily) for identity, daily in keys}) != 1
            or not _close_pair({identity[1] for identity, _ in keys})):
        return False, "", []
    # Retain all rows so concurrent names, dates and competing matches still veto a join.
    ok, note, proof = duration(by_id.values(), suggested=keys)
    return ok and len(proof) > 1, note, proof


def linked_roster(verdict, by_id):
    """The adjudicator may link original group records, never summary IDs or standalone individuals."""
    ids = verdict.get("training_set")
    if not isinstance(ids, list) or len(ids) < 2 or any(str(k) not in by_id for k in ids):
        return False, "", []
    linked = [by_id[str(k)] for k in ids]
    if any(PERSON.search(f["evidence_summary"]) or
           any(e[0] and e[0][1] for e in f.get("hire_sessions", ())) for f in linked):
        return False, "", []
    if not all(re.search(r"명단|참석부|출석부|서명부|교육대장|참석인원|교육인원|교육생\d+명",
                         compact(f["evidence_summary"])) for f in linked):
        return False, "", []
    ok, note, proof = duration(linked, roster=True)
    return ok and len(proof) > 1, note, proof
