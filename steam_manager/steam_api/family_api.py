"""Steam 家庭组接口（``IFamilyGroupsService``）：查询家庭组与共享库游戏列表。

为什么需要它：Web API ``IPlayerService/GetOwnedGames`` 只返回账号“直接拥有”的游戏，
拿不到家庭组里其他成员共享的游戏；而新版 Steam 客户端也不再像旧版那样把共享列表
写进 ``localconfig.vdf``。实测唯一稳定可用的来源是 Steam 客户端的 Web 接口：

* ``IFamilyGroupsService/GetFamilyGroupForUser/v1``：查询账号所属家庭组 ID；
* ``IFamilyGroupsService/GetSharedLibraryApps/v1``：查询该家庭组共享库中的全部 App
  （含拥有者 ``owner_steamids``、名称、``exclude_reason`` 等）。

这两个接口不接受 Web API Key，但接受 ``access_token``。实测商店登录 Cookie
``steamLoginSecure`` 里的 JWT（``<steamid>||<jwt>``，aud=web:store）可以直接作为
``access_token`` 使用，因此已经扫码登录保存过商店会话的账号无需重新登录。
JWT 过期（约 24 小时）时接口会返回 401/403，上层提示重新扫码即可。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import unquote

from steam_manager.steam_api.errors import SteamParseError
from steam_manager.steam_api.http import HttpJsonClient

logger = logging.getLogger(__name__)

API_BASE = "https://api.steampowered.com"
# exclude_reason 的取值中只有 0 表示“当前账号确实可以通过家庭共享游玩”；
# 1=账号侧限制/地区限制，3=免费或不可共享，8=被拥有者排除，其余非 0 一律视为不可见。
EXCLUDE_REASON_NONE = 0


def _to_int(value: Any) -> Optional[int]:
    """把接口返回值安全转为 int，失败返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class FamilyGroupInfo:
    """账号所属家庭组。"""

    family_groupid: str
    role: int = 0


@dataclass(frozen=True)
class FamilySharedApp:
    """家庭共享库中的一项。"""

    appid: int
    name: Optional[str]
    owner_steamids: Tuple[str, ...]
    exclude_reason: int = 0
    app_type: int = 0

    @property
    def shareable(self) -> bool:
        """当前账号是否真的可以通过家庭共享游玩该游戏。"""
        return self.exclude_reason == EXCLUDE_REASON_NONE


def extract_store_access_token(cookies: Optional[Mapping[str, str]]) -> Optional[str]:
    """从商店登录 Cookie 中取出可当 ``access_token`` 用的 JWT。

    ``steamLoginSecure`` 的值为 ``<steamid64>||<JWT>``，在 Cookie 中通常被百分号编码
    （``%7C%7C``）。实测该 JWT 可直接调用 ``IFamilyGroupsService`` 与 ``IStoreBrowseService``。

    Args:
        cookies: 账号已保存的 Cookie 字典

    Returns:
        JWT 字符串；Cookie 缺失、格式不符或不是三段式 JWT 时返回 None。
    """
    if not cookies:
        return None
    raw = cookies.get("steamLoginSecure")
    if not raw:
        return None
    value = unquote(str(raw)).strip()
    token = value.split("||", 1)[1].strip() if "||" in value else value
    if token.count(".") != 2 or any(not part for part in token.split(".")):
        return None
    return token


class FamilyGroupsApi:
    """``IFamilyGroupsService`` 的只读封装。"""

    def __init__(self, http: HttpJsonClient) -> None:
        """初始化。

        Args:
            http: 带限速与重试的 JSON HTTP 客户端（公开客户端即可，鉴权走参数里的 token）
        """
        self.http = http

    def get_family_group(self, access_token: str, steamid: str) -> Optional[FamilyGroupInfo]:
        """查询账号所属家庭组。

        Args:
            access_token: 商店登录 JWT
            steamid: 账号 SteamID64

        Returns:
            FamilyGroupInfo；账号未加入任何家庭组时返回 None。

        Raises:
            SteamAuthError: 令牌失效（401/403）。
            SteamError: 网络/接口错误。
            SteamParseError: 响应结构异常。
        """
        data = self.http.get_json(
            f"{API_BASE}/IFamilyGroupsService/GetFamilyGroupForUser/v1/",
            params={"access_token": access_token, "steamid": str(steamid)},
        )
        response = data.get("response") if isinstance(data, dict) else None
        if not isinstance(response, dict):
            raise SteamParseError("GetFamilyGroupForUser 响应结构异常")
        groupid = str(response.get("family_groupid") or "").strip()
        if not groupid or response.get("is_not_member_of_any_group"):
            return None
        return FamilyGroupInfo(family_groupid=groupid, role=_to_int(response.get("role")) or 0)

    def get_shared_library_apps(
        self, access_token: str, family_groupid: str, *, language: str = "english"
    ) -> List[FamilySharedApp]:
        """查询家庭组共享库中的全部 App（含当前账号自己拥有与被排除的，由调用方过滤）。

        Args:
            access_token: 商店登录 JWT
            family_groupid: 家庭组 ID（来自 :meth:`get_family_group`）
            language: 游戏名称语言（``english`` / ``schinese`` 等）

        Returns:
            FamilySharedApp 列表。

        Raises:
            SteamAuthError: 令牌失效（401/403）。
            SteamError: 网络/接口错误。
            SteamParseError: 响应结构异常。
        """
        data = self.http.get_json(
            f"{API_BASE}/IFamilyGroupsService/GetSharedLibraryApps/v1/",
            params={
                "access_token": access_token,
                "family_groupid": str(family_groupid),
                "include_own": "true",
                "include_excluded": "true",
                "include_free": "true",
                "language": language,
            },
        )
        response = data.get("response") if isinstance(data, dict) else None
        apps = response.get("apps") if isinstance(response, dict) else None
        if not isinstance(apps, list):
            raise SteamParseError("GetSharedLibraryApps 响应缺少 apps 列表")
        result: List[FamilySharedApp] = []
        seen: set = set()
        for item in apps:
            if not isinstance(item, dict):
                continue
            appid = _to_int(item.get("appid"))
            if appid is None or appid in seen:
                continue
            seen.add(appid)
            owners_raw = item.get("owner_steamids")
            owners: Tuple[str, ...] = ()
            if isinstance(owners_raw, list):
                owners = tuple(str(o) for o in owners_raw if str(o).strip())
            name = item.get("name")
            result.append(
                FamilySharedApp(
                    appid=appid,
                    name=str(name) if name else None,
                    owner_steamids=owners,
                    exclude_reason=_to_int(item.get("exclude_reason")) or 0,
                    app_type=_to_int(item.get("app_type")) or 0,
                )
            )
        return result

    @staticmethod
    def summarize(apps: List[FamilySharedApp]) -> Dict[str, int]:
        """调试/测试辅助：统计共享库中被排除原因的数量分布。"""
        counts: Dict[str, int] = {}
        for app in apps:
            key = str(app.exclude_reason)
            counts[key] = counts.get(key, 0) + 1
        return counts
