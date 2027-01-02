"""Steam Web 接口封装：愿望单、地区报价、已拥有游戏、商店会话写操作。

所有方法只负责协议细节与响应结构校验，不读写数据库；限速与重试由底层
:class:`~steam_manager.steam_api.http.HttpJsonClient` 统一提供。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from steam_manager.steam_api.currencies import currency_for_country
from steam_manager.steam_api.errors import (
    SteamApiKeyMissingError,
    SteamAuthError,
    SteamError,
    SteamParseError,
    SteamPrivateWishlistError,
    SteamSessionExpiredError,
)
from steam_manager.steam_api.http import HttpJsonClient

logger = logging.getLogger(__name__)

BASE_STORE = "https://store.steampowered.com"
BASE_API = "https://api.steampowered.com"

# 愿望单写操作需要模拟从商店页面发起的 XHR，否则可能被 CSRF 校验拒绝
STORE_XHR_HEADERS: Dict[str, str] = {
    "Origin": BASE_STORE,
    "Referer": f"{BASE_STORE}/wishlist/",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/plain, */*",
}


@dataclass(frozen=True)
class WishlistEntry:
    """愿望单中的一项（来自公开接口，私密账号无法获取）。"""

    appid: int
    name: Optional[str] = None
    priority: int = 0
    added_at: Optional[str] = None


@dataclass(frozen=True)
class PriceInfo:
    """某游戏在某地区的报价结果。

    Attributes:
        appid: 游戏 AppID
        available: 该地区是否可售（``False`` 表示锁区/不可用/未售）
        currency: ISO 4217 货币代码（Steam 返回）
        price_minor: 最小货币单位价格（如 USD 1999 = $19.99；JPY 1980 = ¥1980）
        is_free: 是否为免费游戏（免费游戏 available=True 且 price_minor=0）
        name: 游戏名称（appdetails 返回时填充）
    """

    appid: int
    available: bool
    currency: Optional[str] = None
    price_minor: Optional[int] = None
    is_free: bool = False
    name: Optional[str] = None


@dataclass(frozen=True)
class AppMeta:
    """单个 AppID 的商店元数据（类型、所属基础游戏、DLC 列表）。"""

    appid: int
    app_type: str = ""
    fullgame_appid: Optional[int] = None
    dlc_appids: Tuple[int, ...] = ()


def _to_int(value: Any) -> Optional[int]:
    """尽力把接口返回值转换为 int，失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class StoreApi:
    """Steam 商店/社区公开接口（只读 + 愿望单写操作由子类扩展）。"""

    def __init__(
        self,
        http: HttpJsonClient,
        *,
        language: str = "schinese",
        max_wishlist_pages: int = 20,
        price_batch_size: int = 40,
    ) -> None:
        """初始化。

        Args:
            http: 已配置限速重试的 HTTP 客户端（公开请求不需要 Cookie）
            language: 商店返回语言（如 ``schinese`` / ``english``）
            max_wishlist_pages: 愿望单分页上限，防止异常接口导致无限循环
            price_batch_size: 批量报价接口每批 AppID 数量（建议 20–50）
        """
        self.http = http
        self.language = language
        self.max_wishlist_pages = max(1, int(max_wishlist_pages))
        self.price_batch_size = max(1, int(price_batch_size))
        # wishlistdata 不可用时（例如接口改成返回 HTML 登录页）在本次运行内记住，
        # 后续账号直接走 IWishlistService，避免每个账号都白白重试一轮
        self._wishlistdata_unavailable = False

    # ------------------------------------------------------------ 愿望单读取
    def get_wishlist(self, steam_id64: str) -> List[WishlistEntry]:
        """获取公开愿望单。

        优先使用 ``wishlist/profiles/<id>/wishlistdata``（一次返回名称且能明确识别
        私密愿望单：返回 ``null`` 或 ``{"success": 2}``）；接口结构变化时回退到
        ``IWishlistService/GetWishlist/v1``。

        Args:
            steam_id64: 目标账号 SteamID64

        Returns:
            愿望单条目列表（可能为空列表表示公开但为空）。

        Raises:
            SteamPrivateWishlistError: 愿望单私密。
            SteamError: 分页中途失败或超过页数上限（调用方不得把部分结果当作完整结果）。
        """
        if self._wishlistdata_unavailable:
            return self._get_wishlist_v1(steam_id64)
        url = f"{BASE_STORE}/wishlist/profiles/{steam_id64}/wishlistdata/"
        entries: Dict[int, WishlistEntry] = {}
        for page in range(self.max_wishlist_pages):
            try:
                data = self.http.get_json(url, params={"p": page})
            except SteamPrivateWishlistError:
                raise
            except SteamError as exc:
                if page == 0:
                    self._wishlistdata_unavailable = True
                    logger.info(
                        "旧版 wishlistdata 接口不可用（%s），自动改用 IWishlistService（后续账号直接复用回退接口）",
                        str(exc).splitlines()[0][:80],
                    )
                    return self._get_wishlist_v1(steam_id64)
                raise SteamError(f"愿望单第 {page} 页获取失败，放弃本次扫描: {exc}") from exc
            # 私密愿望单：旧接口返回 JSON null；新接口部分情况返回 {"success": 2}
            if data is None or (isinstance(data, dict) and data.get("success") == 2):
                raise SteamPrivateWishlistError(
                    f"账号 {steam_id64} 的愿望单为私密，公开接口无法读取"
                )
            if not isinstance(data, dict):
                if page == 0:
                    self._wishlistdata_unavailable = True
                    logger.warning("wishlistdata 返回结构异常（%s），回退 IWishlistService", type(data))
                    return self._get_wishlist_v1(steam_id64)
                raise SteamParseError(f"愿望单第 {page} 页返回结构异常")
            if not data:
                break  # 空页 = 分页结束
            new_count = 0
            for key, info in data.items():
                if not str(key).isdigit():
                    continue
                appid = int(key)
                if appid in entries:
                    continue
                name = info.get("name") if isinstance(info, dict) else None
                priority = _to_int(info.get("priority")) if isinstance(info, dict) else None
                entries[appid] = WishlistEntry(appid, name, priority or 0, None)
                new_count += 1
            if new_count == 0:
                break  # 接口忽略分页参数、重复返回同一页
            if page == self.max_wishlist_pages - 1:
                # 不能静默截断：截断的成员表会误删用户真实愿望单里的游戏
                raise SteamError(
                    f"愿望单超过 {self.max_wishlist_pages} 页上限，已中止以避免写入不完整数据"
                )
        return list(entries.values())

    def _get_wishlist_v1(self, steam_id64: str) -> List[WishlistEntry]:
        """回退接口：IWishlistService/GetWishlist（只有 AppID，没有名称）。"""
        data = self.http.get_json(
            f"{BASE_API}/IWishlistService/GetWishlist/v1/", params={"steamid": steam_id64}
        )
        response = data.get("response") if isinstance(data, dict) else None
        if not isinstance(response, dict):
            raise SteamParseError("IWishlistService 响应结构异常")
        items = response.get("items") or []
        result: List[WishlistEntry] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            appid = _to_int(item.get("appid"))
            if appid is None:
                continue
            result.append(
                WishlistEntry(
                    appid=appid,
                    name=None,
                    priority=_to_int(item.get("priority")) or 0,
                    added_at=str(item.get("date_added")) if item.get("date_added") else None,
                )
            )
        if not result:
            # IWishlistService 对私密愿望单与“确实为空”都返回空列表，无法区分；
            # 为避免把私密账号的本地成员表清空（进而误删/误加），这里宁可跳过并告警
            raise SteamError(
                "回退接口 IWishlistService 返回空列表：无法区分私密愿望单与空愿望单，已跳过该账号"
            )
        return result

    # ------------------------------------------------------------ 地区报价
    def get_price(self, appid: int, country_code: str) -> PriceInfo:
        """通过 ``appdetails`` 查询某地区价格（单游戏）。

        可用性判定：
        - ``success == False``：该地区锁区/未售 → available=False；
        - 有 ``price_overview``：available=True，取其 currency/final；
        - ``is_free`` 且无 price_overview：免费游戏 → available=True, price_minor=0；
        - 其余无价格：视为不可用（例如仅打包销售、地区限制）。
        """
        cc = country_code.lower()
        data = self.http.get_json(
            f"{BASE_STORE}/api/appdetails",
            params={
                "appids": int(appid),
                "cc": cc,
                "l": self.language,
                "filters": "basic,price_overview",
            },
        )
        payload = data.get(str(appid)) if isinstance(data, dict) else None
        if not isinstance(payload, dict) or not payload.get("success"):
            return PriceInfo(appid=appid, available=False)
        info = payload.get("data")
        if not isinstance(info, dict):
            return PriceInfo(appid=appid, available=False)
        name = info.get("name")
        is_free = bool(info.get("is_free"))
        overview = info.get("price_overview")
        if isinstance(overview, dict):
            final = _to_int(overview.get("final"))
            currency = overview.get("currency")
            if final is None or not currency:
                return PriceInfo(appid=appid, available=False, name=name)
            return PriceInfo(
                appid=appid,
                available=True,
                currency=str(currency).upper(),
                price_minor=final,
                is_free=False,
                name=name,
            )
        if is_free:
            return PriceInfo(appid=appid, available=True, currency=None, price_minor=0, is_free=True, name=name)
        return PriceInfo(appid=appid, available=False, name=name)

    def get_prices_bulk(
        self, appids: Sequence[int], country_code: str, default_currency: Optional[str] = None
    ) -> Dict[int, PriceInfo]:
        """批量获取某地区的报价（IStoreBrowseService/GetItems）。

        比逐个调用 appdetails 快一个数量级（每批最多约 50 个）。批量接口无法确定
        “免费 / 不可用”或请求失败时，对受影响 AppID 自动回退到 :meth:`get_price`。

        注意：2026 年实测 ``best_purchase_option`` 已不再返回 ``currency_code``，
        只有 ``formatted_final_price`` 之类的展示字段。此时按以下顺序确定结算货币：
        ``default_currency``（调用方传入该账号的钱包货币）→ 按地区推断
        （:func:`currency_for_country`，含土耳其/阿根廷/孟加拉等 USD 结算地区）→
        仍无法判断才逐个回退 appdetails。

        Args:
            appids: AppID 列表
            country_code: 地区代码（ISO alpha-2，大小写均可）
            default_currency: 响应缺少 currency_code 时使用的货币代码（通常是账号钱包货币）

        Returns:
            ``{appid: PriceInfo}``，保证每个入参 AppID 都有结果（除非回退请求抛错）。
        """
        unique = list(dict.fromkeys(int(a) for a in appids))
        if not unique:
            return {}
        cc = country_code.upper()
        hint = (default_currency or "").strip().upper() or None
        result: Dict[int, PriceInfo] = {}
        batch_size = self.price_batch_size
        for start in range(0, len(unique), batch_size):
            chunk = unique[start : start + batch_size]
            result.update(self._bulk_chunk(chunk, cc, default_currency=hint))
        return result

    def _bulk_chunk(
        self, chunk: List[int], country_code: str, *, default_currency: Optional[str] = None
    ) -> Dict[int, PriceInfo]:
        """处理单批批量报价，必要时回退到 appdetails。"""
        payload = {
            "ids": [{"appid": appid} for appid in chunk],
            "context": {
                "language": self.language,
                "country_code": country_code,
                "steam_realm": 1,
            },
            "data_request": {
                "include_basic_info": True,
                "include_assets": False,
                "include_reviews": False,
                "include_links": False,
            },
        }
        try:
            data = self.http.get_json(
                f"{BASE_API}/IStoreBrowseService/GetItems/v1/",
                params={"input_json": json.dumps(payload, separators=(",", ":"))},
            )
            items = data.get("response", {}).get("store_items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise SteamParseError("批量报价响应缺少 store_items")
        except SteamError as exc:
            logger.warning("批量报价接口不可用（%s），本批 %d 个游戏回退 appdetails", exc, len(chunk))
            return {appid: self.get_price(appid, country_code) for appid in chunk}

        fallback_currency = default_currency or currency_for_country(country_code)
        result: Dict[int, PriceInfo] = {}
        need_fallback: List[int] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            appid = _to_int(item.get("appid"))
            if appid is None:
                appid = _to_int(item.get("id"))
            if appid is None or appid not in chunk:
                continue
            name = item.get("name")
            # 锁区/不可售：接口在不同地区用 unvailable_in_country /
            # unvailable_for_country_restriction 等不同键名（含官方拼写错误），统一识别
            restricted = any(
                str(key).lower().startswith(("unvailable", "unavailable")) and bool(value)
                for key, value in item.items()
            )
            if restricted:
                result[appid] = PriceInfo(appid=appid, available=False, name=name)
                continue
            option = item.get("best_purchase_option")
            if isinstance(option, dict):
                final = _to_int(option.get("final_price_in_cents"))
                currency = str(option.get("currency_code") or "").strip().upper() or fallback_currency
                if final is not None and currency:
                    result[appid] = PriceInfo(
                        appid=appid,
                        available=True,
                        currency=currency,
                        price_minor=final,
                        name=name,
                    )
                    continue
            # 没有可购买选项：success != 1 或 visible=False 视为地区不可用；
            # 其余（可能是免费、仅 DLC/打包）逐个回退 appdetails 确认
            success = _to_int(item.get("success"))
            if (success is not None and success != 1) or item.get("visible") is False:
                result[appid] = PriceInfo(appid=appid, available=False, name=name)
                continue
            need_fallback.append(appid)
        for appid in chunk:
            if appid not in result and appid not in need_fallback:
                need_fallback.append(appid)
        for appid in need_fallback:
            result[appid] = self.get_price(appid, country_code)
        return result

    # ------------------------------------------------------------ 游戏名称本地化
    def get_items_meta(
        self,
        appids: Sequence[int],
        *,
        batch_size: int = 120,
    ) -> Dict[int, AppMeta]:
        """批量获取 AppID 的类型与父游戏关系（DLC / 原声带等）。

        使用 ``IStoreBrowseService/GetItems``：返回项中的 ``related_items.parent_appid``
        指向基础游戏，用于“已拥有基础游戏但未实际拥有 DLC 时保留愿望单”。

        Args:
            appids: AppID 列表
            batch_size: 单批数量（建议 ≤ 120）

        Returns:
            ``{appid: AppMeta}``；未取到的 AppID 不会出现在结果中。
        """
        unique = list(dict.fromkeys(int(a) for a in appids))
        if not unique:
            return {}
        result: Dict[int, AppMeta] = {}
        size = max(1, int(batch_size))
        for start in range(0, len(unique), size):
            chunk = unique[start : start + size]
            payload = {
                "ids": [{"appid": appid} for appid in chunk],
                "context": {"language": "english", "country_code": "US", "steam_realm": 1},
                "data_request": {
                    "include_basic_info": False,
                    "include_assets": False,
                    "include_reviews": False,
                    "include_links": False,
                },
            }
            try:
                data = self.http.get_json(
                    f"{BASE_API}/IStoreBrowseService/GetItems/v1/",
                    params={"input_json": json.dumps(payload, separators=(",", ":"))},
                )
            except SteamError as exc:
                logger.warning("批量获取应用元数据失败（本批 %d 个跳过）：%s", len(chunk), exc)
                continue
            items = data.get("response", {}).get("store_items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                appid = _to_int(item.get("appid") or item.get("id"))
                if appid is None:
                    continue
                related = item.get("related_items") if isinstance(item.get("related_items"), dict) else {}
                parent = _to_int(related.get("parent_appid"))
                raw_type = item.get("type")
                if parent is not None and parent != appid:
                    app_type = "dlc"
                elif raw_type in (0, "0", None):
                    app_type = "game"
                else:
                    app_type = str(raw_type)
                result[appid] = AppMeta(
                    appid=appid,
                    app_type=app_type,
                    fullgame_appid=parent if parent != appid else None,
                    dlc_appids=(),
                )
        return result

    def get_app_meta(self, appid: int) -> AppMeta:
        """查询某 AppID 的类型、DLC 列表与所属基础游戏。

        依次尝试 CN/schinese 与 US/english（地区受限游戏在 CN 下会返回
        ``success: false``；US 下仍可拿到 ``type`` / ``dlc`` / ``fullgame``）。
        """
        for cc, lang in (("cn", "schinese"), ("us", "english")):
            try:
                data = self.http.get_json(
                    f"{BASE_STORE}/api/appdetails",
                    params={
                        "appids": int(appid),
                        "cc": cc,
                        "l": lang,
                        "filters": "basic",
                    },
                )
            except SteamError:
                continue
            payload = data.get(str(appid)) if isinstance(data, dict) else None
            info = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(info, dict):
                continue
            raw_dlc = info.get("dlc")
            dlcs = tuple(_to_int(x) for x in raw_dlc if _to_int(x) is not None) if isinstance(raw_dlc, list) else ()
            fullgame = _to_int(info.get("fullgame", {}).get("appid")) if isinstance(info.get("fullgame"), dict) else None
            return AppMeta(
                appid=int(appid),
                app_type=str(info.get("type") or ""),
                fullgame_appid=fullgame,
                dlc_appids=dlcs,
            )
        return AppMeta(appid=int(appid))

    def get_localized_names(
        self,
        appids: Sequence[int],
        *,
        language: Optional[str] = None,
        country_code: Optional[str] = None,
        batch_size: int = 120,
    ) -> Dict[int, str]:
        """批量获取商店展示名称（默认按 ``self.language``，即简体中文）。

        ``IPlayerService/GetOwnedGames`` 只返回英文名，中文搜索/展示依赖商店接口的
        本地化名称。使用 ``IStoreBrowseService/GetItems`` 且只请求 ``include_basic_info``，
        实测单批 120 个 AppID 可正常返回；单批失败只记录日志并跳过，不影响其余批次。

        Args:
            appids: AppID 列表
            language: 语言代码（默认使用实例配置的 ``language``）
            country_code: 地区代码（默认沿用配置的地区无关值 ``CN``）
            batch_size: 单批数量（上限约 120）

        Returns:
            ``{appid: 本地化名称}``，仅包含成功取到名称的 AppID。
        """
        unique = list(dict.fromkeys(int(a) for a in appids))
        if not unique:
            return {}
        language = language or self.language
        result: Dict[int, str] = {}
        size = max(1, int(batch_size))
        for start in range(0, len(unique), size):
            chunk = unique[start : start + size]
            payload = {
                "ids": [{"appid": appid} for appid in chunk],
                "context": {
                    "language": language,
                    "country_code": (country_code or "CN").upper(),
                    "steam_realm": 1,
                },
                "data_request": {
                    "include_basic_info": True,
                    "include_assets": False,
                    "include_reviews": False,
                    "include_links": False,
                },
            }
            try:
                data = self.http.get_json(
                    f"{BASE_API}/IStoreBrowseService/GetItems/v1/",
                    params={"input_json": json.dumps(payload, separators=(",", ":"))},
                )
            except SteamError as exc:
                logger.warning("批量获取游戏本地化名称失败（本批 %d 个跳过）：%s", len(chunk), exc)
                continue
            items = data.get("response", {}).get("store_items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                continue
            chunk_set = set(chunk)
            for item in items:
                if not isinstance(item, dict):
                    continue
                appid = _to_int(item.get("appid"))
                if appid is None:
                    appid = _to_int(item.get("id"))
                name = item.get("name")
                if appid in chunk_set and isinstance(name, str) and name.strip():
                    result[appid] = name.strip()
        return result

    # ------------------------------------------------------------ 游戏库
    def get_owned_games(self, api_key: str, steam_id64: str) -> List[Tuple[int, str]]:
        """获取账号直接拥有的游戏（需要 Web API Key）。

        Args:
            api_key: Steam Web API Key
            steam_id64: 目标账号 SteamID64

        Returns:
            ``[(appid, name), ...]``，按 AppID 排序。

        Raises:
            SteamApiKeyMissingError: 未提供 API Key。
            SteamAuthError: Key 无效、资料私密（接口未返回游戏列表）。
        """
        if not api_key:
            raise SteamApiKeyMissingError("未配置 Steam Web API Key，无法扫描游戏库")
        data = self.http.get_json(
            f"{BASE_API}/IPlayerService/GetOwnedGames/v1/",
            params={
                "key": api_key,
                "steamid": steam_id64,
                "include_appinfo": 1,
                "include_played_free_games": 1,
                "format": "json",
            },
        )
        response = data.get("response") if isinstance(data, dict) else None
        if not isinstance(response, dict):
            raise SteamParseError("GetOwnedGames 响应结构异常")
        if "games" not in response and "game_count" not in response:
            # 资料私密或 Key 无权限时 Steam 返回空 response 对象
            raise SteamAuthError("无法读取游戏库：资料可能为私密，或 API Key 无效")
        games: List[Tuple[int, str]] = []
        for game in response.get("games") or []:
            if not isinstance(game, dict):
                continue
            appid = _to_int(game.get("appid"))
            if appid is None:
                continue
            name = str(game.get("name") or f"App {appid}")
            games.append((appid, name))
        games.sort(key=lambda pair: pair[0])
        return games


class StoreSessionApi:
    """带登录 Cookie 的商店写操作（愿望单增删）。

    需要 ``sessionid``（表单 CSRF 参数）与 ``steamLoginSecure`` Cookie；
    如果配置了 ``access_token``（商店 JWT），一并作为表单字段提交。
    """

    def __init__(self, http: HttpJsonClient, session_id: str, access_token: Optional[str] = None) -> None:
        """初始化。

        Args:
            http: 携带该账号 Cookie 的 HTTP 客户端
            session_id: Cookie 中的 sessionid
            access_token: 可选商店 access_token
        """
        self.http = http
        self.session_id = session_id
        self.access_token = access_token

    def add_to_wishlist(self, appid: int) -> None:
        """将游戏加入愿望单。

        Raises:
            SteamAuthError: 会话失效。
            SteamError: 接口返回失败。
        """
        data = self.http.post_form(
            f"{BASE_STORE}/api/addtowishlist",
            data=self._form(appid),
            headers=STORE_XHR_HEADERS,
        )
        self._check_result(data, "addtowishlist", appid)

    def remove_from_wishlist(self, appid: int) -> None:
        """将游戏从愿望单移除。

        Raises:
            SteamAuthError: 会话失效。
            SteamError: 接口返回失败。
        """
        data = self.http.post_form(
            f"{BASE_STORE}/api/removefromwishlist",
            data=self._form(appid),
            headers=STORE_XHR_HEADERS,
        )
        self._check_result(data, "removefromwishlist", appid)

    def is_operable(self) -> Tuple[bool, str]:
        """轻量校验当前商店会话是否仍可执行愿望单写操作。

        访问需要登录的 ``/account/`` 页（不跟随跳转、不限速、不重试）：
        200 表示登录态可用；302 跳登录页 / 401 / 403 表示 Cookie 已过期；
        网络异常或 5xx 只提示但不拦截（由实际写操作兜底，避免误伤可用账号）。

        Returns:
            ``(是否可操作, 说明)``。
        """
        try:
            status = self.http.fetch_status(f"{BASE_STORE}/account/")
        except Exception as exc:  # noqa: BLE001 - 预检网络异常不拦截，交给实际操作兜底
            return True, f"预检网络异常（{exc}），放行执行；若失败请检查网络后重试"
        if status == 200:
            return True, "商店 Cookie 可用"
        if status in (301, 302, 303, 307, 308):
            return False, "商店 Cookie 已过期（Steam 要求重新登录）"
        if status in (401, 403):
            return False, f"Steam 拒绝访问（HTTP {status}），Cookie 可能已过期"
        return True, f"预检 HTTP {status}（Steam 临时限流），放行执行；若失败请稍后重试"

    def _form(self, appid: int) -> Dict[str, str]:
        """构造写操作表单。"""
        form = {"sessionid": self.session_id, "appid": str(int(appid))}
        if self.access_token:
            form["access_token"] = self.access_token
        return form

    @staticmethod
    def _check_result(data: Any, action: str, appid: int) -> None:
        """校验商店写操作返回。

        Steam 成功时返回 ``{"success": 1}``（旧版为 ``true``）；失败时可能带
        ``success: 0/2/...`` 或错误信息。未登录/会话失效统一归类为 SteamAuthError，
        其余归为 SteamError，便于执行器区分“应重新导出 Cookie”与“稍后重试”。
        """
        if isinstance(data, bool):
            if data:
                return
        elif isinstance(data, dict):
            success = data.get("success")
            if success in (1, True, "1"):
                return
            message = str(data.get("message") or data.get("error") or "").lower()
            # Steam 商店在 sessionid / steamLoginSecure 失效时返回
            # {"success": false, "wishlistCount": 0}；wishlistCount 是用户当前愿望单总数，
            # 0 表示服务端未识别到有效的用户愿望单上下文（并非“该游戏不在愿望单”）。
            if action in ("addtowishlist", "removefromwishlist") and str(data.get("wishlistCount")) == "0":
                raise SteamSessionExpiredError(
                    f"{action}({appid}) 失败：商店 Cookie / sessionid 已失效（wishlistCount=0），"
                    "请重新登录该账号刷新商店 Cookie"
                )
            if "not logged" in message or "login" in message or success in (2, 15):
                raise SteamAuthError(f"{action}({appid}) 会话失效: {data}")
            raise SteamError(f"{action}({appid}) 失败: {json.dumps(data, ensure_ascii=False)[:200]}")
        raise SteamError(f"{action}({appid}) 返回结构异常: {str(data)[:120]}")
