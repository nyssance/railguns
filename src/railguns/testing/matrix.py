"""权限矩阵: 每条路由用每种身份请求一次, 记下状态码."""

import operator
import re
from enum import Enum
from inspect import Parameter, signature
from typing import Annotated, Literal, get_args, get_origin
lazy from collections.abc import Callable, Collection, Mapping

from django.test import Client
lazy from ninja import NinjaAPI

from railguns import auth

WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
LOGOUT = (auth.logout, auth.logout_all)


def sample_value(annotation: object) -> str:
    """路径参数的一个合法值: 只能取某几个值的 (Literal, Enum) 取第一个, 其余是 1.

    Returns:
        参数的值.

    """
    if get_origin(annotation) is Annotated:  # 带约束的类型, 比如 choices 加上 max_length
        annotation = get_args(annotation)[0]
    if get_origin(annotation) is Literal:
        return str(get_args(annotation)[0])
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return str(next(iter(annotation)).value)
    return "1"


def sample_path(path: str, handler: Callable | None = None) -> str:
    """把路由模板变成一个具体地址: /orders/{pk}/files/{path:name} -> /orders/1/files/sample.

    给了处理函数时, 参数的值按它的类型取, 比如 /exams/{category} 的 category 只能是几个值之一, 就取第一个.

    Returns:
        具体的地址.

    """
    path = re.sub(r"\{path:\w+\}", "sample", path)
    parameters: Mapping[str, Parameter] = signature(handler, eval_str=True).parameters if handler is not None else {}

    def value(match: re.Match[str]) -> str:
        found = parameters.get(match.group(1))
        return sample_value(found.annotation) if found is not None else "1"

    return re.sub(r"\{(?:\w+:)?(\w+)\}", value, path)


def routes(api: NinjaAPI) -> dict[tuple[str, str], Callable]:
    """列出 API 的每条路由 (不含登出): {(方法, 带前缀的路由模板): 处理函数}.

    Returns:
        路由.

    """
    root = api.get_root_path({})
    found = {}
    for bound in api._get_bound_routers():
        for path, view in bound.path_operations.items():
            template = re.sub(r"/+", "/", "/".join(part for part in (root, bound.prefix, path) if part))
            for operation in view.operations:
                if operation.view_func not in LOGOUT:
                    found |= {(method, template): operation.view_func for method in operation.methods}
    return found


def access_matrix(
    api: NinjaAPI, actors: dict, *, methods: Collection[str] | None = None, client: Client | None = None
) -> dict:
    """每条路由用每种身份请求一次, 返回 {"GET /api/v1/orders/1": {"anonymous": 401, "staff": 200}}.

    actors: {身份名: 请求头}, 比如 {"anonymous": {}, "staff": {"Authorization": "Bearer ..."}}
    methods: 只测这些请求方法, 默认全部. 写方法发的是空的 JSON 对象.
        ninja 先校验参数和请求体, 再进处理函数检查权限: 要请求体的写方法, 未登录也是 422.
    client: Django 的测试客户端 (比如 TestCase 的 self.client). 不传时自己建一个, 处理函数的异常记为 500.

    登出的两个接口不在矩阵里: 请求它们会让这个身份的令牌失效, 之后的每一格都会变成 401.

    Returns:
        {"方法 地址": {身份名: 状态码}}.

    """
    opened = client if client is not None else Client(raise_request_exception=False)
    matrix = {}
    for (method, path), handler in sorted(routes(api).items(), key=operator.itemgetter(0)):
        if methods and method not in methods:
            continue
        url = sample_path(path, handler)
        data, content_type = ("{}", "application/json") if method in WRITE_METHODS else ("", "")
        matrix[f"{method} {url}"] = {
            name: opened.generic(method, url, data, content_type, headers=headers).status_code
            for name, headers in actors.items()
        }
    return matrix
