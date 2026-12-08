"""登录: 用户名和密码换一对令牌, 刷新, 登出, 登出所有设备.

railguns.endpoints.API 自己把 router 挂在 /auth: /auth/login, /auth/refresh, /auth/logout, /auth/logout-all.
router 是 railguns 的 Router: 和别的写一样整个请求在一个事务里, 包括响应的渲染 (见 endpoints.atomic).

接口的认证 (ninja 的 auth=) 是这里的三个访问令牌, 令牌无效或过期总是 401, 在校验参数之前:

    default    API 的默认: 不带令牌时读 (GET, HEAD, OPTIONS) 是匿名用户, 写是 401
    required   要登录, 读也是: @router.get("/me", response=Me, auth=required)
    optional   不登录也行, 写也是: @router.post("/users", response={201: Session}, auth=optional)

令牌是 JWT (PyJWT, HS256, 密钥是 SECRET_KEY), 声明和 simplejwt 一样: token_type, exp, iat, jti, user_id.
访问令牌不存库, 活到自己过期 (ACCESS_TTL). 刷新令牌每个都有一行 (RefreshToken), 只能用一次:
刷新时删掉旧的, 写入新的. 登出删掉这一行, 登出所有设备删掉这个用户的所有行.
登录响应里的用户资料由项目在配置里指定: RAILGUNS_LOGIN_PROFILE = "项目.模块.函数", 见 profile_function.
注册这类接口之后直接是登录状态时用 session(user).
"""

import datetime as dt
import uuid
from functools import cache
from typing import Any, get_type_hints, override
lazy from collections.abc import Callable, Iterable

import jwt
from django import db
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django.utils.module_loading import import_string
from ninja.security import HttpBearer
from pydantic import BaseModel, TypeAdapter, create_model
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.http import HttpRequest

from railguns.django.db._introspect import default_manager
from railguns.endpoints import Router, join
from railguns.rest_framework.errors import NotAuthenticated
from railguns.rest_framework.permissions import SAFE_METHODS, get_user_id
lazy from railguns.models import RefreshToken

ACCESS_TTL = 300
REFRESH_TTL = 86400
CLAIMS = ["token_type", "exp", "iat", "jti", "user_id"]


class Credentials(BaseModel):
    """登录的请求体."""

    username: str
    password: str


class Refresh(BaseModel):
    """刷新和登出的请求体."""

    refresh: str


class TokenPair(BaseModel):
    """一对令牌: 访问令牌和刷新令牌."""

    access: str
    refresh: str


class Done(BaseModel):
    """登出的响应."""

    ok: bool = True


# token 和 access 相同, 给旧客户端. Any: create_model 的字段定义, 值是 (类型, 默认值)
TOKEN_FIELDS: dict[str, Any] = {"token": (str, ...), "access": (str, ...), "refresh": (str, ...)}


def encode(user_id: str, token_type: str, ttl: int) -> tuple[str, dict]:
    """签一个令牌.

    Returns:
        (令牌, 它的声明).

    """
    now = timezone.now()
    claims = {
        "token_type": token_type,
        "exp": now + dt.timedelta(seconds=ttl),
        "iat": now,
        "jti": uuid.uuid4().hex,
        "user_id": user_id,
    }
    return jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256"), claims


def decode(token: str, token_type: str) -> dict:
    """验证令牌: 签名, 过期时间, 声明齐全, 类型是 token_type.

    Returns:
        令牌的声明.

    Raises:
        NotAuthenticated: 令牌无效, 过期, 或者类型不对 (401).

    """
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"], options={"require": CLAIMS})
    except jwt.InvalidTokenError as exc:
        msg = "Invalid token"
        raise NotAuthenticated(msg) from exc
    if claims["token_type"] != token_type:
        msg = "Invalid token"
        raise NotAuthenticated(msg)
    return claims


def tokens() -> str:
    """刷新令牌的库 (router.db_for_write(RefreshToken)), 先加入请求的事务 (endpoints.join).

    Returns:
        库的别名.

    """
    alias = db.router.db_for_write(RefreshToken)
    join(alias)
    return alias


def lock(user_id: object) -> None:
    """这个用户的事务级咨询锁, 随事务结束释放 (写法和 idempotency 一样). 登录, 刷新和登出所有设备都先拿它.

    锁和刷新令牌在同一个库 (router.db_for_write(RefreshToken)), 在请求的事务里 (endpoints.atomic).

    否则在 READ COMMITTED 下, 登出所有设备的 DELETE 会等刷新删掉的旧行,
    却看不到刷新新插入的那一行, 留下一个有效的刷新令牌.
    """
    with db.connections[tokens()].cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"railguns.refresh:{user_id}"])


def issue(user_id: str) -> TokenPair:
    """签发一对令牌, 刷新令牌记一行. 调用方负责事务, 并且已经拿到这个用户的锁 (lock).

    Returns:
        一对令牌.

    """
    access, _ = encode(user_id, "access", ACCESS_TTL)
    refresh, claims = encode(user_id, "refresh", REFRESH_TTL)
    RefreshToken.objects.create(jti=claims["jti"], user_id=int(user_id), expiry=claims["exp"])
    return TokenPair(access=access, refresh=refresh)


@cache
def profile_function() -> tuple[Callable[[AbstractBaseUser], object], type[BaseModel]] | tuple[None, None]:
    """(函数, 它的返回类型). 由项目在配置里指定: RAILGUNS_LOGIN_PROFILE = "项目.模块.函数". 没有配置时是 (None, None).

    函数的返回类型必须是 Pydantic 模型: 登录的响应类型由它生成, 客户端才有每个字段的类型.

    Returns:
        (函数, 它的返回类型), 没有配置时是 (None, None).

    Raises:
        ImproperlyConfigured: 函数没有声明返回类型, 返回类型不是 Pydantic 模型, 或者有令牌的字段.

    """
    path = getattr(settings, "RAILGUNS_LOGIN_PROFILE", None)
    if not path:
        return None, None
    function = import_string(path)
    returns = get_type_hints(function).get("return")
    if not (isinstance(returns, type) and issubclass(returns, BaseModel)):
        msg = (
            f"RAILGUNS_LOGIN_PROFILE 指定的 {path} 必须声明返回类型, 并且是 Pydantic 模型: "
            "def profile(user) -> Profile."
        )
        raise ImproperlyConfigured(msg)
    if clash := set(returns.model_fields) & set(TOKEN_FIELDS):
        msg = f"{path} 的返回类型 {returns.__name__} 不能有令牌的字段: {sorted(clash)}."
        raise ImproperlyConfigured(msg)
    return function, returns


@cache
def login_result() -> type[BaseModel]:
    """登录的响应类型: 项目的用户资料的字段, 再加 token, access, refresh, 都在同一层. 没有配置资料时只有令牌.

    Returns:
        生成的 Pydantic 模型.

    """
    _, profile = profile_function()
    return create_model("LoginResult", __base__=profile or BaseModel, __module__=__name__, **TOKEN_FIELDS)


def session(user: AbstractBaseUser) -> dict:
    """用户资料加令牌, 就是登录的响应. 注册这类接口之后直接是登录状态时也用它. 顺便删掉这个用户过期的刷新令牌.

    Returns:
        用户资料的字段和令牌.

    """
    function, profile = profile_function()
    fields = {}
    if function is not None and profile is not None:
        adapter = TypeAdapter(profile)
        fields = adapter.dump_python(adapter.validate_python(function(user), from_attributes=True))
    # 写的请求里已经在事务里, 不加保存点; 在请求之外调用时自己开一个事务, 锁才有效
    with transaction.atomic(using=tokens(), savepoint=False):
        lock(user.pk)
        RefreshToken.objects.filter(user_id=user.pk, expiry__lte=timezone.now()).delete()
        pair = issue(str(user.pk))
    return {**fields, "token": pair.access, "access": pair.access, "refresh": pair.refresh}


class TokenUser:
    """访问令牌里的用户, 不查库. 只有 id: 用户的其他信息要的时候用 get_user 查."""

    is_authenticated = True
    is_anonymous = False

    def __init__(self, claims: dict) -> None:
        """claims: 访问令牌的声明."""
        self.claims = claims
        self.id = self.pk = claims["user_id"]

    @override
    def __str__(self) -> str:
        return f"TokenUser {self.pk}"


class AccessToken(HttpBearer):
    """请求头里的访问令牌: 有效时是 TokenUser, 无效或过期是 401.

    没有令牌时: 请求方法在 anonymous 里是匿名用户 (request.user 也是, 登录只认令牌, 不认会话),
    否则交给下一个认证, 都没通过是 401. 接口定义里 anonymous 包括这个接口的方法时, 登录是可选的 (endpoints.Schema).
    """

    def __init__(self, anonymous: Iterable[str] = ()) -> None:
        """anonymous: 不带令牌也能通过的请求方法."""
        super().__init__()
        self.anonymous = frozenset(anonymous)

    @override
    def __call__(self, request: HttpRequest) -> TokenUser | AnonymousUser | None:
        user = super().__call__(request)
        if user is None and request.method in self.anonymous:
            user = request.user = AnonymousUser()
        return user

    @override
    def authenticate(self, request: HttpRequest, token: str) -> TokenUser:
        user = TokenUser(decode(token, "access"))
        request.user = user  # get_user 要的时候换成库里的用户
        return user


def current_user_id(request: HttpRequest) -> str:
    """登出要访问令牌.

    Returns:
        用户 id.

    Raises:
        NotAuthenticated: 没有登录 (401).

    """
    user_id = get_user_id(request)
    if user_id is None:
        msg = "Unauthorized"
        raise NotAuthenticated(msg)
    return user_id


def active_user(user_id: object) -> AbstractBaseUser:
    """用户 id 对应的用户: 库里存在并且启用. 当前用户的规则只有这一处, 接口和 Actor 都用它.

    Returns:
        用户.

    Raises:
        NotAuthenticated: 用户已删除或停用 (401).

    """
    user = default_manager(get_user_model()).filter(pk=user_id, is_active=True).first()
    if user is None:
        msg = "用户不存在或已停用。"
        raise NotAuthenticated(msg)
    return user


def get_user(request: HttpRequest) -> AbstractBaseUser | AnonymousUser:
    """请求的当前用户 (active_user), 每个请求只查一次库: 查到的存在 request.user. 未登录是 AnonymousUser.

    后台的登录会话 (rest_framework.views) 的 request.user 已经是库里启用的用户, 不再查.

    Returns:
        用户.

    """
    user_id = get_user_id(request)
    if user_id is None:
        return AnonymousUser()
    user = getattr(request, "user", None)
    if not (isinstance(user, AbstractBaseUser) and str(user.pk) == user_id and user.is_active):
        user = request.user = active_user(user_id)
    return user


default = AccessToken(anonymous=SAFE_METHODS)
required = AccessToken()
optional = AccessToken(anonymous=("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"))

router = Router(tags=["auth"])


@router.post("/login", response=login_result(), auth=None, operation_id="Login")
def login(request: HttpRequest, data: Credentials) -> dict:
    """用户名和密码换一对令牌, 加上用户资料.

    Returns:
        见 session.

    Raises:
        NotAuthenticated: 用户名或密码不对, 或者用户已停用 (401).

    """
    user = authenticate(request, username=data.username, password=data.password)
    if user is None or not user.is_active:
        msg = "Invalid credentials"
        raise NotAuthenticated(msg)
    return session(user)


@router.post("/refresh", response=TokenPair, auth=None, operation_id="Refresh")
def refresh(request: HttpRequest, data: Refresh) -> TokenPair:
    """换一对新的令牌. 旧的刷新令牌删掉, 写入新的, 在请求的事务里.

    Returns:
        新的一对令牌.

    Raises:
        NotAuthenticated: 令牌无效, 删不到 (用过, 登出了), 或者用户已删除或停用 (401).

    """
    claims = decode(data.refresh, "refresh")
    if not default_manager(get_user_model()).filter(pk=claims["user_id"], is_active=True).exists():
        msg = "Invalid token"
        raise NotAuthenticated(msg)
    lock(claims["user_id"])
    deleted, _ = RefreshToken.objects.filter(jti=claims["jti"]).delete()
    if not deleted:
        msg = "Invalid token"
        raise NotAuthenticated(msg)
    return issue(claims["user_id"])


@router.post("/logout", response=Done, auth=required, operation_id="Logout")
def logout(request: HttpRequest, data: Refresh) -> Done:
    """登出这一次登录: 删掉这个刷新令牌. 要访问令牌, 两个令牌是同一个用户的. 手上的访问令牌活到自己过期.

    Returns:
        完成.

    Raises:
        NotAuthenticated: 没有访问令牌, 刷新令牌无效, 或者不是这个用户的 (401).

    """
    user_id = current_user_id(request)
    claims = decode(data.refresh, "refresh")
    if claims["user_id"] != user_id:
        msg = "Invalid token"
        raise NotAuthenticated(msg)
    tokens()
    RefreshToken.objects.filter(jti=claims["jti"]).delete()
    return Done()


@router.post("/logout-all", response=Done, auth=required, operation_id="LogoutAll")
def logout_all(request: HttpRequest) -> Done:
    """登出所有设备: 删掉这个用户所有的刷新令牌. 各设备手上的访问令牌活到自己过期, 最长 ACCESS_TTL (5 分钟).

    Returns:
        完成.

    """
    user_id = current_user_id(request)
    lock(user_id)  # 和刷新互斥: 不会漏掉刷新正在写入的那一行
    RefreshToken.objects.filter(user_id=int(user_id)).delete()
    return Done()
