"""资源类的权限 (generics 的 permissions = (...)). 业务接口用 ninja 的 auth= (railguns.auth), 不用这里.

基类和 AllowAny, IsAuthenticated, IsAuthenticatedOrReadOnly, DjangoModelPermissionsOrAnonReadOnly 的名字和含义
照抄 DRF, 登录与否只看令牌 (get_user_id). 不写 permissions 时按模型 (model_default): 有 user_id 列是
IsOwnerOrReadOnly, 没有是 DjangoModelPermissionsOrAnonReadOnly. 写了 permissions 就替换默认,
和 DRF 的 permission_classes 一样. 没通过时, 未登录是 401, 已登录是 403. 参数 controller 是资源类的实例.
"""

from typing import Any, ClassVar, override
lazy from collections.abc import Sequence

lazy from django.contrib.auth.models import PermissionsMixin
lazy from django.db.models import Model
lazy from django.http import HttpRequest

from railguns.django.db._introspect import options
lazy from railguns.auth import get_user

from .errors import NotAuthenticated, PermissionDenied
lazy from .generics import API


def get_user_id(request: HttpRequest) -> str | None:
    """从令牌取用户 id, 不查库. request.auth 是令牌里的 TokenUser, 或者匿名用户.

    Returns:
        用户 id, 未登录返回 None.

    """
    auth = getattr(request, "auth", None)
    return str(auth.pk) if auth is not None and auth.pk else None


SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


class BasePermission:
    """权限的基类: 默认都通过.

    anonymous_reads / anonymous_writes: 未登录的读 (GET, HEAD, OPTIONS) / 写能不能通过 has_permission.
    有一个不能通过时这个动作的认证是 auth.required, 未登录在校验参数之前就是 401 (见 generics.API.mount).
    子类改了 has_permission 时照实写.
    """

    anonymous_reads: ClassVar[bool] = True
    anonymous_writes: ClassVar[bool] = True

    def has_permission(self, request: HttpRequest, controller: Any) -> bool:
        return True

    def has_object_permission(self, request: HttpRequest, controller: Any, obj: Any) -> bool:
        return True


class AllowAny(BasePermission):
    """谁都可以."""


class IsAuthenticated(BasePermission):
    """要登录."""

    anonymous_reads = anonymous_writes = False

    @override
    def has_permission(self, request: HttpRequest, controller: Any) -> bool:
        return get_user_id(request) is not None


class IsAuthenticatedOrReadOnly(BasePermission):
    """读不用登录, 写要登录."""

    anonymous_writes = False

    @override
    def has_permission(self, request: HttpRequest, controller: Any) -> bool:
        return request.method in SAFE_METHODS or get_user_id(request) is not None


def deny(request: HttpRequest) -> None:
    """没有通过权限检查: 未登录是 401, 已登录是 403.

    Raises:
        NotAuthenticated: 未登录.
        PermissionDenied: 已登录.

    """
    if get_user_id(request) is None:
        msg = "Unauthorized"
        raise NotAuthenticated(msg)
    msg = "您没有执行该操作的权限。"
    raise PermissionDenied(msg)


def check(request: HttpRequest, permissions: Sequence[Any], view: API) -> None:
    """进入动作前的检查."""
    if not all(permission.has_permission(request, view) for permission in permissions):
        deny(request)


class IsMe(IsAuthenticated):  # 未登录用户id为None, 没必要继承BasePermission, 用IsAuthenticated更安全
    """要登录, 对象就是当前用户."""

    @override
    def has_object_permission(self, request: HttpRequest, controller: Any, obj: Any) -> bool:
        return str(obj.pk) == get_user_id(request)


class IsMeOrReadOnly(IsAuthenticatedOrReadOnly):
    """对象是当前用户才能写, 谁都能读."""

    @override
    def has_object_permission(self, request: HttpRequest, controller: Any, obj: Any) -> bool:
        if request.method in SAFE_METHODS:
            return True
        return str(obj.pk) == get_user_id(request)


class IsOwnerOnList(BasePermission):
    """列表的路径参数 user_id 是当前用户."""

    anonymous_reads = anonymous_writes = False

    @override
    def has_permission(self, request: HttpRequest, controller: Any) -> bool:
        return controller is not None and str(controller.params.get("user_id")) == get_user_id(request)


class IsOwner(IsAuthenticated):
    """对象的 user_id 是当前用户."""

    @override
    def has_object_permission(self, request: HttpRequest, controller: Any, obj: Any) -> bool:
        return str(obj.user_id) == get_user_id(request)


class IsOwnerOrReadOnly(IsAuthenticatedOrReadOnly):  # 为了不登录也能读, 不继承IsOwner
    """对象的 user_id 是当前用户才能写, 谁都能读."""

    @override
    def has_object_permission(self, request: HttpRequest, controller: Any, obj: Any) -> bool:
        if request.method in SAFE_METHODS:
            return True
        return str(obj.user_id) == get_user_id(request)


class IsRelationOrReadOnly(IsAuthenticatedOrReadOnly):
    """当前用户是关系的一方 (from_id 或 to_id) 才能写, 谁都能读."""

    @override
    def has_object_permission(self, request: HttpRequest, controller: Any, obj: Any) -> bool:
        if request.method in SAFE_METHODS:
            return True
        return get_user_id(request) in {str(obj.from_id), str(obj.to_id)}


class DjangoModelPermissionsOrAnonReadOnly(IsAuthenticatedOrReadOnly):
    """读不用登录; 写要登录, 并且有 Django 的模型权限: 创建 <app>.add_<model>, 修改 <app>.change_<model>.

    用户取自库 (auth.get_user, 每个请求只查一次), 用 has_perm: 超级用户都有, 停用的用户没有. 只用于资源类.
    用户模型没有 PermissionsMixin 时没有模型权限.
    """

    perms_map: ClassVar[dict[str, str]] = {"POST": "add", "PUT": "change", "PATCH": "change", "DELETE": "delete"}

    @override
    def has_permission(self, request: HttpRequest, controller: Any) -> bool:
        if request.method in SAFE_METHODS:
            return True
        if get_user_id(request) is None or controller is None:
            return False
        opts, user = options(controller.model), get_user(request)
        codename = f"{opts.app_label}.{self.perms_map[str(request.method)]}_{opts.model_name}"
        return isinstance(user, PermissionsMixin) and user.has_perm(codename)


def model_default(model: type[Model]) -> Sequence[Any]:
    """资源类没写 permissions 时的默认: 模型有 user_id 列时只有所有者能改, 没有时要 Django 的模型权限.

    两种都是不登录能读, 写要登录, 创建时所有者列由登录的用户填写.

    Returns:
        权限.

    """
    if any(field.name == "user_id" for field in options(model).concrete_fields):
        return (IsOwnerOrReadOnly(),)
    return (DjangoModelPermissionsOrAnonReadOnly(),)


# https://www.django-rest-framework.org/api-guide/permissions/#examples
class BlacklistPermission(BasePermission):
    """请求的 IP 在黑名单里时拒绝."""

    def __init__(self, model: type[Model] | None = None) -> None:
        """model: 黑名单模型, 需要有 ip_addr 字段. 也可以在视图上写 blacklist_model."""
        self.model = model

    @override
    def has_permission(self, request: HttpRequest, controller: Any) -> bool:
        ip_addr = request.META["REMOTE_ADDR"]
        model = self.model or controller.blacklist_model
        blacklisted = model.objects.filter(ip_addr=ip_addr).exists()
        return not blacklisted
