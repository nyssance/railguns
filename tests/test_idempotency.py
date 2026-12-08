"""Idempotency-Key (draft-ietf-httpapi-idempotency-key-header)."""

import json
import threading
import time
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest import mock

import psycopg
import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.test import Client, RequestFactory
from psycopg.conninfo import make_conninfo
lazy from django.contrib.auth.models import AbstractBaseUser
lazy from django.db.models import Model
lazy from django.http import HttpRequest

from railguns.endpoints import API
from railguns.models import IdempotencyKey
from railguns.rest_framework.errors import Conflict, NotAuthenticated
from railguns.rest_framework.idempotency import Claim, idempotent

from .app import services
from .app.endpoints import ArticleList, api
from .app.models import Article
from .app.serializers import Published
from .base import user
from .test_auth import login

pytestmark = pytest.mark.django_db(transaction=True)
type Reply = tuple[int, bytes]  # (状态码, 响应体)


def send(http: Client, path: str, body: dict, headers: dict) -> Reply:
    response = http.post(path, json.dumps(body), content_type="application/json", headers=headers)
    return response.status_code, response.content


def code(reply: Reply) -> tuple[int, str]:
    return reply[0], json.loads(reply[1])["code"]


def conninfo() -> str:
    settings = connection.settings_dict
    return make_conninfo(
        dbname=settings["NAME"],
        user=settings["USER"],
        host=settings["HOST"],
        port=settings["PORT"],
        password=settings["PASSWORD"] or None,
    )


def bearer(http: Client, username: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {login(http, username)["access"]}"}


@pytest.fixture
def http() -> Client:
    return Client()


@pytest.fixture
def amy() -> AbstractBaseUser:
    return user("amy")


# 资源的创建


class Poster:
    """带 amy 的令牌和幂等键发 POST."""

    def __init__(self, http: Client, amy: AbstractBaseUser) -> None:
        """Amy 登录."""
        self.http = http
        self.headers = bearer(http, amy.get_username())

    def __call__(self, body: dict, key: str = "k-1", headers: dict | None = None, path: str = "/articles") -> Reply:
        """发一个请求.

        Returns:
            (状态码, 响应体).

        """
        headers = {**(headers or self.headers), "Idempotency-Key": key}
        return send(self.http, path, body, headers)


@pytest.fixture
def post(http: Client, amy: AbstractBaseUser) -> Poster:
    user("bob")
    return Poster(http, amy)


def test_a_retry_gets_the_same_response_and_creates_one_row(post: Poster) -> None:
    first = post({"title": "x"})
    second = post({"title": "x"})
    assert first[0] == 201, first[1]
    assert (second[0], second[1]) == (201, first[1])
    assert Article.objects.count() == 1
    assert json.loads(first[1])["id"] == Article.objects.get().pk


def test_the_draft_quoted_form_is_the_same_key(post: Poster) -> None:
    post({"title": "x"}, key="abc")
    assert post({"title": "x"}, key='"abc"')[0] == 201
    assert Article.objects.count() == 1


def test_the_same_key_with_another_body_is_422(post: Poster) -> None:
    post({"title": "x"})
    response = post({"title": "y"})
    assert code(response) == (422, "idempotency_key_reused")
    assert post({"title": "x"}, path="/drafts")[0] == 422  # 另一个路径也是另一个请求
    assert Article.objects.count() == 1


def test_users_have_their_own_keys(http: Client, post: Poster) -> None:
    assert post({"title": "x"})[0] == 201
    assert post({"title": "x"}, headers=bearer(http, "bob"))[0] == 201
    assert sorted(Article.objects.values_list("username", flat=True)) == ["amy", "bob"]


def test_a_failed_create_leaves_nothing_and_can_be_retried(post: Poster) -> None:
    original = ArticleList.perform_create

    def fail_after_saving(view: ArticleList, obj: Model) -> None:
        original(view, obj)
        msg = "unexpected"
        raise RuntimeError(msg)

    with mock.patch.object(ArticleList, "perform_create", fail_after_saving):
        assert post({"title": "x"})[0] == 500
    keys = IdempotencyKey.objects.count()
    assert (Article.objects.count(), keys) == (0, 0)  # 写入的行也回滚了
    assert post({"title": "x"})[0] == 201
    assert Article.objects.count() == 1


def test_without_the_header_nothing_changes(http: Client, post: Poster) -> None:
    for _ in range(2):
        assert send(http, "/articles", {"title": "x"}, post.headers)[0] == 201
    keys = IdempotencyKey.objects.count()
    assert (Article.objects.count(), keys) == (2, 0)


@pytest.mark.parametrize("key", ["", '""', "x" * 256])
def test_an_invalid_key_is_400(post: Poster, key: str) -> None:
    response = post({"title": "x"}, key=key)
    assert code(response) == (400, "invalid_idempotency_key")
    assert Article.objects.count() == 0


def test_concurrent_duplicates_create_one_row(post: Poster) -> None:
    original = ArticleList.perform_create

    def slow(view: ArticleList, obj: Model) -> None:
        original(view, obj)
        time.sleep(0.3)

    responses: list[Reply] = []
    barrier = threading.Barrier(4)

    def fire() -> None:
        barrier.wait()
        responses.append(post({"title": "x"}))
        connection.close()  # 每个线程自己的连接

    with mock.patch.object(ArticleList, "perform_create", slow):
        threads = [threading.Thread(target=fire) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert Article.objects.count() == 1
    assert {status for status, _ in responses} <= {201, 409}
    assert len({body for status, body in responses if status == 201}) == 1


def test_a_request_in_progress_is_409(post: Poster, amy: AbstractBaseUser) -> None:
    # 另一个连接拿着这个键的锁, 就像同一个键的第一次请求正在处理
    with psycopg.connect(conninfo()) as other:
        other.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"{amy.pk}:k-1"])
        response = post({"title": "x"})
        assert code(response) == (409, "idempotency_key_in_use")
    assert post({"title": "x"})[0] == 201  # 锁随事务释放
    assert Article.objects.count() == 1


def keyed(user_id: int | None, key: str = "k-9") -> HttpRequest:
    request = RequestFactory().post("/articles", b"{}", content_type="application/json", HTTP_IDEMPOTENCY_KEY=key)
    vars(request)["auth"] = SimpleNamespace(pk=user_id)  # 登录时 ninja 设的 request.auth
    return request


@pytest.mark.usefixtures("post")
def test_the_unique_constraint_is_the_guarantee(amy: AbstractBaseUser) -> None:
    """锁之外, 另一个事务插入了同一个键还没提交: 这次的插入等它提交, 然后违反唯一约束, 是 409."""
    with psycopg.connect(conninfo()) as other:
        other.execute(
            "INSERT INTO railguns_idempotencykey (user_id, key, fingerprint, status_code, body, headers, "
            "created_time) VALUES (%s, 'k-9', 'f', 201, '', '{}', now())",
            [amy.pk],
        )
        timer = threading.Timer(0.3, other.commit)
        timer.start()
        with pytest.raises(Conflict) as caught, transaction.atomic():
            Claim(keyed(amy.pk)).begin()
        timer.join()
    assert caught.value.code == "idempotency_key_in_use"


def test_keys_expire_after_24_hours(post: Poster) -> None:
    keys = IdempotencyKey.objects
    post({"title": "x"})
    keys.update(created_time=keys.get().created_time - timedelta(hours=25))
    assert post({"title": "x"})[0] == 201
    assert Article.objects.count() == 2  # 过期的键当作没用过
    keys.update(created_time=keys.get().created_time - timedelta(hours=25))
    post({"title": "y"}, key="k-2")
    out = StringIO()
    call_command("clearidempotencykeys", stdout=out)
    assert "删掉了 1 个" in out.getvalue()
    assert list(keys.values_list("key", flat=True)) == ["k-2"]


def test_an_anonymous_request_with_a_key_is_401() -> None:
    with pytest.raises(NotAuthenticated) as caught:
        Claim(keyed(None))
    assert caught.value.status_code == 401


# 业务接口


@pytest.fixture
def draft(amy: AbstractBaseUser) -> Article:
    return Article.objects.create(user_id=amy.pk, username="amy", title="draft")


@pytest.fixture
def headers(http: Client, amy: AbstractBaseUser) -> dict:
    return {**bearer(http, amy.get_username()), "Idempotency-Key": "p-1"}


def publish(http: Client, url: str, title: str, headers: dict) -> Reply:
    return send(http, url, {"title": title}, headers)


def test_a_retry_does_not_run_the_service_again(http: Client, draft: Article, headers: dict) -> None:
    url = f"/articles/{draft.pk}/publish"
    first = publish(http, url, "one", headers)
    assert json.loads(first[1]) == {"id": draft.pk, "title": "one"}
    Article.objects.filter(pk=draft.pk).update(title="changed meanwhile")
    second = publish(http, url, "one", headers)
    assert (second[0], second[1]) == (first[0], first[1])
    assert Article.objects.get(pk=draft.pk).title == "changed meanwhile"
    other = publish(http, url, "two", headers)
    assert code(other) == (422, "idempotency_key_reused")


def test_a_replay_has_the_original_headers_and_cookies(http: Client, draft: Article, headers: dict) -> None:
    url = f"/articles/{draft.pk}/located"
    first = http.post(url, json.dumps({"title": "one"}), content_type="application/json", headers=headers)
    http.cookies.clear()
    second = http.post(url, json.dumps({"title": "one"}), content_type="application/json", headers=headers)
    assert first.status_code == 200, first.content
    assert (second.status_code, second.content) == (first.status_code, first.content)
    location, content_type = f"/articles/{draft.pk}", "application/json; charset=utf-8"
    for response in (first, second):
        assert (response["Location"], response["Content-Type"]) == (location, content_type)
    assert second.cookies["published"].OutputString() == first.cookies["published"].OutputString()
    assert first.cookies["published"]["httponly"]
    assert first.cookies["published"]["samesite"] == "Lax"


def test_a_business_error_is_not_stored(http: Client, draft: Article, headers: dict) -> None:
    response = publish(http, f"/articles/{draft.pk}/publish", "dup", headers)
    assert code(response) == (409, "published")
    assert Article.objects.get(pk=draft.pk).title == "draft"  # 业务函数的写入回滚了
    assert IdempotencyKey.objects.count() == 0


def test_the_post_processed_response_is_replayed(http: Client, draft: Article, headers: dict) -> None:
    url = f"/articles/{draft.pk}/stamp"
    first = publish(http, url, "one", headers)
    assert first[0] == 200, first[1]
    assert sorted(json.loads(first[1])) == ["id", "stamp", "title"]
    assert publish(http, url, "one", headers)[1] == first[1]  # 戳是随机的, 一样说明没有再执行
    assert bytes(IdempotencyKey.objects.get().body) == first[1]


def test_a_failure_after_the_service_rolls_everything_back(http: Client, draft: Article, headers: dict) -> None:
    url = f"/articles/{draft.pk}/stamp"
    assert publish(http, url, "explode", headers)[0] == 500
    assert Article.objects.get().title == "draft"  # 业务函数的写入也回滚了
    assert IdempotencyKey.objects.count() == 0
    assert publish(http, url, "two", headers)[0] == 200


def test_without_a_key_it_is_a_plain_handler(http: Client, draft: Article, headers: dict) -> None:
    authorization = {"Authorization": headers["Authorization"]}
    url = f"/articles/{draft.pk}/stamp"
    stamps = {json.loads(publish(http, url, "x", authorization)[1])["stamp"] for _ in range(2)}
    assert (len(stamps), IdempotencyKey.objects.count()) == (2, 0)


def test_the_stored_response_is_the_one_ninja_rendered(http: Client, draft: Article, headers: dict) -> None:
    """返回声明的模型的子类: ninja 按声明的模型输出, 存下和重放的也是它, 多的字段不会漏出去."""

    class Leaky(Published):
        hidden: str

    original = services.publish

    def leaky(*args: object) -> Published:
        return Leaky(**original(*args).model_dump(), hidden="h")

    url = f"/articles/{draft.pk}/publish"
    with mock.patch.object(services, "publish", leaky):
        first = publish(http, url, "one", headers)
    assert json.loads(first[1]) == {"id": draft.pk, "title": "one"}
    assert publish(http, url, "one", headers) == first
    assert bytes(IdempotencyKey.objects.get().body) == first[1]


def test_a_replay_checks_the_current_permissions(post: Poster) -> None:
    """重放之前照常检查请求级的权限: 权限收回之后, 同一个键不再拿到存下的响应."""
    assert post({"title": "x"})[0] == 201
    refuse = SimpleNamespace(has_permission=lambda *_: False, has_object_permission=lambda *_: False)
    with mock.patch.object(ArticleList, "enforced", (refuse,)):
        assert code(post({"title": "x"})) == (403, "permission_denied")
    assert post({"title": "x"})[0] == 201


def test_the_query_string_is_part_of_the_request(http: Client, draft: Article, headers: dict) -> None:
    url = f"/articles/{draft.pk}/publish"
    assert publish(http, f"{url}?amount=10", "one", headers)[0] == 200
    assert code(publish(http, f"{url}?amount=100", "one", headers)) == (422, "idempotency_key_reused")


def test_an_idempotent_route_keeps_its_own_openapi_extra() -> None:
    def explicit(request: HttpRequest) -> dict:
        return {"method": request.method}

    api = API(urls_namespace="idempotent-explicit")
    extra = {"parameters": [{"name": "X-Trace", "in": "header", "schema": {"type": "string"}}]}
    api.post("/explicit", response={200: dict}, openapi_extra=extra)(idempotent(explicit))
    operation = api.get_openapi_schema(path_prefix="")["paths"]["/explicit"]["post"]
    assert [parameter["name"] for parameter in operation["parameters"]] == ["X-Trace", "Idempotency-Key"]
    assert extra == {"parameters": [{"name": "X-Trace", "in": "header", "schema": {"type": "string"}}]}  # 没有改


# 接口文档


def test_the_header_is_documented_on_the_idempotent_operations() -> None:
    paths = api.get_openapi_schema(path_prefix="")["paths"]
    found = {
        f"{method.upper()} {path}"
        for path, item in paths.items()
        for method, operation in item.items()
        if any(p["name"] == "Idempotency-Key" and p["in"] == "header" for p in operation.get("parameters", []))
    }
    assert found == {
        "POST /articles",
        "POST /drafts",
        "POST /loud/articles",
        "POST /notes",
        "POST /posts",
        "POST /scores",
        "POST /stamped/notes",
        "POST /articles/{pk}/publish",
        "POST /articles/{pk}/stamp",
        "POST /articles/{pk}/located",
    }
