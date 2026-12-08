"""业务接口的写法.

资源接口 (增查改) 用 generics 里的五个类: CreateAPI, ListAPI, ListCreateAPI, RetrieveAPI, RetrieveUpdateAPI.
除此之外的接口都是业务接口, 固定分成两层. 写的接口由框架包在一个事务里, 出错全部回滚:

    # api.py: 只做三件事, 认证 / 收参数 / 回结果
    @router.post("/repayments", response=RepayResult)
    def repay(request, data: RepayInput):
        return services.repay(actor(request), data)

    # services.py: 纯业务. 不碰 request, 不拼响应, 出错抛 errors 里的异常
    def repay(actor, data):
        order = Order.objects.select_for_update().get(pk=data.order_id)
        if order.user_id != actor.user_id and not actor.user.is_staff:
            raise PermissionDenied("不是你的订单")
        ...

这样业务函数可以脱离接口单独测试, 定时任务和管理命令也能直接调用.
"""

from django.contrib.auth.models import AnonymousUser
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.http import HttpRequest

lazy from railguns.auth import active_user, get_user

from .permissions import get_user_id


class Actor:
    """当前操作人.

    user_id 从 token 上下文取, 不查库, 未登录时为 None. 需要用户的其他信息 (是否员工, 是否停用) 时用 user,
    它每次请求只查一次库. 不从 token 里读这些信息: token 签发之后用户的状态可能已经变了.
    """

    def __init__(self, user_id: int | None = None, request: HttpRequest | None = None) -> None:
        """user_id 是 None 时是未登录的用户. request: 接口里的操作人 (见 actor), 用户取自它 (auth.get_user)."""
        self.user_id = user_id
        self.request = request
        self._user: AbstractBaseUser | AnonymousUser | None = None

    @property
    def is_authenticated(self) -> bool:
        """是否已登录.

        Returns:
            有 user_id 时为 True.

        """
        return self.user_id is not None

    @property
    def user(self) -> AbstractBaseUser | AnonymousUser:
        """用户, 只查一次库. 规则和接口一样 (auth.get_user): 已删除或停用是 401.

        Returns:
            用户, 未登录时是 AnonymousUser.

        """
        if self._user is None:
            if self.request is not None:
                self._user = get_user(self.request)
            else:  # 定时任务, 管理命令: 只有 user_id
                self._user = active_user(self.user_id) if self.is_authenticated else AnonymousUser()
        return self._user


def actor(request: HttpRequest) -> Actor:
    """请求的操作人, 从令牌取 user_id (见 permissions.get_user_id).

    Returns:
        操作人.

    """
    user_id = get_user_id(request)
    return Actor(int(user_id) if user_id else None, request)
