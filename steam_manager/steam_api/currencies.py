"""货币与地区辅助：零小数位货币、国家/地区 → 结算货币推断与金额单位换算。

独立成模块的原因：``endpoints`` 的批量报价解析需要“无 currency_code 时按地区推断”，
而 ``exchange`` 又依赖 ``endpoints.StoreApi``；把货币知识抽到这里可避免循环导入。
"""

from __future__ import annotations

from typing import Dict, Optional

# ISO 4217 零小数位货币：价格最小单位就是主单位（美元等为 1/100）
ZERO_DECIMAL_CURRENCIES = frozenset(
    {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF",
     "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"}
)

# 货币 → Steam 商店 cc 参数（用于价格反推；欧元区取德国，英镑取英国）
COUNTRY_BY_CURRENCY: Dict[str, str] = {
    "CNY": "cn", "USD": "us", "EUR": "de", "GBP": "uk", "JPY": "jp", "HKD": "hk", "TWD": "tw",
    "KRW": "kr", "RUB": "ru", "TRY": "tr", "BRL": "br", "AUD": "au", "CAD": "ca",
    "SGD": "sg", "INR": "in", "IDR": "id", "MYR": "my", "PHP": "php", "THB": "th",
    "VND": "vn", "UAH": "ua", "KZT": "kz", "MXN": "mx", "NOK": "no", "PLN": "pl",
    "SEK": "se", "CHF": "ch", "NZD": "nz", "CLP": "cl", "PEN": "pe", "COP": "co",
    "ZAR": "za", "AED": "ae", "SAR": "sar", "QAR": "qa", "KWD": "kw", "BHD": "bh",
    "OMR": "om", "CZK": "cz", "HUF": "hu", "RON": "ro", "BGN": "bg", "ISK": "is",
    "ILS": "il",
}

# 由 COUNTRY_BY_CURRENCY 反查得到的“国家/地区 → 货币”
_COUNTRY_CURRENCY_BY_CODE: Dict[str, str] = {cc: cur for cur, cc in COUNTRY_BY_CURRENCY.items()}

# 部分国家/地区的 Steam 结算货币与 ISO 本币不同：土耳其、阿根廷、孟加拉等已改为 USD 计价
STEAM_COUNTRY_CURRENCY_OVERRIDES: Dict[str, str] = {
    "tr": "USD", "ar": "USD", "bd": "USD", "ec": "USD", "sv": "USD", "pa": "USD",
    "pr": "USD", "gt": "USD", "hn": "USD", "ni": "USD", "py": "USD", "uy": "USD",
    "bo": "USD", "cr": "USD", "do": "USD", "uk": "GBP", "gb": "GBP",
}

# 欧元区国家统一以 EUR 结算
_EUR_COUNTRY_CODES = frozenset(
    {"de", "fr", "it", "es", "nl", "be", "at", "pt", "fi", "ie", "gr", "sk", "si",
     "lv", "lt", "ee", "lu", "cy", "mt", "hr"}
)


def currency_for_country(country_code: Optional[str]) -> Optional[str]:
    """由 Steam 商店国家/地区代码（ISO alpha-2，大小写均可）推断结算货币。

    规则：Steam 改用美元结算的地区（土耳其/阿根廷/孟加拉等）优先；欧元区 → EUR；
    其余按 ``COUNTRY_BY_CURRENCY`` 反查；无法判断返回 ``None``。

    Args:
        country_code: 如 ``tr`` / ``KZ`` / ``cn``

    Returns:
        ISO 4217 货币代码（大写）或 None。
    """
    if not country_code:
        return None
    cc = country_code.strip().lower()
    if not cc:
        return None
    override = STEAM_COUNTRY_CURRENCY_OVERRIDES.get(cc)
    if override:
        return override
    if cc in _EUR_COUNTRY_CODES:
        return "EUR"
    return _COUNTRY_CURRENCY_BY_CODE.get(cc)


def minor_unit_exponent(currency: str) -> int:
    """返回货币的小数位数（JPY/KRW 等为 0，其余为 2）。

    为什么需要它：Steam ``price_overview.final`` 是“最小货币单位”的整数，
    日元 1980 表示 ¥1980 而不是 ¥19.80；统一先换成主单位再乘汇率才不会差 100 倍。
    """
    return 0 if currency.upper() in ZERO_DECIMAL_CURRENCIES else 2


def price_minor_to_major(price_minor: int, currency: str) -> float:
    """把最小货币单位价格转换为主单位金额（元/美元/日元）。"""
    return price_minor / float(10 ** minor_unit_exponent(currency))


# 基准货币展示符号（用于表格、日志、前端价格统一展示）
CURRENCY_SYMBOLS: Dict[str, str] = {
    "CNY": "¥", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "KRW": "₩",
    "RUB": "₽", "UAH": "₴", "KZT": "₸", "TRY": "₺", "HKD": "HK$", "TWD": "NT$",
    "BRL": "R$", "INR": "₹", "IDR": "Rp", "MYR": "RM", "PHP": "₱", "THB": "฿",
    "VND": "₫", "MXN": "MX$", "AUD": "A$", "CAD": "C$", "SGD": "S$",
    "PLN": "zł", "SEK": "kr", "NOK": "kr", "CHF": "CHF ", "ZAR": "R",
    "AED": "د.إ", "NZD": "NZ$", "CZK": "Kč", "HUF": "Ft",
}


def convert_minor_to_cny(price_minor: int, currency: str, rate_to_cny: float) -> float:
    """把某货币的最小单位价格按 ``1 currency = rate_to_cny CNY`` 折算成人民币（四舍五入到分）。"""
    return round(price_minor_to_major(price_minor, currency) * rate_to_cny, 2)
