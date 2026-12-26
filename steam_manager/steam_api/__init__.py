"""Steam Web API 封装、限速重试与汇率服务。"""

from __future__ import annotations

from steam_manager.steam_api.endpoints import (
    PriceInfo,
    StoreApi,
    StoreSessionApi,
    WishlistEntry,
)
from steam_manager.steam_api.errors import (
    SteamApiKeyMissingError,
    SteamAuthError,
    SteamError,
    SteamParseError,
    SteamPrivateWishlistError,
    SteamTransientError,
)
from steam_manager.steam_api.exchange import (
    ExchangeRateService,
    RateQuote,
    convert_minor_to_cny,
    minor_unit_exponent,
)
from steam_manager.steam_api.http import HttpJsonClient
from steam_manager.steam_api.ratelimit import (
    RetryPolicy,
    configure_default_policy,
    get_default_policy,
    policy_from_config,
    with_retry,
)

__all__ = [
    "ExchangeRateService",
    "HttpJsonClient",
    "PriceInfo",
    "RateQuote",
    "RetryPolicy",
    "SteamApiKeyMissingError",
    "SteamAuthError",
    "SteamError",
    "SteamParseError",
    "SteamPrivateWishlistError",
    "SteamTransientError",
    "StoreApi",
    "StoreSessionApi",
    "WishlistEntry",
    "configure_default_policy",
    "convert_minor_to_cny",
    "get_default_policy",
    "minor_unit_exponent",
    "policy_from_config",
    "with_retry",
]
