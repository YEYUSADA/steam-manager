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
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> SyncOutcome:
        """执行一次完整的同步与调度。

        Args:
            dry_run: True 时只生成计划并展示，不调用增删接口
            account_labels: 仅处理指定 label 的账号（None 表示全部启用账号）
            force_rates: 忽略今日汇率缓存，强制重新抓取
            cancel_check: 协作式取消检查回调（任务队列终止）
            on_progress: 进度回调 ``(percent, text)``，用于任务队列实时展示

        Returns:
            SyncOutcome。

        Raises:
            ValueError: 指定了不存在的账号 label。
        """
        def report(percent: int, text: str) -> None:
            if on_progress is not None:
                on_progress(max(0, min(100, int(percent))), text)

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
        currencies = {a.wallet_currency for a in accounts if a.wallet_currency}
        if force_rates:
            report(6, "刷新今日汇率…")
            self.scanner.rates.refresh_daily(currencies, force=True)
        else:
            self.scanner.rates.refresh_daily(currencies)

        # 已有报价（含此前探测缓存）的折算金额按最新汇率重算，避免汇率更新后仍用旧折算值比价
        report(12, "按最新汇率重算历史报价…")
        repriced = self.reprice_quotes()

        if cancel_check:
            cancel_check()

        # 1) 扫描愿望单 + 地区报价（逐账号上报进度）
        def scan_progress(done: int, total: int, message: str) -> None:
            percent = 15 + (int(40 * done / max(1, total)))
            report(percent, message)

        scan = self.scanner.scan_accounts(
            accounts, cancel_check=cancel_check, on_progress=scan_progress
        )
        participating = [a for a in accounts if a.label in set(scan.scanned)]

        # 2) 游戏全集 = 参与账号当前愿望单的并集
        members = self._members_for(participating)
        appids: Set[int] = set(members)

        # 2.5) 仅对“愿望单中的非已拥有游戏”批量刷新类型/父游戏元数据，用于保护未拥有的 DLC
        owned = self.owned_appids()
        candidate_appids = sorted(a for a in appids if a not in owned)
        if candidate_appids:
            report(58, f"识别愿望单中的 DLC（共 {len(candidate_appids)} 个候选）…")
            self._refresh_dlc_catalog(candidate_appids, cancel_check=cancel_check)

        # 3) 为缺失账号补探测报价（发现更便宜地区 → 触发 add）
        def probe_progress(done: int, total: int, message: str) -> None:
            report(60 + int(20 * done / max(1, total)), message)

        probed = 0
        if self.probe_missing and appids and participating:
            probed = self.scanner.probe_missing(
                participating,
                sorted(appids),
                cancel_check=cancel_check,
                on_progress=probe_progress,
            )

        # 4) 比价并生成调度动作
        report(80, "生成比价与愿望单调度决策…")
        decisions = self._decide(participating, members)
        actions = flatten_actions(decisions)

        # 5) 执行（或 dry-run）
        if cancel_check:
            cancel_check()
        report(84, "执行愿望单增删…" if not dry_run else "生成预览计划…")

        def exec_progress(done: int, total: int, message: str) -> None:
            report(84 + int(6 * done / max(1, total)), message)

        execution = self.executor.execute(
            actions, dry_run=dry_run, cancel_check=cancel_check, on_progress=exec_progress
        )
        report(92, "同步完成")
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

    def protected_dlc_ids(self, owned: Optional[Set[int]] = None) -> Set[int]:
        """返回「已拥有基础游戏、但自身未实际拥有」的子内容 AppID 集合（只读本地缓存）。"""
        owned = owned if owned is not None else self.owned_appids()
        if not owned:
            return set()
        return {appid for appid in self.repos.app_meta.children_of(owned) if appid not in owned}

    def is_protected_dlc(
        self, appid: int, owned: Optional[Set[int]] = None, protected_ids: Optional[Set[int]] = None
    ) -> bool:
        """判断某愿望单条目是否为「已拥有基础游戏但未实际拥有」的 DLC。"""
        if protected_ids is not None:
            return int(appid) in protected_ids
        owned = owned if owned is not None else self.owned_appids()
        if appid in owned:
            return False
        parent = self.repos.app_meta.dlc_fullgame_map().get(int(appid))
        return parent is not None and parent in owned

    def _refresh_dlc_catalog(
        self,
        appids: Sequence[int],
        *,
        cancel_check: Optional[Callable[[], None]] = None,
    ) -> None:
        """批量刷新愿望单候选 AppID 的类型/父游戏关系（每批最多 120 个，失败仅告警）。

        仅查询缓存缺失或过期的 AppID；即使全部未命中，也只需个位数次批量请求，
        不会像逐个查询已拥有游戏那样耗时数分钟。
        """
        if not appids:
            return
        stale = self.repos.app_meta.stale_appids(appids)
        if not stale:
            return
        if cancel_check:
            cancel_check()
        try:
            metas = self.scanner.store_api.get_items_meta(stale)
        except Exception as exc:  # noqa: BLE001 - 元数据失败不影响比价主流程
            self.scanner._warn(f"批量获取应用元数据失败（DLC 保护可能暂不生效）：{exc}")
            return
        for appid, meta in metas.items():
            self.repos.app_meta.upsert(
                appid,
                app_type=meta.app_type,
                fullgame_appid=meta.fullgame_appid,
                dlc_appids=meta.dlc_appids,
            )
        missing = [a for a in stale if a not in metas]
        if missing:
            self.scanner._warn(
                f"有 {len(missing)} 个 AppID 未取到商店元数据（DLC 保护对它们暂不生效）"
            )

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
        protected_ids = self.protected_dlc_ids(owned)
        symbol = CURRENCY_SYMBOLS.get(self.base_currency, self.base_currency + " ")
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
                    protected_dlc=appid in protected_ids,
                    currency_symbol=symbol,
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
