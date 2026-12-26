"""顶层子命令 ``search`` 与 ``launch``：游戏搜索 + 归属选择 + 账号切换启动。"""

from __future__ import annotations

import logging
from typing import List, Optional

import typer
from rich.panel import Panel

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.library.resolver import SOURCE_LABELS, GameHit, Resolution
from steam_manager.switcher import elevation
from steam_manager.switcher.paths import steam_exe_path

logger = logging.getLogger(__name__)


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def _hit_description(hit: GameHit) -> str:
    """搜索结果的一行描述（用于交互选择）。"""
    direct = f"直接拥有：{'、'.join(hit.direct_accounts)}" if hit.direct_accounts else "无直接拥有"
    family = f"家庭库：{'、'.join(hit.family_accounts)}" if hit.family_accounts else "无家庭库"
    return f"{hit.game_name}（AppID {hit.appid}）｜{direct}｜{family}"


def search_cmd(
    ctx: typer.Context,
    keyword: str = typer.Argument(..., help="游戏名关键字（中文名 / 英文名 / 常见俗称）或 AppID"),
    limit: int = typer.Option(20, "--limit", "-n", min=1, help="最多展示条数"),
) -> None:
    """在已扫描的多账号游戏库中搜索游戏（支持中文名、英文名、常见俗称与 AppID）。"""
    app_ctx = _ctx(ctx)
    resolver = app_ctx.resolver()
    hits = resolver.search(keyword)
    if not hits:
        ui.warn(
            f"未找到匹配 “{keyword}” 的游戏。请确认已运行 `steam-manager library scan`（会补全中文名），"
            "并确认游戏存在于已启用账号的直接库或家庭库中；也可改用英文名或 AppID 搜索。"
        )
        raise typer.Exit(code=1)
    shown = hits[:limit]
    table = ui.new_table(f"搜索 “{keyword}”：共 {len(hits)} 个匹配", ["AppID", "游戏", "直接拥有账号", "家庭库可见账号"])
    for hit in shown:
        table.add_row(
            str(hit.appid),
            ui.esc(hit.game_name),
            ui.esc("、".join(hit.direct_accounts)) if hit.direct_accounts else "[dim]-[/dim]",
            ui.esc("、".join(hit.family_accounts)) if hit.family_accounts else "[dim]-[/dim]",
        )
    ui.console.print(table)
    if len(shown) < len(hits):
        ui.info(f"仅显示前 {len(shown)} 个匹配；使用 --limit 调整。")
    ui.info("使用 `steam-manager launch <游戏名或AppID>` 选择账号并启动。")


def _choose_game(target: str, hits: list) -> Optional[GameHit]:
    """从搜索结果中确定唯一游戏：AppID 精确匹配 > 唯一命中 > 交互选择。"""
    exact = [h for h in hits if str(h.appid) == target.strip()]
    if exact:
        return exact[0]
    if len(hits) == 1:
        return hits[0]
    options = hits[:30]
    idx = ui.select_index(
        f"“{target}” 匹配到 {len(hits)} 个游戏，请选择：",
        [_hit_description(h) for h in options],
        default=0,
    )
    return options[idx] if idx >= 0 else None


def _choose_candidate(app_ctx: AppContext, resolution: Resolution, account_option: Optional[str]):
    """按账号选项 / 单一候选 / 交互选择确定启动候选。

    Raises:
        typer.Exit: 账号选项无效。
    """
    candidates = resolution.candidates
    if account_option:
        wanted = account_option.strip()
        matched = [c for c in candidates if c.account_label == wanted]
        if matched:
            return matched[0]
        all_labels = {c.account_label for c in resolution.all_candidates}
        if wanted in all_labels:
            direct_labels = "、".join(c.account_label for c in candidates)
            ui.error(
                f"账号 [{wanted}] 只是家庭库可见账号；当前有账号直接拥有该游戏（{direct_labels}），"
                "按归属优先级只能从直接拥有账号启动。"
            )
        else:
            ui.error(f"账号 [{wanted}] 不在可启动候选内；可选账号：{'、'.join(c.account_label for c in candidates)}")
        raise typer.Exit(code=1)
    if len(candidates) == 1:
        ui.info(f"仅有一个可用账号，自动选择：[{candidates[0].account_label}]")
        return candidates[0]
    resolver = app_ctx.resolver()
    default_idx = resolver.default_candidate_index(resolution)
    labels = [f"{c.account_label}（{c.origin_text}）" for c in candidates]
    idx = ui.select_index("选择启动账号（默认 = 最近使用的账号）：", labels, default=max(default_idx, 0))
    if idx < 0:
        return None
    return candidates[idx]


def _relaunch_args(app_ctx: AppContext, appid: int, account_label: str) -> List[str]:
    """构造以管理员身份重新运行本程序的参数：沿用当前配置、跳过交互确认并标记为提权子进程。"""
    args: List[str] = []
    config_path = getattr(app_ctx.config, "path", None)
    if config_path is not None:
        args += ["--config", str(config_path)]
    args += ["launch", str(appid), "--account", account_label, "--yes", "--elevated-child"]
    return args


def launch_cmd(
    ctx: typer.Context,
    target: str = typer.Argument(..., help="游戏名关键字（中文名 / 英文名 / 常见俗称）或 AppID"),
    account: Optional[str] = typer.Option(None, "--account", "-a", help="直接指定启动账号别名，跳过交互选择"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过最终确认"),
    elevated_child: bool = typer.Option(False, "--elevated-child", hidden=True, help="内部使用：提权重入的子进程结束时停住窗口"),
) -> None:
    """搜索游戏 → 归属判定 → 选择账号 → 切换并启动（Windows）。"""
    app_ctx = _ctx(ctx)
    try:
        _launch_flow(app_ctx, target, account, yes)
    finally:
        if elevated_child:
            try:
                input("\n按回车关闭此窗口…")
            except (EOFError, KeyboardInterrupt):
                pass


def _launch_flow(app_ctx: AppContext, target: str, account: Optional[str], yes: bool) -> None:
    """launch 的实际流程（提权子进程与普通执行共用）。"""
    resolver = app_ctx.resolver()
    hits = resolver.search(target)
    if not hits:
        ui.warn(
            f"未找到匹配 “{target}” 的游戏。请先运行 `steam-manager library scan`（会补全中文名），"
            "并确认游戏在已启用账号的直接库或家庭库中；也可改用英文名或 AppID。"
        )
        raise typer.Exit(code=1)

    hit = _choose_game(target, hits)
    if hit is None:
        ui.info("已取消")
        return

    resolution = resolver.resolve(hit.appid)
    if resolution is None or not resolution.candidates:
        game_name = resolution.game_name if resolution else hit.game_name
        ui.error(
            f"游戏 {game_name}（AppID {hit.appid}）没有可用启动账号：既没有启用的账号直接拥有它，"
            "也没有家庭库共享记录。请检查账号是否被停用，或重新执行 `steam-manager library scan`。"
        )
        raise typer.Exit(code=1)

    ui.console.print(f"[bold]游戏：[/bold]{ui.esc(resolution.game_name)}（AppID {resolution.appid}）")
    if resolution.has_direct:
        direct_labels = "、".join(c.account_label for c in resolution.candidates)
        ui.info(f"归属：直接拥有 — 可启动账号：{direct_labels}")
    else:
        owners = "、".join(sorted({c.source_account_label or "未知" for c in resolution.candidates}))
        ui.console.print(
            Panel(
                "该游戏来自[bold yellow]家庭库共享[/bold yellow]"
                f"（实际拥有者：{ui.esc(owners)}）。\n"
                "家庭库游戏的可玩性受共享规则限制：同一时间通常只能有一个账号游玩某位成员的游戏库，"
                "且可能受拥有者在线状态影响。",
                title="家庭库提示",
                border_style="yellow",
            )
        )

    chosen = _choose_candidate(app_ctx, resolution, account)
    if chosen is None:
        ui.info("已取消")
        return

    account_obj = app_ctx.repos.accounts.get_by_id(chosen.account_id)
    if account_obj is None or not account_obj.enabled:
        ui.error(f"账号 [{chosen.account_label}] 不存在或已停用")
        raise typer.Exit(code=1)

    if chosen.is_family:
        origin = SOURCE_LABELS.get(chosen.source, chosen.source or "家庭库")
        ui.console.print(
            f"[yellow]提醒：[/yellow] [{ui.esc(chosen.account_label)}] 将通过家庭库游玩"
            f"（{ui.esc(origin)}）；请确保实际拥有者未在同时游玩同一共享库。"
        )

    if not yes and not ui.confirm(
        f"使用账号 [{chosen.account_label}] 启动 {resolution.game_name}（AppID {resolution.appid}）？",
        default=True,
    ):
        ui.info("已取消")
        return

    # Steam 以管理员身份运行（或 steam.exe 勾选了“以管理员身份运行”）时，普通权限进程既关不掉
    # 也起不了 steam.exe（WinError 740 / taskkill 权限不足）：先通过 UAC 以管理员身份重入本命令。
    try:
        steam_exe = steam_exe_path(app_ctx.config)
    except Exception:  # noqa: BLE001 - 找不到 Steam 时交给 LaunchService 给出原始错误
        steam_exe = None
    if steam_exe is not None and elevation.requires_elevation_for_steam(steam_exe):
        logger.info("launch: 检测到 Steam 以管理员身份运行，重新以管理员身份执行启动流程")
        ui.warn(
            "检测到 Steam 以管理员身份运行（或 steam.exe 勾选了“以管理员身份运行”），"
            "当前普通权限无法关闭/启动它。正在请求管理员权限（请在 UAC 弹窗点击“是”），"
            "随后会在新的管理员窗口继续执行启动流程…"
        )
        relaunch = elevation.relaunch_elevated(
            _relaunch_args(app_ctx, resolution.appid, chosen.account_label)
        )
        if not relaunch.started:
            ui.error(
                f"{relaunch.message}。手动解决办法（任选其一）："
                "① 右键“开始使用.cmd”或终端，选择“以管理员身份运行”后再启动游戏；"
                "② 右键 Steam 的 steam.exe → 属性 → 兼容性 → 取消勾选“以管理员身份运行”，"
                "确定并重启 Steam（推荐，之后无需每次授权）。"
            )
            raise typer.Exit(code=1)
        if relaunch.exit_code == 0:
            ui.info("管理员窗口已完成启动流程。")
        else:
            ui.error(f"管理员窗口中的启动流程未成功（退出码 {relaunch.exit_code}），请查看该窗口中的提示。")
        raise typer.Exit(code=relaunch.exit_code)

    def notify(message: str) -> None:
        ui.console.print(f"[cyan]▸ {ui.esc(message)}[/cyan]")
        logger.info("launch: %s", message)

    service = app_ctx.launch_service(notify=notify)
    try:
        result = service.launch(account_obj, resolution.appid, resolution.game_name)
    except Exception as exc:  # noqa: BLE001 - CLI 统一友好报错
        logger.warning("启动 %s（AppID %s）失败：%s", resolution.game_name, resolution.appid, exc)
        ui.error(str(exc))
        raise typer.Exit(code=1)

    if result.switched:
        mode = "切换账号后启动"
    elif result.same_account:
        mode = "当前账号直接启动"
    else:  # pragma: no cover - 目前两种结果必居其一
        mode = "启动"
    ui.console.print(
        Panel(
            f"已向 Steam 发送启动指令：{ui.esc(result.game_name)}（AppID {result.appid}）\n"
            f"账号：{ui.esc(result.account_label)}｜方式：{mode}"
            + ("｜已处理 Steam Guard" if result.guard_used else "")
            + "\n[dim]提示：自动切换依赖客户端已保存登录令牌（登录时勾选“记住我”），"
            "且该账号至少在本机成功登录过一次。[/dim]",
            title="启动完成",
            border_style="green",
        )
    )
