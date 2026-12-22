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
    "EHS-04": ("대표자 서명·도장·직인·전자 승인 중 하나 확인", "세부 내용에 작성한 관리 실적",
               "예·아니오, Y/N, 체크 등 실제 점검 표시"),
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


def _rate_label(cell):
    label = compact(cell)
    if re.fullmatch(r"(?:해당|귀|본)?(?:당사|업체|기업체?|사업장|회사)(?:의)?(?:산업)?(?:재해율|산재율)?|재해율", label):
        return "own"
    if re.fullmatch(r"동종(?:업종)?(?:동일?규모)?(?:업종)?(?:의)?(?:평균)?(?:산업)?(?:재해율|산재율)?(?:평균)?", label):
        return "mean"
    if re.fullmatch(r"(?:사업장|기업)?(?:사망(?:재해)?(?:자|인원|건)?수?|사망재해발생여부)(?:명|건)?", label):
        return "deaths"


_PERIOD = re.compile(
    r"(?<!\d)(20\d\d)\s*(?:년|[./-])\s*(?:0?[1-9]|1[0-2])\s*월?\s*"
    r"(?:~|～|∼|–|—|-|부터)\s*(20\d\d)\s*(?:년|[./-])\s*(?:0?[1-9]|1[0-2])(?!\d)\s*월?")


def _kosha_lines(text):
    """A PDF row may wrap between the period and rates or between rate cells."""
    pending = ""
    for raw in re.split(r"[\r\n]+", text):
        line = raw.replace("*", "").replace("％", "%").strip()
        if not line:
            continue
        if pending and re.fullmatch(r"[\d\s|.%‱‰]+", line):
            # A trailing/leading delimiter is already a column boundary.
            sep = "" if pending.endswith("|") or line.startswith("|") else ("|" if "|" in pending else " ")
            pending += sep + line
            continue
        if pending:
            yield pending
            pending = ""
        if _PERIOD.search(line):
            pending = line
        else:
            yield line
    if pending:
        yield pending


def _kosha_rows(text):
    """KOSHA '사업장 산업재해율 조회 결과': separate the two metric blocks."""
    block = ""
    header = ""
    for line in _kosha_lines(text):
        token = compact(line)
        if not token:
            continue
        if "산출방식" in token:
            block = header = ""
            continue
        if "사고사망만인율" in token and not _PERIOD.search(line):
            block, header = "fatal", token
            continue
        if re.match(r"^(?:2|기간)?재해율", token) and not _PERIOD.search(line):
            block, header = "rate", token
            continue
        if not block:
            continue
        period = _PERIOD.search(line)
        if not period:
            header += token
            continue
        if period[1] != period[2] or "년평균" in token or "기업" not in header:
            continue
        tail = re.sub(r"^\s*[:|\t]? *", "", line[period.end():]).rstrip(" |\t")
        tail = re.sub(r"(?<=\d) +(?=[%‱‰])", "", tail)
        values = [v.strip() for v in re.split(r"[|\t]", tail)] if re.search(r"[|\t]", tail) else tail.split()
        values = [re.sub(r"\s*(?:%|‱|‰)$", "", v) for v in values]
        if not values or not re.fullmatch(r"\d+(?:\.\d+)?", values[0]):
            continue
        y = int(period[1])
        if "동종동규모평균" not in header or header.index("기업") > header.index("동종동규모평균"):
            continue
        if block == "fatal" and len(values) == 2:
            # A positive company rate establishes occurrence, not a headcount.
            if Decimal(values[0]) > 0:
                yield y, "fatal", "1"
        elif (block == "rate" and "전체" in header and not re.search("사고|질병", header.partition("전체")[0])
              and len(values) in (2, 6) and re.fullmatch(r"\d+(?:\.\d+)?", values[1])):
            yield y, "own", values[0]
            yield y, "mean", values[1]


def _accident_rows(text):
    """Map either orientation of the insurer's table without sorting its numbers."""
    if any(_PERIOD.search(line) for line in text.splitlines()):
        yield from _kosha_rows(text)
        return
    years, columns = {}, {}
    for raw in text.splitlines():
        line = raw.replace("％", "%").replace("*", "").strip(" |\t")
        if not line:
            continue
        inline = re.fullmatch(r"(20\d{2})년\s*[|, ]*"
                              r"(?:당사|업체|사업장|기업)\s*재해율\s*[:= ]\s*(\d+(?:\.\d+)?)\s*%"
                              r"\s*[|, ]*동종(?:업종)?(?:\s*동규모)?\s*평균(?:재해율)?\s*[:= ]\s*(\d+(?:\.\d+)?)\s*%"
                              r"(?:\s*[|, ]*사망(?:자|재해)?\s*[:= ]\s*(\d+)\s*(?:명|건))?", line)
        if inline:
            for field, value in zip(("own", "mean", "deaths"), inline.groups()[1:]):
                if value is not None:
                    yield int(inline[1]), field, value
            continue
        if "|" in line or "\t" in line:
            cells = [c.strip() for c in re.split(r"[|\t]", line)]
        else:
            cells = re.split(r"\s+", re.sub(r"(?<=\d)\s+(?=[%명건])", "", line))
            if years and len(cells) > len(years):
                combined = "".join(cells[:-len(years)])
                if _rate_label(combined):
                    cells = [combined, *cells[-len(years):]]
        dates = {i: int(m[1]) for i, c in enumerate(cells)
                 if (m := re.fullmatch(r"(20\d\d)(?:년도?)?", c))}
        labels = {i: field for i, c in enumerate(cells) if (field := _rate_label(c))}
        if len(dates) >= 3:
            years, columns = dates, {}
        elif {"own", "mean"} <= set(labels.values()):
            columns, years = labels, {}
        elif years and len(labels) == 1:
            field = next(iter(labels.values()))
            # A header may omit the corner cell entirely.
            if len(cells) == len(years) + 1 and min(years) in (0, 1) and next(iter(labels)) == 0:
                for y, value in zip(years.values(), cells[1:]):
                    yield y, field, value
        elif columns and 0 in dates and len(cells) > max(i for i, k in columns.items() if k != "deaths"):
            for i, field in columns.items():
                if i < len(cells):
                    yield dates[0], field, cells[i]


def accident_score(entries):
    """Keys are years before assessment. Only the two latest affect fatalities."""
    if any(deaths for n, (_, deaths) in entries.items() if n <= 2):
        return -10, "최근 2년 사망재해 확인"
    count = sum(hit for hit, _ in entries.values())
    if count >= 2:
        return -10, f"동종·동규모 평균 이상 {count}개년"
    if len(entries) < 3:
        return None, "최근 3개년 기업·동종동규모 평균 재해율 비교값 미확인"
    # Absence of a fatalities column is not evidence of zero deaths and
    # does not block the independent three-year rate comparison.
    return (-5, "동종·동규모 평균 이상 1개년") if count else (0, "3개년 모두 동종·동규모 평균 미만")


def accident_result(item, rows, as_of):
    """Only use complete, explicitly labelled annual comparisons in one document."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(as_of)):
        return None
    year = int(str(as_of)[:4])
    table = {}
    cells = {}
    proof = []
    sources = set()
    for row in rows:
        if row.get("reference_only") or not eligible(row["text"], row["file_name"], row["location"]):
            continue
        text = row["text"]
        title = compact(text + " " + row["file_name"])
        kosha = "사업장산업재해율조회결과" in title
        if not re.search(r"(?:산업)?재해율|산재율", title) or not (kosha or "확인서" in title):
            continue
        if not kosha and not re.search("근로복지공단|안전보건공단|kosha|공단발급", title):
            continue
        for y, field, value in _accident_rows(text):
            if not 1 <= year - y <= 3:
                continue
            if field == "deaths":
                value = re.sub(r"[명건]$", "", value).strip()
                if value in ("없음", "무", "해당없음"):
                    value = "0"
                elif value in ("유", "있음", "발생", "발생함"):
                    value = "1"
                if not value.isdecimal():
                    continue
            elif not re.fullmatch(r"\d+(?:\.\d+)?\s*%?", value):
                continue
            number = Decimal(value.rstrip("%").strip())
            if cells.setdefault((y, field), number) != number:
                return None
            sources.add(row["file_id"])
            if not proof or proof[-1]["unit_key"] != row["unit_key"]:
                proof.append(source(row, "공단 재해율 비교", text[:1200]))
    for y in range(year - 3, year):
        if (y, "own") in cells and (y, "mean") in cells:
            table[year-y] = (cells[y, "own"] >= cells[y, "mean"],
                             cells.get((y, "fatal")) or cells.get((y, "deaths")))
    if len(sources) != 1:
        return None
    if any(cells.get((year-i, k)) for i in (1, 2) for k in ("fatal", "deaths")):
        return awarded(item, "최근 2년 사망재해 확인", proof, -10)
    if len(table) != 3:
        return None
    points, reason = accident_score(table)
    return awarded(item, reason, proof, points) if points is not None else None
