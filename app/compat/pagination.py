import math

from fastapi import Query, Response


class PaginationParams:
    def __init__(
        self,
        page: int = Query(default=1, ge=1),
        limit: int = Query(default=10, ge=1, le=100),
    ) -> None:
        self.page = page
        self.limit = limit

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


def set_pagination_headers(
    response: Response, page: int, limit: int, total_items: int
) -> None:
    page_count = max(1, math.ceil(total_items / limit)) if total_items > 0 else 0
    response.headers["X-Pagination-Page"] = str(page)
    response.headers["X-Pagination-Limit"] = str(limit)
    response.headers["X-Pagination-Page-Count"] = str(page_count)
    response.headers["X-Pagination-Item-Count"] = str(total_items)
