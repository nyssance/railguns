"""写入: 创建, 修改, 部分修改.

Django 的 ORM 照常保存 (信号, save(), db_default 都生效). 响应体就是随后 GET 的结果, 所有者取自令牌.
请求体是 ModelSchema, 由 ninja 校验: 错误的 loc 是 ["body", 字段名].
"""

import json
import logging
from contextlib import ExitStack, suppress
from contextvars import copy_context
from threading import Thread, current_thread
from types import SimpleNamespace
from unittest import mock
lazy from collections.abc import Callable

import psycopg
import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models.signals import post_save
from django.db.transaction import Atomic
from django.test import Client
from django.test.utils import CaptureQueriesContext
lazy from django.contrib.auth.models import Permission, User
lazy from django.db.models import Model

from railguns.endpoints import REQUEST, atomic, join
from railguns.models import IdempotencyKey
from railguns.rest_framework.generics import CONSTRAINTS, violation
lazy from railguns.rest_framework.actions import Actor

from .app import routers, services
from .app.endpoints import ArticleDetail, ArticleList, NoteList, PostList, api
from .app.models import Article, LoudArticle, Note, Post
from .app.serializers import Publish, Published
from .base import user
from .test_auth import login

pytestmark = pytest.mark.django_db(transaction=True)  # 违反约束的写入会让测试外层的事务不能再用
type Reply = tuple[int, dict]  # (状态码, 响应体)
TAKEN = {"loc": ["title"], "msg": "这个值已经存在。", "type": "unique"}


@pytest.fixture
def http() -> Client:
    """Django 的测试客户端.

    Returns:
        客户端.

    """
    return Client()


@pytest.fixture
def amy() -> User:
    """Post 没有 user_id 列, 默认要 Django 的模型权限: amy 有 app.add_post.

    Returns:
        用户.

    """
    amy = user("amy")
    amy.user_permissions.add(Permission.objects.get(codename="add_post"))
    return amy


@pytest.fixture
def token(http: Client, amy: User) -> str:
    return login(http, amy.username)["access"]


def call(http: Client, method: str, path: str, body: dict | None = None, token: str | None = None) -> Reply:
    """用 method 请求 地址, 带 JSON 请求体和访问令牌 token.

    Returns:
        (状态码, 响应体).

    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    send = getattr(http, method.lower())
    response = send(path, json.dumps(body or {}), content_type="application/json", headers=headers)
    return response.status_code, json.loads(response.content)


def get(http: Client, path: str) -> Reply:
    response = http.get(path)
    return response.status_code, json.loads(response.content)


def article(owner: User, title: str = "mine", **fields: object) -> Article:
    return Article.objects.create(user_id=owner.pk, username=owner.username, title=title, **fields)


# 创建


def test_create_answers_201_with_the_following_get(http: Client, amy: User, token: str) -> None:
    status, body = call(http, "POST", "/articles", {"title": "new", "tags": "a#b"}, token)
    assert status == 201, body
    assert (body["title"], body["user_id"], body["username"], body["tag_list"]) == ("new", amy.pk, "amy", ["a", "b"])
    assert body["created_time"]
    assert get(http, f"/articles/{body["id"]}") == (200, body)


def test_the_body_is_the_following_get(http: Client, amy: User, token: str) -> None:
    """db_default 的 rank 由数据库生成, 也在响应里. 请求体里的 user_id 被忽略. 默认的响应里没有 is_active."""
    for title in ("a", "b"):
        status, body = call(http, "POST", "/notes", {"title": title, "user_id": 999}, token)
        assert status == 201, body
        assert (body["title"], body["rank"], body["user_id"]) == (title, 7, amy.pk)
        assert "is_active" not in body
        assert get(http, f"/notes/{body["id"]}") == (200, body)
    assert Note.objects.count() == 2


@pytest.mark.parametrize("path", ["/articles", "/drafts"])
def test_the_owner_comes_from_the_token(http: Client, amy: User, token: str, path: str) -> None:
    assert call(http, "POST", path, {"title": path}, token)[0] == 201
    created = Article.objects.get(title=path)
    assert (created.user_id, created.username) == (amy.pk, "amy")


def test_read_only_fields_in_the_body_are_ignored(http: Client, amy: User, token: str) -> None:
    body = {"title": "x", "id": 777, "user_id": 999, "username": "mallory", "created_time": "2000-01-01T00:00:00Z"}
    assert call(http, "POST", "/articles", body, token)[0] == 201
    created = Article.objects.get(title="x")
    assert created.pk != 777
    assert (created.user_id, created.username) == (amy.pk, "amy")
    assert created.created_time.year > 2000


@pytest.mark.usefixtures("amy")
def test_writes_need_login_by_default(http: Client) -> None:
    assert call(http, "POST", "/articles", {"title": "x"}) == (
        401,
        {"code": "not_authenticated", "detail": "Unauthorized"},
    )
    assert Article.objects.count() == 0


def test_queries(http: Client, token: str) -> None:
    """创建: 读用户 (所有者字段), INSERT, 没有保存点. 认证不读库. 表的约束每个进程只内省一次, 在第一次写之前.

    只写 default 的请求不碰别的库: other 不取连接 (join 只在写到一个库时加入).
    """
    assert call(http, "POST", "/articles", {"title": "first"}, token)[0] == 201
    connections["other"].close()
    with CaptureQueriesContext(connection) as created:
        status, body = call(http, "POST", "/articles", {"title": "a"}, token)
    assert status == 201, body
    sql = [query["sql"].split(" ")[0] for query in created.captured_queries]
    assert sql == ["BEGIN", "SELECT", "INSERT", "COMMIT"], created.captured_queries
    assert created[1]["sql"].startswith('SELECT "auth_user"')
    assert connections["other"].connection is None


def test_a_user_that_is_gone_or_inactive_creates_nothing(http: Client, amy: User, token: str) -> None:
    amy.is_active = False
    amy.save()
    for path in ("/notes", "/articles"):
        assert call(http, "POST", path, {"title": path}, token) == (
            401,
            {"code": "not_authenticated", "detail": "用户不存在或已停用。"},
        ), path
    amy.delete()
    assert call(http, "POST", "/notes", {"title": "x"}, token)[0] == 401
    assert (Note.objects.count(), Article.objects.count()) == (0, 0)


def saved_as(view: type, **values: object) -> mock._patch:
    """perform_create 跳过模型校验, 直接按 values 保存: 让数据库的约束来拦.

    Returns:
        替换 view.perform_create 的 patch.

    """

    def create(endpoint: object, obj: Model) -> None:
        for name, value in values.items():
            setattr(obj, name, value)
        obj.save(force_insert=True)

    return mock.patch.object(view, "perform_create", create)


def test_a_unique_violation_is_409_and_other_integrity_errors_are_500(
    http: Client, amy: User, token: str, caplog: pytest.LogCaptureFixture
) -> None:
    Note.objects.create(user_id=amy.pk, title="taken")
    assert call(http, "POST", "/notes", {"title": "taken"}, token) == (
        409,
        {"code": "conflict", "detail": "已经存在相同的记录。", "fields": [TAKEN]},
    )
    # 别的完整性错误 (这里是非空约束) 照旧是 500, 记一条日志
    with caplog.at_level(logging.ERROR, logger="django.request"), saved_as(PostList, title=None):
        reply = call(http, "POST", "/posts", {"title": "p", "category_id": 1}, token)
    assert reply == (500, {"code": "internal_error", "detail": "Internal Server Error"})
    [record] = [record for record in caplog.records if record.levelno == logging.ERROR]
    exc_info = record.exc_info
    assert exc_info
    assert isinstance(exc_info[1], IntegrityError)
    assert isinstance(exc_info[1].__cause__, psycopg.errors.NotNullViolation)
    assert (Note.objects.count(), Post.objects.count()) == (1, 0)


def test_a_check_violation_is_422_with_the_constraint_name(http: Client, token: str) -> None:
    """数据库的检查约束 (id 列不能是负数): 422, detail 里是约束名, 不是 500."""
    with saved_as(PostList, category_id=-1):
        status, body = call(http, "POST", "/posts", {"title": "p", "category_id": 1}, token)
    assert (status, body["code"]) == (422, "validation"), body
    assert body["fields"] == [
        {"loc": ["body", "category_id"], "msg": "违反检查约束 app_post_category_id_check。", "type": "check_violation"}
    ]
    assert Post.objects.count() == 0


def test_bounds_of_the_model_are_in_the_input(http: Client, token: str) -> None:
    """PositiveBigIntegerField 是 >= 0, 整数列不超过数据库的范围: 422, 不进数据库."""
    for body in ({"title": "p", "category_id": -1}, {"title": "p", "category_id": 2**63}):
        status, reply = call(http, "POST", "/posts", body, token)
        assert (status, reply["fields"][0]["loc"]) == (422, ["body", "category_id"]), reply
    status, reply = call(http, "POST", "/articles", {"title": "a", "score": 2**31}, token)
    assert (status, reply["fields"][0]["loc"]) == (422, ["body", "score"]), reply
    assert (Post.objects.count(), Article.objects.count()) == (0, 0)


@pytest.mark.parametrize(
    ("error", "loc"), [({"title": "不行。"}, ["body", "title"]), ("整个不行。", ["body"])], ids=["field", "object"]
)
def test_model_validation_runs_before_saving(
    http: Client, amy: User, token: str, error: object, loc: list[str]
) -> None:
    """Model.clean 和字段的 validators: 和请求体的校验一样是 422. 创建和修改都校验."""
    mine = Note.objects.create(user_id=amy.pk, title="mine")

    def clean(note: Note) -> None:
        if note.title == "bad":
            raise ValidationError(error)

    expected = (
        422,
        {
            "code": "validation",
            "detail": "Request validation failed",
            "fields": [{"loc": loc, "msg": error["title"] if isinstance(error, dict) else error, "type": "invalid"}],
        },
    )
    with mock.patch.object(Note, "clean", clean):
        assert call(http, "POST", "/notes", {"title": "bad"}, token) == expected
        assert call(http, "PATCH", f"/notes/{mine.pk}", {"title": "bad"}, token) == expected
        assert call(http, "PUT", f"/notes/{mine.pk}", {"title": "bad"}, token) == expected
        assert call(http, "POST", "/notes", {"title": "good"}, token)[0] == 201
    assert sorted(Note.objects.values_list("title", flat=True)) == ["good", "mine"]


# db_default: 可以不传, 不传时用数据库的默认值


def test_a_db_default_column_can_be_written(http: Client, amy: User, token: str) -> None:
    status, body = call(http, "POST", "/notes", {"title": "a", "rank": 3}, token)
    assert (status, body["rank"]) == (201, 3), body
    pk = body["id"]
    assert call(http, "POST", "/notes", {"title": "b"}, token)[1]["rank"] == 7  # 不传: 数据库的默认值
    assert call(http, "PATCH", f"/notes/{pk}", {"title": "c"}, token)[1]["rank"] == 3  # 不传: 不变
    assert call(http, "PUT", f"/notes/{pk}", {"title": "d"}, token)[1]["rank"] == 3  # PUT 不传: 保持原值
    assert call(http, "PATCH", f"/notes/{pk}", {"rank": 5}, token)[1]["rank"] == 5
    for method, path in (("POST", "/notes"), ("PATCH", f"/notes/{pk}"), ("PUT", f"/notes/{pk}")):
        status, body = call(http, method, path, {"title": "e", "rank": None}, token)  # 不能为空的列不接受 null
        assert (status, body["fields"][0]["loc"]) == (422, ["body", "rank"]), (method, body)
    assert Note.objects.get(pk=pk).rank == 5
    assert Note.objects.filter(user_id=amy.pk).count() == 2


@pytest.mark.usefixtures("amy")
def test_a_body_that_does_not_validate_lists_every_field(http: Client, token: str) -> None:
    status, body = call(http, "POST", "/articles", {"score": "many", "is_active": "maybe"}, token)
    assert (status, body["code"], set(body)) == (422, "validation", {"code", "detail", "fields"})
    assert {(tuple(field["loc"]), field["type"]) for field in body["fields"]} == {
        (("body", "title"), "missing"),
        (("body", "score"), "int_parsing"),
        (("body", "is_active"), "bool_parsing"),
    }


@pytest.mark.usefixtures("amy")
def test_the_model_constraints_are_validated(http: Client, token: str) -> None:
    """最大长度和 choices 来自模型: 422, 不进数据库."""
    status, body = call(http, "POST", "/articles", {"title": "x" * 256}, token)
    assert (status, body["fields"][0]["loc"], body["fields"][0]["type"]) == (422, ["body", "title"], "string_too_long")
    status, body = call(http, "POST", "/posts", {"title": "p", "kind": "ad", "category_id": 1}, token)
    assert (status, body["fields"][0]["loc"]) == (422, ["body", "kind"])
    status, body = call(http, "POST", "/posts", {"title": "p", "kind": "note", "category_id": 1}, token)
    assert (status, body["kind"]) == (201, "note")
    assert call(http, "POST", "/posts", {"title": "q", "category_id": 1}, token)[1]["kind"] == "news"  # 模型的默认值
    assert Article.objects.count() == 0


# Django 的写法照常生效: 覆盖的方法, save(), 信号


def test_an_overridden_perform_create(http: Client, amy: User, token: str) -> None:
    status, body = call(http, "POST", "/stamped/notes", {"title": "a"}, token)
    assert (status, body["title"], body["user_id"], body["rank"]) == (201, "a!", amy.pk, 7)
    assert Note.objects.filter(title="a!", user_id=amy.pk).exists()


def test_a_model_with_a_custom_save(http: Client, token: str) -> None:
    status, body = call(http, "POST", "/loud/articles", {"title": "a", "summary": "quiet"}, token)
    assert (status, body["summary"]) == (201, "saved")
    assert Article.objects.get(pk=body["id"]).summary == "saved"
    assert get(http, f"/readonly/articles/{body["id"]}") == (200, body)


def test_a_model_with_a_post_save_receiver(http: Client, token: str) -> None:
    received = []

    def receiver(*, instance: Note, created: bool, **_: object) -> None:
        received.append((instance.title, created))

    post_save.connect(receiver, sender=Note)
    try:
        status, body = call(http, "POST", "/notes", {"title": "a"}, token)
    finally:
        post_save.disconnect(receiver, sender=Note)
    assert status == 201, body
    assert received == [("a", True)]
    assert get(http, f"/notes/{body["id"]}") == (200, body)


# 修改


def test_owner_can_patch(http: Client, amy: User, token: str) -> None:
    mine = article(amy, summary="keep", score=5)
    status, body = call(http, "PATCH", f"/articles/{mine.pk}", {"title": "changed"}, token)
    assert status == 200, body
    assert (body["title"], body["summary"], body["score"]) == ("changed", "keep", 5)  # 没传的字段不变
    assert get(http, f"/articles/{mine.pk}") == (200, body)


def test_put_replaces_every_writable_field(http: Client, amy: User, token: str) -> None:
    mine = article(amy, "old", summary="keep?", score=5)
    status, body = call(http, "PUT", f"/articles/{mine.pk}", {"title": "new"}, token)
    assert status == 200, body
    mine.refresh_from_db()
    assert (mine.title, mine.summary, mine.score) == ("new", "", 0)
    assert call(http, "PUT", f"/articles/{mine.pk}", {}, token)[1]["fields"][0]["loc"] == ["body", "title"]


def concurrently(**values: object) -> mock._patch:
    """取到这一行之后, 保存之前, 另一个请求改了它的别的列.

    Returns:
        替换 ArticleDetail.perform_update 的 patch.

    """
    original = ArticleDetail.perform_update

    def update(view: ArticleDetail, obj: Model) -> None:
        Article.objects.filter(pk=obj.pk).update(**values)
        original(view, obj)

    return mock.patch.object(ArticleDetail, "perform_update", update)


def test_patch_saves_only_the_columns_it_changes(http: Client, amy: User, token: str) -> None:
    mine = article(amy, summary="keep", score=5)
    with concurrently(score=99, summary="theirs"):
        assert call(http, "PATCH", f"/articles/{mine.pk}", {"title": "changed"}, token)[0] == 200
    before = mine.updated_time
    mine.refresh_from_db()
    assert (mine.title, mine.score, mine.summary) == ("changed", 99, "theirs")
    assert mine.updated_time > before  # auto_now 的列照样更新


def test_put_saves_the_body_but_not_the_other_columns(http: Client, amy: User, token: str) -> None:
    mine = article(amy, "old", score=5)
    with concurrently(username="renamed"):
        assert call(http, "PUT", f"/articles/{mine.pk}", {"title": "new"}, token)[0] == 200
    mine.refresh_from_db()
    assert (mine.title, mine.score, mine.username) == ("new", 0, "renamed")


def test_columns_changed_by_perform_update_are_saved(http: Client, amy: User, token: str) -> None:
    mine = article(amy, score=5)
    original = ArticleDetail.perform_update

    def update(view: ArticleDetail, obj: Model) -> None:
        obj.score = 7
        original(view, obj)

    with mock.patch.object(ArticleDetail, "perform_update", update):
        assert call(http, "PATCH", f"/articles/{mine.pk}", {"title": "x"}, token)[0] == 200
    mine.refresh_from_db()
    assert (mine.title, mine.score) == ("x", 7)


def test_a_model_with_a_custom_save_saves_only_what_changed(http: Client, amy: User, token: str) -> None:
    """覆盖了 save() 的模型也只保存改了的列, 保存一次: 同时修改的 score 不被覆盖.

    save() 自己改的 summary 由它自己加到 update_fields.
    """
    mine = article(amy, summary="quiet")
    original = ArticleDetail.get_object

    def concurrently(view: ArticleDetail) -> Model:
        obj = original(view)
        Article.objects.filter(pk=mine.pk).update(score=99)  # 另一个请求在取到之后改了 score
        return obj

    with (
        mock.patch.object(ArticleDetail, "get_queryset", return_value=LoudArticle.objects.all()),
        mock.patch.object(ArticleDetail, "get_object", concurrently),
        mock.patch.object(LoudArticle, "save", autospec=True, side_effect=LoudArticle.save) as save,
        CaptureQueriesContext(connection) as patched,
    ):
        assert call(http, "PATCH", f"/articles/{mine.pk}", {"title": "x"}, token)[0] == 200
    assert save.call_count == 1  # save() 的副作用 (计数, 信号) 每个请求一次
    mine.refresh_from_db()
    assert (mine.title, mine.summary, mine.score) == ("x", "saved", 99)
    updates = [query["sql"] for query in patched.captured_queries if query["sql"].startswith("UPDATE")]
    assert len(updates) == 2, updates  # 另一个请求的, 请求体的列和 save() 改的 summary
    assert '"summary"' in updates[1]
    assert '"score"' not in updates[1]


# 写的事务包括响应的校验和渲染, 和提交时的错误


def test_a_response_that_does_not_validate_rolls_the_write_back(http: Client, amy: User, token: str) -> None:
    original = ArticleList.create

    def create(view: ArticleList, data: object) -> dict:
        return {"id": original(view, data).pk}  # 少了必填的字段

    with mock.patch.object(ArticleList, "create", create):
        assert call(http, "POST", "/articles", {"title": "a"}, token)[0] == 500
    mine = article(amy, "draft")
    with mock.patch.object(services, "publish", return_value={"id": mine.pk}):
        assert call(http, "POST", f"/articles/{mine.pk}/publish", {"title": "live"}, token)[0] == 500
    assert list(Article.objects.values_list("title", flat=True)) == ["draft"]


def test_a_hook_that_fails_after_saving_leaves_nothing(http: Client, token: str) -> None:
    original = ArticleList.perform_create

    def create(view: ArticleList, obj: Model) -> None:
        original(view, obj)
        msg = "after saving"
        raise RuntimeError(msg)

    with mock.patch.object(ArticleList, "perform_create", create):
        assert call(http, "POST", "/articles", {"title": "a"}, token)[0] == 500
    assert Article.objects.count() == 0


def test_other_user_is_refused_but_can_read(http: Client, amy: User) -> None:
    mine = article(amy)
    user("bob")
    bob = login(http, "bob")["access"]
    for method in ("PATCH", "PUT"):
        assert call(http, method, f"/articles/{mine.pk}", {"title": "stolen"}, bob) == (
            403,
            {"code": "permission_denied", "detail": "您没有执行该操作的权限。"},
        )
    assert get(http, f"/articles/{mine.pk}")[0] == 200
    mine.refresh_from_db()
    assert mine.title == "mine"


def test_anonymous_is_refused(http: Client, amy: User) -> None:
    mine = article(amy)
    assert call(http, "PATCH", f"/articles/{mine.pk}", {"title": "x"})[1]["code"] == "not_authenticated"


def test_read_only_fields_cannot_be_changed(http: Client, amy: User, token: str) -> None:
    mine = article(amy)
    bob = user("bob")
    body = {"title": "ok", "id": 555, "user_id": bob.pk, "username": "bob"}
    assert call(http, "PATCH", f"/articles/{mine.pk}", body, token)[0] == 200
    pk = mine.pk
    mine.refresh_from_db()
    assert (mine.pk, mine.user_id, mine.username, mine.title) == (pk, amy.pk, "amy", "ok")
    assert not Article.objects.filter(pk=555).exists()


def test_owner_can_reach_an_inactive_row_for_writing(http: Client, amy: User, token: str) -> None:
    mine = article(amy, is_active=False)
    assert get(http, f"/articles/{mine.pk}")[0] == 404
    status, body = call(http, "PATCH", f"/articles/{mine.pk}", {"is_active": True}, token)
    assert (status, body["is_active"]) == (200, True)


def test_a_missing_object_is_404(http: Client, token: str) -> None:
    assert call(http, "PATCH", "/articles/99999", {"title": "x"}, token) == (
        404,
        {"code": "not_found", "detail": "未找到。"},
    )


def test_an_update_to_a_taken_value_is_409(http: Client, amy: User, token: str) -> None:
    Note.objects.create(user_id=amy.pk, title="taken")
    mine = Note.objects.create(user_id=amy.pk, title="mine")
    status, body = call(http, "PATCH", f"/notes/{mine.pk}", {"title": "taken"}, token)
    assert (status, body["code"], body["fields"]) == (409, "conflict", [TAKEN])
    assert Note.objects.get(pk=mine.pk).title == "mine"


def test_a_wrong_method_is_ninja_plain_405(http: Client, amy: User) -> None:
    response = http.delete(f"/articles/{article(amy).pk}")
    assert response.status_code == 405
    assert set(response["Allow"].split(", ")) == {"GET", "PUT", "PATCH"}


# 例外: fields 和 read_only_fields


@pytest.mark.usefixtures("amy")
def test_fields_and_read_only_fields(http: Client, token: str) -> None:
    status, body = call(http, "POST", "/scores", {"title": "x", "score": 9, "summary": "no"}, token)
    assert status == 201, body
    assert body == {"id": body["id"], "title": "x", "score": 0}  # 只有 fields 里的列; score 只读, 请求体里的被忽略
    assert not Article.objects.get(pk=body["id"]).summary
    listed = http.get("/scores", headers={"Authorization": f"Bearer {token}"}).json()
    assert listed["results"] == [body]


def test_a_constraint_that_is_not_known_has_no_fields() -> None:
    cause = Exception()
    cause.sqlstate, cause.diag = "23505", SimpleNamespace(constraint_name="somebody_elses")
    exc = IntegrityError()
    exc.__cause__ = cause
    error = violation(Note, exc)
    assert error is not None
    assert error.fields == []
    cause.sqlstate = "23502"  # 非空约束: 不是 409
    assert violation(Note, exc) is None


def violate_a_constraint_added_after_the_start(http: Client, amy: User, token: str) -> None:
    """缓存里去掉 Note 标题的唯一约束 (像是进程启动之后迁移加的): 违反它时重新内省一次, 409 里照样有字段."""
    with connection.cursor() as cursor:
        found = connection.introspection.get_constraints(cursor, "app_note")
    [name] = [name for name, c in found.items() if c["unique"] and c["columns"] == ["title"] and not c["primary_key"]]
    Note.objects.create(user_id=amy.pk, title="taken")
    assert call(http, "POST", "/notes", {"title": "a"}, token)[0] == 201  # 内省过了
    cached = CONSTRAINTS["default", "app_note"]
    with mock.patch.dict(CONSTRAINTS, {("default", "app_note"): {k: v for k, v in cached.items() if k != name}}):
        status, body = call(http, "POST", "/notes", {"title": "taken"}, token)
        assert CONSTRAINTS["default", "app_note"][name] == ["title"]
    assert (status, body["code"], body["fields"]) == (409, "conflict", [TAKEN])


def test_a_constraint_added_after_the_start_is_found_on_the_first_miss(http: Client, amy: User, token: str) -> None:
    violate_a_constraint_added_after_the_start(http, amy, token)


@pytest.mark.django_db
def test_a_constraint_added_after_the_start_is_found_inside_the_test_transaction(
    http: Client, amy: User, token: str
) -> None:
    """测试外层的事务里: 另一个连接看不到这个事务的数据, 但看得到已经提交的表结构."""
    assert connection.in_atomic_block
    violate_a_constraint_added_after_the_start(http, amy, token)


@pytest.fixture
def deferred_title() -> object:
    """Article 的标题唯一, 提交时才检查 (DEFERRABLE INITIALLY DEFERRED)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE app_article ADD CONSTRAINT article_title_deferred UNIQUE (title) DEFERRABLE INITIALLY DEFERRED"
        )
    yield
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE app_article DROP CONSTRAINT article_title_deferred")


@pytest.mark.usefixtures("deferred_title")
def test_a_violation_at_commit_is_409_in_the_error_format(http: Client, token: str) -> None:
    assert call(http, "POST", "/articles", {"title": "a"}, token)[0] == 201
    status, body = call(http, "POST", "/articles", {"title": "a"}, token)
    assert (status, body["code"]) == (409, "conflict")
    assert Article.objects.count() == 1


def stacked(path: str) -> object:
    """POST path 的 run 下面再叠一层 decorate_view (普通函数, 不是绑定的方法): atomic 包的是这个函数.

    Returns:
        替换 run 的 mock.

    """
    view = next(bound.path_operations[path] for bound in api._get_bound_routers() if path in bound.path_operations)
    operation = next(op for op in view.operations if op.methods == ["POST"])
    inner = operation.run.__wrapped__

    def plain(request: object, **kwargs: object) -> object:
        return inner(request, **kwargs)

    return mock.patch.object(operation, "run", atomic(plain, idempotent=True))


@pytest.mark.usefixtures("deferred_title")
def test_a_violation_at_commit_under_a_stacked_decorator_is_409(http: Client, token: str) -> None:
    """API 上的接口 (/articles) 和挂上去的 Router 上的 (/notes) 都由请求所在的 API 转成错误格式."""
    with stacked("/articles"):
        assert call(http, "POST", "/articles", {"title": "a"}, token)[0] == 201
        status, body = call(http, "POST", "/articles", {"title": "a"}, token)
    assert (status, body["code"]) == (409, "conflict")
    with stacked("/notes"), mock.patch("railguns.rest_framework.idempotency.store", side_effect=RuntimeError("x")):
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "k1"}
        response = http.post("/notes", json.dumps({"title": "n"}), content_type="application/json", headers=headers)
    assert (response.status_code, json.loads(response.content)["code"]) == (500, "internal_error")


def test_a_failure_storing_the_response_is_500_in_the_error_format(http: Client, token: str) -> None:
    with mock.patch("railguns.rest_framework.idempotency.store", side_effect=RuntimeError("storage")):
        status, body = call_with_key(http, {"title": "a"}, token, "k1")
    assert (status, body) == (500, {"code": "internal_error", "detail": "Internal Server Error"})
    assert Article.objects.count() == 0


# 写到别的库: 请求的事务开在每个库上


def call_with_key(http: Client, body: dict, token: str, key: str) -> Reply:
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
    response = http.post("/articles", json.dumps(body), content_type="application/json", headers=headers)
    return response.status_code, json.loads(response.content)


@pytest.fixture
def elsewhere() -> object:
    """Article 和幂等键都路由到 other 库."""
    with mock.patch.object(routers, "ROUTED", {"app.Article", "railguns.IdempotencyKey"}):
        yield


@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.usefixtures("elsewhere")
def test_a_failed_write_to_another_database_leaves_nothing_and_can_be_retried(http: Client, token: str) -> None:
    """处理函数在保存之后失败: other 库里的行, 幂等键的锁和占位的行都随请求回滚, 同一个键重试照常创建, 再重试是重放."""
    original = ArticleList.perform_create

    def create(view: ArticleList, obj: Model) -> None:
        original(view, obj)
        assert connections["other"].in_atomic_block
        msg = "after saving"
        raise RuntimeError(msg)

    with mock.patch.object(ArticleList, "perform_create", create):
        assert call_with_key(http, {"title": "a"}, token, "k1")[0] == 500
    assert not Article.objects.using("other").exists()
    assert not IdempotencyKey.objects.using("other").exists()
    with CaptureQueriesContext(connections["other"]) as other, CaptureQueriesContext(connection) as default:
        created = call_with_key(http, {"title": "a"}, token, "k1")
    assert created[0] == 201, created
    # default 只读所有者的用户. other: 锁, 查键, 占住键, INSERT, 写上响应, 一起提交
    assert [query["sql"].split(" ")[0] for query in default.captured_queries] == ["BEGIN", "SELECT", "COMMIT"]
    assert [query["sql"].split(" ")[0] for query in other.captured_queries] == [
        "BEGIN",
        "SELECT",
        "SELECT",
        "INSERT",
        "INSERT",
        "UPDATE",
        "COMMIT",
    ]
    assert call_with_key(http, {"title": "a"}, token, "k1") == created
    assert Article.objects.using("other").count() == IdempotencyKey.objects.using("other").count() == 1


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_another_database_joins_the_request_when_it_is_written(http: Client, token: str) -> None:
    """Note 路由到 other, 不带幂等键: other 在保存时才加入请求的事务 (join), 先于 default 提交; 失败时一起回滚."""
    original = NoteList.perform_create

    def create(view: NoteList, obj: Model) -> None:
        original(view, obj)
        msg = "after saving"
        raise RuntimeError(msg)

    with mock.patch.object(routers, "ROUTED", {"app.Note"}):
        with mock.patch.object(NoteList, "perform_create", create):
            assert call(http, "POST", "/notes", {"title": "a"}, token)[0] == 500
        assert not Note.objects.using("other").exists()
        with CaptureQueriesContext(connections["other"]) as other, CaptureQueriesContext(connection) as default:
            assert call(http, "POST", "/notes", {"title": "a"}, token)[0] == 201
        assert Note.objects.using("other").count() == 1
    assert [query["sql"].split(" ")[0] for query in default.captured_queries] == ["BEGIN", "SELECT", "COMMIT"]
    assert [query["sql"].split(" ")[0] for query in other.captured_queries] == ["BEGIN", "INSERT", "COMMIT"]
    join("other")  # 请求之外什么都不做
    assert not connections["other"].in_atomic_block


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_a_caught_database_error_on_a_joined_database_rolls_everything_back(http: Client, token: str) -> None:
    """处理函数接住了 other 上的数据库错误 (没有保存点) 返回成功: other 要回滚, 所以全部回滚, 幂等键也不留, 500."""
    original = NoteList.perform_create

    def create(view: NoteList, obj: Model) -> None:
        original(view, obj)
        with suppress(IntegrityError):
            Note.objects.using("other").create(user_id=1, title=obj.title)  # 违反唯一约束

    with mock.patch.object(routers, "ROUTED", {"app.Note"}), mock.patch.object(NoteList, "perform_create", create):
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "k1"}
        response = http.post("/notes", json.dumps({"title": "a"}), content_type="application/json", headers=headers)
    assert (response.status_code, json.loads(response.content)["code"]) == (500, "internal_error")
    assert not Note.objects.using("other").exists()
    assert not IdempotencyKey.objects.exists()


def publish_with(http: Client, amy: User, token: str, work: Callable[[], None], title: str = "one") -> Reply:
    """业务接口 /articles/{pk}/publish 的业务函数先执行 work.

    Returns:
        (状态码, 响应体).

    """
    article = Article.objects.create(user_id=amy.pk, username="amy", title="draft")
    original = services.publish

    def publish(actor: Actor, pk: int, data: Publish) -> Published:
        work()
        return original(actor, pk, data)

    with mock.patch.object(services, "publish", publish):
        return call(http, "POST", f"/articles/{article.pk}/publish", {"title": title}, token)


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_join_inside_an_atomic_block_of_the_business_code_is_an_error(http: Client, amy: User, token: str) -> None:
    """业务代码先开了 other 的 atomic 再 join: 请求的保存点会比这个块活得长, 不能加入, 报错 (500), 什么都不留下."""

    def work() -> None:
        Note.objects.create(user_id=amy.pk, title="default")
        with transaction.atomic(using="other"):
            Note.objects.using("other").create(user_id=amy.pk, title="other")
            join("other")

    assert publish_with(http, amy, token, work) == (500, {"code": "internal_error", "detail": "Internal Server Error"})
    assert not Note.objects.exists()
    assert not Note.objects.using("other").exists()
    assert Article.objects.get().title == "draft"


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_join_before_an_atomic_block_of_the_business_code(http: Client, amy: User, token: str) -> None:
    """先 join 再开自己的 atomic: 它是请求事务里的保存点, 随请求提交."""

    def work() -> None:
        join("other")
        with transaction.atomic(using="other"):
            Note.objects.using("other").create(user_id=amy.pk, title="other")

    assert publish_with(http, amy, token, work)[0] == 200
    assert Note.objects.using("other").count() == 1


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_a_transaction_opened_before_the_request_is_joined(http: Client, amy: User, token: str) -> None:
    """请求开始前 other 已经在事务里 (测试外层的事务, ATOMIC_REQUESTS): 照常加入, 错误响应时 other 的写入也回滚."""

    def work() -> None:
        join("other")
        Note.objects.using("other").create(user_id=amy.pk, title="other")

    with transaction.atomic(using="other"):
        assert publish_with(http, amy, token, work, title="dup")[0] == 409
        assert not Note.objects.using("other").exists()
        transaction.set_rollback(True, using="other")


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_join_inside_an_atomic_block_under_an_outer_transaction_is_an_error(
    http: Client, amy: User, token: str
) -> None:
    """请求开始前 other 已经在事务里, 业务代码又开了自己的 atomic 再 join: 一样报错 (按事务的层数判断)."""

    def work() -> None:
        with transaction.atomic(using="other"):
            join("other")

    with transaction.atomic(using="other"):
        assert publish_with(http, amy, token, work)[0] == 500


@pytest.fixture
def request_transaction() -> object:
    """像写的请求一样: 只有 default 在事务里."""
    with ExitStack() as stack:
        stack.enter_context(transaction.atomic())
        token = REQUEST.set((stack, ["default"], current_thread(), {}))
        yield
        REQUEST.reset(token)


@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.usefixtures("request_transaction")
def test_a_database_that_failed_to_enter_is_not_joined() -> None:
    """进入事务失败 (连接失败) 被业务代码接住: 这个库没有加入, 下一次 join 照常进入."""
    with mock.patch.object(Atomic, "__enter__", side_effect=OperationalError("down")), pytest.raises(OperationalError):
        join("other")
    assert not connections["other"].in_atomic_block
    join("other")
    assert connections["other"].in_atomic_block


@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.usefixtures("request_transaction")
def test_join_from_another_thread_is_an_error() -> None:
    """copy_context() 里的线程看得到请求的事务, 但用自己的连接: join 报错, 不让它的写入自动提交."""
    errors: list[Exception] = []

    def work() -> None:
        try:
            join("other")
        except RuntimeError as exc:
            errors.append(exc)

    thread = Thread(target=copy_context().run, args=(work,))
    thread.start()
    thread.join()
    assert len(errors) == 1
    assert "只能在处理请求的线程里调用" in str(errors[0])
