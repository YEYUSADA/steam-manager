"""Steam 接口领域异常。

重试装饰器只对 :class:`SteamTransientError`（以及 httpx 网络异常）退避重试；
认证失败、私密愿望单等“重试也不会变好”的错误直接抛出。
"""

from __future__ import annotations


class SteamError(Exception):
    """Steam 接口相关错误的基类。"""


class SteamTransientError(SteamError):
    """可重试的瞬时错误：HTTP 429/5xx、响应非 JSON、网络异常包装等。"""


class SteamAuthError(SteamError):
    """认证失败：API Key 无效、资料私密、商店 Cookie 过期或缺少登录态。"""


class SteamSessionExpiredError(SteamAuthError):
    """商店写操作会话失效（Steam 返回 ``{"success": false, "wishlistCount": 0}``）。

    读愿望单使用 Web API Key，不受商店 Cookie 影响；写愿望单依赖
    ``sessionid`` + ``steamLoginSecure``。一旦出现此异常，说明该账号的商店
    会话已失效，必须重新登录刷新 Cookie，继续批量执行其余动作没有意义。
    """


class SteamPrivateWishlistError(SteamError):
    """愿望单私密，无法通过公开接口扫描。"""


class SteamApiKeyMissingError(SteamError):
    """未配置 Steam Web API Key，无法调用需要 key 的接口。"""


class SteamParseError(SteamError):
    """接口返回结构与预期不符（Steam 接口变更时出现）。"""
