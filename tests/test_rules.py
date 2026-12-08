"""写死的约定: 数据库, 外键; 资源类的声明: 建类时检查和推导, 推导出的请求体, 部分更新和接口定义."""

import json
from contextlib import contextmanager
from typing import get_args
lazy from collections.abc import Generator

import pytest
from django.apps import apps
from django.contrib.auth.models import AbstractUser
from django.core.checks import run_checks
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.test import Client, override_settings
from django.test.utils import isolate_apps
from ninja.pagination import paginate
from pydantic import computed_field
lazy from django.apps.registry import Apps
lazy from django.http import HttpRequest
lazy from pytest_django import Settings

from railguns.checks import (
    errors_for,
    foreign_key_apps,
    foreign_key_apps_setting,
    is_project_app,
    relation_errors,
    relations,
)
from railguns.endpoints import API
from railguns.rest_framework.generics import ListAPI, ListCreateAPI, RetrieveUpdateAPI
from railguns.schemas import ModelSchema, Schema

from .app.endpoints import ArticleDetail, ArticleList, ArticleOut, DraftCreate, NoteList, ScoreList
from .app.models import Article, Post
from .app.serializers import Title as AppTitle

POSTGRES = {"ENGINE": "django.db.backends.postgresql", "OPTIONS": {"pool": True}}


# 数据库


@pytest.mark.parametrize("engine", ["django.db.backends.sqlite3", "django.db.backends.mysql"])
def test_only_postgresql(engine: str) -> None:
    [error] = errors_for({"default": {"ENGINE": engine}})
    assert error.id == "railguns.E001"


def test_a_pool_is_required() -> None:
    [error] = errors_for({"default": {"ENGINE": "django.db.backends.postgresql"}})
    assert error.id == "railguns.E002"
    assert errors_for({"default": POSTGRES, "replica": POSTGRES}) == []


def test_every_database_is_checked() -> None:
    errors = errors_for({"default": POSTGRES, "replica": {"ENGINE": "django.db.backends.postgresql"}})
    assert [error.id for error in errors] == ["railguns.E002"]


def test_the_project_passes() -> None:
    """只有测试的第二个库没配连接池, 是故意的 (见 tests/settings.py)."""
    messages = [message for message in run_checks() if message.id and message.id.startswith("railguns.")]
    assert [message.msg for message in messages] == ["数据库 'other' 没有配连接池."]


# railguns.E003: 项目的模型不用外键. 模型定义在隔离的注册表里, 不建表.


@contextmanager
def isolated(*installed_apps: str) -> Generator[Apps]:
    """isolate_apps 的上下文管理器形式, 产出隔离的注册表.

    Yields:
        隔离的注册表.

    """
    with isolate_apps(*installed_apps) as registry:
        assert registry is not None  # 不传 attr_name / kwarg_name 时 enable() 返回注册表, 存根写成了 Apps | None
        yield registry


def test_every_relation_is_reported() -> None:
    with isolated("tests.app") as registry:

        class Category(models.Model):
            name = models.CharField(max_length=50)

            class Meta:
                app_label = "app"

        class Tagged(models.Model):
            category = models.ForeignKey(Category, on_delete=models.CASCADE)
            profile = models.OneToOneField(Category, on_delete=models.CASCADE, related_name="+")
            tags = models.ManyToManyField(Category, related_name="+")
            owner_id = models.BigIntegerField()  # 普通的 id 列: 不报

            class Meta:
                app_label = "app"

        class Child(Category):  # 多表继承: 自动加的 category_ptr 是一对一
            class Meta:
                app_label = "app"

        errors = relations([registry.get_app_config("app")])
        assert {(error.id, error.obj, error.msg.split(" 是 ")[0]) for error in errors} == {
            ("railguns.E003", Tagged, "app.Tagged.category"),
            ("railguns.E003", Tagged, "app.Tagged.profile"),
            ("railguns.E003", Tagged, "app.Tagged.tags"),
            ("railguns.E003", Child, "app.Child.category_ptr"),
        }
        messages = {error.msg for error in errors}
        assert "app.Tagged.category 是 ForeignKey. 模型之间不用外键, 资源只输出列和计算字段." in messages
        assert "app.Tagged.profile 是 OneToOneField. 模型之间不用外键, 资源只输出列和计算字段." in messages
        assert "app.Tagged.tags 是 ManyToManyField. 模型之间不用外键, 资源只输出列和计算字段." in messages
        assert relation_errors([Category]) == []


def test_fields_declared_by_django_are_not_reported() -> None:
    """AbstractUser (PermissionsMixin) 声明的 groups, user_permissions 不报; 项目自己声明的外键照报."""
    with isolated("tests.app") as registry:

        class Team(models.Model):
            class Meta:
                app_label = "app"

        class Member(AbstractUser):
            team = models.ForeignKey(Team, on_delete=models.CASCADE)

            class Meta:
                app_label = "app"

        class Owned(models.Model):  # 项目的抽象基类声明的外键, 报在具体的子模型上
            team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+")

            class Meta:
                abstract = True

        class Ticket(Owned):
            class Meta:
                app_label = "app"

        errors = relations([registry.get_app_config("app")])
        assert sorted((error.obj.__name__, error.msg.split(" 是 ")[0]) for error in errors) == [
            ("Member", "app.Member.team"),
            ("Ticket", "app.Ticket.team"),
        ]


def test_apps_allowed_to_use_foreign_keys() -> None:
    """RAILGUNS_FOREIGN_KEY_APPS 里的应用整个不查; 别的应用里指向它的外键照报."""
    with isolated("tests.app", "railguns") as registry:

        class Plan(models.Model):
            parent = models.ForeignKey("self", on_delete=models.CASCADE)

            class Meta:
                app_label = "app"

        class Usage(models.Model):
            plan = models.ForeignKey(Plan, on_delete=models.CASCADE)

            class Meta:
                app_label = "railguns"

        configs = [registry.get_app_config("app"), registry.get_app_config("railguns")]
        assert {error.msg.split(" 是 ")[0] for error in relations(configs)} == {
            "app.Plan.parent",
            "railguns.Usage.plan",
        }
        with override_settings(RAILGUNS_FOREIGN_KEY_APPS=["app"]):
            assert foreign_key_apps_setting(None) == []
            assert [error.msg.split(" 是 ")[0] for error in relations(configs)] == ["railguns.Usage.plan"]
        with override_settings(RAILGUNS_FOREIGN_KEY_APPS=("app", "railguns")):
            assert relations(configs) == []


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (["app", "architekt"], "没有安装: ['architekt']"),
        ("app", "必须是应用标签"),
        (["app", 1], "必须是应用标签"),
        ({"app": True}, "必须是应用标签"),
    ],
)
def test_the_foreign_key_apps_setting_is_validated(settings: Settings, value: object, message: str) -> None:
    """写错 (没有安装的应用, 不是字符串列表) 报 E004, 并且不放过任何应用."""
    settings.RAILGUNS_FOREIGN_KEY_APPS = value
    [error] = foreign_key_apps_setting(None)
    assert error.id == "railguns.E004"
    assert message in error.msg
    assert foreign_key_apps()[0] == set()
    assert "railguns.E004" in [message.id for message in run_checks()]


def test_only_project_apps_are_checked() -> None:
    checked = {config.name: is_project_app(config) for config in apps.get_app_configs()}
    assert checked == {
        "django.contrib.admin": False,
        "django.contrib.auth": False,
        "django.contrib.contenttypes": False,
        "django.contrib.sessions": False,
        "django.contrib.messages": False,
        "django.contrib.staticfiles": False,
        "django_ckeditor_5": False,
        "railguns": True,
        "tests.app": True,
    }
    assert relations(None) == []  # 项目 (railguns 和 tests.app) 的模型都没有外键
    # django.contrib.auth 有外键和多对多 (Permission.content_type, User.groups), 不是项目的, 不报
    assert relations([apps.get_app_config("auth")]) == []


# 写错的声明在建类时报错


def test_neither_model_nor_schema() -> None:
    with pytest.raises(ImproperlyConfigured, match="必须声明 model"):
        type("Things", (ListAPI,), {"__module__": __name__})


def test_fields_and_exclude_together() -> None:
    with pytest.raises(ImproperlyConfigured, match="fields 和 exclude 只能写一个"):
        type("Things", (ListAPI,), {"model": Article, "fields": ("id",), "exclude": ("score",), "__module__": __name__})


@pytest.mark.parametrize("attribute", ["fields", "exclude", "read_only_fields", "filter_fields", "ordering_fields"])
def test_an_unknown_name(attribute: str) -> None:
    with pytest.raises(ImproperlyConfigured, match="nickname 不是 Article 的列"):
        type("Things", (ListCreateAPI,), {"model": Article, attribute: ("nickname",), "__module__": __name__})


def test_an_unknown_name_in_descending_ordering() -> None:
    with pytest.raises(ImproperlyConfigured, match="nickname 不是 Article 的列"):
        type("Things", (ListAPI,), {"model": Article, "ordering_fields": ("-nickname",), "__module__": __name__})


def test_a_property_is_not_a_column() -> None:
    """模型之间不用外键, 测试模型里没有关联字段; 模型上的属性 (pk) 同样不是列."""
    with pytest.raises(ImproperlyConfigured, match="pk 不是 Post 的列"):
        type("Things", (ListAPI,), {"model": Post, "filter_fields": ("pk",), "__module__": __name__})


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("score=DateTime", "score 是 IntegerField, 写 score=Number"),
        ("created_time=Date", "created_time 是 DateTimeField, 写 created_time=DateTime"),
        ("title=Number", "title 是 CharField, 不能做范围筛选"),
        ("score=Between", "写 score=Number"),
        ("nickname=Number", "nickname 不是 Article 的列"),
    ],
)
def test_a_range_must_fit_the_column(entry: str, message: str) -> None:
    with pytest.raises(ImproperlyConfigured, match=message):
        type("Things", (ListAPI,), {"model": Article, "filter_fields": (entry,), "__module__": __name__})


def test_a_date_range() -> None:
    with isolate_apps("tests.app"):

        class Event(models.Model):
            day = models.DateField()

            class Meta:
                app_label = "app"

            def __str__(self) -> str:
                return str(self.day)

        events = type("Events", (ListAPI,), {"model": Event, "filter_fields": ("day=Date",), "__module__": __name__})
    [filters] = events.query
    fields = get_args(filters.annotation)[0].model_fields
    assert {name: info.metadata[-1].q for name, info in fields.items()} == {
        "day_after": "day__gte",
        "day_before": "day__lte",
    }


def test_a_path_parameter_must_be_a_column() -> None:
    things = type("Things", (ListAPI,), {"model": Post, "__module__": __name__})
    with pytest.raises(ImproperlyConfigured, match="owner_id 不是 Post 的列"):
        things.as_view("list", "/users/{owner_id}/posts")


def test_schema_must_be_a_model_schema_and_selects_its_own_fields() -> None:
    with pytest.raises(ImproperlyConfigured, match=r"必须是 railguns\.schemas\.ModelSchema"):
        type("Things", (ListAPI,), {"schema": dict, "__module__": __name__})
    with pytest.raises(ImproperlyConfigured, match="不再写 fields 和 exclude"):
        type("Things", (ListAPI,), {"schema": ArticleOut, "fields": ("id",), "__module__": __name__})


def test_nothing_writable() -> None:
    with pytest.raises(ImproperlyConfigured, match="没有可以写的列"):
        type("Things", (ListCreateAPI,), {"model": Article, "fields": ("id", "user_id"), "__module__": __name__})


# 推导


def test_zero_config_output_drops_the_default_columns() -> None:
    assert list(NoteList.output.model_fields) == ["id", "created_time", "user_id", "title", "rank"]
    assert "updated_time" not in DraftCreate.output.model_fields
    assert "is_active" not in DraftCreate.output.model_fields


def test_the_input_excludes_key_owner_auto_read_only_and_computed() -> None:
    assert list(ArticleList.input.model_fields) == ["is_active", "title", "summary", "images", "tags", "score"]
    assert list(DraftCreate.input.model_fields) == ["title", "summary", "images", "tags", "score"]
    assert list(ScoreList.input.model_fields) == ["title"]  # score 是 read_only_fields
    assert list(NoteList.input.model_fields) == ["title", "rank"]  # user_id 是所有者; rank 可以不传 (db_default)


def test_the_same_declaration_shares_one_schema() -> None:
    assert ArticleDetail.input is ArticleList.input
    assert ArticleList.input.__name__ == "ArticleInput"
    assert DraftCreate.input.__name__ == "DraftInput"  # 字段不同, 换一个名字
    again = type("Again", (ListAPI,), {"model": Article, "__module__": __name__})
    assert again.output is DraftCreate.output


def test_extra_fields_of_a_schema() -> None:
    class Out(ModelSchema):
        excerpt: str

        class Meta:
            model = Article
            fields = ("id", "summary")

        @staticmethod
        def resolve_excerpt(obj: Article) -> str:
            return obj.summary[:3]

    row = Out.model_validate(Article(pk=1, summary="abcdef")).model_dump()
    assert row == {"excerpt": "abc", "id": 1, "summary": "abcdef"}
    things = type("Excerpts", (ListCreateAPI,), {"schema": Out, "__module__": __name__})
    assert list(things.input.model_fields) == ["summary"]  # excerpt 不是列, 不在请求体里


def test_partial_input_keeps_the_fields_and_the_constraints() -> None:
    partial = ArticleDetail.partial()
    assert partial is ArticleDetail.partial()
    assert set(partial.model_fields) == set(ArticleDetail.input.model_fields)
    assert partial().model_dump(exclude_unset=True) == {}
    assert partial.model_validate({"title": "x"}).model_dump(exclude_unset=True) == {"title": "x"}
    assert partial.model_json_schema()["properties"]["title"]["maxLength"] == 255
    assert "required" not in partial.model_json_schema()


def test_a_choice_column_in_the_input() -> None:
    things = type("PostDetail", (RetrieveUpdateAPI,), {"model": Post, "__module__": __name__})
    assert list(things.input.model_fields) == ["title", "kind", "category_id"]


# 接口定义


@pytest.fixture
def document() -> dict:
    """接口定义.

    Returns:
        OpenAPI 文档.

    """
    return json.loads(Client().get("/openapi.json").content)


def body_ref(operation: dict) -> str:
    assert operation["requestBody"]["required"] is True
    return operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]


def response_ref(operation: dict, status: str) -> str:
    assert list(operation["responses"]) == [status]
    return operation["responses"][status]["content"]["application/json"]["schema"]["$ref"]


def test_write_operations(document: dict) -> None:
    paths = document["paths"]
    create = paths["/articles"]["post"]
    assert (create["operationId"], body_ref(create)) == ("article_create", "#/components/schemas/ArticleInput")
    assert response_ref(create, "201") == "#/components/schemas/ArticleOut"
    update = paths["/articles/{pk}"]["put"]
    assert (update["operationId"], body_ref(update)) == ("article_update", "#/components/schemas/ArticleInput")
    assert response_ref(update, "200") == "#/components/schemas/ArticleOut"
    patch = paths["/articles/{pk}"]["patch"]
    assert (patch["operationId"], body_ref(patch)) == (
        "article_partial_update",
        "#/components/schemas/ArticleInputPartial",
    )
    assert body_ref(paths["/drafts"]["post"]) == "#/components/schemas/DraftInput"
    assert paths["/drafts"]["post"]["operationId"] == "draft_create"
    for operation in (create, update, patch):
        assert operation["security"] == [{"AccessToken": []}]


def test_a_zero_config_endpoint(document: dict) -> None:
    paths, schemas = document["paths"], document["components"]["schemas"]
    listing = paths["/notes"]["get"]
    assert response_ref(listing, "200") == "#/components/schemas/NotePage"
    assert {item["name"] for item in listing["parameters"]} == {"page", "page_size"}
    assert body_ref(paths["/notes"]["post"]) == "#/components/schemas/NoteInput"
    assert response_ref(paths["/notes/{pk}"]["get"], "200") == "#/components/schemas/Note"
    assert list(schemas["Note"]["properties"]) == ["id", "created_time", "user_id", "title", "rank"]
    assert schemas["NoteInput"]["properties"] == {
        "title": {"maxLength": 100, "title": "Title", "type": "string"},
        "rank": {
            "maximum": 2147483647,
            "minimum": -2147483648,
            "title": "Rank",
            "type": "integer",
        },  # 没有 default: 不传时是数据库的默认值
    }
    assert schemas["NoteInput"]["required"] == ["title"]


def test_ordering_is_not_a_parameter(document: dict) -> None:
    parameters = document["paths"]["/readonly/articles"]["get"]["parameters"]
    assert {item["name"] for item in parameters} == {"page", "page_size"}


def test_input_schemas_come_from_the_model(document: dict) -> None:
    schemas = document["components"]["schemas"]
    article = schemas["ArticleInput"]
    assert article["required"] == ["title"]
    assert article["properties"] == {
        "title": {"maxLength": 255, "title": "Title", "type": "string"},
        "summary": {"default": "", "maxLength": 2000, "title": "Summary", "type": "string"},
        "images": {"default": "", "maxLength": 2000, "title": "Images", "type": "string"},
        "tags": {"default": "", "maxLength": 255, "title": "Tags", "type": "string"},
        "score": {"default": 0, "maximum": 2147483647, "minimum": -2147483648, "title": "Score", "type": "integer"},
        "is_active": {"default": True, "title": "Is Active", "type": "boolean"},
    }
    assert schemas["PostInput"]["properties"]["kind"] == {
        "default": "news",
        "enum": ["news", "note"],
        "maxLength": 10,
        "title": "Kind",
        "type": "string",
    }
    assert schemas["PostInput"]["required"] == ["title", "category_id"]
    assert schemas["PostInput"]["properties"]["category_id"] == {  # PositiveBigIntegerField: >= 0
        "maximum": 9223372036854775807,
        "minimum": 0,
        "title": "Category Id",
        "type": "integer",
    }
    assert "required" not in schemas["ArticleInputPartial"]


def test_no_field_of_a_non_null_column_is_nullable(document: dict) -> None:
    """测试应用的模型都没有 null=True 的列: 请求体和响应里没有一个字段可以是 null."""
    schemas = document["components"]["schemas"]
    for name in ("ArticleInput", "ArticleInputPartial", "PostInput", "NoteInput", "ArticleOut", "Note", "Article"):
        for field, schema in schemas[name]["properties"].items():
            assert "anyOf" not in schema, (name, field)
            assert schema.get("type") != "null", (name, field)


# 接口定义里的名字: 同名的不同声明不会互相覆盖


def test_same_named_models_of_two_apps_both_appear_in_the_document() -> None:
    """railguns 应用里也有一个 Note, 资源类也叫 NoteList: 它的模型叫 RailgunsNote, 和测试应用的 Note 都在接口定义里."""
    with isolated("railguns"):

        class Note(models.Model):
            body = models.TextField()

            class Meta:
                app_label = "railguns"

        other = type("NoteList", (ListCreateAPI,), {"model": Note, "__module__": __name__})
    api = API(urls_namespace="same-named")
    api.viewset("/notes")(NoteList)
    api.viewset("/other/notes")(other)
    document = json.loads(json.dumps(api.get_openapi_schema(path_prefix="")))
    schemas, paths = document["components"]["schemas"], document["paths"]
    assert (other.output.__name__, other.input.__name__) == ("RailgunsNote", "RailgunsNoteInput")
    assert list(schemas["Note"]["properties"]) == ["id", "created_time", "user_id", "title", "rank"]
    assert list(schemas["RailgunsNote"]["properties"]) == ["id", "body"]
    assert list(schemas["RailgunsNoteInput"]["properties"]) == ["body"]
    listing = paths["/other/notes"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert listing == {"$ref": "#/components/schemas/RailgunsNotePage"}
    assert schemas["RailgunsNotePage"]["properties"]["results"]["items"] == {
        "$ref": "#/components/schemas/RailgunsNote"
    }
    assert schemas["NotePage"]["properties"]["results"]["items"] == {"$ref": "#/components/schemas/Note"}
    body = paths["/other/notes"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert body == {"$ref": "#/components/schemas/RailgunsNoteInput"}


def test_two_schema_classes_with_one_name_fail_at_startup() -> None:
    """开发者写的两个不同的 Title: ninja 会让后一个悄悄覆盖前一个, 所以启动 (api.urls) 就报错, 报出两个类."""
    title = type("Title", (Schema,), {"__module__": __name__, "__annotations__": {"size": int}})
    api = API(urls_namespace="same-named-classes")

    @api.get("/sizes", response=list[title])
    @paginate
    def sizes(request: HttpRequest) -> list:
        return []

    api.get("/titles", response=list[AppTitle])(paginate(titles))
    with pytest.raises(ImproperlyConfigured, match=r"tests\.(test_rules|app\.serializers)\.Title 和 tests\.\S+\.Title"):
        _ = api.urls


def titles(request: HttpRequest) -> list:
    return []


def test_same_named_classes_nested_in_differently_named_schemas_fail_at_startup() -> None:
    """Title 在 Shelf 和 Rack 的字段里, 一个是返回类型, 一个是显式传的 response=."""
    title = type("Title", (Schema,), {"__module__": __name__, "__annotations__": {"size": int}})
    shelf = type("Shelf", (Schema,), {"__module__": __name__, "__annotations__": {"titles": list[title]}})
    rack = type("Rack", (Schema,), {"__module__": __name__, "__annotations__": {"top": AppTitle | None}})
    api = API(urls_namespace="same-named-nested")

    @api.get("/shelf", response=shelf)
    def shelf_view(request: HttpRequest) -> object:
        return shelf(titles=[])

    api.get("/rack", response={200: rack}, operation_id="rack")(plain)
    with pytest.raises(ImproperlyConfigured, match=r"Title 和 .*Title.*同名 \(Title\)"):
        _ = api.urls
    alone = API(urls_namespace="same-named-alone")
    alone.get("/shelf", response=shelf)(shelf_view)
    assert alone.urls  # 只有一个 Title 时照常


def test_same_named_classes_returned_by_computed_fields_fail_at_startup() -> None:
    """Title 是 Shelf 的计算字段 (computed_field) 返回的类, 另一个 Title 是别的接口的返回类型."""
    title = type("Title", (Schema,), {"__module__": __name__, "__annotations__": {"size": int}})

    class Shelf(Schema):
        @computed_field(return_type=title)
        @property
        def top(self) -> object:
            return title(size=1)

    api = API(urls_namespace="same-named-computed")

    @api.get("/shelf", response=Shelf)
    def shelf_view(request: HttpRequest) -> Shelf:
        return Shelf()

    api.get("/titles", response=list[AppTitle])(paginate(titles))
    with pytest.raises(ImproperlyConfigured, match=r"Title 和 .*Title.*同名 \(Title\)"):
        _ = api.urls


def plain(request: HttpRequest) -> dict:
    return {}
