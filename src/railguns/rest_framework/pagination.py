"""分页: ninja 的分页类 (PaginationBase). railguns 让它成为 @paginate 的默认 (apps.py), 资源接口的列表也用它.

    @router.get("/sections", response=list[Section])
    @paginate
    def sections(request):
        return services.sections()  # QuerySet 或序列, Django 的 Paginator 在 SQL 里计数和切片

响应是 {"count", "next", "previous", "results"}, 接口定义里叫 SectionPage (railguns 的 Router 起的名字).
查询参数 page (从 1 开始) 和 page_size: page_size 不是正整数时用默认值, 超过上限时取上限;
页码不是正整数或者超出最后一页时 404. 两个参数都不会是 422.
"""

from typing import Annotated, Any

from django.conf import settings
from django.core.paginator import InvalidPage, Paginator
from django.utils.http import urlencode
from ninja import Field
from ninja.pagination import PaginationBase
from pydantic import BaseModel, BeforeValidator
lazy from django.db.models import QuerySet
lazy from django.http import HttpRequest

from .errors import NotFound

PAGE_SIZE = getattr(settings, "REST_FRAMEWORK", {}).get("PAGE_SIZE") or 20
MAX_PAGE_SIZE = 1000
INVALID_PAGE = "无效页面。"


def number(value: object) -> int:
    """页码. 不是数字时是 0, 分页时 404.

    Returns:
        页码.

    """
    try:
        return int(str(value))
    except ValueError:
        return 0


def size(value: object) -> int:
    """每页条数. 不是正整数时用默认值, 超过上限时取上限.

    Returns:
        每页条数.

    """
    try:
        size = int(str(value))
    except ValueError:
        return PAGE_SIZE
    return min(size, MAX_PAGE_SIZE) if size > 0 else PAGE_SIZE


class Page(BaseModel):
    """列表的响应. 每个列表的响应是它的子类, results 是那个列表的类型 (generics.paged)."""

    count: int
    next: str | None
    previous: str | None
    results: list[Any]


class PageInput(PaginationBase.Input):
    """分页的查询参数. 接口定义里写上下限, 校验时不按它报错: 页码无效是 404, 每页条数取默认值或上限."""

    page: Annotated[
        int, BeforeValidator(number), Field(description="页码, 从 1 开始", json_schema_extra={"minimum": 1})
    ] = 1
    page_size: Annotated[
        int,
        BeforeValidator(size),
        Field(description="每页条数", json_schema_extra={"minimum": 1, "maximum": MAX_PAGE_SIZE}),
    ] = PAGE_SIZE


class Pagination(PaginationBase):
    """page 和 page_size, Django 的 Paginator."""

    Input = PageInput  # 接口定义里叫 PageInput, 而不是 ninja 的 Input
    Output = Page
    items_attribute = "results"

    def paginate_queryset(self, queryset: QuerySet, pagination: PageInput, request: HttpRequest, **params: Any) -> Any:
        """这一页. 没有行时第一页不算超出.

        Returns:
            {"count", "next", "previous", "results"}.

        Raises:
            NotFound: 页码无效或者超出最后一页, 404.

        """
        paginator = Paginator(queryset, pagination.page_size)
        try:
            page = paginator.page(pagination.page)
        except InvalidPage as exc:
            raise NotFound(INVALID_PAGE) from exc
        return {
            "count": paginator.count,
            "next": link(request, page.number + 1, paginator.num_pages),
            "previous": link(request, page.number - 1, paginator.num_pages),
            "results": list(page),
        }


def link(request: HttpRequest, number: int, last: int) -> str | None:
    """第 number 页的绝对地址, 其余查询参数不变 (和 DRF 一样按名字排序). 第一页不带 page.

    Returns:
        地址, 不在 1 到 last 之间时为 None.

    """
    if not 1 <= number <= last:
        return None
    query = request.GET.copy()
    query.pop("page", None)
    if number != 1:
        query["page"] = str(number)
    url = request.build_absolute_uri(request.path)
    return f"{url}?{urlencode(sorted(query.lists()), doseq=True)}" if query else url
