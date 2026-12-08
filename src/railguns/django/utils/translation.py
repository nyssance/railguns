from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django.utils.translation import override
lazy from django.utils.functional import Promise


def dj_gettext(message: str) -> Promise:
    """获取Django原生翻译.

    Returns:
        延迟翻译的字符串.

    """
    return _(message)


def format_gettext_lazy(message1: str, message2: str) -> Promise:
    """两个词分别翻译, 用空格连起来.

    Returns:
        延迟格式化的字符串.

    """
    return format_lazy("{} {}", _(message1), _(message2))


def get_untranslated_text(text: Promise | str) -> str:
    """延迟翻译的字符串的原文: 不用任何翻译求值. 用 override("en") 得到的是英语翻译 (首字母可能大写), 不是原文.

    Returns:
        原文.

    """
    with override(None):
        return str(text)
