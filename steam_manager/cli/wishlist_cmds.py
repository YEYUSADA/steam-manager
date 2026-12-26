"""``steam-manager wishlist`` 子命令：同步调度（sync）与离线报告（report）。"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import typer
from rich.panel import Panel

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.wishlist.comparator import ACTION_ADD, ACTION_REMOVE, PlannedAction
from steam_manager.wishlist.service import SyncOutcome

wishlist_app = typer.Typer(help="多地区愿望单比价与自动调度", no_args_is_help=True)


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def _action_summary(actions: List[PlannedAction]) -> str:
    """把动作列表压缩为一行摘要，例如 ``+ alt1  - main``。"""
    if not actions:
        return "[dim]无需操作[/dim]"
    parts = []
    for action in actions:
        if action.action == ACTION_ADD:
            parts.append(f"[green]+ {ui.esc(action.account_label)}[/green]")
        elif action.action == ACTION_REMOVE:
            parts.append(f"[yellow]- {ui.esc(action.account_label)}[/yellow]")
    return "  ".join(parts)


def _render_sync_outcome(app_ctx: AppContext, outcome: SyncOutcome, dry_run: bool) -> None:
    """渲染一次 sync 的扫描摘要、决策表与执行结果。"""
    summary = outcome.scan
    labels = {a.id: a.label for a in app_ctx.repos.accounts.list_all()}
    scanned_text = "、".join(f"{label}({summary.item_counts.get(label, 0)})" for label in summary.scanned) or "无"
    ui.info(f"扫描完成账号：{scanned_text}；补探测报价 {outcome.probed_quotes} 条；容差 ¥{outcome.tolerance_cny:.2f}")
    if summary.skipped:
        ui.warn(f"本轮跳过 {len(summary.skipped)} 个账号（不参与比价，也不会被增删）：")
        for label, reason in summary.skipped:
            ui.console.print(f"    [yellow]- {ui.esc(label)}：{ui.esc(reason)}[/yellow]")

    if not outcome.decisions:
        ui.info("没有需要处理的游戏（参与账号的愿望单为空，或全部账号被跳过）。")
        return

    decision_table = ui.new_table(
        "比价与调度决策",
        ["AppID", "游戏", "最低价(CNY)", "目标账号（差价≤容差）", "动作", "备注"],
    )
    for decision in outcome.decisions:
        target_labels = [labels.get(i, f"#{i}") for i in decision.target_account_ids]
        min_price = f"¥{decision.min_price_cny:.2f}" if decision.min_price_cny is not None else "-"
        notes = "\n".join(decision.notes)
        decision_table.add_row(
            str(decision.appid),
            ui.esc(decision.game_name or f"App {decision.appid}"),
            min_price,
            ui.esc("、".join(target_labels)) if target_labels else "[dim]-[/dim]",
            _action_summary(decision.actions),
            ui.esc(notes) if notes else "[dim]-[/dim]",
        )
    ui.console.print(decision_table)

    execution = outcome.execution
    planned = execution.planned if execution else []
    if not planned:
        ui.console.print(
            Panel(
                "[green]无需执行任何增删操作：当前愿望单已满足比价规则，或没有可用报价。[/green]",
                title="结果",
                border_style="green",
            )
        )
        return

    failed_map: Dict[Tuple[int, str, int], str] = {}
    if execution:
        for action, reason in execution.failed:
            failed_map[(action.account_id, action.action, action.appid)] = reason
    succeeded_keys = (
        {(a.account_id, a.action, a.appid) for a in execution.succeeded} if execution else set()
    )

    action_table = ui.new_table(
        "将执行的操作（DRY-RUN，未实际调用 Steam）" if dry_run else "操作明细",
        ["动作", "账号", "游戏(AppID)", "报价(CNY)", "状态", "原因 / 结果"],
    )
    for action in planned:
        price = f"¥{action.price_cny:.2f}" if action.price_cny is not None else "-"
        key = (action.account_id, action.action, action.appid)
        if dry_run:
            status = "[cyan]计划[/cyan]"
            detail = action.reason
        elif key in failed_map:
            status = "[red]✗ 失败[/red]"
            detail = f"{action.reason}\n[red]{failed_map[key]}[/red]"
        elif key in succeeded_keys:
            status = "[green]✓ 成功[/green]"
            detail = action.reason
        else:
            status = "[dim]未执行[/dim]"
            detail = action.reason
        action_table.add_row(
            ui.ACTION_STYLE.get(action.action, ui.esc(action.action)),
            ui.esc(action.account_label),
            f"{ui.esc(action.game_name or f'App {action.appid}')} ({action.appid})",
            price,
            status,
            ui.esc(detail),
        )
    ui.console.print(action_table)

    if dry_run:
        ui.console.print(
            Panel(
                f"[yellow]DRY-RUN：以上 {len(planned)} 条操作仅作展示，未调用 Steam 增删接口、未修改愿望单。[/yellow]\n"
                "[dim]说明：本次扫描结果（成员缓存/报价/汇率）仍会写入本地数据库，便于 report 查看。[/dim]",
                title="DRY-RUN",
                border_style="yellow",
            )
        )
    elif execution:
        ok_count = len(execution.succeeded)
        fail_count = len(execution.failed)
        style = "green" if fail_count == 0 else "red"
        ui.console.print(
            Panel(
                f"成功 {ok_count} 条，失败 {fail_count} 条。"
                + ("\n失败账号多半是缺少/过期的商店 Cookie，可用 `steam-manager account set-cookie` 更新后重跑 sync。" if fail_count else ""),
                title="执行结果",
                border_style=style,
            )
        )


@wishlist_app.command("sync")
def wishlist_sync(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="只展示将执行的增删操作，不调用 Steam 写接口"),
    account: Optional[List[str]] = typer.Option(None, "--account", "-a", help="只处理指定账号别名（可重复；默认全部启用账号）"),
    refresh_rates: bool = typer.Option(False, "--refresh-rates", help="忽略今日汇率缓存，强制重新获取汇率"),
) -> None:
    """扫描各账号愿望单与地区报价 → 比价 → 自动增删愿望单。"""
    app_ctx = _ctx(ctx)
    service = app_ctx.wishlist_service()
    ui.info(
        f"开始愿望单同步：容差 ¥{service.tolerance_cny:.2f}；每请求随机延迟 "
        f"{app_ctx.retry_policy.min_delay:g}–{app_ctx.retry_policy.max_delay:g} 秒，失败最多重试 "
        f"{app_ctx.retry_policy.max_retries} 次" + ("；[DRY-RUN]" if dry_run else "")
    )
    try:
        outcome = service.sync(dry_run=dry_run, account_labels=account, force_rates=refresh_rates)
    except ValueError as exc:
        ui.error(str(exc))
        raise typer.Exit(code=1)
    _render_sync_outcome(app_ctx, outcome, dry_run)
    if outcome.execution and outcome.execution.failed:
        raise typer.Exit(code=1)


@wishlist_app.command("report")
def wishlist_report(
    ctx: typer.Context,
    appid: Optional[int] = typer.Option(None, "--appid", help="只查看指定 AppID"),
    limit: int = typer.Option(50, "--limit", min=0, help="最多展示游戏数（0 表示全部）"),
    history: int = typer.Option(8, "--history", min=0, help="同时显示最近 N 条审计日志（0 表示不显示）"),
) -> None:
    """离线展示比价报告与调度计划（不发起网络请求）。"""
    app_ctx = _ctx(ctx)
    service = app_ctx.wishlist_service()
    reports = service.build_report()
    if appid is not None:
        reports = [r for r in reports if r.appid == appid]
    if not reports:
        ui.info("没有可报告的愿望单数据：请先运行 `steam-manager wishlist sync`（可加 --dry-run 只扫描比价）。")
        return

    labels = {a.id: a.label for a in app_ctx.repos.accounts.list_all()}
    members = app_ctx.repos.wishlist.wishlist_accounts_by_appid()
    total = len(reports)
    shown = reports if limit == 0 else reports[:limit]

    table = ui.new_table(
        f"愿望单比价报告（离线；容差 ¥{service.tolerance_cny:.2f}；★=目标账号）",
        ["AppID", "游戏", "最低价", "各账号报价", "当前在愿望单", "调度动作", "备注"],
    )
    for report in shown:
        target_ids = set(report.decision.target_account_ids)
        offer_lines = []
        for offer in sorted(report.offers, key=lambda o: labels.get(o.account_id, str(o.account_id))):
            star = "★ " if offer.account_id in target_ids else "  "
            offer_lines.append(
                f"{star}{ui.esc(offer.account_label)}: "
                f"{ui.format_price(offer.price_cny, currency=offer.currency, price_minor=offer.price_minor, available=offer.available)}"
            )
        if not offer_lines:
            offer_lines.append("[dim]无报价记录[/dim]")
        member_labels = [labels.get(i, f"#{i}") for i in members.get(report.appid, []) if i in labels]
        min_price = f"¥{report.decision.min_price_cny:.2f}" if report.decision.min_price_cny is not None else "-"
        table.add_row(
            str(report.appid),
            ui.esc(report.game_name or f"App {report.appid}"),
            min_price,
            "\n".join(offer_lines),
            ui.esc("、".join(member_labels)) if member_labels else "[dim]-[/dim]",
            _action_summary(report.decision.actions),
            ui.esc("\n".join(report.decision.notes)) if report.decision.notes else "[dim]-[/dim]",
        )
    ui.console.print(table)
    if len(shown) < total:
        ui.info(f"共 {total} 款游戏，仅展示前 {len(shown)} 款；使用 --limit 0 查看全部。")
    else:
        ui.info(f"共 {total} 款游戏。")

    if history > 0:
        entries = app_ctx.repos.audit.recent(history)
        if entries:
            audit_table = ui.new_table(f"最近 {len(entries)} 条增删审计日志", ["时间", "账号", "动作", "AppID", "结果", "详情"])
            result_style = {"success": "[green]成功[/green]", "failed": "[red]失败[/red]", "auth_error": "[red]会话失效[/red]"}
            for entry in entries:
                audit_table.add_row(
                    entry.created_at,
                    ui.esc(entry.account_label),
                    ui.ACTION_STYLE.get(entry.action, ui.esc(entry.action)),
                    str(entry.appid),
                    result_style.get(entry.result, ui.esc(entry.result)),
                    ui.esc(entry.detail),
                )
            ui.console.print(audit_table)
