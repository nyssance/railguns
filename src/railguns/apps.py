from importlib import import_module
from typing import override

from django.apps import AppConfig
from django.conf import settings
from ninja.conf import settings as ninja_settings


class RailgunsConfig(AppConfig):
    """railguns 应用: 注册系统检查, @paginate 默认用 railguns 的分页."""

    name = "railguns"
    verbose_name = "RailgunS"
    default_auto_field = "django.db.models.BigAutoField"  # 不取决于项目的 DEFAULT_AUTO_FIELD, 迁移才是固定的

    @override
    def ready(self) -> None:
        import_module(".checks", self.name)  # 导入就注册了系统检查
        if not hasattr(settings, "NINJA_PAGINATION_CLASS"):  # ninja 的配置, 项目写了就用项目的
            ninja_settings.PAGINATION_CLASS = "railguns.rest_framework.pagination.Pagination"
