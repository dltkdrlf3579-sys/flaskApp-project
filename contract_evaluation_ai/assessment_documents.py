"""Immutable JSONL manifests and reusable per-attachment extraction artifacts."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from .settings import PROJECT_ROOT


def stream_sha256(stream):
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def prepare_document(extractor, attachment, evaluation_id, extraction_settings, on_progress):
    path = (PROJECT_ROOT / str(attachment["file_path"])).resolve()
    if not path.is_file():
        raise FileNotFoundError("첨부 원본이 없습니다. 파일 복구 또는 교체가 필요합니다.")
    with path.open("rb") as stream:
        digest = stream_sha256(stream)
    if attachment.get("file_sha256") and digest != attachment["file_sha256"]:
        raise ValueError("등록한 원본과 파일 내용이 다릅니다. 원본 복구 또는 파일 교체가 필요합니다.")
    pdf_pages = Path(attachment["file_name"]).suffix.lower() == ".pdf"
    cache_identity = [evaluation_id, attachment["id"], attachment["file_name"], digest,
                      "ehs-pdf-pages-v2" if pdf_pages else "ehs-units-v1", extraction_settings]
    fingerprint = hashlib.sha256(json.dumps(cache_identity, sort_keys=True).encode()).hexdigest()
    output = extractor.config.get("CONTRACT_EVALUATION", "render_output_folder", fallback="").strip()
    root = PROJECT_ROOT / output if output else path.parent / "extracted"
    directory = root / fingerprint
    directory.mkdir(exist_ok=True, parents=True)
    marker = directory / "complete.json"
    summary = None
    if marker.is_file():
        try:
            saved = json.loads(marker.read_text(encoding="utf-8"))
            manifest = directory / Path(saved["manifest"]).name
            if manifest.is_file() and manifest.stat().st_size == saved["size"]:
                summary = saved
        except (OSError, KeyError, ValueError, TypeError):
            pass
    reused = summary is not None
    if not reused:
        preview_dir = directory / "previews"
        preview_dir.mkdir(exist_ok=True)
        key = uuid4().hex
        manifest = directory / f"{key}.jsonl"
        counts = Counter()
        chars = 0
        warnings = []
        def save(stream, unit):
            nonlocal chars
            state = unit["status"]
            if state not in ("ok", "partial", "failed"):
                raise ValueError("알 수 없는 판독 상태입니다.")
            line = json.dumps(unit, ensure_ascii=False)
            stream.write(line + "\n")
            counts[state] += 1
            chars += len(unit["text"])
            if unit.get("warning") and len(warnings) < 8:
                warnings.append(f"{unit['location']} — {unit['warning']}")
        with manifest.open("x", encoding="utf-8") as stream:
            try:
                for index, unit in enumerate(extractor.iter_units(
                    path, attachment["file_name"], attachment.get("mime_type") or "",
                    attachment.get("description") or "", artifact_dir=preview_dir
                ), 1):
                    save(stream, unit)
                    if index % 25 == 0:
                        on_progress(index)
            except Exception as exc:
                if not counts:
                    raise
                save(stream, dict(unit_key="file-error", location="파일", kind="error", preview="",
                                  status="failed", text="", warning=f"파일 판독 중단 ({type(exc).__name__})"))
        if not counts:
            raise ValueError("처리할 페이지 또는 영역이 없습니다.")
        summary = dict(manifest=manifest.name, counts=dict(counts), chars=chars,
                       size=manifest.stat().st_size, warnings=warnings)
        if set(counts) == {"ok"}:
            tmp = directory / f"{key}.complete"
            tmp.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
            tmp.replace(marker)
    return dict(attachment_id=int(attachment["id"]), file_id=str(attachment["id"]),
                file_name=attachment["file_name"], file_path=str(path), file_sha256=digest,
                extracted_text_path=str(manifest), extracted_char_count=summary["chars"],
                counts=summary["counts"], warnings=summary["warnings"], reused=reused)


def evidence_records(documents):
    for doc in documents:
        with Path(doc["extracted_text_path"]).open(encoding="utf-8") as stream:
            for line in stream:
                unit = json.loads(line)
                if unit["status"] != "failed" and unit["text"].strip():
                    yield dict(source=unit["unit_key"], unit_key=unit["unit_key"], kind=unit["kind"],
                               location=unit["location"], text=unit["text"], preview=unit.get("preview"),
                               reference_only=bool(unit.get("reference_only")),
                               file_name=doc["file_name"], file_id=doc["file_id"])
