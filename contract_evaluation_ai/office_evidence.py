"""Locate Office text and original images; optionally render with headless LibreOffice."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from xml.etree import ElementTree as ET

from .document_extraction import DRAWING_NS, OFFICE_RELATIONSHIP_NS, _read_relationships
from .settings import positive_int


def office_to_pdf(path, work, config, ext):
    section = "CONTRACT_TEXT_EXTRACTOR"
    configured = config.get(section, "office_converter_path", fallback="").strip()
    binary = (configured or os.environ.get("CONTRACT_EHS_OFFICE_CONVERTER") or
              shutil.which("soffice") or shutil.which("libreoffice"))
    if not binary and os.name == "nt":
        candidates = []
        for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            if root := os.environ.get(key):
                candidates.extend(Path(root) / "LibreOffice/program" / exe for exe in ("soffice.com", "soffice.exe"))
        if root := os.environ.get("LOCALAPPDATA"):
            candidates.append(Path(root) / "flask-portal/tools/LibreOffice-25.8.0.4/program/soffice.com")
        binary = next((str(p) for p in candidates if p.is_file()), None)
    if not binary:
        raise RuntimeError("LibreOffice 변환기 경로(office_converter_path)를 확인하세요.")
    profile = work / "office-profile"
    # Use a private profile so a worker cannot attach to the user's open Office session.
    user = profile / "user"
    user.mkdir(parents=True, exist_ok=True)
    (user / "registrymodifications.xcu").write_text(
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Update/Update">'
        '<prop oor:name="Enabled" oor:op="fuse"><value>false</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Jobs/Jobs/org.openoffice.Office.Jobs:Job[\'UpdateCheck\']/Arguments">'
        '<prop oor:name="AutoCheckEnabled" oor:op="fuse"><value>false</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>'
        '</oor:items>', encoding="utf-8",
    )
    if path.suffix.lower() != ext:
        copy = work / f"source{ext}"
        shutil.copyfile(path, copy)
        path = copy
    export = ('pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}'
              if ext == ".pptx" else "pdf:calc_pdf_Export" if ext == ".xlsx" else "pdf:writer_pdf_Export")
    cmd = [binary, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--nologo",
           "--nodefault", "--norestore", "--convert-to", export, "--outdir", str(work), str(path.resolve())]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=positive_int(config, section, "office_convert_seconds", 120),
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pdf = work / (path.stem + ".pdf")
    if proc.returncode or not pdf.is_file() or not pdf.stat().st_size:
        raise RuntimeError("변환된 PDF를 얻지 못했습니다.")
    return pdf


def slide_order(archive):
    part = "ppt/presentation.xml"
    root = ET.fromstring(archive.read(part))
    rels = _read_relationships(archive, part)
    return [rels[item.attrib[f"{{{OFFICE_RELATIONSHIP_NS}}}id"]]
            for item in root.findall(".//{*}sldIdLst/{*}sldId")]


def part_evidence(archive, part, include_text):
    root = ET.fromstring(archive.read(part))
    rels = _read_relationships(archive, part)
    if include_text:
        for para in root.iterfind(".//{*}p"):
            text = "".join(child.text or "" for child in para if child.tag.endswith("}t"))
            if not text:
                text = "".join(child.text or "" for child in para.iterfind(".//{*}t"))
            if text.strip():
                yield "text", text
    for blip in root.iter(f"{{{DRAWING_NS}}}blip"):
        image = rels.get(blip.get(f"{{{OFFICE_RELATIONSHIP_NS}}}embed"))
        if image:
            yield "image", image
        else:
            yield "missing", "외부 연결 또는 누락된 이미지로 원본에서 확인해야 합니다."


def workbook_rows(sheet, cached_sheet, extractor, reference_sections):
    """Preserve Excel coordinates and cached values. Flag rather than infer absent values."""
    from openpyxl.utils import get_column_letter

    known_rows = sheet.max_row
    known_columns = sheet.max_column
    max_rows = extractor.max_excel_rows
    max_columns = extractor.max_excel_columns
    title = sheet.title
    if sheet.sheet_state != "visible":
        title += " (숨김)"
    if (known_rows and known_rows > max_rows) or (known_columns and known_columns > max_columns):
        yield "outside", title, "", f"판독 범위 {max_rows}행 × {max_columns}열을 초과한 영역이 있습니다."
    # Read the XML row stream even if an exporter supplied the common bogus A1:A1 dimension.
    sheet.reset_dimensions()
    cached_sheet.reset_dimensions()
    rows = sheet.iter_rows()
    cached_rows = cached_sheet.iter_rows()
    header = ""
    section_title = ""
    any_cells = False
    excess_columns_reported = bool(known_columns and known_columns > max_columns)
    for n, (row, cache) in enumerate(zip(rows, cached_rows), 1):
        if n > max_rows:
            if not known_rows or known_rows <= max_rows:
                yield "tail", title, "", f"{max_rows}행을 초과한 행이 미판독 상태입니다."
            break
        if len(row) > max_columns and not excess_columns_reported:
            excess_columns_reported = True
            yield "tailcols", title, "", f"{max_columns}열을 초과한 열이 미판독 상태입니다."
        values = []
        missing = []
        header_hits = 0
        first_col = last_col = 0
        for c, cell in enumerate(row[:max_columns], 1):
            value = cell.value
            if value is None:
                continue
            coord = f"{get_column_letter(c)}{n}"
            if cell.data_type == "f":
                value = cache[c-1].value if len(cache) >= c else None
                if value is None:
                    missing.append(coord)
                    value = "(수식 결과 미저장)"
            value = str(value)
            if value.strip() in {"작업명", "세부작업", "위험요인", "유해위험요인", "감소대책", "공정명", "개선대책",
                                 "개선예정일", "위험상황", "담당자", "업체명", "대표 위험성평가"}:
                header_hits += 1
            values.append(f"{coord}={value}")
            if not first_col:
                first_col = c
            last_col = c
        if not values:
            continue
        any_cells = True
        start = f"{get_column_letter(first_col)}{n}"
        end = f"{get_column_letter(last_col)}{n}"
        location = f"{title}!{start}:{end}"
        line = " | ".join(values)
        warning = "저장된 계산 결과 확인 필요: " + ", ".join(missing) if missing else ""
        if len(values) == 1:
            label = values[0].split("=", 1)[1].strip()
            normalized = label.strip("[]() ").replace(" ", "").replace("(","").replace(")","")
            if len(label) <= 45 and normalized.startswith(("작성예시", "작성양식", "작성필요", "참고예시")):
                section_title = f"{start}={label}"
                header = ""
                reference_sections.append((n, normalized.startswith(("작성예시", "참고예시"))))
        if header_hits >= 2:
            header = line if len(line) <= 1000 else ""
        elif header:
            line = f"표 머리글: {header}\n행 내용: {line}"
        if section_title:
            line = f"최근 구역 표제: {section_title}\n{line}"
        yield f"r{n}", location, line, warning
    if not any_cells:
        yield "empty", title, "", ""
