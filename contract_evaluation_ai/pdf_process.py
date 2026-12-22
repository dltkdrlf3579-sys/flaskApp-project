"""Isolate PDFium per open file. One outstanding page, no AI client in the child."""
from contextlib import closing, contextmanager
from collections import Counter
import json
import logging
import math
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
from time import monotonic
from types import SimpleNamespace

from .pdf_render import PDFIUM_LOCK, PdfOpenError, open_pdf, render_page_image
from .run_store import check_cancelled, file_progress, file_request, file_identity
from .settings import PROJECT_ROOT, positive_int

SECTION = "CONTRACT_TEXT_EXTRACTOR"
_slots = {}
_guard = threading.Lock()


class PdfProcessFailed(RuntimeError):
    pass


def _text_rotation(text):
    """Clockwise glyph rotation in PDF coordinates, independent of /Rotate."""
    import pypdfium2.raw as raw
    counts = Counter()
    length = text.count_chars()
    for index in range(0, length, max(1, (length + 95) // 96)):
        code = raw.FPDFText_GetUnicode(text.raw, index)
        if not (0 < code <= 0x10ffff and chr(code).isalnum()):
            continue
        angle = math.degrees(raw.FPDFText_GetCharAngle(text.raw, index))
        if math.isfinite(angle) and angle >= 0 and abs(angle - round(angle/90)*90) < 5:
            counts[round(angle/90) % 4 * 90] += 1
    if counts:
        degree, count = counts.most_common(1)[0]
        if count >= 4 and count >= sum(counts.values()) * .7:
            return degree
    return None


def _turn(box, angle):
    left, bottom, right, top = box
    if angle == 90:
        return -top, left, -bottom, right
    if angle == 180:
        return -right, -top, -left, -bottom
    if angle == 270:
        return bottom, -right, top, -left
    return box


class _UprightText:
    """Rotate bounding boxes, keeping the original page and text indices intact."""
    def __init__(self, text, bbox, angle):
        self.text = text
        self.angle = angle
        self.bottom = _turn(bbox, angle)[1]

    def search(self, label):
        return self.text.search(label)

    def get_charbox(self, index, *, loose=False):
        return _turn(self.text.get_charbox(index, loose=loose), self.angle)

    def get_text_bounded(self, *, left, right, top):
        return self.text.get_text_bounded(*_turn((left, self.bottom, right, top), -self.angle % 360))


def _positioned_rows(text, upright):
    """Rejoin detached KOSHA table cells by line height and left-to-right order."""
    import pypdfium2.raw as raw
    if text.count_chars() > 16000:
        return ""
    glyphs = []
    for index in range(text.count_chars()):
        code = raw.FPDFText_GetUnicode(text.raw, index)
        if not (0 < code <= 0x10ffff) or chr(code).isspace():
            continue
        # Include glyph advance widths so decimal points stay with their digits.
        x, y, end, top = upright.get_charbox(index, loose=True)
        if end > x and top > y:
            glyphs.append(((y+top)/2, x, end, top-y, chr(code)))
    lines = []
    for center, x, end, height, char in sorted(glyphs, reverse=True):
        if not lines or lines[-1][0] - center > max(2, lines[-1][1] * .55):
            lines.append((center, height, []))
        lines[-1][2].append((x, end, height, char))
    output = []
    for _, _, row in lines:
        value, last = "", None
        for x, end, height, char in sorted(row):
            if last is not None and x-last > max(3, height * .65):
                value += " "
            value += char
            last = end
        output.append(value)
    return "\n".join(output)


def _rate_years(text):
    from .criteria import _kosha_rows
    return {year for year, field, _ in _kosha_rows(text) if field == "own"}


def _complete_rates(years, options):
    date = str(getattr(options, "assessment_date", "") or "")
    if not re.match(r"^\d{4}-", date):
        return len(years) >= 3
    year = int(date[:4])
    return set(range(year-3, year)) <= years


@contextmanager
def local_pages(path, options):
    from .evidence_extraction import _needs_image
    import pypdfium2 as pdfium
    opts = SimpleNamespace(**options)
    slides, sheet_sections = opts.slides, opts.sheets
    slide_numbers = opts.order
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
        if slides and slide_numbers is not None and total != slide_numbers:
            slides = False

        def render(index):
            with PDFIUM_LOCK, closing(document[index]) as page:
                general_column = None
                turn = 0
                try:
                    with closing(page.get_textpage()) as textpage:
                        native = textpage.get_text_bounded().strip()
                        angle = _text_rotation(textpage) if opts.item_first and native else None
                        if angle is not None:
                            turn = (angle + page.get_rotation()) % 360
                        upright = _UprightText(textpage, page.get_bbox(), angle or 0)
                        if (opts.item_first and "일반검진" in native and "구강검진" in native
                                and (opts.target == "EHS-18" or "대상자명단" in "".join(native.split()))):
                            from .general_exam import pdf_column
                            try:
                                general_column = pdf_column(upright)
                            except (pdfium.PdfiumError, ValueError, IndexError):
                                # Unusable coordinates fall through to the image reader.
                                general_column = None
                        if opts.item_first and opts.target == "EHS-23" and "재해율" in "".join(native.split()):
                            years = _rate_years(native)
                            if not _complete_rates(years, opts):
                                try:
                                    rebuilt = _positioned_rows(textpage, upright)
                                    if _rate_years(rebuilt) > years:
                                        native = rebuilt
                                except (pdfium.PdfiumError, ValueError, IndexError):
                                    pass  # Retain the original text and try the visual reader.
                except pdfium.PdfiumError:
                    native = ""
                visual = (opts.item_first and slide_numbers is not None) or _needs_image(
                    page, native, certificate_page=(total == 1 and not slides and sheet_sections is None))
                if general_column:
                    visual = False
                elif opts.item_first and not visual:
                    body = "".join(native.split())
                    if (opts.target == "EHS-18" or ("일반검진" in body and re.search("암검진|구강검진", body))):
                        # Delimiters in a heading do not prove the rows still align.
                        from .general_exam import MARK, _aligned_column
                        visual = bool(MARK.search(body) and not _aligned_column([{"text": native}]))
                    elif opts.target == "EHS-23" and "재해율" in body:
                        visual = not _complete_rates(_rate_years(native), opts)
                    elif opts.target == "EHS-04":
                        visual = True  # Stamps and checked cells may be vector shapes.
                # A native source can be shown by the text evidence viewer.
                image = render_page_image(page) if visual or (opts.persistent and not opts.item_first) else None
                if image is not None and turn:
                    with closing(image):
                        image = image.rotate(turn, expand=True)
            return native, general_column, visual, image
        yield total, sheet_starts, render


def _send(**data):
    sys.stdout.buffer.write(json.dumps(data).encode("ascii") + b"\n")
    sys.stdout.buffer.flush()


def _child():
    init = json.loads(sys.stdin.buffer.readline())
    try:
        with local_pages(init["path"], init["options"]) as (total, starts, render):
            _send(total=total, starts=starts)
            for line in sys.stdin.buffer:
                try:
                    native, column, visual, image = render(int(line))
                    if image is not None:
                        with closing(image):
                            image.save(init["image"], format="PNG")
                    _send(native=native, column=column, visual=visual, image=image is not None)
                except Exception as exc:
                    _send(error=type(exc).__name__)
    except PdfOpenError as exc:
        _send(open_error=str(exc), allow_native=exc.allow_native)
    except Exception as exc:
        _send(error=type(exc).__name__)


def _start():
    return subprocess.Popen(
        [sys.executable, "-u", "-m", "contract_evaluation_ai.pdf_process"],
        cwd=PROJECT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


class _Session:
    def __init__(self, init, timeout, retries):
        self.init = init
        self.timeout = timeout
        self.retries = retries
        self.process = None
        self.identity = file_identity()
        self.header = None

    def close(self, *, force=False):
        proc, self.process = self.process, None
        if not proc:
            return
        if not force:
            # EOF closes the document normally, including early evidence stops.
            try:
                proc.stdin.close()
                proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        proc.stdin.close()
        self.reader.join(timeout=2)
        proc.stdout.close()

    def _request(self, payload):
        self.process.stdin.write(json.dumps(payload).encode("ascii") + b"\n")
        self.process.stdin.flush()
        deadline = monotonic() + self.timeout
        while True:
            check_cancelled()
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError("PDF 변환 시간 초과")
            try:
                line = self.messages.get(timeout=min(.25, left))
            except queue.Empty:
                continue
            if not line:
                raise EOFError("PDF 변환 프로세스 종료")
            result = json.loads(line)
            if "open_error" in result:
                raise PdfOpenError(result["open_error"], allow_native=result["allow_native"])
            return result

    def _open(self):
        file_progress("pdf_open")
        proc = self.process = _start()
        messages = self.messages = queue.Queue()

        def receive():
            try:
                for line in proc.stdout:
                    messages.put(line)
            finally:
                messages.put(None)
        self.reader = threading.Thread(target=receive, daemon=True, name="pdf-pipe")
        self.reader.start()
        logging.info("계약평가 PDF 열기 %s pid=%s", self.identity, proc.pid)
        info = self._request(self.init)
        if "error" in info:
            raise RuntimeError(f"PDF 문서 열기 실패 ({info['error']})")
        if self.header is not None and info != self.header:
            raise RuntimeError("PDF 재시도 중 페이지 구성이 변경되었습니다.")
        self.header = info

    def read(self, index=None):
        # Give this operation its own deadline. Never launch a second file-level
        # retry while killing and replacing a timed-out renderer.
        with file_request():
            while True:
                check_cancelled()
                opening = self.process is None
                try:
                    if self.process is None:
                        self._open()
                    opening = False
                    if index is None:
                        return self.header
                    file_progress("pdf_render")
                    start = monotonic()
                    result = self._request(index)
                    logging.info("계약평가 PDF 변환 %s pid=%s page=%s elapsed=%.2fs",
                                 self.identity, self.process.pid, index+1, monotonic()-start)
                    return result
                except (TimeoutError, EOFError, BrokenPipeError, ConnectionResetError, json.JSONDecodeError) as exc:
                    logging.warning("계약평가 PDF 종료 %s pid=%s page=%s stage=%s reason=%s retries_left=%d",
                                    self.identity, self.process.pid if self.process else None,
                                    index+1 if index is not None else 0, "open" if opening else "render",
                                    type(exc).__name__, self.retries)
                    self.close(force=True)
                    if not self.retries:
                        raise PdfProcessFailed(f"PDF 변환 재시도 소진 ({type(exc).__name__})") from exc
                    self.retries -= 1

    def render(self, index):
        from PIL import Image
        result = self.read(index)
        file_progress("pdf_output")
        if "error" in result:
            raise ValueError(result["error"])
        image = None
        if result["image"]:
            with Image.open(self.init["image"]) as png:
                image = png.copy()
        return result["native"], result["column"], result["visual"], image


@contextmanager
def isolated_pages(path, options, config, folder):
    limit = positive_int(config, SECTION, "pdf_parallelism", 6)
    timeout = positive_int(config, SECTION, "pdf_page_timeout_seconds", 60)
    retries = max(0, config.getint("CONTRACT_EVALUATION_AI", "file_retry_count", fallback=2))
    with _guard:
        if limit not in _slots:
            _slots[limit] = threading.BoundedSemaphore(limit)
        slots = _slots[limit]
    began = monotonic()
    file_progress("pdf_wait")
    with file_request():
        while not slots.acquire(timeout=.25):
            check_cancelled()
    try:
        logging.info("계약평가 PDF 대기 종료 %s wait=%.2fs limit=%d", file_identity(), monotonic()-began, limit)
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            init = dict(path=str(Path(path).resolve()), options=options, image=str(Path(temp).resolve() / "page.png"))
            with closing(_Session(init, timeout, retries)) as session:
                info = session.read()
                yield info["total"], {int(k): v for k, v in info["starts"].items()}, session.render
    finally:
        slots.release()


if __name__ == "__main__":
    _child()
