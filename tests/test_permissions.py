"""资源类默认的权限. 写了 permissions 就替换默认.

读都不用登录; 有 user_id 列的模型登录就能创建, 只有所有者能改 (没有管理员例外);
没有 user_id 列的模型创建和修改要 Django 的模型权限 (超级用户都有).
"""

import json

import pytest
from django.test import Client
lazy from django.contrib.auth.models import Permission

from railguns.rest_framework.permissions import DjangoModelPermissionsOrAnonReadOnly, IsAuthenticated, IsOwnerOrReadOnly

from .app.endpoints import NoteDetail, PostDetail, PostList, ScoreList
from .app.models import Note, Post
from .base import user
from .test_auth import login

pytestmark = pytest.mark.django_db
ACTORS = ("anonymous", "other", "owner", "editor", "root")
# (方法, 地址, 请求体) -> 每种身份的状态码, 顺序同 ACTORS. 笔记是 owner 的; editor 有 add_post 和 change_post
EXPECTED = [
    ("GET", "/notes/{note}", "", (200, 200, 200, 200, 200)),
    ("POST", "/notes", '{"title": "{actor}"}', (401, 201, 201, 201, 201)),
    ("PATCH", "/notes/{note}", '{"title": "{actor}"}', (401, 403, 200, 403, 403)),
    ("PUT", "/notes/{note}", '{"title": "{actor}"}', (401, 403, 200, 403, 403)),
    ("GET", "/posts/{post}", "", (200, 200, 200, 200, 200)),
    ("POST", "/posts", '{"title": "p", "category_id": 1}', (401, 403, 403, 201, 201)),
    ("PATCH", "/posts/{post}", '{"title": "q"}', (401, 403, 403, 200, 200)),
    ("PUT", "/posts/{post}", '{"title": "q", "category_id": 2}', (401, 403, 403, 200, 200)),
]


def test_the_default_by_model() -> None:
    assert [type(p) for p in NoteDetail.enforced] == [IsOwnerOrReadOnly]
    assert [type(p) for p in PostList.enforced] == [type(p) for p in PostDetail.enforced]
    assert [type(p) for p in PostDetail.enforced] == [DjangoModelPermissionsOrAnonReadOnly]
    assert ScoreList.enforced == ScoreList.permissions  # 写了就替换默认
    assert [type(p) for p in ScoreList.enforced] == [IsAuthenticated]


def test_every_actor_and_action() -> None:
    client = Client()
    owner, editor = user("owner"), user("editor")
    user("other")
    root = user("root")
    root.is_superuser = True
    root.save()
    editor.user_permissions.add(*Permission.objects.filter(codename__in=["add_post", "change_post"]))
    note = Note.objects.create(user_id=owner.pk, title="n")
    post = Post.objects.create(title="p", category_id=1)
    headers = {name: {"Authorization": f"Bearer {login(client, name)['access']}"} for name in ACTORS[1:]}
    headers["anonymous"] = {}
    found = [
        (
            method,
            path,
            body,
            tuple(
                client.generic(
                    method,
                    path.format(note=note.pk, post=post.pk),
                    body.replace("{actor}", f"{actor}-{method}"),
                    "application/json",
                    headers=headers[actor],
                ).status_code
                for actor in ACTORS
            ),
        )
        for method, path, body, _ in EXPECTED
    ]
    assert found == EXPECTED


def test_an_inactive_user_with_the_permission_is_401() -> None:
    """令牌有效, 用户却已停用: 模型权限要库里的用户, 是 401."""
    client = Client()
    editor = user("editor")
    editor.user_permissions.add(Permission.objects.get(codename="add_post"))
    token = login(client, "editor")["access"]
    editor.is_active = False
    editor.save()
    body = json.dumps({"title": "p", "category_id": 1})
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post("/posts", body, "application/json", headers=headers).status_code == 401


def test_declared_permissions_replace_the_default() -> None:
    """ScoreList 的模型 (Article) 有 user_id, 默认不登录能读; 写了 IsAuthenticated 就是读也要登录."""
    assert Client().get("/scores").status_code == 401
    assert Client().get("/readonly/articles").status_code == 200
