"""项目的接口入口 (django-ninja). 业务接口就是 ninja 的写法, railguns 只给默认值.

    from ninja.pagination import paginate
    from railguns.auth import required
    from railguns.endpoints import API, Router
    from railguns.rest_framework.idempotency import idempotent

    api = API()

    @api.viewset("/articles")             # 资源类: 接口定义里的 tag 默认是路径最后一段: articles
    class ArticleDetail(RetrieveAPI):
        model = Article

    @api.get("/titles", response=list[Title])
    @paginate                              # 默认是 railguns 的分页, 响应叫 TitlePage
    def titles(request):
        return services.titles()

    @api.get("/me", response=Me, auth=required)  # 读也要登录
    def me(request):
        return services.whoami(actor(request))

    @api.post("/articles/{pk}/publish", response=Published)
    @idempotent                            # 支持 Idempotency-Key
    def publish(request, pk: int, data: Publish):
        return services.publish(actor(request), pk, data)

    urlpatterns = [path("api/v1/", api.urls)]

每个应用可以有自己的 Router (资源类也用 viewset 注册), 由项目挂上去: api.add_router("", exams.router).

API 给的默认:
登录 (railguns.auth) 已经挂在 /auth 下: /auth/login, /auth/refresh, /auth/logout, /auth/logout-all.
云存储 (rest_framework.views) 也已经挂上: /download-url/{cloud}, /upload-params/{cloud}.
认证是 auth.default: 只认 railguns.auth 的访问令牌, 不查库. 不登录能读 (GET, HEAD, OPTIONS), 写要登录, 令牌无效是 401,
都在校验参数之前. 例外写 ninja 的 auth=: auth.required (读也要登录), auth.optional (写也不用登录).
API 和 Router 上写 (POST, PUT, PATCH, DELETE) 的请求整个在一个事务里, 包括响应的校验和渲染; 响应 >= 400 时全部回滚.
事务开在 default 上, 别的库第一次写的时候加入 (join), 见 atomic.
没写 operation_id 时是函数名转成的写法: upload_params -> UploadParams.

错误只有一种格式: {"code", "detail", "fields"}. 参数校验失败, HttpError, 404, 没有权限, 业务错误,
Django 的 ValidationError, 未处理的异常, 都是这一种. 未处理的异常记到 django.request 日志, 不管 DEBUG 是什么都是 500.
"""

from contextlib import ExitStack
from contextvars import ContextVar
from functools import partial, wraps
from threading import Thread, current_thread
from types import MappingProxyType
from typing import Any, get_args, override
lazy from collections.abc import Callable

from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import IntegrityError, connections, router, transaction
from django.db.transaction import TransactionManagementError
from django.http import Http404, HttpRequest, HttpResponse
from django.utils.log import log_response
from ninja import NinjaAPI
from ninja import Router as NinjaRouter
from ninja import Schema as NinjaSchema
from ninja.decorators import decorate_view
from ninja.errors import HttpError
from ninja.errors import ValidationError as NinjaValidationError
from ninja.openapi.schema import OpenAPISchema
from ninja.renderers import JSONRenderer
from ninja.utils import contribute_operation_callback
from pydantic import BaseModel
lazy from ninja.operation import Operation

lazy from railguns.models import IdempotencyKey

from .rest_framework import idempotency
from .rest_framework.errors import BusinessError
from .rest_framework.pagination import Page
from .rest_framework.permissions import SAFE_METHODS
lazy from . import auth
lazy from .rest_framework import generics, views

# 状态码 -> code. 403 和 errors.PermissionDenied 一样是 permission_denied
CODES = {
    400: "bad_request",
    401: "not_authenticated",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    422: "validation",
    429: "rate_limited",
    500: "internal_error",
    501: "not_implemented",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "gateway_timeout",
}


class Renderer(JSONRenderer):
    """JSON, 中文不转义."""

    json_dumps_params = MappingProxyType({"ensure_ascii": False})


def loc(error: dict[str, Any]) -> list[str]:
    """错误的位置, 每一段都是字符串. 请求体去掉参数名: ["body", "data", "title"] -> ["body", "title"].

    Returns:
        位置.

    """
    parts = [str(part) for part in error["loc"]]
    return [parts[0], *parts[2:]] if parts[0] == "body" else parts


def default_tag(path: str) -> str | None:
    """资源类默认的 tag: 路径最后一个不是参数的段, /users/{user_id}/articles -> articles. 生成器也用它.

    Returns:
        tag, 没有这样的段时为 None.

    """
    segments = [part for part in path.split("/") if part and not part.startswith("{")]
    return segments[-1] if segments else None


def annotations(model: type[BaseModel]) -> list[Any]:
    """模型的字段和计算字段 (computed_field) 的类型, 见 API.check_names.

    Returns:
        类型.

    """
    return [info.annotation for info in model.model_fields.values()] + [
        info.return_type for info in model.model_computed_fields.values()
    ]


# 写的请求的事务: (ExitStack, 已经加入的库, 开它的线程, 请求开始前各个库的事务层数), 见 atomic 和 join.
# 请求之外是 None
REQUEST: ContextVar[tuple[ExitStack, list[str], Thread, dict[str, int]] | None] = ContextVar(
    "railguns_request", default=None
)


def join(alias: str) -> None:
    """这个库加入写的请求的事务 (每个请求一次), 随请求提交或回滚. 请求之外, 或者这个库已经加入时什么都不做.

    railguns 自己的写入 (资源类的保存, ShardModel, 登录的令牌) 都先调用它. 业务代码用不是 railguns 的方式
    写别的库时 (比如 .using(alias)) 自己先调用; 要在这个库上开自己的 atomic 时也先调用, 它就是请求事务里的保存点.
    请求开始前就开着的事务 (测试外层的事务, ATOMIC_REQUESTS) 比请求活得长, 照常加入, 是它里面的保存点.

    Raises:
        RuntimeError: 在请求之外的线程里调用 (那个线程有自己的连接, 写入不在请求的事务里),
            或者在业务代码自己开的 transaction.atomic(using=alias) 里调用 (请求的保存点会比它活得长, 不能加入).

    """
    active = REQUEST.get()
    if active is None:
        return
    if active[2] is not current_thread():
        msg = f"join({alias!r}) 只能在处理请求的线程里调用: 别的线程用自己的连接, 写入不在请求的事务里."
        raise RuntimeError(msg)
    if alias in active[1]:
        return
    if len(transaction.get_connection(alias).atomic_blocks) != active[3].get(alias, 0):
        msg = (
            f"join({alias!r}) 要在自己的 transaction.atomic(using={alias!r}) 之前调用: "
            "在已经开着的块里不能加入请求的事务."
        )
        raise RuntimeError(msg)
    active[0].enter_context(transaction.atomic(using=alias))
    active[1].append(alias)


def atomic(run: Callable[..., HttpResponse], *, idempotent: bool = False) -> Callable[..., HttpResponse]:
    """写的 Operation.run 在事务里: 参数, 处理函数, 响应的校验和渲染. 响应 >= 400 或者异常时全部回滚.

    请求开始时只开 default 的事务, 带幂等键时还有幂等键的库 (router.db_for_write(IdempotencyKey)), 它最先开, 最后提交.
    别的库 (路由, ShardModel 的分库, 刷新令牌的库) 在第一次写的时候加入 (join), 没写的库不取连接.
    先加入的后提交. 各库分别提交, 没有两阶段提交: 提交时一个库失败, 它和还没提交的 (包括幂等键的库) 回滚,
    先提交的库留下.
    所以存下的响应 (幂等键) 意味着别的库都已经提交; 反过来, 别的库提交了而幂等键的库失败时, 重试会再写一次.

    run 把异常转成了响应, 所以按状态码回滚. 成功的响应也检查加入的库: 有一个要回滚 (业务代码接住了数据库错误,
    没有保存点) 时全部回滚, 500. idempotent 时成功的响应在提交前存到幂等键.
    离开事务时的错误 (延迟检查的约束, 存响应失败) 和处理函数里的一样转成错误响应: 唯一约束 409 (violation), 其余 500.

    Returns:
        包装后的 run.

    """

    @wraps(run)
    def wrapper(request: HttpRequest, **kwargs: object) -> HttpResponse:
        keyed = idempotent and idempotency.HEADER in request.headers
        joined = list(dict.fromkeys((router.db_for_write(IdempotencyKey), "default") if keyed else ("default",)))
        # 请求开始前各个库的事务层数, 在开请求的事务之前取. 没用过的库不建连接
        opened = {c.alias: len(c.atomic_blocks) for c in connections.all(initialized_only=True)}
        try:
            with ExitStack() as stack:
                for alias in joined:
                    stack.enter_context(transaction.atomic(using=alias))
                token = REQUEST.set((stack, joined, current_thread(), opened))
                try:
                    response = run(request, **kwargs)
                    if response.status_code < 400 and any(transaction.get_rollback(using=alias) for alias in joined):
                        msg = f"请求的事务要回滚 ({joined}): 处理函数接住了数据库错误, 没有用保存点."
                        response = request.META["railguns.api"].on_exception(request, TransactionManagementError(msg))
                    if response.status_code >= 400:
                        for alias in joined:
                            transaction.set_rollback(True, using=alias)
                    elif idempotent:
                        idempotency.store(request, response)
                finally:
                    REQUEST.reset(token)
        except Exception as exc:  # 提交时的错误, 和 Operation.run 一样交给 API 的异常处理
            if (api := request.META.get("railguns.api")) is None:
                raise  # 处理之前就返回了 (比如 401), 没有写过: 回滚的错误交给 Django
            error = generics.violation(None, exc) if isinstance(exc, IntegrityError) else None
            return api.on_exception(request, error or exc)
        return response

    return wrapper


def page_name(operation: Operation) -> None:
    """@paginate 的响应在接口定义里叫 TitlePage (generics.paged, 和资源接口的列表一样), 不是 ninja 起的 PagedTitle."""
    for status, response in operation.response_models.items():
        field = getattr(response, "model_fields", {}).get("response")
        if field is not None and isinstance(field.annotation, type) and issubclass(field.annotation, Page):
            item = get_args(field.annotation.model_fields["results"].annotation)[0]
            schema = {"__annotations__": {"response": generics.paged(item)}}  # 和 ninja 包响应的写法一样
            operation.response_models[status] = type("NinjaResponseSchema", (NinjaSchema,), schema)


class Routes:
    """API 和 Router 共用的: 资源类用 viewset 注册."""

    api_operation: Callable[..., Callable]  # NinjaAPI 和 ninja.Router 的

    def viewset[T: type[generics.API]](self, path: str, **options: Any) -> Callable[[T], T]:
        """注册一个资源类: @api.viewset("/articles"). 权限写在类的 permissions 上.

        没写 tags, Router 也没有 tags 时, tag 是 default_tag(path).

        Returns:
            注册资源类的装饰器, 原样返回这个类.

        """

        def register(cls: T) -> T:
            if (tag := default_tag(path)) and getattr(self, "tags", None) is None:  # Router(tags=[...]) 优先
                options.setdefault("tags", [tag])
            cls.mount(self, path, **options)
            return cls

        return register


class Router(Routes, NinjaRouter):
    """ninja 的 Router, 注册时加上 railguns 的约定: 写的接口用 atomic 包住 ninja 的 run, 分页的响应换成 TPage.

    资源类用 viewset 注册. 一个应用的 Router 由项目挂到 API 上: api.add_router("/exams", exams.router).
    """

    @override
    def add_api_operation(self, path: str, methods: list[str], view_func: Callable[..., Any], **options: Any) -> None:
        if getattr(view_func, "_ninja_is_paginated", False):  # ninja 的 @paginate 做的标记
            contribute_operation_callback(view_func, page_name)
        super().add_api_operation(path, methods, view_func, **options)
        if not set(methods) <= set(SAFE_METHODS):
            decorate_view(partial(atomic, idempotent=view_func in idempotency.VIEWS))(view_func)


class Schema(OpenAPISchema):
    """接口定义: 认证让匿名用户通过这个接口的方法时 (AccessToken 的 anonymous), 登录是可选的, security 多一个 {}."""

    @override
    def operation_security(self, operation: Operation) -> list[dict[str, Any]] | None:
        security = super().operation_security(operation)
        callbacks = operation.auth_callbacks
        if security and any(set(operation.methods) <= getattr(c, "anonymous", frozenset()) for c in callbacks):
            security.append({})
        return security


class API(Routes, NinjaAPI):
    """项目的接口: 登录挂在 /auth, 云存储挂在根上, 默认不登录能读, 写要登录, 错误格式固定, 中文不转义."""

    def __init__(self, **options: Any) -> None:
        """参数和 NinjaAPI 一样, 只是 renderer 是固定的, auth 默认是 auth.default, default_router 是 railguns 的 Router.

        Raises:
            TypeError: 传了 renderer.

        """
        if "renderer" in options:
            msg = "响应是固定的 JSON (中文不转义), 不接受 renderer."
            raise TypeError(msg)
        options.setdefault("auth", auth.default)
        options.setdefault("default_router", Router())
        super().__init__(renderer=Renderer(), **options)
        self.add_router("/auth", auth.router)
        self.add_router("", views.router)

    @override
    def get_openapi_schema(self, *, path_prefix: str | None = None, path_params: dict | None = None) -> OpenAPISchema:
        """接口定义, 用 Schema 标出可选的登录.

        Returns:
            接口定义.

        """
        if path_prefix is None:
            path_prefix = self.get_root_path(path_params or {})
        return Schema(self, path_prefix)

    @override
    def get_openapi_operation_id(self, operation: Operation) -> str:
        """没写 operation_id 时: 函数名转成的写法, upload_params -> UploadParams.

        Returns:
            接口名.

        """
        name = getattr(operation.view_func, "__name__", "")  # 处理函数总是有名字, 只是类型上是 Callable
        return "".join(part.capitalize() for part in name.split("_"))

    @property
    @override
    def urls(self) -> tuple[list, str, str]:
        """URL 配置和 ninja 的一样, 先检查接口定义里的名字 (check_names): 项目的 urls.py 用到它, 启动就报错.

        Returns:
            Django 的 URL 配置.

        """
        urls = super().urls
        self.check_names()
        return urls

    @override
    def create_temporal_response(self, request: HttpRequest) -> HttpResponse:
        """Ninja 在每个接口处理之前调用: 记下请求所在的 API, 离开事务时的错误由它转成响应 (见 atomic).

        Returns:
            ninja 的临时响应.

        """
        request.META["railguns.api"] = self  # 和 WSGI 的 environ 一样, 带前缀的键
        return super().create_temporal_response(request)

    def check_names(self) -> None:
        """接口定义的 components/schemas 按类名合并 (ninja 后来的覆盖先前的), 所以一个名字只能是一个类.

        看每个接口的参数, 请求体和响应 (包括显式传的 response) 里的模型, 和它们的字段 (包括计算字段的返回类型)
        里嵌套的模型.

        Raises:
            ImproperlyConfigured: 两个不同的类同名, 报出两个类.

        """
        found: dict[str, type] = {}
        hints = [
            hint
            for bound in self._get_bound_routers()
            for view in bound.path_operations.values()
            for operation in view.operations
            for wrapper in (*operation.models, *operation.response_models.values())
            if isinstance(wrapper, type) and issubclass(wrapper, BaseModel)
            for hint in annotations(wrapper)
        ]
        while hints:
            hint = hints.pop()
            hints.extend(get_args(hint))
            if not (isinstance(hint, type) and issubclass(hint, BaseModel)) or found.get(hint.__name__) is hint:
                continue
            if (other := found.setdefault(hint.__name__, hint)) is not hint:
                msg = (
                    f"{hint.__module__}.{hint.__qualname__} 和 {other.__module__}.{other.__qualname__} "
                    f"在接口定义里同名 ({hint.__name__}), 改一个类名."
                )
                raise ImproperlyConfigured(msg)
            hints.extend(annotations(hint))

    @override
    def set_default_exception_handlers(self) -> None:
        """每种异常都转成固定的错误格式. NinjaAPI 在 __init__ 里调用."""
        handlers: dict[type[Exception], Callable[[HttpRequest, Any], HttpResponse]] = {
            Exception: self.internal_error,
            NinjaValidationError: self.validation_error,
            HttpError: self.http_error,
            Http404: lambda request, _: self.error(request, 404, "not_found", "未找到。"),
            PermissionDenied: lambda request, exc: self.error(
                request, 403, "permission_denied", str(exc) or "您没有执行该操作的权限。"
            ),
            BusinessError: self.business_error,
            ValidationError: lambda request, exc: self.business_error(request, BusinessError.from_validation(exc)),
        }
        for exc_class, handler in handlers.items():
            self.add_exception_handler(exc_class, handler)

    def error(
        self, request: HttpRequest, status: int, code: str, detail: str, fields: list[dict] | None = None
    ) -> HttpResponse:
        """固定格式的错误响应. fields 只在有字段错误时出现.

        Returns:
            响应.

        """
        body: dict[str, Any] = {"code": code, "detail": detail}
        if fields:
            body["fields"] = fields
        return self.create_response(request, body, status=status)

    def validation_error(self, request: HttpRequest, exc: NinjaValidationError) -> HttpResponse:
        """参数或请求体校验失败: 422, 每一条错误在 fields 里.

        Returns:
            响应.

        """
        fields = [{"loc": loc(error), "msg": error["msg"], "type": error["type"]} for error in exc.errors]
        return self.error(request, 422, "validation", "Request validation failed", fields)

    def http_error(self, request: HttpRequest, exc: HttpError) -> HttpResponse:
        """HttpError 和它的子类: 状态码对应的 code.

        Returns:
            响应.

        """
        return self.error(request, exc.status_code, CODES.get(exc.status_code, "http_error"), str(exc))

    def business_error(self, request: HttpRequest, exc: BusinessError) -> HttpResponse:
        """业务错误: 它自己的状态码, code, detail 和 fields.

        Returns:
            响应.

        """
        return self.error(request, exc.status_code, exc.code, exc.detail, exc.fields)

    def internal_error(self, request: HttpRequest, exc: Exception) -> HttpResponse:
        """未处理的异常: 带着调用栈记到 django.request 日志 (管理员告警邮件走的就是这个日志), 500.

        用 Django 自己记 500 的函数, 它给响应做了标记, Django 不会再记一条没有调用栈的.

        Returns:
            响应.

        """
        response = self.error(request, 500, "internal_error", "Internal Server Error")
        log_response("Internal Server Error: %s", request.path, response=response, request=request, exception=exc)
        return response
