"""序列化器的字段混入."""

import datetime as dt
from types import SimpleNamespace

import pytest
from django.contrib.auth.hashers import check_password
from django.core.exceptions import ValidationError
from django.utils import timezone

from railguns.rest_framework import mixins

MEDIA = SimpleNamespace(
    images=" a.png\n\n b.png ", tags="one## two ", start_time=dt.datetime(2025, 2, 1, 12, tzinfo=dt.UTC), period=2
)


def test_images_and_tags() -> None:
    assert mixins.ImagesFieldMixin().get_images(MEDIA).model_dump() == {
        "count": 2,
        "data": [{"uri": "a.png"}, {"uri": "b.png"}],
    }
    assert mixins.TagsFieldMixin().get_tags(MEDIA) == ["one", "two"]
    with pytest.raises(AttributeError):  # 模型上没有这个字段是声明错了, 不返回提示字符串
        mixins.TagsFieldMixin().get_tags(object())


def test_dates() -> None:
    with timezone.override(dt.UTC):
        assert mixins.StartDateFieldMixin().get_start_date(MEDIA) == "2025-02-01"
        assert mixins.EndDateFieldMixin().get_end_date(MEDIA) == "2025-02-02"
        assert mixins.EndDateFieldMixin().get_end_date(SimpleNamespace(period=0)) == ""


def test_password() -> None:
    assert check_password("abc12345", mixins.PasswordFieldMixin().validate_password("abc12345"))
    with pytest.raises(ValidationError):
        mixins.PasswordFieldMixin().validate_password("short")
