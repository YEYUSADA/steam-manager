"""SteamPY 价格批量同步：按配置开关、缓存策略把 CDK/代购/余额购价写入本地数据库。

与 PYTools 插件行为一致：先从 Steam 商店页解析**全部** subid / bundleid 并缓存，
再逐一查询 SteamPY ``getGame``，取最低有效 CDK 价（0.10 占位值不算真实 CDK）。
默认 4 线程并发（过高的并发会触发 Steam 商店接口超时），失败项不写缓存以便下次重试。
数据库读写只在主线程进行。
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

from steam_manager.steam_api.proxy import resolve_proxy
from steam_manager.steampy.client import (
    DEFAULT_HEADERS,
    MATURE_COOKIES,
    STEAMPY_BASE,
    PurchaseOption,
    SteamPyClient,
    SteamPyError,
    SteamPyPrice,
    fetch_purchase_options,
    options_from_json,
    options_to_json,
    quotes_to_json,
)

logger = logging.getLogger(__name__)

STEAMPY_LAST_SYNC_KEY = "steampy_last_sync"
DEFAULT_WORKERS = 4


@dataclass
class SteampySyncReport:
    """一次 SteamPY 价格同步的统计。"""

    enabled: bool = False
    total: int = 0
    queried: int = 0
    from_cache: int = 0
    found: int = 0
    not_found: int = 0
    failed: int = 0

    def as_dict(self) -> Dict[str, Any]:
        """可 JSON 序列化的统计字典。"""
        return asdict(self)


def _parse_ts(value: Any) -> Optional[datetime]:
    """解析数据库中的 ISO 时间字符串（失败返回 None）。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _is_fresh(stamp: Any, *, hours: float, now: datetime) -> bool:
    """时间戳是否仍在有效期内（hours <= 0 表示不缓存，每次都重新查询）。"""
    if hours <= 0:
        return False
    parsed = _parse_ts(stamp)
    if parsed is None:
        return False
    return (now - parsed).total_seconds() < hours * 3600


def _make_http_client(*, timeout: float, proxy: Optional[str]) -> httpx.Client:
    """构造访问 Steam 商店页与 SteamPY 的 HTTP 客户端。"""
    return httpx.Client(
        timeout=timeout,
        proxy=proxy,
        follow_redirects=True,
        headers=DEFAULT_HEADERS,
        cookies=MATURE_COOKIES,
        trust_env=proxy is None,
    )


def _query_one(
    steam_py: SteamPyClient,
    client: httpx.Client,
    appid: int,
    *,
    options: List[PurchaseOption],
    need_options: bool,
    delay: float,
    cancel_check: Optional[Callable[[], None]] = None,
) -> Tuple[str, List[PurchaseOption], str, Any]:
    """在线程池中查询单个 AppID（只做 HTTP，不访问数据库）。

    Returns:
        ``(status, options, error, price)``；status 为 ``found`` / ``not_found`` /
        ``no_package`` / ``failed``。``price`` 为 :class:`SteamPyPrice` 或 None。
    """
    try:
        if cancel_check:
            cancel_check()
        current_options = options
        if need_options or not current_options:
            # 商店页偶发超时，最多补试 1 次（更换 cc/us 回退）；区分“无购买选项”和“网络失败”
            fetch_error = ""
            for _ in range(2):
                try:
                    current_options = fetch_purchase_options(client, appid)
                    if current_options:
                        break
                except Exception as exc:  # noqa: BLE001 - 记录最后一次错误
                    fetch_error = str(exc)
            if not current_options:
                if fetch_error:
                    return "failed", [], fetch_error, None
                return "no_package", [], "", None
        if cancel_check:
            cancel_check()

        def _on_option(_option: PurchaseOption, _price: SteamPyPrice) -> None:
            if cancel_check:
                cancel_check()

        try:
            price = steam_py.get_best_price(appid, current_options, on_option=_on_option)
        except SteamPyError as exc:
            return "failed", current_options, str(exc), None
        if price.found:
            return "found", current_options, "", price
        if price.error:
            return "failed", current_options, price.message, None
        return "not_found", current_options, "", price
    except Exception as exc:  # noqa: BLE001 - 单个游戏失败不影响整体
        return "failed", options, str(exc), None
    finally:
        if delay > 0:
            time.sleep(delay)


def sync_steampy_prices(
    ctx: Any,
    appids: Sequence[int],
    *,
    force: bool = False,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    cancel_check: Optional[Callable[[], None]] = None,
    http_client: Optional[httpx.Client] = None,
    now: Optional[datetime] = None,
) -> SteampySyncReport:
    """为给定 AppID 同步 SteamPY 价格（受 ``steampy.enabled`` / 缓存时长控制）。

    Args:
        ctx: 应用上下文（使用 config / repos / settings）
        appids: 需要同步的 AppID 序列
        force: True 时忽略价格缓存有效期，全部重新查询价格（已缓存的购买选项可直接复用）
        on_progress: 进度回调 ``(done, total, message)``
        cancel_check: 任务取消检查（抛出异常即中止）
        http_client: 注入的 httpx.Client（测试用；提供后不自动关闭，默认单线程避免 Mock 竞态）
        now: 当前时间（测试用）

    Returns:
        SteampySyncReport 统计。
    """
    ordered = list(dict.fromkeys(int(a) for a in appids if a))
    report = SteampySyncReport(enabled=bool(ctx.config.get("steampy.enabled", True)), total=len(ordered))
    if not report.enabled or not ordered:
        return report

    cache_hours = float(ctx.config.get("steampy.cache_hours", 24) or 0)
    delay = max(0.0, float(ctx.config.get("steampy.delay_seconds", 0.25) or 0))
    timeout = float(ctx.config.get("http.timeout_seconds", 20.0) or 20.0)
    proxy = resolve_proxy(ctx.config)
    raw_workers = ctx.config.get("steampy.max_workers", None)
    try:
        workers = int(raw_workers) if raw_workers else (1 if http_client is not None else DEFAULT_WORKERS)
    except (TypeError, ValueError):
        workers = 1 if http_client is not None else DEFAULT_WORKERS
    workers = max(1, min(workers, 16))
    current = now or datetime.now()
    now_text = current.replace(microsecond=0).isoformat(sep=" ")
    total = len(ordered)

    owns_client = http_client is None
    client = http_client or _make_http_client(timeout=timeout, proxy=proxy)
    # 优先使用配置令牌；否则从本机浏览器 Local Storage 自动发现并验证（无需用户手填）
    from steam_manager.steampy.browser_token import get_access_token

    access_token, token_source = get_access_token(ctx.config, proxy=proxy, force=False)
    try:
        ctx.repos.settings.set_json(
            "steampy_token_status",
            {"ok": bool(access_token), "source": token_source, "checked_at": now_text},
        )
    except Exception:  # noqa: BLE001 - 状态写入失败不影响价格同步
        pass
    steam_py = SteamPyClient(
        client=client,
        base_url=STEAMPY_BASE,
        access_token=access_token,
    )

    # 1) 先筛选待查询项（缓存命中的直接计数）
    pending: Dict[int, Tuple[List[PurchaseOption], bool]] = {}
    done = 0
    try:
        for appid in ordered:
            if cancel_check:
                cancel_check()
            row = ctx.repos.steampy.get(appid)
            if (
                not force
                and row is not None
                and bool(row.get("found"))
                and _is_fresh(row.get("fetched_at"), hours=cache_hours, now=current)
            ):
                report.from_cache += 1
                done += 1
                if on_progress:
                    on_progress(done, total, f"SteamPY 缓存命中 {appid}（{done}/{total}）")
                continue
            options = options_from_json(row.get("options_json") if row else None)
            pending[appid] = (options, not options)

        if not pending:
            return report

        # 2) 并发查询待处理项；数据库写入统一在 as_completed 循环（主线程）完成
        report.queried = len(pending)
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="steampy")
        try:
            futures = {
                executor.submit(
                    _query_one,
                    steam_py,
                    client,
                    appid,
                    options=options,
                    need_options=need_options,
                    delay=delay,
                    cancel_check=cancel_check,
                ): appid
                for appid, (options, need_options) in pending.items()
            }
            for future in as_completed(futures):
                if cancel_check:
                    cancel_check()
                appid = futures[future]
                status, options, error, price = future.result()
                done += 1
                if isinstance(price, SteamPyPrice) and price.auth_expired:
                    # SteamPY 判定令牌已失效：清空内存缓存，用户重新登录后下次同步即可自动取到新令牌
                    from steam_manager.steampy.browser_token import clear_access_token_cache

                    clear_access_token_cache()
                options_json = options_to_json(options)
                if status == "no_package":
                    report.not_found += 1
                    ctx.repos.steampy.upsert(
                        appid,
                        sub_id=None,
                        price_kind="subid",
                        found=False,
                        message="Steam 商店无可用购买选项（可能锁区 / 免费 / 未发售）",
                        options_json=options_json,
                        sub_checked_at=now_text,
                        fetched_at=now_text,
                    )
                    if on_progress:
                        on_progress(done, total, f"SteamPY 跳过 {appid}：Steam 商店无可用购买选项（{done}/{total}）")
                elif status == "failed":
                    report.failed += 1
                    logger.info("查询 AppID %s 的 SteamPY 价格失败：%s", appid, error)
                    if on_progress:
                        on_progress(done, total, f"SteamPY 查询 {appid} 失败：{error}（{done}/{total}）")
                elif status == "found" and isinstance(price, SteamPyPrice):
                    report.found += 1
                    ctx.repos.steampy.upsert(
                        appid,
                        sub_id=price.sub_id,
                        price_kind=price.price_kind,
                        key_price=price.key_price,
                        market_price=price.market_price,
                        dai_price=price.dai_price,
                        game_id=price.game_id,
                        found=True,
                        message=price.message,
                        options_json=options_json,
                        quotes_json=quotes_to_json(price.quotes),
                        sub_checked_at=now_text,
                        fetched_at=now_text,
                    )
                    key_text = (
                        f"CDK ¥{price.key_price:.2f}" if price.key_price is not None
                        else (price.quotes_message or "无在售 CDK 报价")
                    )
                    if on_progress:
                        on_progress(
                            done, total,
                            f"SteamPY {appid}（{price.options_checked}/{price.options_total} 选项）：{key_text}（{done}/{total}）",
                        )
                else:
                    report.not_found += 1
                    message = (price.message if isinstance(price, SteamPyPrice) else "") or "SteamPY 暂未录入该游戏"
                    ctx.repos.steampy.upsert(
                        appid,
                        sub_id=price.sub_id if isinstance(price, SteamPyPrice) else None,
                        price_kind=price.price_kind if isinstance(price, SteamPyPrice) else "subid",
                        found=False,
                        message=message,
                        options_json=options_json,
                        sub_checked_at=now_text,
                        fetched_at=now_text,
                    )
                    if on_progress:
                        on_progress(done, total, f"SteamPY 未录入 {appid}（{done}/{total}）")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
    finally:
        if owns_client:
            client.close()
        if report.queried or report.from_cache:
            try:
                ctx.repos.settings.set(
                    STEAMPY_LAST_SYNC_KEY,
                    json.dumps({"at": now_text, **report.as_dict()}, ensure_ascii=False),
                )
            except Exception as exc:  # noqa: BLE001 - 统计写入失败不影响任务
                logger.debug("写入 SteamPY 同步统计失败：%s", exc)
    return report
