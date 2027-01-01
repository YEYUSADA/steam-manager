"""SteamPY 价格批量同步：按配置开关、缓存策略把 CDK/代购/市场价写入本地数据库。

首次同步需要对每个 AppID 各发起 1 次 Steam appdetails（取 subid）+ 1 次 SteamPY 请求，
为避免 400+ 款游戏串行耗时过长，默认使用线程池并发（``steampy.max_workers``，默认 6）；
已缓存（默认 24 小时）的游戏不会重复请求。数据库读写只在主线程进行。
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

import httpx

from steam_manager.steampy.client import (
    DEFAULT_HEADERS,
    STEAMPY_BASE,
    SteamPyClient,
    SteamPyError,
    SteamPyPrice,
    fetch_sub_id,
)

logger = logging.getLogger(__name__)

STEAMPY_LAST_SYNC_KEY = "steampy_last_sync"
DEFAULT_WORKERS = 6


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


def _is_fresh_days(stamp: Any, *, days: float, now: datetime) -> bool:
    """subid 缓存是否在有效期内（days <= 0 表示每次都重新解析）。"""
    if days <= 0:
        return False
    parsed = _parse_ts(stamp)
    if parsed is None:
        return False
    return (now - parsed).total_seconds() < days * 86400


def _query_one(
    steam_py: SteamPyClient,
    client: httpx.Client,
    appid: int,
    *,
    sub_id: str,
    need_sub_id: bool,
    delay: float,
) -> Tuple[str, Optional[str], Optional[str], Any]:
    """在线程池中查询单个 AppID（只做 HTTP，不访问数据库）。

    Returns:
        ``(status, sub_id, error, price)``；status 为 ``found`` / ``not_found`` /
        ``no_package`` / ``failed``。``price`` 为 :class:`SteamPyPrice` 或 None。
    """
    try:
        if need_sub_id:
            fetched = fetch_sub_id(client, appid) or ""
            if not fetched:
                return "no_package", None, "", None
            sub_id = fetched
        try:
            price = steam_py.get_game_price(appid, sub_id)
        except SteamPyError as exc:
            return "failed", sub_id, str(exc), None
        if price.found:
            return "found", sub_id, "", price
        return "not_found", sub_id, "", price
    except Exception as exc:  # noqa: BLE001 - 单个游戏失败不影响整体
        return "failed", sub_id, str(exc), None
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
        force: True 时忽略价格缓存有效期，全部重新查询价格（subid 仍按 sub_cache_days 复用）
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
    sub_cache_days = float(ctx.config.get("steampy.sub_cache_days", 30) or 0)
    delay = max(0.0, float(ctx.config.get("steampy.delay_seconds", 0.25) or 0))
    timeout = float(ctx.config.get("http.timeout_seconds", 20.0) or 20.0)
    proxy = str(ctx.config.get("http.proxy", "") or "").strip() or None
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
    client = http_client or httpx.Client(
        timeout=timeout,
        proxy=proxy,
        follow_redirects=True,
        headers=DEFAULT_HEADERS,
        trust_env=proxy is None,
    )
    steam_py = SteamPyClient(client=client, base_url=STEAMPY_BASE)

    # 1) 先筛选待查询项（缓存命中的直接计数）
    pending: Dict[int, Tuple[str, bool, Optional[str]]] = {}
    done = 0
    try:
        for appid in ordered:
            if cancel_check:
                cancel_check()
            row = ctx.repos.steampy.get(appid)
            if (
                not force
                and row is not None
                and _is_fresh(row.get("fetched_at"), hours=cache_hours, now=current)
            ):
                report.from_cache += 1
                done += 1
                if on_progress:
                    on_progress(done, total, f"SteamPY 缓存命中 {appid}（{done}/{total}）")
                continue
            sub_id = str(row.get("sub_id") or "") if row else ""
            sub_checked_at = row.get("sub_checked_at") if row else None
            need_sub_id = (
                not sub_id
                or not _is_fresh_days(sub_checked_at, days=sub_cache_days, now=current)
            )
            pending[appid] = (sub_id, need_sub_id, sub_checked_at)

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
                    sub_id=sub_id,
                    need_sub_id=need_sub_id,
                    delay=delay,
                ): (appid, need_sub_id, sub_checked_at)
                for appid, (sub_id, need_sub_id, sub_checked_at) in pending.items()
            }
            for future in as_completed(futures):
                if cancel_check:
                    cancel_check()
                appid, need_sub_id, old_sub_checked_at = futures[future]
                status, sub_id, error, price = future.result()
                sub_checked_at = now_text if need_sub_id else (old_sub_checked_at or now_text)
                done += 1
                if status == "no_package":
                    report.not_found += 1
                    ctx.repos.steampy.upsert(
                        appid,
                        sub_id=None,
                        price_kind="subid",
                        found=False,
                        message="Steam 商店无可用购买选项（可能锁区 / 免费 / 未发售）",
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
                        sub_id=sub_id,
                        price_kind="subid",
                        key_price=price.key_price,
                        market_price=price.market_price,
                        dai_price=price.dai_price,
                        game_id=price.game_id,
                        found=True,
                        message="",
                        sub_checked_at=sub_checked_at,
                        fetched_at=now_text,
                    )
                    key_text = f"¥{price.key_price:.2f}" if price.key_price is not None else "-"
                    if on_progress:
                        on_progress(done, total, f"SteamPY {appid}：CDK {key_text}（{done}/{total}）")
                else:
                    report.not_found += 1
                    message = (price.message if isinstance(price, SteamPyPrice) else "") or "SteamPY 暂未录入该游戏"
                    ctx.repos.steampy.upsert(
                        appid,
                        sub_id=sub_id,
                        price_kind="subid",
                        found=False,
                        message=message,
                        sub_checked_at=sub_checked_at,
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
