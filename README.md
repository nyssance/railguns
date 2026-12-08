# RailgunS

[![Downloads](https://pepy.tech/badge/railguns)](https://pepy.tech/project/railguns)
[![PyPI](https://img.shields.io/pypi/v/railguns)](https://pypi.org/project/RailgunS/)
[![Python](https://img.shields.io/pypi/pyversions/railguns)](https://www.python.org)
[![Django](https://img.shields.io/pypi/djversions/railguns)](https://www.djangoproject.com)
[![License](https://img.shields.io/pypi/l/railguns)](https://opensource.org/licenses/MIT)

Only My Railgun

---

railguns 是建在 Django 和 django-ninja 上的一层接口约定: 资源接口 (列表, 创建, 详情, 修改) 只声明模型, 其余由模型推导;
别的接口写成 "收参数 -> 调业务函数 -> 回结果" 的固定两层. 登录, 权限, 分页, 错误格式, 幂等都由库提供, 项目只挂载.

## 安装

```shell
uv add railguns
```

| | 支持范围 |
|---|---|
| Python | 3.15 |
| Django | 6.1 |
| django-ninja | 1.8 |
| 数据库 | 只支持 PostgreSQL, 并且必须配连接池 |

## 项目里的文件

```text
project/
  settings.py         Django 的配置: 数据库, INSTALLED_APPS
  urls.py             把 railguns 的页面和你的 api 挂到网址上
  app/models.py       表: 每个类是一张表, 从 railguns 的基类继承
  app/serializers.py  业务接口的请求体和响应 (Pydantic 模型)
  app/services.py     业务函数: 不碰请求, 出错抛 railguns 的异常
  app/endpoints.py    接口: api = API(), 资源类和业务接口都写在这里
```

`settings.py` 里要有:

```python
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_ckeditor_5",
    "railguns",
    "app",
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "railguns",
        "OPTIONS": {"pool": {"min_size": 1, "max_size": 8}},
    }
}
```

`urls.py`:

```python
from django.urls import path

from railguns.urls import urlpatterns as railguns_urlpatterns

from .app.endpoints import api

urlpatterns = [*railguns_urlpatterns, path("", api.urls)]  # Django 读 ROOT_URLCONF 的 urlpatterns
```

## 模型

从基类里选一个, 常用的列随之确定:

| 基类 | 带的列 |
|---|---|
| `BaseModel` | `created_time`, `updated_time`, `is_active` |
| `OwnerModel` | 上面的, 加所有者 `user_id`, `username`, `user_avatar` |
| `PostModel` | 上面的, 加 `title`, `summary`, `images`, `tags` |

```python
from django.db import models

from railguns.django.db.models import PostModel


class Article(PostModel):
    """内容类模型: 带 is_active, 时间, 所有者三个字段, 标题, 图片, 标签."""

    score = models.IntegerField(default=0)

    class Meta(PostModel.Meta):
        """和 PostModel 一样."""
```

有 `is_active` 的模型, 读只看启用的行. 有所有者列的模型, 创建时由登录的用户填写, 请求体里没有这几列.

## 资源接口

选五个类之一 (`CreateAPI`, `ListAPI`, `ListCreateAPI`, `RetrieveAPI`, `RetrieveUpdateAPI`), 写上模型:

```python
from railguns.endpoints import API
from railguns.rest_framework.generics import ListCreateAPI, RetrieveUpdateAPI

api = API()  # 登录已经挂在 /auth


@api.viewset("/notes")
class NoteList(ListCreateAPI):
    model = Note


@api.viewset("/notes")
class NoteDetail(RetrieveUpdateAPI):
    model = Note
```

这就是 `GET /notes`, `POST /notes`, `GET /notes/{pk}`, `PUT /notes/{pk}` 和 `PATCH /notes/{pk}`. 响应是模型的列,
请求体是能编辑的列 (去掉主键, 自动生成的列, 所有者). 违反唯一约束是 409, `fields` 里是约束的字段
(约束按表内省一次, 进程启动之后迁移加的约束在第一次违反时重新内省, 不用重启). 修改只保存请求体写的列,
`perform_update` 改了的列和 `auto_now` 的列, 只保存一次. 覆盖了 `save()` 的模型也一样: 覆盖的 `save()` 改了别的列时,
自己把它们加到 `update_fields` 再传给 `super().save()` (Django 的要求).

### 例外

和默认不一样的地方, 各写一行:

| 属性 | 例子 | 作用 |
|---|---|---|
| `fields` / `exclude` | `("id", "title", "score")` | 响应的列. 都不写时去掉 `updated_time` 和 `is_active` |
| `read_only_fields` | `("score",)` | 请求体里没有的列 |
| `filter_fields` | `("score", "score=Number", "created_time=DateTime")` | 列表的筛选参数. `score=Number` 是 `min_score` 和 `max_score`, `created_time=DateTime` 是 `created_time_after` 和 `created_time_before` (都包含边界) |
| `ordering_fields` | `("score", "-id")` | 列表的顺序, `-` 是倒序. 不写时是模型的 `Meta.ordering` |
| `permissions` | `(IsAuthenticated(),)` | 替换默认的权限, 见[权限](#权限) |
| `schema` | `ArticleOut` | 带不是列的字段的响应, 模型取自它的 `Meta` |

```python
@api.viewset("/scores")
class ScoreList(ListCreateAPI):
    """只有三列, score 只读. 读也要登录."""

    model = Article
    fields = ("id", "title", "score")
    read_only_fields = ("score",)
    permissions = (IsAuthenticated(),)
```

写错的声明 (不存在的列, 范围的写法和列的类型不符) 在导入时就报错, 不等到请求.

### 不是列的字段

继承 `railguns.schemas.ModelSchema`, 在 `Meta` 里写模型, 字段的值由 `resolve_<名字>` 给出:

```python
from railguns.rest_framework.mixins import ImagesFieldMixin, TagsFieldMixin
from railguns.rest_framework.serializers import ImageList
from railguns.schemas import ModelSchema


class ArticleOut(ModelSchema):
    """文章的响应: 列来自模型, 另有两个计算字段."""

    image_list: ImageList
    tag_list: list[str]

    class Meta:
        """去掉 updated_time."""

        model = Article
        exclude = ("updated_time",)

    @staticmethod
    def resolve_image_list(obj: Article) -> ImageList:
        return ImagesFieldMixin().get_images(obj)

    @staticmethod
    def resolve_tag_list(obj: Article) -> list[str]:
        return TagsFieldMixin().get_tags(obj)


@api.viewset("/articles")  # tag 默认是路径最后一个不是参数的段, 这里是 articles
class ArticleDetail(RetrieveUpdateAPI):
    """文章详情和修改, 只有所有者能改 (模型有 user_id 列, 默认的权限)."""

    schema = ArticleOut
```

### 可以覆盖的方法

`get_queryset()`, `perform_create(obj)` 和 `perform_update(obj)`. 比如保存前改一个值:

```python
@api.viewset("/stamped/notes")
class StampedNoteList(ListCreateAPI):
    model = Note

    @override
    def perform_create(self, obj: Model) -> None:
        note = cast("Note", obj)  # 这个类的 model 是 Note
        note.title += "!"
        super().perform_create(note)
```

## 权限

默认读 (`GET`, `HEAD`, `OPTIONS`) 都不用登录, 写都要登录:

| 接口 | 创建 | 修改 (`PUT`, `PATCH`) |
|---|---|---|
| 资源类, 模型有 `user_id` 列 (`IsOwnerOrReadOnly`) | 登录就行, 所有者列由登录的用户填写 | 只有这一行的所有者, 管理员也不例外 |
| 资源类, 模型没有 `user_id` 列 (`DjangoModelPermissionsOrAnonReadOnly`) | 要 `<app>.add_<model>` | 要 `<app>.change_<model>` |
| 业务接口 (`API` 的认证 `railguns.auth.default`) | 登录就行 | 登录就行 |

业务接口的例外用 ninja 的 `auth=`, 认证在校验参数之前, 令牌无效总是 401:

| `auth=` | 不带令牌 |
|---|---|
| 不写 (`railguns.auth.default`) | 读是匿名用户, 写是 401 |
| `railguns.auth.required` | 都是 401: `@api.get("/me", response=Me, auth=required)` |
| `railguns.auth.optional` | 都是匿名用户 (注册, 发验证码): `@api.post("/users", response={201: Session}, auth=optional)` |

资源类写 `permissions = (...)`, 替换按模型的默认. 模型权限用 `user.has_perm` (用户查一次库): 超级用户都有, 停用的用户没有.
没通过时, 未登录是 401, 已登录是 403. 都在 `railguns.rest_framework.permissions` 里:

| 类 | 规则 |
|---|---|
| `AllowAny` | 谁都可以 |
| `IsAuthenticated` | 要登录 |
| `IsAuthenticatedOrReadOnly` | 读谁都可以, 写要登录 |
| `DjangoModelPermissionsOrAnonReadOnly` | 读谁都可以, 写要登录并且有 Django 的模型权限 (`add_`, `change_`) |
| `IsOwner` | 对象的 `user_id` 是当前用户 |
| `IsOwnerOrReadOnly` | 读谁都可以, 写要是对象的所有者 (有 `user_id` 列的资源类的默认) |
| `IsOwnerOnList` | 列表路径里的 `user_id` 是当前用户 |
| `IsMe` | 对象就是当前用户 |
| `IsMeOrReadOnly` | 读谁都可以, 写要对象是当前用户 |
| `IsRelationOrReadOnly` | 读谁都可以, 写要当前用户是对象的 `from_id` 或 `to_id` |
| `BlacklistPermission(Blacklist)` | 请求的 IP 在黑名单模型里时拒绝 |

## 登录

`API()` 自己把登录挂在 `/auth`. 令牌是 JWT, 访问令牌 5 分钟过期; 刷新令牌 1 天过期, 只能用一次.
这些接口和别的写一样整个请求在一个事务里: 响应失败时签发的刷新令牌一起回滚.

| 接口 | 请求体 | 响应 |
|---|---|---|
| `POST /auth/login` | `{"username", "password"}` | `{"token", "access", "refresh"}`, 加上 `RAILGUNS_LOGIN_PROFILE` 指定的用户资料 |
| `POST /auth/refresh` | `{"refresh"}` | `{"access", "refresh"}` |
| `POST /auth/logout` | `{"refresh"}` | `{"ok": true}` |
| `POST /auth/logout-all` | 无 | `{"ok": true}`, 这个用户所有设备的刷新令牌都失效 |

之后的请求带上 `Authorization: Bearer <access>`. 云存储的签名也已经挂上: `GET /download-url/{cloud}`,
`POST /upload-params/{cloud}`.

## 业务接口

增查改以外的都是业务接口: 接口函数只收参数和回结果, 业务写在 `services.py`. 写 (`POST`, `PUT`, `PATCH`, `DELETE`)
的整个请求在一个数据库事务里, 包括响应的校验和渲染, 响应 >= 400 时全部回滚; 读不开事务, 资源接口也一样. 请求体和响应是 Pydantic 模型.
提交时的错误 (延迟检查的约束) 也是固定的错误格式: 唯一约束 409, 其余 500.

有多个库时, 写的请求开始时只开 `default` 的事务 (带幂等键时还有 `router.db_for_write(IdempotencyKey)` 的库,
锁, 占位和存下的响应都在这个库的事务里, 它最后提交). 别的库在第一次写的时候加入请求的事务, 随请求回滚:
资源类的保存, `ShardModel` 的分库和刷新令牌的库, railguns 自己加入; 没写的库不取连接. 先加入的后提交.
各库分别提交, 没有两阶段提交: 提交时一个库失败, 它和还没提交的库回滚, 先提交的留下.
业务代码用别的方式写别的库 (比如 `.using("db_3")`, 或者在那个库上开自己的 `atomic`) 时, 先调用
`railguns.endpoints.join("db_3")`, 这个库就加入请求的事务. `join` 要在自己的 `transaction.atomic(using="db_3")`
之前调用: 在请求里自己开着的块里调用是 `RuntimeError` (500). 请求开始前就开着的事务 (测试外层的, `ATOMIC_REQUESTS`) 照常加入. 测试里用到别的库时写 `pytest.mark.django_db(databases="__all__")`.

接口定义里一个名字只能是一个类 (ninja 按类名合并, 同名的会互相覆盖): 两个不同的 Pydantic 模型同名 (包括嵌套在字段和计算字段里的),
第一次取 `api.urls` (启动) 时就报错, 报出两个类.

```python
# endpoints.py
@api.post("/articles/{pk}/publish", response=Published)
@idempotent
def publish(request: HttpRequest, pk: int, data: Publish) -> Published:
    return services.publish(actor(request), pk, data)


# services.py
def publish(actor: Actor, pk: int, data: Publish) -> Published:
    article = Article.objects.filter(pk=pk).first()
    if article is None:
        msg = "没有这篇文章"
        raise NotFound(msg)
    ...
    return Published(id=article.pk, title=article.title)
```

接口就是 django-ninja 的写法: `response=` (`{201: Out}` 是 201), `auth=` (见[权限](#权限)), `@paginate` (见[分页](#分页)).
没写 `operation_id` 时是函数名转成的写法: `upload_params` -> `UploadParams`.

`@idempotent` (`railguns.rest_framework.idempotency`, 写在路由的装饰器下面): 客户端带 `Idempotency-Key` 头重试 (网络超时, 重复点击) 时只执行一次, 之后直接返回存下的响应.
存下的是 ninja 渲染出的响应, 重放时状态码, 响应体, 响应头和 cookie 都和原来一样. 同一个键配不同的请求 (方法, 带查询参数的路径, 请求体) 是 422,
第一次还没处理完是 409. 重放之前照常认证. 键要登录才能用, 保留 24 小时, 定时运行
`manage.py clearidempotencykeys` 删掉过期的. 资源接口的创建自动支持, 不用写.

业务错误在 `railguns.rest_framework.errors` 里, 在 services 里直接抛:

| 异常 | 状态码 | code |
|---|---|---|
| `BusinessError` | 400 | `invalid` |
| `NotAuthenticated` | 401 | `not_authenticated` |
| `PermissionDenied` | 403 | `permission_denied` |
| `NotFound` | 404 | `not_found` |
| `Conflict` | 409 | `conflict` |
| `TooManyRequests` | 429 | `rate_limited` |
| `BadGateway` | 502 | `bad_gateway` |
| `ServiceUnavailable` | 503 | `service_unavailable` |

要自己的 code 时: `raise Conflict("已经发布过", code="published")`. `full_clean()` 抛的 `ValidationError` 不用转换, 是 400 带 `fields`.

## 分页

列表的查询参数是 `page` (从 1 开始) 和 `page_size` (默认 20, 最多 1000). 页码无效或超出最后一页是 404.

```json
{"count": 3, "next": "http://testserver/articles?page=2&page_size=2", "previous": null, "results": [...]}
```

业务接口用 ninja 的 `@paginate`, `response=list[T]`, 返回 QuerySet 或序列. railguns 的分页 (`Pagination`) 是它的默认,
规则和资源接口的列表一样 (QuerySet 在 SQL 里切片), 接口定义里叫 `TPage`. 项目写了 `NINJA_PAGINATION_CLASS` 时用项目的:

```python
@api.get("/titles", response=list[Title])
@paginate
def titles(request: HttpRequest) -> QuerySet:
    return Article.objects.filter(is_active=True).values("id", "title")
```

## 错误格式

所有错误 (参数校验, 未登录, 没有权限, 404, 业务错误, 未处理的异常) 都是一种格式. `code` 给程序判断, `detail` 给人看,
`fields` 只在有字段错误时出现:

```json
{"code": "not_authenticated", "detail": "Unauthorized"}
{"code": "validation", "detail": "Request validation failed", "fields": [{"loc": ["body", "title"], "msg": "Field required", "type": "missing"}]}
```

未处理的异常是 500, 记到 `django.request` 日志.

## 启动检查

Django 的系统检查 (`manage.py check`, `runserver`, `migrate` 都会运行), 不符合就报错:

| id | 检查 |
|---|---|
| `railguns.E001` | 数据库引擎是 PostgreSQL |
| `railguns.E002` | 数据库配了连接池 (`OPTIONS["pool"]`) |
| `railguns.E003` | 模型不用 `ForeignKey` / `OneToOneField` / `ManyToManyField`. 别的表的行用 id 列引用, 比如 `category_id = models.PositiveBigIntegerField()` |
| `railguns.E004` | `RAILGUNS_FOREIGN_KEY_APPS` (确实要用外键的应用, 整个应用不检查 E003) 是已安装应用的标签列表 |

## 生产启动

Granian 随 railguns 一起装好, 一条命令:

```shell
granian --interface wsgi --host 0.0.0.0 --workers 4 myproject.wsgi:application
```

`myproject/wsgi.py` 是 Django `startproject` 生成的那个文件. `--workers` 填机器的核数. 其余参数见 `granian --help`,
每个参数都有对应的环境变量 (`GRANIAN_WORKERS` 等).

## 开发

```shell
uv sync --extra test
uv run --no-sync pytest -q -p no:cacheprovider --create-db
```

`tests/` 是一个最小的项目 (`tests/app`), 上面的例子都取自它. 需要一个 PostgreSQL, 默认连本机 5432 端口, 用当前系统用户;
也可以用 `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD` 指定. 发布前检查装好的包:

```shell
sh scripts/check_wheel.sh
```

## License

RailgunS is released under the MIT license. [See LICENSE](https://github.com/nyssance/railguns/blob/main/LICENSE) for details.
