"""SteamPY（steampy.com）价格接口客户端与 Steam subid 解析。

接口来自 PYTools 浏览器扩展（公共前端调用）：

- 价格：``GET https://steampy.com/xboot/common/plugIn/getGame?subId=<sub>&appId=<appid>&type=subid``
  成功：``{"success": true, "result": {"keyPrice": CDK最低价, "marketPrice": 市场价, "daiPrice": 代购价, "id": "..."}}``
  未录入：``{"success": false, "message": "暂时没有录入该游戏", "code": 203, "result": null}``（价格单位：人民币元）
- 详情页：``https://steampy.com/cdkDetail?name=cn&gameId=<id>``（CDK）、``/hotGameDetail?gameId=<id>``（代购）

Steam 的购买选项 subid 由商店 ``appdetails?filters=packages`` 获取（每款游戏一次轻量请求，
可与 SteamPY 价格一起缓存，不需要每次重复解析）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

STEAMPY_BASE = "https://steampy.com"
GAME_INFO_PATH = "/xboot/common/plugIn/getGame"
CDK_DETAIL_URL = STEAMPY_BASE + "/cdkDetail?name=cn&gameId={game_id}"
HOT_GAME_DETAIL_URL = STEAMPY_BASE + "/hotGameDetail?gameId={game_id}"
STEAM_APP_DETAILS_URL = "https://store.steampowered.com/api/appdetails"

DEFAULT_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://store.steampowered.com/",
    "Accept": "application/json, text/plain, */*",
}


class SteamPyError(RuntimeError):
    """SteamPY 接口请求或解析失败。"""


@dataclass(frozen=True)
class SteamPyPrice:
    """单个 AppID 的 SteamPY 价格查询结果。"""

    appid: int
    sub_id: Optional[str]
    key_price: Optional[float] = None  # CDK 最低价（人民币元）
    market_price: Optional[float] = None  # 市场价（人民币元）
    dai_price: Optional[float] = None  # 代购价（人民币元）
    game_id: Optional[str] = None  # SteamPY 内部游戏 ID（用于详情页链接）
    found: bool = False
    message: str = ""


def _to_float(value: Any) -> Optional[float]:
    """把接口返回的价格值转成 float；缺失/非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return round(number, 2)


def parse_game_response(appid: int, sub_id: Optional[str], payload: Any) -> SteamPyPrice:
    """解析 SteamPY ``getGame`` 响应。

    Args:
        appid: 游戏 AppID
        sub_id: 查询使用的 Steam 购买选项 ID
        payload: 接口返回的 JSON 对象

    Returns:
        SteamPyPrice；``found=False`` 表示未录入或无有效价格。

    Raises:
        SteamPyError: 响应结构异常（非对象）或缺少结果字段。
    """
    if not isinstance(payload, dict):
        raise SteamPyError("SteamPY 响应格式异常")
    result = payload.get("result")
    message = str(payload.get("message") or "").strip()
    if not payload.get("success") or not isinstance(result, dict):
        return SteamPyPrice(
            appid=int(appid),
            sub_id=sub_id,
            found=False,
            message=message or "SteamPY 暂未录入该游戏",
        )
    key_price = _to_float(result.get("keyPrice"))
    market_price = _to_float(result.get("marketPrice"))
    dai_price = _to_float(result.get("daiPrice"))
    game_id = str(result.get("id") or "").strip() or None
    if key_price is None and market_price is None and dai_price is None:
        return SteamPyPrice(
            appid=int(appid),
            sub_id=sub_id,
            game_id=game_id,
            found=False,
            message="SteamPY 未返回有效价格",
        )
    return SteamPyPrice(
        appid=int(appid),
        sub_id=sub_id,
        key_price=key_price,
        market_price=market_price,
        dai_price=dai_price,
        game_id=game_id,
        found=True,
    )


class SteamPyClient:
    """SteamPY 价格查询客户端（可注入 httpx.Client 便于测试）。"""

    def __init__(
        self,
        *,
        client: Optional[httpx.Client] = None,
        timeout: float = 15.0,
        proxy: Optional[str] = None,
        base_url: str = STEAMPY_BASE,
    ) -> None:
        """初始化。

        Args:
            client: 已有 httpx.Client（测试注入 MockTransport）；传入后由调用方负责关闭
            timeout: 单次请求超时秒数
            proxy: 显式 HTTP(S) 代理；为 None 时沿用环境变量/直连
            base_url: SteamPY 站点根地址（测试可替换）
        """
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            proxy=proxy or None,
            follow_redirects=True,
            headers=DEFAULT_HEADERS,
            trust_env=proxy is None,
        )
        self._base_url = base_url.rstrip("/")

    def get_game_price(self, appid: int, sub_id: str, kind: str = "subid") -> SteamPyPrice:
        """查询单个购买选项的 SteamPY 价格。

        Args:
            appid: 游戏 AppID
            sub_id: Steam 购买选项（subid / bundleid）
            kind: ``subid`` 或 ``bundleid``

        Returns:
            SteamPyPrice（未录入时 ``found=False``，不抛异常）。

        Raises:
            SteamPyError: 网络异常、HTTP 非 200 或响应无法解析。
        """
        url = f"{self._base_url}{GAME_INFO_PATH}"
        params = {"subId": str(sub_id), "appId": str(int(appid)), "type": kind or "subid"}
        try:
            response = self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise SteamPyError(f"请求 SteamPY 失败：{exc}") from exc
        if response.status_code != 200:
            raise SteamPyError(f"SteamPY 返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            snippet = response.text[:80].replace("\n", " ")
            raise SteamPyError(f"SteamPY 响应不是合法 JSON：{snippet!r}") from exc
        return parse_game_response(int(appid), str(sub_id), payload)

    def close(self) -> None:
        """关闭自建的 HTTP 客户端。"""
        if self._owns_client:
            self._client.close()


def fetch_sub_id(client: httpx.Client, appid: int) -> Optional[str]:
    """获取游戏的主购买选项 subid（``appdetails?filters=packages``）。

    Args:
        client: 用于访问 Steam 商店接口的 httpx.Client
        appid: 游戏 AppID

    Returns:
        主 subid 字符串；无可用购买选项（锁区/免费/未发售/DLC）返回 None。

    Raises:
        httpx.HTTPError: 网络请求失败。
        SteamPyError: 响应不是合法 JSON。
    """
    response = client.get(
        STEAM_APP_DETAILS_URL,
        params={
            "appids": int(appid),
            "filters": "packages",
            "cc": "cn",
            "l": "schinese",
        },
    )
    if response.status_code != 200:
        raise SteamPyError(f"Steam appdetails 返回 HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SteamPyError("Steam appdetails 响应不是合法 JSON") from exc
    entry = payload.get(str(int(appid))) if isinstance(payload, dict) else None
    data = entry.get("data") if isinstance(entry, dict) else None
    if not isinstance(data, dict):
        return None
    packages = data.get("packages") or []
    if packages:
        return str(packages[0])
    for group in data.get("package_groups") or []:
        if not isinstance(group, dict):
            continue
        for sub in group.get("subs") or []:
            if isinstance(sub, dict) and sub.get("packageid"):
                return str(sub["packageid"])
    return None
