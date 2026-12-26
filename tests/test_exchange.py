"""汇率服务测试：Steam 反推、第三方降级、按日缓存与历史缓存兜底。"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional, Tuple

import pytest

from steam_manager.config import Config
from steam_manager.steam_api.endpoints import PriceInfo
from steam_manager.steam_api.errors import SteamError
from steam_manager.steam_api.exchange import (
    ExchangeRateService,
    convert_minor_to_cny,
    minor_unit_exponent,
    price_minor_to_major,
)

TODAY = date.today().isoformat()


def test_currency_for_country_maps_steam_regions():
    from steam_manager.steam_api.currencies import currency_for_country

    assert currency_for_country("tr") == "USD"  # 土耳其已改为美元结算
    assert currency_for_country("BD") == "USD"  # 孟加拉为美元结算
    assert currency_for_country("cn") == "CNY"
    assert currency_for_country("kz") == "KZT"
    assert currency_for_country("UA") == "UAH"
    assert currency_for_country("ru") == "RUB"
    assert currency_for_country("fr") == "EUR"
    assert currency_for_country("gb") == "GBP"
    assert currency_for_country("hk") == "HKD"
    assert currency_for_country("") is None
    assert currency_for_country(None) is None
    assert currency_for_country("zz") is None


class FakeStoreApi:
    """按 (appid, country) 返回预置报价，并统计调用次数。"""

    def __init__(self, prices: Dict[Tuple[int, str], PriceInfo]) -> None:
        self.prices = prices
        self.calls = 0

    def get_price(self, appid: int, country_code: str) -> PriceInfo:
        self.calls += 1
        return self.prices.get((appid, country_code.lower()), PriceInfo(appid=appid, available=False))


class FakeThirdParty:
    """假第三方汇率 HTTP 客户端。"""

    def __init__(self, payload=None, exc: Optional[Exception] = None) -> None:
        self.payload = payload
        self.exc = exc
        self.calls = 0

    def get_json(self, url: str, params=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.payload


def make_service(repos, store, third, warnings: List[str], data=None) -> ExchangeRateService:
    return ExchangeRateService(
        config=Config(data=data or {}),
        rates_dao=repos.rates,
        store_api=store,
        third_party_http=third,
        warn=warnings.append,
    )


def steam_prices():
    return {
        (620, "cn"): PriceInfo(620, True, "CNY", 6800),
        (620, "us"): PriceInfo(620, True, "USD", 1999),
    }


def test_minor_units_and_conversion_for_zero_decimal_currency():
    assert minor_unit_exponent("JPY") == 0
    assert minor_unit_exponent("USD") == 2
    assert price_minor_to_major(1980, "JPY") == 1980.0
    assert price_minor_to_major(1999, "USD") == 19.99
    # 日元 1980 按 1 JPY = 0.04545 CNY → 89.99 CNY（若误除以 100 会得到 0.90）
    assert convert_minor_to_cny(1980, "JPY", 0.04545) == 89.99
    assert convert_minor_to_cny(1999, "USD", 1.0 / 0.14) == 142.79


def test_default_providers_prefer_real_market_rate():
    """默认先走第三方真实市场汇率，Steam 价格反推只作为降级来源。"""
    assert Config(data={}).get("exchange.providers") == ["exchangerate_api", "steam_store"]


def test_third_party_primary_and_steam_store_fallback_for_missing_currency(repos):
    warnings: List[str] = []
    store = FakeStoreApi({**steam_prices(), (620, "jp"): PriceInfo(620, True, "JPY", 2800)})
    third = FakeThirdParty({"result": "success", "rates": {"USD": 0.14}})
    service = make_service(repos, store, third, warnings)

    snapshot = service.refresh_daily(["USD", "JPY"])

    # 1 CNY = 0.14 USD → 1 USD = 7.142857 CNY，优先使用真实市场汇率
    assert snapshot["USD"].rate == pytest.approx(1.0 / 0.14)
    assert snapshot["USD"].source == "exchangerate_api"
    # 第三方响应未包含 JPY → 降级 Steam 参考游戏价格比例（68.00 CNY / 2800 JPY）并明确告警
    assert snapshot["JPY"].rate == pytest.approx(68.0 / 2800)
    assert snapshot["JPY"].source == "steam_store"
    assert snapshot["CNY"].rate == 1.0
    assert any("并非市场汇率" in w and "JPY" in w for w in warnings)

    rows = {r.quote: r for r in repos.rates.rates_for_date("CNY", TODAY)}
    assert set(rows) == {"USD", "JPY"}
    assert rows["USD"].source == "exchangerate_api"
    assert rows["JPY"].source == "steam_store"

    # 当日再次调用：直接命中缓存，不再发起任何请求
    store_calls, third_calls = store.calls, third.calls
    service.refresh_daily(["USD", "JPY"])
    assert store.calls == store_calls
    assert third.calls == third_calls


def test_force_refresh_refetches_and_dedupes_by_date(repos):
    warnings: List[str] = []
    store = FakeStoreApi(steam_prices())
    third = FakeThirdParty({"result": "success", "rates": {"USD": 0.10}})
    service = make_service(repos, store, third, warnings, data={"exchange": {"providers": ["steam_store"]}})
    service.refresh_daily(["USD"])
    first_rate = repos.rates.rates_for_date("CNY", TODAY)[0].rate
    assert first_rate == pytest.approx(6800 / 1999)

    # 强制刷新，参考价变化后同一天记录被覆盖而不是新增一行
    store.prices[(620, "us")] = PriceInfo(620, True, "USD", 1700)
    service.refresh_daily(["USD"], force=True)
    rows = repos.rates.rates_for_date("CNY", TODAY)
    assert len(rows) == 1
    assert rows[0].rate == pytest.approx(6800 / 1700)


def test_all_providers_fail_uses_historical_cache_and_warns(repos):
    repos.rates.upsert_many("CNY", "2020-01-01", {"USD": 7.0}, "seed")
    warnings: List[str] = []
    store = FakeStoreApi({})  # 参考游戏国区也不可用 → Steam 源失败
    third = FakeThirdParty(exc=SteamError("third-party blocked"))
    service = make_service(repos, store, third, warnings)

    snapshot = service.refresh_daily(["USD"])

    assert any("汇率接口异常" in w for w in warnings)
    assert any("未获取到以下货币汇率" in w for w in warnings)
    assert snapshot["USD"].rate == 7.0
    assert snapshot["USD"].stale is True
    assert snapshot["USD"].rate_date == "2020-01-01"
    assert snapshot["USD"].source == "stale_cache"
    assert any("降级使用 2020-01-01" in w for w in warnings)
    # 历史数据不应被写成今日缓存
    assert repos.rates.rates_for_date("CNY", TODAY) == []


def test_missing_currency_without_any_cache_returns_none_and_warns(repos):
    warnings: List[str] = []
    store = FakeStoreApi({})
    third = FakeThirdParty({"result": "success", "rates": {"USD": 0.14}})
    service = make_service(repos, store, third, warnings)
    snapshot = service.refresh_daily(["EUR"])
    assert "EUR" not in snapshot
    assert service.get_rate("EUR") is None
    assert service.convert_to_cny(1000, "EUR") is None
    assert any("缺少 EUR 的汇率" in w for w in warnings)


def test_lazy_rate_lookup_for_unplanned_currency(repos):
    warnings: List[str] = []
    store = FakeStoreApi(steam_prices())
    third = FakeThirdParty({"result": "success", "rates": {"USD": 0.14}})
    service = make_service(repos, store, third, warnings)
    # 未在 refresh_daily 中声明的货币，调用 get_rate 时懒加载抓取（默认走第三方真实汇率）
    quote = service.get_rate("USD")
    assert quote is not None and quote.source == "exchangerate_api"
    assert service.convert_to_cny(1999, "USD") == round(19.99 / 0.14, 2)


def test_third_party_error_payload_is_treated_as_failure(repos):
    warnings: List[str] = []
    store = FakeStoreApi({})
    third = FakeThirdParty({"result": "error", "error-type": "invalid-key"})
    service = make_service(repos, store, third, warnings)
    service.refresh_daily(["USD"])
    assert any("第三方汇率接口返回失败" in w for w in warnings)
    assert service.get_rate("USD") is None
