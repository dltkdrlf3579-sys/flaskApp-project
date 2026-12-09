"""Open a saved PDF by path and render its pages on the VM."""
import argparse
from contextlib import closing, contextmanager
from pathlib import Path
import tempfile
import threading


PDFIUM_LOCK = threading.Lock()


class PdfReaderUnavailable(Exception):
    pass


@contextmanager
def open_pdf(path):
    try:
        import pypdfium2 as pdfium
    except (ImportError, OSError) as exc:
        raise PdfReaderUnavailable("pypdfium2 모듈을 불러올 수 없습니다.") from exc
    with PDFIUM_LOCK:
        document = pdfium.PdfDocument(Path(path))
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
