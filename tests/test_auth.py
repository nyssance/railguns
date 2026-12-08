"""登录, 刷新, 登出 (railguns.auth), 以及默认的认证: 不登录能读, 写要登录, 例外写 auth= 或资源类的 permissions."""

import json
import threading
import time
from unittest import mock

import jwt
import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from ninja.testing import TestClient
lazy from django.http import HttpRequest

from railguns import auth
from railguns.endpoints import API, Renderer
from railguns.models import RefreshToken
from railguns.rest_framework import permissions
from railguns.rest_framework.generics import RetrieveUpdateAPI

from .app.models import Article
from .app.serializers import Publish, Published
from .base import PASSWORD, user

AUTH = "/auth"
type Reply = tuple[int, dict]  # (状态码, 响应体)


@pytest.fixture
def http() -> Client:
    """Django 的测试客户端.

    Returns:
        客户端.

    """
    return Client()


@pytest.fixture
def users() -> None:
    """建用户 amy, bob 和停用的 off."""
    user("amy")
    user("bob")
    user("off", is_active=False)


def bearer(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def post(http: Client, path: str, body: dict | None = None, token: str | None = None) -> Reply:
    """POST 一个 JSON 请求体到 /auth 下, 带上访问令牌 token.

    Returns:
        (状态码, 响应体).

    """
    response = http.post(f"{AUTH}{path}", body or {}, content_type="application/json", headers=bearer(token))
    return response.status_code, json.loads(response.content)


def get(http: Client, path: str, token: str | None = None) -> Reply:
    response = http.get(path, headers=bearer(token))
    return response.status_code, json.loads(response.content)


def login(http: Client, username: str) -> dict:
    """用 PASSWORD 登录.

    Returns:
        登录接口返回的数据.

    """
    status, body = post(http, "/login", {"username": username, "password": PASSWORD})
    assert status == 200, body
    return body


def refresh(http: Client, token: str) -> Reply:
    return post(http, "/refresh", {"refresh": token})


def failed(reply: Reply) -> tuple[int, str]:
    return reply[0], reply[1]["code"]


UNAUTHORIZED = (401, "not_authenticated")
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("users")]


# 登录


def test_returns_tokens_and_profile(http: Client) -> None:
    data = login(http, "amy")
    # username 来自 RAILGUNS_LOGIN_PROFILE, token 和 access 相同 (给旧客户端)
    assert data == {"username": "amy", "token": data["access"], "access": data["access"], "refresh": data["refresh"]}
    claims = jwt.decode(data["access"], settings.SECRET_KEY, algorithms=["HS256"])
    assert sorted(claims) == ["exp", "iat", "jti", "token_type", "user_id"]
    assert (claims["token_type"], claims["exp"] - claims["iat"]) == ("access", 300)
    claims = jwt.decode(data["refresh"], settings.SECRET_KEY, algorithms=["HS256"])
    assert (claims["token_type"], claims["exp"] - claims["iat"]) == ("refresh", 86400)


def test_wrong_password(http: Client) -> None:
    assert failed(post(http, "/login", {"username": "amy", "password": "wrong"})) == UNAUTHORIZED


def test_inactive_user(http: Client) -> None:
    assert failed(post(http, "/login", {"username": "off", "password": PASSWORD})) == UNAUTHORIZED


def test_missing_field(http: Client) -> None:
    status, body = post(http, "/login", {"username": "amy"})
    assert (status, body["code"], body["fields"][0]["loc"]) == (422, "validation", ["body", "password"])


def test_session_logs_a_user_in(http: Client) -> None:
    """项目自己的注册接口之后直接是登录状态."""
    data = auth.session(get_user_model().objects.get(username="bob"))
    assert sorted(data) == ["access", "refresh", "token", "username"]
    assert get(http, "/whoami", data["access"])[1]["username"] == "bob"
    assert refresh(http, data["refresh"])[0] == 200


def test_login_removes_expired_refresh_tokens_of_that_user(http: Client) -> None:
    login(http, "amy")
    login(http, "bob")
    RefreshToken.objects.update(expiry="2000-01-01T00:00:00Z")
    login(http, "amy")
    assert sorted(RefreshToken.objects.values_list("user_id", flat=True)) == sorted(
        get_user_model().objects.filter(username__in=["amy", "bob"]).values_list("pk", flat=True)
    )


# 访问令牌


def test_access_token_authenticates(http: Client) -> None:
    status, body = get(http, "/me", login(http, "amy")["access"])
    assert (status, body["username"]) == (200, "amy")


def test_refresh_token_is_not_an_access_token(http: Client) -> None:
    assert failed(get(http, "/me", login(http, "amy")["refresh"])) == UNAUTHORIZED
    assert failed(get(http, "/whoami", login(http, "amy")["refresh"])) == UNAUTHORIZED


def test_expired_access_token(http: Client) -> None:
    pk = str(get_user_model().objects.get(username="amy").pk)
    expired, _ = auth.encode(pk, "access", -1)
    assert get(http, "/whoami", expired) == (401, {"code": "not_authenticated", "detail": "Invalid token"})


def test_tampered_token(http: Client) -> None:
    access = login(http, "amy")["access"]
    header, _, signature = access.split(".")
    bob = str(get_user_model().objects.get(username="bob").pk)
    claims = jwt.decode(access, settings.SECRET_KEY, algorithms=["HS256"]) | {"user_id": bob}
    forged = jwt.encode(claims, "another-secret-another-secret-another", algorithm="HS256")
    payload = forged.split(".")[1]
    assert failed(get(http, "/whoami", f"{header}.{payload}.{signature}")) == UNAUTHORIZED
    assert failed(get(http, "/whoami", forged)) == UNAUTHORIZED


def test_a_bad_token_is_401(http: Client) -> None:
    assert get(http, "/whoami", "not-a-token") == (401, {"code": "not_authenticated", "detail": "Invalid token"})


def test_a_token_is_the_user(http: Client) -> None:
    assert get(http, "/whoami", login(http, "amy")["access"])[1]["username"] == "amy"


# 可选登录. 默认不登录能读, 写要登录; IsAuthenticated 读也要登录, AllowAny 不登录也能写


def test_is_authenticated_needs_login_to_read(http: Client) -> None:
    assert failed(get(http, "/me")) == UNAUTHORIZED
    assert failed(get(http, "/scores")) == UNAUTHORIZED
    assert get(http, "/scores", login(http, "amy")["access"])[0] == 200


def test_reads_are_open_by_default(http: Client) -> None:
    assert get(http, "/notes")[0] == 200
    assert get(http, "/titles")[0] == 200


def test_writes_need_login_by_default(http: Client) -> None:
    response = http.post("/notes", {"title": "x"}, content_type="application/json")
    assert (response.status_code, json.loads(response.content)["code"]) == UNAUTHORIZED


def test_allow_any_writes_without_login(http: Client) -> None:
    response = http.post("/articles/1/check", content_type="application/json")
    assert response.status_code != 401  # 404: 没有这篇文章, 权限已经过了


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/articles"), ("patch", "/articles/1"), ("post", "/notes"), ("post", "/articles/1/publish")],
)
def test_anonymous_gets_401_before_the_body_is_validated(http: Client, method: str, path: str) -> None:
    response = getattr(http, method)(path, {"title": 1}, content_type="application/json")
    assert (response.status_code, json.loads(response.content)["code"]) == UNAUTHORIZED


def test_a_function_endpoint_that_needs_login_gets_401_before_validation() -> None:
    api = API(urls_namespace="auth-first")

    @api.post("/titles", response=Published)
    def rename(request: HttpRequest, data: Publish) -> Published:
        return Published(id=1, title=data.title)

    @api.post("/open", response=Published, auth=auth.optional)
    def open_write(request: HttpRequest, data: Publish) -> Published:
        return Published(id=1, title=data.title)

    @api.get("/read/{pk}", response=Published)
    def read(request: HttpRequest, pk: int) -> Published:
        return Published(id=pk, title="")

    @api.get("/private/{pk}", response=Published, auth=auth.required)
    def private(request: HttpRequest, pk: int) -> Published:
        return Published(id=pk, title="")

    client = TestClient(api)
    response = client.post("/titles", json={"title": []})  # 默认: 写要登录
    assert (response.status_code, response.json()["code"]) == UNAUTHORIZED
    response = client.post("/open", json={"title": []})
    assert (response.status_code, response.json()["code"]) == (422, "validation")
    response = client.get("/read/not-an-int")  # 默认: 不登录能读
    assert (response.status_code, response.json()["code"]) == (422, "validation")
    response = client.get("/private/not-an-int")
    assert (response.status_code, response.json()["code"]) == UNAUTHORIZED
    response = client.get("/read/1", headers={"Authorization": "Bearer bad"})  # 令牌无效总是 401
    assert (response.status_code, response.json()["code"]) == UNAUTHORIZED
    assert client.post("/auth/login", json={}).status_code == 422  # 每个 API 都挂着登录


EVERY_PERMISSION = [  # (权限, 未登录的读能通过, 未登录的写能通过): permissions.py 里的每一个类
    (permissions.BasePermission(), True, True),
    (permissions.AllowAny(), True, True),
    (permissions.IsAuthenticated(), False, False),
    (permissions.IsAuthenticatedOrReadOnly(), True, False),
    (permissions.DjangoModelPermissionsOrAnonReadOnly(), True, False),
    (permissions.IsMe(), False, False),
    (permissions.IsMeOrReadOnly(), True, False),
    (permissions.IsOwnerOnList(), False, False),
    (permissions.IsOwner(), False, False),
    (permissions.IsOwnerOrReadOnly(), True, False),
    (permissions.IsRelationOrReadOnly(), True, False),
    (permissions.BlacklistPermission(), True, True),
]


def test_every_permission_class_is_listed() -> None:
    classes = {value for value in vars(permissions).values() if isinstance(value, type)}
    listed = {type(permission) for permission, _, _ in EVERY_PERMISSION}
    assert {cls for cls in classes if issubclass(cls, permissions.BasePermission)} == listed


@pytest.mark.parametrize(("permission", "reads", "writes"), EVERY_PERMISSION, ids=lambda value: type(value).__name__)
def test_anonymous_malformed_requests_are_401_unless_anonymous_can_pass(
    permission: permissions.BasePermission, reads: bool, writes: bool
) -> None:
    """资源类: 未登录永远通不过的权限, 校验参数之前就是 401. 能通过的: 先校验参数, 422."""
    api = API(urls_namespace=f"anonymous-{type(permission).__name__}")

    @api.viewset("/items")
    class ItemDetail(RetrieveUpdateAPI):
        model = Article
        permissions = (permission,)

    client = TestClient(api)
    expected = {True: (422, "validation"), False: UNAUTHORIZED}
    response = client.get("/items/not-an-int")
    assert (response.status_code, response.json()["code"]) == expected[reads]
    response = client.patch("/items/1", json={"title": []})
    assert (response.status_code, response.json()["code"]) == expected[writes]


@pytest.mark.parametrize("path", ["/logout", "/logout-all"])
def test_logout_is_401_before_the_body_is_validated(http: Client, path: str) -> None:
    response = http.post(f"{AUTH}{path}", "not json", content_type="application/json")
    assert (response.status_code, json.loads(response.content)["code"]) == UNAUTHORIZED


def test_an_owner_list_is_401_before_the_path_is_validated(http: Client) -> None:
    assert failed(get(http, "/users/not-an-int/articles")) == UNAUTHORIZED


def test_allow_any_writes_are_validated_for_anonymous(http: Client) -> None:
    response = http.post("/articles/x/check", content_type="application/json")
    assert (response.status_code, json.loads(response.content)["code"]) == (422, "validation")


def test_without_a_token_is_anonymous(http: Client) -> None:
    assert get(http, "/whoami") == (200, {"user_id": None, "username": ""})


def test_openapi_marks_only_what_needs_login(http: Client) -> None:
    paths = get(http, "/openapi.json")[1]["paths"]
    required, optional = [{"AccessToken": []}], [{"AccessToken": []}, {}]
    assert paths["/notes"]["get"]["security"] == optional
    assert paths["/notes"]["post"]["security"] == required
    assert paths["/scores"]["get"]["security"] == required
    assert paths["/me"]["get"]["security"] == required
    assert paths["/whoami"]["get"]["security"] == optional
    assert paths["/articles/{pk}/check"]["post"]["security"] == optional
    assert paths["/articles/{pk}/publish"]["post"]["security"] == required
    assert "security" not in paths["/auth/login"]["post"]
    assert "security" not in paths["/auth/refresh"]["post"]
    login_schema = paths["/auth/login"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert login_schema == {"$ref": "#/components/schemas/LoginResult"}


# 刷新


def test_issues_a_new_pair(http: Client) -> None:
    tokens = login(http, "amy")
    status, body = refresh(http, tokens["refresh"])
    assert status == 200
    assert sorted(body) == ["access", "refresh"]
    assert body["refresh"] != tokens["refresh"]
    assert get(http, "/whoami", body["access"])[1]["username"] == "amy"
    assert refresh(http, body["refresh"])[0] == 200


def test_access_token_cannot_refresh(http: Client) -> None:
    assert failed(refresh(http, login(http, "amy")["access"])) == UNAUTHORIZED


def test_garbage(http: Client) -> None:
    assert failed(refresh(http, "not-a-token")) == UNAUTHORIZED


def test_a_used_refresh_token_is_refused(http: Client) -> None:
    """刷新令牌只能用一次, 再用是 401. 新令牌和其他设备不受影响."""
    phone, laptop = login(http, "amy"), login(http, "amy")
    _, new = refresh(http, phone["refresh"])
    assert failed(refresh(http, phone["refresh"])) == UNAUTHORIZED
    assert refresh(http, new["refresh"])[0] == 200
    assert refresh(http, laptop["refresh"])[0] == 200


def test_deactivated_user_cannot_refresh(http: Client) -> None:
    tokens = login(http, "amy")
    get_user_model().objects.filter(username="amy").update(is_active=False)
    assert failed(refresh(http, tokens["refresh"])) == UNAUTHORIZED


def test_deleted_user_cannot_refresh(http: Client) -> None:
    tokens = login(http, "amy")
    get_user_model().objects.filter(username="amy").delete()
    assert failed(refresh(http, tokens["refresh"])) == UNAUTHORIZED


def test_queries(http: Client) -> None:
    with CaptureQueriesContext(connection) as logged_in:
        tokens = login(http, "amy")
    with CaptureQueriesContext(connection) as refreshed:
        assert refresh(http, tokens["refresh"])[0] == 200
    with CaptureQueriesContext(connection) as authenticated:
        get(http, "/whoami", tokens["access"])
    sql = [query["sql"] for query in refreshed.captured_queries]
    # 刷新: 整个请求在一对保存点之间 (测试外层的事务里): 查用户是否有效, 拿这个用户的锁, 删掉旧令牌, 写入新令牌
    assert [line.split()[0] for line in sql] == ["SAVEPOINT", "SELECT", "SELECT", "DELETE", "INSERT", "RELEASE"]
    assert "pg_advisory_xact_lock" in sql[2]
    assert len(logged_in.captured_queries) >= 1
    selects = [query["sql"] for query in authenticated.captured_queries if query["sql"].startswith("SELECT")]
    assert len(selects) == 1  # 只有业务函数查用户 (actor.user), 认证不查库


# 登出: 删掉刷新令牌. 手上的访问令牌活到自己过期 (最长 5 分钟)


def test_logout_ends_this_login_only(http: Client) -> None:
    phone, laptop = login(http, "amy"), login(http, "amy")
    assert post(http, "/logout", {"refresh": phone["refresh"]}, phone["access"]) == (200, {"ok": True})
    assert failed(refresh(http, phone["refresh"])) == UNAUTHORIZED
    # 另一台设备上的登录不受影响
    assert refresh(http, laptop["refresh"])[0] == 200


def test_logout_needs_the_access_token_and_a_refresh_token_of_the_same_user(http: Client) -> None:
    amy, bob = login(http, "amy"), login(http, "bob")
    assert failed(post(http, "/logout", {"refresh": amy["refresh"]})) == UNAUTHORIZED
    assert failed(post(http, "/logout", {"refresh": bob["refresh"]}, amy["access"])) == UNAUTHORIZED
    assert failed(post(http, "/logout", {"refresh": "nope"}, amy["access"])) == UNAUTHORIZED
    assert failed(post(http, "/logout", {"refresh": amy["access"]}, amy["access"])) == UNAUTHORIZED
    # 都没有登出成功
    assert refresh(http, amy["refresh"])[0] == 200
    assert refresh(http, bob["refresh"])[0] == 200


def test_logout_all_ends_every_login_of_the_user(http: Client) -> None:
    phone, laptop, bob = login(http, "amy"), login(http, "amy"), login(http, "bob")
    assert failed(post(http, "/logout-all")) == UNAUTHORIZED
    assert post(http, "/logout-all", token=phone["access"]) == (200, {"ok": True})
    for tokens in (phone, laptop):
        assert failed(refresh(http, tokens["refresh"])) == UNAUTHORIZED
    # 访问令牌活到自己过期 (最长 5 分钟), 但已经不能续期
    assert get(http, "/whoami", laptop["access"])[1]["username"] == "amy"
    # 别的用户不受影响, 自己也能重新登录
    assert refresh(http, bob["refresh"])[0] == 200
    assert refresh(http, login(http, "amy")["refresh"])[0] == 200


@pytest.mark.django_db(transaction=True)
def test_logout_all_during_a_refresh_leaves_no_live_refresh_token(http: Client) -> None:
    """刷新写入了新令牌还没提交时登出所有设备: 登出等刷新提交, 然后连新令牌一起删掉."""
    tokens = login(http, "amy")
    inserted, go = threading.Event(), threading.Event()
    original = auth.issue
    replies: dict[str, Reply] = {}

    def held(user_id: str) -> auth.TokenPair:
        pair = original(user_id)
        inserted.set()
        go.wait(5)
        return pair

    def run(name: str, path: str, body: dict | None, token: str | None) -> None:
        try:
            replies[name] = post(Client(), path, body, token)
        finally:
            connections.close_all()  # 每个线程自己的连接

    with mock.patch.object(auth, "issue", held):
        refreshing = threading.Thread(target=run, args=("refresh", "/refresh", {"refresh": tokens["refresh"]}, None))
        refreshing.start()
        assert inserted.wait(5)
        logging_out = threading.Thread(target=run, args=("logout", "/logout-all", None, tokens["access"]))
        logging_out.start()
        time.sleep(0.3)  # 登出所有设备在等刷新的事务
        go.set()
        refreshing.join()
        logging_out.join()
    assert replies["logout"] == (200, {"ok": True})
    assert replies["refresh"][0] == 200
    assert failed(refresh(http, replies["refresh"][1]["refresh"])) == UNAUTHORIZED
    assert not RefreshToken.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_login_whose_response_fails_to_render_leaves_no_refresh_token(http: Client) -> None:
    """登录和别的写一样在请求的事务里: 响应渲染失败是 500, 签发的刷新令牌一起回滚."""
    original = Renderer.render

    def render(renderer: Renderer, request: HttpRequest, data: object, *, response_status: int) -> bytes:
        if response_status == 200:
            msg = "render"
            raise RuntimeError(msg)
        return original(renderer, request, data, response_status=response_status)

    with mock.patch.object(Renderer, "render", render):
        status, body = post(http, "/login", {"username": "amy", "password": PASSWORD})
    assert (status, body["code"]) == (500, "internal_error")
    assert not RefreshToken.objects.exists()
