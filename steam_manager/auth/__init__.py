"""认证与凭据加密模块。"""

from __future__ import annotations

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.auth.session import (
    CookieFormatError,
    load_cookies_file,
    minimal_cookie_dict,
    parse_cookie_string,
    validate_session_cookies,
)
from steam_manager.auth.steam_guard import (
    SteamGuardError,
    generate_twofactor_code,
    seconds_remaining,
    validate_shared_secret,
)
from steam_manager.auth.vault import Vault, VaultError

__all__ = [
    "CookieFormatError",
    "SecretsRepository",
    "SteamGuardError",
    "Vault",
    "VaultError",
    "generate_twofactor_code",
    "load_cookies_file",
    "minimal_cookie_dict",
    "parse_cookie_string",
    "seconds_remaining",
    "validate_session_cookies",
    "validate_shared_secret",
]
