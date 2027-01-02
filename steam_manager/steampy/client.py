"""SteamPY（steampy.com）价格客户端与 Steam 购买选项解析。

协议来自 PYTools 浏览器扩展（``store/sub.js`` + ``py/common.js``）：

1. 在 Steam 商店页 ``.game_area_purchase_game`` 中遍历**每一个**购买选项，
   读取表单最后一个 ``input[name=subid|bundleid]`` 的值；
2. 对每个选项请求
   ``GET https://steampy.com/xboot/common/plugIn/getGame?subId=<id>&appId=<appid>&type=<kind>``；
3. 响应 ``result`` 中 ``keyPrice`` 为 CDK 最低价、``marketPrice`` 为余额购价、
   ``daiPrice`` 为代购价（单位均为人民币元），``id`` 为 SteamPY 内部游戏 ID。

重要语义（实测确认）：
- ``keyPrice = 0.10`` 是 SteamPY 的**无 CDK 报价占位值**（如《黑神话：悟空》《幻兽帕鲁》，
  实际并无 0.1 元的 CDK）；``keyPrice = null`` 同样表示无 CDK。二者都必须按「无 CDK 价」处理，
  绝不能当作真实低价触发“低价 Key”提示。
- 同一游戏的不同 subid / bundleid 可能只有其中一个有 CDK 报价（实测《Marvel's Spider-Man 2》
  主 subid 为 0.10 占位，bundleid 45901 为真实 CDK ¥26.00），因此必须遍历多个购买选项，
  取**最低的有效 CDK 价**，而不是只查 ``appdetails.packages[0]``。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger(__name__)

STEAMPY_BASE = "https://steampy.com"
GAME_INFO_PATH = "/xboot/common/plugIn/getGame"
LIST_SALE_PATH = "/xboot/steamKeySale/listSale"
CDK_DETAIL_URL = STEAMPY_BASE + "/cdkDetail?name=cn&gameId={game_id}"
HOT_GAME_DETAIL_URL = STEAMPY_BASE + "/hotGameDetail?gameId={game_id}"
STEAM_STORE_APP_URL = "https://store.steampowered.com/app/{appid}/"
STEAM_APP_DETAILS_URL = "https://store.steampowered.com/api/appdetails"

# SteamPY 用 0.10 表示“该选项暂无 CDK 报价”，低于/等于此值一律视为无 CDK
NO_CDK_PRICE = 0.10
# 登录令牌失效时给用户的可操作提示（与“令牌有效但暂无在售”区分开）
AUTH_EXPIRED_MESSAGE = "SteamPY 登录已失效，请先在浏览器重新登录 steampy.com 后点「重新检测本地登录态」"
# 单个 AppID 最多尝试的购买选项数（主 subid 优先，再依次 bundleid）
MAX_OPTIONS = 8

DEFAULT_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://store.steampowered.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 成人内容年龄确认 Cookie，避免部分游戏商店页被年龄门拦截
MATURE_COOKIES: Dict[str, str] = {
    "birthtime": "568022401",
    "wants_mature_content": "1",
    "lastagecheckage": "1-January-1988",
}

_OPTION_RE = re.compile(
    r'<input[^>]*name=["\'](subid|bundleid)["\'][^>]*value=["\'](\d+)["\']'
    r'|<input[^>]*value=["\'](\d+)["\'][^>]*name=["\'](subid|bundleid)["\']',
    re.IGNORECASE,
)


class SteamPyError(RuntimeError):
    """SteamPY 接口请求或解析失败。"""


class SteamPyAuthError(SteamPyError):
    """SteamPY 登录令牌缺失或已失效（需要用户在浏览器重新登录 steampy.com）。"""


@dataclass(frozen=True)
class PurchaseOption:
    """Steam 商店的一个购买选项（subid 或 bundleid）。"""

    kind: str  # "subid" 或 "bundleid"
    id: str

    def as_dict(self) -> Dict[str, str]:
        """序列化到数据库 options_json。"""
        return {"kind": self.kind, "id": str(self.id)}

    @classmethod
    def from_dict(cls, data: Any) -> "PurchaseOption":
        """从数据库 options_json 还原；非法项抛出 ValueError。"""
        if not isinstance(data, dict):
            raise ValueError("购买选项格式错误")
        kind = str(data.get("kind") or "").lower()
        if kind not in ("subid", "bundleid"):
            raise ValueError("购买选项类型错误")
        oid = str(data.get("id") or "").strip()
        if not oid.isdigit():
            raise ValueError("购买选项 ID 错误")
        return cls(kind=kind, id=oid)


@dataclass(frozen=True)
class SteamPyQuote:
    """SteamPY 一个在售 CDK 报价（卖家 / 单价 / 折扣 / 库存）。"""

    seller: str
    price: float  # CDK 单价（人民币元）
    discount: Optional[float] = None  # 折扣（如 0.85 表示 85 折）
    stock: Optional[int] = None
    sale_id: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        """序列化到数据库 quotes_json。"""
        return {
            "seller": self.seller,
            "price": self.price,
            "discount": self.discount,
            "stock": self.stock,
            "sale_id": self.sale_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["SteamPyQuote"]:
        """从数据库 JSON 还原；非法项返回 None。"""
        if not isinstance(data, dict):
            return None
        price = _to_float(data.get("price"))
        if price is None:
            return None
        discount = _to_float(data.get("discount"))
        stock = data.get("stock")
        try:
            stock = int(stock) if stock is not None else None
        except (TypeError, ValueError):
            stock = None
        return cls(
            seller=str(data.get("seller") or "卖家"),
            price=price,
            discount=discount,
            stock=stock,
            sale_id=str(data.get("sale_id") or "") or None,
        )


def quotes_to_json(quotes: Sequence[SteamPyQuote]) -> str:
    """把在售报价列表序列化为 JSON 字符串。"""
    import json

    return json.dumps([q.as_dict() for q in quotes], ensure_ascii=False, separators=(",", ":"))


def quotes_from_json(text: Optional[str]) -> Tuple[SteamPyQuote, ...]:
    """从数据库 JSON 字段还原在售报价列表。"""
    import json

    if not text:
        return ()
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        return ()
    if not isinstance(raw, list):
        return ()
    out = [q for q in (SteamPyQuote.from_dict(item) for item in raw) if q is not None]
    return tuple(out)


@dataclass(frozen=True)
class SteamPyPrice:
    """单个 AppID（可能为多个购买选项汇总）后的 SteamPY 价格查询结果。"""

    appid: int
    sub_id: Optional[str]
    key_price: Optional[float] = None  # 有效 CDK 最低价（人民币元）；无 CDK 时为 None
    market_price: Optional[float] = None  # 余额购价（人民币元）
    dai_price: Optional[float] = None  # 代购价（人民币元）
    game_id: Optional[str] = None  # SteamPY 内部游戏 ID（用于详情页链接）
    found: bool = False
    message: str = ""
    price_kind: str = "subid"
    options_checked: int = 0
    options_total: int = 0
    error: bool = False  # True 表示所有选项均因网络/响应异常而失败（应重试，不应当作“未录入”缓存）
    quotes: Tuple["SteamPyQuote", ...] = ()  # 当前在售 CDK 报价（价格升序，最多前 5）
    quotes_message: str = ""  # 报价列表获取失败原因（空表示成功）
    auth_expired: bool = False  # True 表示 SteamPY 判定登录令牌已失效（应清空本地令牌缓存）

    @property
    def has_cdk(self) -> bool:
        """是否存在真实 CDK 报价。"""
        return self.key_price is not None and self.key_price > NO_CDK_PRICE


def options_to_json(options: Sequence[PurchaseOption]) -> str:
    """把购买选项列表序列化为 JSON 字符串。"""
    import json

    return json.dumps([o.as_dict() for o in options[:MAX_OPTIONS]], ensure_ascii=False, separators=(",", ":"))


def options_from_json(text: Optional[str]) -> List[PurchaseOption]:
    """从数据库 JSON 字段还原购买选项；失败返回空列表。"""
    import json

    if not text:
        return []
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    out: List[PurchaseOption] = []
    for item in raw:
        try:
            out.append(PurchaseOption.from_dict(item))
        except ValueError:
            continue
    return out[:MAX_OPTIONS]


def _to_float(value: Any) -> Optional[float]:
    """把接口返回的价格值转成 float；缺失/非法/非正数返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:  # NaN 或非正数
        return None
    return round(number, 2)


def parse_game_response(
    appid: int,
    sub_id: Optional[str],
    payload: Any,
    *,
    kind: str = "subid",
) -> SteamPyPrice:
    """解析 SteamPY ``getGame`` 响应。

    Args:
        appid: 游戏 AppID
        sub_id: 查询使用的 Steam 购买选项 ID
        payload: 接口返回的 JSON 对象
        kind: 购买选项类型（``subid`` / ``bundleid``）

    Returns:
        SteamPyPrice；``found=False`` 表示未录入或无有效价格，``key_price=None`` 表示无真实 CDK。

    Raises:
        SteamPyError: 响应结构异常（非对象）。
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
            price_kind=kind,
            options_checked=1,
            options_total=1,
        )
    raw_key = _to_float(result.get("keyPrice"))
    # 0.10 是 SteamPY 的“无 CDK”占位值，不是真实价格
    key_price = raw_key if raw_key is not None and raw_key > NO_CDK_PRICE else None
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
            price_kind=kind,
            options_checked=1,
            options_total=1,
        )
    found_msg = "" if key_price is not None else "该购买选项暂无 CDK 报价"
    return SteamPyPrice(
        appid=int(appid),
        sub_id=sub_id,
        key_price=key_price,
        market_price=market_price,
        dai_price=dai_price,
        game_id=game_id,
        found=True,
        message=found_msg,
        price_kind=kind,
        options_checked=1,
        options_total=1,
    )


def extract_purchase_options(html: str) -> List[PurchaseOption]:
    """从 Steam 商店页 HTML 解析全部 subid / bundleid（按插件顺序，去重并限量）。

    优先保留 subid（基础游戏/版本），再保留 bundleid（捆绑包）；同一 ID 不重复。
    """
    found: List[PurchaseOption] = []
    seen: set[Tuple[str, str]] = set()
    for match in _OPTION_RE.finditer(html or ""):
        kind = (match.group(1) or match.group(4) or "").lower()
        oid = match.group(2) or match.group(3) or ""
        if kind not in ("subid", "bundleid") or not oid.isdigit():
            continue
        key = (kind, oid)
        if key not in seen:
            seen.add(key)
            found.append(PurchaseOption(kind=kind, id=oid))
    found.sort(key=lambda o: (0 if o.kind == "subid" else 1, len(o.id), o.id))
    return found[:MAX_OPTIONS]


def fetch_purchase_options(client: httpx.Client, appid: int) -> List[PurchaseOption]:
    """获取某游戏在 Steam 商店的全部购买选项。

    优先按 PYTools 插件方式解析商店页 HTML（一次请求拿到全部 subid/bundleid，
    且不受 ``appdetails`` 单独限流/超时影响）；失败再回退 ``appdetails?filters=packages``。
    """
    appid = int(appid)
    saw_http_200 = False
    last_error = ""
    # 1) 商店页 HTML（cc=cn → cc=us）
    for cc, lang in (("cn", "schinese"), ("us", "english")):
        try:
            response = client.get(
                STEAM_STORE_APP_URL.format(appid=appid),
                params={"cc": cc, "l": lang},
            )
            if response.status_code == 200:
                saw_http_200 = True
                options = extract_purchase_options(response.text)
                if options:
                    return options
            else:
                last_error = f"Steam 商店页返回 HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last_error = str(exc)
            logger.debug("商店页解析 %s（%s）失败：%s", appid, cc, exc)

    # 2) 轻量 appdetails 回退（cc=us → cc=cn），取全部 packages 作为 subid
    for cc in ("us", "cn"):
        try:
            response = client.get(
                STEAM_APP_DETAILS_URL,
                params={"appids": appid, "filters": "packages", "cc": cc, "l": "schinese"},
            )
            if response.status_code != 200:
                last_error = f"Steam appdetails 返回 HTTP {response.status_code}"
                continue
            saw_http_200 = True
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            last_error = str(exc)
            logger.debug("appdetails 解析 %s（%s）失败：%s", appid, cc, exc)
            continue
        entry = payload.get(str(appid)) if isinstance(payload, dict) else None
        data = entry.get("data") if isinstance(entry, dict) else None
        if not isinstance(data, dict):
            continue
        options: List[PurchaseOption] = []
        for package_id in data.get("packages") or []:
            text = str(package_id).strip()
            if text.isdigit():
                options.append(PurchaseOption(kind="subid", id=text))
        for group in data.get("package_groups") or []:
            if not isinstance(group, dict):
                continue
            for sub in group.get("subs") or []:
                if isinstance(sub, dict) and str(sub.get("packageid") or "").isdigit():
                    options.append(PurchaseOption(kind="subid", id=str(sub["packageid"])))
        if options:
            return _dedupe_options(options)
    if not saw_http_200 and last_error:
        raise SteamPyError(f"获取 Steam 购买选项失败：{last_error}")
    return []


def _dedupe_options(options: Sequence[PurchaseOption]) -> List[PurchaseOption]:
    """去重并按 subid 优先排序。"""
    seen: set[Tuple[str, str]] = set()
    out: List[PurchaseOption] = []
    for o in options:
        key = (o.kind, o.id)
        if key not in seen:
            seen.add(key)
            out.append(o)
    out.sort(key=lambda o: (0 if o.kind == "subid" else 1, len(o.id), o.id))
    return out[:MAX_OPTIONS]


def fetch_sub_id(client: httpx.Client, appid: int) -> Optional[str]:
    """兼容旧接口：返回游戏的主 subid（无可用购买选项返回 None）。"""
    options = fetch_purchase_options(client, appid)
    for option in options:
        if option.kind == "subid":
            return option.id
    return options[0].id if options else None


class SteamPyClient:
    """SteamPY 价格查询客户端（可注入 httpx.Client 便于测试）。"""

    def __init__(
        self,
        *,
        client: Optional[httpx.Client] = None,
        timeout: float = 15.0,
        proxy: Optional[str] = None,
        base_url: str = STEAMPY_BASE,
        access_token: Optional[str] = None,
    ) -> None:
        """初始化。

        Args:
            client: 已有 httpx.Client（测试注入 MockTransport）；传入后由调用方负责关闭
            timeout: 单次请求超时秒数
            proxy: 显式 HTTP(S) 代理；为 None 时沿用环境变量/直连
            base_url: SteamPY 站点根地址（测试可替换）
            access_token: 可选 SteamPY 登录令牌（浏览器 localStorage 中的 ``accessToken``）；
                配置后可查询在售 CDK 报价列表（该接口需要登录）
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
        self.access_token = (access_token or "").strip() or None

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
        return parse_game_response(int(appid), str(sub_id), payload, kind=kind or "subid")

    def list_quotes(self, game_id: str, *, page_size: int = 5) -> Tuple[SteamPyQuote, ...]:
        """查询某游戏当前在售 CDK 报价（价格升序，最多 ``page_size`` 条）。

        接口 ``GET /xboot/steamKeySale/listSale`` 需要 SteamPY 登录（``accessToken`` 头）；
        未配置令牌时返回空元组（不抛异常，由调用方提示）。

        Args:
            game_id: SteamPY 内部游戏 ID（来自 ``getGame`` 响应的 ``id`` 字段）
            page_size: 返回条数上限

        Returns:
            按单价升序排列的报价元组；未登录/无报价/解析失败时返回空元组。

        Raises:
            SteamPyAuthError: 令牌存在但 SteamPY 判定登录已失效（HTTP 401/403 或
                响应体 ``success=false, code=401``）。与「令牌有效但暂无在售」区分开，
                避免界面把登录过期误报成「暂无在售报价」。
        """
        if not self.access_token or not game_id:
            return ()
        url = f"{self._base_url}{LIST_SALE_PATH}"
        params = {
            "gameId": str(game_id),
            "pageNumber": 1,
            "pageSize": max(1, int(page_size)),
            "sort": "keyPrice",
            "order": "asc",
            "startDate": "",
            "endDate": "",
        }
        headers = {"accessToken": self.access_token}
        try:
            response = self._client.get(url, params=params, headers=headers)
        except httpx.HTTPError:
            return ()
        if response.status_code in (401, 403):
            raise SteamPyAuthError(AUTH_EXPIRED_MESSAGE)
        if response.status_code != 200:
            return ()
        try:
            payload = response.json()
        except ValueError:
            return ()
        if isinstance(payload, dict) and not payload.get("success", True):
            code = payload.get("code")
            message = str(payload.get("message") or "")
            if code in (401, 403, 302) or "登录" in message:
                raise SteamPyAuthError(AUTH_EXPIRED_MESSAGE)
        result = payload.get("result") if isinstance(payload, dict) else None
        content = result.get("content") if isinstance(result, dict) else None
        if not isinstance(content, list):
            return ()
        out: List[SteamPyQuote] = []
        for row in content:
            if not isinstance(row, dict):
                continue
            price = _to_float(row.get("keyPrice"))
            if price is None:
                continue
            seller = str(
                row.get("steamName") or row.get("sellerName") or row.get("nickName") or row.get("userName") or "卖家"
            )
            discount = _to_float(row.get("discount"))
            stock_raw = row.get("stock")
            try:
                stock = int(stock_raw) if stock_raw is not None else None
            except (TypeError, ValueError):
                stock = None
            out.append(
                SteamPyQuote(
                    seller=seller,
                    price=price,
                    discount=discount,
                    stock=stock,
                    sale_id=str(row.get("saleId") or row.get("id") or "") or None,
                )
            )
        out.sort(key=lambda q: q.price)
        return tuple(out[:page_size])

    def get_best_price(
        self,
        appid: int,
        options: Sequence[PurchaseOption],
        *,
        on_option: Optional[Callable[[PurchaseOption, SteamPyPrice], None]] = None,
    ) -> SteamPyPrice:
        """遍历多个购买选项并汇总出最优价格（最低有效 CDK 价 + 基础选项代购/余额购价）。

        单个选项请求失败不会中断整体查询；只要有一个选项成功即返回 ``found=True``。
        """
        appid = int(appid)
        todo = _dedupe_options(options)[:MAX_OPTIONS]
        if not todo:
            return SteamPyPrice(appid=appid, sub_id=None, found=False, message="无可用购买选项")
        evaluated: List[Tuple[PurchaseOption, SteamPyPrice]] = []
        last_error = ""
        last_missing: Optional[SteamPyPrice] = None
        for option in todo:
            try:
                price = self.get_game_price(appid, option.id, option.kind)
            except SteamPyError as exc:
                last_error = str(exc)
                continue
            evaluated.append((option, price))
            if not price.found:
                last_missing = price
            if on_option:
                on_option(option, price)
        if not evaluated:
            return SteamPyPrice(
                appid=appid,
                sub_id=todo[0].id,
                found=False,
                message=last_error or "SteamPY 查询失败",
                price_kind=todo[0].kind,
                options_checked=len(todo),
                options_total=len(todo),
                error=True,
            )
        found_items = [(o, p) for o, p in evaluated if p.found]
        if not found_items:
            base = last_missing or evaluated[0][1]
            return SteamPyPrice(
                appid=appid,
                sub_id=base.sub_id,
                found=False,
                message=base.message or "SteamPY 暂未录入该游戏",
                price_kind=base.price_kind,
                options_checked=len(evaluated),
                options_total=len(todo),
            )
        # 基础选项 = 第一个 subid（有结果时），否则第一个成功项
        base_option, base_price = next(
            ((o, p) for o, p in found_items if o.kind == "subid"), found_items[0]
        )
        cdk_items = [(o, p) for o, p in found_items if p.key_price is not None]
        best_cdk_option, best_cdk_price = (
            min(cdk_items, key=lambda item: item[1].key_price or float("inf"))
            if cdk_items
            else (base_option, base_price)
        )
        dai_prices = [p.dai_price for _, p in found_items if p.dai_price is not None]
        market_prices = [p.market_price for _, p in found_items if p.market_price is not None]
        # 在售 CDK 报价列表（listSale）是 SteamPY 页面真实展示的价格来源，优先于 getGame 的聚合 price：
        # 后者可能滞后（实测《黑神话：悟空》曾返回 ¥399 而页面实际在售 ¥171），因此有令牌时一律以在售报价为准。
        quotes: Tuple[SteamPyQuote, ...] = ()
        quotes_message = ""
        auth_expired = False
        quotes_game_id = best_cdk_price.game_id if best_cdk_price.has_cdk else base_price.game_id
        key_price = best_cdk_price.key_price
        if self.access_token:
            if quotes_game_id:
                try:
                    quotes = self.list_quotes(quotes_game_id)
                except SteamPyAuthError as exc:
                    quotes = ()
                    auth_expired = True
                    quotes_message = str(exc)
                if quotes:
                    key_price = quotes[0].price  # list_quotes 已按价格升序
                else:
                    key_price = None  # 令牌有效但无在售 CDK，不能拿过期的聚合价冒充
                    if not quotes_message:
                        quotes_message = "SteamPY 当前暂无在售 CDK 报价"
            else:
                quotes_message = "缺少 SteamPY 游戏 ID，无法查询在售报价"
        else:
            quotes_message = "未检测到本机 SteamPY 登录态，无法获取在售 CDK 报价"

        if key_price is not None:
            message = ""
        else:
            message = quotes_message or "SteamPY 当前暂无在售 CDK 报价"
        return SteamPyPrice(
            appid=appid,
            sub_id=best_cdk_option.id if best_cdk_price.has_cdk else base_option.id,
            key_price=key_price,
            market_price=base_price.market_price or (min(market_prices) if market_prices else None),
            dai_price=base_price.dai_price or (min(dai_prices) if dai_prices else None),
            game_id=quotes_game_id,
            found=True,
            message=message,
            price_kind=best_cdk_option.kind if best_cdk_price.has_cdk else base_option.kind,
            options_checked=len(evaluated),
            options_total=len(todo),
            quotes=quotes,
            quotes_message=quotes_message,
            auth_expired=auth_expired,
        )

    def close(self) -> None:
        """关闭自建的 HTTP 客户端。"""
        if self._owns_client:
            self._client.close()
