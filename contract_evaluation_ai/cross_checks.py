"""Checks that need original quotations from more than one request."""
from collections import defaultdict
from datetime import date
import re
import unicodedata


TRAINING = {"EHS-13", "EHS-14", "EHS-15"}
EVENT_FIELDS = ("person", "course", "date", "session", "hours", "state")
EVENT_PROMPT = (
    ' 개인별 교육은 각 인용에 training 배열을 추가한다. 각 원소는 '
    '{"person":"사번 또는 명단 식별자","course":"교육 구분·호수","date":"일자",'
    '"session":"회차","hours":"시간","state":"대상 또는 이수·미이수 표시"}다. '
    '각 값은 quote의 실제 표기를 복사하고 없는 값은 빈 문자열이다. '
    '모든 대상자와 이수자를 남긴다. 예시, 강사와 결재자는 제외한다.'
)


def compact(value):
    return "".join(unicodedata.normalize("NFKC", value).split())


def training_events(fact, quote):
    values = fact.get("training")
    if not isinstance(values, list):
        return ()
    records = []
    for row in values:
        if not isinstance(row, dict):
            continue
        event = tuple(compact(str(row.get(k) or "")) for k in EVENT_FIELDS)
        if event[0] and event[-1] and all(s in compact(quote) for s in event):
            records.append(event)
    return tuple(records)


def training_report(facts):
    targets, completed = set(), set()
    sessions = defaultdict(set)
    for fact in facts:
        if fact["role"] == "reference":
            continue
        for person, course, day, session, hours, state in fact.get("training", ()):
            identity = (person, course)
            if state in ("대상", "대상자", "교육대상"):
                targets.add(identity)
            elif state in ("이수", "수료", "완료", "이수완료", "미이수", "미수료", "불참"):
                attended = state not in ("미이수", "미수료", "불참")
                if attended:
                    completed.add(identity)
                sessions[identity, day, session].add((attended, hours.removesuffix("시간")))
    if not targets and not sessions:
        return "", False
    conflicts = sum(len({a for a, _ in items}) > 1 or len({h for _, h in items if h}) > 1
                    for items in sessions.values())
    report = (f"원문 식별자·과정별 대조(확인분만) · 대상 {len(targets)}건 · 이수 {len(completed)}건"
              f" · 명단 내 이수 미확인 {len(targets - completed)}건 · 명단 외 이수 {len(completed - targets)}건"
              f" · 동일 일자·회차 중복 제거 후 {len(sessions)}건 · 시간·상태 상충 {conflicts}건")
    return report, bool(conflicts)


def _delegation_covers(quotes, owner, inspector):
    day = r"(20\d{2})[./년-](\d{1,2})[./월-](\d{1,2})(?!\d)"
    dates = set()
    periods = set()
    for quote in quotes:
        if re.search("위임취소|위임철회|위임해지", quote):
            return False
        try:
            if ("위임" in quote and "현장점검" in quote and
                    re.search(r"(?:위임인|위임자)[:：|]*" + re.escape(owner), quote)
                    and re.search(r"(?:수임인|수임자|위임받는자)[:：|]*" + re.escape(inspector), quote)):
                period = re.search(r"(?:위임기간|적용기간)[:：|]*" + day + r"일?(?:~|∼|부터|–|-)" + day, quote)
                if period:
                    numbers = list(map(int, period.groups()))
                    periods.add((date(*numbers[:3]), date(*numbers[3:])))
            elif re.search(r"점검자[:：|]*" + re.escape(inspector), quote):
                for match in re.findall(r"점검일(?:시|자)?[:：|]*" + day, quote):
                    dates.add(date(*map(int, match)))
        except ValueError:
            return False
    return bool(dates) and all(any(start <= d <= end for start, end in periods) for d in dates)


def inspection_reason(verdict, facts, cited, score):
    """Return only server-written explanations, never names invented in prose."""
    quotes = [compact(f["evidence_summary"]) for f in cited]
    all_text = " ".join(compact(f["evidence_summary"]) for f in facts if f["role"] != "reference")
    organization_name = compact(str(verdict.get("organization_person") or ""))
    inspector = compact(str(verdict.get("inspector_person") or ""))
    matched = bool(len(organization_name) >= 2 and len(inspector) >= 2
                   and all(s not in name for name in (organization_name, inspector)
                           for s in ("미확인", "불명", "흐림", "판독", "없음", "대표이사", "책임자", "작성자"))
                   and any(organization_name in q and "안전보건관리책임자" in q and "조직도" in q for q in quotes)
                   and any(inspector in q and "점검" in q and "위임" not in q for q in quotes))
    if matched and organization_name != inspector and score > 0 and _delegation_covers(
            quotes, organization_name, inspector):
        return True, "조직도상 책임자의 현장점검 위임 범위·기간과 점검자 확인"
    if (not matched or organization_name != inspector) and re.search("위임|대리점검|대리서명", all_text):
        return False, "조직도·점검일지 대조 및 위임 업무 범위와 적용 기간 확인 필요"
    if matched and organization_name == inspector and score > 0:
        return True, "조직도상 책임자와 현장점검일지 점검자 일치"
    if matched and organization_name != inspector and score == 0 and "총괄" not in all_text:
        return True, "조직도상 책임자와 현장점검일지 점검자 불일치"
    return False, "조직도상 안전보건관리책임자와 점검일지의 실제 점검자 원본 대조 필요"
