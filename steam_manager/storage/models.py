"""数据层 ORM 无关的轻量数据模型（dataclass）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional


@dataclass
class Account:
    """Steam 账号（不含任何明文凭据）。"""

    id: int
    label: str
    steam_id64: str
    account_name: str
    persona_name: Optional[str] = None
    wallet_country: Optional[str] = None
    wallet_currency: Optional[str] = None
    guard_enabled: bool = False
    enabled: bool = True
    created_at: str = ""
    updated_at: str = ""

    @property
    def account_id3(self) -> int:
        """SteamID3 = SteamID64 低 32 位，对应 ``Steam/userdata/<id>`` 目录名。"""
        return int(self.steam_id64) & 0xFFFFFFFF

    @property
    def country_code(self) -> Optional[str]:
        """钱包地区（大写 ISO-3166 alpha-2，如 ``CN``）；未配置返回 None。"""
        if not self.wallet_country:
            return None
        return self.wallet_country.strip().upper()


@dataclass
class AccountSecrets:
    """账号凭据的明文视图（仅存在于内存，落库前由 Vault 加密）。"""

    account_id: int
    password: Optional[str] = None
    shared_secret: Optional[str] = None
    identity_secret: Optional[str] = None
    cookies: Optional[Dict[str, str]] = None
    web_api_key: Optional[str] = None
    access_token: Optional[str] = None

    def has_store_session(self) -> bool:
        """是否具备调用商店写接口（愿望单增删）所需的 Cookie 会话。"""
        if not self.cookies:
            return False
        return bool(self.cookies.get("sessionid")) and bool(
            self.cookies.get("steamLoginSecure") or self.cookies.get("steamRememberLogin")
        )


@dataclass
class EncryptedSecrets:
    """账号凭据的密文视图（与 account_secrets 表一一对应）。"""

    account_id: int
    password_enc: Optional[str] = None
    shared_secret_enc: Optional[str] = None
    identity_secret_enc: Optional[str] = None
    cookies_enc: Optional[str] = None
    web_api_key_enc: Optional[str] = None
    access_token_enc: Optional[str] = None
    updated_at: str = ""


@dataclass
class ExchangeRate:
    """汇率记录：1 单位 ``quote`` 货币 = ``rate`` 单位 ``base``（base 恒为 CNY）。"""

    id: int
    base: str
    quote: str
    rate: float
    source: str
    rate_date: str
    fetched_at: str = ""


@dataclass
class WishlistItem:
    """某账号当前愿望单中的一项。"""

    account_id: int
    appid: int
    name: Optional[str] = None
    priority: int = 0
    added_at: Optional[str] = None
    scanned_at: str = ""


@dataclass
class PriceQuote:
    """某账号在自身钱包地区对某游戏的报价（已折算 CNY）。"""

    account_id: int
    appid: int
    price_minor: Optional[int] = None
    currency: Optional[str] = None
    price_cny: Optional[float] = None
    is_available: bool = True
    country: Optional[str] = None
    source: str = "appdetails"
    quoted_at: str = ""


@dataclass
class OwnedGame:
    """游戏库记录：直接拥有（is_family_shared=False）或家庭库可见（True）。"""

    account_id: int
    appid: int
    name: Optional[str] = None
    is_family_shared: bool = False
    source_account_id: Optional[int] = None
    source: str = "web_api"
    scanned_at: str = ""


@dataclass
class AuditEntry:
    """愿望单增删审计日志。"""

    id: int = 0
    account_id: Optional[int] = None
    account_label: str = ""
    appid: int = 0
    action: str = ""
    result: str = ""
    detail: str = ""
    created_at: str = ""
    extra: Dict[str, str] = field(default_factory=dict)
