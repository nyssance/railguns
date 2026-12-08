"""railguns.testing 的工具: 权限矩阵, 序列化器契约, 快照."""

import json
import tempfile
from pathlib import Path
from unittest import TestCase

import pytest
from django.test import Client

from railguns.testing import access_matrix, check_snapshot, serializer_contract
from railguns.testing.matrix import routes, sample_path

from .app import endpoints, serializers
from .app.endpoints import api
from .app.models import Article, Note
from .base import user
from .test_auth import login


@pytest.mark.django_db
def test_every_route_and_actor() -> None:
    client = Client()
    amy = user("amy")
    Article.objects.create(pk=1, user_id=amy.pk, username="amy", title="t")
    Note.objects.create(pk=1, user_id=amy.pk, title="n")
    amy_headers = {"Authorization": f"Bearer {login(client, 'amy')['access']}"}
    matrix = access_matrix(api, {"anonymous": {}, "amy": amy_headers}, client=client)
    assert matrix["GET /articles"] == {"anonymous": 200, "amy": 200}
    assert matrix["POST /articles"] == {"anonymous": 401, "amy": 422}  # 未登录先是 401, 再校验请求体
    assert matrix["POST /upload-params/1"] == {"anonymous": 401, "amy": 422}  # 没有请求体的参数: 先检查权限
    assert matrix["GET /users/1/articles"]["anonymous"] == 401
    assert matrix["GET /kinds/news/posts"] == {"anonymous": 200, "amy": 200}  # choices 的路径参数取第一个值
    assert matrix["GET /me"] == {"anonymous": 401, "amy": 200}  # Router 上的接口
    assert matrix["PATCH /notes/1"] == {"anonymous": 401, "amy": 200}
    assert matrix["PATCH /articles/1"] == {"anonymous": 401, "amy": 200}
    assert matrix["PATCH /posts/1"] == {"anonymous": 401, "amy": 403}  # 没有 user_id 列: 要 app.change_post
    assert matrix["GET /broken/articles/1"]["anonymous"] == 500
    assert "POST /auth/logout" not in matrix  # 登出的两个不在矩阵里
    assert "POST /auth/login" in matrix
    assert len(matrix) == len(routes(api))


@pytest.mark.django_db
def test_only_selected_methods() -> None:
    matrix = access_matrix(api, {"anonymous": {}}, methods=("GET",))
    assert matrix
    assert all(key.startswith("GET ") for key in matrix)


def test_sample_path() -> None:
    assert sample_path("/orders/{pk}/files/{path:name}") == "/orders/1/files/sample"
    assert sample_path("/orders/{int:pk}") == "/orders/1"


def test_fields() -> None:
    contract = serializer_contract(serializers)
    fields = contract["tests.app.serializers.ArticleSerializer"]
    assert fields["title"] == {"type": "str", "required": True, "computed": False}
    assert fields["tag_list"]["computed"] is True
    writable = contract["tests.app.serializers.ArticleInput"]
    assert writable["summary"]["required"] is False
    assert "id" not in writable  # 请求体里没有主键
    assert "tests.app.serializers.Publish" in contract


def test_model_schema_fields() -> None:
    """响应的每个字段都是 required, 列有默认值也一样; resolve_<名字> 给值的字段是 computed."""
    fields = serializer_contract(endpoints)["tests.app.endpoints.ArticleOut"]
    assert fields["score"] == {"type": "int", "required": True, "computed": False}  # 列的默认值是 0
    assert fields["tag_list"] == {"type": "list[str]", "required": True, "computed": True}


def test_record_then_compare() -> None:
    case = TestCase()  # check_snapshot 用 unittest 的 fail 和 assertEqual 报告
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "nested" / "matrix.json"
        with pytest.raises(AssertionError, match="不存在, 已写入"):  # 第一次: 写入快照并让测试失败, 提醒检查后提交
            check_snapshot(case, path, {"GET /a": {"anonymous": 200}})
        assert json.loads(path.read_text()) == {"GET /a": {"anonymous": 200}}
        check_snapshot(case, path, {"GET /a": {"anonymous": 200}})
        with pytest.raises(AssertionError):
            check_snapshot(case, path, {"GET /a": {"anonymous": 401}})
