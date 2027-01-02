"""可视化界面的本地 HTTP 服务（仅监听 127.0.0.1，浏览器访问）。

- 静态页面：``steam_manager/gui/static/``（Steam 风格前端，纯 HTML/CSS/JS，无外部依赖）；
- JSON API：``/api/*``（数据汇总、账号、配置、商店搜索、后台任务、扫码登录、图片代理）；
- 图片代理：``/api/image/<appid>/<type>``，通过配置的代理下载 Steam CDN 图片并缓存到
  数据目录 ``cache/images/``（这样即使浏览器没有走代理也能显示游戏图片）。
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import re
import socket
import sqlite3
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from rich.console import Console

from steam_manager import __version__
from steam_manager.auth.account_binder import (
    DEFAULT_API_KEY_DOMAIN,
    AccountBinder,
    AccountBindError,
)
from steam_manager.auth.password_login import (
    PasswordLoginError,
    SteamPasswordLogin,
    build_cookie_http_client,
)
from steam_manager.auth.session_guard import SessionGuard
from steam_manager.auth.steam_guard import SteamGuardError, validate_shared_secret
from steam_manager.auth.vault import VaultError
from steam_manager.auth.web_login import SteamWebLogin, WebLoginError
from steam_manager.cli.account_cmds import (
    _parse_country,
    _parse_currency,
    _resolve_or_create_account,
    validate_steam_id64,
)
from steam_manager.cli.context import AppContext
from steam_manager.cli.login_web import LoginTarget, QrLoginOrchestrator, build_login_http_client
from steam_manager.config import Config
from steam_manager.gui import data as gui_data
from steam_manager.gui import diagnostics as gui_diagnostics
from steam_manager.gui.images import ImageCache, ImageNotFound
from steam_manager.gui.jobs import (
    JobBusyError,
    JobManager,
    finish_external_job,
    job_launch,
    job_library_scan,
    job_rates_refresh,
    job_steampy_live,
    job_wishlist_add,
    job_wishlist_remove,
    job_wishlist_sync,
)
from steam_manager.gui.store_gateway import StoreGateway
from steam_manager.gui.store_proxy import StoreProxy
from steam_manager.steam_api.proxy import resolve_proxy, resolve_proxy_info
from steam_manager.steam_api.ratelimit import policy_from_config

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_IMAGE_RE = re.compile(r"^/api/image/(\d+)/([a-z_]+)$")


class LoginController:
    """界面内的扫码登录状态机：一张二维码、扫码后自动识别账号并完成绑定。

    流程：生成二维码 → 手机 Steam 令牌扫码确认 → 换取商店/社区 Cookie →
    按 SteamID64 自动识别（或新建）账号 → 自动绑定登录名、钱包地区/货币与 Web API Key →
    提示用户牢记该账号的登录名与密码。整个流程会同步显示在任务队列（kind=qr-login）。
    """

    def __init__(self, config_path: Optional[Path], jobs: Optional[JobManager] = None) -> None:
        self._config_path = config_path
        self._jobs = jobs
        self._lock = threading.RLock()
        self._orchestrator: Optional[QrLoginOrchestrator] = None
        self._ctx: Optional[AppContext] = None
        self._client: Optional[httpx.Client] = None
        self._saved: List[str] = []
        self._closed = True
        self._error: Optional[str] = None
        self._stop_requested = False
        self._profile: Optional[Dict[str, Any]] = None
        self._job: Optional[Any] = None
        self._job_finished = True
        self._last_generation = 0

    def _quiet_ctx(self) -> AppContext:
        quiet = Console(file=io.StringIO(), width=160, force_terminal=False, no_color=True, highlight=False)
        return AppContext.create(self._config_path, console=quiet)

    def _close_resources_locked(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:  # noqa: BLE001
                pass
            self._ctx = None
        self._closed = True

    def _sync_job_locked(self, snap: Dict[str, Any]) -> None:
        """把扫码登录进度同步到任务队列条目（在锁内调用）。"""
        job = self._job
        if job is None or self._job_finished:
            return
        if snap["done"]:
            self._job_finished = True
            if self._saved and self._profile is not None and self._error is None:
                message = (
                    f"扫码登录成功：账号 [{self._profile.get('label')}]"
                    f"（{self._profile.get('account_name') or self._profile.get('label')}）已绑定并保存商店 Cookie；"
                    "请牢记该账号的登录名与密码"
                )
                finish_external_job(
                    job,
                    status="success",
                    result={"message": message, "accounts": [self._profile]},
                    message=message,
                )
            elif self._stop_requested and self._error is None:
                finish_external_job(job, status="cancelled")
            else:
                finish_external_job(job, status="failed", error=self._error or "扫码登录失败：未能在有效期内完成扫码确认")
            return
        generation = int(snap.get("generation") or 0)
        if generation > self._last_generation:
            self._last_generation = generation
            if generation == 1:
                job.set_progress(30, "等待扫码确认")
                job.log("登录二维码已生成：请打开手机 Steam 令牌 → 扫一扫 → 确认登录")
            else:
                job.set_progress(30, "等待扫码确认（二维码已刷新）")
                job.log(f"二维码已刷新（第 {generation} 张）：请重新扫码确认")

    def _status_locked(self) -> Dict[str, Any]:
        if self._orchestrator is None:
            return {
                "active": False,
                "done": True,
                "items": [],
                "active_label": None,
                "generation": 0,
                "saved": [],
                "error": None,
                "result": self._profile,
                "job_id": self._job.id if self._job is not None else None,
            }
        snap = self._orchestrator.snapshot()
        failed = [it for it in snap["items"] if it.get("status") == "failed"]
        error = self._error
        if error is None and snap["done"] and failed:
            error = "；".join(
                f"{it.get('label')}: {it.get('message') or '登录失败'}" for it in failed
            )
        return {
            "active": not snap["done"],
            "done": snap["done"],
            "items": snap["items"],
            "active_label": snap["active_label"],
            "generation": snap["generation"],
            "saved": list(self._saved),
            "error": error,
            "result": self._profile,
            "job_id": self._job.id if self._job is not None else None,
        }

    def status(self) -> Dict[str, Any]:
        """当前登录会话状态；完成时释放网络资源但保留最后结果供页面展示。"""
        with self._lock:
            if self._orchestrator is not None:
                self._sync_job_locked(self._orchestrator.snapshot())
            status = self._status_locked()
            if status["done"] and not self._closed:
                self._close_resources_locked()
            return status

    def start(self) -> Dict[str, Any]:
        """开始一次扫码登录：生成二维码，扫码后自动识别账号、绑定资料并保存 Cookie。"""
        with self._lock:
            if self._orchestrator is not None and not self._orchestrator.snapshot()["done"]:
                raise RuntimeError("已有扫码登录正在进行中，请先完成或停止当前授权")
            self._close_resources_locked()
            ctx = self._quiet_ctx()
            client: Optional[httpx.Client] = None
            try:
                proxy, proxy_source = resolve_proxy_info(ctx.config)
                http_timeout = float(ctx.config.get("http.timeout_seconds", 20.0))
                client = build_login_http_client(proxy=proxy, timeout=http_timeout)
                login = SteamWebLogin(client)
                target = LoginTarget(0, "等待扫码（自动识别账号）", "")
                saved: List[str] = []
                captured: Dict[str, Any] = {}

                def on_tokens(_target: LoginTarget, tokens: Any) -> None:
                    captured["tokens"] = tokens

                def on_success(_target: LoginTarget, cookies: Dict[str, str]) -> None:
                    profile = self._bind_scanned_account(ctx, client, login, cookies, captured.get("tokens"))
                    saved.append(profile.label)
                    self._profile = profile.public_dict()
                    orchestrator = self._orchestrator
                    if orchestrator is not None:
                        orchestrator.update_item(
                            0,
                            label=profile.label,
                            steam_id64=profile.steam_id64,
                            account_name=profile.account_name,
                            message="已识别账号并保存商店 Cookie",
                        )
                    if self._job is not None:
                        self._job.set_progress(80, "已识别账号，正在自动绑定资料…")
                        self._job.log(
                            f"扫码确认成功：识别到账号 [{profile.label}]（{profile.account_name}），"
                            f"钱包地区 {((profile.wallet_country or '').upper() or '-')} / {profile.wallet_currency or '-'}"
                        )

                orchestrator = QrLoginOrchestrator(
                    [target],
                    login,
                    on_success,
                    qr_timeout=180.0,
                    on_tokens=on_tokens,
                    include_community=True,
                )
                self._ctx = ctx
                self._client = client
                self._orchestrator = orchestrator
                self._saved = saved
                self._closed = False
                self._error = None
                self._stop_requested = False
                self._profile = None
                self._last_generation = 0
                self._job_finished = True
                self._job = (
                    self._jobs.track_external("qr-login", "Steam 扫码登录（自动识别账号）", cancel_hook=self.stop)
                    if self._jobs is not None
                    else None
                )
                if self._job is not None:
                    self._job_finished = False
                    self._job.set_progress(10, "正在生成登录二维码…")
                    self._job.log(
                        f"登录网络：使用代理 {proxy}（{proxy_source}）" if proxy else "登录网络：直连（未检测到可用代理）"
                    )
                    self._job.log("扫码登录开始：只需用手机 Steam 令牌扫描二维码并确认，账号会自动识别")
                orchestrator.start()
                # 后台守候：即使登录弹窗已关闭，扫码完成后也会把结果同步进任务队列
                threading.Thread(
                    target=self._watch_orchestrator,
                    args=(orchestrator,),
                    name="steam-qr-login-watch",
                    daemon=True,
                ).start()
                return self._status_locked()
            except Exception:
                if client is not None:
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
                raise

    def _watch_orchestrator(self, orchestrator: QrLoginOrchestrator) -> None:
        """等待扫码状态机结束并同步任务队列条目（不依赖前端轮询）。"""
        try:
            orchestrator.wait()
        except Exception:  # noqa: BLE001 - 守候线程不向外抛错
            return
        with self._lock:
            if self._orchestrator is orchestrator:
                self._sync_job_locked(orchestrator.snapshot())

    @staticmethod
    def _bind_scanned_account(
        ctx: AppContext,
        client: httpx.Client,
        login: SteamWebLogin,
        cookies: Dict[str, str],
        tokens: Any,
    ) -> Any:
        """扫码成功后按 SteamID64 自动识别（或新建）账号并完成资料绑定。

        Args:
            ctx: 应用上下文
            client: 已落地 Cookie 的 HTTP 客户端（含商店与社区域 Cookie）
            login: 完成扫码换取的 SteamWebLogin（Cookie Jar 与 client 相同）
            cookies: 商店域 Cookie
            tokens: 扫码换取的 AuthTokens（含登录名与 access_token）

        Returns:
            :class:`AccountBinder` 返回的 BoundProfile。
        """
        steam_id = str(getattr(login, "last_steam_id", "") or "")
        if not steam_id and tokens is not None:
            steam_id = SteamPasswordLogin._steam_id_from_token(tokens) or ""
        steam_id = validate_steam_id64(steam_id)
        account_name = str(getattr(tokens, "account_name", "") or "").strip()
        account = _resolve_or_create_account(
            ctx,
            label=None,
            steam_id64=steam_id,
            account_name=account_name or "steam",
            guard_enabled=False,
        )
        community = login.collect_domain_cookies("steamcommunity.com")
        # 复用同一 HTTP 客户端：Cookie 已在其 Cookie Jar 中，仅用于钱包/Web API Key 自动发现
        binder_login = SteamPasswordLogin(client)
        return AccountBinder(ctx, binder_login).bind(
            account.id,
            steam_id64=steam_id,
            account_name_hint=account_name or None,
            cookies=cookies,
            community_cookies=community or None,
            access_token=getattr(tokens, "access_token", None) if tokens is not None else None,
            auto_bind=True,
            create_api_key=False,
        )

    def qr_svg(self) -> Optional[bytes]:
        """当前二维码 SVG；无有效二维码返回 None。"""
        with self._lock:
            if self._orchestrator is None:
                return None
            try:
                return self._orchestrator.qr_svg()
            except RuntimeError as exc:
                self._error = str(exc)
                return None

    def stop(self) -> Dict[str, Any]:
        """停止当前扫码登录。"""
        with self._lock:
            self._stop_requested = True
            orchestrator = self._orchestrator
        if orchestrator is not None and not orchestrator.snapshot()["done"]:
            orchestrator.stop()
            orchestrator.wait(5.0)
        return self.status()

    def reset(self) -> Dict[str, Any]:
        """清空扫码登录缓存/错误状态，回到干净的初始提示页。"""
        with self._lock:
            if self._orchestrator is not None and not self._orchestrator.snapshot()["done"]:
                self._orchestrator.stop()
                self._orchestrator.wait(5.0)
            self._close_resources_locked()
            self._orchestrator = None
            self._saved = []
            self._error = None
            self._profile = None
            self._job = None
            self._job_finished = True
        return self.status()


class PasswordLoginController:
    """界面内的账号密码 + 令牌登录状态机（含授权自动发现与绑定）。

    密码与令牌只通过请求体短暂进入内存，不写日志、不写入任务记录；
    ``status`` / ``result`` 只暴露脱敏后的绑定摘要。
    """

    def __init__(self, config_path: Optional[Path], jobs: Optional[JobManager] = None) -> None:
        self._config_path = config_path
        self._jobs = jobs
        self._lock = threading.RLock()
        self._code_event = threading.Event()
        self._code_value: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active = False
        self._done = True
        self._state = ""
        self._needs_code = False
        self._error: Optional[str] = None
        self._result: Optional[Dict[str, Any]] = None
        self._job: Optional[Any] = None

    def status(self) -> Dict[str, Any]:
        """当前密码登录会话状态。"""
        with self._lock:
            return {
                "active": self._active,
                "done": self._done,
                "state": self._state,
                "needs_code": self._needs_code,
                "error": self._error,
                "result": self._result,
                "job_id": self._job.id if self._job is not None else None,
            }

    def _set_state(self, message: str) -> None:
        with self._lock:
            self._state = message
            job = self._job
        logger.info("账号密码登录状态：%s", message)
        if job is not None:
            job.log(message)
            if "登录成功" in message:
                job.set_progress(70, "登录成功，正在自动获取并绑定账号信息…")
            elif "需要 Steam Guard" in message or "等待 Steam Guard" in message:
                job.set_progress(35, "等待 Steam Guard 令牌 / 手机确认")
            elif "确认登录" in message:
                job.set_progress(40, "请在手机 Steam 令牌中确认登录")

    def _provide_code(self, _session: Any) -> Optional[str]:
        """等待用户在界面提交 5 位 Steam Guard 令牌/邮箱验证码。"""
        with self._lock:
            self._needs_code = True
            self._state = "请输入 5 位 Steam Guard 令牌或邮箱验证码（也可在手机 Steam 令牌上直接点「确认」完成登录）"
            job = self._job
            self._code_event.clear()
        if job is not None:
            job.set_progress(35, "等待输入 Steam Guard 令牌 / 手机确认")
            job.log("Steam 要求验证：请输入 5 位令牌 / 邮箱验证码，或在手机 Steam 令牌中直接确认登录")
        while not self._stop.is_set():
            if self._code_event.wait(0.3):
                with self._lock:
                    code, self._code_value = self._code_value, None
                    self._needs_code = False
                    self._code_event.clear()
                    return code
        return None

    def submit_code(self, code: str) -> Dict[str, Any]:
        """提交验证码，唤醒等待中的登录线程。"""
        clean = "".join(str(code).split()).upper()
        if not clean:
            raise ValueError("验证码不能为空")
        with self._lock:
            if not self._active:
                raise RuntimeError("当前没有等待验证码的登录会话")
            self._code_value = clean
            self._code_event.set()
        return self.status()

    def stop(self) -> Dict[str, Any]:
        """停止当前登录会话。"""
        self._stop.set()
        self._code_event.set()
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
                self._thread.join(timeout=3.0)
        return self.status()

    def reset(self) -> Dict[str, Any]:
        """清空上一次登录的错误/结果缓存，回到空的可用登录提示页。"""
        self.stop()
        with self._lock:
            self._active = False
            self._done = True
            self._state = ""
            self._needs_code = False
            self._error = None
            self._result = None
            self._code_value = None
            self._thread = None
            self._job = None
        return self.status()

    def start(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """校验并启动一次密码 + 令牌登录（后台线程执行）。"""
        with self._lock:
            if self._active:
                raise RuntimeError("已有账号密码登录正在进行中，请先等待完成或停止")
            label = str(body.get("label") or "").strip() or None
            account_name = str(body.get("account_name") or "").strip()
            password = str(body.get("password") or "")
            guard_code = str(body.get("guard_code") or "").strip() or None
            shared_secret = str(body.get("shared_secret") or "").strip() or None
            auto_bind = bool(body.get("auto_bind", True))
            create_api_key = bool(body.get("create_api_key", False))
            api_key_domain = str(body.get("api_key_domain") or DEFAULT_API_KEY_DOMAIN).strip()
            save_password = bool(body.get("save_password", False))
            use_saved_password = bool(body.get("use_saved_password", False))
            try:
                timeout = float(body.get("timeout", 90.0))
            except (TypeError, ValueError) as exc:
                raise ValueError("timeout 必须是数字") from exc

            if not password and not use_saved_password:
                raise ValueError("请输入 Steam 密码")
            if use_saved_password and not label:
                raise ValueError("使用已保存密码登录时必须指定账号别名")
            if not label and not account_name:
                raise ValueError("请提供账号别名（已有账号）或 Steam 登录名")
            if shared_secret:
                try:
                    validate_shared_secret(shared_secret)
                except SteamGuardError as exc:
                    raise ValueError(str(exc)) from exc
            if guard_code and len(guard_code) > 16:
                raise ValueError("验证码格式不正确（应为 5 位令牌或邮箱验证码）")
            if create_api_key:
                api_key_domain = _validate_api_key_domain(api_key_domain)

            self._stop = threading.Event()
            self._code_event = threading.Event()
            self._code_value = None
            self._active = True
            self._done = False
            self._state = "正在发起 Steam 密码登录…"
            self._needs_code = False
            self._error = None
            self._result = None
            title_who = account_name or label or "Steam 账号"
            self._job = (
                self._jobs.track_external(
                    "password-login",
                    f"Steam 账号密码登录（{title_who}）",
                    cancel_hook=self.stop,
                )
                if self._jobs is not None
                else None
            )
            if self._job is not None:
                self._job.set_progress(15, "正在发起 Steam 密码登录…")
                self._job.log("开始账号密码登录（密码只在本机内存使用，不会写入日志）")
            self._thread = threading.Thread(
                target=self._run,
                name="steam-password-login",
                daemon=True,
                args=(
                    label,
                    account_name,
                    password,
                    guard_code,
                    shared_secret,
                    auto_bind,
                    create_api_key,
                    api_key_domain,
                    save_password,
                    timeout,
                    use_saved_password,
                ),
            )
            self._thread.start()
            return self.status()

    def _run(
        self,
        label: Optional[str],
        account_name: str,
        password: str,
        guard_code: Optional[str],
        shared_secret: Optional[str],
        auto_bind: bool,
        create_api_key: bool,
        api_key_domain: str,
        save_password: bool,
        timeout: float,
        use_saved_password: bool = False,
    ) -> None:
        client: Optional[httpx.Client] = None
        ctx: Optional[AppContext] = None
        try:
            ctx = self._quiet_ctx()
            # 复用已保存的密码 / shared_secret：登录态过期后可直接用已保存密码重新登录（无需扫码/重输密码）
            saved_secrets = None
            if label:
                existing_account = ctx.repos.accounts.get_by_label(label)
                if existing_account is not None:
                    try:
                        saved_secrets = ctx.secrets.get(existing_account.id)
                    except Exception:  # noqa: BLE001 - 凭据解密失败按未保存处理
                        saved_secrets = None
            if use_saved_password and not password:
                if saved_secrets is None or not saved_secrets.password:
                    raise ValueError("该账号尚未保存密码，请在登录窗口手动输入 Steam 密码")
                password = saved_secrets.password
            if not shared_secret and saved_secrets is not None and saved_secrets.shared_secret:
                shared_secret = saved_secrets.shared_secret
            account_name = account_name or self._existing_login_name(ctx, label)
            if not account_name:
                raise ValueError("未能确定 Steam 登录名，请显式填写")
            proxy, proxy_source = resolve_proxy_info(ctx.config)
            if self._job is not None:
                self._job.log(
                    f"登录网络：使用代理 {proxy}（{proxy_source}）" if proxy else "登录网络：直连（未检测到可用代理）"
                )
            http_timeout = float(ctx.config.get("http.timeout_seconds", 20.0))
            client = build_login_http_client(proxy=proxy, timeout=http_timeout)
            login = SteamPasswordLogin(client)
            result = login.login(
                account_name,
                password,
                guard_code=guard_code,
                shared_secret=shared_secret,
                code_provider=self._provide_code,
                on_state=self._set_state,
                timeout=timeout,
            )
            if self._stop.is_set():
                return
            self._set_state("登录成功，正在自动获取并绑定账号信息…")
            steam_id = validate_steam_id64(result.steam_id64)
            account = _resolve_or_create_account(
                ctx,
                label=label,
                steam_id64=steam_id,
                account_name=result.account_name or account_name,
                guard_enabled=bool(shared_secret or result.guard_type != "none"),
            )
            profile = AccountBinder(ctx, login).bind(
                account.id,
                steam_id64=steam_id,
                account_name_hint=result.account_name or account_name,
                cookies=result.cookies,
                community_cookies=result.community_cookies,
                access_token=result.access_token,
                password=password if save_password else None,
                shared_secret=shared_secret,
                guard_enabled=bool(shared_secret or result.guard_type != "none"),
                auto_bind=auto_bind,
                create_api_key=create_api_key,
                api_key_domain=api_key_domain,
            )
            self._result = profile.public_dict()
            self._state = f"账号 [{profile.label}] 登录并绑定完成"
        except (PasswordLoginError, WebLoginError, AccountBindError, ValueError, RuntimeError, OSError) as exc:
            logger.warning("账号密码登录失败：%s", exc)
            self._error = str(exc)
            self._state = "登录失败"
        except Exception as exc:  # noqa: BLE001 - 防御性兜底，避免状态永远停在等待中
            logger.exception("账号密码登录异常")
            self._error = str(exc) or type(exc).__name__
            self._state = "登录失败"
        finally:
            with self._lock:
                self._active = False
                self._done = True
                self._needs_code = False
                job = self._job
                result = self._result
                error = self._error
                stopped = self._stop.is_set()
            if job is not None:
                if result is not None:
                    label = result.get("label") or ""
                    message = f"登录并绑定成功：账号 [{label}]；请牢记该账号的登录名与密码"
                    finish_external_job(
                        job,
                        status="success",
                        result={"message": message, "account": result},
                        message=message,
                    )
                elif stopped:
                    finish_external_job(job, status="cancelled")
                else:
                    finish_external_job(job, status="failed", error=error or "登录失败")
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass

    def _quiet_ctx(self) -> AppContext:
        quiet = Console(file=io.StringIO(), width=160, force_terminal=False, no_color=True, highlight=False)
        return AppContext.create(self._config_path, console=quiet)

    @staticmethod
    def _existing_login_name(ctx: AppContext, label: Optional[str]) -> str:
        if not label:
            return ""
        account = ctx.repos.accounts.get_by_label(label)
        return account.account_name if account else ""


class GuiServer(ThreadingHTTPServer):
    """带任务管理器 / 登录控制器 / 图片缓存 / 配置路径的 HTTP 服务器。"""

    daemon_threads = True
    # Windows 上 SO_REUSEADDR 允许第二个进程静默绑定已被占用的端口（请求会被旧进程接走导致假死）；
    # 只在 POSIX 启用，并在 Windows 上用 SO_EXCLUSIVEADDRUSE 独占端口，端口被占时立即报错。
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:  # noqa: N802 - 基类接口
        """客户端主动断开（浏览器刷新/关闭连接）属正常现象，只记一行日志，不打印堆栈。

        注意：socketserver 实际调用的是**服务器**的 ``handle_error``（不是请求处理器的），
        因此必须定义在 GuiServer 上才能抑制 WinError 10053 之类的 traceback。
        """
        exc_type, exc_value, _ = sys.exc_info()
        if isinstance(
            exc_value,
            (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError, ConnectionError),
        ):
            logger.info(
                "连接已中断（客户端关闭请求，可忽略）：%s — %s",
                exc_type.__name__ if exc_type else "ConnectionError",
                exc_value,
            )
            return
        logger.exception("处理客户端请求时发生异常：%s", client_address)

    def __init__(self, config_path: Optional[Path], host: str = "127.0.0.1", port: int = 8765) -> None:
        self.config_path = Path(config_path) if config_path is not None else None
        self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.jobs = JobManager(self.config_path)
        self.session_guard = SessionGuard(self.config_path)
        self.login = LoginController(self.config_path, jobs=self.jobs)
        self.password_login = PasswordLoginController(self.config_path, jobs=self.jobs)
        self.images = ImageCache(self.config_path)
        self.store_proxy = StoreProxy(self.config_path)
        self.static_dir = STATIC_DIR
        super().__init__((host, port), GuiRequestHandler)
        self._serve_thread: Optional[threading.Thread] = None
        bound_host, bound_port = self.server_address[:2]
        self.origin = f"http://{bound_host}:{bound_port}"
        # Steam 商店网关：独立端口、路径与 Steam 一致（/app/<id>/ 等），供内嵌商店页使用
        self.store_gateway = StoreGateway(
            self.store_proxy, self.static_dir, parent_origin=self.origin, host=host, port=0
        )

    @property
    def url(self) -> str:
        """访问地址（端口为 0 时返回系统分配的实际端口）。"""
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"

    def start_gateway(self) -> "GuiServer":
        """启动独立端口的 Steam 商店网关（幂等，供内嵌商店页使用）。"""
        self.store_gateway.start_background()
        return self

    def start_background(self) -> "GuiServer":
        """在后台线程启动 serve_forever 与商店网关（测试/嵌入用）。"""
        self.start_gateway()
        self._serve_thread = threading.Thread(
            target=self.serve_forever, name="steam-manager-gui", daemon=True
        )
        self._serve_thread.start()
        return self

    def close(self) -> None:
        """关闭服务线程并释放资源。"""
        try:
            # 仅当 serve_forever 线程仍在运行时调用 shutdown()；从未启动（或已退出）的服务
            # 调用 shutdown() 会永久阻塞等待 __is_shut_down 事件。
            thread = getattr(self, "_serve_thread", None)
            if thread is not None and thread.is_alive():
                self.shutdown()
        finally:
            self.server_close()
            try:
                self.store_gateway.close()
            except Exception:  # noqa: BLE001
                pass
            self.images.close()
            self.store_proxy.close()
            self.login.stop()
            try:
                self.login.status()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.password_login.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.session_guard.wait(0.5)
            except Exception:  # noqa: BLE001
                pass


def create_gui_server(
    config_path: Optional[Path], host: str = "127.0.0.1", port: int = 8765
) -> GuiServer:
    """创建（未开始 serve）可视化界面服务器。"""
    return GuiServer(config_path, host=host, port=port)


@contextmanager
def _quiet_context(config_path: Optional[Path]) -> Iterator[AppContext]:
    """为一次 API 请求创建独立上下文（静默 Rich 输出）。"""
    quiet = Console(file=io.StringIO(), width=160, force_terminal=False, no_color=True, highlight=False)
    ctx = AppContext.create(config_path, console=quiet)
    try:
        yield ctx
    finally:
        ctx.close()


def _add_account(ctx: AppContext, body: Dict[str, Any]) -> Dict[str, Any]:
    """在界面中添加账号（校验规则与 CLI account add 一致）。"""
    label = str(body.get("label") or "").strip()
    if not label:
        raise ValueError("账号别名不能为空")
    steam_id = validate_steam_id64(str(body.get("steam_id") or ""))
    country = _parse_country(body.get("country"))
    currency = _parse_currency(body.get("currency"))
    account_name = str(body.get("account_name") or "").strip()
    shared_secret = str(body.get("shared_secret") or "").strip() or None
    web_api_key = str(body.get("web_api_key") or "").strip() or None
    if shared_secret:
        validate_shared_secret(shared_secret)
    guard = bool(body.get("guard")) or bool(shared_secret)
    warnings: List[str] = []
    try:
        account = ctx.repos.accounts.add(
            label=label,
            steam_id64=steam_id,
            account_name=account_name,
            wallet_country=country,
            wallet_currency=currency,
            guard_enabled=guard,
            enabled=True,
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"添加失败：别名 [{label}] 或 SteamID64 {steam_id} 已存在") from exc
    if shared_secret or web_api_key:
        try:
            current = ctx.secrets.get(account.id)
            current.shared_secret = shared_secret
            current.web_api_key = web_api_key
            ctx.secrets.save(current)
        except VaultError as exc:
            raise ValueError(f"账号已创建，但凭据加密保存失败：{exc}") from exc
    if not country:
        warnings.append("未配置钱包地区：愿望单比价与商店低价区判断会跳过该账号")
    if guard and not shared_secret:
        warnings.append("已标记启用 Steam Guard 但未配置 shared_secret：切换登录时需在 Steam 窗口手动验证")
    warnings.append("下一步：用“扫码登录”为该账号保存商店 Cookie，然后“扫描并比价”或“扫描游戏库”")
    return {
        "account": {
            "id": account.id,
            "label": account.label,
            "steam_id64": account.steam_id64,
            "account_name": account.account_name,
        },
        "warnings": warnings,
    }


def _update_config(config_path: Optional[Path], body: Dict[str, Any]) -> Dict[str, Any]:
    """保存设置页修改的配置项（校验失败不落盘）。"""
    cfg = Config(config_path)
    changed: List[str] = []
    if "proxy" in body:
        proxy = str(body.get("proxy") or "").strip()
        if proxy and not re.match(r"^https?://", proxy, re.IGNORECASE):
            raise ValueError("代理地址需以 http:// 或 https:// 开头，例如 http://127.0.0.1:7890")
        cfg.set("http.proxy", proxy, save=False)
        changed.append("http.proxy")
    if "tolerance_cny" in body:
        try:
            tolerance = float(body.get("tolerance_cny"))
        except (TypeError, ValueError) as exc:
            raise ValueError("价格容差必须是数字") from exc
        if tolerance < 0 or tolerance > 100000:
            raise ValueError("价格容差需在 0 ~ 100000 之间")
        cfg.set("wishlist.price_tolerance_cny", round(tolerance, 2), save=False)
        changed.append("wishlist.price_tolerance_cny")
    if "install_path" in body:
        cfg.set("steam.install_path", str(body.get("install_path") or "").strip(), save=False)
        changed.append("steam.install_path")
    if "steampy_enabled" in body:
        cfg.set("steampy.enabled", bool(body.get("steampy_enabled")), save=False)
        changed.append("steampy.enabled")
    if "steampy_low_ratio" in body:
        try:
            ratio = float(body.get("steampy_low_ratio"))
        except (TypeError, ValueError) as exc:
            raise ValueError("SteamPY 低价 Key 阈值必须是数字（百分比，例如 70）") from exc
        if ratio > 1.5:  # 兼容直接提交 70 表示 70%
            ratio = ratio / 100.0
        if not (0.05 <= ratio <= 0.99):
            raise ValueError("SteamPY 低价 Key 阈值需在 5% ~ 99% 之间（默认 70%）")
        cfg.set("steampy.low_price_ratio", round(ratio, 4), save=False)
        changed.append("steampy.low_price_ratio")
    if "steampy_access_token" in body:
        token = str(body.get("steampy_access_token") or "").strip()
        if len(token) > 512:
            raise ValueError("SteamPY accessToken 过长，请从浏览器 localStorage 复制 accessToken 的值")
        cfg.set("steampy.access_token", token, save=False)
        changed.append("steampy.access_token")
    if "steampy_baseline" in body:
        baseline = str(body.get("steampy_baseline") or "").strip().lower()
        if baseline not in ("cn", "lowest"):
            raise ValueError("SteamPY 低价 Key 参照价只能选择「国区实际价格(cn)」或「所有地区账户最低价(lowest)」")
        cfg.set("steampy.baseline", baseline, save=False)
        changed.append("steampy.baseline")
    if "steampy_cache_hours" in body:
        try:
            hours = float(body.get("steampy_cache_hours"))
        except (TypeError, ValueError) as exc:
            raise ValueError("SteamPY 缓存时长必须是数字（小时）") from exc
        if not (0 <= hours <= 720):
            raise ValueError("SteamPY 缓存时长需在 0 ~ 720 小时之间")
        cfg.set("steampy.cache_hours", round(hours, 2), save=False)
        changed.append("steampy.cache_hours")
    base_changed = False
    if "base_currency" in body:
        base = str(body.get("base_currency") or "").strip().upper()
        if base not in gui_data.SUPPORTED_BASE_CURRENCIES:
            raise ValueError(f"不支持的基准货币：{base or '(空)'}；可选：{', '.join(gui_data.SUPPORTED_BASE_CURRENCIES[:10])}…")
        if base != str(cfg.get("exchange.base_currency", "CNY")).upper():
            base_changed = True
        cfg.set("exchange.base_currency", base, save=False)
        cfg.set("exchange.exchangerate_api_url", f"https://open.er-api.com/v6/latest/{base}", save=False)
        changed.extend(["exchange.base_currency", "exchange.exchangerate_api_url"])
    try:
        policy_from_config(cfg)
    except ValueError as exc:
        cfg.reload()
        raise ValueError(f"配置未保存：{exc}") from exc
    if changed:
        try:
            cfg.save()
        except OSError as exc:
            cfg.reload()
            raise ValueError(f"写入配置文件失败：{exc}") from exc
    if base_changed:
        # 切换基准货币后立即按新基准抓取汇率并重算历史报价（失败由汇率服务内部降级告警）
        try:
            with _quiet_context(config_path) as ctx:
                service = ctx.wishlist_service()
                currencies = {
                    str(a.wallet_currency).upper()
                    for a in ctx.repos.accounts.list_all(enabled_only=True)
                    if a.wallet_currency
                }
                service.scanner.rates.refresh_daily(currencies, force=True)
                service.reprice_quotes()
        except Exception as exc:  # noqa: BLE001 - 不影响配置已保存
            logger.warning("切换基准货币后刷新汇率失败（可稍后手动刷新）：%s", exc)
    return {"saved": changed}


class GuiRequestHandler(BaseHTTPRequestHandler):
    """可视化界面的 HTTP 路由处理器。"""

    server_version = "SteamManagerGUI/1.0"
    protocol_version = "HTTP/1.1"
    server: GuiServer

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - 基类接口
        """HTTP 访问日志仅写入 DEBUG（避免轮询请求刷屏，控制台保留业务操作日志）。"""
        try:
            message = fmt % args
        except Exception:  # noqa: BLE001 - 基类格式异常时降级
            message = " ".join(str(a) for a in args)
        logger.debug("HTTP %s %s", self.command, message)


    # ------------------------------------------------------------------ 基础输出
    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache_control: str = "no-store",
        extra_headers: Optional[Dict[str, str]] = None,
        set_cookies: Optional[List[str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        for cookie in set_cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _error_json(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("请求体不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _serve_static(self, rel: str) -> None:
        base = self.server.static_dir.resolve()
        target = (base / rel).resolve()
        if base != target and base not in target.parents:
            self._error_json(403, "forbidden")
            return
        if not target.is_file():
            self._error_json(404, "not found")
            return
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            content_type += "; charset=utf-8"
        cache = "no-cache" if target.suffix in {".html", ".js", ".css"} else "public, max-age=3600"
        self._send_bytes(target.read_bytes(), content_type, 200, cache)

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802 - 基类接口
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(unquote(path[len("/static/"):]))
                return
            if path == "/favicon.ico":
                if (self.server.static_dir / "favicon.ico").is_file():
                    self._serve_static("favicon.ico")
                else:
                    self._send_bytes(b"", "image/x-icon", 204)
                return
            if not path.startswith("/api/"):
                self._error_json(404, "not found")
                return
            self._handle_get_api(path, query)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - 兜底避免连接挂起
            logger.exception("GET %s 失败", path)
            self._error_json(500, str(exc) or type(exc).__name__)

    def _handle_get_api(self, path: str, query: Dict[str, List[str]]) -> None:
        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "version": __version__,
                    "pid": os.getpid(),
                    "port": self.server.server_address[1],
                    "gateway_port": self.server.store_gateway.server_address[1],
                    "started_at": self.server.started_at,
                }
            )
            return
        if path == "/api/accounts":
            with _quiet_context(self.server.config_path) as ctx:
                payload = gui_data.build_accounts(ctx)
            payload["session_check"]["running"] = self.server.session_guard.running
            self._send_json(payload)
            return
        if path == "/api/diagnostics":
            self._send_json(gui_diagnostics.collect_diagnostics(self.server.config_path, server=self.server))
            return
        if path == "/api/diagnostics/export":
            report = gui_diagnostics.collect_diagnostics(self.server.config_path, server=self.server)
            body = gui_diagnostics.format_diagnostics_text(report).encode("utf-8")
            filename = f"steam-manager-diagnostics-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
            self._send_bytes(
                body,
                "text/plain; charset=utf-8",
                200,
                extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
            return
        if path == "/api/jobs":
            self._send_json(
                {
                    "jobs": self.server.jobs.list(),
                    "active": self.server.jobs.active_snapshot(),
                    "summary": self.server.jobs.summary(),
                }
            )
            return
        if path.startswith("/api/jobs/"):
            job = self.server.jobs.get(path[len("/api/jobs/"):])
            if job is None:
                self._error_json(404, "任务不存在")
            else:
                self._send_json(job)
            return
        if path == "/api/login/password/status":
            self._send_json(self.server.password_login.status())
            return
        if path == "/api/login/status":
            self._send_json(self.server.login.status())
            return
        if path == "/api/login/qr.svg":
            svg = self.server.login.qr_svg()
            if svg is None:
                self._error_json(404, "当前没有可用的二维码")
            else:
                self._send_bytes(svg, "image/svg+xml; charset=utf-8")
            return
        match = _IMAGE_RE.match(path)
        if match:
            appid = int(match.group(1))
            kind = match.group(2)
            try:
                body, content_type = self.server.images.fetch(
                    appid, kind, refresh=(query.get("refresh") or [""])[0] in {"1", "true", "yes"}
                )
            except ImageNotFound:
                self._error_json(404, "image not found")
                return
            self._send_bytes(body, content_type, 200, cache_control="public, max-age=86400")
            return
        if path == "/api/store/gateway":
            self._send_json(
                {
                    "origin": self.server.store_gateway.origin,
                    "port": self.server.store_gateway.server_address[1],
                }
            )
            return
        if path == "/api/store/compare":
            try:
                appid = _require_int((query.get("appid") or [""])[0], "appid")
            except ValueError as exc:
                self._error_json(400, str(exc))
                return
            with _quiet_context(self.server.config_path) as ctx:
                self._send_json(gui_data.build_store_compare(ctx, appid, refresh=False))
            return
        if path == "/api/store/search":
            q = (query.get("q") or [""])[0]
            with _quiet_context(self.server.config_path) as ctx:
                self._send_json(gui_data.search_store(ctx, q))
            return
        builders = {
            "/api/home": lambda ctx: gui_data.build_home(
                ctx,
                self.server.jobs.active_snapshot(),
                jobs=self.server.jobs.list(),
                job_summary=self.server.jobs.summary(),
                base_symbol=gui_data.CURRENCY_SYMBOLS.get(
                    str(ctx.config.get("exchange.base_currency", "CNY")).upper(), ""
                ) or str(ctx.config.get("exchange.base_currency", "CNY")).upper() + " ",
            ),
            "/api/wishlist": gui_data.build_wishlist,
            "/api/library": gui_data.build_library,
            "/api/rates": gui_data.build_rates,
            "/api/config": gui_data.build_config,
        }
        builder = builders.get(path)
        if builder is None:
            self._error_json(404, "unknown api")
            return
        with _quiet_context(self.server.config_path) as ctx:
            self._send_json(builder(ctx))

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802 - 基类接口
        path = urlparse(self.path).path
        try:
            if not path.startswith("/api/"):
                self._error_json(404, "not found")
                return
            try:
                body = self._read_json()
            except ValueError as exc:
                self._error_json(400, str(exc))
                return
            self._handle_post_api(path, body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("POST %s 失败", path)
            self._error_json(500, str(exc) or type(exc).__name__)

    def _submit(self, kind: str, title: str, runner: Any) -> None:
        try:
            job = self.server.jobs.submit(kind, title, runner)
        except JobBusyError as exc:
            logger.warning("提交任务被拒绝：%s（%s）", title, exc)
            self._error_json(409, str(exc))
            return
        logger.info("任务已入队：%s（%s，ID=%s）", title, kind, job["id"])
        self._send_json(job, 202)

    def _handle_post_api(self, path: str, body: Dict[str, Any]) -> None:
        try:
            if path == "/api/accounts":
                with _quiet_context(self.server.config_path) as ctx:
                    result = _add_account(ctx, body)
                logger.info("操作日志：添加账号 [%s]", result["account"]["label"])
                self._send_json(result, 201)
                return
            if path == "/api/accounts/check-sessions":
                force = bool(body.get("force"))
                started = self.server.session_guard.start_async(force=force)
                if started:
                    logger.info("操作日志：开始校验账号登录状态（force=%s）", force)
                self._send_json({"started": started, "running": True})
                return
            if path == "/api/diagnostics/open-log":
                self._send_json(gui_diagnostics.open_log_dir(self.server.config_path))
                return
            if path.startswith("/api/accounts/") and path.endswith("/enabled"):
                label = unquote(path[len("/api/accounts/"):-len("/enabled")])
                with _quiet_context(self.server.config_path) as ctx:
                    account = ctx.repos.accounts.get_by_label(label)
                    if account is None:
                        self._error_json(404, f"未找到账号别名：[{label}]")
                        return
                    enabled = bool(body.get("enabled"))
                    ctx.repos.accounts.update(account.id, enabled=enabled)
                    self._send_json({"ok": True, "label": label, "enabled": enabled})
                return
            if path == "/api/config":
                old_enabled = bool(Config(self.server.config_path).get("steampy.enabled", True))
                result = _update_config(self.server.config_path, body)
                logger.info("操作日志：保存配置 %s", result["saved"])
                with _quiet_context(self.server.config_path) as ctx:
                    result["config"] = gui_data.build_config(ctx)
                new_enabled = bool(result["config"]["steampy"]["enabled"])
                # 开启 SteamPY 开关时自动启动最多 5 轮、每轮间隔 1 分钟的实时扫描；完成后自动停止
                if new_enabled and not old_enabled:
                    cfg = result["config"]["steampy"]
                    try:
                        live_job = self.server.jobs.submit(
                            "steampy-live",
                            f"SteamPY 实时扫描（最多 {cfg['live_rounds']} 轮 · 每轮间隔 {cfg['live_interval_seconds']} 秒）",
                            lambda ctx, job: job_steampy_live(
                                ctx, job, rounds=cfg["live_rounds"], interval_seconds=cfg["live_interval_seconds"]
                            ),
                        )
                        result["live_job"] = live_job
                        logger.info("操作日志：开启 SteamPY 后自动启动实时扫描（ID=%s）", live_job["id"])
                    except JobBusyError as exc:
                        result["live_job_error"] = "当前已有任务运行，实时扫描未自动启动，请稍后点“启动实时扫描”。"
                        logger.warning("自动启动 SteamPY 实时扫描被拒绝：%s", exc)
                self._send_json(result)
                return
            if path == "/api/steampy/detect-token":
                from steam_manager.steampy.browser_token import discover_browser_access_token

                proxy = resolve_proxy(Config(self.server.config_path))
                token, source = discover_browser_access_token(proxy=proxy, force=True)
                with _quiet_context(self.server.config_path) as ctx:
                    ctx.repos.settings.set_json(
                        "steampy_token_status",
                        {"ok": bool(token), "source": source, "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                    )
                    cfg = gui_data.steampy_config(ctx)
                self._send_json({"ok": bool(token), "source": source, "config": cfg})
                return
            if path == "/api/steampy/query":
                appid = _require_int(body.get("appid"), "appid")
                with _quiet_context(self.server.config_path) as ctx:
                    cfg = gui_data.steampy_config(ctx)
                    if not cfg["enabled"]:
                        self._error_json(400, "SteamPY 已关闭，请先在设置中开启")
                        return
                    row = gui_data.query_steampy_for_app(ctx, appid, throttle_seconds=0.0)
                    cny_rate = gui_data.cny_per_base(ctx)
                    raw_ref = body.get("reference_price")
                    try:
                        ref_price = float(raw_ref) if raw_ref is not None and raw_ref != "" else None
                    except (TypeError, ValueError):
                        ref_price = None
                    payload = gui_data._steampy_payload(
                        row,
                        min_price=ref_price,
                        reference_price=ref_price,
                        reference_baseline=cfg["baseline"],
                        reference_note=cfg["baseline_text"],
                        cny_rate=cny_rate,
                        ratio=float(cfg["low_price_ratio"]),
                        token_configured=bool(cfg["token_ok"] or cfg["access_token_set"]),
                    )
                self._send_json({"appid": appid, "steampy": payload, "config": cfg})
                return
            if path == "/api/store/compare":
                appid = _require_int(body.get("appid"), "appid")
                refresh = bool(body.get("refresh"))
                auto = bool(body.get("auto"))
                with _quiet_context(self.server.config_path) as ctx:
                    result = gui_data.build_store_compare(ctx, appid, refresh=refresh, auto=auto)
                self._send_json(result)
                return
            if path == "/api/login/password":
                logger.info("操作日志：开始账号密码登录（别名=%s，自动绑定=%s）", body.get("label") or "-", body.get("auto_bind", True))
                self._send_json(self.server.password_login.start(body))
                return
            if path == "/api/login/password/code":
                self._send_json(self.server.password_login.submit_code(str(body.get("code") or "")))
                return
            if path == "/api/login/password/stop":
                self._send_json(self.server.password_login.stop())
                return
            if path.startswith("/api/accounts/") and path.endswith("/auto-bind"):
                label = unquote(path[len("/api/accounts/"):-len("/auto-bind")])
                with _quiet_context(self.server.config_path) as ctx:
                    account = ctx.repos.accounts.get_by_label(label)
                    if account is None:
                        self._error_json(404, f"未找到账号别名：[{label}]")
                        return
                    secrets = ctx.secrets.get(account.id)
                    if not secrets.has_store_session():
                        raise ValueError("该账号尚未保存商店 Cookie，请先登录")
                    proxy = resolve_proxy(ctx.config)
                    timeout = float(ctx.config.get("http.timeout_seconds", 20.0))
                    client = build_cookie_http_client(secrets.cookies or {}, proxy=proxy, timeout=timeout)
                    create_api_key = bool(body.get("create_api_key"))
                    api_key_domain = (
                        _validate_api_key_domain(body.get("api_key_domain"))
                        if create_api_key
                        else DEFAULT_API_KEY_DOMAIN
                    )
                    try:
                        profile = AccountBinder(ctx, SteamPasswordLogin(client)).bind(
                            account.id,
                            auto_bind=True,
                            create_api_key=create_api_key,
                            api_key_domain=api_key_domain,
                        )
                    finally:
                        client.close()
                self._send_json(profile.public_dict())
                return
            if path == "/api/login/start":
                # 只需扫码：账号在扫码确认后按 SteamID64 自动识别并绑定，无需预先勾选账号
                status = self.server.login.start()
                self._send_json(status)
                return
            if path == "/api/login/stop":
                self._send_json(self.server.login.stop())
                return
            if path == "/api/login/reset":
                qr = self.server.login.reset()
                pwd = self.server.password_login.reset()
                logger.info("操作日志：重置登录状态，回到空的可登录提示页")
                self._send_json({"qr": qr, "password": pwd})
                return
            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path[len("/api/jobs/"):-len("/cancel")]
                try:
                    snap = self.server.jobs.cancel(job_id)
                except KeyError as exc:
                    self._error_json(404, str(exc))
                    return
                logger.info("操作日志：终止任务 %s（%s）", job_id, snap["title"])
                self._send_json(snap)
                return
            if path.startswith("/api/jobs/") and path.endswith("/confirm"):
                job_id = path[len("/api/jobs/"):-len("/confirm")]
                job = self.server.jobs.get(job_id)
                if job is None:
                    self._error_json(404, "任务不存在")
                    return
                confirm = bool(body.get("confirm"))
                with self.server.jobs._lock:
                    real = self.server.jobs._jobs.get(job_id)
                if real is None or not real.submit_confirmation(confirm):
                    self._error_json(409, "当前任务不需要用户确认")
                    return
                logger.info("操作日志：任务 %s 用户确认结果=%s", job_id, confirm)
                self._send_json(self.server.jobs.get(job_id))
                return
            if path == "/api/jobs/wishlist-scan":
                force = bool(body.get("force_rates"))
                self._submit(
                    "wishlist-scan",
                    "扫描愿望单并比价（DRY-RUN）",
                    lambda ctx, job: job_wishlist_sync(ctx, job, dry_run=True, force_rates=force),
                )
                return
            if path == "/api/jobs/wishlist-apply":
                # 上次执行有失败项时优先只重试失败部分；否则 1 小时内扫描过比价直接复用上次预演计划
                use_cached_plan = body.get("use_cached_plan")
                if use_cached_plan is None:
                    use_cached_plan = True
                retry_failed = body.get("retry_failed")
                if retry_failed is None:
                    retry_failed = True
                self._submit(
                    "wishlist-apply",
                    "执行愿望单增删（真正修改 Steam）",
                    lambda ctx, job: job_wishlist_sync(
                        ctx,
                        job,
                        dry_run=False,
                        force_rates=bool(body.get("force_rates")),
                        use_cached_plan=bool(use_cached_plan),
                        retry_failed=bool(retry_failed),
                    ),
                )
                return
            if path == "/api/jobs/wishlist-add":
                appid = _require_int(body.get("appid"), "appid")
                name = str(body.get("name") or "").strip() or None
                self._submit(
                    "wishlist-add",
                    f"加入愿望单（AppID {appid}）",
                    lambda ctx, job: job_wishlist_add(ctx, job, appid=appid, hint_name=name),
                )
                return
            if path == "/api/jobs/wishlist-remove":
                appid = _require_int(body.get("appid"), "appid")
                self._submit(
                    "wishlist-remove",
                    f"从愿望单移除（AppID {appid}）",
                    lambda ctx, job: job_wishlist_remove(ctx, job, appid=appid),
                )
                return
            if path == "/api/jobs/library-scan":
                self._submit("library-scan", "扫描游戏库（直接拥有 + 家庭组 + 中文名）", job_library_scan)
                return
            if path == "/api/jobs/rates-refresh":
                self._submit("rates-refresh", "刷新汇率并重算报价", job_rates_refresh)
                return
            if path == "/api/jobs/steampy-live":
                with _quiet_context(self.server.config_path) as ctx:
                    cfg = gui_data.steampy_config(ctx)
                if not cfg["enabled"]:
                    raise ValueError("SteamPY 已关闭，请先在设置中开启后再启动实时扫描")
                rounds = min(5, max(1, int(body.get("rounds") or cfg["live_rounds"])))
                interval = min(600, max(0, int(body.get("interval_seconds") or cfg["live_interval_seconds"])))
                self._submit(
                    "steampy-live",
                    f"SteamPY 实时扫描（最多 {rounds} 轮 · 每轮间隔 {interval} 秒）",
                    lambda ctx, job: job_steampy_live(ctx, job, rounds=rounds, interval_seconds=interval),
                )
                return
            if path == "/api/jobs/launch":
                appid = _require_int(body.get("appid"), "appid")
                account = str(body.get("account") or "").strip()
                if not account:
                    raise ValueError("缺少 account（启动账号别名）")
                self._submit(
                    "launch",
                    f"启动游戏（AppID {appid}，账号 {account}）",
                    lambda ctx, job: job_launch(ctx, job, appid=appid, account_label=account),
                )
                return
            self._error_json(404, "unknown api")
        except ValueError as exc:
            self._error_json(400, str(exc))
        except RuntimeError as exc:
            self._error_json(409, str(exc))

    # ------------------------------------------------------------------ DELETE
    def do_DELETE(self) -> None:  # noqa: N802 - 基类接口
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/accounts/"):
                label = unquote(path[len("/api/accounts/"):])
                with _quiet_context(self.server.config_path) as ctx:
                    account = ctx.repos.accounts.get_by_label(label)
                    if account is None:
                        self._error_json(404, f"未找到账号别名：[{label}]")
                        return
                    ctx.repos.accounts.remove(account.id)
                self._send_json({"ok": True, "label": label})
                return
            self._error_json(404, "unknown api")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("DELETE %s 失败", path)
            self._error_json(500, str(exc) or type(exc).__name__)


def _validate_api_key_domain(value: Any) -> str:
    """校验用户自行填写的 Web API Key 域名（创建 Key 时必填）。"""
    domain = str(value or "").strip()
    if not domain:
        raise ValueError("请填写 Web API Key 域名（例如 steam-manager.local）后再授权自动创建")
    if not re.match(r"^[A-Za-z0-9.-]{2,128}$", domain) or ".." in domain or domain.startswith("."):
        raise ValueError("Web API Key 域名格式不正确（仅允许字母、数字、点、连字符，如 steam-manager.local）")
    return domain


def _require_int(value: Any, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc
