"""Worksheet observation IDs and direct, source-bound numerical checks."""
from decimal import Decimal
import re

from .quick_checks import awarded, eligible, source
from .guide import compact


# Short IDs belong to one item only. The model does not assign the points.
CHECKS = {
    "EHS-02": ("생명 보호 및 안전한 근무환경 우선", "위험 통제를 위한 인적·물적 자원 지원",
               "공급자·협력사도 안전방침과 요구사항 준수"),
    "EHS-03": ("위험성평가 목표와 지표", "작업 전 회의(TBM) 목표와 지표",
               "안전보건 예산 집행 목표와 지표", "경영자 검토 목표와 지표"),
    "EHS-04": ("대표이사 및 경영책임자 서명·결재 확인", "각 점검항목에 자체 관리실적 기입(Y/N만은 제외)",
               "각 점검항목에 Y/N 등 점검 결과 표시", "법적 요구사항 위반 명시"),
    "EHS-05": ("업체의 실제 안전보건 조직도에 역할과 조직 배치가 보임",),
    "EHS-06": ("관리책임자 선임증", "동일 직책 교육수료증"),
    "EHS-07": ("관리감독자 선임증", "동일 직책 교육수료증"),
    "EHS-08": ("안전관리자 선임·위탁 증빙", "안전관리자 교육 수료 증빙",
               "보건관리자 선임·위탁 증빙", "보건관리자 교육 수료 증빙",
               "안전보건관리담당자 선임·위탁 증빙", "안전보건관리담당자 교육 수료 증빙"),
    "EHS-10": ("조직도상 관리책임자", "현장점검일지의 점검자", "업무와 기간이 일치하는 위임장"),
    "EHS-11": ("관리감독자가 실제 작성한 현장점검 실적과 점검일",),
    "EHS-13": ("신규채용자 명단·교육일·시간·내용과 이수 실적", "실제 작성·채점된 시험지",
               "해당 사업장 작업과 사고예방에 맞춘 자체 제작 교안", "신규 입사자 없음 명시"),
    "EHS-14": ("최근 6개월 정기교육 대상 명단·대장·시간과 실시 내역",),
    "EHS-15": ("해당 호수 대상 인력과 100% 이수·시간 근거", "실제 작성·채점된 시험지",
               "해당 사업장 작업과 사고예방에 맞춘 자체 제작 교안"),
    "EHS-16": ("재하도사 역량 평가와 선정 실적", "매뉴얼에 따른 평가표 구비", "입찰계약 명시", "수의계약 명시"),
    "EHS-17": ("실제 도급협의체 회의록", "합동점검 실시 기록", "입찰계약 명시", "수의계약 명시"),
    "EHS-18": ("전년도 공단 대상·수검 집계", "올해 공단 대상·수검 집계", "공단 미반영 병원 보완자료"),
    "EHS-19": ("병원 발행 특수·배치전 건강진단 실시 결과표",),
    "EHS-20": ("유형별 시나리오", "연 1회 이상 실제 훈련", "소방서·병원 등 연락체계",
               "책임과 권한", "대응 절차", "사후평가·개선 조치", "일부 유형이라도 실제 훈련 실적(계획 제외)",
               "비상연락체계(내부 연락망 포함)"),
    "EHS-21": ("실제 비상연락망과 연락처 구성, 확인되는 오류 없음",),
    "EHS-23": ("공단 산업재해율 확인서의 연도별 수치와 동종 평균", "최근 2년 사망재해 유무"),
}


def instruction(key, rule):
    labels = CHECKS.get(key)
    if not labels:
        return ""
    rule = rule or '각 인용에 직접 확인한 조건 번호만 정수 배열 met로 반환한다. 없으면 []로 쓴다.'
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


_CHART_TITLE = re.compile(r"(?:환경안전|안전환경|안전보건|보건안전|ehs)(?:관리)?조직도")
_CHART_ROLE = re.compile(
    r"안전보건(?:총괄)?관리책임자|안전보건총괄책임자|안전보건관리담당자|"
    r"관리감독자|안전관리자|보건관리자|안전담당자|보건담당자|대표이사|현장소장")
_CHART_HOLDER = re.compile(
    r"(?:대표이사|대표|이사|부장|팀장|과장|차장|대리|사원)?\s*([가-힣]{2,4})(?=$|[|,\s()·])")
_EMPTY_BOX = re.compile(
    r"성명|이름|담당|직책|입력|작성|대상|선임|지정|확인|필수|배치|미정|부서|조직|안전|보건|대표|역할|업무|교육|공석|예정|미배정")
_CHART_EXCLUDE = re.compile(
    r"작성예|예시|견본|양식|서식|참고자료|가상예|변경이력|구성계획|편성계획|"
    r"조직도(?:제출|첨부|작성|필요|없|미보유)|제출서류|법적대상|위험성평가(?:실시|수행)?조직도")


def organization_result(item, rows):
    """One populated chart in one source unit. Never infer appointments from it."""
    for row in rows:
        text, name = row["text"], row["file_name"]
        if row.get("reference_only") or not eligible(text, name, row["location"]):
            continue
        body = compact(text)
        if NEGATIVE.search(body) or _CHART_EXCLUDE.search(compact(name) + " " + body):
            continue
        if not ("조직도" in body[:180] or _CHART_TITLE.search(compact(name))):
            continue
        roles = set(_CHART_ROLE.findall(body))
        if len(roles) < 2 or roles <= {"대표이사", "현장소장"}:
            continue
        # A rights/obligations list or a collection of unfilled boxes isn't a chart.
        boxes = _CHART_ROLE.split(text)
        holders = [_CHART_HOLDER.match(box.lstrip(" \t\n\r:：|*-")) for box in boxes[1:]]
        if not any(m and not _EMPTY_BOX.search(m[1]) for m in holders):
            continue
        return awarded(item, "안전보건 조직도 및 직책별 배치 확인",
                       [source(row, "안전보건 조직도", text.strip()[:600])])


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
    return awarded(item, f"최근 2년 사망재해 {deaths}건" if deaths else f"동종 평균 이상 {count}개년",
                   [v[2] for v in table.values()], points)
