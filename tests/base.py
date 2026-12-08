"""测试的公共函数: 建用户."""

from typing import TypedDict, Unpack

from django.contrib.auth.models import User

PASSWORD = "pw-123456"


class Flags(TypedDict, total=False):
    """测试用户可以改的标志."""

    is_active: bool
    is_staff: bool


def user(username: str, **fields: Unpack[Flags]) -> User:
    """建一个用户, 密码是 PASSWORD.

    Returns:
        新建的用户.

    """
    return User.objects.create_user(username, password=PASSWORD, **fields)
