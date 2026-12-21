"""Short, affirmative findings supported by the source. No points from a filename."""
from datetime import date
import re

from .certificates import EXAMPLE, period
from .guide import compact, guide_ids


EXCLUDED = re.compile(r"작성예|견본|참고예시|수검가이드|작성방법|준비가이드|sample|미실시|실시예정|미수검|실시계획|가상예시", re.I)
SINGLE = {"EHS-01", "EHS-11", "EHS-19"}


def training_cues(text):
    """A stop hint for a dedicated new-hire document, never an award."""
    value = compact(text)
    if re.search("미이수|불참|미수료|결석|시간부족|미실시", value):
        return {"conflict"}
    cues = set()
    # A short session may continue later, even after the exam and teaching material.
    if (re.search("신규|입사|채용", value) and re.search("이수|수료|교육일지", value)
            and re.search(r"(?<![\d.])(?:[89]|1\d|2[0-4])\s*시간", text) and re.search(r"20\d{2}", value)):
        cues.add("attendance")
    if re.search("시험|답안|평가지", value) and re.search(r"채점완료|[1-9]\d*점|정답표시", value):
        cues.add("exam")
    if re.search("맞춤|자체제작", value) and re.search("교안|교육자료", value) and re.search("현장|사업장", value):
        cues.add("materials")
    return cues


def eligible(text, name, location=""):
    return not (EXAMPLE.search(name) or EXAMPLE.search(text) or "(참조)" in location
                or EXCLUDED.search(compact(name + " " + text)))


def certificate_page(text, name):
    if not eligible(text, name):
        return False
    body = compact(text)
    if re.search(r"인증취득계획|인증서예시|인증서사례|인증취소|인증정지|교육자료|인증서양식", body):
        return False
    return bool(re.search(r"인증서|인증조직|인증기관|인증범위|인증번호|certificateof|certificationbody", body)
                or ("EHS-01" in guide_ids(name) and not re.search(r"교육|방침|목표|계획|교안", body)))


def _date(raw):
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _examined_count(text):
    """Read the examined group, never the 대상 근로자 or 총근로자수 fields."""
    body = re.sub(r"\s+", "", text)
    labelled = re.search(r"(?:건강진단을?받은근로자|총검진인원|실시인원|수검인원)"
                         r"[|:：]*(?:수|계)?[|:：]*(\d{1,6})(?!\d)", body)
    if labelled:
        return int(labelled[1])
    # Rev4 p.27 has two consecutive 계/남/여 groups. Accept the fourth
    # numeric cell only when that exact header and the aggregate row exist.
    if not re.search(r"대상근로자건강진단을?받은근로자.{0,80}계남여계남여", compact(text)):
        return None
    for line in text.splitlines():
        match = re.match(r"^[|\s]*(?:건강\s*진단\s*현황[|\s]*)?계[|\s]+실인원[|\s]+(.+)", line)
        if match:
            values = [x.strip() for x in re.split(r"[|\t]", match[1].strip("| \t"))]
            if len(values) >= 4 and values[0].isdecimal() and values[3].isdecimal():
                return int(values[3])
    return None


def unsuitable_special(text, name):
    body = compact(name + " " + text)
    return _examined_count(text) == 0 or bool(re.search(r"개인(?:별)?(?:건강)?(?:검진|진단)(?:이력|결과)|개인별결과|개인표|"
                          r"자체(?:집계|관리|작성)|미실시|실시예정|실시계획|"
                          r"(?:수검|실시|검진|진단)(?:인원|자수|인원수|자)?0명", body))


def single_proof(key, text, name, as_of):
    """The reader and the scorer use exactly the same stopping condition."""
    if key not in SINGLE or not eligible(text, name):
        return None
    day = _date(as_of)
    if key == "EHS-01":
        bound = period(text)
        if day and bound and certificate_page(text, name):
            system, start, end = bound
            if (not start or start <= day) and day <= end:
                return f"{system} 만료기한 : {end}"
        return None
    body = re.sub(r"\s+", "", text)
    if key == "EHS-19":
        if unsuitable_special(text, name):
            return None
        title = re.search(r"(?:특수(?:건강)?|배치[전후](?:건강)?)(?:검진|진단).{0,12}결과(?:표|서|통보)", body)
        hospital = re.search(r"병원|의원|의료원|의료재단|검진기관[:：][가-힣]{2,}|건강진단기관[:：][가-힣]{2,}", body)
        actual = re.search(r"(?:수검|실시|검진|진단)(?:인원|자수|인원수|자)?[|:：]*[1-9]\d*명", body)
        # Rev4 p.27. The headcount at the top is not the number examined.
        # The lower table reports examined workers separately, often without 명.
        period_match = re.search(r"실시기간[|:：]*20\d\d[./년-]\d{1,2}[./월-]\d{1,2}", body)
        reported = _examined_count(text)
        official = ("건강진단을받은근로자" in compact(body) and "검진기관" in compact(body)
                    and re.search(r"총근로자수[|:：]*(?:계[|:：]*)?[1-9]\d*", body))
        if title and period_match and (hospital or official) and reported:
            return "특수건강진단 결과표 · 실시기간 및 건강진단을 받은 근로자 집계 확인"
        if title and hospital and (actual or re.search(r"(?:검진|진단|실시)일(?:자)?[|:：]*20\d{2}[년./-]\d", body)):
            return "의료기관 발급 특수건강진단 결과표 및 실시 내역 확인"
    if key == "EHS-11" and day and "관리감독자" in body and re.search(r"현장점검|순회점검|순시점검", body):
        from dateutil.relativedelta import relativedelta
        matches = re.findall(r"(?:점검일(?:자|시)?|실시일(?:자)?)[|:：]*(20\d{2})[년./-](\d{1,2})[월./-](\d{1,2})(?!\d)", body)
        if len(matches) == 1 and re.search(r"(?:점검결과|조치결과)[|:：]*(?:양호|적합|이상없음|조치완료)", body):
            try:
                checked = date(*map(int, matches[0]))
            except ValueError:
                return None
            if day - relativedelta(months=6) <= checked <= day:
                return f"관리감독자 현장점검 실적 확인 · {checked}"
    return None


def source(row, condition, quote):
    return {**{k: row[k] for k in ("file_id", "file_name", "unit_key", "location")},
            "role": "other", "condition": condition, "evidence_summary": quote}


def awarded(item, reason, proof, points=None):
    score = item["max_score"] if points is None else points
    if score not in item.get("allowed_scores", ()):
        return None
    return dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                status="scored", score=score, reason=reason, evidence=proof,
                satisfied_requirements=[reason], missing_requirements=[], confidence=None)


def short_result(item, rows, as_of):
    key = item["item_id"]
    if key not in SINGLE - {"EHS-01"}:
        return None
    for r in rows:
        if r.get("reference_only") or "(참조)" in r["location"]:
            continue
        proof = single_proof(key, r["text"], r["file_name"], as_of)
        if proof:
            # Do not reproduce personal medical details in an assessment.
            return awarded(item, proof, [source(r, item["item_name"], proof)])
    return None
