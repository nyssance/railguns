"""列表: 分页, 筛选, 计算字段, 请求级权限, 有 choices 的路径参数."""

import datetime as dt
import json

import pytest
from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from django.test import Client, RequestFactory
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from pytest_django import DjangoAssertNumQueries

from railguns.auth import AccessToken, get_user
from railguns.rest_framework.errors import NotAuthenticated

from .app.models import Article, Blacklist, Post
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


def get(http: Client, path: str, token: str | None = None) -> Reply:
    """GET 地址, 带上访问令牌 token.

    Returns:
        (状态码, 响应体).

    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    response = http.get(path, headers=headers)
    return response.status_code, json.loads(response.content)


def article(owner: AbstractBaseUser, title: str = "t", **fields: object) -> Article:
    return Article.objects.create(user_id=owner.pk, username=owner.get_username(), title=title, **fields)


@pytest.fixture
def amy() -> AbstractBaseUser:
    return user("amy")


@pytest.fixture
def listed(amy: AbstractBaseUser) -> AbstractBaseUser:
    for index in range(1, 6):
        article(amy, f"a{index}", score=index, is_active=index != 3)
    return amy


def titles(reply: Reply) -> list[str]:
    return [row["title"] for row in reply[1]["results"]]


@pytest.mark.usefixtures("listed")
def test_envelope_and_inactive_rows_hidden(http: Client) -> None:
    status, data = get(http, "/articles")
    assert status == 200
    assert sorted(data) == ["count", "next", "previous", "results"]
    assert data["count"] == 4
    assert titles((status, data)) == ["a5", "a4", "a2", "a1"]  # 默认按主键倒序


@pytest.mark.usefixtures("listed")
def test_ordering_is_fixed(http: Client) -> None:
    """ordering_fields = ("score", "-id"): 列表的固定顺序, 不是查询参数. 不写时是模型的 Meta.ordering."""
    Article.objects.filter(title="a2").update(score=4)
    assert titles(get(http, "/readonly/articles")) == ["a1", "a4", "a2", "a5"]
    assert titles(get(http, "/readonly/articles?ordering=-score")) == ["a1", "a4", "a2", "a5"]  # 没有这个参数
    assert titles(get(http, "/articles")) == ["a5", "a4", "a2", "a1"]  # 模型的默认顺序


@pytest.mark.usefixtures("listed")
def test_page_links(http: Client) -> None:
    _, first = get(http, "/articles?page_size=2")
    assert (len(first["results"]), first["previous"]) == (2, None)
    assert first["next"] == "http://testserver/articles?page=2&page_size=2"
    _, second = get(http, "/articles?page_size=2&page=2")
    assert second["next"] is None
    assert second["previous"] == "http://testserver/articles?page_size=2"


@pytest.mark.usefixtures("listed")
def test_a_list_is_two_queries(http: Client, django_assert_num_queries: DjangoAssertNumQueries) -> None:
    with django_assert_num_queries(2):  # COUNT, 这一页
        assert get(http, "/articles?page_size=2&page=2")[0] == 200
    with django_assert_num_queries(1):  # 超出最后一页: 只有 COUNT
        assert get(http, "/articles?page=100000000000000000000")[0] == 404


@pytest.mark.usefixtures("listed")
def test_short_last_page_and_capped_size(http: Client) -> None:
    assert len(get(http, "/articles?page_size=3&page=2")[1]["results"]) == 1
    assert len(get(http, "/articles?page_size=100000")[1]["results"]) == 4


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize("page", ["0", "99", "abc", "last", "100000000000000000000"])
def test_invalid_page(http: Client, page: str) -> None:
    assert get(http, f"/articles?page={page}") == (404, {"code": "not_found", "detail": "无效页面。"})


def test_empty_first_page(http: Client) -> None:
    assert get(http, "/articles") == (200, {"count": 0, "next": None, "previous": None, "results": []})


@pytest.mark.usefixtures("listed")
def test_filter(http: Client) -> None:
    assert get(http, "/articles?score=2")[1]["count"] == 1
    assert get(http, "/articles?username=nobody")[1]["count"] == 0
    status, body = get(http, "/articles?score=abc")
    assert (status, body["code"], body["fields"][0]["loc"]) == (422, "validation", ["query", "score"])


@pytest.mark.usefixtures("listed")
def test_range_filter(http: Client) -> None:
    """score=Number 是 min_score / max_score, created_time=DateTime 是 created_time_after / _before, 都包含边界."""
    assert get(http, "/articles?min_score=2&max_score=4")[1]["count"] == 2  # 2, 4 (3 已停用)
    assert get(http, "/articles?min_score=5")[1]["count"] == 1
    Article.objects.filter(score=1).update(created_time=dt.datetime(2025, 1, 1, tzinfo=dt.UTC))
    assert get(http, "/articles?created_time_before=2025-01-01T00:00:00Z")[1]["count"] == 1
    assert get(http, "/articles?created_time_after=2025-01-02")[1]["count"] == 3  # 没有时区的时间按当前时区
    status, body = get(http, "/articles?min_score=abc")
    assert (status, body["fields"][0]["loc"]) == (422, ["query", "min_score"])


def test_computed_fields(http: Client, listed: AbstractBaseUser) -> None:
    article(listed, "media", images=" a.png\n\n b.png ", tags="one## two ")
    row = get(http, "/articles")[1]["results"][0]
    assert row["image_list"] == {"count": 2, "data": [{"uri": "a.png"}, {"uri": "b.png"}]}
    assert row["tag_list"] == ["one", "two"]


# 请求级权限


def test_owner_list(http: Client, amy: AbstractBaseUser) -> None:
    user("bob")
    article(amy)
    url = f"/users/{amy.pk}/articles"
    assert get(http, url, login(http, "amy")["access"])[0] == 200
    assert get(http, url, login(http, "bob")["access"]) == (
        403,
        {"code": "permission_denied", "detail": "您没有执行该操作的权限。"},
    )
    assert get(http, url)[0] == 401


def test_blacklist(http: Client, amy: AbstractBaseUser) -> None:
    article(amy)
    assert get(http, "/guarded/articles")[0] == 200
    Blacklist.objects.create(ip_addr="127.0.0.1")
    assert get(http, "/guarded/articles", login(http, "amy")["access"])[1]["code"] == "permission_denied"
    assert get(http, "/guarded/articles")[1]["code"] == "not_authenticated"  # 和 DRF 一样: 未登录没通过是 401


# 路径参数 kind 是有 choices 的字段


def test_only_a_choice_is_accepted(http: Client) -> None:
    post = Post.objects.create(title="n", category_id=7)
    assert get(http, "/kinds/news/posts")[1]["results"] == [
        {
            "id": post.pk,
            "created_time": DjangoJSONEncoder().default(post.created_time),
            "title": "n",
            "kind": "news",
            "category_id": 7,
        }
    ]
    assert get(http, "/kinds/note/posts")[1]["count"] == 0
    status, body = get(http, "/kinds/unknown/posts")
    assert (status, body["fields"][0]["loc"]) == (422, ["path", "kind"])


def test_a_stored_value_outside_the_choices_is_returned(http: Client) -> None:
    """响应不校验 choices: 旧数据里的值照样返回, 不是 500."""
    Post.objects.create(title="n", kind="legacy", category_id=7)
    status, body = get(http, "/posts")
    assert (status, body["results"][0]["kind"]) == (200, "legacy")


# 接口定义


def test_documented_parameters(http: Client) -> None:
    paths = get(http, "/openapi.json")[1]["paths"]
    operation = paths["/articles"]["get"]
    parameters = {item["name"]: item["schema"] for item in operation["parameters"]}
    assert parameters == {
        "page": {"type": "integer", "minimum": 1, "default": 1, "title": "Page", "description": "页码, 从 1 开始"},
        "page_size": {
            "type": "integer",
            "minimum": 1,
            "maximum": 1000,
            "default": 20,
            "title": "Page Size",
            "description": "每页条数",
        },
        "score": {
            "maximum": 2147483647,
            "minimum": -2147483648,
            "title": "Score",
            "type": "integer",
        },  # 整数列的范围来自数据库
        "username": {"maxLength": 150, "title": "Username", "type": "string"},
        "min_score": {"title": "Min Score", "type": "integer"},
        "max_score": {"title": "Max Score", "type": "integer"},
        "created_time_after": {"format": "date-time", "title": "Created Time After", "type": "string"},
        "created_time_before": {"format": "date-time", "title": "Created Time Before", "type": "string"},
    }
    assert operation["operationId"] == "article_list"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ArticleOutPage"
    }
    [kind] = paths["/kinds/{kind}/posts"]["get"]["parameters"][:1]
    assert kind["schema"]["enum"] == ["news", "note"]


# 当前用户: 令牌里的 TokenUser 只有 id, 要的时候查一次库 (auth.get_user)


def test_get_user_reads_the_row_only_when_asked(
    amy: AbstractBaseUser, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    request = RequestFactory().get("/")
    request.user = request.auth = AccessToken().authenticate(request, login(Client(), "amy")["access"])
    with django_assert_num_queries(1):
        found = get_user(request)
        assert get_user(request) is found
    assert found == amy
    assert isinstance(found, AbstractBaseUser)
    assert found.get_username() == "amy"
    get_user_model().objects.filter(pk=amy.pk).update(is_active=False)
    request.user = request.auth
    with pytest.raises(NotAuthenticated):  # 停用的用户是 401
        get_user(request)
