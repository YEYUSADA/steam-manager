"""Steam 商店网页登录：QR 扫码授权并换取可用的商店会话 Cookie。

为什么需要它：愿望单自动增删（``addtowishlist`` / ``removefromwishlist``）必须携带
已登录的商店 Cookie（``sessionid`` + ``steamLoginSecure``）。手动从浏览器导出的
``cookies.txt`` 由 ``account set-cookie`` 处理；本模块提供另一条无需输入密码的
路径——使用 Steam 手机令牌扫码授权：

1. ``BeginAuthSessionViaQR`` 创建挑战，得到 ``challenge_url``（手机令牌扫码内容）；
2. 轮询 ``PollAuthSessionStatus``，用户在手机上确认后拿到 ``access_token`` 与
   ``refresh_token``；
3. 用 ``refresh_token`` 调 ``login.steampowered.com/jwt/finalizelogin``，再依次访问
   ``transfer_info`` 给出的域内 ``settoken`` 地址，落地 ``steamLoginSecure`` 等 Cookie。

本模块只做协议与 Cookie 提取，不负责持久化（由 CLI 写入加密凭据仓库）。
令牌只在内存中使用，不写日志、不落库。
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

import httpx

from steam_manager.auth.session import (
    CookieFormatError,
    minimal_cookie_dict,
    validate_session_cookies,
)
from steam_manager.steam_api.proxy import network_hint

logger = logging.getLogger(__name__)

AUTH_API_BASE = "https://api.steampowered.com/IAuthenticationService"
FINALIZE_LOGIN_URL = "https://login.steampowered.com/jwt/finalizelogin"
STORE_HOME = "https://store.steampowered.com/"
STORE_DYNAMIC_STORE_URL = "https://store.steampowered.com/dynamicstore/userdata/"
DEFAULT_DEVICE_NAME = "Steam Manager CLI"

# 扫码登录时提交的客户端参数（与实测可用的商店网页登录一致）
DEFAULT_PLATFORM_TYPE = "Windows"
DEFAULT_WEBSITE_ID = "Store"


class WebLoginError(Exception):
    """扫码登录过程中的协议错误或 Steam 拒绝。"""


@dataclass(frozen=True)
class QrChallenge:
    """一次扫码登录会话的挑战信息。"""

    client_id: str
    request_id: str
    challenge_url: str
    interval: int = 5


@dataclass(frozen=True)
class AuthTokens:
    """扫码确认后拿到的令牌对（仅内存使用，禁止写日志）。"""

    access_token: str
    refresh_token: str
    account_name: Optional[str] = None


def _to_int(value: Any, default: int) -> int:
    """把 Steam 返回的 interval 等字段安全转成正整数。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


class SteamWebLogin:
    """基于 ``IAuthenticationService`` 的 Steam 网页扫码登录客户端。

    Args:
        http: 已配置代理/超时的 ``httpx.Client``（其 Cookie Jar 会保存登录过程
            中下发的 Cookie）
        device_name: 显示在手机令牌确认页上的设备名
        platform_type: ``BeginAuthSessionViaQR`` 的 platform_type 字段
        website_id: ``BeginAuthSessionViaQR`` 的 website_id 字段
    """

    def __init__(
        self,
        http: httpx.Client,
        *,
        device_name: str = DEFAULT_DEVICE_NAME,
        platform_type: str = DEFAULT_PLATFORM_TYPE,
        website_id: str = DEFAULT_WEBSITE_ID,
    ) -> None:
        self.http = http
        self.device_name = device_name
        self.platform_type = platform_type
        self.website_id = website_id
        self.last_steam_id: Optional[str] = None
        # 社区域（steamcommunity.com）会话落地失败原因（非致命：只影响 Web API Key 读取）
        self.last_community_error: Optional[str] = None

    # ------------------------------------------------------------------ 内部请求
    def _post_json(
        self,
        url: str,
        data: Mapping[str, str],
        *,
        headers: Optional[Mapping[str, str]] = None,
        attempts: int = 3,
    ) -> Dict[str, Any]:
        """POST 表单并解析 JSON，统一错误处理（消息里不包含请求体，避免泄漏令牌）。

        对网络层瞬时错误（连接被重置 / 读超时等）自动重试；仍失败时给出代理排查提示。
        """
        response: Optional[httpx.Response] = None
        last_exc: Optional[httpx.HTTPError] = None
        for attempt in range(max(1, attempts)):
            try:
                response = self.http.post(url, data=dict(data), headers=dict(headers) if headers else None)
                last_exc = None
                break
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt + 1 < max(1, attempts):
                    time.sleep(0.5 * (attempt + 1))
            except httpx.HTTPError as exc:
                raise WebLoginError(f"请求 Steam 登录接口失败：{type(exc).__name__}") from exc
        if last_exc is not None or response is None:
            name = type(last_exc).__name__ if last_exc is not None else "NetworkError"
            raise WebLoginError(f"请求 Steam 登录接口失败：{name}。{network_hint()}") from last_exc
        if response.status_code >= 400:
            raise WebLoginError(f"Steam 登录接口返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise WebLoginError("Steam 登录接口返回了非 JSON 响应") from exc
        if not isinstance(payload, dict):
            raise WebLoginError("Steam 登录接口返回结构异常")
        return payload

    @staticmethod
    def _xhr_headers(referer: str = STORE_HOME) -> Dict[str, str]:
        """商店内部 XHR 请求头（finalizelogin / settoken 需要）。"""
        return {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://store.steampowered.com",
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        }

    def _post_transfer(
        self,
        url: str,
        fields: Mapping[str, str],
        attempts: int = 3,
        *,
        origin: str = "https://store.steampowered.com",
    ) -> httpx.Response:
        """向 ``transfer_info`` 的 settoken 地址提交 multipart 表单，落地该域 Cookie。

        Steam 的 settoken 端点是 ``POST multipart/form-data``（字段 ``steamID`` /
        ``auth`` / ``nonce``），成功时在响应里下发 ``steamLoginSecure``；用 GET 查询串
        请求只会得到 302 且没有任何 ``Set-Cookie``。成功后返回原始响应，由调用方
        统一从 Cookie Jar 提取（响应体可能为空或 ``{"result": 1}``）。
        """
        multipart = {key: (None, value) for key, value in fields.items() if value != ""}
        last_error: Optional[str] = None
        parsed = httpx.URL(url)
        label = f"{parsed.host}{parsed.path}"  # 例如 store.steampowered.com/login/settoken
        for attempt in range(max(1, attempts)):
            try:
                response = self.http.post(
                    url,
                    files=multipart,
                    headers={"Accept": "application/json, text/plain, */*", "Origin": origin},
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                last_error = f"会话落地失败（{label}）：{type(exc).__name__}"
            else:
                if response.status_code >= 400:
                    last_error = f"会话落地失败（{label}）：settoken 返回 HTTP {response.status_code}"
                else:
                    result: Any = None
                    if response.content:
                        try:
                            parsed = response.json()
                            if isinstance(parsed, dict):
                                result = parsed.get("result")
                        except ValueError:
                            pass
                    if result not in (None, 1, "1", True):
                        last_error = f"会话落地失败（{label}）：settoken result={result}"
                    else:
                        return response
            if attempt + 1 < max(1, attempts):
                time.sleep(0.5 * (attempt + 1))
        raise WebLoginError(last_error or f"会话落地失败（{label}）")

    # ------------------------------------------------------------------ 协议步骤
    def begin_qr(self) -> QrChallenge:
        """创建扫码登录挑战。

        Returns:
            :class:`QrChallenge`，其中 ``challenge_url`` 即二维码内容。

        Raises:
            WebLoginError: 接口失败或响应缺少字段。
        """
        payload = self._post_json(
            f"{AUTH_API_BASE}/BeginAuthSessionViaQR/v1/",
            {
                "device_friendly_name": self.device_name,
                "platform_type": self.platform_type,
                "website_id": self.website_id,
            },
        )
        response = payload.get("response")
        if not isinstance(response, dict):
            raise WebLoginError(f"创建扫码会话失败：{self._error_hint(payload)}")
        client_id = str(response.get("client_id") or "")
        request_id = str(response.get("request_id") or "")
        challenge_url = str(response.get("challenge_url") or "")
        if not client_id or not request_id or not challenge_url:
            raise WebLoginError("创建扫码会话失败：响应缺少 client_id / request_id / challenge_url")
        return QrChallenge(
            client_id=client_id,
            request_id=request_id,
            challenge_url=challenge_url,
            interval=_to_int(response.get("interval"), 5),
        )

    def poll(self, challenge: QrChallenge) -> Optional[AuthTokens]:
        """轮询挑战状态。

        Returns:
            用户已在手机确认时返回 :class:`AuthTokens`；仍在等待时返回 ``None``。

        Raises:
            WebLoginError: 接口失败或返回结构异常（调用方应重试或重新生成二维码）。
        """
        payload = self._post_json(
            f"{AUTH_API_BASE}/PollAuthSessionStatus/v1/",
            {"client_id": challenge.client_id, "request_id": challenge.request_id},
        )
        response = payload.get("response")
        if not isinstance(response, dict):
            raise WebLoginError(f"轮询扫码状态失败：{self._error_hint(payload)}")
        access_token = response.get("access_token")
        refresh_token = response.get("refresh_token")
        if access_token and refresh_token:
            return AuthTokens(
                access_token=str(access_token),
                refresh_token=str(refresh_token),
                account_name=str(response.get("account_name") or "") or None,
            )
        # 未确认时会返回 had_remote_interaction 等字段，属正常等待状态
        return None

    def finalize_web_session(
        self,
        tokens: AuthTokens,
        *,
        session_id: Optional[str] = None,
        include_community: bool = False,
    ) -> Dict[str, str]:
        """用刷新令牌换取商店网页会话 Cookie。

        流程：``jwt/finalizelogin`` 返回 ``transfer_info`` 列表（每个域一条
        ``settoken`` 地址），携带 ``nonce/auth/steamid`` 访问后由目标域下发
        ``steamLoginSecure`` 等 Cookie。只保留商店域 Cookie。

        Args:
            tokens: :meth:`poll` 得到的令牌对
            session_id: 自定义 ``sessionid``（默认随机生成 24 位十六进制）

        Returns:
            最小商店 Cookie 字典（``sessionid`` + ``steamLoginSecure`` 等）。

        Raises:
            WebLoginError: 换取失败或未获得有效的登录态 Cookie。
        """
        sid = session_id or secrets.token_hex(12)
        self.last_community_error = None
        # sessionid 既是 finalizelogin 的表单参数，也是后续写操作的 CSRF 参数
        self.http.cookies.set("sessionid", sid, domain="store.steampowered.com", path="/")
        self.http.cookies.set("sessionid", sid, domain="login.steampowered.com", path="/")
        payload = self._post_json(
            FINALIZE_LOGIN_URL,
            {"nonce": tokens.refresh_token, "sessionid": sid, "redir": STORE_HOME},
            headers=self._xhr_headers(),
        )
        if payload.get("error"):
            raise WebLoginError(f"换取代币失败：{self._error_hint(payload)}")
        transfers = payload.get("transfer_info")
        if not isinstance(transfers, list) or not transfers:
            raise WebLoginError(f"换取代币失败：{self._error_hint(payload)}")
        steam_id = str(payload.get("steamID") or payload.get("steamid") or "")
        self.last_steam_id = steam_id or None
        logger.debug(
            "finalizelogin 返回 %d 条 transfer：%s",
            len(transfers),
            [
                (str(t.get("url") or t.get("path") or "").split("?", 1)[0] if isinstance(t, dict) else type(t).__name__)
                for t in transfers
            ],
        )
        for info in transfers:
            if not isinstance(info, dict):
                continue
            url = str(info.get("url") or info.get("path") or "")
            raw_params = info.get("params") if isinstance(info.get("params"), Mapping) else {}
            allowed_hosts = ("store.steampowered.com", "steamcommunity.com") if include_community else (
                "store.steampowered.com",
            )
            if not any(url.startswith(f"https://{host}/") for host in allowed_hosts):
                # 默认只落地商店域 Cookie；include_community=True 时同时落地社区域（用于自动读取 Web API Key）
                continue
            origin = (
                "https://steamcommunity.com"
                if url.startswith("https://steamcommunity.com/")
                else "https://store.steampowered.com"
            )
            fields = {str(k): str(v) for k, v in raw_params.items()}
            # 协议要求：以 multipart 表单 POST {steamID, ...params}（GET 查询串不会下发 Cookie）
            transfer_steam_id = steam_id or fields.get("steamid") or fields.get("steamID") or ""
            if transfer_steam_id:
                fields["steamID"] = transfer_steam_id
            try:
                response = self._post_transfer(url, fields, origin=origin)
            except WebLoginError as exc:
                if origin == "https://steamcommunity.com":
                    # 社区域在部分网络 / 游戏加速器（UU、雷神等）下不可达：只影响 Web API Key 读取，
                    # 商店域已落地成功时不能让整个登录判为失败
                    self.last_community_error = str(exc)
                    logger.warning("社区域会话落地失败（不影响商店登录与愿望单）：%s", exc)
                    continue
                raise
            logger.debug(
                "settoken 返回 %s（Set-Cookie: %s，Location: %s）",
                response.status_code,
                [h.split("=", 1)[0] for h in response.headers.get_list("set-cookie")],
                (response.headers.get("location") or "").split("?", 1)[0][:90],
            )
        cookies = self.collect_store_cookies()
        if "sessionid" not in cookies:
            cookies["sessionid"] = sid
        try:
            validate_session_cookies(cookies)
        except CookieFormatError as exc:
            raise WebLoginError(f"登录成功但未拿到可用的商店会话：{exc}") from exc
        return cookies

    # ------------------------------------------------------------------ 会话提取/校验
    def collect_domain_cookies(self, host: str) -> Dict[str, str]:
        """提取会随请求发往 ``host`` 的 Cookie（含匹配父域，同名优先更具体的域）。

        Cookie 的 Domain 既可能是 ``store.steampowered.com``，也可能是父域
        ``.steampowered.com``——两者都会匹配商店请求，必须都收集；同名 Cookie 优先取
        Domain 更具体的那一个（主机 Cookie 优先于父域 Cookie）。
        """
        host = host.lower().strip(".")
        matched: Dict[str, tuple] = {}
        for cookie in self.http.cookies.jar:
            domain = (cookie.domain or "").lower().lstrip(".")
            if not domain or not (host == domain or host.endswith("." + domain)):
                continue
            name = cookie.name
            value = cookie.value or ""
            if not name:
                continue
            rank = (len(domain), 1 if cookie.domain.startswith(".") else 0)
            if name not in matched or rank > matched[name][0]:
                matched[name] = (rank, value)
        raw = {name: value for name, (_, value) in matched.items()}
        return minimal_cookie_dict(raw)

    def collect_store_cookies(self) -> Dict[str, str]:
        """从客户端 Cookie Jar 中提取会随请求发往商店域的 Cookie（最小集合）。"""
        return self.collect_domain_cookies("store.steampowered.com")

    def fetch_owned_wishlist_snapshot(self) -> Optional[Dict[str, Any]]:
        """调用 ``dynamicstore/userdata`` 获取当前登录账号的商店数据摘要（用于登录校验）。

        Returns:
            包含 ``rgWishlist`` / ``rgOwnedApps`` 等字段的字典；响应不是登录态 JSON 时返回 None。
        """
        try:
            response = self.http.get(
                STORE_DYNAMIC_STORE_URL,
                headers={"Accept": "application/json, text/plain, */*", "Referer": STORE_HOME},
            )
        except httpx.HTTPError as exc:
            logger.debug("dynamicstore/userdata 校验请求失败：%s", type(exc).__name__)
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _error_hint(payload: Mapping[str, Any]) -> str:
        """从错误响应中提炼可读提示（只取错误码/短消息，不含令牌）。"""
        for key in ("eresult", "error", "message"):
            if key in payload and payload[key] not in (None, ""):
                return f"{key}={str(payload[key])[:80]}"
        error = payload.get("ereply")
        if isinstance(error, Mapping):
            for key in ("error_description", "error_message", "eresult"):
                if error.get(key):
                    return f"{key}={str(error[key])[:80]}"
        return "Steam 返回异常响应"
