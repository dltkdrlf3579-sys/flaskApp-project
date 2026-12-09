"""Open a saved PDF by path and render its pages on the VM."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import tempfile
import threading


PDFIUM_LOCK = threading.Lock()


class PdfReaderUnavailable(Exception):
    pass


class PdfOpenError(Exception):
    """PDF open failure suitable for the per-attachment status."""

    def __init__(self, message, *, allow_native=False):
        super().__init__(message)
        self.allow_native = allow_native


def _error_code(pdfium, exc):
    code = getattr(exc, "err_code", None)
    return code if code is not None else pdfium.raw.FPDF_GetLastError()


def _open_saved_pdf(pdfium, path, resources):
    try:
        return pdfium.PdfDocument(path)
    except pdfium.PdfiumError as direct:
        code = _error_code(pdfium, direct)
        detail = f"저장 경로 열기 실패 (PDFium {code}): {direct}"
        if code == 4:
            raise PdfOpenError(f"PDF를 열려면 비밀번호가 필요합니다. {detail}") from direct
        if code not in (2, 3):
            raise PdfOpenError(detail) from direct

    # Use the same stored file. PDFium may request more bytes while rendering.
    try:
        stream = resources.enter_context(path.open("rb"))
        size = stream.seek(0, 2)
        stream.seek(0)
        header = b"%PDF-" in stream.read(1024)
        stream.seek(0)
        return pdfium.PdfDocument(stream, autoclose=False)
    except OSError as exc:
        raise PdfOpenError(f"{detail} / Python 파일 읽기 실패 ({type(exc).__name__}, "
                           f"OS 코드 {getattr(exc, 'winerror', None) or exc.errno})") from exc
    except pdfium.PdfiumError as exc:
        marker = "있음" if header else "없음"
        raise PdfOpenError(f"{detail} / 저장본 스트림 열기 실패 (PDFium {_error_code(pdfium, exc)}): {exc} "
                           f"/ 읽은 파일 크기 {size}바이트, 처음 1024바이트에 PDF 헤더 {marker}",
                           allow_native=_error_code(pdfium, exc) in (2, 3)) from exc


@contextmanager
def open_pdf(path):
    try:
        import pypdfium2 as pdfium
    except (ImportError, OSError) as exc:
        raise PdfReaderUnavailable("pypdfium2 모듈을 불러올 수 없습니다.") from exc
    with ExitStack() as resources:
        with PDFIUM_LOCK:
            document = _open_saved_pdf(pdfium, Path(path), resources)
        try:
            yield document
        finally:
            with PDFIUM_LOCK:
                document.close()


def render_page_image(page):
    """Caller holds PDFIUM_LOCK while using the page."""
    width, height = page.get_size()
    scale = min(2.0, 3200 / max(width, height, 1))
    with closing(page.render(scale=scale, draw_annots=True)) as bitmap:
        return bitmap.to_pil().copy()


def main():
    parser = argparse.ArgumentParser(description="서버에 저장된 PDF를 열어 페이지별 PNG를 확인합니다.")
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--first-page", action="store_true")
    args = parser.parse_args()
    stage = "PDF 열기"
    try:
        with open_pdf(args.pdf) as document:
            with PDFIUM_LOCK:
                document.init_forms()
                total = len(document)
                if total == 0:
                    raise ValueError("페이지가 없는 PDF입니다.")
            count = 1 if args.first_page else total
            stage = "출력 폴더 생성"
            args.output.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix="pdf-", dir=args.output))
            print(folder.resolve(), flush=True)
            for index in range(count):
                stage = f"{index + 1}쪽 이미지 변환"
                with PDFIUM_LOCK, closing(document[index]) as page:
                    image = render_page_image(page)
                stage = f"{index + 1}쪽 PNG 저장"
                with image:
                    image.save(folder / f"page-{index + 1}.png", format="PNG")
        print(f"PNG 저장 완료 ({count}/{total}쪽)")
    except Exception as exc:
        parser.exit(1, f"{stage} 실패 ({type(exc).__name__}): {exc}\n")


if __name__ == "__main__":
    main()
