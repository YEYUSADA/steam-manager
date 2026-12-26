"""功能一编排层：同步（扫描 → 补探测 → 比价 → 执行）与离线报告。

``sync`` 的账号参与规则：
- 只有本轮成功扫描的账号（``summary.scanned``）参与比价与调度，避免用陈旧的
  成员表/报价对失败或私密账号做误删；
- 被跳过的账号会在结果中原样带出原因，供 CLI 告警展示。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set

from steam_manager.config import Config
from steam_manager.steam_api.currencies import CURRENCY_SYMBOLS
from steam_manager.storage.dao import Repositories
from steam_manager.storage.models import Account, PriceQuote
from steam_manager.wishlist.comparator import (
    AccountOffer,
    AppDecision,
    flatten_actions,
    plan_app_decision,
)
from steam_manager.wishlist.executor import ExecutionReport, WishlistExecutor
from steam_manager.wishlist.scanner import ScanSummary, WishlistScanner


@dataclass
class AppReport:
    """报告视图：某游戏的全部报价 + 决策。"""

    appid: int
    game_name: Optional[str]
    decision: AppDecision
    offers: List[AccountOffer]


@dataclass
class SyncOutcome:
    """一次 ``wishlist sync`` 的完整结果。"""

    decisions: List[AppDecision] = field(default_factory=list)
    execution: Optional[ExecutionReport] = None
    scan: ScanSummary = field(default_factory=ScanSummary)
    probed_quotes: int = 0
    repriced_quotes: int = 0
    tolerance_cny: float = 1.0


class WishlistService:
    """愿望单业务的对外入口。"""

    def __init__(
        self,
        *,
        config: Config,
        repos: Repositories,
        scanner: WishlistScanner,
        executor: WishlistExecutor,
    ) -> None:
        """初始化。

        Args:
            config: 全局配置
            repos: 数据访问聚合
            scanner: 愿望单扫描器
            executor: 愿望单增删执行器
        """
        self.config = config
        self.repos = repos
        self.scanner = scanner
        self.executor = executor

    # ------------------------------------------------------------------ 配置
    @property
    def tolerance_cny(self) -> float:
        """允许差价（基准货币单位），来自 ``wishlist.price_tolerance_cny``。"""
        return float(self.config.get("wishlist.price_tolerance_cny", 1.00))

    @property
    def base_currency(self) -> str:
        """当前汇率基准货币（默认 CNY）。"""
        return str(self.config.get("exchange.base_currency", "CNY")).upper()

    @property
    def probe_missing(self) -> bool:
        """是否为愿望单中缺失该游戏的账号补探测报价。"""
        return bool(self.config.get("wishlist.probe_missing_accounts", True))

    # ------------------------------------------------------------------ 同步
    def sync(
        self,
        *,
        dry_run: bool = False,
        account_labels: Optional[Sequence[str]] = None,
        force_rates: bool = False,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> SyncOutcome:
        """执行一次完整的同步与调度。

        Args:
            dry_run: True 时只生成计划并展示，不调用增删接口
            account_labels: 仅处理指定 label 的账号（None 表示全部启用账号）
            force_rates: 忽略今日汇率缓存，强制重新抓取

        Returns:
            SyncOutcome。

        Raises:
            ValueError: 指定了不存在的账号 label。
        """
        accounts = self.repos.accounts.list_all(enabled_only=True)
        if account_labels:
            wanted = {label.strip() for label in account_labels if label.strip()}
            known = {a.label for a in accounts}
            unknown = wanted - known
            if unknown:
                raise ValueError(
                    f"未知或已停用的账号: {', '.join(sorted(unknown))}；可用账号: {', '.join(sorted(known)) or '无'}"
                )
            accounts = [a for a in accounts if a.label in wanted]

        # 汇率：每日一次；force_rates 时强制刷新（刷新失败的降级在 ExchangeRateService 内部完成）
        if force_rates:
            currencies = {a.wallet_currency for a in accounts if a.wallet_currency}
            self.scanner.rates.refresh_daily(currencies, force=True)

        # 已有报价（含此前探测缓存）的 CNY 金额按最新汇率重算，避免汇率更新后仍用旧折算值比价
        repriced = self.reprice_quotes()

        if cancel_check:
            cancel_check()

        # 0) 刷新“已拥有游戏 → DLC”元数据目录（用于清理愿望单时保护未拥有的 DLC）
        owned = self.owned_appids()
        self._refresh_dlc_catalog(owned, cancel_check=cancel_check)

        # 1) 扫描愿望单 + 地区报价
        scan = self.scanner.scan_accounts(accounts, cancel_check=cancel_check)
        participating = [a for a in accounts if a.label in set(scan.scanned)]

        # 2) 游戏全集 = 参与账号当前愿望单的并集
        members = self._members_for(participating)
        appids: Set[int] = set(members)

        # 3) 为缺失账号补探测报价（发现更便宜地区 → 触发 add）
        probed = 0
        if self.probe_missing and appids and participating:
            probed = self.scanner.probe_missing(participating, sorted(appids), cancel_check=cancel_check)

        # 4) 比价并生成调度动作
        decisions = self._decide(participating, members)
        actions = flatten_actions(decisions)

        # 5) 执行（或 dry-run）
        if cancel_check:
            cancel_check()
        execution = self.executor.execute(actions, dry_run=dry_run, cancel_check=cancel_check)
        return SyncOutcome(
            decisions=decisions,
            execution=execution,
            scan=scan,
            probed_quotes=probed,
            repriced_quotes=repriced,
            tolerance_cny=self.tolerance_cny,
        )

    def owned_appids(self) -> Set[int]:
        """返回所有启用账号“直接拥有”的 AppID 集合（家庭共享不算实际拥有）。"""
        enabled = {a.id for a in self.repos.accounts.list_all(enabled_only=True)}
        return {
            int(game.appid)
            for game in self.repos.library.list_games()
            if game.account_id in enabled and not game.is_family_shared
        }

    def is_protected_dlc(self, appid: int, owned: Optional[Set[int]] = None) -> bool:
        """判断某愿望单条目是否为「已拥有基础游戏但未实际拥有」的 DLC。

        只有同时满足以下条件才保护：
        - appid 本身不在直接拥有集合里；
        - 本地 app_meta 缓存标明它是某个已直接拥有基础游戏的 DLC。
        """
        owned = owned if owned is not None else self.owned_appids()
        if appid in owned:
            return False
        meta = self.repos.app_meta.get(appid)
        if meta and meta["app_type"] == "dlc" and meta["fullgame_appid"] in owned:
            return True
        parent = self.repos.app_meta.dlc_fullgame_map().get(appid)
        return parent is not None and parent in owned

    def _refresh_dlc_catalog(
        self, owned: Set[int], *, cancel_check: Optional[Callable[[], None]] = None
    ) -> None:
        """按已拥有基础游戏查询其 DLC 清单并缓存（失败仅告警，不中断同步）。"""
        stale = self.repos.app_meta.stale_appids(owned) if owned else []
        for appid in stale:
            if cancel_check:
                cancel_check()
            try:
                meta = self.scanner.store_api.get_app_meta(appid)
            except Exception as exc:  # noqa: BLE001 - 单个游戏元数据失败不影响整体
                self.scanner._warn(f"查询 AppID {appid} 的 DLC 元数据失败：{exc}")
                continue
            self.repos.app_meta.upsert(
                appid,
                app_type=meta.app_type,
                fullgame_appid=meta.fullgame_appid,
                dlc_appids=meta.dlc_appids,
            )
            for dlc in meta.dlc_appids:
                self.repos.app_meta.upsert(dlc, app_type="dlc", fullgame_appid=appid)

    def reprice_quotes(self) -> int:
        """用当前汇率重算数据库内全部可用报价的 ``price_cny``。

        报价的本地价格（``price_minor`` / ``currency``）不变，只是折算汇率可能已更新
        （尤其是此前探测缓存下来的报价），不重算会让比价仍使用旧汇率的结果。

        Returns:
            被更新的报价条数。
        """
        updates = []
        for quote in self.repos.wishlist.list_quotes():
            if (
                not quote.is_available
                or quote.price_minor is None
                or quote.price_minor <= 0
                or not quote.currency
            ):
                continue
            new_cny = self.scanner.rates.convert_to_cny(quote.price_minor, quote.currency)
            if new_cny is None:
                continue
            if quote.price_cny is None or abs(new_cny - quote.price_cny) > 0.005:
                updates.append((quote.account_id, quote.appid, new_cny))
        if updates:
            self.repos.wishlist.update_price_cny(updates)
        return len(updates)

    # ------------------------------------------------------------------ 报告
    def build_report(self) -> List[AppReport]:
        """基于数据库现状离线生成报告（不发起网络请求）。

        以启用账号当前愿望单的并集为范围；已停用账号的愿望单与报价不参与。
        """
        accounts = self.repos.accounts.list_all(enabled_only=True)
        members = self._members_for(accounts)
        decisions = {d.appid: d for d in self._decide(accounts, members)}
        quotes_by_appid = self.repos.wishlist.quotes_by_appid()
        labels = {a.id: a.label for a in accounts}
        names = self._names_by_appid()

        reports: List[AppReport] = []
        for appid in sorted(members):
            offers = [
                self._offer(labels[q.account_id], q)
                for q in quotes_by_appid.get(appid, [])
                if q.account_id in labels
            ]
            reports.append(
                AppReport(
                    appid=appid,
                    game_name=names.get(appid),
                    decision=decisions[appid],
                    offers=offers,
                )
            )
        return reports

    # ------------------------------------------------------------------ 内部
    def _members_for(self, accounts: Sequence[Account]) -> Dict[int, List[int]]:
        """返回参与账号的 ``{appid: [account_id...]}`` 成员映射。"""
        allowed = {a.id for a in accounts}
        result: Dict[int, List[int]] = {}
        for appid, ids in self.repos.wishlist.wishlist_accounts_by_appid().items():
            kept = [aid for aid in ids if aid in allowed]
            if kept:
                result[appid] = kept
        return result

    def _names_by_appid(self) -> Dict[int, str]:
        """从本地愿望单记录汇总 AppID → 游戏名。"""
        names: Dict[int, str] = {}
        for item in self.repos.wishlist.list_wishlist():
            if item.name and item.appid not in names:
                names[item.appid] = item.name
        return names

    def _decide(self, accounts: Sequence[Account], members: Dict[int, List[int]]) -> List[AppDecision]:
        """对所有成员游戏计算决策。"""
        if not members:
            return []
        labels = {a.id: a.label for a in accounts}
        quotes_by_appid = self.repos.wishlist.quotes_by_appid()
        names = self._names_by_appid()
        owned = self.owned_appids()
        decisions: List[AppDecision] = []
        for appid in sorted(members):
            offers = [
                self._offer(labels[q.account_id], q)
                for q in quotes_by_appid.get(appid, [])
                if q.account_id in labels
            ]
            decisions.append(
                plan_app_decision(
                    appid=appid,
                    game_name=names.get(appid),
                    offers=offers,
                    current_wishlist_account_ids=members.get(appid, []),
                    tolerance_cny=self.tolerance_cny,
                    owned_appids=owned,
                    protected_dlc=self.is_protected_dlc(appid, owned),
                    currency_symbol=CURRENCY_SYMBOLS.get(self.base_currency, self.base_currency + " "),
                )
            )
        return decisions

    @staticmethod
    def _offer(label: str, quote: PriceQuote) -> AccountOffer:
        """把数据库报价转为比价器输入，并生成不可用原因说明。"""
        if not quote.is_available:
            note = "地区锁区/不可售"
        elif quote.price_cny is None:
            note = "缺少汇率，无法折算"
        else:
            note = ""
        return AccountOffer(
            account_id=quote.account_id,
            account_label=label,
            appid=quote.appid,
            price_cny=quote.price_cny,
            available=quote.is_available,
            currency=quote.currency,
            price_minor=quote.price_minor,
            note=note,
        )
