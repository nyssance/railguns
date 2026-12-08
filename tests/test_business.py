"""业务接口: 服务的结果, 业务错误, 回滚, 日志, 分页, 返回类型和接口名."""

import json
import logging

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.http import HttpRequest
from django.test import Client, RequestFactory
from ninja.pagination import paginate
from ninja.testing import TestClient

from railguns import auth
from railguns.endpoints import API, Router
from railguns.rest_framework.actions import Actor
from railguns.rest_framework.errors import NotAuthenticated

from .app.endpoints import DraftCreate
from .app.models import Article
from .app.serializers import Published, Title
from .base import user
from .test_auth import login

pytestmark = pytest.mark.django_db
type Reply = tuple[int, dict]  # (状态码, 响应体)


@pytest.fixture
def http() -> Client:
    """Django 的测试客户端.

    Returns:
        客户端.

    """
    return Client()


@pytest.fixture
def article() -> Article:
    """用户 amy 的草稿, 另有用户 bob 和员工 staff.

    Returns:
        草稿.

    """
    amy = user("amy")
    user("bob")
    user("staff", is_staff=True)
    return Article.objects.create(user_id=amy.pk, username="amy", title="draft")


GONE = {"code": "not_authenticated", "detail": "用户不存在或已停用。"}


def call(http: Client, method: str, path: str, body: dict | None = None, username: str | None = None) -> Reply:
    """用 method 请求 地址; username 不是 None 时先登录.

    Returns:
        (状态码, 响应体).

    """
    headers = {"Authorization": f"Bearer {login(http, username)["access"]}"} if username else {}
    if method == "GET":
        response = http.get(path, headers=headers)
    else:
        send = getattr(http, method.lower())
        response = send(path, json.dumps(body or {}), content_type="application/json", headers=headers)
    return response.status_code, json.loads(response.content)


def publish(http: Client, article: Article, username: str, title: str, pk: int | None = None) -> Reply:
    return call(http, "POST", f"/articles/{pk or article.pk}/publish", {"title": title}, username)


def errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == "django.request" and record.exc_info]


# 业务动作


def test_service_result_is_returned(http: Client, article: Article) -> None:
    assert publish(http, article, "amy", "live") == (200, {"id": article.pk, "title": "live"})


def test_actor_user_is_loaded_from_the_database(http: Client, article: Article) -> None:
    """是否员工不从令牌里读: 员工能改别人的文章, 普通用户不能."""
    assert publish(http, article, "staff", "by staff")[0] == 200
    assert publish(http, article, "bob", "by bob")[0] == 403


def test_a_user_gone_or_deactivated_after_login_is_401(http: Client, article: Article) -> None:
    """令牌还有效, 用户已删除或停用: actor.user 是 401, 不是 500; 停用的员工不再是员工."""
    headers = {"Authorization": f"Bearer {login(http, "staff")["access"]}"}
    get_user_model().objects.filter(username="staff").update(is_active=False)
    response = http.post(f"/articles/{article.pk}/publish", {"title": "x"}, "application/json", headers=headers)
    assert (response.status_code, response.json()) == (401, GONE)
    get_user_model().objects.filter(username="staff").delete()
    response = http.get("/me", headers=headers)
    assert (response.status_code, response.json()) == (401, GONE)
    article.refresh_from_db()
    assert article.title == "draft"


def test_an_actor_without_a_request_uses_the_same_rule(article: Article) -> None:
    assert Actor(article.user_id).user.get_username() == "amy"
    assert isinstance(Actor().user, AnonymousUser)
    get_user_model().objects.filter(pk=article.user_id).update(is_active=False)
    with pytest.raises(NotAuthenticated):
        _ = Actor(article.user_id).user


def test_business_errors_have_a_code(http: Client, article: Article) -> None:
    assert publish(http, article, "bob", "x") == (403, {"code": "permission_denied", "detail": "不是你的文章"})
    assert publish(http, article, "amy", "x", 99999) == (404, {"code": "not_found", "detail": "没有这篇文章"})
    assert publish(http, article, "amy", "dup") == (409, {"code": "published", "detail": "已经发布过"})


@pytest.mark.parametrize("title", ["dup", "boom"])
def test_failed_service_is_rolled_back(http: Client, article: Article, title: str) -> None:
    publish(http, article, "amy", title)
    article.refresh_from_db()
    assert article.title == "draft"


def test_unexpected_error_is_logged_once(http: Client, article: Article, caplog: pytest.LogCaptureFixture) -> None:
    assert publish(http, article, "amy", "boom") == (500, {"code": "internal_error", "detail": "Internal Server Error"})
    [record] = errors(caplog)
    assert getattr(record, "status_code", None) == 500  # log_response 加在记录上的


def test_business_errors_are_not_logged(http: Client, article: Article, caplog: pytest.LogCaptureFixture) -> None:
    publish(http, article, "bob", "x")
    assert errors(caplog) == []


def test_actor_user_and_anonymous_actor(http: Client, article: Article) -> None:
    assert call(http, "GET", "/whoami") == (200, {"user_id": None, "username": ""})
    assert call(http, "GET", "/whoami", username="amy") == (200, {"user_id": article.user_id, "username": "amy"})


def test_login_is_required_by_default(http: Client, article: Article) -> None:
    assert publish(http, article, "amy", "x")[0] == 200
    status, body = call(http, "POST", f"/articles/{article.pk}/publish", {"title": "x"})
    assert (status, body["code"]) == (401, "not_authenticated")


def test_a_body_that_does_not_validate(http: Client, article: Article) -> None:
    status, body = call(http, "POST", f"/articles/{article.pk}/publish", {}, "amy")
    assert (status, body["fields"]) == (422, [{"loc": ["body", "title"], "msg": "Field required", "type": "missing"}])


# 分页


@pytest.fixture
def titles() -> None:
    """五篇文章, 标题 t0 到 t4."""
    for index in range(5):
        Article.objects.create(user_id=1, username="amy", title=f"t{index}")


@pytest.mark.usefixtures("titles")
def test_the_same_rules_as_a_resource_list(http: Client) -> None:
    _, first = call(http, "GET", "/titles?page_size=2")
    assert (first["count"], [row["title"] for row in first["results"]]) == (5, ["t0", "t1"])
    assert first["next"] == "http://testserver/titles?page=2&page_size=2"
    _, last = call(http, "GET", "/titles?page_size=2&page=3")
    assert (len(last["results"]), last["next"]) == (1, None)
    assert last["previous"] == "http://testserver/titles?page=2&page_size=2"
    assert len(call(http, "GET", "/titles?page_size=100000")[1]["results"]) == 5


@pytest.mark.usefixtures("titles")
@pytest.mark.parametrize("page", ["0", "4", "abc", "100000000000000000000"])
def test_pages_out_of_range(http: Client, page: str) -> None:
    assert call(http, "GET", f"/titles?page_size=2&page={page}") == (404, {"code": "not_found", "detail": "无效页面。"})


# 错误


def test_a_validation_error_lists_its_fields(http: Client) -> None:
    status, body = call(http, "POST", "/articles/1/check")
    assert (status, body["code"]) == (400, "invalid")
    assert [(item["loc"], item["type"]) for item in body["fields"]] == [(["title"], "blank")]
    assert body["detail"] == body["fields"][0]["msg"]


@pytest.mark.parametrize(("status", "code"), [(429, "rate_limited"), (502, "sms_failed"), (503, "service_unavailable")])
def test_upstream_and_rate_limit(http: Client, status: int, code: str) -> None:
    reply = call(http, "GET", f"/upstream/{status}")
    assert (reply[0], reply[1]["code"]) == (status, code)
    assert "fields" not in reply[1]


# 接口定义


@pytest.fixture
def paths(http: Client) -> dict:
    return json.loads(http.get("/openapi.json").content)["paths"]


def test_operation_ids_are_the_function_names(paths: dict) -> None:
    """和引擎导出的文档一样: 函数名转成 Publish, Whoami, CheckArticle."""
    ids = {
        (method.upper(), path): operation["operationId"]
        for path, item in paths.items()
        for method, operation in item.items()
        if path in {"/articles/{pk}/publish", "/whoami", "/titles", "/articles/{pk}/check", "/me", "/stamped/notes"}
        or path.startswith("/upstream/")
    }
    assert ids == {
        ("POST", "/articles/{pk}/publish"): "Publish",
        ("GET", "/whoami"): "Whoami",
        ("GET", "/titles"): "Titles",
        ("POST", "/articles/{pk}/check"): "CheckArticle",  # 这两个和笔记在 Router 上
        ("GET", "/me"): "Me",
        ("GET", "/stamped/notes"): "stamped_note_list",
        ("POST", "/stamped/notes"): "stamped_note_create",
        ("GET", "/upstream/{status}"): "Upstream",
    }


def test_the_response_type_comes_from_the_annotation(paths: dict) -> None:
    responses = paths["/articles/{pk}/publish"]["post"]["responses"]
    assert list(responses) == ["200"]
    assert responses["200"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Published"}


def test_the_page_parameters_are_documented(paths: dict) -> None:
    parameters = paths["/titles"]["get"]["parameters"]
    assert [(item["name"], item["in"]) for item in parameters] == [("page", "query"), ("page_size", "query")]
    assert parameters[1]["schema"]["maximum"] == 1000


def test_a_resource_is_tagged_by_its_last_static_segment(paths: dict) -> None:
    tags = {path: paths[path]["get"].get("tags") for path in ("/users/{user_id}/articles", "/notes", "/whoami")}
    assert tags == {"/users/{user_id}/articles": ["articles"], "/notes": ["notes"], "/whoami": None}


def test_router_tags_win_over_the_default() -> None:
    api, router = API(urls_namespace="business-tags"), Router(tags=["mine"])
    router.viewset("/drafts")(DraftCreate)
    api.add_router("", router)
    assert api.get_openapi_schema(path_prefix="")["paths"]["/drafts"]["post"]["tags"] == ["mine"]


def test_a_page_is_named_like_a_resource_list(paths: dict) -> None:
    schema = paths["/titles"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/TitlePage"}


# 事务和序列的分页


def test_writes_run_in_a_transaction_and_reads_do_not() -> None:
    """测试本身在一个事务里, 写的请求 (ninja 的 run) 的事务是一个保存点."""
    api, depth = API(urls_namespace="business-atomic"), len(connection.savepoint_ids)

    def nesting(request: HttpRequest) -> list[dict]:
        return [{"id": len(connection.savepoint_ids) - depth, "title": str(request.method)}]

    for method in ("get", "post", "delete"):
        getattr(api, method)("/nesting", response=list[Title], auth=auth.optional)(paginate(nesting))
    view = next(url.callback for url in api.urls[0] if str(url.pattern) == "nesting")
    factory = RequestFactory()
    rows = [
        json.loads(view(getattr(factory, method)("/nesting")).content)["results"]
        for method in ("get", "post", "delete")
    ]
    assert rows == [[{"id": 0, "title": "GET"}], [{"id": 1, "title": "POST"}], [{"id": 1, "title": "DELETE"}]]


# 响应和接口名: ninja 的 response= 和 operation_id=


def plain(request: HttpRequest) -> dict:
    return {"request": request.method}


def test_status_code_and_an_explicit_response() -> None:
    api = API(urls_namespace="business-status")

    def made_here(request: HttpRequest) -> Published:
        return Published(id=1, title=str(request.method))

    api.post("/made", response={201: Published})(made_here)
    api.post("/explicit", response={200: dict}, operation_id="explicit")(plain)  # 显式传的优先
    response = TestClient(api).post("/made", headers={"Authorization": f"Bearer {auth.encode('1', 'access', 60)[0]}"})
    assert (response.status_code, response.json()) == (201, {"id": 1, "title": "POST"})
    paths = api.get_openapi_schema(path_prefix="")["paths"]
    assert (paths["/made"]["post"]["operationId"], list(paths["/made"]["post"]["responses"])) == ("MadeHere", [201])
    assert (paths["/explicit"]["post"]["operationId"], list(paths["/explicit"]["post"]["responses"])) == (
        "explicit",
        [200],
    )
