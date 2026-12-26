"""``steam-manager library`` 子命令：扫描游戏库（含家庭库两阶段）与列表查看。"""

from __future__ import annotations

from typing import List, Optional

import typer
from rich.panel import Panel

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.library.localizer import AppNameLocalizer, LocalizeResult
from steam_manager.library.resolver import SOURCE_LABELS
from steam_manager.storage.models import Account

library_app = typer.Typer(help="多账号游戏库：扫描、家庭库两阶段方案、列表查看", no_args_is_help=True)


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def _select_accounts(app_ctx: AppContext, labels: Optional[List[str]]) -> List[Account]:
    """取启用账号；labels 非空时校验并过滤。

    Raises:
        typer.Exit: 指定了不存在/已停用的账号。
    """
    accounts = app_ctx.repos.accounts.list_all(enabled_only=True)
    if not labels:
        return accounts
    wanted = {label.strip() for label in labels if label.strip()}
    known = {a.label for a in accounts}
    unknown = wanted - known
    if unknown:
        ui.error(
            f"未知或已停用的账号：{', '.join(sorted(unknown))}；可用账号：{', '.join(sorted(known)) or '无'}"
        )
        raise typer.Exit(code=1)
    return [a for a in accounts if a.label in wanted]


@library_app.command("scan")
def library_scan(
    ctx: typer.Context,
    account: Optional[List[str]] = typer.Option(None, "--account", "-a", help="只扫描指定账号别名（可重复；默认全部启用账号）"),
    family: bool = typer.Option(
        True,
        "--family/--no-family",
        help="是否同时执行家庭库两阶段扫描（A：家庭组/手动列表推算；B：本机 Steam 缓存解析）",
    ),
) -> None:
    """扫描每个账号直接拥有的游戏，并执行家庭库两阶段扫描。"""
    app_ctx = _ctx(ctx)
    accounts = _select_accounts(app_ctx, account)
    if not accounts:
        ui.warn("没有启用的账号，请先使用 `steam-manager account add` 添加账号")
        raise typer.Exit(code=1)

    ui.info(f"扫描 {len(accounts)} 个账号的直接拥有游戏（IPlayerService/GetOwnedGames，每次请求带限速与重试）…")
    result = app_ctx.library_scanner().scan_accounts(accounts)
    if result.scanned:
        counts = "、".join(f"{label}({result.game_counts.get(label, 0)})" for label in result.scanned)
        ui.ok(f"直接拥有游戏已更新：{counts}")

    api: dict = {}
    inferred: dict = {}
    local: dict = {}
    if family:
        ui.info("执行家庭库扫描：Steam 家庭组接口（主）+ 阶段 A 推算 + 阶段 B 旧版本地缓存…")
        fam = app_ctx.family_service().scan_all()
        api, inferred, local = fam.api, fam.inferred, fam.local
        if api:
            ui.ok("Steam 家庭组接口：" + "、".join(f"{label}({count})" for label, count in api.items()))
        if inferred:
            ui.ok("阶段 A 推算完成：" + "、".join(f"{label}({count})" for label, count in inferred.items()))
        if local:
            ui.ok("阶段 B 本地缓存解析完成：" + "、".join(f"{label}({count})" for label, count in local.items()))
        if not api and not inferred and not local:
            ui.warn(
                "家庭库扫描未产出记录：请确认各账号已扫码登录（用于 Steam 家庭组接口）且确实已加入 Steam 家庭组；"
                "旧版客户端也可在配置中提供 family.groups / family.manual_shared"
            )
    else:
        ui.info("已跳过家庭库扫描（--no-family）")

    localize = LocalizeResult()
    if app_ctx.repos.library.list_games():
        ui.info("补全游戏中文名称（商店接口，用于中文搜索与展示）…")
        localizer = AppNameLocalizer(store_api=app_ctx.store_api, repos=app_ctx.repos, warn=app_ctx.warn)
        localize = localizer.localize()
        if localize.requested:
            ui.ok(f"中文名补全完成：新增/更新 {localize.updated} 个（共查询 {localize.requested} 个）")

    summary_lines = [
        f"直接拥有扫描：成功 {len(result.scanned)} 个账号，跳过 {len(result.skipped)} 个账号",
        f"Steam 家庭组接口：{sum(api.values()) if api else 0} 条家庭库记录",
        f"阶段 A 推算：{sum(inferred.values()) if inferred else 0} 条家庭库记录",
        f"阶段 B 本地缓存：{sum(local.values()) if local else 0} 条家庭库记录",
        f"中文名补全：{localize.updated} 个",
        "[dim]随后可用 `steam-manager search <中文名/英文名/AppID>` 搜索，或用 `steam-manager library list` 查看[/dim]",
    ]
    ui.console.print(Panel("\n".join(summary_lines), title="游戏库扫描结果", border_style="cyan"))


@library_app.command("list")
def library_list(
    ctx: typer.Context,
    account: Optional[str] = typer.Option(None, "--account", "-a", help="只看指定账号别名"),
    family_only: bool = typer.Option(False, "--family-only", help="只看家庭库中可见的游戏"),
    search: Optional[str] = typer.Option(None, "--search", "-s", help="按名称关键字或 AppID 过滤"),
    limit: int = typer.Option(40, "--limit", min=0, help="最多显示条数（0 表示全部）"),
    show_source: bool = typer.Option(False, "--source", help="显示记录来源与实际拥有者"),
) -> None:
    """列出已扫描的游戏库记录（直接拥有 + 家庭库可见）。"""
    app_ctx = _ctx(ctx)
    enabled = app_ctx.repos.accounts.list_all(enabled_only=True)
    labels = {a.id: a.label for a in enabled}
    if account:
        matched = [a for a in enabled if a.label == account.strip()]
        if not matched:
            ui.error(f"未找到启用的账号：[{account}]")
            raise typer.Exit(code=1)
        target_ids = {matched[0].id}
    else:
        target_ids = set(labels)

    rows = [
        g
        for g in app_ctx.repos.library.list_games(family_only=True if family_only else None)
        if g.account_id in target_ids
    ]
    zh_names = app_ctx.repos.app_names.all_names()
    if search:
        keyword = search.strip().lower()
        rows = [
            g
            for g in rows
            if keyword in (g.name or "").lower()
            or keyword in (zh_names.get(g.appid) or "").lower()
            or keyword == str(g.appid)
        ]
    if not rows:
        ui.info("没有匹配的游戏库记录。先运行 `steam-manager library scan`（或去掉过滤条件）。")
        return

    rows.sort(key=lambda g: (g.is_family_shared, (g.name or "").lower(), labels.get(g.account_id, "")))
    total = len(rows)
    shown = rows if limit == 0 else rows[:limit]
    direct_total = sum(1 for g in rows if not g.is_family_shared)
    family_total = total - direct_total

    columns = ["账号", "AppID", "游戏", "归属"]
    if show_source:
        columns += ["来源", "实际拥有者"]
    columns.append("扫描时间")
    table = ui.new_table(
        f"游戏库（共 {total} 条：直接拥有 {direct_total}，家庭库 {family_total}）",
        columns,
    )
    for game in shown:
        owner_label = labels.get(game.source_account_id, f"#{game.source_account_id}") if game.source_account_id else "-"
        row = [
            ui.esc(labels.get(game.account_id, f"#{game.account_id}")),
            str(game.appid),
            ui.esc(zh_names.get(game.appid) or game.name or f"App {game.appid}"),
            "[yellow]家庭库[/yellow]" if game.is_family_shared else "[green]直接拥有[/green]",
        ]
        if show_source:
            row += [ui.esc(SOURCE_LABELS.get(game.source, game.source)), ui.esc(owner_label)]
        row.append(ui.esc(game.scanned_at))
        table.add_row(*row)
    ui.console.print(table)
    if len(shown) < total:
        ui.info(f"仅显示前 {len(shown)} 条（共 {total} 条）；使用 --limit 0 查看全部，或用 --search 缩小范围。")
