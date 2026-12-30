"""Immutable JSONL manifests and reusable per-attachment extraction artifacts."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import logging
import mimetypes
import re
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

from PIL import Image

from .settings import ALLOWED_EXTENSIONS, MAIL_EXTENSIONS, PROJECT_ROOT
from .run_store import RunOwnershipLost, file_progress


def stream_sha256(stream):
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        file_progress()
        digest.update(chunk)
    return digest.hexdigest()


OFFICE_DOCUMENTS = {
    "docx": ("word/document.xml", "wordprocessingml.document.main+xml"),
    "xlsx": ("xl/workbook.xml", "spreadsheetml.sheet.main+xml"),
    "pptx": ("ppt/presentation.xml", "presentationml.presentation.main+xml"),
}


class SavedAttachmentUnreadable(Exception):
    pass


def _validate_file_contents(source: Path, extension: str, *, defer_pdf=False) -> str:
    if extension not in ALLOWED_EXTENSIONS:
        raise SavedAttachmentUnreadable(f"지원하지 않는 첨부 확장자: {extension}")
    with source.open("rb") as stream:
        head = stream.read(1024)
    if extension in MAIL_EXTENSIONS:
        # Probe only the MIME headers. Parse the saved message once, on a cache miss.
        from .mail_evidence import has_mail_headers
        if not has_mail_headers(head):
            raise SavedAttachmentUnreadable("메일 또는 웹 보관본의 MIME 헤더를 확인할 수 없습니다. 원본 형식으로 다시 저장해 주세요.")
        return extension
    if head.startswith(b"PK\x03\x04"):
        try:
            package = ZipFile(source)
        except BadZipFile:
            if extension == "xlsx":
                return "xlsx-native"
            raise
        with package:
            entry = package.getinfo("[Content_Types].xml")
            if entry.file_size > 4 * 1024 * 1024:
                raise ValueError("Office 문서 형식 정보를 확인할 수 없습니다.")
            try:
                root = ElementTree.fromstring(package.read(entry))
            except BadZipFile:
                if extension == "xlsx":
                    return "xlsx-native"
                raise
            parts = {node.get("PartName"): node.get("ContentType") for node in root}
            names = set(package.namelist())
            matches = [kind for kind, (part, suffix) in OFFICE_DOCUMENTS.items()
                       if part in names and parts.get("/" + part) ==
                       "application/vnd.openxmlformats-officedocument." + suffix]
            if len(matches) == 1:
                return matches[0]
            raise SavedAttachmentUnreadable("저장본에서 지원되는 Word·Excel·PowerPoint 본문을 식별하지 못했습니다.")
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        with Image.open(source) as image:
            detected = {"PNG": "png", "JPEG": "jpeg"}[image.format]
            image.verify()
            return detected
    if b"%PDF-" in head:
        extension = "pdf"
    if extension == "pdf":
        if defer_pdf:
            return "pdf"
        from .pdf_render import PDFIUM_LOCK, PdfOpenError, open_pdf
        try:
            with open_pdf(source) as document, PDFIUM_LOCK:
                if not len(document):
                    raise ValueError("페이지가 없는 PDF입니다.")
        except PdfOpenError as exc:
            raise SavedAttachmentUnreadable(str(exc)) from exc
        return "pdf"
    if extension == "xlsx":
        return "xlsx-native"
    raise SavedAttachmentUnreadable(f"워커가 읽은 저장본에서 지원 문서 형식을 식별할 수 없습니다 (첨부 확장자 .{extension}).")


def inspect_saved_attachment(info, **validation):
    path = PROJECT_ROOT / info["file_path"]
    name = info["file_name"]
    stage = "저장본 형식 확인"
    try:
        file_progress("format")
        detected = _validate_file_contents(path, Path(name).suffix[1:].lower(), **validation)
        file_progress("checksum")
        stage = "저장본 체크섬 확인"
        with path.open("rb") as stream:
            digest = stream_sha256(stream)
            return digest, stream.tell(), detected
    except (ValueError, OSError, KeyError, RuntimeError, BadZipFile, ElementTree.ParseError,
            Image.DecompressionBombError) as exc:
        logging.warning("계약평가 %s 실패 (%s)", stage, path.name, exc_info=True)
        if isinstance(exc, BadZipFile):
            message = "포털 판독기가 서버 저장본의 Office 문서 구조를 열 수 없습니다. (BadZipFile)"
        elif path.suffix.lower() == ".pdf" and getattr(exc, "err_code", None) == 4:
            message = "PDF를 열려면 비밀번호가 필요합니다."
        else:
            message = f"{stage} 실패 ({type(exc).__name__}). 포털 실행 로그에서 상세 오류를 확인해 주세요."
        raise SavedAttachmentUnreadable(f"{name}: {message}") from exc


def artifact_key(evaluation_id, attachment_id, name, digest, detected, extraction_settings):
    identity = [evaluation_id, attachment_id, name, digest, "ehs-content-pages-v3", detected, extraction_settings]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def prepare_document(extractor, attachment, evaluation_id, extraction_settings, on_progress):
    path = (PROJECT_ROOT / str(attachment["file_path"])).resolve()
    if not path.is_file():
        raise FileNotFoundError("첨부 원본이 없습니다. 파일 복구 또는 교체가 필요합니다.")
    try:
        if getattr(extractor, "item_first", False):
            # Do not enter the worker's PDFium lock even for the format probe.
            digest, size, detected = inspect_saved_attachment(attachment, defer_pdf=True)
        else:
            digest, size, detected = inspect_saved_attachment(attachment)
    except SavedAttachmentUnreadable as exc:
        from .pdf_render import PdfOpenError
        if not isinstance(exc.__cause__, PdfOpenError) or not exc.__cause__.allow_native:
            raise
        with path.open("rb") as stream:
            digest, size = stream_sha256(stream), stream.tell()
        detected = "pdf-native"
    if attachment.get("file_sha256") and digest != attachment["file_sha256"]:
        raise ValueError("등록한 원본과 파일 내용이 다릅니다. 원본 복구 또는 파일 교체가 필요합니다.")
    fingerprint = artifact_key(evaluation_id, attachment["id"], attachment["file_name"],
                               digest, detected, extraction_settings)
    output = extractor.config.get("CONTRACT_EVALUATION", "render_output_folder", fallback="").strip()
    root = PROJECT_ROOT / output if output else path.parent / "extracted"
    directory = root / fingerprint
    directory.mkdir(exist_ok=True, parents=True)
    marker = directory / "complete.json"
    # Refresh only the dedicated forms whose image instructions changed.
    profile = ""
    if getattr(extractor, "item_first", False):
        from .item_plan import image_profile
        if detected == "pptx":
            profile = "whole-slides-v2-smartart"
        profile += image_profile(attachment["file_name"])[1]
    summary = None
    if marker.is_file():
        file_progress("cache")
        try:
            saved = json.loads(marker.read_text(encoding="utf-8"))
            manifest = directory / Path(saved["manifest"]).name
            # Older sampled manifests can mark fully searchable pages as incomplete.
            # Rebuild these only, keeping the per-image cache for genuine scans.
            if (not saved.get("sampled") and saved.get("profile", "") == profile
                    and manifest.is_file() and manifest.stat().st_size == saved["size"]):
                summary = saved
        except (OSError, KeyError, ValueError, TypeError):
            pass
    reused = summary is not None
    if not reused:
        file_progress("render")
        preview_dir = directory / "previews"
        preview_dir.mkdir(exist_ok=True)
        key = uuid4().hex
        manifest = directory / f"{key}.jsonl"
        counts = Counter()
        chars = 0
        warnings = []
        sampled = False
        selection = {}
        def save(stream, unit):
            nonlocal chars, sampled
            sampled |= unit["kind"] == "coverage"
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
                    attachment.get("description") or "", artifact_dir=preview_dir, source_format=detected
                ), 1):
                    file_progress("extract")
                    if unit["kind"] == "selection":
                        if not selection:
                            selection.update(grid=unit["grid"], batches=0, pages=0, skipped=0, fallback=0)
                        selection["batches"] += 1
                        selection["pages"] += unit["count"]
                        selection["skipped"] += unit["skipped"]
                        selection["fallback"] += int(unit["fallback"])
                        continue
                    save(stream, unit)
                    if index % 25 == 0:
                        on_progress(index)
            except RunOwnershipLost:
                raise
            except Exception as exc:
                if not counts:
                    raise
                save(stream, dict(unit_key="file-error", location="파일", kind="error", preview="",
                                  status="failed", text="", warning=f"파일 판독 중단 ({type(exc).__name__})"))
        if not counts:
            raise ValueError("처리할 페이지 또는 영역이 없습니다.")
        if set(counts) == {"failed"}:
            raise ValueError(" · ".join(warnings) or "모든 페이지 또는 영역 판독에 실패했습니다.")
        summary = dict(manifest=manifest.name, counts=dict(counts), chars=chars, profile=profile,
                       montage=dict(selection),
                       size=manifest.stat().st_size, warnings=warnings, sampled=sampled)
        if set(counts) == {"ok"} and not sampled:
            file_progress("manifest")
            tmp = directory / f"{key}.complete"
            tmp.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
            file_progress("manifest")
            tmp.replace(marker)
    return dict(attachment_id=int(attachment["id"]), file_id=str(attachment["id"]),
                file_name=attachment["file_name"], file_path=str(path), file_sha256=digest, file_size=size,
                mime_type=mimetypes.guess_type("file." + detected.split("-")[0])[0] or "application/octet-stream",
                extracted_text_path=str(manifest), extracted_char_count=summary["chars"],
                counts=summary["counts"], warnings=summary["warnings"], sampled=summary.get("sampled", False),
                montage={} if reused else summary.get("montage", {}), reused=reused)


def evidence_records(documents, *, include_empty_previews=False):
    for doc in documents:
        header, last, series = "", 0, None
        with Path(doc["extracted_text_path"]).open(encoding="utf-8") as stream:
            for line in stream:
                file_progress()
                unit = json.loads(line)
                page = re.match(r"(page|xl-print)-(\d+)-", unit["unit_key"])
                context = ""
                if page:
                    number = int(page[2])
                    section = (page[1], unit["location"].partition(" · 인쇄")[0] if page[1] == "xl-print" else "",
                               bool(unit.get("reference_only")))
                    if section != series or number not in (last, last + 1) or unit["status"] == "failed":
                        header = ""
                    text = unit["text"]
                    headings = ("항목", "목표", "지표", "계획", "기한", "실적", "담당", "성명", "교육일", "시간", "서명")
                    title = next((s for s in text.splitlines()[:4] if sum(t in s for t in headings) >= 2), "")
                    if title:
                        header = unit["location"] + " " + title[:140]
                    elif header and (re.search(r"\||\t|\d+\s*[%월회건]|^\s*\d+[.)]|매일|매주|매월|반기별|분기별", text)
                                     or "계속" in text):
                        context = header
                    elif number != last:
                        header = ""
                    last, series = number, section
                if unit["status"] != "failed" and (unit["text"].strip() or
                                                     (include_empty_previews and unit.get("preview"))):
                    yield dict(source=unit["unit_key"], unit_key=unit["unit_key"], kind=unit["kind"], status=unit["status"],
                               context=context,
                               location=unit["location"], text=unit["text"], preview=unit.get("preview"),
                               reference_only=bool(unit.get("reference_only")),
                               file_name=doc["file_name"], file_id=doc["file_id"],
                               file_sha256=doc.get("file_sha256"))
