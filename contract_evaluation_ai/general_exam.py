"""Worksheet 18: public insurer rosters. No identity matching or individual health fields."""
from collections import defaultdict
from contextlib import closing
from datetime import date
from decimal import Decimal
import re
import unicodedata

from .guide import compact
from .quick_checks import awarded, source
from .certificates import EXAMPLE


OFFICIAL = re.compile(r"건강보험공단|사업장(?:일반)?건강검진대상자?명단|국민건강보험edi|nhis")
YEAR = re.compile(r"(?<!\d)(20\d{2})년")
DATE = r"(20\d{2})[년./-](\d{1,2})[월./-](\d{1,2})(?!\d)일?"
AS_OF = re.compile(r"기준(?:일자?|날짜)?[:：=|]*" + DATE)
AS_OF_SUFFIX = re.compile(DATE + r"기준")
ISSUED = re.compile(r"(?:발급|출력|작성|조회)일(?:자)?[:：=|]*" + DATE)
NUMBER = r"[:：=|]*(\d{1,6})(?:명|인(?!원)|(?=$|[|,;]))"
TOTAL = re.compile(r"(?:총검진대상자|총대상자?|검진대상자?|대상자|대상인원|총인원|대상|근로자수)(?:수|인원)?" + NUMBER)
DONE = re.compile(r"(?<!미)(?:수검완료|수검인원|수검자|수검|검진완료|검진실시인원)(?:자|인원|수)?" + NUMBER)
MARK = re.compile(r"수검완료|검진완료|미수검|미실시|대상아님|비대상|불명|판독불가")
GENERAL = re.compile(r"일반(?:건강)?검진(?:(?:실시|수검|검진|완료)(?:여부|상태|결과)?)?")
STATUS = re.compile(r"(?:실시|수검|검진|완료)(?:여부|상태|결과)")
ROSTER_COLUMN = re.compile(r"일반(?:건강)?검진[([|:]?(?:실시|수검)(?:여부|상태)[)\]]?")
OTHER_TEST = re.compile(r"구강(?:건강)?검진|암검진|위암|대장암|유방암|자궁경부암|간암|폐암|특수건강")


def _normal(value):
    return re.sub(r"\s+|(?<=\d),(?=\d{3}(?!\d))", "", unicodedata.normalize("NFKC", value))


def image_column(answer):
    """Normalize a one-value-per-person response before storing the reading."""
    rows = answer.get("general_rows")
    if not isinstance(rows, list) or not rows:
        return None
    values = []
    for row in rows:
        value = row.get("status") if isinstance(row, dict) else row
        value = _normal(value) if isinstance(value, str) else ""
        values.append(value if MARK.fullmatch(value) else "불명")
    if all(v in {"불명", "판독불가"} for v in values):
        return None
    header = str(answer.get("text") or "")
    # Do not save a second transcription of the same rows or personal fields.
    header = [line for line in header.splitlines() if not MARK.search(_normal(line))
              and not ROSTER_COLUMN.search(_normal(line))]
    if not _year(_normal(" ".join(header))):
        year = _year(_normal(str(answer.get("text") or "")))
        if year:
            header.append(f"검진연도 {year}")
    return "\n".join(header + ["일반검진 실시여부: " + ",".join(values)])


def pdf_column(page):
    """Read the guide p.26 column by coordinates when the PDF has real text."""
    def headings(label):
        with closing(page.search(label)) as search:
            while hit := search.get_next():
                start, size = hit
                left, bottom, _, top = page.get_charbox(start)
                right = page.get_charbox(start + size - 1)[2]
                if right > left:
                    yield (left + right) / 2, bottom, top - bottom

    # Pair headings on the same line, not the occurrence in a page title.
    oral = list(headings("구강검진"))
    for x, y, height in headings("일반검진"):
        for other, bottom, _ in oral:
            gap = other - x
            if gap <= 0 or abs(bottom - y) > height:
                continue
            def column(center):
                return _normal(page.get_text_bounded(left=center - gap * .48, right=center + gap * .48,
                                                     top=min(y, bottom)))
            values = column(x)
            if "실시여부" not in values or "대상여부" in values:
                continue
            marks = MARK.findall(values)
            # Avoid accepting only part of the column when a row did not
            # extract. The neighbouring exam is never counted for scoring.
            if not marks or len(MARK.findall(column(other))) > len(marks):
                continue
            for index, row_y, _ in headings("연번"):
                if index < x and abs(row_y - y) <= height * 3:
                    numbers = page.get_text_bounded(left=index-gap*.22, right=index+gap*.22, top=min(row_y, y))
                    rows = re.findall(r"(?<!\d)\d{1,5}(?!\d)", numbers)
                    if rows and len(rows) != len(marks):
                        return None
            return "일반검진 실시여부: " + ",".join(marks)
    return None


def _year(text):
    text = re.sub(DATE, "", text)
    years = set(YEAR.findall(re.sub(r"(?:발급|출력|작성)일(?:자)?[:：]*20\d{2}년", "", text)))
    if not years:
        years.update(re.findall(r"(?:검진|대상|사업)(?:연도|년도|년)[:：=|]*(20\d{2})(?!\d)", text))
    return int(next(iter(years))) if len(years) == 1 else None


def _roster_date(text):
    # Only a roster's dated header is relevant, never a person's exam date
    # or the time at which a copy was uploaded.
    for patterns in ((AS_OF, AS_OF_SUFFIX), (ISSUED,)):
        dates = set()
        for pattern in patterns:
            for match in pattern.finditer(text):
                try:
                    dates.add(date(*map(int, match.groups())))
                except ValueError:
                    continue
        if dates:
            return max(dates)
    return date.min


def _status_list(text):
    """Accept a labelled general-only list, even with numbered or wrapped rows."""
    text = re.sub(r"(일반(?:건강)?검진)\s+(?=(?:실시|수검)(?:여부|상태))", r"\1", text)
    value = _normal(text.replace("\n", ",")).replace("*", "")
    header = ROSTER_COLUMN.search(value)
    if (not header or OTHER_TEST.search(value[header.end():]) or MARK.search(value[:header.start()])
            or TOTAL.search(value[:header.start()]) or DONE.search(value[:header.start()])):
        return []
    tail = value[header.end():].strip("=:：,|")
    if not tail:
        return []
    tail = re.sub(r"(?:^|[,|;])(?:[-•]|\d{1,5}(?:[.)번:：]|\||(?=수검완료|미수검|대상아님)))", ",", tail)
    if re.sub(r"[,|;/·，]+", "", MARK.sub("", tail)):
        return []
    return MARK.findall(tail)


def _aligned_column(rows):
    column = None
    count = 0
    for row in rows:
        for line in row["text"].splitlines():
            cells = _cells(line)
            column = _column(cells, column)
            if MARK.search(_normal(line)):
                if column is None or not MARK.fullmatch(cells.get(column, "")):
                    return False
                count += 1
    return count > 0


def _pages(records):
    # Prefer a single representation of a page. Never count native text and a
    # transcription of the same table twice.
    pages = defaultdict(lambda: defaultdict(list))
    for r in records:
        if not (r.get("reference_only") or "(참조)" in r["location"]
                or EXAMPLE.search(r["text"]) or EXAMPLE.search(r["file_name"])):
            pages[r["location"]][r["kind"]].append(r)
    for variants in pages.values():
        native = variants.get("text") or variants.get("cells") or []
        column = [r for r in native if "-general-column-" in str(r.get("unit_key", ""))]
        if column:
            yield [dict(r, header_only=True) for r in native if r not in column] + column
            continue
        raw = _normal("\n".join(r["text"] for r in native))
        visual_column = any(ROSTER_COLUMN.search(compact(r["text"])) and MARK.search(_normal(r["text"]))
                            for r in variants.get("image", []))
        after_label = ROSTER_COLUMN.split(raw, maxsplit=1)[-1]
        flattened = (OTHER_TEST.search(after_label) or visual_column) and not any(
            re.search(r"\||\t", r["text"]) for r in native)
        # A delimiter in the PDF heading does not imply that individual
        # flattened rows still align. Prefer a dedicated general-only reading.
        if (native and any(_status_list(r["text"]) for r in variants.get("image", []))
                and not _aligned_column(native) and not (TOTAL.search(raw) and DONE.search(raw))):
            yield [dict(r, header_only=True) for r in native] + variants["image"]
        elif native and (not flattened or any(_status_list(r["text"]) for r in native)) and (DONE.search(raw) or MARK.search(raw)):
            yield native
        elif native and (flattened or variants.get("image")):
            # The picture may transcribe only status cells. Keep the original
            # issuer, year and population, but never count ambiguous native
            # marks (e.g. a cancer result in a neighbouring column).
            yield [dict(r, header_only=True) for r in native] + variants.get("image", [])
        else:
            yield variants.get("image") or native


def _cells(line):
    # Keep Excel column letters even when intermediate cells are empty.
    cells = {}
    line = line.strip(" ")
    if line.startswith("|") and line.endswith("|"):
        line = line[1:-1]
    for index, cell in enumerate(re.split(r"[|\t]", line)):
        coord = re.match(r"^(?:표머리글:|행내용:)?([A-Z]{1,3})\d+=(.*)$", _normal(cell))
        key, value = (coord[1], coord[2]) if coord else (index, _normal(cell))
        cells[key] = value.strip("* ")
    return cells


def _column(cells, previous):
    if len(cells) < 2:
        return previous
    for key, value in cells.items():
        if GENERAL.fullmatch(compact(value)):
            return key
    # A two-tier header can have separate "대상여부" and "실시여부" cells.
    if previous is not None and "대상여부" in cells.get(previous, ""):
        keys = list(cells)
        for key in keys[keys.index(previous)+1:]:
            if cells[key]:
                return key if STATUS.fullmatch(cells[key]) else None
    return previous


def _marks(line, col, cells, *, single_status=False):
    # Some readers repeat the field label on *each* row, including next to
    # the oral exam. Only use the value immediately following our label.
    raw = _normal(line)
    label = ROSTER_COLUMN.search(raw)
    if label:
        field = OTHER_TEST.split(raw[label.end():], maxsplit=1)[0].strip(":：=|*;,")
        if MARK.fullmatch(field):
            return [field]
    if "암검진" in line and "일반검진" not in line:
        return []
    if col is not None and not re.search("일반(?:건강)?검진", line):
        if len(cells) > 1 or isinstance(col, str):
            value = cells.get(col, "")
            if STATUS.fullmatch(value) or re.search("합계|소계|순번|성명|대상여부", line):
                return []
            if value in {"수검완료", "검진완료"}:
                return ["수검완료"]
            if value in {"미실시", "미수검"}:
                return ["미수검"]
            if value in {"비대상", "대상아님"}:
                return ["비대상"]
            if value in {"불명", "판독불가"} or (not value and any(
                    re.fullmatch(r"\d{1,5}|[가-힣*○]{2,5}", s) for s in cells.values())):
                return ["불명"]
            return []
    # In an unstructured row followed by cancer columns, only a fully
    # identified general-exam column or an explicit status list is usable.
    line = OTHER_TEST.split(_normal(line), maxsplit=1)[0]
    if DONE.search(line) or "미반영" in line:
        return []
    if single_status and not OTHER_TEST.search(line) and len(MARK.findall(line)) == 1:
        # Scans and PDF text often retain the row number or a masked name,
        # but lose all column separators. Never guess across multiple exams.
        if not re.search(r"합계|집계|총계|범례|예시|대상자수|미수검자|수검완료자", line):
            return MARK.findall(line)
    if not re.search(r"일반검진|일반건강검진", line) and not re.fullmatch(
            r"(?:수검완료|검진완료|미수검|미실시|대상아님|비대상|불명|판독불가|[,|;/])+", line):
        return []
    return MARK.findall(line)


def _read_file(records, years, data, additions):
    pages = list(_pages(records))
    text = compact("\n".join(r["text"] for page in pages for r in page))
    label = records[0]["file_name"]
    roster = bool(ROSTER_COLUMN.search(text) and MARK.search(text))
    # A scan can omit the issuer's logo. Accept the actual status column,
    # never a hospital supplement, free-standing count or filename alone.
    official = OFFICIAL.search(text) or (roster and not re.search(r"병원|특수건강|자체집계", text))
    if "일반" not in text and "일반" not in label:
        return "일반검진 열 미확인"
    if not official and "공단미반영" not in text:
        return "공단 명단 또는 일반검진 실시여부 열 미확인"
    body = _normal("|".join(r["text"] for page in pages for r in page))
    year = _year(body)
    need_year = not year and not YEAR.search(re.sub(DATE, "", body))
    if need_year:
        years_in_name = set(re.findall(r"(?<!\d)(20\d{2})(?!\d)", label))
        if not years_in_name:
            years_in_name = {"20" + n for n in re.findall(r"(?<!\d)(\d{2})\s*년", label)}
        if len(years_in_name) == 1:
            year = int(years_in_name.pop())
        elif "전년도" in label or "작년" in label:
            year = years[0]
        elif "올해" in label or "금년도" in label:
            year = years[1]
    stamp = _roster_date(body)
    if need_year and not year and stamp != date.min and (AS_OF.search(body) or AS_OF_SUFFIX.search(body)):
        year = stamp.year
    if year not in years and (year or not any(str(y) in body for y in years)):
        return "검진연도 미확인 또는 평가기간 밖"
    # "(일반/암 검진)" in the report title is not an adjacent cancer column.
    single_status = bool(roster and not OTHER_TEST.search(ROSTER_COLUMN.split(text, maxsplit=1)[-1]))
    col = None
    for page in pages:
        for row in page:
            ordered = _status_list(row["text"]) if not row.get("header_only") else []
            if ordered and official and year in years and _year(_normal(row["text"])) in (None, year):
                data[year][stamp]["marks"].append((row, ordered))
                continue
            lines = re.split(r"[\r\n]+|(?=(?<!\d)20\d{2}년도?\s*(?:일반|대상))", row["text"])
            for line in lines:
                raw = _normal(line)
                if not raw:
                    continue
                title = _year(raw)
                if title and re.search(r"대상|일반|건강검진|검진[연년]도|공단|수검완료|^20\d\d년도?$", raw):
                    if year != title:
                        col = None
                    year = title
                if year not in years:
                    continue
                if "특수건강" in raw or "배치전" in raw:
                    continue
                if "공단미반영" in raw:
                    count = DONE.search(raw)
                    if (count and "병원" in raw and not re.search("암검진|미확인|예정|미첨부", raw)
                            and re.search("결과확인|보완확인|결과첨부|추가인정", raw)):
                        additions[year].append((int(count[1]), row))
                    continue
                if not official:
                    continue  # A hospital supplement cannot supply the insurer's denominator.
                summary = data[year][stamp]
                fields = _cells(line)
                if not row.get("header_only"):
                    col = _column(fields, col)
                    marks = _marks(line, col, fields, single_status=single_status)
                    if marks:
                        summary["marks"].append((row, marks))
                        continue
                field = re.split(r"구강검진|암검진(?!대상자)|위암|대장암|유방암|자궁경부암", raw)[0]
                for name, pattern in (("total", TOTAL), ("done", DONE)):
                    if row.get("header_only") and name == "done":
                        continue
                    for found in pattern.finditer(field):
                        value = int(found[1])
                        summary[name].setdefault(value, row)


def _summary():
    return dict(total={}, done={}, marks=[])


def evaluate(item, records, as_of, *, incomplete=False, primary_only=False):
    """Annual totals first, otherwise the marked rows of an insurer roster."""
    proof = []
    def review(why):
        return dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                    status="review_required", score=None, reason=why, evidence=proof,
                    satisfied_requirements=[], missing_requirements=[why], confidence=None)

    try:
        current = date.fromisoformat(str(as_of)[:10]).year
    except ValueError:
        return review("일반검진 평가 기준일 확인 필요")
    years = (current - 1, current)
    docs = defaultdict(list)
    for row in records:
        docs[row.get("file_sha256") or row["file_id"]].append(row)
    data, additions = defaultdict(lambda: defaultdict(_summary)), defaultdict(list)
    skipped = set()
    for group in docs.values():
        # Same original re-uploaded as another attachment is one file.
        why = _read_file([r for r in group if r["file_id"] == group[0]["file_id"]], years, data, additions)
        if why:
            skipped.add(why)
    totals, done, stamps, exclusions = {}, {}, {}, {}
    unknown = 0
    for year in years:
        snapshots = data[year]
        available = [stamp for stamp, entry in snapshots.items() if any(entry.values())]
        if not available:
            continue
        stamps[year] = max(available)
        record = snapshots[stamps[year]]
        if len(record["total"]) > 1 or len(record["done"]) > 1:
            return review(f"{year}년 공단 일반검진 집계가 서로 달라 대상·완료 인원 확인 필요")
        marks = [m for _, values in record["marks"] for m in values]
        excluded = sum(m in {"대상아님", "비대상"} for m in marks)
        population = len(marks) - excluded
        invalid = sum(m in {"불명", "판독불가"} for m in marks)
        declared = next(iter(record["total"]), None)
        # A printed count can be the entire roster or the already-filtered total.
        # Never subtract exclusions twice or infer the denominator from a fragment.
        complete = bool(marks) and declared in (None, len(marks), population)
        if complete:
            exclusions[year] = excluded
            totals[year] = population
            proof.append(source(record["marks"][0][0], "일반검진 명단 행 집계",
                                f"{year}년 명단 {len(marks)}명 · 대상아님 {excluded}명 제외 · 대상 {population}명"))
        elif declared is not None:
            totals[year] = declared
            proof.append(source(record["total"][declared], "일반검진 대상", f"{year}년 대상 {declared}명"))
        if record["done"] and (not complete or invalid):
            n, row = next(iter(record["done"].items()))
            done[year] = n
            proof.append(source(row, "일반검진 완료", f"{year}년 수검완료 {n}건"))
        elif marks:
            unknown += invalid + max(0, totals.get(year, 0) - population)
            done[year] = sum(m in {"수검완료", "검진완료"} for m in marks)
            cited = set()
            for row, _ in record["marks"]:
                if row["file_id"] not in cited:
                    proof.append(source(row, "일반검진 실시여부", f"{year}년 수검완료 {done[year]}건"))
                    cited.add(row["file_id"])
        if year in done and year in totals and done[year] > totals[year]:
            return review(f"{year}년 완료 인원이 해당 연도 대상 인원보다 많아 중복 자료 확인 필요")
    if primary_only and (len(totals) < 2 or len(done) < 2):
        return review("두 연도 공단 자료 추가 대조")
    if not totals:
        if skipped and not data:
            return review("일반검진 · " + " · ".join(sorted(skipped)))
        if any(MARK.search(_normal(row["text"])) for rows in docs.values() for row in rows):
            return review("검진 상태는 보이지만 일반검진 열과 다른 열을 구분할 수 없습니다.")
        return review("일반검진 실시여부 열에서 수검완료·미수검·대상아님을 확인할 수 없습니다." if docs else
                      "일반검진 공단 명단에 해당하는 판독 자료를 찾지 못했습니다.")
    if not totals[max(totals)]:
        return review(f"{max(totals)}년 명단의 일반검진 대상 0명 · 실시율 산정 불가")
    latest = max(totals)
    base = totals[latest]
    stamp = stamps[latest]
    when = f" ({stamp.isoformat()})" if stamp != date.min else ""
    basis = f"{latest}년 명단{when} 기준 {base}명"
    if exclusions.get(latest):
        basis += f"(대상아님 {exclusions[latest]}명 제외)"
    completed = sum(done.values())
    extra = []
    for year, support in additions.items():
        if len(support) != 1 or year not in done:
            unknown += sum(n for n, _ in support)
            continue
        n, row = support[0]
        if year in totals and n + done[year] > totals[year]:
            return review(f"{year}년 공단 미반영 보완 인원 중복 확인 필요")
        completed += n
        extra.append(f"{year}년 병원 보완 {n}건")
        proof.append(source(row, "공단 미반영 병원 보완", f"{year}년 추가 {n}명"))
    passed = completed * 10 >= base * 9
    if not passed and (latest not in done or (completed + unknown) * 10 >= base * 9
                       or any(y not in done for y in totals)):
        return review(f"{basis} 중 수검완료 {completed}건 확인 · 추가 수검 내역에 따라 90% 판정이 달라질 수 있음")
    counts = " + ".join([f"{y}년 {done[y]}건" for y in sorted(done)] + extra)
    pct = Decimal(min(completed, base)) * 100 / base
    cap = " (상한 적용)" if completed > base else ""
    reason = f"{basis} · {counts} · 총 {completed}건 · 실시율 {pct:.2f}%{cap}"
    if not passed:
        reason += " (90% 미만)"
    result = awarded(item, reason, proof, int(passed))
    if result and not passed and (incomplete or len(done) < 2):
        result["missing_requirements"].append("연도별 검진 자료 일부 미확인")
    return result or review("평가표 허용 점수 확인 필요")
