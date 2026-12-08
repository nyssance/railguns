"""资源接口: 声明, 不写. 选五个类之一, 写上模型, 其余由模型推导; 只写例外.

    @api.viewset("/articles")
    class ArticleList(ListCreateAPI):
        model = Article

例外各写一行 (名字和 architect 的 Endpoint 表一样):

    fields = [...] / exclude = [...]    响应的列, 都不写时去掉 updated_time 和 is_active
    read_only_fields = ["score"]         请求体里没有的列
    filter_fields = ["score"]            列表的筛选参数, 类型来自模型. 范围写 列=Number / Date / DateTime:
                                         "score=Number" 是 min_score 和 max_score, "created_time=DateTime"
                                         是 created_time_after 和 created_time_before (都包含边界)
    ordering_fields = ["-score"]         列表的固定顺序 (前面加 - 是倒序), 不写时是模型的 Meta.ordering
    permissions = [IsAuthenticated()]    替换默认的权限: has_permission 进入前检查, has_object_permission
                                         取到对象后检查; 未登录没通过是 401, 已登录是 403
    schema = ArticleOut                  带不是列的字段的响应 (railguns.schemas.ModelSchema), 模型取自它的 Meta

请求体由响应推导: 能编辑的列, 去掉主键, 自动生成的列 (auto_now), 所有者, read_only_fields
和不是列的字段. 部分更新 (PATCH) 是同样的字段, 都可以不传, 约束不变. 有数据库默认值 (db_default) 的列可以不传:
创建时用数据库的默认值, PUT 时保持原值. 保存之前做 Django 的模型校验 (full_clean, 不查库), 没通过是 422.

约定来自模型: 有 is_active 的模型, 读只看启用的行; 有所有者列 (user_id, username, user_avatar) 的模型,
创建时由登录的用户填写. 默认的权限 (permissions.model_default): 不登录能读; 有 user_id 列的模型登录就能创建,
只有所有者能改; 没有 user_id 列的模型创建和修改要 Django 的模型权限 (add_ / change_).
创建支持 Idempotency-Key: 带同一个键重试, 只创建一次 (见 idempotency).
"""

import re
from copy import deepcopy
from inspect import Parameter, Signature
from types import GenericAlias
from typing import Annotated, Any, ClassVar
lazy from collections.abc import Callable, Sequence
lazy from datetime import datetime

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, connections, router
from django.db.models import DateField, DateTimeField, DecimalField, Field, FloatField, IntegerField, Model, QuerySet
from django.db.models.fields import NOT_PROVIDED
from django.utils import timezone
from ninja import FilterLookup, FilterSchema, Query
from ninja.errors import ValidationError as NinjaValidationError
from ninja.pagination import paginate
from pydantic import AfterValidator, BaseModel, create_model
from pydantic.fields import FieldInfo
lazy from django.http import HttpRequest

from railguns.django.db._introspect import default_manager, options
from railguns.schemas import ModelSchema, column, column_names, model_schema, schema_field
lazy from railguns import auth
lazy from railguns.auth import get_user
lazy from railguns.endpoints import Routes, join

from . import idempotency
from .errors import Conflict, NotFound, field_errors
from .pagination import Page, Pagination
from .permissions import SAFE_METHODS, check, deny, model_default

OWNER_FIELDS = ("user_id", "username", "user_avatar")
WRITES = ("create", "update", "partial_update")
ROUTES = {  # 动作 -> (请求方法, 是否作用于一个对象)
    "list": ("GET", False),
    "create": ("POST", False),
    "retrieve": ("GET", True),
    "update": ("PUT", True),
    "partial_update": ("PATCH", True),
}
RANGES = {  # 范围筛选的写法 -> 两个参数名 (>=, <=), 和 architect 生成的 django-filter 一样
    "Number": ("min_{}", "max_{}"),
    "Date": ("{}_after", "{}_before"),
    "DateTime": ("{}_after", "{}_before"),
}
# (数据库, 表) -> 约束名 -> 字段名, 见 constraints. 每个进程只查一次: 进程运行中改了约束, 重启之前 fields 不准
CONSTRAINTS: dict[tuple[str, str], dict[str, list[str]]] = {}
SCHEMAS: dict[str, tuple[object, type[BaseModel]]] = {}  # 接口定义里的名字 -> (声明, 模型). 一个名字只对应一种声明


def app_label(module: str) -> str:
    """模块所在应用的 label. 不在应用里时用模块的第一段.

    Returns:
        label.

    """
    config = apps.get_containing_app_config(module)
    return config.label if config is not None else module.partition(".")[0]


def named(key: object, names: tuple[str, ...], build: Callable[[str], type[BaseModel]], app: str) -> type[BaseModel]:
    """同样的声明用同一个模型. 名字被别的声明用了, 换下一个: names, 再是加上应用名的 (BlogTitlePage), 最后加数字.

    ninja 合并各个接口的定义时同名的模型会互相覆盖, 所以接口定义里一个名字只对应一种声明.
    开发者写的类同名时由 endpoints.API.check_names 在启动时报错.

    Returns:
        模型.

    """
    prefix = "".join(part.capitalize() for part in app.split("_"))  # 应用的 label: blog -> Blog, my_shop -> MyShop
    candidates: tuple[str, ...] = (*names, *(f"{prefix}{name}" for name in names))
    number = 1
    while True:
        for name in candidates:
            if name not in SCHEMAS:
                SCHEMAS[name] = (key, build(name))
            if SCHEMAS[name][0] == key:
                return SCHEMAS[name][1]
        number += 1
        candidates = (f"{prefix}{names[-1]}{number}",)


def paged(output: type[BaseModel]) -> type[BaseModel]:
    """output 的列表的响应, 接口定义里叫 ArticlePage. 资源接口的列表和 @paginate 的业务接口共用 (endpoints.page_name).

    Returns:
        分页的模型.

    """
    return named(
        ("page", output),
        (f"{output.__name__}Page",),
        lambda n: type(
            n, (Page,), {"__module__": __name__, "__annotations__": {"results": GenericAlias(list, output)}}
        ),
        app_label(output.__module__),
    )


def constraints(model: type[Model], *, refresh: bool = False) -> dict[str, list[str]]:
    """表的约束名 -> 字段名, 每个进程每张表在第一次写之前内省一次. 写失败之后事务不能再查询, 所以要事先查好.

    refresh 时重新内省 (进程启动之后迁移加了约束, 见 violation). 这时请求的事务已经不能查询,
    用同一个库的另一个连接 (配了连接池时从池里借), 用完关掉.

    Returns:
        约束名 -> 字段名.

    """
    opts, alias = options(model), router.db_for_write(model)
    if refresh or (alias, opts.db_table) not in CONSTRAINTS:
        connection = connections[alias].copy() if refresh else connections[alias]
        try:
            with connection.cursor() as cursor:
                found = connection.introspection.get_constraints(cursor, opts.db_table)
        finally:
            if refresh:
                connection.close()
        names = {field.column: field.name for field in opts.local_concrete_fields}
        CONSTRAINTS[alias, opts.db_table] = {
            name: [names.get(c, c) for c in constraint["columns"] or ()] for name, constraint in found.items()
        }
    return CONSTRAINTS[alias, opts.db_table]


def violation(model: type[Model] | None, exc: IntegrityError) -> Exception | None:
    """违反唯一约束 (SQLSTATE 23505) 是 409, 检查约束 (23514) 是 422 (detail 里有约束名), fields 里是约束的字段.

    其他完整性错误返回 None. 约束名来自数据库的错误, 它的字段来自 constraints;
    不认识的约束名 (进程启动之后加的) 重新内省一次, 还不认识就没有字段.
    提交时才违反的 (延迟检查的约束, 见 endpoints.atomic) 不知道是哪个模型 (None), fields 为空.

    Returns:
        409 或 422 的异常, 或者 None.

    """
    cause = exc.__cause__
    state = getattr(cause, "sqlstate", None)
    if state not in {"23505", "23514"}:
        return None
    name = getattr(getattr(cause, "diag", None), "constraint_name", None) or ""
    known = constraints(model) if model is not None else {}
    if model is not None and name not in known:
        known = constraints(model, refresh=True)
    fields = known.get(name, [])
    if state == "23514":
        msg = f"违反检查约束 {name}。"
        errors = [{"loc": ["body", "data", f], "msg": msg, "type": "check_violation"} for f in fields]
        return NinjaValidationError(errors or [{"loc": ["body", "data"], "msg": msg, "type": "check_violation"}])
    errors = [{"loc": [f], "msg": "这个值已经存在。", "type": "unique"} for f in fields]
    return Conflict("已经存在相同的记录。", fields=errors)


def validate(obj: Model) -> None:
    """Django 的模型校验 (字段的 validators, choices, Model.clean), 不查库: 唯一和约束交给数据库 (409).

    错误和请求体的校验一样是 422, loc 是 ["body", 字段名].

    Raises:
        ValidationError: ninja 的, 没有通过 (422).

    """
    try:
        obj.full_clean(validate_unique=False, validate_constraints=False)
    except ValidationError as exc:
        errors = [{**error, "loc": ["body", "data", *error["loc"]]} for error in field_errors(exc)]
        raise NinjaValidationError(errors) from exc


def range_kind(field: Field) -> str | None:
    """列能做的范围筛选: Number, Date 或 DateTime, 别的类型是 None.

    Returns:
        范围筛选的写法.

    """
    if isinstance(field, DateTimeField):
        return "DateTime"
    if isinstance(field, DateField):
        return "Date"
    return "Number" if isinstance(field, IntegerField | FloatField | DecimalField) else None


def aware(value: datetime) -> datetime:
    """没有时区的时间按当前时区, 和 django-filter 一样.

    Returns:
        有时区的时间.

    """
    return timezone.make_aware(value) if timezone.is_naive(value) else value


def update_fields(obj: Model, loaded: dict[str, Any] | None) -> list[str] | None:
    """修改只保存这些列: 请求体写的 (不在 loaded 里), 和取到时不一样的 (perform_update 改的), auto_now 的.

    别的列不写, 同时修改别的列的请求不会被覆盖. 覆盖了 save() 的模型也一样, 见 API.perform_update.

    Returns:
        update_fields, 或者 None (没有 loaded: 所有的列).

    """
    if loaded is None:
        return None
    return [
        field.name
        for field in options(type(obj)).concrete_fields
        if not field.primary_key
        and (
            field.name not in loaded
            or getattr(field, "auto_now", False)
            or loaded[field.name] != getattr(obj, field.name)
        )
    ]


class API:
    """五个资源类的共同部分. 不直接使用."""

    model: ClassVar[type[Model]]  # 没写时由 schema 的 Meta 取, 都没写时建类就报错
    schema: ClassVar[type[ModelSchema] | None] = None
    fields: ClassVar[Sequence[str] | None] = None
    exclude: ClassVar[Sequence[str] | None] = None
    read_only_fields: ClassVar[Sequence[str]] = ()
    filter_fields: ClassVar[Sequence[str]] = ()
    ordering_fields: ClassVar[Sequence[str]] = ()
    permissions: ClassVar[Sequence[Any]] = ()
    actions: ClassVar[tuple[str, ...]] = ()
    # 由声明推导, 建类时生成
    output: ClassVar[type[BaseModel]]
    input: ClassVar[type[BaseModel] | None]
    query: ClassVar[Sequence[Parameter]]
    enforced: ClassVar[Sequence[Any]]  # permissions, 没写时是 model_default

    def __init_subclass__(cls, **kwargs: object) -> None:
        """声明在建类时检查并推导: 写错的声明启动就报错, 不等到请求."""
        super().__init_subclass__(**kwargs)
        if cls.__module__ != __name__:
            cls.declare()

    def __init__(self, request: HttpRequest, action: str, params: dict[str, Any]) -> None:
        """一次请求的一个动作. params 是路径参数."""
        self.request = request
        self.action = action
        self.params = params
        self.loaded: dict[str, Any] | None = None  # 修改时: 取到的行里请求体没有写的列, 见 update_fields

    @classmethod
    def declare(cls) -> None:
        """由声明推导响应, 请求体和列表的查询参数.

        Raises:
            ImproperlyConfigured: 声明有误.

        """
        where, base = cls.__name__, cls.base_name()
        if cls.schema is not None:
            if cls.fields is not None or cls.exclude is not None:
                msg = f"{where}: 字段由 schema 的 Meta 选, 不再写 fields 和 exclude."
                raise ImproperlyConfigured(msg)
            if not isinstance(cls.schema, type) or not issubclass(cls.schema, ModelSchema):
                msg = f"{where}.schema 必须是 railguns.schemas.ModelSchema 的子类, 带 Meta.model."
                raise ImproperlyConfigured(msg)
            SCHEMAS.setdefault(cls.schema.__name__, (cls.schema, cls.schema))  # 推导的模型不用这个名字
            cls.model, cls.output = cls.schema.Meta.model, cls.schema
        elif getattr(cls, "model", None) is None:
            msg = f"{where} 必须声明 model (带不是列的字段时声明 schema)."
            raise ImproperlyConfigured(msg)
        else:
            model, names = cls.model, tuple(column_names(cls.model, cls.fields, cls.exclude, where))
            cls.output = named(
                (model, names),
                (model.__name__, base),
                lambda n: model_schema(n, model, names),
                options(model).app_label,
            )
        cls.enforced = cls.permissions or model_default(cls.model)
        cls.input = cls.derive_input() if set(cls.actions) & set(WRITES) else None
        cls.query = cls.query_parameters()
        for name in cls.ordering_fields:
            column(cls.model, name.removeprefix("-"))

    @classmethod
    def derive_input(cls) -> type[BaseModel]:
        """请求体: 响应里能编辑的列, 去掉主键, 自动生成的 (auto_now), 所有者和 read_only_fields.

        有数据库默认值 (db_default) 的列也在里面, 可以不传.

        Returns:
            请求体的模型.

        Raises:
            ImproperlyConfigured: 没有可以写的列.

        """
        model = cls.model
        read_only = {column(model, name).name for name in cls.read_only_fields}
        columns = {field.name: field for field in options(model).concrete_fields}
        names = tuple(
            name
            for name in cls.output.model_fields
            if (field := columns.get(name)) is not None
            and field.editable
            and not field.primary_key
            and name not in OWNER_FIELDS
            and name not in read_only
        )
        if not names:
            msg = f"{cls.__name__} 有写入动作, 但没有可以写的列 (都是主键, 所有者, 自动生成的或 read_only_fields)."
            raise ImproperlyConfigured(msg)
        input_names = (f"{model.__name__}Input", f"{cls.base_name()}Input")
        return named(
            (model, names), input_names, lambda n: model_schema(n, model, names, output=False), options(model).app_label
        )

    @classmethod
    def query_parameters(cls) -> Sequence[Parameter]:
        """列表的查询参数: filter_fields 是一个 FilterSchema.

        Returns:
            处理函数签名里的参数.

        Raises:
            ImproperlyConfigured: 范围筛选的写法和列的类型不符.

        """
        parameters = []  # 不传是 None (不筛选); 类型里不写 None, 接口定义里不是可以为 null
        if cls.filter_fields:
            filters = {}
            for entry in cls.filter_fields:
                name, _, kind = entry.partition("=")
                field = column(cls.model, name)
                if not kind:
                    filters[name] = (schema_field(field)[0], FieldInfo(default=None))
                    continue
                if kind != range_kind(field):
                    expected = f"写 {name}={range_kind(field)}" if range_kind(field) else "不能做范围筛选"
                    msg = f"{cls.__name__}.filter_fields 的 {entry}: {name} 是 {type(field).__name__}, {expected}."
                    raise ImproperlyConfigured(msg)
                value = schema_field(field, output=True)[0]
                if kind == "DateTime":
                    value = Annotated[value, AfterValidator(aware)]
                for template, lookup in zip(RANGES[kind], ("gte", "lte"), strict=True):
                    filters[template.format(name)] = (
                        Annotated[value, FilterLookup(f"{name}__{lookup}")],
                        FieldInfo(default=None),
                    )
            schema = create_model(f"{cls.__name__}Filter", __base__=FilterSchema, **filters)
            parameters.append(Parameter("filters", Parameter.KEYWORD_ONLY, annotation=Query[schema]))
        return parameters

    @classmethod
    def base_name(cls) -> str:
        return re.sub(r"(List|Detail|Create)$", "", cls.__name__) or cls.__name__

    @classmethod
    def mount(cls, api: Routes, path: str, **options: Any) -> None:
        """把每个动作挂到 ninja 上. 由 endpoints.API.viewset 和 Router.viewset 调用. 创建是 201, 其余是 200.

        有一个权限不让未登录的这个方法通过时, 认证是 auth.required: 未登录在校验参数之前就是 401; 其余是 auth.optional,
        由权限决定. 列表用 ninja 的 @paginate (railguns 的分页), 创建支持 Idempotency-Key.
        """
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", cls.base_name()).lower()
        for action in cls.actions:
            method, detail = ROUTES[action]
            route = f"{path}/{{pk}}" if detail else path
            anonymous = (p.anonymous_reads if method in SAFE_METHODS else p.anonymous_writes for p in cls.enforced)
            api.api_operation(
                [method],
                route,
                auth=auth.optional if all(anonymous) else auth.required,
                response={"list": GenericAlias(list, cls.output), "create": {201: cls.output}}.get(action, cls.output),
                operation_id=f"{snake}_{action}",
                openapi_extra={"parameters": [dict(idempotency.PARAMETER)]} if action == "create" else None,
                **options,
            )(cls.as_view(action, route))

    @classmethod
    def as_view(cls, action: str, route: str) -> Callable[..., object]:
        """动作的处理函数. 签名里是路径参数, 查询参数和请求体, ninja 按它取参数, 校验和写接口定义.

        Returns:
            处理函数.

        """
        parameters = [Parameter("request", Parameter.POSITIONAL_OR_KEYWORD)]
        for name in re.findall(r"\{(\w+)\}", route):
            field = options(cls.model).pk if name == "pk" else column(cls.model, name)
            parameters.append(Parameter(name, Parameter.KEYWORD_ONLY, annotation=schema_field(field)[0]))
        if action == "list":
            parameters += cls.query
        if action in WRITES:
            body = cls.partial() if action == "partial_update" else cls.input
            parameters.append(Parameter("data", Parameter.KEYWORD_ONLY, annotation=body))
        extras = {parameter.name for parameter in cls.query} | {"data"}

        def view(request: HttpRequest, **params: Any) -> object:
            arguments = {name: params.pop(name) for name in extras if name in params}
            endpoint = cls(request, action, params)
            check(request, cls.enforced, endpoint)
            if action == "create" and (replayed := idempotency.replay(request)) is not None:  # 先检查权限再重放
                return replayed
            return getattr(endpoint, action)(**arguments)

        view.__signature__ = Signature(parameters)  # ninja 读的签名
        view.__name__ = view.__qualname__ = f"{cls.__name__}_{action}"
        view.__doc__ = cls.__doc__
        if action == "create":
            idempotency.VIEWS.add(view)
        return paginate(Pagination)(view) if action == "list" else view

    @classmethod
    def partial(cls) -> type[BaseModel]:
        """部分更新的请求体: 请求体的每个字段都可以不传, 约束不变.

        Returns:
            请求体的模型.

        """
        body = cls.input
        fields = {
            name: (info.annotation, FieldInfo.merge_field_infos(info, default=None, default_factory=None))
            for name, info in body.model_fields.items()
        }
        return named(
            ("partial", body),
            (f"{body.__name__}Partial",),
            lambda n: create_model(n, __base__=body, __doc__=body.__doc__, **fields),
            app_label(body.__module__),
        )

    # 可以覆盖的: get_queryset, perform_create, perform_update
    def get_queryset(self) -> QuerySet:
        """读只看启用的行 (模型有 is_active 时). 写能取到停用的行, 所有者可以把它重新启用.

        Returns:
            这个动作能看到的行.

        """
        queryset = default_manager(self.model).all()
        if self.action in WRITES or not any(f.name == "is_active" for f in options(self.model).concrete_fields):
            return queryset
        return queryset.filter(is_active=True)

    def perform_create(self, obj: Model) -> None:
        """所有者取自登录的用户, 不取自请求体. 保存之前做 Django 的模型校验 (validate), perform_update 也一样."""
        self.set_owner(obj)
        validate(obj)
        obj.save(force_insert=True)

    def perform_update(self, obj: Model) -> None:
        """只保存改了的列 (update_fields), 保存一次. 覆盖了 save() 的模型也一样.

        覆盖的 save() 在 save() 里改了别的列时, 自己把它们加到 update_fields 再传给 super().save() (Django 的要求).
        """
        validate(obj)
        obj.save(update_fields=update_fields(obj, self.loaded))

    # 动作
    def list(self, filters: FilterSchema | None = None) -> QuerySet:
        """列表的行, 分页由 ninja 的 @paginate (Pagination) 做.

        Returns:
            筛选和排序之后的行.

        """
        queryset = self.get_queryset().filter(**self.params)
        if filters is not None:
            queryset = filters.filter(queryset)
        if self.ordering_fields:
            queryset = queryset.order_by(*self.ordering_fields)
        return queryset

    def retrieve(self) -> Model:
        return self.get_object()

    def create(self, data: BaseModel) -> Model:
        obj = self.model(**data.model_dump(exclude_unset=True))  # 没传的列: 模型的默认值, 或者数据库的 (db_default)
        self.saving(self.perform_create, obj)
        return obj

    def update(self, data: BaseModel) -> Model:
        """PUT: 没传的列是默认值; 只有数据库默认值 (db_default, 没有 default) 的列没传时保持原值.

        Returns:
            修改后的对象.

        """
        kept = {
            f.name
            for f in options(self.model).concrete_fields
            if f.db_default is not NOT_PROVIDED and not f.has_default() and f.name not in data.model_fields_set
        }
        return self.write(data.model_dump(exclude=kept))

    def partial_update(self, data: BaseModel) -> Model:
        return self.write(data.model_dump(exclude_unset=True))

    def write(self, values: dict[str, Any]) -> Model:
        obj = self.get_object()
        columns = options(self.model).concrete_fields
        self.loaded = {f.name: deepcopy(getattr(obj, f.name)) for f in columns if f.name not in values}
        for name, value in values.items():
            setattr(obj, name, value)
        self.saving(self.perform_update, obj)
        return obj

    def saving(self, save: Callable[[Model], None], obj: Model) -> None:
        """违反唯一约束是 409, 检查约束是 422 (见 violation). 写的库加入请求的事务 (endpoints.join), 失败时整个回滚.

        Raises:
            IntegrityError: 别的完整性错误, 照旧抛出.

        """
        join(router.db_for_write(self.model, instance=obj))
        constraints(self.model)  # 先内省: 语句失败之后事务里不能再查询, 不用保存点
        try:
            save(obj)
        except IntegrityError as exc:
            if (error := violation(self.model, exc)) is not None:
                raise error from exc
            raise

    def get_object(self) -> Model:
        """取一个对象, 检查对象级权限.

        Returns:
            模型实例.

        Raises:
            NotFound: 没有这个对象 (404).

        """
        try:
            obj = self.get_queryset().get(**self.params)
        except ObjectDoesNotExist as exc:
            msg = "未找到。"
            raise NotFound(msg) from exc
        if not all(permission.has_object_permission(self.request, self, obj) for permission in self.enforced):
            deny(self.request)  # 未登录 401, 已登录 403
        return obj

    def set_owner(self, obj: Model) -> None:
        """模型有所有者列时, 由当前用户 (auth.get_user) 填写. 令牌有效, 用户却已删除或停用时是 401."""
        names = [f.name for f in options(self.model).concrete_fields if f.name in OWNER_FIELDS]
        if not names:
            return
        user = get_user(self.request)
        if user.is_authenticated:
            values = {"user_id": user.pk, "username": user.get_username(), "user_avatar": getattr(user, "avatar", "")}
            for name in names:
                setattr(obj, name, values[name])


class CreateAPI(API):
    """创建 API."""

    actions = ("create",)


class ListAPI(API):
    """列表 API."""

    actions = ("list",)


class ListCreateAPI(API):
    """列表 & 创建 API."""

    actions = ("list", "create")


class RetrieveAPI(API):
    """详情 API."""

    actions = ("retrieve",)


class RetrieveUpdateAPI(API):
    """详情 & 更新 API."""

    actions = ("retrieve", "update", "partial_update")
