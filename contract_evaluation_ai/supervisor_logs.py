"""Item 11 counts distinct months of actual supervisor log entries across files."""
from datetime import date
import re

from dateutil.relativedelta import relativedelta
from .cross_checks import compact
from .quick_checks import eligible, source


_STAMP = re.compile(r"(?<!\d)(20\d{2})[./년-](\d{1,2})(?:[./월-](\d{1,2})(?!\d)|월|(?!\d))")
_LOG = re.compile(r"현장점검|순회점검|순시점검|점검일지|점검표|현장순찰")
_RESULT = re.compile(r"(?:점검결과|조치결과|점검사항|확인결과|점검내용|지적사항)[:：|]*(?:양호|적합|부적합|불량|이상없|없음|조치|완료|개선|[✓✔☑])")
_EXCLUDE = re.compile(r"실시예정|점검예정|점검계획|점검미실시|미작성|미제출|빈양식|일지(?:없음|미확인)")


def direct(row):
    """A dated log with a filled result does not need another model call."""
    text = compact(row["text"])
    title = compact(row["file_name"])
    return (not row.get("reference_only") and eligible(row["text"], row["file_name"], row["location"])
            and "관리감독자" in (text + title) and (_LOG.search(text) or _LOG.search(title))
            and not _EXCLUDE.search(text)
            and _RESULT.search(text) and _STAMP.search(text))


def _months(text, today):
    text = re.sub(r"(?<=\d)\s+(?=\d)", "|", text)
    text = compact(text)
    for match in _STAMP.finditer(text):
        prefix = text[max(0, match.start()-10):match.start()]
        if re.search(r"(?:발급|결재|등록|승인|출력|작성|예정|계획)일(?:자|시)?[:：|]*$", prefix):
            continue
        try:
            actual = date(int(match[1]), int(match[2]), int(match[3] or 1))
        except ValueError:
            continue
        if actual <= today:
            yield actual.replace(day=1)


def assess(facts, as_of):
    try:
        today = date.fromisoformat(str(as_of)[:10])
    except ValueError:
        return None, "점검일지 평가 기준일 확인 필요"
    months = set()
    submitted = False
    for fact in facts:
        text = compact(fact["evidence_summary"])
        if (_EXCLUDE.search(text) or ("관리감독자" not in text and
                re.search("관리책임자|대표이사|총괄책임자", text))):
            continue
        submitted = True
        months.update(_months(fact["evidence_summary"], today))
    if not submitted:
        return 0, "관리감독자 현장점검일지 미제출"
    # Either the last six closed months or six months including this one.
    first = today.replace(day=1)
    windows = [{first - relativedelta(months=n+offset) for n in range(6)} for offset in (0, 1)]
    covered = max((months & window for window in windows), key=len)
    if not covered:
        return 1, "관리감독자 현장점검일지 제출 · 최근 6개월 점검일 미확인"
    period = ", ".join(d.strftime("%Y-%m") for d in sorted(covered))
    return (3 if len(covered) == 6 else 1), f"관리감독자 현장점검 {len(covered)}/6개월 확인 ({period})"


def chart_sample(rows, facts):
    """Optional spot check. Never add names to the verdict or change points."""
    inspectors = {m[1] for f in facts if 1 in f.get("met", ())
                  for m in re.finditer(r"(?:점검자|관리감독자)\s*[:：|]?\s*([가-힣]{2,4})(?![가-힣])",
                                       f["evidence_summary"])}
    names, first = set(), None
    for row in rows:
        if row.get("reference_only") or not eligible(row["text"], row["file_name"], row["location"]):
            continue
        for match in re.finditer(r"관리감독자\s*[:：|]?\s*([가-힣]{2,4})(?![가-힣])", row["text"]):
            if re.search("미상|미확인|명단|현장|점검|선임|성명|부서|교육|흐림|담당", match[1]):
                continue
            first = first or row
            names.add(match[1])
            if len(names) == 3:
                break
        if len(names) == 3:
            break
    if first and inspectors:
        return source(first, "조직도 표본 대조", f"표본 {len(names)}명 중 점검자 성명 일치 {len(names & inspectors)}명")
