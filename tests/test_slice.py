"""详情接口, 固定的错误格式, ModelSchema 的字段规则."""

import logging
from decimal import Decimal

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.test import Client
from django.test.utils import isolate_apps
from pydantic import ValidationError, computed_field

from railguns.schemas import ModelSchema, model_schema

from .app.models import Article

pytestmark = pytest.mark.django_db


@pytest.fixture
def http() -> Client:
    """Django 的测试客户端. ninja 的处理函数在请求的线程里, 和测试共用连接.

    Returns:
        客户端.

    """
    return Client()


@pytest.fixture
def article() -> Article:
    """一篇文章.

    Returns:
        文章.

    """
    return Article.objects.create(title="你好", username="amy", user_id=3, tags="a#b", images="x.png\ny.png")


def test_retrieve_returns_the_row(http: Client, article: Article) -> None:
    response = http.get(f"/articles/{article.pk}")
    assert response.status_code == 200
    assert response.json() == {
        "id": article.pk,
        "created_time": DjangoJSONEncoder().default(article.created_time),  # Django 的 JSON: 毫秒
        "title": "你好",
        "summary": "",
        "images": "x.png\ny.png",
        "tags": "a#b",
        "score": 0,
        "is_active": True,
        "user_id": 3,
        "username": "amy",
        "user_avatar": "",
        "image_list": {"count": 2, "data": [{"uri": "x.png"}, {"uri": "y.png"}]},
        "tag_list": ["a", "b"],
    }
    assert "你好".encode() in response.content  # 中文不转义


def test_missing_and_inactive_are_404(http: Client, article: Article) -> None:
    Article.objects.filter(pk=article.pk).update(is_active=False)
    for pk in (article.pk, 99999):
        response = http.get(f"/articles/{pk}")
        assert (response.status_code, response.json()) == (404, {"code": "not_found", "detail": "未找到。"})


def test_bad_path_parameter_is_422(http: Client) -> None:
    response = http.get("/articles/abc")
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "validation"
    assert [error["loc"] for error in body["fields"]] == [["path", "pk"]]
    assert body["fields"][0]["type"] == "int_parsing"


def test_unexpected_exception_is_500_and_logged(http: Client, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="django.request"):
        response = http.get("/broken/articles/1")
    assert (response.status_code, response.json()) == (
        500,
        {"code": "internal_error", "detail": "Internal Server Error"},
    )
    records = [record for record in caplog.records if record.name == "django.request"]
    assert len(records) == 1
    exc_info = records[0].exc_info
    assert exc_info
    assert isinstance(exc_info[1], RuntimeError)


def test_openapi_response_fields_are_required_and_not_nullable(http: Client) -> None:
    document = http.get("/openapi.json").json()
    operation = document["paths"]["/articles/{pk}"]["get"]
    assert operation["operationId"] == "article_retrieve"
    assert operation["tags"] == ["articles"]
    schema = document["components"]["schemas"]["ArticleOut"]
    assert schema["required"] == list(schema["properties"])
    assert all("anyOf" not in prop for prop in schema["properties"].values())


# ModelSchema 的字段规则, 用一个不建表的模型
@pytest.fixture(scope="module")
def thing() -> type[ModelSchema]:
    """一个覆盖每条规则的模型和它的 ModelSchema.

    Returns:
        ModelSchema.

    """
    with isolate_apps("tests.app"):

        class Thing(models.Model):
            KINDS = (("a", "A"), ("b", "B"))
            name = models.CharField("名字", max_length=5, help_text="名字, 最多 5 个字")
            note = models.CharField(max_length=10, blank=True)
            kind = models.CharField(max_length=1, choices=KINDS, default="a")
            price = models.DecimalField(max_digits=5, decimal_places=2)
            size = models.IntegerField(null=True, blank=True)

            class Meta:
                app_label = "app"

            def __str__(self) -> str:
                return self.name

        class ThingSchema(ModelSchema):
            class Meta:
                model = Thing
                fields = ("id", "name", "note", "kind", "price", "size")

            @computed_field
            @property
            def shout(self) -> str:
                return self.name.upper()

    return ThingSchema


@pytest.fixture(scope="module")
def thing_input(thing: type[ModelSchema]) -> type[ModelSchema]:
    """同样的列做请求体: 校验 choices, max_length 和位数.

    Returns:
        ModelSchema.

    """
    return model_schema("ThingInput", thing.Meta.model, ("id", "name", "note", "kind", "price", "size"), output=False)


VALID = {"id": 1, "name": "ab", "price": "1.25"}


def test_pk_is_plain_and_required(thing: type[ModelSchema]) -> None:
    schema = thing.model_json_schema(mode="validation")
    assert schema["properties"]["id"] == {"title": "Id", "type": "integer"}
    assert "id" in schema["required"]
    with pytest.raises(ValidationError):
        thing.model_validate({"name": "ab", "price": "1"})


def test_blank_string_defaults_to_empty(thing_input: type[ModelSchema]) -> None:
    prop = thing_input.model_json_schema(mode="validation")["properties"]["note"]
    assert prop == {"default": "", "maxLength": 10, "title": "Note", "type": "string"}
    assert thing_input.model_validate(VALID).model_dump()["note"] == ""


def test_choices_are_an_enum(thing_input: type[ModelSchema]) -> None:
    prop = thing_input.model_json_schema()["properties"]["kind"]
    assert prop["enum"] == ["a", "b"]
    assert thing_input.model_validate(VALID | {"kind": "b"}).model_dump()["kind"] == "b"
    with pytest.raises(ValidationError):
        thing_input.model_validate(VALID | {"kind": "c"})


def test_decimal_digits_and_format(thing_input: type[ModelSchema]) -> None:
    prop = thing_input.model_json_schema()["properties"]["price"]
    assert prop == {"format": "decimal", "title": "Price", "type": "string"}
    assert thing_input.model_validate(VALID | {"price": "123.45"}).model_dump()["price"] == Decimal("123.45")
    for price in ("1.234", "1234.5"):
        with pytest.raises(ValidationError):
            thing_input.model_validate(VALID | {"price": price})


def test_response_reads_rows_that_break_input_rules(thing: type[ModelSchema], thing_input: type[ModelSchema]) -> None:
    """存着的旧数据: 不在 choices 里, 超过 max_length, 位数超过. 请求体不收, 响应照样返回."""
    row = thing.Meta.model(id=1, name="toolong", note="x" * 20, kind="zzz", price=Decimal("12345.678"))
    assert thing.model_validate(row, from_attributes=True).model_dump() == {
        "id": 1,
        "name": "toolong",
        "note": "x" * 20,
        "kind": "zzz",
        "price": Decimal("12345.678"),
        "size": None,
        "shout": "TOOLONG",
    }
    props = thing.model_json_schema(mode="serialization")["properties"]
    assert "enum" not in props["kind"]
    assert "maxLength" not in props["name"]
    assert props["price"] == {"format": "decimal", "title": "Price", "type": "string"}
    for name, value in (("kind", "zzz"), ("name", "toolong"), ("note", "x" * 20), ("price", "12345.678")):
        with pytest.raises(ValidationError):
            thing_input.model_validate(VALID | {name: value})


def test_null_field_is_nullable(thing: type[ModelSchema]) -> None:
    prop = thing.model_json_schema()["properties"]["size"]
    assert prop["anyOf"] == [{"type": "integer"}, {"type": "null"}]
    assert thing.model_validate(VALID | {"size": None}).model_dump()["size"] is None


def test_max_length_and_help_text(thing: type[ModelSchema], thing_input: type[ModelSchema]) -> None:
    prop = thing_input.model_json_schema()["properties"]["name"]
    assert (prop["maxLength"], prop["description"]) == (5, "名字, 最多 5 个字")
    assert thing.model_json_schema()["properties"]["name"]["description"] == "名字, 最多 5 个字"
    with pytest.raises(ValidationError):
        thing_input.model_validate(VALID | {"name": "toolong"})


def test_serialization_requires_every_field(thing: type[ModelSchema]) -> None:
    serialization = thing.model_json_schema(mode="serialization")
    assert serialization["required"] == ["id", "name", "note", "kind", "price", "size", "shout"]
    assert thing.model_json_schema(mode="validation")["required"] == ["id", "name", "price"]


def test_computed_field_is_included(thing: type[ModelSchema]) -> None:
    assert thing.model_validate(VALID).model_dump()["shout"] == "AB"


def schema_of(target: type[models.Model], names: object) -> type[ModelSchema]:
    """按 names 声明一个 ModelSchema.

    Returns:
        ModelSchema.

    """

    class PlainSchema(ModelSchema):
        class Meta:
            model = target
            fields = names

    return PlainSchema


@pytest.mark.parametrize("names", [("id", "nope"), ("id", "shout"), "__all__", ()])
def test_fields_must_be_columns(names: object) -> None:
    with isolate_apps("tests.app"):

        class Plain(models.Model):
            class Meta:
                app_label = "app"

            def __str__(self) -> str:
                return str(self.pk)

        with pytest.raises(ImproperlyConfigured):
            schema_of(Plain, names)
