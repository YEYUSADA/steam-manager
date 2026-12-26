"""``steam-manager account`` 子命令：添加、列出、移除账号，更新商店 Cookie。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

import typer

from steam_manager.auth.session import (
    CookieFormatError,
    load_cookies_file,
    parse_cookie_string,
)
from steam_manager.auth.steam_guard import SteamGuardError, validate_shared_secret
from steam_manager.auth.vault import VaultError
from steam_manager.auth.web_login import SteamWebLogin
from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.cli.login_web import (
    LoginTarget,
    QrLoginOrchestrator,
    build_login_http_client,
    create_login_web_server,
)
from steam_manager.storage.models import Account

account_app = typer.Typer(help="管理 Steam 账号（别名、钱包地区、凭据）", no_args_is_help=True)


def _ctx(ctx: typer.Context) -> AppContext:
    """取出根命令注入的 AppContext。"""
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def validate_steam_id64(value: str) -> str:
    """校验 SteamID64 格式（17 位数字、以 7656 开头）。

    Raises:
        ValueError: 格式不合法。
    """
    text = value.strip()
    if not (text.isdigit() and len(text) == 17 and text.startswith("7656")):
        raise ValueError(
            f"SteamID64 应为 17 位数字且以 7656 开头（例如 76561198000000000），收到：{value!r}"
        )
    return text


def _parse_country(value: Optional[str]) -> Optional[str]:
    """规范化钱包地区（ISO alpha-2 → 小写）；空值返回 None。"""
    if value is None or not value.strip():
        return None
    text = value.strip().lower()
    if not (len(text) == 2 and text.isalpha()):
        raise ValueError(f"钱包地区应为 2 位字母代码（如 cn、us、hk），收到：{value!r}")
    return text


def _parse_currency(value: Optional[str]) -> Optional[str]:
    """规范化钱包货币（ISO 4217 → 大写）；空值返回 None。"""
    if value is None or not value.strip():
        return None
    text = value.strip().upper()
    if not (len(text) == 3 and text.isalpha()):
        raise ValueError(f"钱包货币应为 3 位字母代码（如 CNY、USD、HKD），收到：{value!r}")
    return text


@account_app.command("add")
def account_add(
    ctx: typer.Context,
    label: str = typer.Option(..., "--label", "-l", help="账号别名（唯一，后续命令用它引用账号）"),
    steam_id: str = typer.Option(..., "--steam-id", help="SteamID64（17 位数字）"),
    account_name: str = typer.Option("", "--account-name", help="Steam 登录名（写入 AutoLoginUser 用，需与客户端一致）"),
    country: Optional[str] = typer.Option(None, "--country", help="钱包地区，如 cn / us / hk；缺失时功能一将跳过该账号"),
    currency: Optional[str] = typer.Option(None, "--currency", help="钱包货币，如 CNY / USD / HKD"),
    guard: bool = typer.Option(False, "--guard/--no-guard", help="该账号是否启用了 Steam Guard"),
    enabled: bool = typer.Option(True, "--enabled/--disabled", help="是否参与扫描与调度"),
    password: Optional[str] = typer.Option(None, "--password", help="Steam 密码（可选，仅加密保存，不用于自动登录）"),
    shared_secret: Optional[str] = typer.Option(None, "--shared-secret", help="Steam Guard shared_secret（base64，可选）"),
    cookies_file: Optional[Path] = typer.Option(None, "--cookies-file", help="商店 Cookie 文件（JSON / Netscape cookies.txt / key=value）"),
    cookies: Optional[str] = typer.Option(None, "--cookies", help="直接传 Cookie 字符串（会进入命令历史，建议改用 --cookies-file）"),
    web_api_key: Optional[str] = typer.Option(None, "--web-api-key", help="该账号的 Steam Web API Key（扫描游戏库用）"),
    access_token: Optional[str] = typer.Option(None, "--access-token", help="商店 access_token（愿望单写操作可选）"),
) -> None:
    """添加一个 Steam 账号。"""
    app_ctx = _ctx(ctx)
    try:
        clean_label = label.strip()
        if not clean_label:
            raise ValueError("账号别名不能为空")
        steam_id_clean = validate_steam_id64(steam_id)
        country_clean = _parse_country(country)
        currency_clean = _parse_currency(currency)
        clean_account_name = account_name.strip()
        if shared_secret:
            validate_shared_secret(shared_secret)
        # 提供了 shared_secret 即视为启用 Steam Guard
        effective_guard = bool(guard or shared_secret)
        cookie_dict = None
        if cookies_file and cookies:
            raise ValueError("--cookies-file 与 --cookies 只能二选一")
        if cookies_file:
            cookie_dict = load_cookies_file(cookies_file)
        elif cookies:
            cookie_dict = parse_cookie_string(cookies)
    except (ValueError, CookieFormatError, SteamGuardError, OSError) as exc:
        ui.error(str(exc))
        raise typer.Exit(code=1)

    try:
        account = app_ctx.repos.accounts.add(
            label=clean_label,
            steam_id64=steam_id_clean,
            account_name=clean_account_name,
            wallet_country=country_clean,
            wallet_currency=currency_clean,
            guard_enabled=effective_guard,
            enabled=enabled,
        )
    except sqlite3.IntegrityError:
        ui.error(f"添加失败：别名 [{clean_label}] 或 SteamID64 {steam_id_clean} 已存在")
        raise typer.Exit(code=1)

    try:
        if any(v is not None for v in (password, shared_secret, cookie_dict, web_api_key, access_token)):
            current = app_ctx.secrets.get(account.id)
            current.password = password or None
            current.shared_secret = shared_secret or None
            current.cookies = cookie_dict
            current.web_api_key = web_api_key or None
            current.access_token = access_token or None
            app_ctx.secrets.save(current)
    except VaultError as exc:
        ui.error(f"账号已创建，但凭据加密保存失败：{exc}")
        raise typer.Exit(code=1)

    ui.ok(f"已添加账号 [{account.label}]（SteamID64 {account.steam_id64}）")
    if not country_clean:
        ui.warn("未配置钱包地区：功能一的愿望单扫描与比价会跳过该账号（可删除后重新添加，或直接用 account remove 后重建）")
    if effective_guard and not shared_secret:
        ui.info("已标记启用 Steam Guard 且未配置 shared_secret：切换登录时需要手动完成令牌验证")
    ui.info("下一步：`steam-manager wishlist sync`（功能一）或 `steam-manager library scan`（功能二）")


@account_app.command("list")
def account_list(ctx: typer.Context) -> None:
    """列出全部账号及其本地缓存概况。"""
    app_ctx = _ctx(ctx)
    if not app_ctx.repos.accounts.list_all():
        ui.info("还没有任何账号。使用 `steam-manager account add ...` 添加。")
        return
    table = ui.new_table(
        "Steam 账号",
        ["别名", "SteamID64", "登录名", "钱包(地区/货币)", "Guard", "商店Cookie", "愿望单", "游戏库(直/家)", "状态"],
    )
    for account in app_ctx.repos.accounts.list_all():
        try:
            secrets = app_ctx.secrets.get(account.id)
            cookie_text = "[green]已配置[/green]" if secrets.has_store_session() else "[dim]未配置[/dim]"
            guard_text = ("[yellow]开[/yellow]" + ("+TOTP" if secrets.shared_secret else "（手动）")) if account.guard_enabled else "[dim]关[/dim]"
        except VaultError:
            cookie_text = "[red]解密失败[/red]"
            guard_text = "[red]解密失败[/red]"
        wishlist_count = len(app_ctx.repos.wishlist.list_wishlist(account.id))
        direct, family = app_ctx.repos.library.count_by_account(account.id)
        wallet = f"{account.wallet_country or '-'} / {account.wallet_currency or '-'}"
        table.add_row(
            ui.esc(account.label),
            account.steam_id64,
            ui.esc(account.account_name or "-"),
            ui.esc(wallet),
            guard_text,
            cookie_text,
            str(wishlist_count),
            f"{direct} / {family}",
            "[green]启用[/green]" if account.enabled else "[dim]停用[/dim]",
        )
    ui.console.print(table)


@account_app.command("remove")
def account_remove(
    ctx: typer.Context,
    label: str = typer.Argument(..., help="要移除的账号别名"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过确认"),
) -> None:
    """移除账号及其凭据、愿望单缓存、报价与游戏库记录（审计日志保留）。"""
    app_ctx = _ctx(ctx)
    account: Optional[Account] = app_ctx.repos.accounts.get_by_label(label.strip())
    if account is None:
        ui.error(f"未找到账号别名：[{label}]")
        raise typer.Exit(code=1)
    if not yes and not ui.confirm(
        f"确认移除账号 [{account.label}]（SteamID64 {account.steam_id64}）及其本地凭据与缓存？", default=False
    ):
        ui.info("已取消")
        return
    app_ctx.repos.accounts.remove(account.id)
    ui.ok(f"已移除账号 [{account.label}]；审计日志保留（账号外键已置空）")


@account_app.command("set-cookie")
def account_set_cookie(
    ctx: typer.Context,
    label: str = typer.Argument(..., help="账号别名"),
    cookies_file: Optional[Path] = typer.Option(None, "--file", "-f", help="Cookie 文件（JSON / Netscape / key=value）"),
    cookies: Optional[str] = typer.Option(None, "--cookies", help="直接传 Cookie 字符串"),
    access_token: Optional[str] = typer.Option(None, "--access-token", help="同时更新商店 access_token"),
) -> None:
    """更新账号的商店会话 Cookie（愿望单 add/remove 需要）。"""
    app_ctx = _ctx(ctx)
    account = app_ctx.repos.accounts.get_by_label(label.strip())
    if account is None:
        ui.error(f"未找到账号别名：[{label}]")
        raise typer.Exit(code=1)
    if not cookies_file and not cookies:
        ui.error("请通过 --file 或 --cookies 提供 Cookie")
        raise typer.Exit(code=1)
    try:
        cookie_dict = load_cookies_file(cookies_file) if cookies_file else parse_cookie_string(cookies or "")
    except (CookieFormatError, OSError) as exc:
        ui.error(str(exc))
        raise typer.Exit(code=1)
    try:
        changes = {"cookies": cookie_dict}
        if access_token is not None:
            changes["access_token"] = access_token or None
        app_ctx.secrets.update(account.id, **changes)  # type: ignore[arg-type]
    except VaultError as exc:
        ui.error(str(exc))
        raise typer.Exit(code=1)
    ui.ok(f"已更新账号 [{account.label}] 的商店 Cookie（keys: {', '.join(sorted(cookie_dict))}）")


@account_app.command("login")
def account_login(
    ctx: typer.Context,
    labels: Optional[List[str]] = typer.Argument(
        None, help="要授权的账号别名（缺省 = 所有尚未配置商店 Cookie 的启用账号）"
    ),
    port: int = typer.Option(8765, "--port", help="本地授权页面端口（0 = 自动分配）"),
    qr_timeout: float = typer.Option(180.0, "--timeout", help="单张二维码等待扫码的秒数，超时自动刷新"),
    browser: bool = typer.Option(True, "--browser/--no-browser", help="启动后自动用默认浏览器打开授权页"),
    max_wait: float = typer.Option(0.0, "--max-wait", help="整次授权最长等待秒数（0 = 不限制，可 Ctrl+C 中止）"),
) -> None:
    """扫码授权获取商店 Cookie（本地网页展示二维码，用 Steam 手机令牌确认，无需密码）。

    授权页打开后，请用对应账号的 Steam 手机令牌扫描二维码并确认；成功后 Cookie 会
    加密保存到本地凭据仓库，供 ``wishlist sync`` 的增删操作使用。
    """
    app_ctx = _ctx(ctx)
    accounts: List[Account] = []
    if labels:
        for raw in labels:
            account = app_ctx.repos.accounts.get_by_label(raw.strip())
            if account is None:
                ui.error(f"未找到账号别名：[{raw}]")
                raise typer.Exit(code=1)
            accounts.append(account)
    else:
        for account in app_ctx.repos.accounts.list_all():
            if not account.enabled:
                continue
            try:
                secrets = app_ctx.secrets.get(account.id)
            except VaultError as exc:
                ui.warn(f"账号 [{account.label}] 的凭据无法解密，跳过：{exc}")
                continue
            if not secrets.has_store_session():
                accounts.append(account)
        if not accounts:
            ui.info("所有启用的账号都已配置商店 Cookie，无需重新授权；如需强制刷新请显式指定账号别名。")
            return

    proxy = app_ctx.config.get("http.proxy") or None
    http_timeout = float(app_ctx.config.get("http.timeout_seconds", 20.0))
    http_client = build_login_http_client(proxy=str(proxy) if proxy else None, timeout=http_timeout)
    login = SteamWebLogin(http_client)
    targets = [LoginTarget(account.id, account.label, account.steam_id64) for account in accounts]
    saved_labels: List[str] = []

    def _on_success(target: LoginTarget, cookies: Dict[str, str]) -> None:
        """在后台线程中保存该账号的商店 Cookie（失败会由状态机记为失败）。"""
        app_ctx.secrets.update(target.account_id, cookies=cookies)
        saved_labels.append(target.label)

    orchestrator = QrLoginOrchestrator(targets, login, _on_success, qr_timeout=qr_timeout)
    try:
        web = create_login_web_server(orchestrator, port=port).start()
    except OSError as exc:
        http_client.close()
        ui.error(f"无法监听本地端口 {port}：{exc}")
        raise typer.Exit(code=1)
    try:
        ui.info(f"授权页已启动：{web.url}")
        ui.console.print(
            "[dim]请用对应账号的 Steam 手机令牌扫描页面上的二维码并确认登录；"
            "确认后自动保存该账号的商店 Cookie 并切换到下一个账号。Ctrl+C 可中止。[/dim]"
        )
        ui.console.print(f"[dim]待授权账号（{len(targets)} 个）：{'、'.join(t.label for t in targets)}[/dim]")
        if browser:
            try:
                import webbrowser

                webbrowser.open(web.url)
            except Exception:  # noqa: BLE001 - 打不开浏览器不影响手动访问
                pass
        orchestrator.start()
        wait_limit = max_wait if max_wait and max_wait > 0 else None
        try:
            finished = orchestrator.wait(wait_limit)
        except KeyboardInterrupt:
            finished = False
            ui.warn("收到中断信号，正在停止授权流程…")
        if not finished:
            orchestrator.stop()
            orchestrator.wait(15.0)
        snapshot = orchestrator.snapshot()
        table = ui.new_table("商店 Cookie 扫码授权结果", ["账号", "SteamID64", "结果", "说明"])
        failed = 0
        for item in snapshot["items"]:
            status = item["status"]
            if status == "done":
                result_text = "[green]成功[/green]"
                note = item.get("message") or "已保存商店 Cookie"
            else:
                failed += 1
                result_text = "[red]未完成[/red]"
                note = item.get("message") or ("已中止" if not finished else "未授权")
            table.add_row(ui.esc(item["label"]), item["steam_id64"], result_text, ui.esc(str(note)))
        ui.console.print(table)
        if not finished and not saved_labels:
            ui.warn("授权流程未完成。请重新运行 `steam-manager account login`（或检查网络/代理后重试）。")
            raise typer.Exit(code=1)
        if failed:
            ui.warn(f"{failed} 个账号未完成授权；可重新运行 `steam-manager account login {' '.join(i['label'] for i in snapshot['items'] if i['status'] != 'done')}` 重试。")
            raise typer.Exit(code=1)
        ui.ok(f"全部 {len(saved_labels)} 个账号已获取并保存商店 Cookie。")
    finally:
        try:
            web.close()
        finally:
            http_client.close()
