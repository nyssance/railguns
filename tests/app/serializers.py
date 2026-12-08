lazy from datetime import datetime

from pydantic import BaseModel, computed_field

from railguns.rest_framework.mixins import ImagesFieldMixin, TagsFieldMixin
lazy from railguns.rest_framework.serializers import ImageList


class ArticleSerializer(BaseModel):
    """响应."""

    id: int
    created_time: datetime
    title: str
    summary: str
    images: str
    tags: str
    score: int
    is_active: bool
    user_id: int
    username: str

    @computed_field
    @property
    def image_list(self) -> ImageList:
        return ImagesFieldMixin().get_images(self)

    @computed_field
    @property
    def tag_list(self) -> list[str]:
        return TagsFieldMixin().get_tags(self)


class ArticleInput(BaseModel):
    """请求体. 这里没有的字段, 请求体改不了."""

    title: str
    summary: str = ""
    images: str = ""
    tags: str = ""
    score: int = 0
    is_active: bool = True


class Publish(BaseModel):
    """发布的请求体."""

    title: str


class Published(BaseModel):
    """发布的结果."""

    id: int
    title: str


class Stamped(BaseModel):
    """发布之后再由处理函数加上的戳: 幂等的接口存下的是处理函数最后的响应."""

    id: int
    title: str
    stamp: str


class Me(BaseModel):
    """当前用户."""

    user_id: int | None
    username: str


class Title(BaseModel):
    """一行标题."""

    id: int
    title: str


class Checked(BaseModel):
    """完成. 不叫 Done: railguns.auth 的登出已经有一个 Done, 接口定义里一个名字只能是一个类."""

    ok: bool


class Profile(BaseModel):
    """登录时附带的用户资料 (RAILGUNS_LOGIN_PROFILE)."""

    username: str
