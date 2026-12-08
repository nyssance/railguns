"""测试用的路由: ROUTED 里的模型 (app_label.ModelName) 读写都在 other 库, 默认没有. 多库的测试临时加进去."""

lazy from django.db.models import Model

ROUTED: set[str] = set()


class Router:
    """ROUTED 里的模型去 other 库, 别的不管 (None: 默认库)."""

    def db_for_read(self, model: type[Model], **hints: object) -> str | None:
        return "other" if model._meta.label in ROUTED else None

    def db_for_write(self, model: type[Model], **hints: object) -> str | None:
        return self.db_for_read(model, **hints)
