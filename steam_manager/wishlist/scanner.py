"""愿望单扫描器：抓取公开愿望单 + 各账号钱包地区报价 → 写入 wishlist_items / price_quotes。

边界处理：
- 账号未配置钱包地区：告警并跳过该账号；
- 愿望单私密：告警并跳过，不中断其他账号（可选增强：浏览器登录后导出 Cookie 也
  无法读取私密愿望单的“成员列表”，公开接口的设计如此）；
- 接口失败/分页不完整：跳过该账号且**不修改**其本地成员表，避免误删；
- 锁区/不可售：写入 ``is_available=False`` 的报价，由比价器视为“不可用”；
- 汇率缺失：报价保留但 ``price_cny=None``，比价时同样视为不可用并保持原状。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from steam_manager.steam_api.endpoints import PriceInfo, StoreApi
from steam_manager.steam_api.errors import (
    SteamError,
    SteamPrivateWishlistError,
)
from steam_manager.steam_api.exchange import ExchangeRateService
from steam_manager.storage.dao import Repositories
from steam_manager.storage.db import now_iso
from steam_manager.storage.models import Account, PriceQuote, WishlistItem

logger = logging.getLogger(__name__)


@dataclass
class ScanSummary:
    """一次扫描的结果摘要。"""

    scanned: List[str] = field(default_factory=list)          # 成功扫描的账号 label
    skipped: List[Tuple[str, str]] = field(default_factory=list)  # (label, 原因)
    item_counts: Dict[str, int] = field(default_factory=dict)  # label → 愿望单条数


class WishlistScanner:
    """愿望单与地区报价采集器。"""

    def __init__(
        self,
        *,
        repos: Repositories,
        store_api: StoreApi,
        rates: ExchangeRateService,
        warn: Optional[Callable[[str], None]] = None,
    ) -> None:
        """初始化。

        Args:
            repos: 数据访问聚合
            store_api: 公开商店接口（已带限速重试）
            rates: 汇率服务
            warn: 告警输出回调
        """
        self.repos = repos
        self.store_api = store_api
        self.rates = rates
        self._warn = warn or (lambda msg: logger.warning(msg))

    # ------------------------------------------------------------------ 扫描
    def scan_accounts(
        self,
        accounts: Sequence[Account],
        *,
        cancel_check: Optional[Callable[[], None]] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
    ) -> ScanSummary:
        """扫描一批账号的愿望单与报价。

        单个账号失败只跳过该账号，不影响其余账号。
        """
        summary = ScanSummary()
        # 先刷新一轮账号钱包货币的汇率，避免逐条报价时重复触发懒加载
        currencies = {a.wallet_currency for a in accounts if a.wallet_currency}
        self.rates.refresh_daily(currencies)

        total = len(accounts)
        for index, account in enumerate(accounts, start=1):
            if cancel_check:
                cancel_check()
            if on_progress:
                on_progress(index - 1, total, f"扫描账号 [{account.label}] 的愿望单与各区报价（{index}/{total}）…")
            if not account.country_code:
                reason = "未配置钱包地区（wallet_country），跳过该账号"
                summary.skipped.append((account.label, reason))
                self._warn(f"[{account.label}] {reason}")
                if on_progress:
                    on_progress(index, total, f"[{account.label}] 跳过：未配置钱包地区")
                continue
            try:
                entries = self.store_api.get_wishlist(account.steam_id64)
            except SteamPrivateWishlistError as exc:
                reason = f"愿望单私密，公开接口无法扫描：{exc}"
                summary.skipped.append((account.label, reason))
                self._warn(f"[{account.label}] {reason}")
                if on_progress:
                    on_progress(index, total, f"[{account.label}] 跳过：愿望单私密")
                continue
            except SteamError as exc:
                reason = f"获取愿望单失败，跳过该账号（不改动本地数据）：{exc}"
                summary.skipped.append((account.label, reason))
                self._warn(f"[{account.label}] {reason}")
                if on_progress:
                    on_progress(index, total, f"[{account.label}] 跳过：获取愿望单失败")
                continue

            if not entries:
                # 公开但为空：成员表清空是正确结果
                self.repos.wishlist.replace_wishlist(account.id, [])
                summary.scanned.append(account.label)
                summary.item_counts[account.label] = 0
                if on_progress:
                    on_progress(index, total, f"[{account.label}] 愿望单为空")
                continue

            appids = [entry.appid for entry in entries]
            try:
                prices = self.store_api.get_prices_bulk(
                    appids, account.country_code, default_currency=account.wallet_currency
                )
            except SteamError as exc:
                reason = f"获取地区报价失败，跳过该账号（不改动本地数据）：{exc}"
                summary.skipped.append((account.label, reason))
                self._warn(f"[{account.label}] {reason}")
                if on_progress:
                    on_progress(index, total, f"[{account.label}] 跳过：获取地区报价失败")
                continue

            ts = now_iso()
            items: List[WishlistItem] = []
            quotes: List[PriceQuote] = []
            for entry in entries:
                info = prices.get(entry.appid)
                name = entry.name or (info.name if info else None) or f"App {entry.appid}"
                items.append(
                    WishlistItem(
                        account_id=account.id,
                        appid=entry.appid,
                        name=name,
                        priority=entry.priority,
                        added_at=entry.added_at,
                        scanned_at=ts,
                    )
                )
                quotes.append(self._build_quote(account, entry.appid, info, source="wishlist_scan", ts=ts))

            # 成员表整体替换 + 报价 upsert，放在同一逻辑步骤里
            self.repos.wishlist.replace_wishlist(account.id, items)
            self.repos.wishlist.upsert_quotes(quotes)
            summary.scanned.append(account.label)
            summary.item_counts[account.label] = len(items)
            if on_progress:
                on_progress(index, total, f"[{account.label}] 完成：愿望单 {len(items)} 条，报价 {len(items)} 条")

        return summary

    # ------------------------------------------------------------------ 补探测
    def probe_missing(
        self,
        accounts: Sequence[Account],
        appids: Sequence[int],
        *,
        cancel_check: Optional[Callable[[], None]] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
    ) -> int:
        """为“愿望单里没有该游戏”的账号补充探测报价（用于发现更便宜地区）。

        只对尚无报价记录的 (account, appid) 发起请求；按账号批量调用
        ``IStoreBrowseService``，每个账号的缺失列表一次（或几批）请求完成。

        Args:
            accounts: 参与探测的账号（应已过滤为 enabled 且配置了钱包地区）
            appids: 需要报价的全集 AppID

        Returns:
            新写入的报价条数。
        """
        unique_appids = sorted({int(a) for a in appids})
        if not unique_appids or not accounts:
            return 0
        existing = self.repos.wishlist.quotes_by_appid()
        quoted_pairs: Set[Tuple[int, int]] = {
            (q.appid, q.account_id) for quotes in existing.values() for q in quotes
        }
        ts = now_iso()
        written = 0
        total = len(accounts)
        for index, account in enumerate(accounts, start=1):
            if cancel_check:
                cancel_check()
            if on_progress:
                on_progress(index - 1, total, f"补探测 [{account.label}] 的缺失地区报价（{index}/{total}）…")
            country = account.country_code
            if not country:
                continue
            missing = [appid for appid in unique_appids if (appid, account.id) not in quoted_pairs]
            if not missing:
                continue
            logger.info(
                "[%s] 补充探测 %d 个缺失报价（地区 %s）…", account.label, len(missing), country
            )
            try:
                prices = self.store_api.get_prices_bulk(
                    missing, country, default_currency=account.wallet_currency
                )
            except SteamError as exc:
                self._warn(f"[{account.label}] 补充探测报价失败（不影响已扫描数据）：{exc}")
                if on_progress:
                    on_progress(index, total, f"[{account.label}] 补探测失败")
                continue
            quotes = [
                self._build_quote(account, appid, prices.get(appid), source="probe", ts=ts)
                for appid in missing
            ]
            self.repos.wishlist.upsert_quotes(quotes)
            written += len(quotes)
            logger.info("[%s] 补充探测完成：写入 %d 条报价", account.label, len(quotes))
            if on_progress:
                on_progress(index, total, f"[{account.label}] 补探测写入 {len(quotes)} 条报价")
        return written

    # ------------------------------------------------------------------ 报价构造
    def _build_quote(
        self,
        account: Account,
        appid: int,
        info: Optional[PriceInfo],
        *,
        source: str,
        ts: str,
    ) -> PriceQuote:
        """把接口返回的 PriceInfo 转为入库的 PriceQuote（含 CNY 折算）。

        规则：
        - info 缺失或 available=False → is_available=False（锁区/不可售），不参与比价；
        - 免费游戏（price_minor == 0）→ price_cny=0，无需汇率；
        - 有价格时按 Steam 返回的货币折算（若账号钱包货币与之不同，以实际标价货币为准）。
        """
        country = account.country_code
        if info is None or not info.available:
            return PriceQuote(
                account_id=account.id,
                appid=appid,
                currency=info.currency if info else None,
                is_available=False,
                country=country,
                source=source,
                quoted_at=ts,
            )
        if info.price_minor is None:
            return PriceQuote(
                account_id=account.id,
                appid=appid,
                currency=info.currency,
                is_available=False,
                country=country,
                source=source,
                quoted_at=ts,
            )
        if info.price_minor == 0:
            return PriceQuote(
                account_id=account.id,
                appid=appid,
                price_minor=0,
                currency=(info.currency or account.wallet_currency or None),
                price_cny=0.0,
                is_available=True,
                country=country,
                source=source,
                quoted_at=ts,
            )
        currency = (info.currency or "").upper() or None
        if currency is None:
            # 有价格却没有货币代码属于异常响应，按不可用处理以免错误折算
            return PriceQuote(
                account_id=account.id,
                appid=appid,
                price_minor=info.price_minor,
                is_available=False,
                country=country,
                source=source,
                quoted_at=ts,
            )
        if account.wallet_currency and currency != account.wallet_currency:
            logger.debug(
                "账号 %s 钱包货币 %s 与实际标价货币 %s 不一致，按实际标价货币折算",
                account.label,
                account.wallet_currency,
                currency,
            )
        price_cny = self.rates.convert_to_cny(info.price_minor, currency)
        return PriceQuote(
            account_id=account.id,
            appid=appid,
            price_minor=info.price_minor,
            currency=currency,
            price_cny=price_cny,
            is_available=True,
            country=country,
            source=source,
            quoted_at=ts,
        )
