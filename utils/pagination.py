"""Pagination metadata shared by portal list views."""


class Pagination:
    def __init__(self, page: int, per_page: int, total_count: int) -> None:
        self.page = page
        self.per_page = per_page
        self.total_count = total_count
        self.pages = (total_count + per_page - 1) // per_page if total_count > 0 else 1
        self.has_prev = page > 1
        self.prev_num = page - 1 if self.has_prev else None
        self.has_next = page < self.pages
        self.next_num = page + 1 if self.has_next else None

    def _window(self, size):
        start = ((self.page - 1) // size) * size + 1
        return start, min(start + size - 1, self.pages)

    def iter_pages(self, window_size: int = 10):
        start, end = self._window(window_size)
        yield from range(start, end + 1)

    def get_window_info(self, window_size: int = 10):
        start, end = self._window(window_size)
        return {
            "start": start,
            "end": end,
            "has_prev_window": start > 1,
            "has_next_window": end < self.pages,
            "prev_window_start": max(1, start - window_size),
            "next_window_start": min(end + 1, self.pages),
        }
