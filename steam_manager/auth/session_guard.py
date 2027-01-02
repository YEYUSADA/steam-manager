"""账号登录态每日校验。

设计目标：
- 账号保存的商店 Cookie / 密码可长期复用，登录态未过期时不要求重复扫码；
- 每天首次访问服务时在后台校验一次各账号的商店 Cookie 与 Web API Key 是否仍可用；
- 结果写入 settings 表（key=``session_check``），当天重复调用直接复用，不重复联网；
- 只有确实过期/缺失才提示重新登录；网络异常只标为 ``error``，不误判为过期。
"""

from __future__ import annotations

import io
import logging
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import httpx

from steam_manager.auth.session import CookieFormatError, validate_session_cookies
from steam_manager.steam_api.proxy import resolve_proxy
from steam_manager.storage.db import now_iso

logger = logging.getLogger(__name__)

SESSION_CHECK_KEY = "session_check"
STORE_ACCOUNT_URL = "https://store.steampowered.com/account/"
OWNED_GAMES_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# 登录态状态取值
STORE_VALID = "valid"
STORE_EXPIRED = "expired"
STORE_MISSING = "missing"
STORE_ERROR = "error"


def _join_url(base: str, location: str) -> Optional[str]:
    """把 Location 头拼接为绝对地址；无法解析时返回 None。"""
    if not location:
        return None
    if location.lower().startswith(("http://", "https://")):
        return location
    if not location.startswith("/"):
        return None
    from urllib.parse import urlsplit

    parts = urlsplit(base)
    return f"{parts.scheme}://{parts.netloc}{location}"


def _make_client(cookies: Optional[Mapping[str, str]], *, proxy: Optional[str], timeout: float) -> httpx.Client:
    """构造用于校验的 httpx 客户端（关闭自动重定向以识别跳转登录页）。"""
    client = httpx.Client(
        proxy=proxy or None,
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": UA, "Accept": "application/json, text/html;q=0.9,*/*;q=0.8"},
        trust_env=not proxy,
    )
    for name, value in (cookies or {}).items():
        client.cookies.set(name, value, domain=".steampowered.com", path="/")
    return client


def check_store_session(
    cookies: Optional[Mapping[str, str]],
    *,
    proxy: Optional[str] = None,
    timeout: float = 15.0,
    client: Optional[httpx.Client] = None,
) -> Tuple[str, str]:
    """校验商店 Cookie 是否仍然有效（访问需要登录的 ``/account/`` 页面）。

    Args:
        cookies: 已保存的商店 Cookie 字典
        proxy: 显式代理
        timeout: 超时秒数
        client: 注入的 httpx.Client（测试用）

    Returns:
        ``(status, message)``；status 为 valid / expired / missing / error。
    """
    if not cookies:
        return STORE_MISSING, "未保存商店 Cookie，请先登录"
    try:
        validate_session_cookies(cookies)
    except CookieFormatError as exc:
        return STORE_MISSING, f"商店 Cookie 不完整：{exc}"

    owns = client is None
    http = client or _make_client(cookies, proxy=proxy, timeout=timeout)
    try:
        response = http.get(STORE_ACCOUNT_URL)
        # 非登录跳转（如地区/语言 302）不应直接判为异常：手动跟随最多 3 次后再判断
        hops = 0
        while (
            response.status_code in (301, 302, 303, 307, 308)
            and "/login" not in (response.headers.get("location") or "").lower()
            and hops < 3
        ):
            hops += 1
            location = response.headers.get("location") or ""
            next_url = _join_url(STORE_ACCOUNT_URL, location)
            if not next_url:
                break
            response = http.get(next_url)
    except httpx.HTTPError as exc:
        return STORE_ERROR, f"网络异常，暂时无法校验：{exc}（请检查代理设置后点「检查账号状态」重试）"
    finally:
        if owns:
            http.close()

    location = (response.headers.get("location") or "").lower()
    if response.status_code in (301, 302, 303, 307, 308) and "/login" in location:
        return STORE_EXPIRED, "商店 Cookie 已过期（Steam 要求重新登录）"
    if response.status_code == 200:
        if hops:
            return STORE_VALID, f"商店 Cookie 有效（Steam 地区跳转 {hops} 次后正常访问）"
        return STORE_VALID, "商店 Cookie 有效"
    if response.status_code in (401, 403):
        return STORE_EXPIRED, f"Steam 拒绝访问（HTTP {response.status_code}），Cookie 可能已过期"
    if response.status_code in (301, 302, 303, 307, 308):
        # 跳转目标既不是 /account/ 也不是登录页（例如社区/商店首页）：
        # 账号通常仍可用，标记为异常但不要求重新登录，并给出处理建议
        return (
            STORE_ERROR,
            f"Steam 返回 HTTP {response.status_code}（非登录跳转）：账号通常仍可正常使用；"
            "可忽略此提示，或点「检查账号状态」重新校验；若愿望单操作报认证失败，请重新登录刷新 Cookie",
        )
    return (
        STORE_ERROR,
        f"Steam 返回 HTTP {response.status_code}：可能是 Steam 临时限流或网络问题，"
        "账号通常仍可用；稍后点「检查账号状态」重新校验即可",
    )


def check_web_api_key(
    api_key: Optional[str],
    steam_id64: str,
    *,
    proxy: Optional[str] = None,
    timeout: float = 15.0,
    client: Optional[httpx.Client] = None,
) -> Tuple[str, str]:
    """校验 Web API Key 能否读取拥有游戏列表（确认可获取账号信息）。

    Returns:
        ``(status, message)``；status 为 valid / invalid / missing / error。
    """
    if not api_key:
        return "missing", "未配置 Web API Key"
    owns = client is None
    http = client or httpx.Client(
        proxy=proxy or None,
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": UA},
        trust_env=not proxy,
    )
    try:
        response = http.get(
            OWNED_GAMES_URL,
            params={
                "key": api_key,
                "steamid": steam_id64,
                "include_appinfo": 0,
                "include_played_free_games": 0,
            },
        )
    except httpx.HTTPError as exc:
        return "error", f"网络异常，暂时无法校验：{exc}"
    finally:
        if owns:
            http.close()

    if response.status_code in (401, 403):
        return "invalid", f"Web API Key 无效或无权限（HTTP {response.status_code}）"
    if response.status_code != 200:
        return "error", f"Steam API 返回 HTTP {response.status_code}"
    try:
        payload = response.json()
    except ValueError:
        return "error", "Steam API 响应不是合法 JSON"
    if isinstance(payload, dict) and isinstance(payload.get("response"), dict):
        return "valid", "Web API Key 可用"
    return "invalid", "Web API Key 无效（响应缺少 response）"


class SessionGuard:
    """每日账号状态校验器（后台线程执行，结果写入 settings 表）。"""

    def __init__(
        self,
        config_path: Optional[Path],
        *,
        store_checker: Optional[Callable[..., Tuple[str, str]]] = None,
        api_checker: Optional[Callable[..., Tuple[str, str]]] = None,
    ) -> None:
        self._config_path = config_path
        self._store_checker = store_checker or check_store_session
        self._api_checker = api_checker or check_web_api_key
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def running(self) -> bool:
        """是否正在后台校验。"""
        return self._running

    def last_result(self, ctx: Any) -> Dict[str, Any]:
        """读取最近一次校验结果（settings 表）。"""
        data = ctx.repos.settings.get_json(SESSION_CHECK_KEY)
        return data if isinstance(data, dict) else {}

    def run_daily_check(self, ctx: Any, *, force: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
        """执行（或复用当天）账号登录态校验。

        Args:
            ctx: 应用上下文
            force: True 时忽略当天缓存强制重新校验
            now: 当前时间（测试用）

        Returns:
            校验结果字典（含 ``date`` / ``checked_at`` / ``items`` / ``summary``）。
        """
        today = (now or datetime.now()).date().isoformat()
        last = self.last_result(ctx)
        if not force and last.get("date") == today and isinstance(last.get("items"), dict):
            return {**last, "skipped": True}

        proxy = resolve_proxy(ctx.config)
        timeout = float(ctx.config.get("http.timeout_seconds", 20.0) or 20.0)
        accounts = ctx.repos.accounts.list_all(enabled_only=True)
        items: Dict[str, Dict[str, Any]] = {}
        checked_at = now_iso()
        for account in accounts:
            try:
                secrets = ctx.secrets.get(account.id)
                cookies = secrets.cookies
                api_key = secrets.web_api_key
            except Exception as exc:  # noqa: BLE001 - 解密失败按异常记录
                items[account.label] = {
                    "account_id": account.id,
                    "label": account.label,
                    "store_status": STORE_ERROR,
                    "store_message": f"读取凭据失败：{exc}",
                    "api_key_status": "error",
                    "api_key_message": f"读取凭据失败：{exc}",
                    "needs_relogin": False,
                    "checked_at": checked_at,
                }
                continue
            store_status, store_message = self._store_checker(cookies, proxy=proxy, timeout=timeout)
            api_status, api_message = self._api_checker(api_key, account.steam_id64, proxy=proxy, timeout=timeout)
            items[account.label] = {
                "account_id": account.id,
                "label": account.label,
                "store_status": store_status,
                "store_message": store_message,
                "api_key_status": api_status,
                "api_key_message": api_message,
                "needs_relogin": store_status in (STORE_EXPIRED, STORE_MISSING),
                "checked_at": checked_at,
            }

        summary = {
            "total": len(items),
            "valid": sum(1 for it in items.values() if it["store_status"] == STORE_VALID),
            "needs_relogin": sum(1 for it in items.values() if it["needs_relogin"]),
            "error": sum(1 for it in items.values() if it["store_status"] == STORE_ERROR),
        }
        result = {"date": today, "checked_at": checked_at, "items": items, "summary": summary}
        ctx.repos.settings.set_json(SESSION_CHECK_KEY, result)
        logger.info(
            "每日账号状态校验完成：共 %d 个账号，有效 %d，需重新登录 %d，异常 %d",
            summary["total"],
            summary["valid"],
            summary["needs_relogin"],
            summary["error"],
        )
        return result

    def start_async(self, *, force: bool = False) -> bool:
        """在后台线程启动每日校验（已在校验中返回 False）。"""
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._thread = threading.Thread(
                target=self._run, name="steam-session-guard", daemon=True, args=(force,)
            )
            self._thread.start()
            return True

    def wait(self, timeout: Optional[float] = None) -> None:
        """等待后台校验结束（测试/关闭时使用）。"""
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run(self, force: bool) -> None:
        from rich.console import Console

        from steam_manager.cli.context import AppContext

        ctx = None
        try:
            quiet = Console(file=io.StringIO(), width=160, force_terminal=False, no_color=True, highlight=False)
            ctx = AppContext.create(self._config_path, console=quiet)
            self.run_daily_check(ctx, force=force)
        except Exception as exc:  # noqa: BLE001 - 后台校验失败不影响服务运行
            logger.warning("每日账号状态校验失败：%s", exc)
        finally:
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._running = False


def load_session_check(ctx: Any) -> Dict[str, Any]:
    """读取 settings 中最近一次登录态校验结果（不存在返回空字典）。"""
    data = ctx.repos.settings.get_json(SESSION_CHECK_KEY)
    return data if isinstance(data, dict) else {}


def today_iso() -> str:
    """今天日期字符串（用于前端判断当天是否已校验）。"""
    return date.today().isoformat()
