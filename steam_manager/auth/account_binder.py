"""登录成功后自动发现并绑定 Steam 账号信息。

在用户明确授权后，把一次登录得到的会话与以下信息绑定到本地账号记录：

* **Steam 客户端登录名**：从本机 ``loginusers.vdf`` 按 SteamID64 匹配 ``AccountName``
  （与 Steam 客户端切换账号所需名称完全一致），缺失时回退登录响应中的 ``account_name``；
* **SteamID64**：来自 ``finalizelogin`` 或认证响应，校验 17 位格式；
* **钱包地区 / 货币**：来自 ``store.steampowered.com/api/getfundwalletinfo``；
* **Steam Web API Key**：优先读取社区 ``/dev/apikey`` 已有 Key；仅当用户另行授权
  ``create_api_key=True`` 且账号尚无 Key 时，才调用 ``/dev/registerkey`` 创建；
* **商店会话 Cookie / access_token / 可选密码与令牌**：写入本机加密凭据仓库。

所有敏感值只在内存与加密仓库中流转，公开返回结构 ``BoundProfile.public_dict()``
绝不返回 Cookie、密码、令牌或 Web API Key 明文。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from steam_manager.auth.password_login import SteamPasswordLogin
from steam_manager.auth.session import validate_session_cookies
from steam_manager.cli.context import AppContext
from steam_manager.switcher.loginusers import LoginUsersError, LoginUsersManager
from steam_manager.switcher.paths import SteamNotFoundError, loginusers_path, resolve_steam_dir

logger = logging.getLogger(__name__)

DEFAULT_API_KEY_DOMAIN = "steam-manager.local"


class AccountBindError(RuntimeError):
    """自动发现/绑定失败。"""


@dataclass(frozen=True)
class BoundProfile:
    """绑定结果（对外只通过 :meth:`public_dict` 暴露，避免凭据泄漏）。"""

    account_id: int
    label: str
    steam_id64: str
    account_name: str
    persona_name: Optional[str] = None
    wallet_country: Optional[str] = None
    wallet_currency: Optional[str] = None
    has_web_api_key: bool = False
    api_key_created: bool = False
    has_cookie: bool = False
    warnings: List[str] = field(default_factory=list)

    def public_dict(self) -> Dict[str, Any]:
        """序列化为可安全返回给 CLI / GUI 的结果（不含任何凭据明文）。"""
        return {
            "account_id": self.account_id,
            "label": self.label,
            "steam_id64": self.steam_id64,
            "account_name": self.account_name,
            "persona_name": self.persona_name,
            "wallet_country": (self.wallet_country or "").upper() or None,
            "wallet_currency": self.wallet_currency,
            "has_web_api_key": self.has_web_api_key,
            "api_key_created": self.api_key_created,
            "has_cookie": self.has_cookie,
            "warnings": list(self.warnings),
        }


def _validate_steam_id64(value: Optional[str]) -> Optional[str]:
    text = (value or "").strip()
    if not text:
        return None
    if not (text.isdigit() and len(text) == 17 and text.startswith("7656")):
        raise AccountBindError(f"SteamID64 格式异常：{text[:30]!r}")
    return text


class AccountBinder:
    """把登录会话与 Steam 客户端登录名 / SteamID / 钱包 / Web API Key 绑定到账号。"""

    def __init__(self, ctx: AppContext, login: Optional[SteamPasswordLogin] = None) -> None:
        self.ctx = ctx
        self.login = login
        self._loginusers: Optional[LoginUsersManager] = None
        try:
            steam_dir = resolve_steam_dir(ctx.config)
            if steam_dir is not None:
                path = loginusers_path(ctx.config)
                backup_dir = ctx.config.data_dir / "backups"
                self._loginusers = LoginUsersManager(path, backup_dir)
        except SteamNotFoundError:
            self._loginusers = None

    # ------------------------------------------------------------------ 客户端身份
    def discover_client_identity(self, steam_id64: str) -> Tuple[str, Optional[str], bool]:
        """读取本机 Steam 客户端的 ``AccountName`` / ``PersonaName``。

        Returns:
            ``(account_name, persona_name, found_in_client)``；未找到客户端记录时
            ``account_name`` 为空字符串、``found_in_client`` 为 False。
        """
        if self._loginusers is None:
            return "", None, False
        try:
            users = self._loginusers.list_users()
        except (LoginUsersError, OSError) as exc:
            logger.debug("读取 loginusers.vdf 失败：%s", exc)
            return "", None, False
        fields = users.get(str(steam_id64))
        if not isinstance(fields, dict):
            return "", None, False
        account_name = str(fields.get("AccountName") or fields.get("accountname") or "").strip()
        persona = str(fields.get("PersonaName") or fields.get("personaname") or "").strip() or None
        return account_name, persona, bool(account_name)

    def _wallet_country_from_cookie(self) -> Optional[str]:
        """从 ``steamCountry`` Cookie 兜底提取地区（形如 ``CN|xxxx``）。"""
        if self.login is None:
            return None
        cookies = self.login._web.collect_store_cookies()  # noqa: SLF001 - 同一认证包内复用
        raw = str(cookies.get("steamCountry") or "")
        if len(raw) >= 2 and raw[:2].isalpha():
            return raw[:2].lower()
        return None

    # ------------------------------------------------------------------ 绑定主流程
    def bind(
        self,
        account_id: int,
        *,
        steam_id64: Optional[str] = None,
        account_name_hint: Optional[str] = None,
        cookies: Optional[Dict[str, str]] = None,
        community_cookies: Optional[Dict[str, str]] = None,
        access_token: Optional[str] = None,
        password: Optional[str] = None,
        shared_secret: Optional[str] = None,
        guard_enabled: Optional[bool] = None,
        auto_bind: bool = True,
        create_api_key: bool = False,
        api_key_domain: str = DEFAULT_API_KEY_DOMAIN,
    ) -> BoundProfile:
        """执行自动发现与绑定，返回可安全展示的结果。"""
        account = self.ctx.repos.accounts.get_by_id(account_id)
        if account is None:
            raise AccountBindError(f"账号 #{account_id} 不存在")
        resolved_sid = _validate_steam_id64(steam_id64) or account.steam_id64
        if account.steam_id64 and resolved_sid and account.steam_id64 != resolved_sid:
            raise AccountBindError(
                f"登录到的 SteamID64 {resolved_sid} 与账号 [{account.label}] 已绑定的 "
                f"{account.steam_id64} 不一致，请使用正确账号登录或新建账号"
            )
        secrets = self.ctx.secrets.get(account_id)
        warnings: List[str] = []

        if cookies is not None:
            try:
                validate_session_cookies(cookies)
            except ValueError as exc:
                raise AccountBindError(f"商店会话 Cookie 无效：{exc}") from exc

        client_name: Optional[str] = None
        persona_name: Optional[str] = None
        country: Optional[str] = None
        currency: Optional[str] = None
        api_key: Optional[str] = None
        api_key_created = False

        if auto_bind:
            client_name, persona_name, found_client = self.discover_client_identity(resolved_sid or "")
            if not found_client:
                warnings.append("本机 Steam 客户端 loginusers.vdf 中未找到该 SteamID，客户端登录名暂用登录响应值")
            if self.login is not None:
                wallet = self.login.fetch_wallet_info()
                if wallet is not None:
                    country = wallet.country
                    currency = wallet.currency
                else:
                    country = self._wallet_country_from_cookie()
                    warnings.append("钱包信息接口暂不可用，仅从商店 Cookie 推断地区")
                if not country and not account.wallet_country:
                    warnings.append("未能自动获取钱包地区：愿望单多区比价会跳过该账号")

                if secrets.web_api_key:
                    api_key = secrets.web_api_key
                else:
                    api_key = self.login.fetch_web_api_key(community_cookies)
                    if not api_key and create_api_key:
                        try:
                            api_key = self.login.register_web_api_key(
                                api_key_domain, community_cookies=community_cookies
                            )
                            api_key_created = bool(api_key)
                        except Exception as exc:  # noqa: BLE001 - 注册失败不阻断登录绑定
                            warnings.append(f"自动创建 Web API Key 失败：{exc}")
                    if not api_key:
                        if not community_cookies:
                            warnings.append(
                                "未能读取 Web API Key：未建立 Steam 社区会话（当前网络可能无法访问 steamcommunity.com，"
                                "或使用了游戏加速器）；不影响商店登录、愿望单与比价，需要时可稍后在社区 /dev/apikey 注册后点“自动绑定”补全"
                            )
                        else:
                            warnings.append(
                                "未获取到 Web API Key（若需扫描直接拥有的游戏，请在 Steam 社区 /dev/apikey 手动注册，"
                                "或勾选“允许自动创建”后重试）"
                            )

        # 合并写回：只覆盖本次真正拿到的值，避免把已配置字段清空
        display_name = client_name or (account_name_hint or "").strip() or account.account_name
        account_fields: Dict[str, Any] = {}
        if resolved_sid and resolved_sid != account.steam_id64:
            account_fields["steam_id64"] = resolved_sid
        if display_name and display_name != account.account_name:
            account_fields["account_name"] = display_name
        if persona_name and persona_name != account.persona_name:
            account_fields["persona_name"] = persona_name
        if country and country != account.wallet_country:
            account_fields["wallet_country"] = country
        if currency and currency != account.wallet_currency:
            account_fields["wallet_currency"] = currency
        effective_guard = guard_enabled if guard_enabled is not None else bool(shared_secret or account.guard_enabled)
        if effective_guard != account.guard_enabled:
            account_fields["guard_enabled"] = effective_guard
        if account_fields:
            self.ctx.repos.accounts.update(account_id, **account_fields)

        secret_changes: Dict[str, Any] = {}
        if cookies is not None:
            secret_changes["cookies"] = cookies
        if access_token is not None:
            secret_changes["access_token"] = access_token
        if api_key:
            secret_changes["web_api_key"] = api_key
        if password is not None:
            secret_changes["password"] = password
        if shared_secret is not None:
            secret_changes["shared_secret"] = shared_secret
        if secret_changes:
            try:
                self.ctx.secrets.update(account_id, **secret_changes)
            except Exception as exc:  # noqa: BLE001 - VaultError 等
                raise AccountBindError(f"凭据加密保存失败：{exc}") from exc

        final = self.ctx.repos.accounts.get_by_id(account_id)
        final_secrets = self.ctx.secrets.get(account_id)
        return BoundProfile(
            account_id=account_id,
            label=final.label if final else account.label,
            steam_id64=resolved_sid or account.steam_id64,
            account_name=display_name,
            persona_name=persona_name or (final.persona_name if final else None),
            wallet_country=country or (final.wallet_country if final else None),
            wallet_currency=currency or (final.wallet_currency if final else None),
            has_web_api_key=bool(final_secrets.web_api_key),
            api_key_created=api_key_created,
            has_cookie=final_secrets.has_store_session(),
            warnings=warnings,
        )
