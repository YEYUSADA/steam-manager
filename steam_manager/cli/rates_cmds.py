"""``steam-manager rates`` 子命令：查看与强制刷新汇率。"""

from __future__ import annotations

from datetime import date
from typing import Dict, List

import typer

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.steam_api.exchange import RateQuote

rates_app = typer.Typer(help="汇率查看与刷新（默认每日首次同步会自动获取当天汇率）", no_args_is_help=True)

SOURCE_TEXT: Dict[str, str] = {
    "exchangerate_api": "第三方市场汇率",
    "steam_store": "Steam 区域定价反推（仅降级）",
    "stale_cache": "历史缓存",
    "identity": "基准货币",
}


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def _target_currencies(app_ctx: AppContext) -> List[str]:
    """需要汇率的货币集合：全部启用账号的钱包货币 + 基准货币。"""
    base = str(app_ctx.config.get("exchange.base_currency", "CNY")).upper()
    currencies = {
        str(account.wallet_currency).upper()
        for account in app_ctx.repos.accounts.list_all(enabled_only=True)
        if account.wallet_currency
    }
    currencies.add(base)
    return sorted(currencies)


def _render(quotes: List[RateQuote], title: str) -> None:
    """展示汇率表。"""
    table = ui.new_table(title, ["货币", "1 单位货币 = ? CNY", "来源", "汇率日期", "状态"])
    for quote in quotes:
        status = "[yellow]历史缓存[/yellow]" if quote.stale else "[green]今日生效[/green]"
        if quote.source == "identity":
            status = "[dim]基准[/dim]"
        table.add_row(
            ui.esc(quote.currency),
            f"{quote.rate:.6f}",
            ui.esc(SOURCE_TEXT.get(quote.source, quote.source)),
            ui.esc(quote.rate_date),
            status,
        )
    ui.console.print(table)


@rates_app.command("refresh")
def rates_refresh(ctx: typer.Context) -> None:
    """强制联网刷新全部账号所需货币的汇率，并按新汇率重算数据库内历史报价。"""
    app_ctx = _ctx(ctx)
    service = app_ctx.wishlist_service()
    currencies = _target_currencies(app_ctx)
    ui.info("正在联网刷新汇率（忽略今日缓存）：" + "、".join(currencies) + " …")
    refreshed: Dict[str, RateQuote] = service.scanner.rates.refresh_daily(currencies, force=True)
    quotes = [refreshed[c] for c in currencies if c in refreshed]
    if not quotes:
        ui.warn("未获取到任何汇率（请检查网络/代理配置）")
        raise typer.Exit(code=1)
    _render(quotes, "汇率（已刷新）")
    stale = [q.currency for q in quotes if q.stale and q.source != "identity"]
    if stale:
        ui.warn("以下货币未能获取今日汇率，正在使用历史缓存：" + "、".join(stale))
    updated = service.reprice_quotes()
    ui.ok(f"已按当前汇率重算历史报价：更新 {updated} 条（数据库中全量报价已同步）")
    ui.info("下次运行 `wishlist sync`（或菜单“预览比价”）时会使用上述汇率。")


@rates_app.command("show")
def rates_show(ctx: typer.Context) -> None:
    """查看当前生效的汇率（只读，不联网）。"""
    app_ctx = _ctx(ctx)
    base = str(app_ctx.config.get("exchange.base_currency", "CNY")).upper()
    today = date.today().isoformat()
    today_rows = {row.quote: row for row in app_ctx.repos.rates.rates_for_date(base, today)}
    quotes: List[RateQuote] = []
    for currency in _target_currencies(app_ctx):
        if currency == base:
            quotes.append(RateQuote(currency, 1.0, "identity", today, False))
            continue
        row = today_rows.get(currency)
        if row is not None:
            quotes.append(RateQuote(currency, row.rate, row.source, row.rate_date, False))
            continue
        stale_row = app_ctx.repos.rates.latest_for_quote(base, currency)
        if stale_row is not None:
            quotes.append(
                RateQuote(currency, stale_row.rate, "stale_cache", stale_row.rate_date, True)
            )
    if not quotes:
        ui.warn("数据库里没有任何汇率记录；请先运行 `steam-manager rates refresh`")
        raise typer.Exit(code=1)
    _render(quotes, f"汇率（基准 {base}；只读，不联网）")
    ui.info("需要立即更新请运行 `steam-manager rates refresh`（或菜单“更新汇率”）。")
