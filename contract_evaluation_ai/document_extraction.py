from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import mimetypes
import posixpath
import re
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from xml.etree import ElementTree

import requests

from .settings import nonnegative_float, positive_int


TEXT_EXTENSIONS = {".txt", ".csv", ".html", ".htm", ".md", ".json", ".xml"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xltx", ".xltm"}
POWERPOINT_EXTENSIONS = {".pptx", ".pptm"}
WORD_EXTENSIONS = {".doc", ".docx", ".docm"}
LEGACY_OFFICE_EXTENSIONS = {".xls", ".ppt"}

OFFICE_RELATIONSHIP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_RELATIONSHIP_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SPREADSHEET_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


@dataclass
class DocumentExtractionResult:
    file_name: str
    file_type: str
    description: str = ""
    content_units: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_text(self) -> str:
        lines = [
            "# 계약평가 문서 텍스트 추출 결과",
            f"파일명: {self.file_name}",
            f"파일형식: {self.file_type or '알 수 없음'}",
        ]
        if self.description:
            lines.append(f"파일설명: {self.description}")

        for index, unit in enumerate(self.content_units, start=1):
            unit_type = str(unit.get("type") or "content")
            lines.extend(["", f"## {index}. {unit_type}"])
            location = unit.get("location")
            if location:
                lines.append("위치: " + json.dumps(location, ensure_ascii=False, default=str))

            if unit_type == "table":
                headers = [str(value) for value in unit.get("headers") or []]
                rows = unit.get("rows") or []
                if headers:
                    lines.append("headers: " + " | ".join(_escape_table_value(value) for value in headers))
                for row_index, row in enumerate(rows, start=1):
                    rendered_row = " | ".join(_escape_table_value(value) for value in row)
                    lines.append(f"row {row_index}: {rendered_row}")
                continue

            text = str(unit.get("text") or "").strip()
            if text:
                lines.append(text)
            if "analysis" in unit:
                lines.append(
                    json.dumps(
                        unit["analysis"],
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )

        if self.warnings:
            lines.extend(["", "## warnings"])
            lines.extend(f"- {warning}" for warning in self.warnings)

        return "\n".join(lines).strip()


@dataclass
class _ExtractionState:
    temp_dir: Path
    seen_asset_hashes: set[str] = field(default_factory=set)
    api_call_count: int = 0


class RequestRateLimiter:
    def __init__(self, calls_per_minute: int) -> None:
        self.calls_per_minute = max(1, calls_per_minute)
        self.call_times: deque[float] = deque()
        self.lock = threading.Lock()

    def wait(self) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                while self.call_times and now - self.call_times[0] >= 60:
                    self.call_times.popleft()
                if len(self.call_times) < self.calls_per_minute:
                    self.call_times.append(now)
                    return
                wait_seconds = max(0.05, 60 - (now - self.call_times[0]))
            time.sleep(wait_seconds)


class MockDocumentAnalysisClient:
    mode = "mock"

    def __init__(self, config) -> None:
        self.delay_seconds = nonnegative_float(
            config,
            "CONTRACT_EVALUATION_AI",
            "mock_delay_seconds",
            0.1,
        )

    def analyze(
        self,
        file_path: Path,
        file_name: str,
        mime_type: str,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        dimensions = _image_dimensions(file_path)
        return {
            "status": "mock",
            "markdown": (
                "# 사내 문서분석 API 개발용 결과\n"
                "실제 사내 API 호출 없이 파일 전달 경로만 확인했습니다."
            ),
            "file_name": file_name,
            "mime_type": mime_type,
            "dimensions": dimensions,
            "context": context,
        }


class InternalDocumentAnalysisClient:
    mode = "internal"

    def __init__(self, config, session: requests.Session | None = None) -> None:
        section = "CONTRACT_TEXT_EXTRACTOR"
        self.url = _required(config, section, "url")
        self.dep_ticket = _required(config, section, "x_dep_ticket")
        self.bearer_token = _required(config, section, "bearer_token")
        self.file_field_name = config.get(section, "file_field_name", fallback="file").strip() or "file"
        self.doc_type = _required(config, section, "doc_type")
        self.model_name = _required(config, section, "llm_model_finalize")
        self.rag_field_name = config.get(
            section,
            "rag_search_field_name",
            fallback="need_to_rag_search",
        ).strip() or "need_to_rag_search"
        self.image_preprocessing_field_name = config.get(
            section,
            "image_preprocessing_field_name",
            fallback="need_to_image_pre_processing",
        ).strip() or "need_to_image_pre_processing"
        self.need_to_rag_search = config.getboolean(section, "need_to_rag_search", fallback=False)
        self.need_to_image_pre_processing = config.getboolean(
            section,
            "need_to_image_pre_processing",
            fallback=True,
        )
        self.verify_ssl = config.getboolean(section, "verify_ssl", fallback=True)
        self.connect_timeout = max(
            1.0,
            config.getfloat(section, "connect_timeout_seconds", fallback=10.0),
        )
        self.read_timeout = max(
            1.0,
            config.getfloat(section, "read_timeout_seconds", fallback=600.0),
        )
        self.retry_wait_seconds = positive_int(config, section, "retry_wait_seconds", 30)
        self.max_attempts = positive_int(config, section, "max_attempts", 3)
        from .api_capacity import SharedApiCapacity

        self.capacity = SharedApiCapacity.from_config(config, section, self.url)
        self.session = session
        self.thread_local = threading.local()

    def analyze(
        self,
        file_path: Path,
        file_name: str,
        mime_type: str,
        context: dict[str, Any],
    ) -> Any:
        data = {
            "doc_type": self.doc_type,
            "llm_model_finalize": self.model_name,
            self.rag_field_name: _boolean_text(self.need_to_rag_search),
            self.image_preprocessing_field_name: _boolean_text(
                self.need_to_image_pre_processing
            ),
        }
        headers = {
            "x-dep-ticket": self.dep_ticket,
            "Authorization": f"Bearer {self.bearer_token}",
        }
        last_error: Exception | None = None

        for attempt in range(1, self.max_attempts + 1):
            try:
                with file_path.open("rb") as stream, self.capacity.acquire(
                    before_request=context.get("_before_attempt")
                ):
                    if self.session is None and not hasattr(self.thread_local, "session"):
                        self.thread_local.session = requests.Session()
                    session = self.session if self.session is not None else self.thread_local.session
                    response = session.post(
                        self.url,
                        headers=headers,
                        data=data,
                        files={
                            self.file_field_name: (
                                file_name,
                                stream,
                                mime_type or "application/octet-stream",
                            )
                        },
                        timeout=(self.connect_timeout, self.read_timeout),
                        verify=self.verify_ssl,
                    )
                if response.status_code >= 400:
                    body = response.text[:2000]
                    raise requests.HTTPError(
                        f"문서분석 API HTTP {response.status_code}: {body}",
                        response=response,
                    )
                try:
                    return response.json()
                except ValueError:
                    return {"text": response.text}
            except requests.RequestException as exc:
                last_error = exc
                status_code = exc.response.status_code if exc.response is not None else None
                retryable = status_code in {408, 409, 425, 429} or (
                    status_code is not None and status_code >= 500
                ) or status_code is None
                if attempt >= self.max_attempts or not retryable:
                    raise RuntimeError(f"문서분석 API 호출 실패: {exc}") from exc
                time.sleep(self.retry_wait_seconds)

        raise RuntimeError("문서분석 API 호출 재시도 한도를 초과했습니다.") from last_error


class HybridDocumentTextExtractor:
    def __init__(self, config, analysis_client: Any) -> None:
        section = "CONTRACT_TEXT_EXTRACTOR"
        self.config = config
        self.analysis_client = analysis_client
        self.budget_lock = threading.Lock()
        self.run_image_calls = 0
        self.run_budget_exhausted = False
        self.max_text_chars = positive_int(config, section, "mock_max_chars", 200000)
        self.max_output_chars = positive_int(config, section, "max_output_chars", 5000000)
        self.max_excel_rows = positive_int(
            config,
            section,
            "max_excel_rows_per_sheet",
            10000,
        )
        self.max_excel_columns = positive_int(
            config,
            section,
            "max_excel_columns",
            200,
        )
        self.max_cell_chars = positive_int(config, section, "max_cell_chars", 2000)
        self.max_api_calls = positive_int(
            config,
            section,
            "max_api_calls_per_file",
            100,
        )

    def iter_units(self, file_path: Path, file_name: str, mime_type: str = "",
                   description: str = "", *, artifact_dir: Path | None = None):
        """Read one immutable submission. Every yielded location belongs to this file."""
        from .evidence_extraction import EvidenceReader

        with tempfile.TemporaryDirectory(prefix="ehs-evidence-") as temp:
            reader = EvidenceReader(self, Path(temp), artifact_dir)
            yield from reader.read(Path(file_path), file_name)

    def extract(
        self,
        file_path: Path,
        file_name: str,
        mime_type: str,
        description: str,
    ) -> str:
        from .settings import ALLOWED_EXTENSIONS

        if Path(file_name).suffix.lower().lstrip(".") in ALLOWED_EXTENSIONS:
            # Compatibility wrapper for callers consuming a single display string.
            # The evaluation pipeline consumes all iter_units() results directly.
            parts = [f"파일명: {file_name}"]
            used = len(parts[0])
            for unit in self.iter_units(file_path, file_name, mime_type, description):
                part = f"\n[{unit['location']}]\n{unit['text']}"
                if unit["warning"]:
                    part += f"\n{unit['warning']}"
                if used + len(part) > self.max_output_chars:
                    parts.append("\n표시 범위를 초과했습니다. 전체 판독 결과는 위치별로 조회하세요.")
                    break
                parts.append(part)
                used += len(part)
            return "".join(parts)
        result = DocumentExtractionResult(
            file_name=file_name,
            file_type=file_path.suffix.lower().lstrip("."),
            description=description,
        )
        with tempfile.TemporaryDirectory(prefix="contract_extract_") as temp_dir:
            state = _ExtractionState(temp_dir=Path(temp_dir))
            self._extract_by_type(file_path, mime_type, result, state)

        rendered = result.to_text()
        if len(rendered) <= self.max_output_chars:
            return rendered
        return (
            rendered[: self.max_output_chars]
            + "\n\n## warnings\n- 전체 추출 결과가 max_output_chars 제한으로 잘렸습니다."
        )

    def _extract_by_type(
        self,
        file_path: Path,
        mime_type: str,
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> None:
        extension = file_path.suffix.lower()
        if extension in TEXT_EXTENSIONS:
            self._extract_text_file(file_path, result)
            return
        if extension == ".pdf" or extension in IMAGE_EXTENSIONS or extension in WORD_EXTENSIONS:
            self._extract_api_supported_file(file_path, mime_type, result, state)
            return
        if extension in EXCEL_EXTENSIONS:
            self._extract_excel(file_path, result, state)
            return
        if extension in POWERPOINT_EXTENSIONS:
            self._extract_powerpoint(file_path, result, state)
            return
        if extension in LEGACY_OFFICE_EXTENSIONS:
            raise ValueError(
                f"구형 Office 형식 {extension}은 먼저 xlsx 또는 pptx로 변환해야 합니다."
            )
        raise ValueError(f"지원하지 않는 계약평가 첨부파일 형식입니다: {extension}")

    def _extract_text_file(self, file_path: Path, result: DocumentExtractionResult) -> None:
        text, truncated = _read_text_with_fallback(file_path, self.max_text_chars)
        result.content_units.append({
            "type": "text",
            "location": {"source": "file"},
            "text": text,
        })
        if truncated:
            result.warnings.append(
                f"텍스트 파일이 {self.max_text_chars}자 제한으로 잘렸습니다."
            )

    def _extract_api_supported_file(
        self,
        file_path: Path,
        mime_type: str,
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> None:
        extension = file_path.suffix.lower()
        if extension == ".pdf":
            source = "pdf_to_markdown"
        elif extension in WORD_EXTENSIONS:
            source = "word_to_markdown"
        else:
            source = "image_to_text"
        self._add_api_path(
            file_path,
            file_path.name,
            mime_type or _guess_mime(file_path.name),
            {"source": source},
            result,
            state,
            required=True,
            unit_type="document_api_result",
        )

    def _extract_excel(
        self,
        file_path: Path,
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> None:
        try:
            from openpyxl import load_workbook
            from openpyxl.utils import get_column_letter
        except ImportError as exc:
            raise RuntimeError("Excel 추출에는 openpyxl 패키지가 필요합니다.") from exc

        workbook = load_workbook(
            filename=file_path,
            read_only=True,
            data_only=False,
        )
        try:
            for worksheet in workbook.worksheets:
                declared_rows = int(worksheet.max_row or 0)
                declared_columns = int(worksheet.max_column or 0)
                read_rows = min(declared_rows, self.max_excel_rows)
                read_columns = min(declared_columns, self.max_excel_columns)
                extracted_rows: list[list[str]] = []
                widest_column = 0

                if read_rows and read_columns:
                    for row_number, cells in enumerate(
                        worksheet.iter_rows(
                            min_row=1,
                            max_row=read_rows,
                            min_col=1,
                            max_col=read_columns,
                        ),
                        start=1,
                    ):
                        values = [_cell_text(cell.value, self.max_cell_chars) for cell in cells]
                        last_value_column = 0
                        for column_number, value in enumerate(values, start=1):
                            if value:
                                last_value_column = column_number
                        if not last_value_column:
                            continue
                        widest_column = max(widest_column, last_value_column)
                        extracted_rows.append([str(row_number), *values[:last_value_column]])

                if widest_column:
                    headers = ["row_number"] + [
                        get_column_letter(column_number)
                        for column_number in range(1, widest_column + 1)
                    ]
                    normalized_rows = [
                        row + [""] * (len(headers) - len(row))
                        for row in extracted_rows
                    ]
                    result.content_units.append({
                        "type": "table",
                        "location": {"sheet": worksheet.title},
                        "headers": headers,
                        "rows": normalized_rows,
                    })

                if declared_rows > self.max_excel_rows:
                    result.warnings.append(
                        f"Excel 시트 '{worksheet.title}'가 {self.max_excel_rows}행 제한으로 잘렸습니다."
                    )
                if declared_columns > self.max_excel_columns:
                    result.warnings.append(
                        f"Excel 시트 '{worksheet.title}'가 {self.max_excel_columns}열 제한으로 잘렸습니다."
                    )
        finally:
            workbook.close()

        self._extract_xlsx_images(file_path, result, state)

    def _extract_xlsx_images(
        self,
        file_path: Path,
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> None:
        with zipfile.ZipFile(file_path) as archive:
            media_names = sorted(
                name for name in archive.namelist() if name.startswith("xl/media/")
            )
            try:
                locations = _xlsx_media_locations(archive)
            except Exception as exc:
                locations = {}
                result.warnings.append(f"Excel 이미지 위치 분석 실패: {exc}")

            for media_name in media_names:
                data = archive.read(media_name)
                media_locations = locations.get(media_name) or [
                    {"container_part": media_name}
                ]
                self._add_api_bytes(
                    data,
                    PurePosixPath(media_name).name,
                    _guess_mime(media_name),
                    {"source": "excel_image", "references": media_locations},
                    result,
                    state,
                )

    def _extract_powerpoint(
        self,
        file_path: Path,
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> None:
        try:
            from pptx import Presentation
            from pptx.enum.shapes import MSO_SHAPE_TYPE
        except ImportError as exc:
            raise RuntimeError("PowerPoint 추출에는 python-pptx 패키지가 필요합니다.") from exc

        presentation = Presentation(str(file_path))
        visual_layout_warning = False
        for slide_number, slide in enumerate(presentation.slides, start=1):
            text_parts: list[str] = []
            for shape in _iter_powerpoint_shapes(slide.shapes, MSO_SHAPE_TYPE.GROUP):
                if getattr(shape, "has_text_frame", False):
                    shape_text = str(shape.text or "").strip()
                    if shape_text:
                        text_parts.append(shape_text)
                if getattr(shape, "has_table", False):
                    table_rows = [
                        [_cell_text(cell.text, self.max_cell_chars) for cell in row.cells]
                        for row in shape.table.rows
                    ]
                    headers, rows = _split_headers_rows(table_rows)
                    result.content_units.append({
                        "type": "table",
                        "location": {
                            "slide": slide_number,
                            "shape": str(getattr(shape, "name", "")),
                        },
                        "headers": headers,
                        "rows": rows,
                    })
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    image = shape.image
                    image_name = f"slide_{slide_number}_{_safe_name(shape.name)}.{image.ext}"
                    self._add_api_bytes(
                        image.blob,
                        image_name,
                        image.content_type,
                        {
                            "source": "powerpoint_image",
                            "slide": slide_number,
                            "shape": str(shape.name),
                        },
                        result,
                        state,
                    )
                if getattr(shape, "has_chart", False):
                    visual_layout_warning = True

            if text_parts:
                result.content_units.append({
                    "type": "text",
                    "location": {"slide": slide_number},
                    "text": "\n".join(text_parts),
                })

            try:
                notes_text = str(slide.notes_slide.notes_text_frame.text or "").strip()
            except Exception:
                notes_text = ""
            if notes_text:
                result.content_units.append({
                    "type": "text",
                    "location": {"slide": slide_number, "source": "notes"},
                    "text": notes_text,
                })

        self._extract_package_media(
            file_path,
            "ppt/media/",
            "powerpoint_package_image",
            result,
            state,
        )
        if visual_layout_warning:
            result.warnings.append(
                "PowerPoint 차트 또는 SmartArt의 화면 배치는 슬라이드 렌더링 전까지 일부 누락될 수 있습니다."
            )

    def _extract_package_media(
        self,
        file_path: Path,
        prefix: str,
        source: str,
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> None:
        with zipfile.ZipFile(file_path) as archive:
            for media_name in sorted(
                name for name in archive.namelist() if name.startswith(prefix)
            ):
                self._add_api_bytes(
                    archive.read(media_name),
                    PurePosixPath(media_name).name,
                    _guess_mime(media_name),
                    {"source": source, "container_part": media_name},
                    result,
                    state,
                )

    def _add_api_bytes(
        self,
        data: bytes,
        file_name: str,
        mime_type: str,
        context: dict[str, Any],
        result: DocumentExtractionResult,
        state: _ExtractionState,
    ) -> bool:
        digest = hashlib.sha256(data).hexdigest()
        if digest in state.seen_asset_hashes:
            return True
        state.seen_asset_hashes.add(digest)
        temp_path = state.temp_dir / f"{digest[:12]}_{_safe_name(file_name)}"
        temp_path.write_bytes(data)
        return self._add_api_path(
            temp_path,
            file_name,
            mime_type,
            context,
            result,
            state,
            required=False,
            digest=digest,
            unit_type="embedded_image_api_result",
        )

    def _add_api_path(
        self,
        file_path: Path,
        file_name: str,
        mime_type: str,
        context: dict[str, Any],
        result: DocumentExtractionResult,
        state: _ExtractionState,
        required: bool,
        digest: str | None = None,
        unit_type: str = "document_api_result",
    ) -> bool:
        if state.api_call_count >= self.max_api_calls:
            warning = (
                f"문서분석 API 호출이 {self.max_api_calls}회 제한을 초과하여 일부를 건너뛰었습니다."
            )
            if warning not in result.warnings:
                result.warnings.append(warning)
            if required:
                raise RuntimeError(warning)
            return False
        if digest is None:
            digest = _sha256_path(file_path)
            if digest in state.seen_asset_hashes:
                return True
            state.seen_asset_hashes.add(digest)

        state.api_call_count += 1
        try:
            analysis = self.analysis_client.analyze(
                file_path=file_path,
                file_name=file_name,
                mime_type=mime_type,
                context=context,
            )
        except Exception as exc:
            if required:
                raise
            result.warnings.append(f"문서분석 API 실패({file_name}): {exc}")
            return False

        analysis_text = _analysis_to_text(analysis).strip()
        if not analysis_text:
            message = f"문서분석 API가 빈 결과를 반환했습니다: {file_name}"
            if required:
                raise RuntimeError(message)
            result.warnings.append(message)
            return False

        result.content_units.append({
            "type": unit_type,
            "location": {
                **context,
                "file_name": file_name,
                "sha256": digest,
            },
            "text": analysis_text,
        })
        return True


def create_document_text_extractor(config) -> HybridDocumentTextExtractor:
    mode = config.get("CONTRACT_TEXT_EXTRACTOR", "mode", fallback="mock").strip().lower()
    if mode == "mock":
        analysis_client = MockDocumentAnalysisClient(config)
    elif mode == "internal":
        analysis_client = InternalDocumentAnalysisClient(config)
    else:
        raise ValueError(f"지원하지 않는 텍스트 추출 모드입니다: {mode}")
    return HybridDocumentTextExtractor(config, analysis_client)


def _split_headers_rows(table_rows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    if not table_rows:
        return [], []
    return table_rows[0], table_rows[1:]


def _iter_powerpoint_shapes(shapes: Iterable[Any], group_type: Any) -> Iterable[Any]:
    for shape in shapes:
        yield shape
        if shape.shape_type == group_type:
            yield from _iter_powerpoint_shapes(shape.shapes, group_type)


def _xlsx_media_locations(
    archive: zipfile.ZipFile,
    warnings: list[tuple[str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    workbook_path = "xl/workbook.xml"
    workbook_root = ElementTree.fromstring(archive.read(workbook_path))
    workbook_rels = _read_relationships(archive, workbook_path)
    locations: dict[str, list[dict[str, Any]]] = {}

    for sheet in workbook_root.findall(f".//{{{SPREADSHEET_NS}}}sheet"):
        sheet_name = sheet.attrib.get("name", "")
        relationship_id = sheet.attrib.get(f"{{{OFFICE_RELATIONSHIP_NS}}}id")
        sheet_path = workbook_rels.get(str(relationship_id or ""))
        if not sheet_path or sheet_path not in archive.namelist():
            continue
        sheet_rels = _read_relationships(archive, sheet_path)
        drawing_ids = []
        if not sheet_rels:
            continue
        with archive.open(sheet_path) as stream:
            for _, element in ElementTree.iterparse(stream, events=("end",)):
                if element.tag == f"{{{SPREADSHEET_NS}}}drawing":
                    drawing_ids.append(element.get(f"{{{OFFICE_RELATIONSHIP_NS}}}id"))
                element.clear()
        for drawing_id in drawing_ids:
            drawing_path = sheet_rels.get(str(drawing_id or ""))
            if not drawing_path or drawing_path not in archive.namelist():
                if warnings is not None:
                    warnings.append((sheet_name, "드로잉 위치의 원본 개체가 없습니다."))
                continue
            drawing_root = ElementTree.fromstring(archive.read(drawing_path))
            drawing_rels = _read_relationships(archive, drawing_path)
            for anchor in list(drawing_root):
                location: dict[str, Any] = {"sheet": sheet_name}
                anchor_from = anchor.find(
                    f"{{{SPREADSHEET_DRAWING_NS}}}from"
                )
                if anchor_from is not None:
                    column_node = anchor_from.find(
                        f"{{{SPREADSHEET_DRAWING_NS}}}col"
                    )
                    row_node = anchor_from.find(
                        f"{{{SPREADSHEET_DRAWING_NS}}}row"
                    )
                    if column_node is not None and row_node is not None:
                        from openpyxl.utils import get_column_letter

                        column_number = int(column_node.text or "0") + 1
                        row_number = int(row_node.text or "0") + 1
                        location["anchor_cell"] = (
                            f"{get_column_letter(column_number)}{row_number}"
                        )
                unit_location = sheet_name + ("!" + location["anchor_cell"] if "anchor_cell" in location else "")
                if warnings is not None and anchor.find(".//{*}graphicFrame") is not None:
                    warnings.append((unit_location, "차트 또는 그래픽 프레임은 원본 화면에서 확인해야 합니다."))
                for blip in anchor.iter(f"{{{DRAWING_NS}}}blip"):
                    embed_id = blip.attrib.get(f"{{{OFFICE_RELATIONSHIP_NS}}}embed")
                    media_path = drawing_rels.get(str(embed_id or ""))
                    if media_path:
                        locations.setdefault(media_path, []).append(location)
                    elif warnings is not None:
                        warnings.append((unit_location, "외부 연결 이미지 또는 누락된 이미지를 판독할 수 없습니다."))
    return locations


def _read_relationships(
    archive: zipfile.ZipFile,
    part_path: str,
) -> dict[str, str]:
    pure_path = PurePosixPath(part_path)
    relationships_path = str(
        pure_path.parent / "_rels" / f"{pure_path.name}.rels"
    )
    if relationships_path not in archive.namelist():
        return {}
    root = ElementTree.fromstring(archive.read(relationships_path))
    relationships: dict[str, str] = {}
    for relationship in root.findall(
        f"{{{PACKAGE_RELATIONSHIP_NS}}}Relationship"
    ):
        if relationship.attrib.get("TargetMode") == "External":
            continue
        relationship_id = relationship.attrib.get("Id")
        target = relationship.attrib.get("Target")
        if not relationship_id or not target:
            continue
        if target.startswith("/"):
            resolved_target = target.lstrip("/")
        else:
            resolved_target = posixpath.join(str(pure_path.parent), target)
        relationships[relationship_id] = posixpath.normpath(resolved_target)
    return relationships


def _analysis_to_text(analysis: Any) -> str:
    if analysis is None:
        return ""
    if isinstance(analysis, str):
        return analysis
    if isinstance(analysis, dict):
        for key in ("markdown", "text", "content", "answer"):
            if key in analysis and analysis[key] not in (None, ""):
                return _analysis_to_text(analysis[key])
        for key in ("data", "result", "output"):
            if key in analysis and analysis[key] not in (None, ""):
                nested_text = _analysis_to_text(analysis[key])
                if nested_text:
                    return nested_text
    if isinstance(analysis, (dict, list, tuple)):
        return json.dumps(analysis, ensure_ascii=False, indent=2, default=str)
    return str(analysis)


def _read_text_with_fallback(file_path: Path, max_chars: int) -> tuple[str, bool]:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            with file_path.open("r", encoding=encoding, errors="strict") as stream:
                text = stream.read(max_chars + 1)
            return text[:max_chars], len(text) > max_chars
        except UnicodeDecodeError:
            continue
    with file_path.open("r", encoding="utf-8", errors="replace") as stream:
        text = stream.read(max_chars + 1)
    return text[:max_chars], len(text) > max_chars


def _cell_text(value: Any, max_chars: int) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    return text if len(text) <= max_chars else text[:max_chars] + "…"


def _escape_table_value(value: Any) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").replace("|", "¦")


def _required(config, section: str, option: str) -> str:
    value = config.get(section, option, fallback="").strip()
    if not value:
        raise ValueError(f"config.ini의 [{section}] {option} 값이 비어 있습니다.")
    return value


def _boolean_text(value: bool) -> str:
    return "true" if value else "false"


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", str(value or "asset"))
    return cleaned.strip("._") or "asset"


def _guess_mime(file_name: str) -> str:
    return mimetypes.guess_type(file_name)[0] or "application/octet-stream"


def _sha256_path(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_dimensions(file_path: Path) -> dict[str, int] | None:
    if file_path.suffix.lower() not in IMAGE_EXTENSIONS:
        return None
    try:
        from PIL import Image

        with Image.open(file_path) as image:
            return {"width": int(image.width), "height": int(image.height)}
    except Exception:
        return None
