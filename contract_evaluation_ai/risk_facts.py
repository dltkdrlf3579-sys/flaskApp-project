"""Observed conditions on the rev6 sheet. No model-provided grades or totals."""
from decimal import Decimal
from collections import defaultdict
import re

from .risk_score import _related
from .guide import compact


FIELDS = {
    "R1": ("위험성평가 교육 수료증", "적용 대상 직책 전체 수료 확인"),
    "R2": ("사내 실시규정", "목적·방법", "역할", "시기·절차", "주지·유의사항", "기록·보존"),
    "R3": ("순회점검 부적합 결과", "장비 목록", "물질·MSDS 목록", "사고 이력"),
    "R4": ("참여 근로자 서명", "전 공정 참여 확인"),
    "R5": ("위험요인 기재", "장소·부위 특정", "발생 상황·원인 특정", "사고·질환 등 결과 특정"),
    "R6": ("누출·접촉·흡입", "화재·탄화", "감전·화상", "전자기파", "추락·낙상",
           "전도·낙하·충돌", "질식", "협착", "온열질환"),
    "R7": ("개선대책 기재", "제거·대체 또는 공학적 대책"),
    "R8": ("감소대책 이행 현장사진", "이행 확인 점검기록"),
    "R9": ("결과 게시·전파", "근로자 교육 반영", "3년 보존 이력"),
    "R10": ("하도사 평가서 수령", "검토·승인 이력"),
}


def instruction():
    return (
        '\n각 facts 원소에 관찰한 사실의 코드 배열 observed를 넣는다. 예: ["R2.1","R2.3"]. '
        '숫자는 아래 조건 번호다. 등급, 점수, 자체 판정은 반환하지 않는다. 근거가 없으면 []이다. '
        'R1.2와 R4.2는 전체 범위가 실제 확인된 경우만 기재한다. R6는 실제 도출된 위험만, '
        'R8.1은 role=photo, R8.2는 role=inspection으로 작업명과 대책을 함께 인용한다. '
        '해당 항목 자체가 적용 제외라고 명시한 원문은 R1.na, R8.na, 하도사 미운영은 R10.na로 표기한다.\n'
        + "\n".join(" / ".join(f"{k}.{n} {label}" for n, label in enumerate(labels, 1))
                    for k, labels in FIELDS.items()))


_VALID = {f"{k}.{i}" for k, labels in FIELDS.items() for i in range(1, len(labels)+1)}
_VALID.update(("R1.na", "R8.na", "R10.na"))


def observed(candidate):
    values = candidate.get("observed")
    if isinstance(values, str):
        values = re.split(r"[,;，]", values)
    if not isinstance(values, list):
        raise ValueError("위험성평가 사실 코드 형식 오류")
    valid = set()
    for value in values:
        if not isinstance(value, str):
            continue
        match = re.fullmatch(r"R(10|[1-9])\s*[._-]\s*([1-9]|N/?A)", value.strip(), re.I)
        if match:
            code = f"R{match[1]}." + match[2].lower().replace("/", "")
            if code in _VALID:
                valid.add(code)
    # A spurious extra code must not discard other valid codes in the quote.
    if values and not valid:
        raise ValueError("위험성평가 사실 코드 범위 오류")
    return tuple(sorted(valid))


def _conditions(facts):
    hits = defaultdict(list)
    for fact in facts:
        if fact["role"] == "reference":
            continue
        text = compact(fact["evidence_summary"])
        for code in fact.get("observed", ()):
            if code.endswith(".na"):
                if not re.search("적용제외|미운영|운영하지않|해당없|비대상|의무제외|하도사없", text):
                    continue
            elif re.search("미실시|미제출|미수료|예정|미참여|미작성|서명누락|미이행", text):
                continue
            if code == "R8.1" and fact["role"] != "photo":
                continue
            if code == "R8.2" and fact["role"] != "inspection":
                continue
            hits[code].append(fact)
    return hits


def _points(key, hits, weight):
    labels = FIELDS[key]
    missing = [label for i, label in enumerate(labels, 1) if not hits[f"{key}.{i}"]]
    if len(missing) == len(labels):
        return 0, "제출자료에서 실적 미확인"
    if key == "R8" and not missing:
        if not all(any(_related(photo, log) for log in hits["R8.2"]) for photo in hits["R8.1"]):
            missing.append("사진과 같은 건의 점검기록")
    if key in ("R1", "R2", "R4") and not hits[key + ".1"]:
        return 0, labels[0] + " 미확인"
    if missing:
        more = f" 외 {len(missing)-2}건" if len(missing) > 2 else ""
        return weight / 2, "·".join(missing[:2]) + more + " 미확인"
    return weight, ""


def evaluate(item, facts, options, result, limited):
    hits = _conditions(facts)
    scope = options.get("_r10_scope")
    scope = scope() if callable(scope) else scope
    details, deductions, proof = [], [], []
    earned = total = Decimal(0)
    progress = options.get("_risk_progress")
    rows = item["risk_rows"]
    for ordinal, (key, weight, name, _) in enumerate(rows, 1):
        if progress:
            progress(key, ordinal, len(rows))
        exempt = hits.get(key + ".na")
        if key == "R10" and scope:
            state, explanation, evidence = scope
            proof.extend(dict(f, condition="R10 · 법적 대상 여부 확인서") for f in evidence)
            if state == "not_applicable" and evidence:
                details.append(f"R10 {name} · N/A · {explanation}")
                continue
            if state == "applicable":
                exempt = None
        if exempt:
            proof.append(dict(exempt[0], condition=f"{key} 적용 제외"))
            details.append(f"{key} {name} · N/A · 적용 제외 확인")
            continue
        maximum = Decimal(str(weight))
        points, note = _points(key, hits, maximum)
        total += maximum
        earned += points
        for i, label in enumerate(FIELDS[key], 1):
            matches = hits[f"{key}.{i}"]
            if matches:
                proof.append(dict(matches[0], condition=f"{key} · {label}"))
        if note:
            line = f"{key} {name} −{maximum-points:g}점 · {note}"
            details.append(line)
            deductions.append(line)
        else:
            details.append(f"{key} {name} · 적합")
    result.update(evidence=proof, satisfied_requirements=details)
    if not total:
        result.update(status="not_applicable", reason="위험성평가 적용 항목 없음")
    elif limited and not options.get("_read_no_match") and not any("observed" in f for f in facts):
        result["reason"] = "위험성평가 실적 판독 실패 · 확인 가능한 사실 근거 없음"
        result["satisfied_requirements"] = []
    else:
        score = (earned * Decimal(15) / total).normalize()
        summary = f"적용 배점 {total:g} · 총 감점 {total-earned:g}점"
        warnings = list(result["missing_requirements"])
        if limited and earned < total:
            summary = "일부 판독 실패 · 확인된 자료 기준 잠정 점수 · " + summary
            warnings = warnings or ["일부 증빙 판독 실패 · 누락된 근거에 따라 점수가 달라질 수 있습니다."]
            details.insert(0, "일부 판독 실패 · 확인된 자료 기준 잠정 점수")
        result.update(status="scored", score=score, reason=" / ".join([summary, *deductions]),
                      missing_requirements=warnings + deductions)
    return result
