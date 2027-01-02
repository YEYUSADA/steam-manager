"""可视化界面的数据层：把数据库现状/商店搜索结果整理为前端直接可用的 JSON 结构。"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from steam_manager import __version__
from steam_manager.auth.session_guard import SESSION_CHECK_KEY, today_iso
from steam_manager.cli.context import AppContext
from steam_manager.library.aliases import expand_aliases
from steam_manager.library.resolver import SOURCE_LABELS
from steam_manager.steam_api.currencies import CURRENCY_SYMBOLS, minor_unit_exponent
from steam_manager.steam_api.errors import SteamError
from steam_manager.steampy.client import (
    CDK_DETAIL_URL,
    NO_CDK_PRICE,
    options_from_json,
    quotes_from_json,
)
from steam_manager.steampy.service import STEAMPY_LAST_SYNC_KEY
from steam_manager.storage.db import now_iso
from steam_manager.wishlist.comparator import ACTION_ADD, ACTION_REMOVE, plan_app_decision

logger = logging.getLogger(__name__)

BASE_STORE = "https://store.steampowered.com"

IMAGE_TYPES = ("header", "capsule", "capsule_big", "library", "library_hero", "logo")

RATE_SOURCE_TEXT: Dict[str, str] = {
    "exchangerate_api": "第三方市场汇率（ExchangeRate-API）",
    "steam_store": "Steam 区域定价反推（仅降级）",
    "stale_cache": "历史缓存",
    "identity": "基准货币",
}

SUPPORTED_BASE_CURRENCIES = ("CNY", "HKD", "TWD", "USD", "EUR", "GBP", "JPY", "CAD")

RATE_SOURCE_NOTE = (
    "汇率来源：默认使用第三方国际外汇市场接口 ExchangeRate-API（https://open.er-api.com，"
    "按所选基准货币获取最新市场中间价），该汇率为外汇市场参考价，不是 Steam 官方结算汇率；"
    "接口不可用时降级为 Steam 区域定价反推或历史缓存，并在汇率表中标注。"
)


def base_currency(ctx: AppContext) -> str:
    """当前汇率基准货币（默认 CNY）。"""
    return str(ctx.config.get("exchange.base_currency", "CNY") or "CNY").upper()


def base_symbol(ctx: AppContext) -> str:
    """当前基准货币的展示符号（例如 CNY→¥、USD→$）。"""
    code = base_currency(ctx)
    return CURRENCY_SYMBOLS.get(code) or (code + " ")


_AUTO_REFRESH_LOCK = threading.Lock()

# 自动比价时 SteamPY 的节流秒数：同一 AppID 短时间内反复进入商店页不重复联网查询；
# 显式「刷新各区价格」与「查 SteamPY」按钮始终实时查询（throttle_seconds=0）。
STEAMPY_AUTO_THROTTLE_SECONDS = 60.0
# 并行抓取各账号地区报价的最大线程数（httpx.Client 线程安全）
_QUOTE_FETCH_WORKERS = 6


def format_base_price(symbol: str, value: Optional[float]) -> str:
    """格式化基准货币金额，如 ``¥69.93`` / ``$9.99``。"""
    if value is None:
        return "—"
    return f"{symbol}{float(value):.2f}"


def image_urls(appid: int) -> Dict[str, str]:
    """返回某游戏各尺寸图片的本地代理地址（/api/image/<appid>/<type>）。"""
    return {kind: f"/api/image/{int(appid)}/{kind}" for kind in IMAGE_TYPES}


# ---------------------------------------------------------------------- SteamPY 价格
def steampy_config(ctx: AppContext) -> Dict[str, Any]:
    """SteamPY 模块的生效配置（开关、低价 Key 阈值与参照价、实时扫描参数）。"""
    raw_ratio = ctx.config.get("steampy.low_price_ratio", 0.70)
    try:
        ratio = float(raw_ratio)
    except (TypeError, ValueError):
        ratio = 0.70
    ratio = min(max(ratio, 0.05), 0.99)
    baseline = str(ctx.config.get("steampy.baseline", "cn") or "cn").lower()
    if baseline not in ("cn", "lowest"):
        baseline = "cn"
    try:
        cache_hours = max(0.0, float(ctx.config.get("steampy.cache_hours", 0) or 0))
    except (TypeError, ValueError):
        cache_hours = 0.0
    try:
        live_rounds = min(5, max(1, int(ctx.config.get("steampy.live_rounds", 5) or 5)))
    except (TypeError, ValueError):
        live_rounds = 5
    try:
        live_interval = min(600, max(1, int(ctx.config.get("steampy.live_interval_seconds", 60) or 60)))
    except (TypeError, ValueError):
        live_interval = 60
    try:
        token_status = ctx.repos.settings.get_json("steampy_token_status") or {}
    except Exception:  # noqa: BLE001 - 状态读取失败不影响配置
        token_status = {}
    return {
        "enabled": bool(ctx.config.get("steampy.enabled", True)),
        "low_price_ratio": round(ratio, 4),
        "threshold_pct": int(round(ratio * 100)),
        "baseline": baseline,
        "baseline_text": "国区实际价格" if baseline == "cn" else "所有地区账户最低价",
        "cache_hours": cache_hours,
        "live_rounds": live_rounds,
        "live_interval_seconds": live_interval,
        # 绝不回传令牌本身，仅告知前端本地登录态来源与状态
        "access_token_set": bool(str(ctx.config.get("steampy.access_token", "") or "").strip()),
        "token_ok": bool(token_status.get("ok")),
        "token_source": str(token_status.get("source") or "尚未检测到本地 SteamPY 登录态"),
    }


def steampy_reference_price(
    ctx: AppContext,
    offers: Sequence[Any],
    account_countries: Dict[int, Optional[str]],
    fallback_min: Optional[float],
) -> Tuple[Optional[float], str, str]:
    """计算 SteamPY 低价 Key 的参照价（基准货币口径）。

    Args:
        ctx: 应用上下文
        offers: 当前游戏的各账号报价（``AccountOffer`` 序列）
        account_countries: ``{account_id: country_code}`` 映射
        fallback_min: 所有地区账户最低价（基准货币口径）

    Returns:
        ``(参照价, 实际基准类型, 说明)``；国区无报价时自动回退到所有地区最低价。
    """
    cfg = steampy_config(ctx)
    if cfg["baseline"] == "cn":
        cn_prices = [
            float(o.price_cny)
            for o in offers
            if o.usable
            and o.price_cny is not None
            and (
                str(account_countries.get(o.account_id) or "").lower() == "cn"
                or str(getattr(o, "currency", "") or "").upper() == "CNY"
            )
        ]
        if cn_prices:
            return min(cn_prices), "cn", "国区实际价格"
        return fallback_min, "lowest", "无国区报价，已回退所有地区账户最低价"
    return fallback_min, "lowest", "所有地区账户最低价"


def query_steampy_for_app(
    ctx: AppContext,
    appid: int,
    *,
    throttle_seconds: float = 0.0,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """实时查询单个 AppID 的 SteamPY 价格（用于商店侧栏与单款游戏按钮）。

    Args:
        ctx: 应用上下文
        appid: 游戏 AppID
        throttle_seconds: >0 时在该秒数内复用已有结果，避免商店页反复加载时重复请求
        now: 当前时间（测试注入）

    Returns:
        最新缓存行；SteamPY 关闭或查询失败时返回当前缓存行 / None。
    """
    if not steampy_config(ctx)["enabled"]:
        return None
    current = now or datetime.now()
    row = ctx.repos.steampy.get(int(appid))
    if throttle_seconds > 0 and row is not None and _is_recent(row.get("fetched_at"), seconds=throttle_seconds, now=current):
        return row
    try:
        from steam_manager.steampy.service import sync_steampy_prices

        sync_steampy_prices(ctx, [int(appid)], force=True, now=current)
    except Exception as exc:  # noqa: BLE001 - 第三方价格失败不影响主流程
        logger.debug("实时查询 AppID %s 的 SteamPY 价格失败：%s", appid, exc)
    return ctx.repos.steampy.get(int(appid))


def _is_recent(stamp: Any, *, seconds: float, now: datetime) -> bool:
    """时间戳是否在最近 N 秒内。"""
    if not stamp:
        return False
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    return (now - parsed).total_seconds() < seconds


def cny_per_base(ctx: AppContext) -> Optional[float]:
    """1 单位基准货币 = X 人民币（用于把 SteamPY 的人民币价格换算为基准货币）。

    Returns:
        汇率（基准 CNY 时为 1.0）；缺少汇率且基准不是 CNY 时返回 None。
    """
    base = base_currency(ctx)
    if base == "CNY":
        return 1.0
    today = date.today().isoformat()
    for row in ctx.repos.rates.rates_for_date(base, today):
        if str(getattr(row, "quote", "")).upper() == "CNY":
            return float(row.rate)
    stale = ctx.repos.rates.latest_for_quote(base, "CNY")
    return float(stale.rate) if stale is not None else None


def _steampy_payload(
    row: Optional[Dict[str, Any]],
    *,
    min_price: Optional[float],
    cny_rate: Optional[float],
    ratio: float,
    reference_price: Optional[float] = None,
    reference_baseline: str = "lowest",
    reference_note: str = "",
    token_configured: bool = False,
) -> Optional[Dict[str, Any]]:
    """整理 SteamPY 在售 CDK Key 报价（仅 Key，不含代购/市场价）与参照价比较。"""
    if not row:
        return None

    def _base(value: Any) -> Optional[float]:
        if value is None or not cny_rate:
            return None
        return round(float(value) / cny_rate, 2)

    raw_quotes = quotes_from_json(row.get("quotes_json"))
    quotes = []
    for quote in raw_quotes[:5]:
        q_base = _base(quote.price)
        quotes.append(
            {
                "seller": quote.seller,
                "price_cny": quote.price,
                "price": q_base,
                "discount": quote.discount,
                "stock": quote.stock,
                "sale_id": quote.sale_id,
            }
        )
    # 只认真实在售 CDK 报价：有在售报价时以最低一条为准；无在售报价时不展示代购/市场价
    if quotes:
        key_cny = min(q["price_cny"] for q in quotes)
        key_base = min(q["price"] for q in quotes if q["price"] is not None) if any(q["price"] is not None for q in quotes) else None
        for q in quotes:
            q["is_lowest"] = bool(q["price"] is not None and key_base is not None and abs(q["price"] - key_base) < 0.005)
    else:
        raw_key = row.get("key_price")
        key_cny = raw_key if raw_key is not None and float(raw_key) > NO_CDK_PRICE else None
        key_base = _base(key_cny)
    has_cdk = key_base is not None
    found = has_cdk
    ref = reference_price if reference_price is not None else min_price
    current = float(ref) if ref is not None else None
    is_cheaper = bool(found and current is not None and key_base is not None and key_base < current - 0.005)
    is_low_key = bool(
        found and current and current > 0 and key_base is not None
        and key_base <= current * ratio + 1e-9
    )
    discount_pct: Optional[int] = None
    if is_cheaper and current and current > 0 and key_base is not None:
        discount_pct = int(round((1 - key_base / current) * 100))
    game_id = row.get("game_id")
    row_message = str(row.get("message") or "").strip()
    if quotes:
        quotes_message = ""
    elif not token_configured:
        quotes_message = "未检测到本机 SteamPY 登录态，无法获取在售 CDK 报价"
    else:
        # 令牌有效：优先沿用同步时记录的原因（暂无在售 / 未录入 / 登录失效），否则给默认说明
        quotes_message = row_message or "SteamPY 当前暂无在售 CDK 报价"
    if has_cdk:
        status = "cdk"
    elif not token_configured:
        status = "no_token"
    elif "登录" in quotes_message or "失效" in quotes_message or "令牌" in quotes_message:
        status = "auth"
    elif "暂未录入" in quotes_message or "未收录" in quotes_message:
        status = "unlisted"
    else:
        status = "empty"
    return {
        "found": found,
        "has_cdk": has_cdk,
        "status": status,
        "quotes": quotes,
        "quotes_message": quotes_message,
        "quotes_count": len(quotes),
        "message": "" if has_cdk else quotes_message,
        "key_price_cny": key_cny,
        "key_price": key_base,
        "cheapest_price": key_base,
        "cheapest_source": "CDK" if has_cdk else "",
        "is_cheaper": is_cheaper,
        "is_low_key": is_low_key,
        "reference_price": round(current, 2) if current is not None else None,
        "reference_baseline": reference_baseline,
        "reference_note": reference_note,
        "discount_pct": discount_pct,
        "ratio": ratio,
        "threshold_pct": int(round(ratio * 100)),
        "key_ratio_pct": int(round(key_base / current * 100)) if (key_base is not None and current) else None,
        "sub_id": row.get("sub_id"),
        "price_kind": row.get("price_kind") or "subid",
        "options_count": len(options_from_json(row.get("options_json"))),
        "game_id": game_id,
        "url": CDK_DETAIL_URL.format(game_id=game_id) if game_id else "",
        "hot_url": "",
        "fetched_at": row.get("fetched_at") or "",
    }


def format_local_price(currency: Optional[str], price_minor: Optional[int]) -> str:
    """把最小货币单位金额格式化为本地货币展示文本（如 〒1299、$19.99）。"""
    if not currency or price_minor is None:
        return "-"
    code = str(currency).upper()
    exponent = minor_unit_exponent(code)
    major = price_minor / float(10 ** exponent)
    number = f"{major:.{exponent}f}"
    symbol = CURRENCY_SYMBOLS.get(code)
    if symbol:
        return f"{symbol}{number}"
    return f"{code} {number}"


def _account_meta(account: Any) -> Dict[str, Any]:
    """账号的公开字段（不含任何凭据）。"""
    return {
        "id": account.id,
        "label": account.label,
        "steam_id64": account.steam_id64,
        "account_name": account.account_name,
        "country": account.country_code,
        "currency": (account.wallet_currency or "").upper() or None,
        "guard_enabled": bool(account.guard_enabled),
        "enabled": bool(account.enabled),
    }


# ---------------------------------------------------------------------- 愿望单
def build_wishlist(ctx: AppContext) -> Dict[str, Any]:
    """愿望单汇总：每款游戏的各区报价、最低价、目标账号、当前在单账号与计划增删。"""
    service = ctx.wishlist_service()
    reports = service.build_report()
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    labels = {a.id: a.label for a in accounts}
    accounts_meta = {a.id: _account_meta(a) for a in accounts}
    zh_names = ctx.repos.app_names.all_names()
    wishlist_names: Dict[int, str] = {}
    for item in ctx.repos.wishlist.list_wishlist():
        if item.name and item.appid not in wishlist_names:
            wishlist_names[item.appid] = item.name
    members = ctx.repos.wishlist.wishlist_accounts_by_appid()
    owned = service.owned_appids()
    protected_ids = service.protected_dlc_ids(owned)
    owned_by_appid: Dict[int, List[str]] = {}
    for game in ctx.repos.library.list_games():
        if game.account_id in labels and not game.is_family_shared:
            owned_by_appid.setdefault(game.appid, []).append(labels[game.account_id])
    symbol = base_symbol(ctx)
    base = base_currency(ctx)
    py_cfg = steampy_config(ctx)
    py_enabled = bool(py_cfg["enabled"])
    py_ratio = float(py_cfg["low_price_ratio"])
    py_countries = {a.id: a.country_code for a in accounts}
    py_rows = ctx.repos.steampy.all() if py_enabled else {}
    py_cny_rate = cny_per_base(ctx) if py_enabled else None
    py_last = ctx.repos.settings.get_json(STEAMPY_LAST_SYNC_KEY) if py_enabled else None
    py_found = py_cheaper = py_low_key = 0

    games: List[Dict[str, Any]] = []
    add_count = 0
    remove_count = 0
    for report in reports:
        appid = report.appid
        decision = report.decision
        name = zh_names.get(appid) or report.game_name or wishlist_names.get(appid) or f"App {appid}"
        name_en = report.game_name or wishlist_names.get(appid) or ""
        if name_en == name:
            name_en = ""
        in_wl_ids = [i for i in members.get(appid, []) if i in labels]
        target_ids = set(decision.target_account_ids)
        min_price = decision.min_price_cny

        offers: List[Dict[str, Any]] = []
        for offer in sorted(report.offers, key=lambda o: (o.account_label.lower(), o.account_id)):
            meta = accounts_meta.get(offer.account_id, {})
            usable = offer.usable
            is_lowest = bool(
                usable and min_price is not None and offer.price_cny is not None
                and abs(offer.price_cny - min_price) < 0.005
            )
            offers.append(
                {
                    "account_id": offer.account_id,
                    "account_label": offer.account_label,
                    "country": meta.get("country"),
                    "wallet_currency": meta.get("currency"),
                    "currency": offer.currency,
                    "price_minor": offer.price_minor,
                    "local_price": (
                        format_local_price(offer.currency, offer.price_minor)
                        if offer.available and offer.price_minor is not None
                        else None
                    ),
                    "price_cny": round(offer.price_cny, 2) if offer.price_cny is not None else None,
                    "available": bool(offer.available),
                    "price_missing": bool(offer.available and offer.price_cny is None),
                    "note": offer.note,
                    "is_lowest": is_lowest,
                    "is_target": offer.account_id in target_ids,
                    "in_wishlist": offer.account_id in in_wl_ids,
                }
            )

        actions = [
            {
                "account_id": action.account_id,
                "account_label": action.account_label,
                "action": action.action,
                "price_cny": round(action.price_cny, 2) if action.price_cny is not None else None,
                "reason": action.reason,
            }
            for action in decision.actions
        ]
        add_count += sum(1 for a in actions if a["action"] == ACTION_ADD)
        remove_count += sum(1 for a in actions if a["action"] == ACTION_REMOVE)
        py_ref, py_ref_baseline, py_ref_note = steampy_reference_price(
            ctx, report.offers, py_countries, min_price
        )
        py_payload = (
            _steampy_payload(
                py_rows.get(appid),
                min_price=min_price,
                reference_price=py_ref,
                reference_baseline=py_ref_baseline,
                reference_note=py_ref_note,
                cny_rate=py_cny_rate,
                ratio=py_ratio,
                token_configured=bool(py_cfg["token_ok"] or py_cfg["access_token_set"]),
            )
            if py_enabled
            else None
        )
        if py_payload:
            if py_payload["found"]:
                py_found += 1
            if py_payload["is_cheaper"]:
                py_cheaper += 1
            if py_payload["is_low_key"]:
                py_low_key += 1
        games.append(
            {
                "appid": appid,
                "name": name,
                "name_en": name_en,
                "images": image_urls(appid),
                "min_price_cny": round(min_price, 2) if min_price is not None else None,
                "target_accounts": [labels[i] for i in sorted(target_ids) if i in labels],
                "in_wishlist_accounts": [labels[i] for i in in_wl_ids],
                "offers": offers,
                "actions": actions,
                "notes": list(decision.notes),
                "has_actions": bool(actions),
                "is_owned": appid in owned,
                "is_unowned_dlc": appid in protected_ids,
                "owned_by": sorted(set(owned_by_appid.get(appid, []))),
                "base_price_text": format_base_price(symbol, min_price),
                "steampy": py_payload,
            }
        )

    last_scanned = ""
    for item in ctx.repos.wishlist.list_wishlist():
        last_scanned = max(last_scanned, item.scanned_at or "")
    for quote in ctx.repos.wishlist.list_quotes():
        last_scanned = max(last_scanned, quote.quoted_at or "")

    audit = [
        {
            "id": e.id,
            "created_at": e.created_at,
            "account_label": e.account_label,
            "appid": e.appid,
            "action": e.action,
            "result": e.result,
            "detail": e.detail,
        }
        for e in ctx.repos.audit.recent(30)
    ]

    return {
        "generated_at": now_iso(),
        "tolerance_cny": service.tolerance_cny,
        "base": base,
        "base_symbol": symbol,
        "accounts": [accounts_meta[a.id] for a in accounts],
        "games": games,
        "stats": {
            "total": len(games),
            "adds": add_count,
            "removes": remove_count,
            "accounts": len(accounts),
            "in_wishlist_total": sum(len(g["in_wishlist_accounts"]) for g in games),
            "targets_total": sum(len(g["target_accounts"]) for g in games),
            "steampy_found": py_found,
            "steampy_cheaper": py_cheaper,
            "steampy_low_key": py_low_key,
        },
        "last_scanned": last_scanned,
        "steampy": {
            **py_cfg,
            "found": py_found,
            "cheaper": py_cheaper,
            "low_key": py_low_key,
            "last_sync": (py_last.get("at") if isinstance(py_last, dict) else "") or "",
        },
        "audit": audit,
    }


# ---------------------------------------------------------------------- 游戏库
def build_library(ctx: AppContext) -> Dict[str, Any]:
    """游戏库汇总：按游戏聚合直接拥有账号、家庭库可见账号与实际来源账号。"""
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    labels = {a.id: a.label for a in accounts}
    zh_names = ctx.repos.app_names.all_names()

    groups: Dict[int, Dict[str, Any]] = {}
    for game in ctx.repos.library.list_games():
        if game.account_id not in labels:
            continue
        entry = groups.setdefault(game.appid, {"name_en": "", "direct": {}, "family": {}})
        if game.name and (not entry["name_en"] or len(game.name) > len(entry["name_en"])):
            entry["name_en"] = game.name
        if not game.is_family_shared:
            entry["direct"][game.account_id] = {
                "account_id": game.account_id,
                "label": labels[game.account_id],
                "source": game.source,
                "source_text": SOURCE_LABELS.get(game.source, game.source),
            }
        else:
            owner_label = labels.get(game.source_account_id) if game.source_account_id else None
            owner_text = owner_label or ("其他家庭成员" if game.source == "family_api" else None)
            entry["family"][game.account_id] = {
                "account_id": game.account_id,
                "label": labels[game.account_id],
                "source": game.source,
                "source_text": SOURCE_LABELS.get(game.source, game.source),
                "owner_account_id": game.source_account_id,
                "owner_label": owner_label,
                "owner_text": owner_text,
            }

    games: List[Dict[str, Any]] = []
    for appid, entry in groups.items():
        name = zh_names.get(appid) or entry["name_en"] or f"App {appid}"
        direct_accounts = sorted(entry["direct"].values(), key=lambda x: x["label"].lower())
        family_accounts = sorted(entry["family"].values(), key=lambda x: x["label"].lower())
        owner_labels: List[str] = []
        for direct in direct_accounts:
            if direct["label"] not in owner_labels:
                owner_labels.append(direct["label"])
        external_owners: List[str] = []
        for fam in family_accounts:
            if fam["owner_label"] and fam["owner_label"] not in owner_labels:
                owner_labels.append(fam["owner_label"])
            if fam["owner_text"] and not fam["owner_label"] and fam["owner_text"] not in external_owners:
                external_owners.append(fam["owner_text"])
        game_entry: Dict[str, Any] = {
            "appid": appid,
            "name": name,
            "name_en": entry["name_en"],
            "images": image_urls(appid),
            "direct_accounts": direct_accounts,
            "family_accounts": family_accounts,
            "owner_labels": owner_labels,
            "external_owners": external_owners,
            "has_direct": bool(direct_accounts),
            "is_family_only": bool(family_accounts) and not direct_accounts,
            "viewer_labels": sorted(
                {d["label"] for d in direct_accounts} | {f["label"] for f in family_accounts},
                key=str.lower,
            ),
        }
        game_entry["launch_candidates"] = _launch_candidates(game_entry, appid)
        games.append(game_entry)

    games.sort(key=lambda g: g["name"].lower())
    per_account: List[Dict[str, Any]] = []
    for account in accounts:
        direct_count, family_count = ctx.repos.library.count_by_account(account.id)
        meta = _account_meta(account)
        meta.update({"direct_count": direct_count, "family_count": family_count})
        per_account.append(meta)

    return {
        "generated_at": now_iso(),
        "games": games,
        "stats": {
            "total": len(games),
            "direct_games": sum(1 for g in games if g["has_direct"]),
            "family_only_games": sum(1 for g in games if g["is_family_only"]),
            "accounts": len(accounts),
        },
        "accounts": per_account,
    }


def _launch_candidates(game: Dict[str, Any], appid: int) -> List[Dict[str, Any]]:
    """按归属优先级（直接拥有 > 家庭库可见）给出可启动账号列表。

    与 ``library/resolver.py`` 的 ``resolve`` 规则一致：有直接拥有者时只允许直接拥有者；
    否则允许家庭库可见账号，并标注实际拥有者与“家庭库共享”提示。
    """
    candidates: List[Dict[str, Any]] = []
    if game["direct_accounts"]:
        for direct in game["direct_accounts"]:
            candidates.append(
                {
                    "account_id": direct["account_id"],
                    "label": direct["label"],
                    "is_family": False,
                    "origin": f"直接拥有（{direct['source_text']}）",
                    "owner_label": direct["label"],
                }
            )
    else:
        for fam in game["family_accounts"]:
            owner = fam["owner_text"] or "其他家庭成员"
            candidates.append(
                {
                    "account_id": fam["account_id"],
                    "label": fam["label"],
                    "is_family": True,
                    "origin": f"家庭库共享（来源：{owner}）",
                    "owner_label": fam["owner_label"],
                }
            )
    return candidates


# ---------------------------------------------------------------------- 账号
def build_accounts(ctx: AppContext) -> Dict[str, Any]:
    """账号列表及凭据/缓存概况（绝不返回凭据明文）。"""
    session = ctx.repos.settings.get_json(SESSION_CHECK_KEY) or {}
    session_items = session.get("items") if isinstance(session.get("items"), dict) else {}
    rows: List[Dict[str, Any]] = []
    for account in ctx.repos.accounts.list_all():
        meta = _account_meta(account)
        meta["created_at"] = account.created_at
        try:
            secrets = ctx.secrets.get(account.id)
            meta.update(
                {
                    "has_cookie": secrets.has_store_session(),
                    "has_shared_secret": bool(secrets.shared_secret),
                    "has_api_key": bool(secrets.web_api_key),
                    "has_password": bool(secrets.password),
                }
            )
        except Exception as exc:  # noqa: BLE001 - VaultError 等解密问题只影响展示
            meta.update(
                {
                    "has_cookie": False,
                    "has_shared_secret": False,
                    "has_api_key": False,
                    "has_password": False,
                    "secret_error": str(exc),
                }
            )
        item = session_items.get(account.label) if isinstance(session_items.get(account.label), dict) else {}
        meta.update(
            {
                "session_status": item.get("store_status") or ("unknown" if meta.get("has_cookie") else "missing"),
                "session_message": item.get("store_message") or "",
                "session_checked_at": item.get("checked_at") or "",
                "api_key_status": item.get("api_key_status") or ("unknown" if meta.get("has_api_key") else "missing"),
                "api_key_message": item.get("api_key_message") or "",
                "needs_relogin": bool(item.get("needs_relogin", False)),
            }
        )
        direct_count, family_count = ctx.repos.library.count_by_account(account.id)
        meta.update(
            {
                "wishlist_count": len(ctx.repos.wishlist.list_wishlist(account.id)),
                "direct_count": direct_count,
                "family_count": family_count,
            }
        )
        rows.append(meta)
    return {
        "generated_at": now_iso(),
        "accounts": rows,
        "session_check": {
            "date": session.get("date") or "",
            "checked_at": session.get("checked_at") or "",
            "summary": session.get("summary") if isinstance(session.get("summary"), dict) else None,
            "today": today_iso(),
            "running": False,
        },
    }


# ---------------------------------------------------------------------- 汇率
def build_rates(ctx: AppContext) -> Dict[str, Any]:
    """当前生效的汇率（与 ``rates show`` 一致：只读不联网）。"""
    base = base_currency(ctx)
    today = date.today().isoformat()
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    currencies = sorted(
        {str(a.wallet_currency).upper() for a in accounts if a.wallet_currency} | {base}
    )
    today_rows = {row.quote: row for row in ctx.repos.rates.rates_for_date(base, today)}
    rows: List[Dict[str, Any]] = []
    for currency in currencies:
        if currency == base:
            rows.append(
                {
                    "currency": currency,
                    "rate": 1.0,
                    "source": "identity",
                    "source_text": RATE_SOURCE_TEXT["identity"],
                    "rate_date": today,
                    "stale": False,
                    "is_base": True,
                }
            )
            continue
        row = today_rows.get(currency)
        if row is not None:
            rows.append(
                {
                    "currency": currency,
                    "rate": row.rate,
                    "source": row.source,
                    "source_text": RATE_SOURCE_TEXT.get(row.source, row.source),
                    "rate_date": row.rate_date,
                    "stale": False,
                    "is_base": False,
                }
            )
            continue
        stale_row = ctx.repos.rates.latest_for_quote(base, currency)
        if stale_row is not None:
            rows.append(
                {
                    "currency": currency,
                    "rate": stale_row.rate,
                    "source": "stale_cache",
                    "source_text": RATE_SOURCE_TEXT["stale_cache"],
                    "rate_date": stale_row.rate_date,
                    "stale": True,
                    "is_base": False,
                }
            )
    return {
        "generated_at": now_iso(),
        "base": base,
        "base_symbol": base_symbol(ctx),
        "supported": list(SUPPORTED_BASE_CURRENCIES),
        "source_note": RATE_SOURCE_NOTE,
        "source_url": f"https://open.er-api.com/v6/latest/{base}",
        "today": today,
        "rows": rows,
        "has_any": bool(rows),
    }


# ---------------------------------------------------------------------- 配置 / 首页
def build_config(ctx: AppContext) -> Dict[str, Any]:
    """给设置页与页脚用的配置摘要（代理已脱敏为空/原值均可，无敏感字段）。"""
    from steam_manager.steam_api.proxy import resolve_proxy_info

    effective_proxy, proxy_source = resolve_proxy_info(ctx.config)
    return {
        "version": __version__,
        "config_path": str(ctx.config.path),
        "data_dir": str(ctx.config.data_dir),
        "steam": {
            "install_path": str(ctx.config.get("steam.install_path", "") or ""),
            "login_timeout_seconds": float(ctx.config.get("steam.login_timeout_seconds", 60)),
            "shutdown_timeout_seconds": float(ctx.config.get("steam.shutdown_timeout_seconds", 30)),
        },
        "http": {
            "proxy": str(ctx.config.get("http.proxy", "") or ""),
            "effective_proxy": effective_proxy or "",
            "proxy_source": proxy_source,
            "min_delay_seconds": float(ctx.config.get("http.min_delay_seconds", 1.0)),
            "max_delay_seconds": float(ctx.config.get("http.max_delay_seconds", 2.0)),
            "max_retries": int(ctx.config.get("http.max_retries", 3)),
        },
        "wishlist": {
            "price_tolerance_cny": float(ctx.config.get("wishlist.price_tolerance_cny", 1.00)),
            "probe_missing_accounts": bool(ctx.config.get("wishlist.probe_missing_accounts", True)),
        },
        "steam_api": {"language": str(ctx.config.get("steam_api.language", "schinese"))},
        "steampy": steampy_config(ctx),
        "exchange": {
            "base_currency": base_currency(ctx),
            "base_symbol": base_symbol(ctx),
            "supported_currencies": list(SUPPORTED_BASE_CURRENCIES),
        },
    }


def build_home(
    ctx: AppContext,
    active_job: Optional[Dict[str, Any]] = None,
    *,
    jobs: Optional[List[Dict[str, Any]]] = None,
    job_summary: Optional[Dict[str, int]] = None,
    base_symbol: str = "¥",
) -> Dict[str, Any]:
    """首页概览：账号/愿望单/游戏库/汇率关键数字 + 最近审计 + 最近任务。"""
    accounts_payload = build_accounts(ctx)
    wishlist_payload = build_wishlist(ctx)
    library_payload = build_library(ctx)
    rates_payload = build_rates(ctx)
    accounts = accounts_payload["accounts"]
    enabled_accounts = [a for a in accounts if a["enabled"]]
    return {
        "generated_at": now_iso(),
        "version": __version__,
        "accounts": {
            "total": len(accounts),
            "enabled": len(enabled_accounts),
            "with_cookie": sum(1 for a in enabled_accounts if a["has_cookie"]),
        },
        "wishlist": {
            "total": wishlist_payload["stats"]["total"],
            "adds": wishlist_payload["stats"]["adds"],
            "removes": wishlist_payload["stats"]["removes"],
            "last_scanned": wishlist_payload["last_scanned"],
        },
        "library": library_payload["stats"],
        "rates": {
            "base": rates_payload["base"],
            "today": rates_payload["today"],
            "today_ready": all((not r["stale"]) for r in rates_payload["rows"]) if rates_payload["rows"] else False,
            "rows": rates_payload["rows"],
        },
        "audit": wishlist_payload["audit"][:12],
        "active_job": active_job,
        "jobs": jobs if jobs is not None else [],
        "job_summary": job_summary or {},
        "base_symbol": base_symbol,
    }


# ---------------------------------------------------------------------- 商店搜索
def search_store(ctx: AppContext, query: str, limit: int = 24) -> Dict[str, Any]:
    """在 Steam 商店搜索游戏（支持中文名/英文名/常见中文俗称/AppID），返回可加入愿望单的候选。"""
    q = (query or "").strip()
    if not q:
        return {"query": q, "items": [], "messages": []}
    messages: List[str] = []
    items: Dict[int, Dict[str, Any]] = {}

    if q.isdigit():
        items[int(q)] = {"appid": int(q), "name": "", "price_text": None}
    else:
        terms = [q]
        for alias in expand_aliases(q):
            if alias.lower() not in {t.lower() for t in terms}:
                terms.append(alias)
        for term in terms[:4]:
            try:
                data = ctx.public_http.get_json(
                    f"{BASE_STORE}/api/storesearch/",
                    params={"term": term, "l": "schinese", "cc": "CN"},
                )
            except Exception as exc:  # noqa: BLE001 - 单个关键词失败不影响其余
                messages.append(f"搜索 “{term}” 失败：{exc}")
                continue
            raw_items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(raw_items, list):
                continue
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                appid = raw.get("id")
                try:
                    appid = int(appid)
                except (TypeError, ValueError):
                    continue
                if appid in items:
                    continue
                price_text = None
                price = raw.get("price")
                if isinstance(price, dict) and price.get("final") is not None:
                    try:
                        final_minor = int(price["final"])
                        currency = str(price.get("currency") or "CNY").upper()
                        price_text = format_local_price(currency, final_minor)
                    except (TypeError, ValueError):
                        price_text = None
                items[appid] = {"appid": appid, "name": raw.get("name") or "", "price_text": price_text}
                if len(items) >= limit * 2:
                    break
            if len(items) >= limit:
                break

    if not items:
        return {"query": q, "items": [], "messages": messages}

    appids = list(items)[:limit]
    zh_names: Dict[int, str] = {}
    try:
        zh_names = ctx.store_api.get_localized_names(appids)
    except Exception as exc:  # noqa: BLE001 - 名称本地化失败时回退搜索结果里的名称
        messages.append(f"获取中文本地化名称失败：{exc}")
    if zh_names:
        try:
            ctx.repos.app_names.upsert_many(zh_names)
        except Exception:  # noqa: BLE001
            pass

    results: List[Dict[str, Any]] = []
    for appid in appids:
        raw = items[appid]
        name = zh_names.get(appid) or raw["name"] or f"App {appid}"
        name_en = raw["name"] or ""
        if name_en == name:
            name_en = ""
        results.append(
            {
                "appid": appid,
                "name": name,
                "name_en": name_en,
                "price_text": raw.get("price_text"),
                "images": image_urls(appid),
                "store_url": f"{BASE_STORE}/app/{appid}/",
            }
        )
    return {"query": q, "items": results, "messages": messages}


def build_store_compare(
    ctx: AppContext,
    appid: int,
    *,
    refresh: bool = False,
    auto: bool = False,
) -> Dict[str, Any]:
    """商店页比价侧栏：某游戏在各账号钱包地区的价格 / 最低价 / 目标账号 / 愿望单状态。

    Args:
        ctx: 应用上下文
        appid: 游戏 AppID
        refresh: True 时强制实时抓取各账号地区报价并更新本地缓存
        auto: True 时进入游戏页自动触发；若近 10 分钟内已覆盖全部账号报价则复用缓存，
              否则自动联网检索（无需用户手动点“查询各区价格”）
    """
    appid = int(appid)
    explicit_refresh = bool(refresh)
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    labels = {a.id: a.label for a in accounts}
    accounts_meta = {a.id: _account_meta(a) for a in accounts}
    service = ctx.wishlist_service()
    errors: List[str] = []

    def _fresh_quotes() -> bool:
        existing = ctx.repos.wishlist.quotes_by_appid().get(appid, [])
        quoted_ids = {q.account_id for q in existing if q.account_id in labels}
        needed = {a.id for a in accounts if a.country_code}
        cutoff = (datetime.now() - timedelta(minutes=10)).isoformat(sep=" ")
        return bool(needed <= quoted_ids) and all(
            (q.quoted_at or "") >= cutoff for q in existing if q.account_id in needed
        )

    with _AUTO_REFRESH_LOCK:
        if auto and not refresh:
            refresh = not _fresh_quotes()
        if refresh:
            currencies = {str(a.wallet_currency).upper() for a in accounts if a.wallet_currency}
            if currencies:
                service.scanner.rates.refresh_daily(currencies)
            ts = now_iso()
            targets = [a for a in accounts if a.country_code]

            def _fetch(account: Any) -> Tuple[Any, Optional[Dict[int, Any]], str]:
                try:
                    prices = ctx.store_api.get_prices_bulk(
                        [appid], account.country_code, default_currency=account.wallet_currency
                    )
                    return account, prices, ""
                except SteamError as exc:  # 单个账号失败不影响其他账号
                    return account, None, str(exc)

            if len(targets) > 1:
                with ThreadPoolExecutor(
                    max_workers=min(_QUOTE_FETCH_WORKERS, len(targets)),
                    thread_name_prefix="store-quote",
                ) as pool:
                    fetched = list(pool.map(_fetch, targets))
            else:
                fetched = [_fetch(a) for a in targets]
            quotes = []
            for account, prices, err in fetched:
                if err or prices is None:
                    errors.append(f"[{account.label}] 查询价格失败：{err}")
                    continue
                quotes.append(
                    service.scanner._build_quote(
                        account, appid, prices.get(appid), source="store_compare", ts=ts
                    )
                )
            # 数据库写入统一回到主线程（SQLite 连接不可跨线程使用）
            if quotes:
                ctx.repos.wishlist.upsert_quotes(quotes)
            try:
                names = ctx.store_api.get_localized_names([appid])
            except SteamError as exc:
                names = {}
                errors.append(f"获取游戏名称失败：{exc}")
            if names:
                ctx.repos.app_names.upsert_many(names)

    zh_names = ctx.repos.app_names.all_names()
    name = zh_names.get(appid) or ""
    if not name:
        for item in ctx.repos.wishlist.list_wishlist():
            if item.appid == appid and item.name:
                name = item.name
                break

    quotes_all = [
        q for q in ctx.repos.wishlist.quotes_by_appid().get(appid, []) if q.account_id in labels
    ]
    members = [
        i for i in ctx.repos.wishlist.wishlist_accounts_by_appid().get(appid, []) if i in labels
    ]
    offers_raw = [service._offer(labels[q.account_id], q) for q in quotes_all]
    owned = service.owned_appids()
    protected_ids = service.protected_dlc_ids(owned)
    decision = plan_app_decision(
        appid=appid,
        game_name=name or None,
        offers=offers_raw,
        current_wishlist_account_ids=members,
        tolerance_cny=service.tolerance_cny,
        owned_appids=owned,
        protected_dlc=appid in protected_ids,
        currency_symbol=base_symbol(ctx),
    )
    min_price = decision.min_price_cny if decision else None
    target_ids = set(decision.target_account_ids) if decision else set()
    usable_prices = [o.price_cny for o in offers_raw if o.usable and o.price_cny is not None]
    lowest_price = round(min(usable_prices), 2) if usable_prices else None
    owned_by = sorted(
        {
            labels[g.account_id]
            for g in ctx.repos.library.list_games()
            if g.appid == appid and g.account_id in labels and not g.is_family_shared
        }
    )

    offers: List[Dict[str, Any]] = []
    for offer in sorted(offers_raw, key=lambda o: (o.account_label.lower(), o.account_id)):
        meta = accounts_meta.get(offer.account_id, {})
        usable = offer.usable
        offers.append(
            {
                "account_id": offer.account_id,
                "account_label": offer.account_label,
                "country": meta.get("country"),
                "wallet_currency": meta.get("currency"),
                "currency": offer.currency,
                "price_minor": offer.price_minor,
                "local_price": (
                    format_local_price(offer.currency, offer.price_minor)
                    if offer.available and offer.price_minor is not None
                    else None
                ),
                "price_cny": round(offer.price_cny, 2) if offer.price_cny is not None else None,
                "available": bool(offer.available),
                "price_missing": bool(offer.available and offer.price_cny is None),
                "is_lowest": bool(
                    usable
                    and lowest_price is not None
                    and offer.price_cny is not None
                    and abs(offer.price_cny - lowest_price) < 0.005
                ),
                "is_target": offer.account_id in target_ids,
                "in_wishlist": offer.account_id in members,
                "note": offer.note,
            }
        )

    quoted_ids = {o.account_id for o in offers_raw}
    missing_accounts = [accounts_meta[a.id] for a in accounts if a.id not in quoted_ids]
    quoted_at = max((q.quoted_at for q in quotes_all), default="")
    py_cfg = steampy_config(ctx)
    py_payload = None
    if py_cfg["enabled"]:
        # 显式刷新即时查询；自动检索（进入游戏页）在节流窗口内复用刚查到的结果，避免反复联网
        throttle = 0.0 if explicit_refresh else STEAMPY_AUTO_THROTTLE_SECONDS
        py_row = query_steampy_for_app(ctx, appid, throttle_seconds=throttle)
        py_ref, py_ref_baseline, py_ref_note = steampy_reference_price(
            ctx, offers_raw, {a.id: a.country_code for a in accounts}, lowest_price
        )
        py_payload = _steampy_payload(
            py_row,
            min_price=lowest_price,
            reference_price=py_ref,
            reference_baseline=py_ref_baseline,
            reference_note=py_ref_note,
            cny_rate=cny_per_base(ctx),
            ratio=float(py_cfg["low_price_ratio"]),
            token_configured=bool(py_cfg["token_ok"] or py_cfg["access_token_set"]),
        )
    return {
        "appid": appid,
        "name": name or f"App {appid}",
        "base": base_currency(ctx),
        "base_symbol": base_symbol(ctx),
        "is_owned": appid in owned,
        "is_unowned_dlc": appid in protected_ids,
        "owned_by": owned_by,
        "lowest_price_cny": lowest_price,
        "owned_price_text": format_base_price(base_symbol(ctx), lowest_price),
        "images": image_urls(appid),
        "store_url": f"{BASE_STORE}/app/{appid}/",
        "tolerance_cny": service.tolerance_cny,
        "has_quotes": bool(offers),
        "offers": offers,
        "missing_accounts": missing_accounts,
        "min_price_cny": round(min_price, 2) if min_price is not None else None,
        "target_accounts": [labels[i] for i in sorted(target_ids) if i in labels],
        "in_wishlist_accounts": [labels[i] for i in members],
        "in_any_wishlist": bool(members),
        "actions": [
            {"account_label": a.account_label, "action": a.action, "reason": a.reason}
            for a in (decision.actions if decision else [])
        ],
        "notes": list(decision.notes) if decision else [],
        "quoted_at": quoted_at,
        "refreshed": bool(refresh),
        "auto": bool(auto),
        "errors": errors,
        "steampy": py_payload,
        "steampy_config": py_cfg,
    }


def audit_actions_summary(actions: List[Tuple[str, str, str]]) -> str:
    """调试/测试辅助：把 (action, account, appid) 列表压成一句话。"""
    return "; ".join(f"{a}:{acc}:{app}" for a, acc, app in actions)
