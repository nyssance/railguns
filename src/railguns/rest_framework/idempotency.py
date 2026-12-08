"""幂等的写入, 按 IETF 的 Idempotency-Key 草案 (draft-ietf-httpapi-idempotency-key-header).

客户端在 POST 上带 Idempotency-Key 头, 网络超时或重复点击时用同一个键重试, 数据只写一次:

- 第一次: 照常处理, ninja 渲染出的响应 (状态码, 字节, 响应头和 cookie)
  连同请求的指纹 (方法, 带查询参数的路径, 请求体) 存下来, 按用户隔离.
- 同一个键, 同样的请求: 直接返回存下的响应 (原来的响应头和 cookie), 不再处理.
- 同一个键, 不同的请求: 422.
- 同一个键的第一次请求还没处理完: 409.

资源接口的创建动作自动支持, 不用声明. 业务接口写在路由的装饰器下面, 和 ninja 的 @paginate 一样:

    @router.post("/orders", response={201: Order})
    @idempotent
    def create_order(request, data: OrderInput):
        return services.create_order(actor(request), data)

只用在 railguns 的 API 和 Router 上: 存下响应的是它们给写的接口包的事务 (endpoints.atomic).

约定:

- 键要登录才能用: 键按用户隔离, 未登录的请求带了键是 401. 重放之前照常认证; 资源接口还先检查请求级的权限.
- 写的请求整个在一个数据库事务里 (见 endpoints.atomic), 存下的是 ninja 最后渲染的响应. 所以业务函数之后还可以
  接着处理 (比如签发令牌). 键和这次请求写入的数据一起提交; 请求失败 (>= 400) 时全部回滚, 什么都不留下,
  同一个键可以重试. 数据库以外的副作用 (缓存, 短信) 不随事务回滚, 和不带键时一样.
- 键在 router.db_for_write(IdempotencyKey) 的库. 锁, 占位的行和存下的响应都在这个库的请求事务里,
  占位的行 (状态码 0) 只在提交前被写上响应, 不会单独提交. 有多个库时这个库最后提交, 见 endpoints.atomic.
- 键保留 24 小时 (TTL). 过期的键当作没用过; 定时运行 manage.py clearidempotencykeys 删掉过期的行.
"""

import hashlib
from datetime import timedelta
from functools import wraps
from typing import Any
from weakref import WeakSet
lazy from collections.abc import Callable

from django.db import IntegrityError, connections, router
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja.utils import contribute_operation_callback
lazy from ninja.operation import Operation

lazy from railguns.models import IdempotencyKey  # 模型在应用注册好之后才能导入, 用到时才导入

from .errors import BusinessError, Conflict, NotAuthenticated
from .permissions import get_user_id

HEADER = "Idempotency-Key"
TTL = timedelta(hours=24)
MAX_LENGTH = 255
# 接口文档里的请求头参数
PARAMETER = {
    "name": HEADER,
    "in": "header",
    "required": False,
    "description": "幂等键. 重试时带同一个值, 只处理一次; 24 小时内有效",
    "schema": {"type": "string", "maxLength": MAX_LENGTH},
}


class KeyReusedError(BusinessError):
    """同一个键已经用于另一个请求."""

    status_code = 422
    code = "idempotency_key_reused"


def in_use() -> Conflict:
    """同一个键的请求正在处理.

    Returns:
        409 的业务错误.

    """
    return Conflict("使用这个 Idempotency-Key 的请求还在处理中。", "idempotency_key_in_use")


def parse(value: str) -> str:
    """头的值. 草案里它是结构化字段的字符串 ("..."), 也接受不带引号的写法.

    Returns:
        去掉引号的键.

    Raises:
        BusinessError: 键不是 1 到 MAX_LENGTH 个可见的 ASCII 字符 (400).

    """
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if not value or len(value) > MAX_LENGTH or not value.isascii() or not value.isprintable():
        msg = f"Idempotency-Key 必须是 1 到 {MAX_LENGTH} 个可见的 ASCII 字符。"
        raise BusinessError(msg, "invalid_idempotency_key")
    return value


class Claim:
    """一个带了幂等键的请求: 谁, 哪个键, 请求的指纹."""

    def __init__(self, request: HttpRequest) -> None:
        """从请求里取出用户, 键和指纹 (方法, 带查询参数的路径, 请求体).

        Raises:
            NotAuthenticated: 没有登录 (401).

        """
        user_id = get_user_id(request)
        if user_id is None:
            msg = "使用 Idempotency-Key 需要登录。"
            raise NotAuthenticated(msg)
        self.user_id = int(user_id)
        self.key = parse(request.headers[HEADER])
        digest = hashlib.sha256(f"{request.method}\n{request.get_full_path()}\n".encode())
        digest.update(request.body or b"")
        self.fingerprint = digest.hexdigest()

    def begin(self) -> HttpResponse | None:
        """在写的事务里检查键: 存下的响应, 或者占住这个键 (状态码 0 的行, 提交前由 store 写上响应).

        1. 试着拿这个键的事务级咨询锁. 拿不到说明同一个键的请求正在处理: 409. 锁随事务结束释放, 进程崩溃也一样
        2. 键用过并且没过期: 指纹不同是 422, 相同就返回存下的响应
        3. 插入键. 万一两个事务都走到这一步, 唯一约束让后插入的那个失败, 整个事务回滚

        Returns:
            存下的响应, 第一次时是 None.

        Raises:
            in_use: 同一个键的请求正在处理 (409).
            KeyReusedError: 键已经用于另一个请求 (422).

        """
        alias = router.db_for_write(IdempotencyKey)
        with connections[alias].cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [f"{self.user_id}:{self.key}"])
            if not cursor.fetchone()[0]:
                raise in_use()
        keys = IdempotencyKey.objects.using(alias)
        found = keys.filter(user_id=self.user_id, key=self.key).first()
        if found is not None and found.created_time < timezone.now() - TTL:
            found.delete()
            found = None
        if found is not None:
            if found.fingerprint != self.fingerprint:
                msg = "这个 Idempotency-Key 已经用于另一个请求。"
                raise KeyReusedError(msg)
            response = HttpResponse(bytes(found.body), status=found.status_code, headers=found.headers["headers"])
            for cookie in found.headers["cookies"]:
                response.cookies.load(cookie)
            return response
        try:
            keys.create(user_id=self.user_id, key=self.key, fingerprint=self.fingerprint, status_code=0, body=b"")
        except IntegrityError as exc:
            raise in_use() from exc
        return None


VIEWS: WeakSet[Callable] = WeakSet()  # 支持幂等键的处理函数: endpoints.atomic 给它们存响应


def document(operation: Operation) -> None:
    """接口定义里多一个请求头参数."""
    extra = operation.openapi_extra or {}
    operation.openapi_extra = {**extra, "parameters": [*extra.get("parameters", []), dict(PARAMETER)]}


def idempotent(view: Callable[..., Any]) -> Callable[..., Any]:
    """业务接口支持 Idempotency-Key: 带键时先检查键 (replay), 存下的响应直接返回. 写在路由的装饰器下面.

    Returns:
        包装后的处理函数.

    """

    @wraps(view)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        if (replayed := replay(request)) is not None:
            return replayed
        return view(request, *args, **kwargs)

    VIEWS.add(wrapper)
    contribute_operation_callback(wrapper, document)
    return wrapper


def replay(request: HttpRequest) -> HttpResponse | None:
    """带键时检查键, 返回存下的响应或者占住键; 不带键时是 None. 处理函数在认证和请求级的权限检查之后调用.

    重放不执行处理函数, 所以对象级的权限检查不会再做.

    Returns:
        存下的响应, 或者 None (照常处理).

    """
    return Claim(request).begin() if HEADER in request.headers else None


def store(request: HttpRequest, response: HttpResponse) -> None:
    """带键并且成功 (< 400) 时, 把 ninja 最后渲染的响应 (状态码, 字节, 响应头和 cookie) 写到 begin 占住的行.

    和写入在同一个事务里.
    """
    if HEADER not in request.headers or response.status_code >= 400:
        return
    claim = Claim(request)
    keys = IdempotencyKey.objects.using(router.db_for_write(IdempotencyKey))
    keys.filter(user_id=claim.user_id, key=claim.key, status_code=0).update(
        status_code=response.status_code,
        body=response.content,
        headers={
            "headers": dict(response.headers),
            "cookies": [morsel.OutputString() for morsel in response.cookies.values()],
        },
    )
