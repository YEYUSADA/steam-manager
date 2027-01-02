"""功能一端到端测试：扫描 → 补探测 → 比价 → dry-run / 实际增删 → 审计 → 报告。"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import pytest

from steam_manager.config import Config
from steam_manager.steam_api.endpoints import PriceInfo, WishlistEntry
from steam_manager.steam_api.errors import SteamAuthError, SteamPrivateWishlistError, SteamSessionExpiredError
from steam_manager.wishlist.comparator import ACTION_ADD, ACTION_REMOVE, PlannedAction
from steam_manager.wishlist.executor import WishlistExecutor
from steam_manager.wishlist.scanner import WishlistScanner
from steam_manager.wishlist.service import WishlistService

SID_MAIN = "76561198000000001"
SID_US = "76561198000000002"
SID_PRIVATE = "76561198000000003"
SID_NO_REGION = "76561198000000004"


class FakeRates:
    """可控汇率：1 USD = 7 CNY，CNY 为 1。"""

    def __init__(self, rates: Optional[Dict[str, float]] = None) -> None:
        self.rates = {"CNY": 1.0, "USD": 7.0} if rates is None else rates
        self.refresh_calls: List[Tuple[set, bool]] = []

    def refresh_daily(self, currencies=(), *, force: bool = False):
        self.refresh_calls.append(({str(c).upper() for c in currencies if c}, force))
        return {}

    def convert_to_cny(self, price_minor: Optional[int], currency: Optional[str]) -> Optional[float]:
        if price_minor is None or not currency:
            return None
        rate = self.rates.get(currency.upper())
        if rate is None:
            return None
        return round(price_minor * rate / 100.0, 2)


class FakeStoreApi:
    """愿望单 + 批量报价的假实现。"""

    def __init__(self, wishlists, prices, private=()) -> None:
        self.wishlists = wishlists
        self.prices = prices
        self.private = set(private)
        self.wishlist_calls: List[str] = []
        self.price_calls: List[Tuple[List[int], str]] = []
        self.currency_hints: List[Optional[str]] = []

    def get_wishlist(self, steam_id64: str) -> List[WishlistEntry]:
        self.wishlist_calls.append(steam_id64)
        if steam_id64 in self.private:
            raise SteamPrivateWishlistError("private wishlist")
        return list(self.wishlists.get(steam_id64, []))

    def get_prices_bulk(self, appids, country_code: str, default_currency: Optional[str] = None) -> Dict[int, PriceInfo]:
        appids = [int(a) for a in appids]
        self.price_calls.append((list(appids), country_code))
        self.currency_hints.append(default_currency)
        return {appid: self.prices.get((country_code.upper(), appid), PriceInfo(appid, False)) for appid in appids}


class FakeSession:
    """记录调用的商店写会话。"""

    def __init__(self, account_id: int, calls: List[Tuple[int, str, int]]) -> None:
        self.account_id = account_id
        self.calls = calls

    def add_to_wishlist(self, appid: int) -> None:
        self.calls.append((self.account_id, ACTION_ADD, appid))

    def remove_from_wishlist(self, appid: int) -> None:
        self.calls.append((self.account_id, ACTION_REMOVE, appid))


def entry(appid: int) -> WishlistEntry:
    return WishlistEntry(appid=appid, name=f"Game {appid}", priority=0)


def build_env(repos, *, rates=None, fail_labels=()):
    """搭建账号 + 假依赖，返回 (service, store_api, calls, warnings, accounts)。"""
    main = repos.accounts.add(
        label="main", steam_id64=SID_MAIN, account_name="main_login", wallet_country="cn", wallet_currency="CNY"
    )
    us_alt = repos.accounts.add(
        label="us_alt", steam_id64=SID_US, account_name="us_login", wallet_country="us", wallet_currency="USD"
    )
    private = repos.accounts.add(
        label="ru_private", steam_id64=SID_PRIVATE, account_name="ru_login", wallet_country="ru", wallet_currency="RUB"
    )
    no_region = repos.accounts.add(label="no_region", steam_id64=SID_NO_REGION, account_name="nr_login")

    wishlists = {
        SID_MAIN: [entry(100), entry(200), entry(300)],
        SID_US: [entry(100)],
        SID_PRIVATE: [entry(100)],
    }
    prices = {
        ("CN", 100): PriceInfo(100, True, "CNY", 6800),   # ¥68.00
        ("CN", 200): PriceInfo(200, True, "CNY", 3000),   # ¥30.00
        ("CN", 300): PriceInfo(300, True, "CNY", 5000),   # ¥50.00
        ("US", 100): PriceInfo(100, True, "USD", 1999),   # $19.99 → ¥139.93
        ("US", 200): PriceInfo(200, True, "USD", 500),    # $5.00  → ¥35.00
        ("US", 300): PriceInfo(300, True, "USD", 700),    # $7.00  → ¥49.00（与 ¥50 差恰好 1.00）
    }
    store_api = FakeStoreApi(wishlists, prices, private={SID_PRIVATE})
    fake_rates = FakeRates(rates)
    warnings: List[str] = []
    calls: List[Tuple[int, str, int]] = []
    accounts = {"main": main, "us_alt": us_alt, "private": private, "no_region": no_region}
    failing = {accounts[label].id for label in fail_labels}

    def session_factory(account_id: int) -> FakeSession:
        if account_id in failing:
            raise SteamAuthError("商店 Cookie 缺失或已过期")
        return FakeSession(account_id, calls)

    scanner = WishlistScanner(repos=repos, store_api=store_api, rates=fake_rates, warn=warnings.append)
    executor = WishlistExecutor(repos=repos, session_factory=session_factory, warn=warnings.append)
    service = WishlistService(
        config=Config(data={"wishlist": {"price_tolerance_cny": 1.0, "probe_missing_accounts": True}}),
        repos=repos,
        scanner=scanner,
        executor=executor,
    )
    return service, store_api, calls, warnings, accounts


def test_dry_run_plans_without_calling_store_or_auditing(repos):
    service, store_api, calls, warnings, accounts = build_env(repos)
    outcome = service.sync(dry_run=True)

    # 扫描：main、us_alt 成功；ru_private（私密）与 no_region（未配置地区）跳过且告警
    assert outcome.scan.scanned == ["main", "us_alt"]
    skipped = dict(outcome.scan.skipped)
    assert "私密" in skipped["ru_private"]
    assert "钱包地区" in skipped["no_region"]
    assert any("ru_private" in w and "私密" in w for w in warnings)
    assert any("no_region" in w and "钱包地区" in w for w in warnings)

    # 只对参与账号进行报价查询：不查 RU（ru_private 被跳过）、不查无地区账号
    assert all(cc in {"CN", "US"} for _appids, cc in store_api.price_calls)
    # 为 us_alt 补探测了缺失的 200、300
    us_probe_batches = [sorted(appids) for appids, cc in store_api.price_calls if cc == "US"]
    assert [200, 300] in us_probe_batches
    assert outcome.probed_quotes == 2

    by_app = {d.appid: d for d in outcome.decisions}
    assert sorted(by_app) == [100, 200, 300]

    # 100：main ¥68.00 vs us_alt ¥139.93 → 目标 [main]，us_alt 在愿望单中 → remove
    d100 = by_app[100]
    assert d100.min_price_cny == 68.00
    assert d100.target_account_ids == [accounts["main"].id]
    assert [(a.account_label, a.action, a.price_cny) for a in d100.actions] == [("us_alt", ACTION_REMOVE, 139.93)]

    # 200：main ¥30.00 vs us_alt ¥35.00，差 ¥5 → 仅 main；us_alt 本来就不在愿望单 → 无动作
    d200 = by_app[200]
    assert d200.target_account_ids == [accounts["main"].id]
    assert d200.actions == []

    # 300：us_alt ¥49.00 更便宜；main ¥50.00 差价恰好 ¥1.00（≤ 容差）→ 两者都保留；us_alt 不在愿望单 → add
    d300 = by_app[300]
    assert d300.min_price_cny == 49.0
    assert d300.target_account_ids == sorted([accounts["main"].id, accounts["us_alt"].id])
    assert [(a.account_label, a.action) for a in d300.actions] == [("us_alt", ACTION_ADD)]

    execution = outcome.execution
    assert execution.dry_run is True and execution.ok
    assert [(a.appid, a.account_label, a.action) for a in execution.planned] == [
        (100, "us_alt", ACTION_REMOVE),
        (300, "us_alt", ACTION_ADD),
    ]
    assert execution.succeeded == [] and execution.failed == []
    # 未调用任何写接口、未写审计、未改本地成员关系
    assert calls == []
    assert repos.audit.recent() == []
    assert [i.appid for i in repos.wishlist.list_wishlist(accounts["us_alt"].id)] == [100]
    assert [i.appid for i in repos.wishlist.list_wishlist(accounts["main"].id)] == [100, 200, 300]
    # 报告仍可展示全部 3 款游戏
    assert [r.appid for r in service.build_report()] == [100, 200, 300]


def test_real_sync_executes_actions_updates_state_and_audit(repos):
    service, _store, calls, _warnings, accounts = build_env(repos)
    main_id, us_id = accounts["main"].id, accounts["us_alt"].id

    outcome = service.sync(dry_run=False)

    execution = outcome.execution
    assert execution.ok and len(execution.succeeded) == 2 and execution.failed == []
    assert calls == [(us_id, ACTION_REMOVE, 100), (us_id, ACTION_ADD, 300)]

    # 审计日志：两条成功记录，含账号别名/动作/AppID/结果/原因
    audit = repos.audit.recent()
    assert len(audit) == 2
    logged = {(e.appid, e.action, e.result, e.account_label) for e in audit}
    assert logged == {(100, ACTION_REMOVE, "success", "us_alt"), (300, ACTION_ADD, "success", "us_alt")}
    assert all(e.detail for e in audit)

    # 本地成员关系随成功动作更新
    assert [i.appid for i in repos.wishlist.list_wishlist(us_id)] == [300]
    assert [i.appid for i in repos.wishlist.list_wishlist(main_id)] == [100, 200, 300]

    # 已满足规则：离线报告不再产生任何动作
    reports = service.build_report()
    assert sorted(r.appid for r in reports) == [100, 200, 300]
    assert all(r.decision.actions == [] for r in reports)
    # 报告里的名称来自愿望单记录
    report300 = next(r for r in reports if r.appid == 300)
    assert report300.game_name == "Game 300"
    assert {o.account_label: o.price_cny for o in report300.offers} == {"main": 50.0, "us_alt": 49.0}


def test_auth_failure_is_reported_audited_and_does_not_update_membership(repos):
    service, _store, calls, warnings, accounts = build_env(repos, fail_labels={"us_alt"})
    us_id = accounts["us_alt"].id

    outcome = service.sync(dry_run=False)
    execution = outcome.execution
    assert execution.ok is False
    assert execution.succeeded == []
    assert len(execution.failed) == 2
    assert all("Cookie" in reason for _action, reason in execution.failed)
    assert calls == []
    assert any("us_alt" in w and "失败" in w for w in warnings)

    audit = repos.audit.recent()
    assert {(e.action, e.result) for e in audit} == {(ACTION_ADD, "auth_error"), (ACTION_REMOVE, "auth_error")}
    # 远程未成功 → 本地成员表保持扫描后的真实状态（us_alt 只有 100）
    assert [i.appid for i in repos.wishlist.list_wishlist(us_id)] == [100]


def test_missing_exchange_rate_marks_offer_unavailable_and_never_removes(repos):
    service, _store, calls, warnings, accounts = build_env(repos, rates={"CNY": 1.0})  # 缺少 USD 汇率
    us_id = accounts["us_alt"].id
    outcome = service.sync(dry_run=True)

    by_app = {d.appid: d for d in outcome.decisions}
    d100 = by_app[100]
    assert d100.target_account_ids == [accounts["main"].id]
    assert d100.unavailable_account_ids == [us_id]
    assert d100.actions == []  # 汇率缺失 → 不可用 → 不删除 us_alt 的愿望单条目
    assert any("缺少汇率" in note and "us_alt" in note for note in d100.notes)
    assert outcome.execution.planned == []
    assert [i.appid for i in repos.wishlist.list_wishlist(us_id)] == [100]


def test_sync_with_unknown_account_label_raises_value_error(repos):
    service, _store, _calls, _warnings, _accounts = build_env(repos)
    try:
        service.sync(account_labels=["ghost"])
    except ValueError as exc:
        assert "ghost" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_sync_only_selected_accounts(repos):
    service, _store, _calls, _warnings, accounts = build_env(repos)
    outcome = service.sync(dry_run=True, account_labels=["main"])
    assert outcome.scan.scanned == ["main"]
    # 只有 main 参与：每款游戏只有一个报价，无任何动作
    assert all(d.actions == [] for d in outcome.decisions)
    assert repos.accounts.get_by_id(accounts["us_alt"].id).label == "us_alt"  # 账号未被修改


# ---------------------------------------------------------------- Executor 单元边界
def test_executor_skips_dry_run_and_handles_unknown_action(repos):
    account = repos.accounts.add(label="main", steam_id64=SID_MAIN, account_name="main_login")
    calls: List[Tuple[int, str, int]] = []
    executor = WishlistExecutor(repos=repos, session_factory=lambda aid: FakeSession(aid, calls))
    action = PlannedAction(
        appid=620, game_name="Portal 2", account_id=account.id, account_label="main", action=ACTION_ADD, reason="r", price_cny=1.0
    )
    report = executor.execute([action], dry_run=True)
    assert report.planned == [action] and calls == [] and repos.audit.recent() == []

    bad = PlannedAction(
        appid=621, game_name="X", account_id=account.id, account_label="main", action="replace", reason="r"
    )
    report = executor.execute([bad], dry_run=False)
    assert calls == []
    assert len(report.failed) == 1 and "未知动作" in report.failed[0][1]
    assert repos.audit.recent()[0].result == "failed"


def test_sync_reprices_cached_quotes_when_rates_change(repos):
    """汇率更新后，此前缓存的报价即使不重新抓取，也应按新汇率重算 CNY。"""
    service, _store, _calls, _warnings, accounts = build_env(repos)
    us = accounts["us_alt"]
    service.sync(dry_run=True)
    # us_alt 的愿望单只有 100；300 是对 us_alt 的补探测报价：$7.00 → ¥49.00
    cached = repos.wishlist.list_quotes(account_id=us.id, appid=300)[0]
    assert cached.source == "probe" and cached.price_cny == 49.0

    # 模拟汇率变化：库里仍是旧折算值，本地价格不变；探测缓存命中不再重抓
    repos.wishlist.update_price_cny([(us.id, 300, 43.0)])
    service.scanner.rates.rates["USD"] = 7.2

    outcome = service.sync(dry_run=True)
    repriced = repos.wishlist.list_quotes(account_id=us.id, appid=300)[0]
    assert repriced.price_cny == 50.4
    assert outcome.repriced_quotes >= 1
    # 新折算价使该报价不再处于容差内（$7.00→¥50.40 vs main ¥50.00 差 ¥0.40 仍在容差内，
    # 故只断言数值本身，不依赖动作变化）
    assert abs(repriced.price_cny - 50.4) < 1e-9


def test_reprice_skips_unavailable_and_free_quotes(repos):
    service, _store, _calls, _warnings, accounts = build_env(repos)
    service.sync(dry_run=True)
    before = {
        (q.account_id, q.appid): q.price_cny for q in repos.wishlist.list_quotes()
    }
    # 汇率不变时重算应为 0 条（免费/不可用/无报价行不参与）
    assert service.reprice_quotes() == 0
    after = {(q.account_id, q.appid): q.price_cny for q in repos.wishlist.list_quotes()}
    assert before == after


def test_executor_aborts_immediately_on_expired_store_cookie(repos):
    """商店会话失效（wishlistCount=0）时首错即停，并提示重新登录刷新 Cookie。"""
    service, _store, calls, warnings, accounts = build_env(repos)
    account = accounts["main"]

    class ExpiredSession:
        def remove_from_wishlist(self, appid: int) -> None:
            calls.append((account.id, ACTION_REMOVE, appid))
            raise SteamSessionExpiredError(
                f"removefromwishlist({appid}) 失败：商店 Cookie / sessionid 已失效（wishlistCount=0）"
            )

    service.executor.session_factory = lambda _account_id: ExpiredSession()
    actions = [
        PlannedAction(appid=100 + i, game_name=f"Game {100 + i}", account_id=account.id,
                      account_label=account.label, action=ACTION_REMOVE, reason="已拥有")
        for i in range(3)
    ]
    with pytest.raises(SteamSessionExpiredError, match="重新登录"):
        service.executor.execute(actions, dry_run=False)

    # 只发送了第一个动作就中止，不再空跑剩余 100+ 个请求
    assert len(calls) == 1
    assert any("商店 Cookie 已失效" in w for w in warnings)
    audit_rows = repos.audit.recent(limit=10)
    assert len(audit_rows) == 1 and audit_rows[0].result == "auth_error"


def test_executor_preflight_skips_inoperable_accounts_and_runs_parallel(repos):
    """预检发现 Cookie 过期的账号直接跳过其动作；可操作账号正常执行。"""
    service, _store, calls, warnings, accounts = build_env(repos, fail_labels={"us_alt"})
    main_id = accounts["main"].id
    actions = [
        PlannedAction(appid=100, game_name="G100", account_id=main_id,
                      account_label="main", action=ACTION_REMOVE, reason="已拥有"),
        PlannedAction(appid=200, game_name="G200", account_id=main_id,
                      account_label="main", action=ACTION_REMOVE, reason="已拥有"),
        PlannedAction(appid=100, game_name="G100", account_id=accounts["us_alt"].id,
                      account_label="us_alt", action=ACTION_ADD, reason="低价区"),
    ]
    report = service.executor.execute(actions, dry_run=False)
    assert len(report.succeeded) == 2
    assert len(report.failed) == 1 and "预检失败" in report.failed[0][1]
    # 失败账号的写请求从未发出
    assert all(call[0] == main_id for call in calls)
    assert any("us_alt" in w and "预检" in w for w in warnings)


def test_executor_raises_relogin_after_parallel_session_expiry(repos):
    """并行执行中某账号会话失效：中止该账号剩余动作并统一抛出重新登录指引。"""
    service, _store, calls, warnings, accounts = build_env(repos)
    main_id = accounts["main"].id
    us_id = accounts["us_alt"].id

    class MainExpired:
        def remove_from_wishlist(self, appid: int) -> None:
            calls.append((main_id, ACTION_REMOVE, appid))
            raise SteamSessionExpiredError(f"removefromwishlist({appid}) 失败：wishlistCount=0")

    original_factory = service.executor.session_factory

    def factory(account_id: int):
        if account_id == main_id:
            return MainExpired()
        return original_factory(account_id)

    service.executor.session_factory = factory
    actions = [
        PlannedAction(appid=100 + i, game_name=f"G{100 + i}", account_id=main_id,
                      account_label="main", action=ACTION_REMOVE, reason="已拥有")
        for i in range(3)
    ] + [
        PlannedAction(appid=100, game_name="G100", account_id=us_id,
                      account_label="us_alt", action=ACTION_REMOVE, reason="高价区"),
    ]
    with pytest.raises(SteamSessionExpiredError, match="重新登录"):
        service.executor.execute(actions, dry_run=False)
    # main 只发了 1 个请求就中止；us_alt 正常完成
    assert [c for c in calls if c[0] == main_id] == [(main_id, ACTION_REMOVE, 100)]
    assert (us_id, ACTION_REMOVE, 100) in calls
