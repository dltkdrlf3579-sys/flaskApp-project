"""Stream source-located EHS evidence without submitting Office files to the image API."""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from contextlib import closing, contextmanager
from contextvars import copy_context
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps

from .document_extraction import _xlsx_media_locations
from .api_capacity import MAX_PARALLELISM, llm_parallelism
from .certificates import period
from .guide import filename_ids, guide_ids
from .quick_checks import SINGLE, single_proof, eligible, training_cues
from .item_plan import is_combined, form_name, image_profile
from . import montage
from .run_store import RunOwnershipLost, check_cancelled, file_progress
from .settings import ALLOWED_EXTENSIONS, MAIL_EXTENSIONS, positive_int


SECTION = "CONTRACT_TEXT_EXTRACTOR"
EVIDENCE_VERSION = "ehs-units-9-roster-date"
_office_slots = threading.BoundedSemaphore(2)
_excel_slot = threading.Lock()

# Preserve visual verification when text alone cannot establish what was marked.
_VISUAL_FIELDS = re.compile(
    r"서명|날인|직인|결재|자필|체크박스|대상여부확인|비대상|시험지|답안|채점|"
    r"완료사진|현장사진|개선전후|조직도|signature|checkbox|[☐☑☒✔✓✗□■○●◯√]", re.I)
_DAMAGED_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd\ue000-\uf8ff]|\?{3,}|\(cid:\d+\)", re.I)


def _table_rule(obj, raw):
    """Recognize simple straight rules and cell borders, never curves or check marks."""
    count = raw.FPDFPath_CountSegments(obj.raw)
    if count not in (2, 4, 5):
        return False
    matrix = obj.get_matrix()
    points = []
    x, y = ctypes.c_float(), ctypes.c_float()
    for index in range(count):
        segment = raw.FPDFPath_GetPathSegment(obj.raw, index)
        expected = raw.FPDF_SEGMENT_LINETO if index else raw.FPDF_SEGMENT_MOVETO
        if not segment or raw.FPDFPathSegment_GetType(segment) != expected:
            return False
        if not raw.FPDFPathSegment_GetPoint(segment, x, y):
            return False
        point = matrix.on_point(x.value, y.value)
        points.append(tuple(round(v, 2) for v in point))
    if any(a != c and b != d for (a, b), (c, d) in zip(points, points[1:])):
        return False
    xs, ys = map(set, zip(*points))
    short, long = sorted((max(xs) - min(xs), max(ys) - min(ys)))
    if long < 12:
        return False
    width = ctypes.c_float()
    if not raw.FPDFPageObj_GetStrokeWidth(obj.raw, width) or width.value > 2:
        return False
    if count == 2:
        return True
    if (len(xs) != 2 or len(ys) != 2 or len(set(points[:4])) != 4 or
            not (points[-1] == points[0] or raw.FPDFPathSegment_GetClose(segment))):
        return False
    if short <= 2:
        return True  # Thin filled rectangle used as a rule by some Office exporters.
    fill, stroke = ctypes.c_int(), ctypes.c_int()
    return (long >= 36 and raw.FPDFPath_GetDrawMode(obj.raw, fill, stroke)
            and fill.value == raw.FPDF_FILLMODE_NONE and bool(stroke.value))


def _needs_image(page, native, *, certificate_page=False):
    """Called under PDFIUM_LOCK. Unknown page content always takes the visual route."""
    import pypdfium2.raw as raw

    if (_DAMAGED_TEXT.search(native) or len(re.findall(r"[가-힣A-Za-z0-9]", native)) < 4
            or _VISUAL_FIELDS.search("".join(native.split()))):
        return True
    try:
        if raw.FPDFPage_GetAnnotCount(page.raw) != 0:
            return True
        if certificate_page and period(native) and guide_ids(native) == {"EHS-01"}:
            return False
        has_text = False
        for obj in page.get_objects():
            if obj.type == raw.FPDF_PAGEOBJ_TEXT:
                if raw.FPDFTextObj_GetTextRenderMode(obj.raw) not in (
                        raw.FPDF_TEXTRENDERMODE_FILL, raw.FPDF_TEXTRENDERMODE_STROKE,
                        raw.FPDF_TEXTRENDERMODE_FILL_STROKE):
                    return True
                has_text = True
            elif obj.type != raw.FPDF_PAGEOBJ_PATH or not _table_rule(obj, raw):
                return True
        return not has_text
    except (AttributeError, RuntimeError, ValueError, OSError, ctypes.ArgumentError):
        return True


@dataclass
class ImageRequest:
    path: Path
    digest: str
    key: str
    location: str
    preview: str
    reference_only: bool = False


class ImageBudgetReached(RuntimeError):
    pass


def _unit(key, location, kind, text="", *, status="ok", warning="", preview=""):
    return dict(unit_key=key, location=location, kind=kind, text=text,
                status=status, warning=warning, preview=preview)


def _atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _analysis_text(result):
    """Accept document text, never mistake an API error or metadata for evidence."""
    if isinstance(result, str):
        return result.strip()
    if not isinstance(result, dict) or result.get("error") or result.get("success") is False:
        return ""
    if str(result.get("status", "")).lower() in {"error", "failed", "mock", "failure"}:
        return ""
    for key in ("markdown", "text", "content", "answer", "data", "result", "output"):
        text = _analysis_text(result.get(key))
        if text:
            return text
    return ""


def _quality_warning(result):
    if not isinstance(result, dict):
        return ""
    status = str(result.get("status") or "").lower()
    if result.get("truncated") or result.get("finish_reason") == "length":
        return "이미지 판독문이 중간에 잘렸습니다."
    if (status in {"partial", "unreadable", "review_required"} or
            result.get("unreadable_regions") or result.get("needs_review") is True):
        if result.get("unreadable_reason"):
            return f"AI 판독 불가 영역 · {result['unreadable_reason']}"
        return "AI가 읽을 수 없는 영역을 표시했습니다. 세부 위치는 응답에 없습니다."
    for field in ("data", "result", "output"):
        nested = _quality_warning(result.get(field))
        if nested:
            return nested
    return ""


class EvidenceReader:
    def __init__(self, extractor, temp_dir, artifact_dir):
        self.extractor = extractor
        self.config = extractor.config
        self.temp_dir = temp_dir
        self.output = Path(artifact_dir) if artifact_dir else temp_dir
        self.output.mkdir(parents=True, exist_ok=True)
        self.persistent = artifact_dir is not None
        self.chunk_size = positive_int(self.config, SECTION, "unit_chars", 6000)
        self.image_side = positive_int(self.config, SECTION, "image_tile_side", 2400)
        self.calls = 0
        self.max_run_calls = max(0, self.config.getint(SECTION, "max_api_calls_per_run", fallback=0))
        self.parallelism = min(MAX_PARALLELISM, positive_int(
            self.config, SECTION, "image_parallelism", max(4, llm_parallelism(self.config))))
        self.digest_locks = {}
        self.digest_guard = threading.Lock()
        self.source_name = ""
        self.item_first = getattr(extractor, "item_first", False)
        self.target = None
        self.montage_batches = self.montage_skipped = self.montage_fallbacks = 0
        client = extractor.analysis_client
        identity = [EVIDENCE_VERSION, client.mode, getattr(client, "url", ""), getattr(client, "model", ""),
                    getattr(client, "temperature", None)]
        self.cache_tag = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]

    @contextmanager
    def _pool(self, pending):
        shared = getattr(self.extractor, "image_pool", None)
        if shared is None:
            with ThreadPoolExecutor(max_workers=self.parallelism) as pool:
                yield pool
            return
        try:
            yield shared
        finally:
            # A closed generator must not leave threads reading its temporary files.
            remaining = [unit for unit in pending if isinstance(unit, Future)]
            for future in remaining:
                future.cancel()
            if remaining:
                wait(remaining)

    def read(self, path, name, source_format=None):
        spec = None
        kind = source_format or Path(name).suffix.lower().lstrip(".")
        # A message body and its seal must stay together, even for single-proof items.
        read_all = kind == "pptx" or kind in MAIL_EXTENSIONS
        if self.item_first:
            self.target, suffix = image_profile(name)
            self.cache_tag += suffix
        if self.item_first and not read_all and not is_combined(name) and not form_name(name):
            routes = filename_ids(name)
            if callable(getattr(self.extractor.analysis_client, "select_pages", None)):
                spec = montage.plan(self.config, routes)
            if not spec and len(routes) == 1 and routes <= SINGLE:
                self.target = next(iter(routes))
                yield from self._until_proven(path, name, source_format)
                return
        maximum = self.parallelism
        timing = getattr(self.extractor, "request_times", None)
        cues = set()
        # Keep at most a pool-sized window of prepared work and preserve source order.
        # A failed document iterator can still have valid earlier units in the window.
        pending = deque()
        error = None
        in_flight = 0
        with self._pool(pending) as pool, closing(montage.screen(
                self, self._source_units(path, name, source_format), pool, spec)) as units:
            try:
                for unit in units:
                    check_cancelled()
                    if isinstance(unit, ImageRequest):
                        pending.append(pool.submit(copy_context().run, self._decode_image, unit))
                        in_flight += 1
                    else:
                        pending.append(unit)
                    # Native text interleaved with PDF images consumes no API slots.
                    window = timing.image_window(maximum) if timing else maximum
                    while pending and (in_flight >= window or len(pending) >= 2*window
                                       or not isinstance(pending[0], Future)):
                        first = pending.popleft()
                        in_flight -= int(isinstance(first, Future))
                        for row in self._completed(first):
                            yield row
                            if (self.target == "EHS-13" and not row.get("reference_only")
                                    and row["status"] == "ok" and eligible(row["text"], name, row["location"])):
                                cues.update(training_cues(row["text"]))
                        if not read_all and cues == {"attendance", "exam", "materials"}:
                            # Include any in-flight replies, particularly adverse findings.
                            while pending:
                                yield from self._completed(pending.popleft())
                            yield _unit("stop", "신규 교육 핵심 근거 확인", "coverage")
                            return
            except RunOwnershipLost:
                raise
            except Exception as exc:
                error = exc
            while pending:
                yield from self._completed(pending.popleft())
        if self.montage_batches:
            logging.info("계약평가 모아보기 grid=%sx%s batches=%d skipped=%d fallback=%d",
                         *spec[0], self.montage_batches, self.montage_skipped, self.montage_fallbacks)
        if error is not None:
            raise error

    @staticmethod
    def _completed(unit):
        if isinstance(unit, Future):
            yield from unit.result()
        else:
            yield unit

    def _until_proven(self, path, name, source_format):
        # Do not queue the next 79 images before looking at page one.
        # This generator owns the source and releases its PDF/Office handles on return.
        day = getattr(self.extractor, "assessment_date", None)
        with closing(self._source_units(path, name, source_format)) as units:
            for unit in units:
                check_cancelled()
                rows = self._decode_image(unit) if isinstance(unit, ImageRequest) else [unit]
                for row in rows:
                    yield row
                if any(not r.get("reference_only") and r["status"] == "ok" and
                       single_proof(self.target, r["text"], name, day) for r in rows):
                    # Never publish a shortened manifest as a complete extraction.
                    yield _unit("stop", "핵심 근거 확인", "coverage")
                    return

    def _source_units(self, path, name, source_format):
        self.source_name = name
        ext = "." + source_format if source_format else Path(name).suffix.lower()
        if ext == ".xlsx-native":
            yield from self._excel_pages(path, {}, native=True)
            return
        if ext == ".pdf-native":
            from .windows_render import pdf_to_pngs
            pages = pdf_to_pngs(path, self.temp_dir, self.config)
            for i, page in enumerate(pages, 1):
                yield from self._image(page, f"page-{i}-visual", f"{i}쪽")
            return
        if ext.lstrip(".") not in ALLOWED_EXTENSIONS:
            raise ValueError(f"계약평가에서 지원하지 않는 파일 형식입니다: {ext}")
        if ext == ".pdf":
            from .pdf_render import PdfOpenError
            try:
                yield from self._pdf(path)
            except PdfOpenError as exc:
                if not exc.allow_native:
                    raise
                yield from self._source_units(path, name, "pdf-native")
        elif ext[1:] in MAIL_EXTENSIONS:
            yield from self._mail(path, ext[1:])
        elif ext in {".docx", ".pptx", ".xlsx"}:
            with zipfile.ZipFile(path) as archive:
                expanded = sum(entry.file_size for entry in archive.infolist())
                limit = positive_int(self.config, SECTION, "office_expanded_mib", 1024)
                if expanded > limit * 1024 * 1024:
                    raise ValueError(f"압축 해제한 Office 문서 크기가 {limit} MiB를 초과합니다.")
            if ext == ".xlsx":
                sections = {}
                direct = False
                try:
                    for unit in self._excel(path, sections):
                        if isinstance(unit, ImageRequest) or unit.get("text"):
                            direct = True
                        yield unit
                except (ValueError, OSError, KeyError, zipfile.BadZipFile) as exc:
                    direct = False
                    yield _unit("xl-cells", "통합문서", "cells", status="partial",
                                warning=f"셀·그림 직접 추출 실패 ({type(exc).__name__})")
                if not direct and self.persistent and self.extractor.analysis_client.mode != "mock":
                    yield from self._excel_pages(path, sections)
            else:
                yield from self._office(path, ext)
        else:
            yield from self._image(path, "image", "원본 이미지")

    def _mail(self, path, extension):
        from .mail_evidence import read_mail

        header, body, images = read_mail(path, extension)
        location = "메일 본문" if extension == "eml" else "웹 보관본 본문"
        text = (header + "\n" + body).strip()
        if not body:
            from itertools import chain
            first = next(images, None)
            if not first:
                raise ValueError("메일에 읽을 수 있는 본문이나 삽입 이미지가 없습니다. 결재 내용을 확인할 수 있는 파일을 올려 주세요.")
            images = chain((first,), images)
        if self.item_first and not self.target:
            # Anonymous downloads may identify the worksheet only in the subject.
            self.target, suffix = image_profile(text[:240])
            self.cache_tag += suffix
        yield from self._text("mail-body", location, "text", text)
        seen = set()
        for i, data in enumerate(images, 1):
            check_cancelled()
            key, where = f"mail-image-{i}", f"{location} · 삽입 이미지 {i}"
            if not data:
                yield _unit(key, where, "image", status="failed", warning="메일에 포함된 이미지 데이터를 찾지 못했습니다.")
                continue
            digest = hashlib.sha256(data).digest()
            if digest in seen:
                continue
            seen.add(digest)
            yield from self._image(BytesIO(data), key, where, embedded=True)

    def _text(self, key, location, kind, value, *, preview="", warning=""):
        text = str(value or "").strip()
        for start in range(0, len(text), self.chunk_size):
            yield _unit(f"{key}-{start}", location, kind, text[start:start + self.chunk_size],
                        status="partial" if warning else "ok", warning=warning, preview=preview)

    def _image(self, path, key, location, *, whole=False, embedded=False):
        try:
            formats = ("PNG", "JPEG", "GIF", "BMP", "TIFF", "WEBP") if embedded else None
            with Image.open(path, formats=formats) as source:
                if embedded and max(source.size) <= 2:
                    return
                if source.width * source.height > 75_000_000:
                    raise ValueError("이미지 픽셀 수가 판독 한도를 초과합니다.")
                picture = ImageOps.exif_transpose(source)
                side = max(128, self.image_side)
                if whole or self.target in {"EHS-18", "EHS-19", "EHS-23"}:
                    picture.thumbnail((side, side), Image.Resampling.LANCZOS)
                # Adjacent pieces overlap to preserve characters on tile boundaries.
                step = side - min(64, side // 8)
                nx = max(1, math.ceil((picture.width - side) / step) + 1)
                ny = max(1, math.ceil((picture.height - side) / step) + 1)
                for y in range(ny):
                    for x in range(nx):
                        if nx == ny == 1:
                            yield from self._read_image(picture, key, location)
                        else:
                            box = (x*step, y*step, min(x*step+side, picture.width), min(y*step+side, picture.height))
                            with picture.crop(box) as crop:
                                yield from self._read_image(crop, f"{key}-{x}-{y}", f"{location} · 영역 {box}")
                picture.close()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            yield _unit(key, location, "image", status="failed", warning=f"이미지 판독 실패: {exc}")

    def _read_image(self, picture, key, location):
        with tempfile.NamedTemporaryFile(dir=self.temp_dir, suffix=".png", delete=False) as handle:
            path = Path(handle.name)
        try:
            if picture.mode not in {"RGB", "RGBA", "L", "1", "P"}:
                picture = picture.convert("RGB")
            picture.save(path, format="PNG")
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            preview = f"{digest}.png"
            if self.persistent and not (self.output / preview).exists():
                _atomic_write(self.output / preview, raw)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        yield ImageRequest(path, digest, key, location, preview if self.persistent else "")

    def _reserve_attempt(self):
        with self.extractor.budget_lock:
            self._check_budget()
            if self.max_run_calls:
                reserve = getattr(self.extractor, "reserve_run_call", None)
                available = (reserve(self.max_run_calls) if reserve else
                             self.extractor.run_image_calls < self.max_run_calls)
                if not available:
                    self.extractor.run_budget_exhausted = True
                    raise ImageBudgetReached("회차 이미지 호출 예산을 소진해 미판독 상태입니다.")
            self.calls += 1
            if self.persistent:
                # A targeted follow-up on the same saved preview shares this file's budget.
                if not hasattr(self.extractor, "preview_calls"):
                    self.extractor.preview_calls = {}
                self.extractor.preview_calls[self.output] = self.calls
            self.extractor.run_image_calls += 1

    @classmethod
    def recheck_declaration(cls, extractor, path, location, *, roles=False):
        reader = cls(extractor, path.parent, path.parent)
        reader.calls = getattr(extractor, "preview_calls", {}).get(path.parent, 0)
        reader._check_budget()
        return extractor.analysis_client.analyze(path, path.name, "image/png", {
            "source": "role_recheck" if roles else "declaration_recheck", "location": location,
            "_before_attempt": reader._reserve_attempt,
        })

    def _check_budget(self):
        if self.calls >= self.extractor.max_api_calls:
            raise ImageBudgetReached("파일별 이미지 호출 한도에 도달해 미판독 상태입니다.")
        if self.extractor.run_budget_exhausted or (
            self.max_run_calls and self.extractor.run_image_calls >= self.max_run_calls
        ):
            raise ImageBudgetReached("회차 이미지 호출 예산을 소진해 미판독 상태입니다.")

    def _decode_image(self, request):
        # Only identical images must serialize for cache reuse.
        with self.digest_guard:
            lock = self.digest_locks.setdefault(request.digest, threading.Lock())
        try:
            with lock:
                check_cancelled()
                units = list(self._image_result(request))
                if request.reference_only:
                    for unit in units:
                        unit["reference_only"] = True
                return units
        finally:
            request.path.unlink(missing_ok=True)

    def image_cache(self, request):
        return self.output / f".ocr-{self.cache_tag}-{request.digest}.txt"

    def _read_oriented(self, request, context):
        client = self.extractor.analysis_client
        name = f"{request.key}.png"
        original = client.analyze(request.path, name, "image/png", context)
        if not self.item_first or client.mode == "mock":
            return original
        text, warning = _analysis_text(original), _quality_warning(original)
        roster = self.target == "EHS-18"
        if roster:
            from .general_exam import _status_list, TOTAL, DONE, _normal
            def readable(value):
                return bool(_status_list(value) or (TOTAL.search(_normal(value)) and DONE.search(_normal(value))))
            if readable(text):
                return original
        # Try other orientations only on an unreadable scan or a roster with
        # no usable status column. A transport error must not multiply calls.
        sideways = re.search(r"회전|가로로 누|옆으로|상하반전|뒤집|기울어|rotat|sideways", warning, re.I)
        empty = not text and bool(warning)
        if not (sideways or empty or (roster and (warning or re.search("일반검진|대상자명단", "".join(text.split()))))):
            return original
        if isinstance(original, dict) and (original.get("error") or original.get("success") is False):
            return original
        for angle in (90, 270, 180):
            check_cancelled()
            try:
                self._check_budget()
                with tempfile.TemporaryDirectory(dir=self.temp_dir) as folder:
                    path = Path(folder) / "upright.png"
                    with Image.open(request.path) as src, src.rotate(angle, expand=True) as rotated:
                        rotated.save(path, format="PNG")
                    if client.mode != "internal":
                        self._reserve_attempt()
                    answer = client.analyze(path, name, "image/png", dict(context, _rotation_retry=True))
            except RunOwnershipLost:
                raise
            except Exception as exc:
                logging.warning("계약평가 회전 재판독 중단 (%s)", type(exc).__name__)
                break
            value = _analysis_text(answer)
            if value and not _quality_warning(answer) and (not roster or readable(value)):
                return answer
        return original

    def _image_result(self, request):
        cache = self.image_cache(request)
        failure = ""
        text = ""
        if cache.is_file():
            text = cache.read_text(encoding="utf-8")
        if not text:
            try:
                context = {"source": "document_image", "file_name": self.source_name,
                           "location": request.location, "target": self.target}
                if getattr(self.extractor.analysis_client, "mode", "") == "internal":
                    with self.extractor.budget_lock:
                        self._check_budget()
                    context["_before_attempt"] = self._reserve_attempt
                else:
                    self._reserve_attempt()
                result = self._read_oriented(request, context)
                text = _analysis_text(result)
                failure = _quality_warning(result)
                if getattr(self.extractor.analysis_client, "mode", "") == "mock":
                    text = ""
                    failure = "모의 판독입니다. 실제 이미지 내용은 사내 API 확인이 필요합니다."
                elif not text and not failure:
                    failure = "이미지 판독 응답에 유효한 원문이 없습니다."
            except ImageBudgetReached as exc:
                failure = str(exc)
            except RunOwnershipLost:
                raise
            except Exception as exc:
                failure = f"이미지 API 판독 실패 ({type(exc).__name__})"
            if text and not failure:
                check_cancelled()
                _atomic_write(cache, text.encode("utf-8"))
        if text:
            yield from self._text(request.key, request.location, "image", text, preview=request.preview,
                                  warning=failure)
        else:
            yield _unit(request.key, request.location, "image", status="partial", warning=failure,
                    preview=request.preview)

    def _pdf(self, path, *, slides=False, slide_numbers=None, sheet_sections=None, slide_text=None):
        from .pdf_process import PdfProcessFailed, isolated_pages, local_pages
        options = dict(slides=slides, order=len(slide_numbers) if slide_numbers is not None else None,
                       sheets=list(sheet_sections) if sheet_sections is not None else None,
                       item_first=self.item_first, target=self.target, persistent=self.persistent,
                       assessment_date=str(getattr(self.extractor, "assessment_date", "")))
        pages = (isolated_pages(path, options, self.config, self.temp_dir)
                 if self.item_first else local_pages(path, options))
        with pages as (total, sheet_starts, render):
            sheet = None
            if total == 0:
                raise ValueError("PDF에 판독할 페이지가 없습니다.")
            if slides and slide_numbers is not None and len(slide_numbers) != total:
                yield _unit("slide-map", "슬라이드", "render", status="partial",
                            warning="렌더링된 쪽수와 원본 슬라이드 수가 달라 쪽 위치를 대조해야 합니다.")
                slides = False
            for index in range(total):
                file_progress("pdf")
                number = slide_numbers[index] if slides and slide_numbers else index + 1
                key = f"page-{number}"
                location = f"슬라이드 {number}" if slides else f"{number}쪽"
                if sheet_sections is not None:
                    sheet = sheet_starts.get(index, sheet)
                    location = f"{sheet or '통합문서'} · 인쇄 {number}쪽"
                    key = f"xl-print-{number}"
                try:
                    native, general_column, visual, image = render(index)
                    if slides and slide_text:
                        # Some converters flatten SmartArt into paths or a bitmap.
                        original = slide_text(index)
                        if original and "".join(original.split()) not in "".join(native.split()):
                            if not native or "".join(native.split()) in "".join(original.split()):
                                native = original
                            else:
                                yield from self._text(f"slide-{number}-body", location, "text", original)
                    preview = ""
                    if image:
                        with closing(image):
                            if self.persistent:
                                preview = f"{key}.png"
                                raster = self.output / preview
                                with BytesIO() as buffer:
                                    image.save(buffer, format="PNG")
                                    _atomic_write(raster, buffer.getvalue())
                            else:
                                raster = self.temp_dir / f"{key}.png"
                                image.save(raster, format="PNG")
                    reference = False
                    if sheet_sections is not None:
                        names = [sheet] if sheet else sheet_sections
                        reference = (any("(참조)" in n or any(role for _, role in sheet_sections.get(n, []))
                                         for n in names) or "작성예시" in native.replace(" ", "")
                                     or "참고예시" in native.replace(" ", ""))
                    for unit in self._text(f"{key}-body", location, "text", native, preview=preview):
                        unit["reference_only"] = reference
                        yield unit
                    if general_column:
                        unit = _unit(f"{key}-general-column-0", location, "text", general_column)
                        unit["reference_only"] = reference
                        yield unit
                    if visual:
                        for unit in self._image(raster, f"{key}-visual", location, whole=slide_numbers is not None):
                            if isinstance(unit, ImageRequest):
                                unit.reference_only = reference
                            yield unit
                    if image and not self.persistent:
                        raster.unlink(missing_ok=True)
                except (RunOwnershipLost, PdfProcessFailed):
                    raise
                except Exception as exc:
                    yield _unit(f"{key}-failure", location, "render", status="failed",
                                warning=f"페이지 처리 실패 ({type(exc).__name__})")

    def _office(self, path, ext):
        from .office_evidence import office_to_pdf, slide_order, render_slides, part_evidence, declaration_table

        with zipfile.ZipFile(path) as archive:
            slide_paths = slide_order(archive) if ext == ".pptx" else []
            order = list(range(1, len(slide_paths) + 1))
            def slide_text(index):
                try:
                    return "\n".join(v for kind, v in part_evidence(archive, slide_paths[index], True)
                                     if kind == "text")
                except (KeyError, ValueError, OSError, SyntaxError, zipfile.BadZipFile):
                    return ""  # Still submit the complete rendered slide.

            slide_error = ""
            if self.item_first and ext == ".pptx":
                try:
                    with _office_slots:
                        images = render_slides(path, self.temp_dir, self.config, len(slide_paths))
                except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError, Image.DecompressionBombError) as exc:
                    slide_error = (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__) + " · "
                    logging.info("계약평가 PPTX %sLibreOffice 변환 시도", slide_error)
                else:
                    for index, raster in enumerate(images, 1):
                        check_cancelled()
                        location = f"슬라이드 {index}"
                        text = slide_text(index - 1)
                        for unit in self._image(raster, f"slide-{index}-visual", location, whole=True):
                            yield from self._text(f"slide-{index}-body", location, "text", text,
                                                  preview=getattr(unit, "preview", ""))
                            yield unit
                    return
            elif self.item_first and self._plain_part(archive, "word/document.xml"):
                yield from self._office_part(archive, "word/document.xml", "word", "본문(쪽 미확정)", True)
                return
            elif self.item_first:
                for index, table in declaration_table(archive):
                    yield from self._text(f"word-table-{index}", f"검토표 {index}", "text", table)
            try:
                with _office_slots:
                    converted = office_to_pdf(path, self.temp_dir, self.config, ext)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                converted = None
                yield _unit("office-layout", "문서 전체", "render", status="partial",
                            warning=f"페이지 변환 실패. 원본 텍스트·그림만 확인합니다. {slide_error}{exc}")
            if converted:
                yield from self._pdf(converted, slides=ext == ".pptx", slide_numbers=order,
                                     slide_text=slide_text if self.item_first and slide_paths else None)
            if ext == ".pptx" and not (self.item_first and converted):
                for index, part in enumerate(slide_paths, 1):
                    yield from self._office_part(archive, part, f"slide-{index}", f"슬라이드 {index}",
                                                 include_text=not converted)
            elif not converted:
                yield from self._office_part(archive, "word/document.xml", "word", "본문(쪽 미확정)", True)

    @staticmethod
    def _plain_part(archive, part):
        from xml.etree import ElementTree
        root = ElementTree.fromstring(archive.read(part))
        tags = {el.tag.rsplit("}", 1)[-1] for el in root.iter()}
        if tags.intersection({"blip", "sdt", "tbl", "pict", "drawing", "sym", "graphicFrame",
                              "headerReference", "footerReference", "object", "oleObj", "fldSimple"}):
            return False
        text = "".join(el.text or "" for el in root.iter() if el.tag.endswith("}t"))
        return bool(text.strip()) and not _VISUAL_FIELDS.search("".join(text.split()))

    def _office_part(self, archive, part, key, location, include_text):
        from .office_evidence import part_evidence

        if self.item_first and key.startswith("slide-") and include_text:
            text = "\n".join(v for kind, v in part_evidence(archive, part, True) if kind == "text")
            yield from self._text(f"{key}-body", location, "text", text)
            include_text = False
        for index, (kind, value) in enumerate(part_evidence(archive, part, include_text), 1):
            unit_key = f"{key}-{kind}-{index}"
            if kind == "text":
                yield from self._text(unit_key, f"{location} · 문단 {index}", kind, value)
            elif kind == "image":
                yield from self._media(archive, value, unit_key, f"{location} · 그림 {index}")
            else:
                yield _unit(unit_key, location, kind, status="partial", warning=value)

    def _media(self, archive, name, key, location):
        local = self.temp_dir / f"{key}.image"
        try:
            with archive.open(name) as stream, local.open("wb") as target:
                shutil.copyfileobj(stream, target)
            yield from self._image(local, key, location)
        except (KeyError, OSError, ValueError) as exc:
            yield _unit(key, location, "image", status="failed", warning=f"삽입 이미지 확인 실패 ({type(exc).__name__})")
        finally:
            local.unlink(missing_ok=True)

    def _excel_pages(self, path, sections, *, native=False):
        from .office_evidence import office_to_pdf
        from .windows_render import excel_to_pdf

        if native:
            with _excel_slot:
                file_progress("excel")
                converted = excel_to_pdf(path, self.temp_dir, self.config)
        else:
            try:
                with _office_slots:
                    converted = office_to_pdf(path, self.temp_dir, self.config, ".xlsx")
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as first:
                try:
                    with _excel_slot:
                        file_progress("excel")
                        converted = excel_to_pdf(path, self.temp_dir, self.config)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as second:
                    yield _unit("xl-print", "통합문서", "render", status="partial",
                                warning=f"시트 전체 이미지 생성 실패. {second} / {first} · 직접 추출한 셀과 그림은 유지합니다.")
                    return
        yield from self._pdf(converted, sheet_sections=sections)

    def _excel(self, path, sections):
        from openpyxl import load_workbook
        from openpyxl.utils.cell import coordinate_to_tuple
        from .office_evidence import workbook_rows

        with path.open("rb") as f, path.open("rb") as cf, (
            closing(load_workbook(f, read_only=True, data_only=False, keep_links=False))
        ) as book, closing(load_workbook(cf, read_only=True, data_only=True, keep_links=False)) as cached:
            for i, sheet in enumerate(book, 1):
                section_list = []
                sections[sheet.title] = section_list
                for key, location, value, warning in workbook_rows(sheet, cached[sheet.title],
                                                                   self.extractor, section_list):
                    if value:
                        for unit in self._text(f"s{i}-{key}", location, "cells", value, warning=warning):
                            unit["reference_only"] = "(참조)" in sheet.title or bool(section_list and section_list[-1][1])
                            yield unit
                    else:
                        yield _unit(f"s{i}-{key}", location, "cells", status="partial" if warning else "ok",
                                    warning=warning)
        with zipfile.ZipFile(path) as archive:
            unresolved = []
            locations = _xlsx_media_locations(archive, unresolved)
            for index, (loc, warning) in enumerate(unresolved):
                yield _unit(f"xl-drawing-{index}", loc, "image", status="partial", warning=warning)
            for i, name in enumerate(sorted(n for n in archive.namelist() if n.startswith("xl/media/")), 1):
                refs = locations.get(name)
                if not refs:
                    yield _unit(f"xl-image-{i}-location", "시트 위치 미확정", "image", status="partial",
                                warning=f"{Path(name).name}의 원본 위치를 확인할 수 없습니다.")
                    continue
                for j, ref in enumerate(refs, 1):
                    anchor = ref.get("anchor_cell", "")
                    location = f"{ref['sheet']}!{anchor}" if anchor else ref["sheet"]
                    section_only = False
                    if anchor:
                        row, _ = coordinate_to_tuple(anchor)
                        section_only = next((role for first, role in reversed(sections.get(ref["sheet"], []))
                                             if first <= row), False)
                    for unit in self._media(archive, name, f"xl-image-{i}-{j}", location):
                        reference = "(참조)" in ref["sheet"] or section_only
                        if isinstance(unit, ImageRequest):
                            unit.reference_only = reference
                        else:
                            unit["reference_only"] = reference
                        yield unit
