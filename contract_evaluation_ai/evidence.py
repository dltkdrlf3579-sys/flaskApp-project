"""Bounded evidence requests with citations resolved against the supplied units."""
from __future__ import annotations

from collections import defaultdict
import json
import re
from decimal import Decimal
from datetime import date

from .risk_score import apply_risk_score


ROLES = {
    "representative": "대표 작업", "hazard": "고위험 항목", "measure": "감소대책",
    "photo": "완료사진", "inspection": "점검기록", "reference": "작성 예시·참고",
    "other": "관련 문구",
}


def _wire(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _certificate_dates(verdict, cited):
    dates = []
    for cert in verdict.get("certificates") or []:
        if not isinstance(cert, dict):
            raise ValueError
        system, raw = cert.get("system"), cert.get("expiry_text")
        source = cited.get(str(cert.get("file_id")))
        if system not in ("ISO45001", "KOSHA-MS") or not source or not isinstance(raw, str) or raw not in source["evidence_summary"]:
            raise ValueError
        parts = re.fullmatch(r"\s*(\d{4})\s*[년./-]\s*(\d{1,2})\s*[월./-]\s*(\d{1,2})\s*[일.]?\s*", raw)
        if parts:
            end = date(*map(int, parts.groups()))
        else:
            from dateutil.parser import parse
            if not (re.search(r"\b\d{4}\b", raw) and re.search(r"[a-zA-Z]{3}", raw)
                    and re.search(r"\b\d{1,2}\b", raw)):
                raise ValueError
            end = parse(raw).date()
        dates.append((system, end))
    return sorted(set(dates))


def _pack(records, byte_limit):
    """Budget includes serialized metadata and separators; split long units, never drop tails."""
    batch = []
    used = 2
    for record in records:
        pending = [record]
        while pending:
            current = pending.pop()
            size = len(_wire(current).encode("utf-8")) + 1
            if size + 2 > byte_limit:
                text = current["text"]
                mid = len(text) // 2
                if not mid:
                    raise ValueError("단위 출처 또는 평가 기준이 요청 한도를 초과했습니다.")
                pending.extend([dict(current, text=text[mid:]), dict(current, text=text[:mid])])
                continue
            if batch and used + size > byte_limit:
                yield batch
                batch, used = [], 2
            batch.append(current)
            used += size
    if batch:
        yield batch


def _model_facts(client, instruction, batch):
    payload = [{"source": str(i), "text": row["text"], "location": row["location"],
                "kind": row["kind"], "reference_only": row.get("reference_only", False)}
               for i, row in enumerate(batch)]
    if client.mode == "mock":
        # A literal search demonstrates retrieval, without manufacturing an AI observation.
        facts = []
        for row in payload:
            for line in row["text"].splitlines():
                if re.search(r"위험|감소대책|점검|개선|방호|완료사진|서명|대표작업|대표 작업", line):
                    facts.append({"source": row["source"], "role": "other", "quote": line[:300]})
        return {"facts": facts}
    return client.read_facts(instruction, _wire(payload))


def _validated_facts(answer, batch):
    if not isinstance(answer.get("facts"), list):
        raise ValueError("판독 결과의 근거 배열을 확인할 수 없습니다.")
    for fact in answer["facts"]:
        if not isinstance(fact, dict):
            raise ValueError("판독 결과의 근거 형식이 올바르지 않습니다.")
        key = str(fact.get("source", ""))
        if not key.isascii() or not key.isdigit() or len(key) > 8 or int(key) >= len(batch):
            raise ValueError("요청 범위 밖의 근거 ID가 반환되었습니다.")
        src = batch[int(key)]
        role = fact.get("role")
        quote = fact.get("quote")
        if role not in ROLES or not isinstance(quote, str) or not quote.strip() or quote not in src["text"]:
            raise ValueError("원문에서 확인할 수 없는 인용 또는 근거 종류입니다.")
        fields = {}
        for field in ("work", "risk", "measure"):
            value = fact.get(field, "")
            if not isinstance(value, str) or value not in src["text"]:
                raise ValueError("원문에서 작업·위험요인·대책을 확인할 수 없습니다.")
            fields[field] = value.strip()
        if role == "photo" and not (src.get("kind") == "image" and src.get("preview")):
            role = "other"
        if src.get("reference_only") or "(참조)" in src["location"]:
            role = "reference"
        checks = fact.get("checks")
        if isinstance(checks, list) and all(isinstance(c, str) and re.fullmatch(r"R(?:10|[1-9])", c) for c in checks):
            fields["checks"] = tuple(sorted(set(checks)))
        yield dict(fields, file_id=src["file_id"], file_name=src["file_name"],
                   unit_key=src["unit_key"], location=src["location"], role=role,
                   condition=ROLES[role], evidence_summary=quote,
                   status="실적 근거 제외" if role == "reference" else "대조 후보")


def _assess_links(facts):
    representatives = {f["work"] for f in facts if f["role"] == "representative" and f["work"]}
    if len(representatives) != 1:
        return ["대표 작업을 하나로 특정할 근거 확인 필요"]
    work = representatives.pop()
    groups = defaultdict(list)
    for fact in facts:
        if fact["work"] == work and fact["risk"] and fact["role"] != "reference":
            groups[fact["risk"]].append(fact)
    notes = []
    for risk, group in groups.items():
        roles = {f["role"] for f in group}
        if "hazard" not in roles:
            continue
        measures = {f["measure"] for f in group if f["measure"] and f["role"] in ("measure", "hazard")}
        same_measure = {f["role"] for f in group if f["measure"] in measures}
        missing = []
        if len(measures) != 1:
            missing.append("감소대책 특정")
        for role in ("photo", "inspection"):
            if role not in same_measure:
                missing.append(ROLES[role])
        status = " · ".join(missing) + " 확인 필요" if missing else "원본 대조 필요"
        for fact in group:
            fact["status"] = status
        notes.append(f"{work} / {risk} — {status}")
    return notes or [f"{work} — 연결된 고위험 항목 확인 필요"]


def evaluate_item(item, records, client, settings, byte_limit, incomplete, *, metadata=None):
    if client.mode == "mock" and item["item_id"] != "EHS-09":
        return dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                    score=None, status="review_required", reason="모의 실행 · 사내 AI 판독 대기", evidence=[],
                    satisfied_requirements=[], missing_requirements=[], confidence=None)
    marker = "## 근거 단위 대조"
    instruction = settings["classification_prompt"].rpartition(marker)[2]
    instruction += "\n" + item["manual_text"]
    if metadata and metadata.get("legal_scope"):
        instruction += "\n" + metadata["legal_scope"] + ". 대상 역할·작업의 이행 증빙만 대조한다."
    if item.get("risk_rows"):
        instruction += ("\n모든 R1~R10의 교육·조직·대책·현장이행·적용제외 사실을 빠짐없이 추출한다. "
                        "각 사실의 checks 배열에 관련된 R번호를 모두 기입한다. 불확실하면 빈 배열이다. "
                        "미리 작성된 평가등급이나 총점, 양식 예시를 실행 근거로 쓰지 않는다.")
    facts = []
    issues = []
    seen = set()
    # Conservative UTF-8 byte bound, with protocol/response reserve outside the input budget.
    budget = byte_limit - len(instruction.encode("utf-8")) - 512
    if budget < 512:
        raise ValueError("요청 한도보다 평가 기준이 큽니다.")
    for batch in _pack(records, budget):
        pending = [batch]
        while pending:
            part = pending.pop()
            try:
                answer = _model_facts(client, instruction, part)
                for fact in _validated_facts(answer, part):
                    key = tuple(fact.values())
                    if key not in seen:
                        seen.add(key)
                        facts.append(fact)
            except Exception as exc:
                code = getattr(exc, "status_code", None)
                message = str(exc).lower()
                overflow = code == 413 or any(term in message for term in
                                              ("context_length", "maximum context length", "input is too long"))
                if overflow and len(part) > 1:
                    mid = len(part) // 2
                    pending.extend([part[mid:], part[:mid]])
                elif overflow and len(part[0]["text"]) > 256:
                    row = part[0]
                    mid = len(row["text"]) // 2
                    pending.extend([[dict(row, text=row["text"][mid:])], [dict(row, text=row["text"][:mid])]])
                else:
                    if code in (401, 403):
                        raise RuntimeError("사내 채점 API 인증 설정을 확인하세요.") from exc
                    location = part[0]["file_name"] + " " + part[0]["location"]
                    issues.append(f"{location} 외 {len(part)-1}개 단위 — 근거 추출 응답 확인 필요")
    pending_notes = _assess_links(facts) if item["item_id"] == "EHS-09" and not item.get("risk_rows") else []
    if incomplete:
        issues.append("미판독·부분 판독 자료가 있어 부재 여부를 확정할 수 없습니다.")
    candidate_count = sum(f["role"] != "reference" for f in facts)
    if not candidate_count:
        pending_notes.append("판독한 범위에서 인용 가능한 근거 미발견")
    reason = f"원본 대조 후보 {candidate_count}건. "
    if candidate_count < len(facts):
        reason += f"작성 예시·참고 {len(facts) - candidate_count}건 제외. "
    if client.mode == "mock":
        reason = "[모의 실행 · 문구 검색] " + reason
    reason += "등급 기준 확인 필요." if item.get("evidence_only") else "판정 확인 필요."
    result = dict(item_id=item["item_id"], item_name=item["item_name"], max_score=item["max_score"],
                score=None, status="review_required", reason=reason, evidence=facts,
                satisfied_requirements=[], missing_requirements=pending_notes + issues, confidence=None)
    if (item.get("evidence_only") or client.mode == "mock" or settings.get("execution_mode") == "mixed"
            or incomplete or issues or not facts):
        return result
    if item.get("risk_rows"):
        return apply_risk_score(result, item, client, byte_limit, settings.get("risk_scoring_prompt"))
    sources = [dict(file_id=str(i), file_name=f["file_name"], location=f["location"],
                    role=f["role"], evidence_summary=f["evidence_summary"])
               for i, f in enumerate(facts) if f["role"] != "reference"]
    prompt = settings["scoring_prompt"]
    if item.get("external_scale") and "raw_score" not in prompt:
        prompt += "\n공식 SOP 결과 또는 확인된 POOL 평균 100점 원점수를 raw_score 숫자로 반환한다. 환산은 서버가 수행한다."
    if not sources or len((prompt + item["manual_text"] + _wire(metadata or {}) + _wire(sources)).encode("utf-8")) + 1024 > byte_limit:
        result["missing_requirements"].append("항목 전체 근거를 함께 검토해야 합니다.")
        return result
    verdict = client.score_item(item, metadata or {}, sources, prompt)
    cited = verdict.get("evidence")
    if verdict.get("item_id") != item["item_id"] or not isinstance(cited, list):
        return result
    by_id = {source["file_id"]: facts[int(source["file_id"])] for source in sources}
    if any(not isinstance(c, dict) or str(c.get("file_id")) not in by_id for c in cited):
        return result
    status, score = verdict.get("status"), verdict.get("score")
    if item["item_id"] == "EHS-01" and "expiry_text" in item["manual_text"]:
        try:
            dates = _certificate_dates(verdict, {str(c["file_id"]): by_id[str(c["file_id"])] for c in cited})
        except (ValueError, TypeError, OverflowError):
            result["reason"] = "인증서의 만료일 원문 확인 필요"
            return result
        reason = str(verdict.get("reason") or "")
        if dates:
            expiry = " · ".join(f"{system} 만료기한 : {end.isoformat()}" for system, end in dates)
            reason = expiry + (" · " + reason if reason else "")
        if status == "scored" and score == 5:
            as_of = (metadata or {}).get("assessment_date")
            if not dates or (as_of and all(end.isoformat() < as_of for _, end in dates)):
                result["reason"] = (expiry + " · " if dates else "") + "유효한 인증서의 만료기한 확인 필요"
                return result
        verdict["reason"] = reason
    if status == "review_required" and isinstance(verdict.get("reason"), str) and verdict["reason"].strip():
        result["reason"] = verdict["reason"].strip()
        return result
    if not cited:
        return result
    valid = type(score) in (float, int) and score in item["allowed_scores"]
    if item.get("external_scale"):
        raw = verdict.get("raw_score")
        valid = type(raw) in (float, int) and 0 <= raw <= 100 and any(
            Decimal(n) == Decimal(str(raw)) for c in cited
            for n in re.findall(r"(?<![\d.-])\d+(?:\.\d+)?(?![\d.])", by_id[str(c["file_id"])]["evidence_summary"]))
        if valid:
            score = Decimal(str(raw)) * Decimal("0.30")
    if status == "not_applicable" or (status == "scored" and valid):
        result.update(status=status, score=score if status == "scored" else None,
                      reason=str(verdict.get("reason") or ""), evidence=[by_id[str(c["file_id"])] for c in cited])
    return result
