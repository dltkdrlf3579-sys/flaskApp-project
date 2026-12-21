"""Evidence-bound affirmative checks. Ambiguous cases use the full worksheet."""
from decimal import Decimal
import re

from .cross_checks import training_report
from .new_hire import duration
from .quick_checks import awarded, eligible, source
from .guide import compact


# Short IDs belong to one item only. The model does not assign the points.
CHECKS = {
    "EHS-02": ("생명 보호 및 안전한 근무환경 우선", "위험 통제를 위한 인적·물적 자원 지원",
               "공급자·협력사도 안전방침과 요구사항 준수"),
    "EHS-03": ("위험성평가 목표와 지표", "작업 전 회의(TBM) 목표와 지표",
               "안전보건 예산 집행 목표와 지표", "경영자 검토 목표와 지표"),
    "EHS-04": ("대표이사 및 경영책임자 서명·결재 확인", "각 점검항목에 자체 관리실적 기입(Y/N만은 제외)"),
    "EHS-05": ("업체의 실제 안전보건 조직도에 역할과 조직 배치가 보임",),
    "EHS-06": ("관리책임자 선임증", "동일 직책 교육수료증"),
    "EHS-07": ("관리감독자 선임증", "동일 직책 교육수료증"),
    "EHS-08": ("대상 직책별 선임·위탁 증빙", "대상 직책별 교육 수료 증빙"),
    "EHS-10": ("조직도상 관리책임자", "현장점검일지의 점검자", "업무와 기간이 일치하는 위임장"),
    "EHS-11": ("관리감독자가 최근 6개월 내 작성한 현장점검 실적",),
    "EHS-13": ("신규채용자 명단·교육일·시간·내용과 이수 실적", "실제 작성·채점된 시험지",
               "해당 사업장 작업과 사고예방에 맞춘 자체 제작 교안"),
    "EHS-14": ("최근 6개월 정기교육 대상 명단·대장·시간과 실시 내역",),
    "EHS-15": ("해당 호수 대상 인력과 100% 이수·시간 근거", "실제 작성·채점된 시험지",
               "해당 사업장 작업과 사고예방에 맞춘 자체 제작 교안"),
    "EHS-16": ("재하도사 역량 평가와 선정 실적", "매뉴얼에 따른 평가표 구비"),
    "EHS-17": ("실제 도급협의체 회의록", "합동점검 실시 기록"),
    "EHS-18": ("전년도 공단 대상·수검 집계", "올해 공단 대상·수검 집계", "공단 미반영 병원 보완자료"),
    "EHS-19": ("병원 발행 특수·배치전 건강진단 실시 결과표",),
    "EHS-20": ("유형별 시나리오", "연 1회 이상 실제 훈련", "소방서·병원 등 연락체계",
               "책임과 권한", "대응 절차", "사후평가·개선 조치"),
    "EHS-21": ("실제 비상연락망과 연락처 구성, 확인되는 오류 없음",),
    "EHS-23": ("공단 산업재해율 확인서의 연도별 수치와 동종 평균", "최근 2년 사망재해 유무"),
}


def instruction(key, rule):
    labels = CHECKS.get(key)
    if not labels or not rule:
        return ""
    return "\n" + rule + " " + " / ".join(f"{i} {label}" for i, label in enumerate(labels, 1))


def tags(key, candidate):
    marked = candidate.get("met")
    if not isinstance(marked, list):
        return ()
    return tuple(sorted({i for i in marked if type(i) is int and 1 <= i <= len(CHECKS.get(key, ()))}))


ACTIVITIES = (
    r"위험성평가|정기위험평가|수시위험평가",
    r"tbm|작업전(?:안전)?(?:미팅|회의)",
    r"(?:안전|보건|ehs).{0,8}(?:예산|투자)|안전보건비",
    r"경영(?:자|진|책임자)?검토",
)
TARGET = re.compile(r"\d+(?:[.,]\d+)?\s*(?:%|％|회|건|만원|억원|원|천원|명|시간|차례)|"
                    r"매일|매월|매주|매분기|반기별|분기별|작업\s*전\s*마다|변경\s*시\s*실시")
NEGATIVE = re.compile(r"미실시|미이수|미수료|미구성|미작성|누락|미확인|없음|해당없|불참|예시|양식|미충족|미제출")


def plan_result(item, rows):
    # In a continued table the source header can live on a previous page.
    found = {}
    for row in rows:
        if row.get("reference_only") or not eligible(row["text"], row["file_name"], row["location"]):
            continue
        header = row.get("context") or ""
        for line in row["text"].splitlines():
            clean = compact(line)
            if "목표" in clean and any(w in clean for w in ("지표", "활동", "담당", "항목", "계획")):
                header = line
            matches = [i for i, regex in enumerate(ACTIVITIES) if re.search(regex, clean)]
            if len(matches) != 1:
                continue
            if NEGATIVE.search(clean):
                return None
            if not ("목표" in header + line or "계획" in header + line or "지표" in header + line):
                continue
            target = line
            if "실적" in header:
                headings = re.split(r"[|\t]", header)
                cells = re.split(r"[|\t]", line)
                columns = [n for n,h in enumerate(headings) if "목표" in h or "계획" in h]
                if len(columns) != 1 or len(cells) != len(headings):
                    continue
                target = cells[columns[0]]
            if not TARGET.search(target) or re.search(r"(?<!\d)0\s*(?:%|회|건|원)", target):
                continue
            i = matches[0]
            found[i] = source(row, CHECKS["EHS-03"][i], line.strip()[:400])
    if len(found) == 4:
        return awarded(item, "위험성평가·TBM·안전보건 예산 집행·경영자 검토의 목표 및 지표 확인",
                       [found[i] for i in range(4)])


def accident_result(item, rows, as_of):
    """Only use complete, explicitly labelled annual comparisons in one document."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(as_of)):
        return None
    year = int(str(as_of)[:4])
    table = {}
    sources = set()
    for row in rows:
        if row.get("reference_only") or not eligible(row["text"], row["file_name"], row["location"]):
            continue
        text = row["text"]
        if "근로복지공단" not in text and "안전보건공단" not in text:
            continue
        if "산업재해율" not in text or "확인서" not in text:
            continue
        for line in text.splitlines():
            match = re.search(r"(?<!\d)(20\d{2})년\s*[|, ]*"
                              r"(?:당사|업체|사업장)\s*재해율\s*[:= ]\s*(\d+(?:\.\d+)?)\s*%"
                              r"\s*[|, ]*동종(?:업종)?\s*평균(?:재해율)?\s*[:= ]\s*(\d+(?:\.\d+)?)\s*%"
                              r"\s*[|, ]*사망(?:자|재해)?\s*[:= ]\s*(\d+)\s*(?:명|건)", line)
            if match:
                y, own, mean, deaths = match.groups()
                if int(y) in table:
                    return None
                sources.add(row["file_id"])
                table[int(y)] = (Decimal(own) >= Decimal(mean), int(deaths),
                                 source(row, "공단 재해율 비교", line.strip()[:400]))
    if len(sources) != 1 or set(table) != {year - i for i in range(1, 4)}:
        return None
    deaths = sum(table[year-i][1] for i in (1, 2))
    count = sum(v[0] for v in table.values())
    if table[year-3][0] and count < 3 and not deaths:
        return None  # The result depends on which observation window is used.
    points = -10 if deaths or count >= 2 else -5 if count else 0
    return awarded(item, f"동종 평균 이상 {count}개년 · 최근 2년 사망 {deaths}건",
                   [v[2] for v in table.values()], points)


def _new_hire_result(item, facts, groups, linked):
    ok, note, records = linked or duration(facts)
    if not ok or not any(1 in f.get("met", ()) for f in records):
        return None
    proof = [dict(f, condition="신규교육 이수시간") for f in records]
    labels = []
    for index, label, pattern in ((2, "채점한 시험지", r"채점|[0-9]점"),
                                  (3, "현장 맞춤 교안", "현장|사업장|맞춤")):
        example = groups.get(index)
        if example:
            if not re.search(pattern, compact(example["evidence_summary"])):
                return None
            proof.append(dict(example, condition=label))
            labels.append(label)
    # Missing bonus tags on a single record still go through full adjudication.
    if len(records) == 1 and len(labels) < 2:
        return None
    return awarded(item, note + " · " + (" · ".join(labels) + " 확인" if labels else "기본 이수 확인"),
                   proof, 1 + len(labels))


def proven_result(item, facts, *, linked=None):
    """A second adjudication is unnecessary for an unambiguous complete set."""
    key = item["item_id"]
    if key not in {"EHS-02", "EHS-03", "EHS-04", "EHS-05", "EHS-06", "EHS-07", "EHS-13", "EHS-14",
                   "EHS-15", "EHS-16", "EHS-17", "EHS-20", "EHS-21"}:
        return None
    groups = {}
    for f in facts:
        if f["role"] == "reference":
            continue
        text = compact(f["evidence_summary"])
        if NEGATIVE.search(text) or not eligible(text, f["file_name"], f["location"]):
            return None
        for i in f.get("met", ()):
            groups.setdefault(i, f)
    if key == "EHS-13":
        if any(re.search(r"시간미달|교육미실시|교육시간부족|최종이수시간", compact(f["evidence_summary"]))
               for f in facts if f["role"] != "reference"):
            return None
        return _new_hire_result(item, facts, groups, linked)
    labels = CHECKS[key]
    if len(groups) != len(labels):
        return None
    values = [groups[i] for i in range(1, len(labels)+1)]
    texts = [compact(f["evidence_summary"]) for f in values]
    if key == "EHS-02":
        if len({f["file_id"] for f in values}) > 1 or not all(re.search(regex, text) for regex, text in zip(
                ("생명|근로자|안전|건강", "자원|인력|투자|지원|물적|예산", "공급|수급|협력|계약|도급|파트너"), texts)):
            return None
    if key == "EHS-03" and not all(re.search(regex, text) and TARGET.search(f["evidence_summary"])
                                   for regex, text, f in zip(ACTIVITIES, texts, values)):
        return None
    if key == "EHS-04":
        if (not all(word in texts[0] for word in ("대표이사", "경영책임자"))
                or not re.search("서명확인|서명있음|날인완료|결재완료|서명완료", texts[0])
                or not re.search("실적|실시|개선|조치", texts[1])
                or not re.search(r"\d+(?:건|회|명|월|원)", texts[1])):
            return None
    if key == "EHS-05" and not ("조직" in texts[0] and re.search("책임자|감독자|관리자", texts[0])):
        return None
    if key in {"EHS-06", "EHS-07"}:
        role = "안전보건관리책임자" if key == "EHS-06" else "관리감독자"
        if not all(role in t for t in texts) or not re.search("선임증|선임장|선임서", texts[0]):
            return None
        if not re.search("교육수료증|교육이수증|수료증", texts[1]):
            return None
        names = []
        for f in values:
            name = re.search(r"(?:성명|이름)\s*[:：|]\s*([가-힣]{2,5})(?![가-힣])", f["evidence_summary"])
            if not name and "성명흐림" not in compact(f["evidence_summary"]):
                return None
            if name and name[1] != "흐림":
                names.append(name[1])
        if len(set(names)) > 1:
            return None
    if key == "EHS-21" and not ("연락" in texts[0] and re.search(r"\d{8,11}", texts[0])):
        return None
    if key in {"EHS-16", "EHS-17"}:
        all_text = " ".join(compact(f["evidence_summary"]) for f in facts if f["role"] != "reference")
        if "수의계약" not in all_text or "입찰" in all_text:
            return None
        if key == "EHS-16" and not ("평가" in texts[0] and "선정" in texts[0] and "평가표" in texts[1]):
            return None
        if key == "EHS-17" and not ("회의록" in texts[0] and "합동" in texts[1] and "점검" in texts[1]):
            return None
    if key == "EHS-20":
        if not all(re.search(pattern, value) for pattern, value in zip(
                ("시나리오|유형별", "훈련", "소방서|병원", "책임|권한", "절차|대응", "사후|개선"), texts)):
            return None
    if key in ("EHS-14", "EHS-15"):
        if training_report(facts)[1] or not re.search(r"[1-9]\d*시간", texts[0]):
            return None
        if not re.search(r"20\d\d", texts[0]) or not re.search("이수|수료|교육일지", texts[0]):
            return None
        if key == "EHS-15" and not re.search(r"(?:이수율|수료율)\s*[:：|]?\s*100\s*%", values[0]["evidence_summary"]):
            return None
        if key != "EHS-14" and not (re.search("채점|[0-9]점", texts[1]) and re.search("현장|사업장|맞춤", texts[2])):
            return None
    proof = [dict(f, condition=label) for f, label in zip(values, labels)]
    return awarded(item, " · ".join(labels) + " 확인", proof)
