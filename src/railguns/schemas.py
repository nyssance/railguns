"""响应和请求体的模型. 字段只在 Django 模型里写一次, 这里按名字取.

    class ArticleOut(ModelSchema):
        excerpt: str                       # 不是列的字段: 类型写在这里, 值由 resolve_<名字> 给出

        class Meta:
            model = Article
            exclude = ["updated_time"]     # 或者 fields = [...]; 都不写时去掉 DEFAULT_EXCLUDE

        @staticmethod
        def resolve_excerpt(obj: Article) -> str:
            return obj.summary[:100]

每个字段的类型由模型字段推导: 主键不为空, null=True 才可以为空, blank 的字符串默认是 "",
DecimalField 在接口定义里是 decimal 格式的字符串. 响应里每个字段都是 required, 请求体里有默认值的字段可以不传.

请求体校验模型的约束: choices 只能是其中的值 (enum), 不超过 max_length, DecimalField 按位数,
MinValueValidator / MaxValueValidator 的界限 (整数列另有数据库的范围). 有 db_default 没有 default 的字段可以不传.
响应只描述存的值, 不校验这些约束: 旧数据或者不在 choices 里的默认值照样返回, 不是 500.
"""

from decimal import Decimal
from types import NoneType
from typing import Annotated, Any, Literal, Union, cast, get_args, get_origin

from annotated_types import Ge, Le
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import DecimalField, Field, Model
from django.db.models.fields import NOT_PROVIDED
from ninja import Schema
from ninja.orm import create_schema
from ninja.orm.fields import get_schema_field
from ninja.schema import ResolverMetaclass
from pydantic import ConfigDict, WithJsonSchema
from pydantic import Field as PydanticField
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from railguns.django.db._introspect import options

__all__ = ["ModelSchema", "Schema", "model_schema"]

DEFAULT_EXCLUDE = ("updated_time", "is_active")  # 都不写 fields 和 exclude 时, 响应里没有这两列


def column(model: type[Model], name: str) -> Field:
    """模型的一列. 不是列 (没有这个字段, 反向关联) 或者是关联字段时报错.

    Returns:
        模型字段.

    Raises:
        ImproperlyConfigured: 不是列, 或者是关联字段.

    """
    try:
        field = options(model).get_field(name)
    except FieldDoesNotExist:
        field = None
    if not isinstance(field, Field) or not field.concrete:
        msg = f"{name} 不是 {model.__name__} 的列. Meta.fields 只能写模型的列, 派生的值用计算字段 (computed_field)."
        raise ImproperlyConfigured(msg)
    if field.is_relation:
        msg = f"{model.__name__}.{name} 是关联字段. 模型之间不用外键, 别的表的行用 id 列引用 (比如 category_id)."
        raise ImproperlyConfigured(msg)
    return field


def none() -> None:
    """db_default 的列没传时的值. 不会写进库: 创建时没传的字段不交给模型, PUT 时保持原值 (见 generics)."""


def value_bounds(field: Field) -> list[Ge | Le]:
    """字段的 MinValueValidator / MaxValueValidator 的界限 (整数列有数据库的范围, PositiveIntegerField 是 >= 0).

    Returns:
        Ge 和 Le, 没有的不写.

    """
    return [
        (Ge if isinstance(validator, MinValueValidator) else Le)(validator.limit_value)
        for validator in field.validators
        if isinstance(validator, MinValueValidator | MaxValueValidator) and not callable(validator.limit_value)
    ]


def schema_field(field: Field, *, output: bool = False) -> tuple[Any, FieldInfo]:
    """模型字段的类型和 FieldInfo. 从 ninja 推导的结果改正类型, 是否为空和默认值; 说明照用.

    output 是响应: 只是列的类型, 不加 choices, max_length 和位数的约束.

    Returns:
        (类型, FieldInfo).

    """
    annotation, info = get_schema_field(field)
    if get_origin(annotation) is Union:  # ninja 把主键和 blank 的字段都推导成可以为空
        annotation = next(arg for arg in get_args(annotation) if arg is not NoneType)
    if isinstance(field, DecimalField):
        digits = () if output else (PydanticField(max_digits=field.max_digits, decimal_places=field.decimal_places),)
        annotation = Annotated[Decimal, *digits, WithJsonSchema({"type": "string", "format": "decimal"})]
    elif field.choices and not output:
        annotation = Literal[*(value for value, _ in field.flatchoices)]
    if info.metadata and not output:  # max_length 等约束
        annotation = Annotated[annotation, *info.metadata]
    if (bounds := value_bounds(field)) and not output:
        annotation = Annotated[annotation, *bounds]
    default, factory = info.default, info.default_factory
    if field.primary_key:
        default = PydanticUndefined
    elif field.db_default is not NOT_PROVIDED and not field.has_default():  # 可以不传, 不传时用数据库的默认值
        default, factory = PydanticUndefined, none
    elif not field.null and default is None:  # blank 的字段: 用模型的默认值 (字符串是 ""), 没有时必须传
        default = PydanticUndefined if field.get_default() is None else field.get_default()
    if field.null and not field.primary_key:
        annotation |= None
    return annotation, FieldInfo(
        default=default,
        default_factory=factory,
        description=info.description,
        json_schema_extra=None if output else info.json_schema_extra,  # TextField 的 maxLength
    )


def column_names(model: type[Model], fields: object, exclude: object, where: str) -> list[str]:
    """选出的列名: fields 或 exclude. 都不写时是模型的列去掉 DEFAULT_EXCLUDE. 写错的名字和关联字段报错.

    Returns:
        列名, 按模型里的顺序 (写了 fields 时按 fields 的顺序).

    Raises:
        ImproperlyConfigured: 同时写了 fields 和 exclude, 或者不是列名的列表.

    """
    if fields is not None and exclude is not None:
        msg = f"{where}: fields 和 exclude 只能写一个."
        raise ImproperlyConfigured(msg)
    for value, attribute in ((fields, "fields"), (exclude, "exclude")):
        if value is not None and (not isinstance(value, list | tuple) or (attribute == "fields" and not value)):
            msg = f"{where}.{attribute} 必须是模型列名的列表."
            raise ImproperlyConfigured(msg)
    if fields is not None:
        return [column(model, name).name for name in fields]
    excluded = {column(model, name).name for name in exclude} if exclude is not None else set(DEFAULT_EXCLUDE)
    return [f.name for f in options(model).concrete_fields if not f.is_relation and f.name not in excluded]


class ModelSchemaMetaclass(ResolverMetaclass):
    """有 Meta 的类按 Meta.model 和 Meta.fields / exclude 生成字段. 没有 Meta 的类 (ModelSchema 本身) 照常创建.

    类里自己写的字段 (不是列, 由 resolve_<名字> 给值) 和计算字段 (computed_field) 照常保留.
    """

    def __new__(mcs, name: str, bases: tuple[type, ...], namespace: dict[str, Any], **kwargs: object) -> type:
        cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        meta = namespace.get("Meta")
        if meta is None:
            return cls
        names = column_names(meta.model, getattr(meta, "fields", None), getattr(meta, "exclude", None), name)
        schema = build(name, meta.model, names, cls, output=True)
        schema.__doc__ = cls.__doc__
        return schema


def build(name: str, model: type[Model], names: list[str], base: type, *, output: bool) -> type[ModelSchema]:
    """按列名生成 Schema, output 是响应.

    Returns:
        Schema.

    """
    custom_fields = [(field_name, *schema_field(column(model, field_name), output=output)) for field_name in names]
    schema = create_schema(model, name=name, fields=names, custom_fields=custom_fields, base_class=base)
    return cast("type[ModelSchema]", schema)  # base 是 ModelSchema 或者它的子类


class ModelSchema(Schema, metaclass=ModelSchemaMetaclass):
    """字段来自 Django 模型的 Schema. 响应里每个字段都是 required, 请求体里有默认值的字段可以不传."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


def model_schema(
    name: str, model: type[Model], fields: object = None, exclude: object = None, *, output: bool = True
) -> type[ModelSchema]:
    """只由模型和 fields / exclude 声明的 ModelSchema, 和写一个带 Meta 的类一样. output=False 是请求体, 校验约束.

    Returns:
        ModelSchema.

    """
    if not output:
        schema = build(name, model, column_names(model, fields, exclude, name), ModelSchema, output=False)
        schema.__module__ = model.__module__  # 和带 Meta 的类一样
        return schema
    where = {"__module__": model.__module__, "__qualname__": name}  # pydantic 认作类里写的 Meta, 不当成字段
    meta = type("Meta", (), {"model": model, "fields": fields, "exclude": exclude} | where)
    meta.__qualname__ = f"{name}.Meta"
    namespace = {"Meta": meta} | where
    return ModelSchemaMetaclass(name, (ModelSchema,), namespace)
