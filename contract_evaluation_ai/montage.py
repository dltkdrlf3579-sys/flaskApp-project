"""Page selection only. Never pass thumbnails or model descriptions into evidence."""
from collections import deque
from concurrent.futures import wait
from contextvars import copy_context
from io import BytesIO
import logging
import re
from threading import BoundedSemaphore

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .run_store import RunOwnershipLost, check_cancelled


SECTION = "CONTRACT_TEXT_EXTRACTOR"
GROUPS = {
    "training": ({"EHS-13", "EHS-14", "EHS-15"}, "2x2",
                 "교육 명단·일지·분할교육 날짜와 시간·서명·시험 채점·현장 맞춤 교안·특별교육 호수"),
    "inspection": ({"EHS-10", "EHS-11"}, "2x2",
                   "점검자·일자·점검 내용·결재·위임·지적사항 및 조치결과"),
    "risk": ({"EHS-09"}, "3x3",
             "교육·규정·사전조사·공정별 참여·평가표·위험요인·대책·개선사진·점검·전파·하도사"),
    "emergency": ({"EHS-20", "EHS-21"}, "3x3",
                  "시나리오·훈련 실시 및 참석 서명·사진·역할·사후 평가 및 개선·비상연락망과 연락처 표"),
}
_RENDER = BoundedSemaphore(3)


def plan(config, routes):
    if config.get(SECTION, "image_montage_mode", fallback="off").strip().lower() != "auto":
        return None
    for kind, (keys, default, focus) in GROUPS.items():
        if routes and routes <= keys and routes != {"EHS-21"}:
            grid = config.get(SECTION, kind + "_grid", fallback=default).strip().lower().replace("×", "x")
            if grid in {"2x2", "3x2", "3x3"}:
                return tuple(map(int, grid.split("x"))), focus
    return None


def compose(pages, grid):
    columns, rows = grid
    width, height = 1920 // columns, 1920 // rows
    with _RENDER, Image.new("RGB", (width*columns, height*rows), "#e4e7ec") as canvas:
        draw = ImageDraw.Draw(canvas)
        try:
            font = ImageFont.truetype("arial.ttf", 32)
        except OSError:
            font = ImageFont.load_default()
        for index, page in enumerate(pages):
            check_cancelled()
            x, y = index % columns * width, index // columns * height
            draw.rectangle((x+2, y+2, x+width-3, y+44), fill="#18365c")
            draw.text((x+16, y+5), str(index+1), fill="white", font=font)
            with Image.open(page.path) as src, ImageOps.contain(
                    src, (width-8, height-52), Image.Resampling.LANCZOS) as small:
                canvas.paste(small, (x+(width-small.width)//2, y+46+(height-50-small.height)//2))
        with BytesIO() as buf:
            canvas.save(buf, "JPEG", quality=88)
            return buf.getvalue()


def select(reader, pages, spec):
    """Only skip explicit, complete, unambiguous decisions. Fail open to original reads."""
    grid, focus = spec
    try:
        check_cancelled()
        answer = reader.extractor.analysis_client.select_pages(
            compose(pages, grid), grid, len(pages), focus, reader._reserve_attempt)
        keep, skip = answer["keep"], answer["skip"]
        if (not isinstance(keep, list) or not keep or not isinstance(skip, list)
                or not all(type(i) is int for i in keep + skip)
                or sorted(keep + skip) != list(range(1, len(pages)+1))):
            raise ValueError("invalid tile partition")
        return set(skip)
    except RunOwnershipLost:
        raise
    except Exception as exc:
        logging.warning("계약평가 모아보기 선별 불가 (%s) · 원본 판독 전환", type(exc).__name__)
        return None


def screen(reader, units, pool, spec):
    """Parallel first pass, then feed the original requests back in document order."""
    if not spec:
        yield from units
        return
    grid, _ = spec
    size = grid[0] * grid[1]
    pending = deque()
    batch, pages = [], []
    timing = getattr(reader.extractor, "request_times", None)
    maximum = timing.image_window(reader.parallelism) if timing else reader.parallelism
    window = max(1, (maximum + size - 1) // size)

    def submit():
        future = None
        if len(pages) >= 4 and reader.calls + len(pages) < reader.extractor.max_api_calls:
            future = pool.submit(copy_context().run, select, reader, pages, spec)
        pending.append((batch, pages, future))

    def release():
        group, originals, future = pending.popleft()
        skip = future.result() if future else None
        if future:
            reader.montage_batches += 1
            reader.montage_fallbacks += int(skip is None)
            yield dict(kind="selection", grid="%dx%d" % grid, count=len(originals),
                       skipped=len(skip or ()), fallback=skip is None, status="ok",
                       text="", preview="", warning="", location=originals[0].location,
                       unit_key=originals[0].key + "-selection")
        excluded = {id(originals[i-1]) for i in (skip or ())}
        for unit in group:
            if id(unit) in excluded:
                unit.path.unlink(missing_ok=True)
                reader.montage_skipped += 1
                yield dict(unit_key=unit.key + "-screened", location=unit.location, kind="coverage",
                           status="ok", text="", preview=unit.preview, warning="")
            else:
                yield unit

    try:
        for unit in units:
            check_cancelled()
            # Only whole pages. Do not mix tiles, isolated spreadsheet photos or cached reads.
            if (not isinstance(unit, dict) and not unit.reference_only and
                    re.fullmatch(r"page-\d+-visual", unit.key) and
                    not reader.image_cache(unit).is_file()):
                pages.append(unit)
            batch.append(unit)
            if len(pages) == size or len(batch) >= 4*size:
                submit()
                batch, pages = [], []
                if len(pending) >= window:
                    yield from release()
        if batch:
            submit()
        while pending:
            yield from release()
    finally:
        remaining = [f for _, _, f in pending if f]
        for f in remaining:
            f.cancel()
        if remaining:
            wait(remaining)
        units.close()
