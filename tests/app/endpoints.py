"""测试项目的接口: 资源接口和业务接口. 登录和云存储由 API 自己挂上.

资源接口只声明: 选一个类, 写上模型; 例外各写一行. 默认不登录能读; 写要登录, 有 user_id 的模型只有所有者能改,
没有的 (Post) 要 Django 的模型权限.
笔记和当前用户的接口在一个 Router 上, 和应用自己的接口一样挂到 api.
"""

import uuid
from typing import cast, override

from ninja.pagination import paginate
lazy from django.db.models import Model, QuerySet
lazy from django.http import HttpRequest, HttpResponse

from railguns.auth import optional, required
from railguns.endpoints import API, Router
from railguns.rest_framework.actions import actor
from railguns.rest_framework.generics import CreateAPI, ListAPI, ListCreateAPI, RetrieveAPI, RetrieveUpdateAPI
from railguns.rest_framework.idempotency import idempotent
from railguns.rest_framework.mixins import ImagesFieldMixin, TagsFieldMixin
from railguns.rest_framework.permissions import BlacklistPermission, IsAuthenticated, IsOwnerOnList
from railguns.schemas import ModelSchema
lazy from railguns.rest_framework.serializers import ImageList

from . import services
from .models import Article, Blacklist, LoudArticle, Note, Post
from .serializers import Checked, Me, Publish, Published, Stamped, Title

api = API()  # 登录已经挂在 /auth, 云存储挂在根上
router = Router()  # 笔记, /me, /articles/{pk}/check
api.add_router("", router)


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


@api.viewset("/articles")
class ArticleList(ListCreateAPI):
    """文章列表和创建, 可以按 score 和 username 筛选, score 和 created_time 可以按范围筛选."""

    schema = ArticleOut
    filter_fields = ("score", "username", "score=Number", "created_time=DateTime")


@api.viewset("/articles")
class ArticleDetail(RetrieveUpdateAPI):
    """文章详情和修改, 只有所有者能改 (模型有 user_id 列, 默认的权限)."""

    schema = ArticleOut


@api.viewset("/readonly/articles")
class ReadOnlyArticleList(ListAPI):
    """只读的文章列表, 按 score 排, 同分的新的在前."""

    model = Article
    ordering_fields = ("score", "-id")


@api.viewset("/readonly/articles")
class ReadOnlyArticleDetail(RetrieveAPI):
    """只读的文章详情."""

    model = Article


@api.viewset("/scores")
class ScoreList(ListCreateAPI):
    """只有三列, score 只读. 读也要登录."""

    model = Article
    fields = ("id", "title", "score")
    read_only_fields = ("score",)
    permissions = (IsAuthenticated(),)


@api.viewset("/users/{user_id}/articles")
class UserArticleList(ListAPI):
    """某个用户的文章, 只有本人能看."""

    model = Article
    permissions = (IsOwnerOnList(),)


@api.viewset("/guarded/articles")
class GuardedArticleList(ListAPI):
    """黑名单里的 IP 不能访问."""

    model = Article
    permissions = (BlacklistPermission(Blacklist),)


@api.viewset("/kinds/{kind}/posts")
class KindPostList(ListAPI):
    """路径参数 kind 是有 choices 的字段: 只能是其中的值."""

    model = Post


@api.viewset("/drafts")
class DraftCreate(CreateAPI):
    """只能创建."""

    model = Article


@api.viewset("/loud/articles")
class LoudArticleList(ListCreateAPI):
    """模型覆盖了 save()."""

    model = LoudArticle


@router.viewset("/notes")
class NoteList(ListCreateAPI):
    """笔记: 所有者只有 user_id, 标题唯一, rank 由数据库生成."""

    model = Note


@router.viewset("/notes")
class NoteDetail(RetrieveUpdateAPI):
    """笔记详情和修改."""

    model = Note


@router.viewset("/stamped/notes")
class StampedNoteList(ListCreateAPI):
    """覆盖了 perform_create: 标题加上 "!"."""

    model = Note

    @override
    def perform_create(self, obj: Model) -> None:
        note = cast("Note", obj)  # 这个类的 model 是 Note
        note.title += "!"
        super().perform_create(note)


@api.viewset("/posts")
class PostList(ListCreateAPI):
    """帖子列表和创建."""

    model = Post


@api.viewset("/posts")
class PostDetail(RetrieveUpdateAPI):
    """帖子详情和修改: 没有 user_id 列, 改要 app.change_post."""

    model = Post


@api.viewset("/broken/articles")
class BrokenArticleDetail(RetrieveAPI):
    """查询时出错, 用来验证未处理的异常是 500 并记日志."""

    model = Article

    @override
    def get_queryset(self) -> QuerySet:
        msg = "resource view failed"
        raise RuntimeError(msg)


@api.get("/whoami", response=Me)
def whoami(request: HttpRequest) -> Me:
    """不带令牌是匿名用户.

    Returns:
        当前用户.

    """
    return services.whoami(actor(request))


@router.get("/me", response=Me, auth=required)
def me(request: HttpRequest) -> Me:
    """读也要登录.

    Returns:
        当前用户.

    """
    return services.whoami(actor(request))


@api.post("/articles/{pk}/publish", response=Published)
@idempotent
def publish(request: HttpRequest, pk: int, data: Publish) -> Published:
    return services.publish(actor(request), pk, data)


def stamp(title: str) -> str:
    """业务函数之后的处理, 比如签发令牌. 标题是 explode 时在这里出错, 用来验证业务函数的写入也会回滚.

    Returns:
        随机的戳.

    Raises:
        RuntimeError: 标题是 explode.

    """
    if title == "explode":
        msg = "after the service"
        raise RuntimeError(msg)
    return uuid.uuid4().hex


@api.post("/articles/{pk}/stamp", response=Stamped)
@idempotent
def publish_stamped(request: HttpRequest, pk: int, data: Publish) -> Stamped:
    published = services.publish(actor(request), pk, data)
    return Stamped(**published.model_dump(), stamp=stamp(data.title))


@api.post("/articles/{pk}/located", response=Published)
@idempotent
def publish_located(request: HttpRequest, pk: int, data: Publish, response: HttpResponse) -> Published:
    """响应带上 Location 头和一个 cookie, 重放时也有.

    Returns:
        发布的文章.

    """
    response["Location"] = f"/articles/{pk}"
    response.set_cookie("published", str(pk), max_age=60, httponly=True, samesite="Lax")
    return services.publish(actor(request), pk, data)


@api.get("/titles", response=list[Title])
@paginate
def titles(request: HttpRequest) -> QuerySet:
    """返回 QuerySet, railguns 的分页, 规则和资源接口的列表一样.

    Returns:
        启用的文章的标题.

    """
    return services.titles()


@router.post("/articles/{pk}/check", response=Checked, auth=optional)
def check_article(request: HttpRequest, pk: int) -> Checked:
    return services.check_article(pk)


@api.get("/upstream/{status}", response=Checked)
def upstream(request: HttpRequest, status: int) -> Checked:
    return services.upstream(status)
