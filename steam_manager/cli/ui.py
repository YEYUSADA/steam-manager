"""Rich 终端 UI 基础组件：统一控制台、告警输出、交互选择、价格格式化。"""

from __future__ import annotations

from typing import Any, Optional, Sequence

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm, Prompt
from rich.table import Table

from steam_manager.steam_api.exchange import minor_unit_exponent

# 全局控制台：所有命令共用，保证输出风格统一
console = Console()

# 决策标记的文字与样式
DECISION_TAG_TARGET = "[green]目标[/green]"
DECISION_TAG_EXPENSIVE = "[yellow]高于最低[/yellow]"
DECISION_TAG_UNAVAILABLE = "[red]不可用[/red]"

ACTION_STYLE = {"add": "[green]添加[/green]", "remove": "[yellow]移除[/yellow]"}


def esc(value: Any) -> str:
    """转义动态文本中的 Rich 标记字符（游戏名/账号别名可能含 ``[``）。"""
    if value is None:
        return "-"
    return escape(str(value))


def info(message: str) -> None:
    """输出普通提示。"""
    console.print(f"[cyan]• {esc(message)}[/cyan]")


def ok(message: str) -> None:
    """输出成功提示。"""
    console.print(f"[green]✓ {esc(message)}[/green]")


def warn(message: str) -> None:
    """输出告警。"""
    console.print(f"[yellow]⚠ {esc(message)}[/yellow]")


def error(message: str) -> None:
    """输出错误。"""
    console.print(f"[red]✗ {esc(message)}[/red]")


def new_table(title: str, columns: Sequence[str], *, box_style: Any = box.SIMPLE_HEAVY) -> Table:
    """创建统一样式的表格（标题加粗、表头青色、首列不换行）。"""
    table = Table(title=title, title_justify="left", box=box_style, header_style="bold cyan", show_lines=False)
    for index, column in enumerate(columns):
        table.add_column(column, no_wrap=(index == 0))
    return table


def select_index(title: str, labels: Sequence[str], *, default: int = 0) -> int:
    """Rich 交互式单选列表。

    Args:
        title: 选择提示标题
        labels: 选项文本列表（按 1..N 展示，额外提供 0=取消）
        default: 默认选中的下标（0-based），越界时归零

    Returns:
        选中的下标（0-based）；用户选择取消返回 -1。
    """
    if not labels:
        return -1
    default = default if 0 <= default < len(labels) else 0
    console.print(f"[bold]{esc(title)}[/bold]")
    for number, label in enumerate(labels, start=1):
        marker = " [green](默认)[/green]" if number - 1 == default else ""
        console.print(f"  [cyan]{number}[/cyan]. {esc(label)}{marker}")
    console.print("  [dim]0[/dim]. 取消")
    choices = [str(i) for i in range(0, len(labels) + 1)]
    answer = Prompt.ask(
        ":mag: 请输入序号",
        choices=choices,
        default=str(default + 1),
        show_choices=False,
    )
    selected = int(answer)
    return selected - 1 if selected > 0 else -1


def confirm(question: str, *, default: bool = False) -> bool:
    """Rich 是/否确认。"""
    return bool(Confirm.ask(f"[bold yellow]{esc(question)}[/bold yellow]", default=default))


def format_price(
    price_cny: Optional[float],
    *,
    currency: Optional[str] = None,
    price_minor: Optional[int] = None,
    available: bool = True,
) -> str:
    """把报价格式化为终端展示文本（含原币种金额）。

    Args:
        price_cny: 折合人民币（None 表示汇率缺失/无报价）
        currency: 原始货币代码
        price_minor: 原始最小货币单位价格
        available: 该地区是否可售

    Returns:
        带 Rich 样式标记的展示字符串。
    """
    if not available:
        return "[dim]锁区/不可用[/dim]"
    if price_cny is None:
        return "[red]汇率缺失[/red]"
    if price_minor == 0:
        return "[green]免费[/green]"
    text = f"¥{price_cny:.2f}"
    if currency and price_minor is not None:
        exponent = minor_unit_exponent(currency)
        original = price_minor / float(10 ** exponent)
        text += f" [dim]({esc(currency)} {original:.{exponent}f})[/dim]"
    return text


def format_original_price(currency: Optional[str], price_minor: Optional[int]) -> str:
    """格式化原始币种价格（用于报告表格的“原价”列）。"""
    if not currency or price_minor is None:
        return "-"
    exponent = minor_unit_exponent(currency)
    return f"{esc(currency)} {price_minor / float(10 ** exponent):.{exponent}f}"
