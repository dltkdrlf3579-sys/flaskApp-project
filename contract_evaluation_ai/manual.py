from __future__ import annotations

import re
from typing import Any


ITEM_HEADING_PATTERN = re.compile(
    r"^###\s+\[([^\]]+)\]\s+(.+?)\s*$",
    re.MULTILINE,
)


def parse_active_manual_items(manual_text: str, *, include_fixed_na: bool = False) -> list[dict[str, Any]]:
    parseable_text = re.sub(r"```.*?```", "", manual_text, flags=re.DOTALL)
    matches = list(ITEM_HEADING_PATTERN.finditer(parseable_text))
    items: list[dict[str, Any]] = []

    for index, match in enumerate(matches):
        item_id = match.group(1).strip()
        item_name = match.group(2).strip().strip("`")
        block_end = matches[index + 1].start() if index + 1 < len(matches) else len(parseable_text)
        block = parseable_text[match.start():block_end].strip()
        status = _field_value(block, "상태").lower()
        if item_id.upper().startswith("SAMPLE-"):
            continue
        if status != "active" and not (include_fixed_na and status == "fixed_na"):
            continue

        max_field = _field_value(block, "최대 배점")
        allowed_field = _field_value(block, "허용 점수")
        number = r"\d+(?:\.\d+)?"
        max_score = float(max_field.rstrip("점").strip()) if re.fullmatch(number + r"\s*점?", max_field) else None
        method = _field_value(block, "판정 방식")
        common = dict(item_id=item_id, item_name=item_name, max_score=max_score, manual_text=block)
        if status == "fixed_na":
            items.append(dict(common, fixed_na=True))
            continue
        if method == "위험성평가 환산":
            rows = re.findall(r"^- (R\d+) \| (\d+) \| ([^|\n]+) \| (.+)$", block, re.MULTILINE)
            if ([r[0] for r in rows] != [f"R{i}" for i in range(1, 11)] or
                    any(int(r[1]) <= 0 for r in rows) or sum(int(r[1]) for r in rows) != 100 or max_score != 15):
                raise ValueError("위험성평가 세부항목 10개와 100점·15점 배점을 확인하세요.")
            items.append(dict(common, allowed_scores=[], risk_rows=rows))
            continue
        if method == "SOP 원점수 환산" and max_score == 30:
            items.append(dict(common, allowed_scores=[], external_scale=True))
            continue
        if _field_value(block, "배점 표기") == "감점":
            number = "-?" + number
        allowed_scores = []
        if re.fullmatch(rf"{number}(?:\s*,\s*{number})*", allowed_field):
            allowed_scores = sorted({float(value) for value in allowed_field.split(",")})
        rules = {float(value) for value in re.findall(
            rf"^-\s*({number})\s*점\s*:[ \t]*[^\s\x60\[<].*$", block, re.MULTILINE)}
        evidence_only = _field_value(block, "판정 방식") == "근거 대조"
        if (evidence_only or max_score is None or not allowed_scores or
                max(allowed_scores) > max_score or not rules.issuperset(allowed_scores)):
            items.append({"item_id": item_id, "item_name": item_name, "max_score": None,
                          "allowed_scores": [], "manual_text": block, "evidence_only": True})
            continue
        # The operating worksheet changed the middle band. Accept the previously
        # distributed manual only after validating the original rule set.
        if item_id == "EHS-04" and max_score == 3 and allowed_scores == [0, 1, 3]:
            allowed_scores = [0.0, 2.0, 3.0]
        if item_id == "EHS-11" and max_score == 3 and allowed_scores == [0, 3]:
            allowed_scores = [0.0, 1.0, 3.0]
        items.append({
            "item_id": item_id,
            "item_name": item_name,
            "max_score": max_score,
            "allowed_scores": allowed_scores,
            "manual_text": block,
        })

    return items


def mock_manual_items() -> list[dict[str, Any]]:
    return [{
        "item_id": "MOCK-001",
        "item_name": "개발용 안전관리계획",
        "max_score": 2.0,
        "allowed_scores": [0.0, 1.0, 2.0],
        "manual_text": (
            "### [MOCK-001] 개발용 안전관리계획\n\n"
            "- 상태: active\n"
            "- 최대 배점: 2\n"
            "- 허용 점수: 0, 1, 2\n"
            "- 사외 개발 PC에서 전체 처리 흐름을 검증하기 위한 mock 항목"
        ),
    }]


def _field_value(block: str, label: str) -> str:
    match = re.search(rf"^-[ \t]*{re.escape(label)}[ \t]*:[ \t]*([^\r\n]*)$", block, re.MULTILINE)
    return match.group(1).strip() if match else ""
