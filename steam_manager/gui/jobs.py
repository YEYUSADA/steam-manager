"""可视化界面的后台任务：日志流式收集 + 顺序执行（同一时刻只跑一个重任务）。"""

from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from rich.console import Console

from steam_manager.cli.context import AppContext
from steam_manager.gui.data import RATE_SOURCE_TEXT, format_local_price
from steam_manager.library.localizer import AppNameLocalizer
from steam_manager.steam_api.errors import SteamError
from steam_manager.storage.db import now_iso
from steam_manager.switcher import elevation
from steam_manager.switcher.paths import steam_exe_path
from steam_manager.wishlist.comparator import (
    ACTION_ADD,
    ACTION_REMOVE,
    PlannedAction,
    plan_app_decision,
)

JobRunner = Callable[[AppContext, "Job"], Optional[Dict[str, Any]]]


@dataclass
class Job:
    """一次后台任务（日志行 + 结果 + 状态）。"""

    id: str
    kind: str
    title: str
    status: str = "running"  # running / success / failed
    lines: List[Dict[str, str]] = field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: str = field(default_factory=now_iso)
    finished_at: Optional[str] = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def log(self, text: str, level: str = "info") -> None:
        """追加一行日志（level: info / success / warn / error）。"""
        line = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "text": str(text),
        }
        with self._lock:
            self.lines.append(line)
            if len(self.lines) > 2000:
                del self.lines[:500]

    def warn(self, text: str) -> None:
        """告警回调（传给业务服务的 warn 参数）。"""
        self.log(text, "warn")

    def snapshot(self) -> Dict[str, Any]:
        """可 JSON 序列化的状态快照。"""
        with self._lock:
            lines = list(self.lines)
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "lines": lines,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class JobBusyError(RuntimeError):
    """已有任务正在执行。"""


class JobManager:
    """后台任务管理器：同一时刻只允许一个任务运行，保留最近若干条历史。"""

    def __init__(self, config_path: Optional[Path], max_jobs: int = 30) -> None:
        self._config_path = config_path
        self._max_jobs = max(1, int(max_jobs))
        self._lock = threading.RLock()
        self._jobs: Dict[str, Job] = {}
        self._order: List[str] = []
        self._active: Optional[Job] = None
        self._seq = 0

    def active_snapshot(self) -> Optional[Dict[str, Any]]:
        """正在运行的任务快照；没有则返回 None。"""
        with self._lock:
            if self._active is not None and self._active.status == "running":
                return self._active.snapshot()
            return None

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        """按 ID 取任务快照。"""
        with self._lock:
            job = self._jobs.get(job_id)
            return job.snapshot() if job is not None else None

    def list(self) -> List[Dict[str, Any]]:
        """最近的任务列表（新的在前）。"""
        with self._lock:
            jobs = [self._jobs[job_id] for job_id in reversed(self._order) if job_id in self._jobs]
        return [job.snapshot() for job in jobs]

    def submit(self, kind: str, title: str, runner: JobRunner) -> Dict[str, Any]:
        """提交一个后台任务。

        Raises:
            JobBusyError: 已有任务在运行。
        """
        with self._lock:
            if self._active is not None and self._active.status == "running":
                raise JobBusyError(f"已有任务正在执行：{self._active.title}，请等待它结束")
            self._seq += 1
            job = Job(id=f"j{self._seq:04d}-{int(time.time())}", kind=kind, title=title)
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._active = job
            while len(self._order) > self._max_jobs:
                old_id = self._order.pop(0)
                self._jobs.pop(old_id, None)
        thread = threading.Thread(target=self._run, args=(job, runner), name=f"job-{kind}", daemon=True)
        thread.start()
        return job.snapshot()

    def _run(self, job: Job, runner: JobRunner) -> None:
        """在后台线程中创建独立 AppContext 执行任务。"""
        ctx: Optional[AppContext] = None
        try:
            quiet = Console(
                file=io.StringIO(), width=160, force_terminal=False, no_color=True, highlight=False
            )
            ctx = AppContext.create(self._config_path, console=quiet)
            ctx.warn = job.warn  # type: ignore[method-assign] - 实例属性覆盖默认 warn（写入日志）
            result = runner(ctx, job)
            if isinstance(result, dict):
                job.result = result
            job.status = "success"
            job.log("任务完成。", "success")
        except Exception as exc:  # noqa: BLE001 - 任何异常都要变成任务失败而不是线程崩溃
            job.error = str(exc) or type(exc).__name__
            job.status = "failed"
            job.log(job.error, "error")
        finally:
            job.finished_at = now_iso()
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._active = None


# ---------------------------------------------------------------------- 任务实现
def job_wishlist_sync(
    ctx: AppContext, job: Job, *, dry_run: bool, force_rates: bool = False
) -> Dict[str, Any]:
    """愿望单扫描 + 比价 + 计划（dry_run）或真正执行增删。"""
    service = ctx.wishlist_service()
    mode = "预览比价（DRY-RUN，不修改 Steam）" if dry_run else "执行愿望单增删（会真正修改 Steam 愿望单）"
    job.log(
        f"开始{mode}；容差 ¥{service.tolerance_cny:.2f}；每请求随机延迟 "
        f"{ctx.retry_policy.min_delay:g}–{ctx.retry_policy.max_delay:g} 秒，失败最多重试 {ctx.retry_policy.max_retries} 次"
    )
    if force_rates:
        job.log("已请求强制刷新今日汇率（ignore 今日缓存）")
    outcome = service.sync(dry_run=dry_run, force_rates=force_rates)
    summary = outcome.scan
    scanned_text = "、".join(
        f"{label}({summary.item_counts.get(label, 0)})" for label in summary.scanned
    ) or "无"
    job.log(f"扫描完成账号：{scanned_text}；补探测报价 {outcome.probed_quotes} 条；按当前汇率重算 {outcome.repriced_quotes} 条")
    for label, reason in summary.skipped:
        job.warn(f"跳过账号 [{label}]（不参与比价，也不会被增删）：{reason}")

    labels = {a.id: a.label for a in ctx.repos.accounts.list_all()}
    add_planned = remove_planned = 0
    for decision in outcome.decisions:
        name = decision.game_name or f"App {decision.appid}"
        min_price = f"¥{decision.min_price_cny:.2f}" if decision.min_price_cny is not None else "-"
        targets = "、".join(labels.get(i, f"#{i}") for i in decision.target_account_ids) or "无"
        action_text = "、".join(
            f"{'+' if a.action == ACTION_ADD else '-'} {a.account_label}" for a in decision.actions
        ) or "无需操作"
        add_planned += sum(1 for a in decision.actions if a.action == ACTION_ADD)
        remove_planned += sum(1 for a in decision.actions if a.action == ACTION_REMOVE)
        job.log(f"{name}（AppID {decision.appid}）｜最低价 {min_price}｜目标账号：{targets}｜计划：{action_text}")
        for note in decision.notes:
            job.log(f"    说明：{note}")

    execution = outcome.execution
    planned = execution.planned if execution else []
    if not planned:
        job.log("无需执行任何增删操作：当前愿望单已满足比价规则，或没有可用报价。", "success")
        return {
            "dry_run": dry_run,
            "scanned": summary.scanned,
            "skipped": len(summary.skipped),
            "planned_adds": 0,
            "planned_removes": 0,
            "executed_ok": 0,
            "executed_failed": 0,
        }

    if dry_run:
        for action in planned:
            mark = "+ 添加" if action.action == ACTION_ADD else "- 移除"
            price = f"¥{action.price_cny:.2f}" if action.price_cny is not None else "-"
            job.log(f"计划：{mark} [{action.account_label}] {action.game_name or 'App ' + str(action.appid)}（报价 {price}）")
        job.log(f"DRY-RUN 共计划 {len(planned)} 条操作（未修改 Steam）；可点“执行增删”应用到 Steam。", "success")
        return {
            "dry_run": True,
            "scanned": summary.scanned,
            "skipped": len(summary.skipped),
            "planned_adds": add_planned,
            "planned_removes": remove_planned,
            "executed_ok": 0,
            "executed_failed": 0,
        }

    failed_keys = {}
    if execution:
        for action, reason in execution.failed:
            failed_keys[(action.account_id, action.action, action.appid)] = reason
            job.warn(f"失败：[{action.account_label}] {action.action} {action.appid} — {reason}")
    succeeded = 0
    if execution:
        for action in execution.succeeded:
            succeeded += 1
            job.log(f"成功：[{action.account_label}] {'添加' if action.action == ACTION_ADD else '移除'} {action.game_name or action.appid}", "success")
    failed = len(execution.failed) if execution else 0
    job.log(f"执行结果：成功 {succeeded} 条，失败 {failed} 条。")
    result = {
        "dry_run": False,
        "scanned": summary.scanned,
        "skipped": len(summary.skipped),
        "planned_adds": add_planned,
        "planned_removes": remove_planned,
        "executed_ok": succeeded,
        "executed_failed": failed,
    }
    job.result = result
    if failed:
        raise RuntimeError(f"有 {failed} 条操作失败（详见日志；常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）")
    return result


def job_wishlist_add(
    ctx: AppContext, job: Job, *, appid: int, hint_name: Optional[str] = None
) -> Dict[str, Any]:
    """商店页“加入愿望单”：查询各区价格 → 按容差找出低价区账号 → 自动添加到这些账号的 Steam 愿望单。"""
    service = ctx.wishlist_service()
    scanner = service.scanner
    accounts = [a for a in ctx.repos.accounts.list_all(enabled_only=True) if a.country_code]
    if not accounts:
        raise RuntimeError("没有启用了钱包地区的账号，无法查询各区价格；请先在“账号”页添加账号并填写钱包地区")
    labels = {a.id: a.label for a in accounts}

    currencies = {str(a.wallet_currency).upper() for a in accounts if a.wallet_currency}
    scanner.rates.refresh_daily(currencies)

    zh_names: Dict[int, str] = {}
    try:
        zh_names = ctx.store_api.get_localized_names([appid])
    except SteamError as exc:
        job.warn(f"获取游戏本地化名称失败（不影响加入愿望单）：{exc}")
    if zh_names:
        ctx.repos.app_names.upsert_many(zh_names)
    game_name = zh_names.get(appid) or hint_name or f"App {appid}"
    job.log(f"正在查询 {game_name}（AppID {appid}）在各钱包地区的价格…")

    ts = now_iso()
    quotes = []
    for account in accounts:
        try:
            prices = ctx.store_api.get_prices_bulk(
                [appid], account.country_code, default_currency=account.wallet_currency
            )
        except SteamError as exc:
            job.warn(f"[{account.label}] 查询价格失败：{exc}")
            continue
        quote = scanner._build_quote(account, appid, prices.get(appid), source="store_add", ts=ts)
        quotes.append(quote)
        region = (account.country_code or "").upper() or "-"
        if quote.is_available and quote.price_minor is not None:
            local = format_local_price(quote.currency, quote.price_minor)
            cny = f"¥{quote.price_cny:.2f}" if quote.price_cny is not None else "汇率缺失"
            job.log(f"  {account.label}（{region} {account.wallet_currency or '-'}）：{local} ≈ {cny}")
        else:
            job.log(f"  {account.label}（{region}）：锁区/不可售或无价格")
    if not quotes:
        raise RuntimeError("未能查询到任何地区的价格，请检查网络/代理配置")
    ctx.repos.wishlist.upsert_quotes(quotes)

    current = ctx.repos.wishlist.wishlist_accounts_by_appid().get(appid, [])
    offers = [service._offer(labels[q.account_id], q) for q in quotes if q.account_id in labels]
    decision = plan_app_decision(
        appid=appid,
        game_name=game_name,
        offers=offers,
        current_wishlist_account_ids=current,
        tolerance_cny=service.tolerance_cny,
    )
    for note in decision.notes:
        job.log(f"说明：{note}")
    if not decision.target_account_ids:
        raise RuntimeError("没有任何可用报价（全部锁区或汇率缺失），无法判断低价区，未加入愿望单")
    target_labels = [labels[i] for i in decision.target_account_ids if i in labels]
    min_price = decision.min_price_cny
    job.log(
        f"最低价 ¥{min_price:.2f}；符合容差 ¥{service.tolerance_cny:.2f} 的低价区账号："
        + "、".join(target_labels)
    )

    add_actions = [a for a in decision.actions if a.action == ACTION_ADD]
    already = [labels[i] for i in decision.target_account_ids if i in labels and i in set(current)]
    if not add_actions:
        job.log("目标低价区账号已经在愿望单中，无需重复添加。", "success")
        game_name_note = f"「{game_name}」已存在于低价区账号愿望单：{'、'.join(already) or '、'.join(target_labels)}"
        return {
            "appid": appid,
            "name": game_name,
            "min_price_cny": min_price,
            "targets": target_labels,
            "added": [],
            "already": already,
            "failed": [],
            "message": game_name_note,
        }

    for action in add_actions:
        job.log(f"准备添加：[{action.account_label}] {action.reason}")
    execution = service.executor.execute(add_actions, dry_run=False)
    added = [a.account_label for a in execution.succeeded]
    for action in execution.succeeded:
        job.log(f"✓ 已添加到 [{action.account_label}] 的 Steam 愿望单", "success")
    failed = [
        {"account": action.account_label, "reason": reason}
        for action, reason in execution.failed
    ]
    for action, reason in execution.failed:
        job.warn(f"✗ [{action.account_label}] 添加失败：{reason}")
    result: Dict[str, Any] = {
        "appid": appid,
        "name": game_name,
        "min_price_cny": min_price,
        "targets": target_labels,
        "added": added,
        "already": already,
        "failed": failed,
        "message": (
            f"「{game_name}」已加入低价区账号愿望单：{'、'.join(added)}"
            + (f"；另有 {len(failed)} 个账号失败" if failed else "")
            if added
            else f"「{game_name}」未能加入任何账号"
        ),
    }
    job.result = result
    if not added:
        raise RuntimeError("所有目标账号添加均失败（常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）")
    return result


def job_wishlist_remove(ctx: AppContext, job: Job, *, appid: int) -> Dict[str, Any]:
    """从所有当前包含该游戏的账号愿望单中移除它。"""
    service = ctx.wishlist_service()
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    labels = {a.id: a.label for a in accounts}
    members = [i for i in ctx.repos.wishlist.wishlist_accounts_by_appid().get(appid, []) if i in labels]
    if not members:
        raise RuntimeError("该游戏当前不在任何启用账号的愿望单中")
    name = ctx.repos.app_names.all_names().get(appid)
    if not name:
        for item in ctx.repos.wishlist.list_wishlist():
            if item.appid == appid and item.name:
                name = item.name
                break
    game_name = name or f"App {appid}"
    actions = [
        PlannedAction(
            appid=appid,
            game_name=game_name,
            account_id=account_id,
            account_label=labels[account_id],
            action=ACTION_REMOVE,
            reason="在愿望单汇总中手动移除",
        )
        for account_id in members
    ]
    job.log(f"从 {len(actions)} 个账号的愿望单移除 {game_name}（AppID {appid}）：{'、'.join(a.account_label for a in actions)}")
    execution = service.executor.execute(actions, dry_run=False)
    removed = [a.account_label for a in execution.succeeded]
    for action in execution.succeeded:
        job.log(f"✓ 已从 [{action.account_label}] 的愿望单移除", "success")
    failed = [{"account": a.account_label, "reason": r} for a, r in execution.failed]
    for action, reason in execution.failed:
        job.warn(f"✗ [{action.account_label}] 移除失败：{reason}")
    result = {
        "appid": appid,
        "name": game_name,
        "removed": removed,
        "failed": failed,
        "message": f"已从 {'、'.join(removed)} 移除「{game_name}」" if removed else f"移除「{game_name}」失败",
    }
    job.result = result
    if not removed:
        raise RuntimeError("所有账号移除均失败（常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）")
    return result


def job_library_scan(ctx: AppContext, job: Job) -> Dict[str, Any]:
    """扫描全部游戏库：直接拥有 + 家庭库（Steam 家庭组接口/推算/旧版缓存）+ 中文名补全。"""
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    if not accounts:
        raise RuntimeError("没有启用的账号，请先在“账号”页添加账号")
    job.log(f"扫描 {len(accounts)} 个账号的直接拥有游戏（IPlayerService/GetOwnedGames）…")
    result = ctx.library_scanner().scan_accounts(accounts)
    if result.scanned:
        counts = "、".join(f"{label}({result.game_counts.get(label, 0)})" for label in result.scanned)
        job.log(f"直接拥有游戏已更新：{counts}", "success")
    for label, reason in result.skipped:
        job.warn(f"跳过账号 [{label}]：{reason}")

    job.log("执行家庭库扫描：Steam 家庭组接口（主）+ 阶段 A 推算 + 阶段 B 旧版本地缓存…")
    family = ctx.family_service().scan_all()
    if family.api:
        job.log("Steam 家庭组接口：" + "、".join(f"{k}({v})" for k, v in family.api.items()), "success")
    if family.inferred:
        job.log("阶段 A 推算：" + "、".join(f"{k}({v})" for k, v in family.inferred.items()), "success")
    if family.local:
        job.log("阶段 B 本地缓存：" + "、".join(f"{k}({v})" for k, v in family.local.items()), "success")
    if not family.api and not family.inferred and not family.local:
        job.warn(
            "家庭库扫描未产出记录：请确认各账号已扫码登录（用于 Steam 家庭组接口）且确实已加入 Steam 家庭组"
        )

    localized: Dict[str, int] = {"requested": 0, "updated": 0}
    if ctx.repos.library.list_games():
        job.log("补全游戏中文名称（商店接口，用于中文展示与搜索）…")
        localize = AppNameLocalizer(
            store_api=ctx.store_api, repos=ctx.repos, warn=ctx.warn
        ).localize()
        localized = {"requested": localize.requested, "updated": localize.updated}
        if localize.requested:
            job.log(f"中文名补全：新增/更新 {localize.updated} 个（共查询 {localize.requested} 个）", "success")

    games = ctx.repos.library.list_games()
    payload = {
        "direct_accounts": len(result.scanned),
        "family_api_rows": sum(family.api.values()),
        "family_inferred_rows": sum(family.inferred.values()),
        "family_local_rows": sum(family.local.values()),
        "games_rows": len(games),
        "localized": localized["updated"],
        "message": f"游戏库扫描完成：共 {len(games)} 条库记录，中文名更新 {localized['updated']} 个",
    }
    return payload


def job_rates_refresh(ctx: AppContext, job: Job) -> Dict[str, Any]:
    """强制联网刷新所需货币汇率，并重算已有报价的 CNY 金额。"""
    service = ctx.wishlist_service()
    base = str(ctx.config.get("exchange.base_currency", "CNY")).upper()
    currencies = {
        str(a.wallet_currency).upper()
        for a in ctx.repos.accounts.list_all(enabled_only=True)
        if a.wallet_currency
    }
    currencies.add(base)
    targets = sorted(currencies)
    job.log("正在联网刷新汇率（忽略今日缓存）：" + "、".join(targets) + " …")
    refreshed = service.scanner.rates.refresh_daily(targets, force=True)
    rows = [refreshed[c] for c in targets if c in refreshed]
    if not rows:
        raise RuntimeError("未获取到任何汇率（请检查网络/代理配置）")
    for quote in rows:
        suffix = "（历史缓存）" if quote.stale and quote.source != "identity" else ""
        job.log(f"{quote.currency}: 1 {quote.currency} = {quote.rate:.6f} CNY｜{RATE_SOURCE_TEXT.get(quote.source, quote.source)}{suffix}")
    stale = [q.currency for q in rows if q.stale and q.source != "identity"]
    if stale:
        job.warn("以下货币未能获取今日汇率，正在使用历史缓存：" + "、".join(stale))
    updated = service.reprice_quotes()
    job.log(f"已按当前汇率重算历史报价：更新 {updated} 条", "success")
    return {
        "currencies": [q.currency for q in rows],
        "stale": stale,
        "repriced": updated,
        "message": f"汇率已刷新（{len(rows)} 种货币），重算报价 {updated} 条",
    }


def job_launch(ctx: AppContext, job: Job, *, appid: int, account_label: str) -> Dict[str, Any]:
    """启动指定账号的游戏（必要时先切换 Steam 账号；权限不足时自动请求 UAC 提权）。"""
    resolver = ctx.resolver()
    resolution = resolver.resolve(appid)
    if resolution is None or not resolution.candidates:
        raise RuntimeError(f"AppID {appid} 没有可启动账号：既没有启用的账号直接拥有它，也没有家庭库共享记录")
    candidates = resolution.candidates
    match = [c for c in candidates if c.account_label == account_label]
    if not match:
        if any(c.account_label == account_label for c in resolution.all_candidates):
            direct_labels = "、".join(c.account_label for c in candidates)
            raise RuntimeError(
                f"账号 [{account_label}] 只是家庭库可见账号；当前有账号直接拥有该游戏（{direct_labels}），"
                "按归属优先级只能从直接拥有账号启动"
            )
        raise RuntimeError(
            f"账号 [{account_label}] 不在可启动候选内；可选账号：{'、'.join(c.account_label for c in candidates)}"
        )
    chosen = match[0]
    account = ctx.repos.accounts.get_by_id(chosen.account_id)
    if account is None or not account.enabled:
        raise RuntimeError(f"账号 [{account_label}] 不存在或已停用")
    game_name = resolution.game_name or f"App {appid}"
    job.log(f"游戏：{game_name}（AppID {appid}）")
    job.log(f"账号：{chosen.account_label}（{chosen.origin_text}）")
    if chosen.is_family:
        owners = "、".join(sorted({c.source_account_label or "其他家庭成员" for c in candidates}))
        job.warn(
            f"家庭库共享游戏（实际拥有者：{owners}）：同一时间通常只能有一个账号游玩某位成员的共享库，"
            "且可能受拥有者在线状态限制。"
        )

    steam_exe = steam_exe_path(ctx.config)
    if elevation.requires_elevation_for_steam(steam_exe):
        job.warn(
            "检测到 Steam 以管理员身份运行（或 steam.exe 勾选了“以管理员身份运行”），当前进程权限不足；"
            "正在请求管理员权限（请在 UAC 弹窗点击“是”），随后会在新的管理员窗口完成切换并启动…"
        )
        args = [
            "--config",
            str(ctx.config.path),
            "launch",
            str(appid),
            "--account",
            account.label,
            "--yes",
        ]
        relaunch = elevation.relaunch_elevated(args)
        if not relaunch.started:
            raise RuntimeError(
                f"{relaunch.message}。解决办法：右键“开始使用.cmd”/终端选择“以管理员身份运行”，"
                "或取消 steam.exe 的“以管理员身份运行”设置后重启 Steam"
            )
        if relaunch.exit_code != 0:
            raise RuntimeError(f"管理员窗口中的启动流程未成功（退出码 {relaunch.exit_code}），请查看该窗口的提示与日志")
        job.log("管理员窗口已完成启动流程。", "success")
        return {
            "appid": appid,
            "account": account.label,
            "name": game_name,
            "elevated": True,
            "message": f"已通过管理员权限启动 {game_name}（账号 {account.label}）",
        }

    service = ctx.launch_service(notify=lambda message: job.log(message))
    launch_result = service.launch(account, appid, game_name)
    mode = "切换账号后启动" if launch_result.switched else "当前账号直接启动"
    job.log(f"已向 Steam 发送启动指令：{game_name}（{mode}）", "success")
    return {
        "appid": appid,
        "account": account.label,
        "name": game_name,
        "elevated": False,
        "switched": launch_result.switched,
        "same_account": launch_result.same_account,
        "message": f"已向 Steam 发送启动指令：{game_name}（账号 {account.label}，{mode}）",
    }
