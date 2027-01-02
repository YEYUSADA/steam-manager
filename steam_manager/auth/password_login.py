"""Steam 账号密码 + Steam Guard 令牌登录协议。

与 ``auth/web_login.py``（扫码登录）互补，提供“账号 + 密码 + 令牌/邮箱码/手机确认”
的官方 ``IAuthenticationService`` 登录路径：

1. ``GET  IAuthenticationService/GetPasswordRSAPublicKey/v1/`` 取得 RSA 公钥；
2. 用 PKCS#1 v1.5 加密密码（base64），POST
   ``IAuthenticationService/BeginAuthSessionViaCredentials/v1/``；若已配置
   ``shared_secret``，可直接生成 5 位 Steam Guard 令牌；
3. 若 Steam 要求令牌或邮箱码，POST
   ``IAuthenticationService/UpdateAuthSessionWithSteamGuardCode/v1/``；
4. 轮询 ``IAuthenticationService/PollAuthSessionStatus/v1/`` 拿到
   ``access_token`` / ``refresh_token`` / ``account_name``；
5. 用 ``login.steampowered.com/jwt/finalizelogin`` + 各域 ``settoken`` 落地商店
   与社区 Cookie，供后续自动获取钱包地区/货币与 Web API Key。

本模块只实现协议与会话提取，不做任何持久化；密码、令牌、JWT 只存在于内存，
绝不写日志或落库。

安全声明：仅用于登录用户自己的账号；所有凭据由用户主动提供并经本机加密保存。
"""

from __future__ import annotations

import base64
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from steam_manager.auth.session import validate_session_cookies
from steam_manager.auth.steam_guard import generate_twofactor_code
from steam_manager.auth.web_login import (
    AUTH_API_BASE,
    AuthTokens,
    SteamWebLogin,
    WebLoginError,
)
from steam_manager.steam_api.proxy import network_hint

logger = logging.getLogger(__name__)

RSA_KEY_URL = f"{AUTH_API_BASE}/GetPasswordRSAPublicKey/v1/"
BEGIN_CREDENTIALS_URL = f"{AUTH_API_BASE}/BeginAuthSessionViaCredentials/v1/"
UPDATE_GUARD_URL = f"{AUTH_API_BASE}/UpdateAuthSessionWithSteamGuardCode/v1/"
POLL_STATUS_URL = f"{AUTH_API_BASE}/PollAuthSessionStatus/v1/"

WALLET_INFO_URL = "https://store.steampowered.com/api/getfundwalletinfo/"
COMMUNITY_API_KEY_URL = "https://steamcommunity.com/dev/apikey"
COMMUNITY_REGISTER_KEY_URL = "https://steamcommunity.com/dev/registerkey"

# EAuthSessionGuardType
GUARD_NONE = 1
GUARD_EMAIL_CODE = 2
GUARD_DEVICE_CODE = 3
GUARD_DEVICE_CONFIRMATION = 4
GUARD_EMAIL_CONFIRMATION = 5
GUARD_MACHINE_TOKEN = 6

# EResult
ERESULT_OK = 1
ERESULT_INVALID_PASSWORD = 5
ERESULT_ACCESS_DENIED = 15
ERESULT_INVALID_LOGIN_AUTH_CODE = 65
ERESULT_TWO_FACTOR_CODE_MISMATCH = 88

_ERESULT_HINTS: Dict[int, str] = {
    ERESULT_INVALID_PASSWORD: "账号或密码错误",
    ERESULT_ACCESS_DENIED: "Steam 拒绝本次登录（可能触发风控，请稍后重试或改用扫码登录）",
    ERESULT_INVALID_LOGIN_AUTH_CODE: "邮箱验证码错误或已过期",
    ERESULT_TWO_FACTOR_CODE_MISMATCH: "Steam Guard 令牌错误或已过期",
}

_API_KEY_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])")
_COUNTRY_RE = re.compile(r"^([A-Za-z]{2})\|")


class PasswordLoginError(WebLoginError):
    """账号密码登录过程中的协议错误或 Steam 拒绝。"""


@dataclass
class CredentialsSession:
    """一次密码认证会话（不含密码/密文）。"""

    client_id: str
    request_id: str
    interval: int = 5
    steam_id64: Optional[str] = None
    allowed_confirmations: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def code_types(self) -> List[int]:
        """需要提交的验证码类型（优先手机令牌 DeviceCode=3，其次邮箱码 EmailCode=2）。"""
        types = [int(c.get("confirmation_type", 0)) for c in self.allowed_confirmations]
        ordered = [t for t in (GUARD_DEVICE_CODE, GUARD_EMAIL_CODE) if t in types]
        return ordered

    @property
    def needs_code(self) -> bool:
        """是否需要用户提交 5 位令牌或邮箱验证码。"""
        return bool(self.code_types)

    @property
    def needs_confirmation(self) -> bool:
        """是否需要手机 / 邮箱点击确认（设备确认）。"""
        types = {int(c.get("confirmation_type", 0)) for c in self.allowed_confirmations}
        return bool(types & {GUARD_DEVICE_CONFIRMATION, GUARD_EMAIL_CONFIRMATION})

    @property
    def guard_hint(self) -> str:
        """给用户的验证码提示（如邮箱域名）。"""
        preferred = self.code_types[0] if self.code_types else None
        for item in self.allowed_confirmations:
            if int(item.get("confirmation_type", 0)) == preferred:
                return str(item.get("associated_message") or "")
        return ""

    @property
    def guard_type(self) -> str:
        """人类可读的验证方式。"""
        if self.needs_code:
            return "device" if self.code_types[0] == GUARD_DEVICE_CODE else "email"
        if self.needs_confirmation:
            return "confirmation"
        return "none"


@dataclass(frozen=True)
class PasswordLoginResult:
    """密码登录成功的结果（凭据字段仅内存使用，调用方决定是否加密保存）。"""

    account_name: str
    steam_id64: str
    cookies: Dict[str, str]
    community_cookies: Dict[str, str]
    access_token: Optional[str]
    refresh_token: Optional[str]
    guard_type: str


@dataclass(frozen=True)
class WalletInfo:
    """通过商店接口自动发现的钱包地区与货币。"""

    country: Optional[str]
    currency: Optional[str]
    balance_minor: Optional[int] = None


class SteamPasswordLogin:
    """账号密码 + 令牌登录客户端（复用 :class:`SteamWebLogin` 的 Cookie 落地能力）。"""

    def __init__(
        self,
        http: httpx.Client,
        *,
        device_name: str = "Steam Manager CLI",
        website_id: str = "Store",
    ) -> None:
        self.http = http
        self.device_name = device_name
        self.website_id = website_id
        self._web = SteamWebLogin(http, device_name=device_name, website_id=website_id)

    # ------------------------------------------------------------------ 内部请求
    @staticmethod
    def _check_eresult(response: httpx.Response, action: str) -> None:
        """``IAuthenticationService`` 的失败常通过 ``x-eresult`` 返回（HTTP 仍是 200）。"""
        raw = response.headers.get("x-eresult")
        if raw is None:
            return
        try:
            code = int(str(raw).strip())
        except ValueError:
            return
        if code == ERESULT_OK:
            return
        hint = _ERESULT_HINTS.get(code, f"Steam 返回错误码 {code}")
        raise PasswordLoginError(f"{action}失败：{hint}（eresult={code}）")

    def _post_form(
        self,
        url: str,
        data: Mapping[str, str],
        *,
        action: str,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Tuple[httpx.Response, Dict[str, Any]]:
        """POST 表单并解析 JSON（出错时不回显请求体，避免泄漏密码/令牌）。

        网络层瞬时错误（连接被重置 / 超时）自动重试；仍失败时给出代理排查提示。
        """
        response: Optional[httpx.Response] = None
        last_exc: Optional[httpx.HTTPError] = None
        for attempt in range(3):
            try:
                response = self.http.post(url, data=dict(data), headers=dict(headers) if headers else None)
                last_exc = None
                break
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
            except httpx.HTTPError as exc:
                raise PasswordLoginError(f"{action}失败：网络请求异常（{type(exc).__name__}）") from exc
        if last_exc is not None or response is None:
            name = type(last_exc).__name__ if last_exc is not None else "NetworkError"
            raise PasswordLoginError(f"{action}失败：网络请求异常（{name}）。{network_hint()}") from last_exc
        if response.status_code >= 400:
            raise PasswordLoginError(f"{action}失败：HTTP {response.status_code}")
        self._check_eresult(response, action)
        if not response.content:
            return response, {}
        try:
            payload = response.json()
        except ValueError as exc:
            raise PasswordLoginError(f"{action}失败：Steam 返回非 JSON 响应") from exc
        if not isinstance(payload, dict):
            raise PasswordLoginError(f"{action}失败：响应结构异常")
        return response, payload

    # ------------------------------------------------------------------ 协议步骤
    def encrypt_password(self, account_name: str, password: str) -> Tuple[str, str]:
        """获取 RSA 公钥并用 PKCS#1 v1.5 加密密码，返回 ``(base64密文, 公钥时间戳)``。

        对连接被重置 / 读超时等网络瞬时错误重试 3 次；仍失败时提示检查代理
        （``api.steampowered.com`` 在部分网络下需要代理才能访问）。
        """
        response: Optional[httpx.Response] = None
        last_exc: Optional[httpx.HTTPError] = None
        for attempt in range(3):
            try:
                response = self.http.get(RSA_KEY_URL, params={"account_name": account_name})
                last_exc = None
                break
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
            except httpx.HTTPError as exc:
                raise PasswordLoginError(f"获取 Steam RSA 公钥失败：{type(exc).__name__}") from exc
        if last_exc is not None or response is None:
            name = type(last_exc).__name__ if last_exc is not None else "NetworkError"
            raise PasswordLoginError(f"获取 Steam RSA 公钥失败：{name}。{network_hint()}") from last_exc
        if response.status_code >= 400:
            raise PasswordLoginError(f"获取 Steam RSA 公钥失败：HTTP {response.status_code}")
        self._check_eresult(response, "获取 RSA 公钥")
        try:
            payload = response.json()
        except ValueError as exc:
            raise PasswordLoginError("获取 Steam RSA 公钥失败：非 JSON 响应") from exc
        data = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise PasswordLoginError("获取 Steam RSA 公钥失败：响应缺少 response 节点")
        try:
            modulus = int(str(data["publickey_mod"]), 16)
            exponent = int(str(data["publickey_exp"]), 16)
        except (KeyError, TypeError, ValueError) as exc:
            raise PasswordLoginError("获取 Steam RSA 公钥失败：公钥字段不合法") from exc
        if modulus <= 0 or exponent <= 0:
            raise PasswordLoginError("获取 Steam RSA 公钥失败：公钥数值非法")
        try:
            public_key = rsa.RSAPublicNumbers(exponent, modulus).public_key()
            encrypted = public_key.encrypt(password.encode("utf-8"), padding.PKCS1v15())
        except Exception as exc:  # noqa: BLE001 - 加密失败不暴露密钥细节
            raise PasswordLoginError(f"加密密码失败：{type(exc).__name__}") from exc
        return base64.b64encode(encrypted).decode("ascii"), str(data.get("timestamp") or "")

    def begin_session(
        self,
        account_name: str,
        password: str,
        *,
        guard_code: Optional[str] = None,
        shared_secret: Optional[str] = None,
        persistence: int = 1,
    ) -> CredentialsSession:
        """发起密码认证会话；若提供 ``guard_code`` / ``shared_secret`` 立即提交令牌。"""
        clean_name = (account_name or "").strip()
        if not clean_name or not password:
            raise PasswordLoginError("账号登录名与密码不能为空")
        encrypted_password, timestamp = self.encrypt_password(clean_name, password)
        form = {
            "account_name": clean_name,
            "encrypted_password": encrypted_password,
            "encryption_timestamp": timestamp,
            "persistence": str(persistence),
            "remember_login": "true" if persistence == 1 else "false",
            "website_id": self.website_id,
            "platform_type": "2",  # EAuthTokenPlatformType.WebBrowser
            "device_friendly_name": self.device_name,
        }
        _response, payload = self._post_form(
            BEGIN_CREDENTIALS_URL, form, action="创建密码登录会话"
        )
        data = payload.get("response")
        if not isinstance(data, dict):
            raise PasswordLoginError(f"创建密码登录会话失败：{self._error_hint(payload)}")
        client_id = str(data.get("client_id") or "")
        request_id = str(data.get("request_id") or "")
        if not client_id or not request_id:
            raise PasswordLoginError("创建密码登录会话失败：响应缺少 client_id / request_id")
        confirmations = data.get("allowed_confirmations")
        session = CredentialsSession(
            client_id=client_id,
            request_id=request_id,
            interval=_to_int(data.get("interval"), 5),
            steam_id64=str(data.get("steamid") or "") or None,
            allowed_confirmations=[c for c in confirmations if isinstance(c, dict)] if isinstance(confirmations, list) else [],
        )
        code = guard_code or (generate_twofactor_code(shared_secret) if shared_secret else None)
        if code and session.needs_code:
            self.submit_guard_code(session, code)
        return session

    def submit_guard_code(self, session: CredentialsSession, code: str) -> None:
        """提交 5 位手机令牌或邮箱验证码。"""
        types = session.code_types
        if not types:
            raise PasswordLoginError("当前登录会话不需要验证码")
        clean = "".join(str(code).split()).upper()
        if not clean:
            raise PasswordLoginError("验证码不能为空")
        form = {
            "client_id": session.client_id,
            "steamid": session.steam_id64 or "",
            "code": clean,
            "code_type": str(types[0]),
        }
        self._post_form(UPDATE_GUARD_URL, form, action="提交 Steam Guard 验证码")

    def poll(self, session: CredentialsSession) -> Optional[AuthTokens]:
        """轮询认证状态；尚未完成时返回 None。"""
        form = {"client_id": session.client_id, "request_id": session.request_id}
        _response, payload = self._post_form(POLL_STATUS_URL, form, action="轮询登录状态")
        data = payload.get("response")
        if not isinstance(data, dict):
            raise PasswordLoginError(f"轮询登录状态失败：{self._error_hint(payload)}")
        new_client_id = data.get("new_client_id")
        if new_client_id:
            session.client_id = str(new_client_id)
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        if access and refresh:
            return AuthTokens(
                access_token=str(access),
                refresh_token=str(refresh),
                account_name=str(data.get("account_name") or "") or None,
            )
        return None

    def wait_for_tokens(
        self,
        session: CredentialsSession,
        *,
        timeout: float = 90.0,
        guard_code: Optional[str] = None,
        code_provider: Optional[Callable[[CredentialsSession], Optional[str]]] = None,
        on_state: Optional[Callable[[str], None]] = None,
    ) -> AuthTokens:
        """等待认证完成：必要时提交验证码或等待手机/邮箱点击确认。"""
        deadline = time.monotonic() + max(1.0, timeout)
        interval = max(1, min(int(session.interval), 10))
        pending_code = guard_code
        asked_code = False
        while time.monotonic() < deadline:
            if session.needs_code and (pending_code or (code_provider and not asked_code)):
                if on_state:
                    kind = "手机令牌" if session.code_types[0] == GUARD_DEVICE_CODE else "邮箱验证码"
                    hint = f"（{session.guard_hint}）" if session.guard_hint else ""
                    on_state(f"需要 Steam Guard {kind}{hint}")
                if pending_code:
                    code = pending_code
                    pending_code = None
                else:
                    asked_code = True
                    code = code_provider(session) if code_provider else None  # type: ignore[misc]
                if code:
                    try:
                        self.submit_guard_code(session, code)
                    except PasswordLoginError as exc:
                        if "验证码错误" in str(exc):
                            asked_code = False  # 允许重新输入
                            if on_state:
                                on_state(str(exc))
                        else:
                            raise
                elif on_state:
                    on_state("等待 Steam Guard 令牌/邮箱验证码…")
            elif on_state and session.needs_confirmation:
                on_state("请在 Steam 手机令牌或邮箱中确认本次登录…")
            tokens = self.poll(session)
            if tokens is not None:
                return tokens
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
        raise PasswordLoginError("登录等待超时：请在手机令牌/邮箱中完成验证后重试，或改用扫码登录")

    def finalize(self, tokens: AuthTokens) -> Tuple[Dict[str, str], Dict[str, str], Optional[str]]:
        """落地商店与社区 Cookie，返回 ``(商店 Cookie, 社区 Cookie, SteamID64)``。"""
        cookies = self._web.finalize_web_session(tokens, include_community=True)
        community = self._web.collect_domain_cookies("steamcommunity.com")
        # sessionid 在商店与社区域各有一份，社区请求需带 community 域的 sessionid
        if community.get("sessionid"):
            cookies["sessionid"] = community["sessionid"]
        steam_id = self._web.last_steam_id or self._steam_id_from_token(tokens)
        return cookies, community, steam_id

    def login(
        self,
        account_name: str,
        password: str,
        *,
        guard_code: Optional[str] = None,
        shared_secret: Optional[str] = None,
        code_provider: Optional[Callable[[CredentialsSession], Optional[str]]] = None,
        on_state: Optional[Callable[[str], None]] = None,
        timeout: float = 90.0,
    ) -> PasswordLoginResult:
        """完整登录流程（密码 → 令牌 → 轮询 → 落地 Cookie）。"""
        session = self.begin_session(
            account_name, password, guard_code=guard_code, shared_secret=shared_secret
        )
        if on_state:
            if session.needs_code:
                on_state(
                    "需要 Steam Guard "
                    + ("手机令牌" if session.guard_type == "device" else "邮箱验证码")
                    + (f"（{session.guard_hint}）" if session.guard_hint else "")
                )
            elif session.needs_confirmation:
                on_state("请在 Steam 手机令牌中确认登录…")
            else:
                on_state("密码验证通过，正在获取登录令牌…")
        tokens = self.wait_for_tokens(
            session,
            timeout=timeout,
            guard_code=guard_code,
            code_provider=code_provider,
            on_state=on_state,
        )
        cookies, community, steam_id = self.finalize(tokens)
        resolved_name = tokens.account_name or account_name.strip()
        return PasswordLoginResult(
            account_name=resolved_name,
            steam_id64=steam_id or "",
            cookies=cookies,
            community_cookies=community,
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            guard_type=session.guard_type,
        )

    # ------------------------------------------------------------------ 自动发现辅助
    def fetch_wallet_info(self) -> Optional[WalletInfo]:
        """用当前商店 Cookie 查询钱包地区与货币（``getfundwalletinfo``）。"""
        try:
            response = self.http.get(WALLET_INFO_URL, params={"l": "english"})
        except httpx.HTTPError as exc:
            logger.debug("查询钱包信息失败：%s", type(exc).__name__)
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        if not isinstance(data, dict) or not data.get("success"):
            return None
        country = str(data.get("country_code") or "").strip().lower() or None
        currency = str(data.get("currency") or "").strip().upper() or None
        wallet = data.get("user_wallet")
        if not currency and isinstance(wallet, dict):
            currency = str(wallet.get("currency") or "").strip().upper() or None
        balance: Optional[int] = None
        if isinstance(wallet, dict) and str(wallet.get("amount") or "").isdigit():
            balance = int(wallet["amount"])
        if country and (len(country) != 2 or not country.isalpha()):
            country = None
        if currency and (len(currency) != 3 or not currency.isalpha()):
            currency = None
        if not country:
            # 降级：从 steamCountry Cookie（形如 "CN|xxx"）读取地区
            raw_country = self._web.collect_store_cookies().get("steamCountry", "")
            match = _COUNTRY_RE.match(raw_country)
            if match:
                country = match.group(1).lower()
        if not country and not currency:
            return None
        return WalletInfo(country=country, currency=currency, balance_minor=balance)

    @staticmethod
    def extract_api_key(html: str) -> Optional[str]:
        """从 ``steamcommunity.com/dev/apikey`` 页面提取已注册的 32 位 Web API Key。"""
        if not html or "Access Denied" in html:
            return None
        for pattern in (
            r"Key:\s*([0-9A-Fa-f]{32})",
            r'id=["\']webAPIKey["\'][^>]*value=["\']([0-9A-Fa-f]{32})["\']',
            r'id=["\']apiKey["\'][^>]*>([^<]{32})<',
        ):
            match = re.search(pattern, html)
            if match:
                return match.group(1).upper()
        # 并排栏中的纯 32 位十六进制文本（排除页面校验 token / sessionid 等更长串）
        for match in _API_KEY_RE.finditer(html):
            candidate = match.group(0)
            if candidate.upper() != candidate.lower():  # 避免把随机小写串误判
                return candidate.upper()
        return None

    def fetch_web_api_key(self, community_cookies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """读取已注册的 Web API Key；未注册、社区不可达或社区未登录时返回 None。

        没有任何社区域登录态（如加速器网络访问不了 steamcommunity.com）时直接返回，
        不再请求社区接口——避免白白等待一次 20 秒超时。
        """
        cookies = community_cookies or self._web.collect_domain_cookies("steamcommunity.com")
        if not cookies.get("steamLoginSecure"):
            logger.info("未获取到社区域登录态（steamcommunity.com 不可达或未登录），跳过 Web API Key 读取")
            return None
        try:
            response = self.http.get(
                COMMUNITY_API_KEY_URL,
                params={"l": "english"},
                headers={"Referer": COMMUNITY_API_KEY_URL},
            )
        except httpx.HTTPError as exc:
            logger.debug("读取 Web API Key 失败：%s", type(exc).__name__)
            return None
        if response.status_code != 200:
            return None
        # 有些环境 Cookie Jar 中未带社区域 sessionid，用显式 Cookie 头补齐
        if cookies and not self.http.cookies.get("sessionid", domain="steamcommunity.com"):
            try:
                response = self.http.get(
                    COMMUNITY_API_KEY_URL,
                    params={"l": "english"},
                    headers={"Referer": COMMUNITY_API_KEY_URL, "Cookie": _cookie_header(cookies)},
                )
            except httpx.HTTPError:
                return None
        return self.extract_api_key(response.text)

    def register_web_api_key(
        self,
        domain: str = "steam-manager.local",
        *,
        community_cookies: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """在用户明确授权时注册一个新的 Web API Key，并返回注册后的 Key。"""
        clean_domain = (domain or "").strip() or "steam-manager.local"
        cookies = community_cookies or self._web.collect_domain_cookies("steamcommunity.com")
        session_id = cookies.get("sessionid") or secrets.token_hex(12)
        multipart = {
            "domain": (None, clean_domain),
            "agreeToTerms": (None, "1"),
            "sessionid": (None, session_id),
        }
        try:
            response = self.http.post(
                COMMUNITY_REGISTER_KEY_URL,
                files=multipart,
                headers={
                    "Accept": "text/html,application/xhtml+xml",
                    "Origin": "https://steamcommunity.com",
                    "Referer": COMMUNITY_API_KEY_URL,
                    "Cookie": _cookie_header(cookies),
                },
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise PasswordLoginError(f"注册 Web API Key 失败：{type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise PasswordLoginError(f"注册 Web API Key 失败：HTTP {response.status_code}")
        if "Access Denied" in response.text:
            raise PasswordLoginError("注册 Web API Key 失败：社区会话未登录或被拒绝")
        return self.extract_api_key(response.text) or self.fetch_web_api_key(cookies)

    @staticmethod
    def _steam_id_from_token(tokens: AuthTokens) -> Optional[str]:
        """从 JWT 的 ``sub`` 字段提取 SteamID64（不校验签名，仅用于识别账号）。"""
        try:
            import json

            payload = tokens.access_token.split(".")[1] or tokens.refresh_token.split(".")[1]
            padding = "=" * (-len(payload) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(payload + padding).decode("utf-8"))
            sub = str(decoded.get("sub") or "")
            return sub if sub.isdigit() and len(sub) == 17 else None
        except Exception:  # noqa: BLE001 - JWT 不可解析时交由上层使用 finalizelogin 的 steamID
            return None

    @staticmethod
    def _error_hint(payload: Mapping[str, Any]) -> str:
        for key in ("eresult", "error", "message"):
            if key in payload and payload[key] not in (None, ""):
                code = payload[key]
                if isinstance(code, int) and code in _ERESULT_HINTS:
                    return _ERESULT_HINTS[code]
                return f"{key}={str(code)[:80]}"
        return "Steam 返回异常响应"


def _to_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _cookie_header(cookies: Mapping[str, str]) -> str:
    """把最小 Cookie 字典拼为请求头。"""
    return "; ".join(f"{name}={value}" for name, value in cookies.items() if name and value)


def validate_store_cookies(cookies: Mapping[str, str]) -> None:
    """校验登录落地后的商店 Cookie 可用于愿望单写操作。"""
    validate_session_cookies(cookies)


def build_cookie_http_client(
    cookies: Mapping[str, str],
    *,
    community_cookies: Optional[Mapping[str, str]] = None,
    proxy: Optional[str] = None,
    timeout: float = 20.0,
) -> httpx.Client:
    """用已保存的商店/社区 Cookie 构造可直接复用的 ``httpx.Client``（供自动绑定使用）。"""
    client = httpx.Client(proxy=proxy or None, timeout=timeout, follow_redirects=False)
    for name, value in cookies.items():
        client.cookies.set(name, value, domain=".steampowered.com", path="/")
    for name, value in (community_cookies or cookies).items():
        client.cookies.set(name, value, domain=".steamcommunity.com", path="/")
    return client
