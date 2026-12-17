"""Stream source-located EHS evidence without submitting Office files to the image API."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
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

from PIL import Image, ImageOps

from .document_extraction import _xlsx_media_locations
from .api_capacity import llm_parallelism
from .cross_checks import certificate_holder, organization
from .run_store import RunOwnershipLost
from .settings import ALLOWED_EXTENSIONS, positive_int


SECTION = "CONTRACT_TEXT_EXTRACTOR"
EVIDENCE_VERSION = "ehs-units-7-full-records"
_office_slots = threading.BoundedSemaphore(2)
_excel_slot = threading.Lock()

# Search the local text layer before spending image calls on long submissions.
_KEY_TERMS = (
    "iso45001", "kosha-ms", "koshams", "인증기간", "유효기간", "경영방침", "안전보건방침",
    "이행계획", "경영책임자", "조직도", "선임", "지정서", "수료", "교육이수", "관리감독자",
    "위험성평가", "고위험", "감소대책", "개선완료", "현장점검", "점검일지", "점검결과",
    "신규채용", "신규입사", "정기교육", "특별교육", "특별안전", "시험지", "채점", "교육일지",
    "재하도", "재위탁", "협의체", "합동점검", "건강검진", "건강진단", "비상대응", "비상연락",
    "산업재해율", "대상여부확인", "검토결과", "비대상", "해당없음", "하도사", "협력사선정",
    "안전관리자", "보건관리자", "안전보건관리책임자", "특별안전보건교육", "안전보건교육",
    "대피훈련", "비상훈련", "완료사진", "개선후", "교육평가", "성과분석", "만료일",
    "서명", "결재", "의무이행", "성과지표", "경영자검토", "tbm", "위탁선임", "이수증",
    "재하도급", "역량평가", "회의록", "수검률", "배치전", "비상시", "재해율", "사망재해",
)


def _sample_pages(total):
    # Include covers, closing records and evenly spaced pages of image-only scans.
    return {0, 1, 2, total - 2, total - 1} | {round((total - 1) * i / 8) for i in range(1, 8)}


@dataclass
class ImageRequest:
    path: Path
    digest: str
    key: str
    location: str
    preview: str
    reference_only: bool = False
    native_holder: str = ""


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
        self.parallelism = min(80, positive_int(self.config, SECTION, "image_parallelism",
                                                max(4, llm_parallelism(self.config))))
        self.digest_locks = {}
        self.digest_guard = threading.Lock()
        self.source_name = ""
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
        # Keep at most a pool-sized window of prepared work and preserve source order.
        # A failed document iterator can still have valid earlier units in the window.
        pending = deque()
        error = None
        in_flight = 0
        with self._pool(pending) as pool:
            try:
                for unit in self._source_units(path, name, source_format):
                    if isinstance(unit, ImageRequest):
                        pending.append(pool.submit(copy_context().run, self._decode_image, unit))
                        in_flight += 1
                    else:
                        pending.append(unit)
                    # Native text interleaved with PDF images consumes no API slots.
                    while pending and (in_flight >= self.parallelism or len(pending) >= 2*self.parallelism
                                       or not isinstance(pending[0], Future)):
                        first = pending.popleft()
                        in_flight -= int(isinstance(first, Future))
                        yield from self._completed(first)
            except RunOwnershipLost:
                raise
            except Exception as exc:
                error = exc
            while pending:
                yield from self._completed(pending.popleft())
        if error is not None:
            raise error

    @staticmethod
    def _completed(unit):
        if isinstance(unit, Future):
            yield from unit.result()
        else:
            yield unit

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
            yield from self._pdf(path, read_page_images=self.persistent)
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

    def _text(self, key, location, kind, value, *, preview="", warning=""):
        text = str(value or "").strip()
        for start in range(0, len(text), self.chunk_size):
            yield _unit(f"{key}-{start}", location, kind, text[start:start + self.chunk_size],
                        status="partial" if warning else "ok", warning=warning, preview=preview)

    def _image(self, path, key, location):
        try:
            with Image.open(path) as source:
                if source.width * source.height > 75_000_000:
                    raise ValueError("이미지 픽셀 수가 판독 한도를 초과합니다.")
                picture = ImageOps.exif_transpose(source)
                side = max(128, self.image_side)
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
            self.extractor.run_image_calls += 1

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
                units = list(self._image_result(request))
                if request.reference_only:
                    for unit in units:
                        unit["reference_only"] = True
                return units
        finally:
            request.path.unlink(missing_ok=True)

    def _recheck_holder(self, request, text, context):
        first = certificate_holder(text)
        company = organization(getattr(self.extractor, "company_name", ""))
        if (request.reference_only or not first or not company or organization(first[1]) == company
                or self.extractor.analysis_client.mode != "internal"):
            return text
        # Never prime the reader with the application name or the first OCR guess.
        try:
            reply = self.extractor.analysis_client.analyze(
                request.path, f"{request.key}.png", "image/png", dict(context, certificate_recheck=True))
            second = certificate_holder(_analysis_text(reply))
            if self.persistent and second:
                _atomic_write(self.output / f".holder-{request.digest}.txt",
                              (text + "\n\n" + _analysis_text(reply)).encode("utf-8"))
            if (second and not _quality_warning(reply) and request.native_holder
                    and organization(second[1]) == organization(request.native_holder) == company):
                return text[:first.start(1)] + second[1] + text[first.end(1):]
        except RunOwnershipLost:
            raise
        except Exception:
            # Original read and mismatch are still available for human review.
            return text
        return text

    def _image_result(self, request):
        cache = self.output / f".ocr-{self.cache_tag}-{request.digest}.txt"
        failure = ""
        text = ""
        if cache.is_file():
            text = cache.read_text(encoding="utf-8")
        if not text:
            try:
                context = {"source": "document_image", "file_name": self.source_name,
                           "location": request.location}
                if getattr(self.extractor.analysis_client, "mode", "") == "internal":
                    with self.extractor.budget_lock:
                        self._check_budget()
                    context["_before_attempt"] = self._reserve_attempt
                else:
                    self._reserve_attempt()
                result = self.extractor.analysis_client.analyze(
                    request.path, f"{request.key}.png", "image/png", context,
                )
                text = _analysis_text(result)
                failure = _quality_warning(result)
                if text:
                    text = self._recheck_holder(request, text, context)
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
                _atomic_write(cache, text.encode("utf-8"))
        if text:
            yield from self._text(request.key, request.location, "image", text, preview=request.preview,
                                  warning=failure)
        else:
            yield _unit(request.key, request.location, "image", status="partial", warning=failure,
                    preview=request.preview)

    def _pdf(self, path, *, slides=False, slide_numbers=None, read_page_images=False, sheet_sections=None):
        import pypdfium2 as pdfium
        from .pdf_render import PDFIUM_LOCK, open_pdf, render_page_image

        with open_pdf(path) as document:
            with PDFIUM_LOCK:
                document.init_forms()
                total = len(document)
                sheet_starts = {}
                if sheet_sections is not None:
                    for mark in document.get_toc():
                        dest = mark.get_dest()
                        if dest and (not sheet_sections or mark.get_title() in sheet_sections):
                            sheet_starts[dest.get_index()] = mark.get_title()
            sheet = None
            if total == 0:
                raise ValueError("PDF에 판독할 페이지가 없습니다.")
            if slides and slide_numbers is not None and len(slide_numbers) != total:
                yield _unit("slide-map", "슬라이드", "render", status="partial",
                            warning="렌더링된 쪽수와 원본 슬라이드 수가 달라 쪽 위치를 대조해야 합니다.")
                slides = False
            sample = _sample_pages(total) if self.persistent and total > 20 else None
            name = "".join(self.source_name.split())
            roster = ("교육", "입사", "채용", "이수", "수료", "출석", "점검일지", "명단")
            if any(word in name for word in roster):
                sample = None
            hits = {}
            skipped = 0
            for index in range(total):
                number = slide_numbers[index] if slides and slide_numbers else index + 1
                key = f"page-{number}"
                location = f"슬라이드 {number}" if slides else f"{number}쪽"
                if sheet_sections is not None:
                    sheet = sheet_starts.get(index, sheet)
                    location = f"{sheet or '통합문서'} · 인쇄 {number}쪽"
                    key = f"xl-print-{number}"
                try:
                    with PDFIUM_LOCK, closing(document[index]) as page:
                        try:
                            with closing(page.get_textpage()) as textpage:
                                native = textpage.get_text_bounded().strip()
                        except pdfium.PdfiumError:
                            native = ""
                        skip_image = False
                        if sample is not None:
                            normalized = "".join(native.lower().split())
                            terms = [term for term in _KEY_TERMS if term in normalized]
                            # Never skip scans, embedded pictures or repeated attendance records.
                            if any(word in normalized for word in roster):
                                sample = None
                            elif (native and index not in sample and not any(hits.get(term, 0) < 2 for term in terms)
                                  and not pdfium.raw.FPDFPage_GetAnnotCount(page.raw)
                                  and all(obj.type == pdfium.raw.FPDF_PAGEOBJ_TEXT for obj in page.get_objects())):
                                skipped += 1
                                skip_image = True
                            for term in terms:
                                hits[term] = hits.get(term, 0) + 1
                        visual = (not skip_image and read_page_images) or not native or any(obj.type != pdfium.raw.FPDF_PAGEOBJ_TEXT for obj in page.get_objects())
                        visual = visual or pdfium.raw.FPDFPage_GetAnnotCount(page.raw) > 0
                        image = None
                        if visual or (self.persistent and not skip_image):
                            image = render_page_image(page)
                    preview = ""
                    if image:
                        raster = self.temp_dir / f"{key}.png"
                        image.save(raster, format="PNG")
                        image.close()
                        if self.persistent:
                            preview = f"{key}.png"
                            _atomic_write(self.output / preview, raster.read_bytes())
                    reference = False
                    if sheet_sections is not None:
                        names = [sheet] if sheet else sheet_sections
                        reference = (any("(참조)" in n or any(role for _, role in sheet_sections.get(n, []))
                                         for n in names) or "작성예시" in native.replace(" ", "")
                                     or "참고예시" in native.replace(" ", ""))
                    for unit in self._text(f"{key}-body", location, "text", native, preview=preview):
                        unit["reference_only"] = reference
                        yield unit
                    if visual:
                        for unit in self._image(self.output / preview if preview else raster, f"{key}-visual", location):
                            if isinstance(unit, ImageRequest):
                                unit.reference_only = reference
                                holder = certificate_holder(native)
                                unit.native_holder = holder[1] if holder else ""
                            yield unit
                    if image:
                        raster.unlink(missing_ok=True)
                except Exception as exc:
                    yield _unit(f"{key}-failure", location, "render", status="failed",
                                warning=f"페이지 처리 실패 ({type(exc).__name__})")
            if skipped:
                yield _unit("page-selection", "문서 전체", "coverage",
                            warning=f"핵심 문구·표본 판독 {total - skipped}/{total}쪽 · 나머지 쪽은 AI 판독 생략")

    def _office(self, path, ext):
        from .office_evidence import office_to_pdf, slide_order

        with zipfile.ZipFile(path) as archive:
            slide_paths = slide_order(archive) if ext == ".pptx" else []
            order = list(range(1, len(slide_paths) + 1))
            try:
                with _office_slots:
                    converted = office_to_pdf(path, self.temp_dir, self.config, ext)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                converted = None
                yield _unit("office-layout", "문서 전체", "render", status="partial",
                            warning=f"페이지 변환 실패. 원본 텍스트·그림만 확인합니다. {exc}")
            if converted:
                yield from self._pdf(converted, slides=ext == ".pptx", slide_numbers=order,
                                     read_page_images=self.persistent)
            if ext == ".pptx":
                for index, part in enumerate(slide_paths, 1):
                    yield from self._office_part(archive, part, f"slide-{index}", f"슬라이드 {index}",
                                                 include_text=not converted)
            elif not converted:
                yield from self._office_part(archive, "word/document.xml", "word", "본문(쪽 미확정)", True)

    def _office_part(self, archive, part, key, location, include_text):
        from .office_evidence import part_evidence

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
                converted = excel_to_pdf(path, self.temp_dir, self.config)
        else:
            try:
                with _office_slots:
                    converted = office_to_pdf(path, self.temp_dir, self.config, ".xlsx")
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as first:
                try:
                    with _excel_slot:
                        converted = excel_to_pdf(path, self.temp_dir, self.config)
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as second:
                    yield _unit("xl-print", "통합문서", "render", status="partial",
                                warning=f"시트 전체 이미지 생성 실패. {second} / {first} · 직접 추출한 셀과 그림은 유지합니다.")
                    return
        yield from self._pdf(converted, read_page_images=True, sheet_sections=sections)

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
