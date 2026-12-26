"""汇率服务：每日一次、真实市场汇率优先、Steam 区域价格比例降级、缓存兜底。

汇率方向统一为：``1 单位 quote 货币（主单位） = rate 单位 CNY``。

Steam 没有公开的汇率接口，因此默认使用第三方**真实市场汇率**（``exchangerate_api``）。
``steam_store`` 源采用**商店价格反推法**：取一个国区与目标区都可售的参考游戏
（默认 Portal 2），用同一时刻 ``appdetails`` 返回的两地价格（主单位）相除得到比值。
该比值反映的是 Valve 的区域定价策略（国区等低价区明显低于美区），**不等于市场汇率**，
仅作为第三方接口失败时的降级来源并会明确告警，避免把区域定价比例误当作真实折算。
汇率按 (base, quote, rate_date) 去重入库；接口失败时回退到最近一次缓存并告警。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Callable, Dict, Iterable, List, Optional, Set

from steam_manager.config import Config
from steam_manager.steam_api.currencies import (
    COUNTRY_BY_CURRENCY,
    ZERO_DECIMAL_CURRENCIES,
    convert_minor_to_cny,
    minor_unit_exponent,
    price_minor_to_major,
)
from steam_manager.steam_api.endpoints import StoreApi
from steam_manager.steam_api.errors import SteamError, SteamParseError
from steam_manager.steam_api.http import HttpJsonClient
from steam_manager.storage.dao import ExchangeRateDAO

__all__ = [
    "COUNTRY_BY_CURRENCY",
    "ExchangeRateService",
    "RateQuote",
    "ZERO_DECIMAL_CURRENCIES",
    "convert_minor_to_cny",
    "minor_unit_exponent",
    "price_minor_to_major",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateQuote:
    """单个货币的折算汇率快照。"""

    currency: str
    rate: float          # 1 单位 currency = rate CNY
    source: str          # steam_store / exchangerate_api / stale_cache / identity
    rate_date: str       # 汇率对应的日期（缓存日期）
    stale: bool = False  # True 表示不是今天的汇率（降级使用历史缓存）


class ExchangeRateService:
    """每日汇率刷新 + 按需查询 + 失败降级。"""

    def __init__(
        self,
        *,
        config: Config,
        rates_dao: ExchangeRateDAO,
        store_api: StoreApi,
        third_party_http: HttpJsonClient,
        warn: Optional[Callable[[str], None]] = None,
    ) -> None:
        """初始化。

        Args:
            config: 全局配置
            rates_dao: exchange_rates 表 DAO
            store_api: 公开商店接口（反推 Steam 内部汇率）
            third_party_http: 第三方汇率 API 用的 HTTP 客户端（同样带限速重试）
            warn: 告警回调（默认写 logger.warning）
        """
        self.base = str(config.get("exchange.base_currency", "CNY")).upper()
        self.providers: List[str] = list(config.get("exchange.providers", ["exchangerate_api", "steam_store"]))
        self.reference_appid = int(config.get("exchange.reference_appid", 620))
        configured_url = str(
            config.get("exchange.exchangerate_api_url", "https://open.er-api.com/v6/latest/CNY")
        )
        # 默认接口按基准货币动态拼接 /latest/<BASE>；用户自定义 URL 中含 /CNY 时同步替换
        if configured_url == "https://open.er-api.com/v6/latest/CNY":
            self.third_party_url = f"https://open.er-api.com/v6/latest/{self.base}"
        else:
            self.third_party_url = configured_url.replace("/latest/CNY", f"/latest/{self.base}")
        self.rates_dao = rates_dao
        self.store_api = store_api
        self.third_party_http = third_party_http
        self._warn = warn or (lambda msg: logger.warning(msg))
        self._memo: Dict[str, RateQuote] = {}
        self._required: Set[str] = {self.base}
        self._stale_warned: Set[str] = set()

    @staticmethod
    def _today() -> str:
        """今天日期（YYYY-MM-DD）。"""
        return date.today().isoformat()

    # ------------------------------------------------------------------ 刷新
    def refresh_daily(self, currencies: Iterable[str] = (), *, force: bool = False) -> Dict[str, RateQuote]:
        """确保今日汇率已缓存；缺失时依次尝试各汇率源。

        每日只真正联网一次：同一日期已有全部所需货币的缓存时直接复用。
        任何源失败都不会抛异常（仅告警），最终由 :meth:`get_rate` 决定是否可用缓存。

        Args:
            currencies: 本次业务需要的货币集合（账号钱包货币等）
            force: True 时忽略今日缓存，强制重新抓取

        Returns:
            ``{currency: RateQuote}``，仅包含可用汇率的货币（CNY 恒为 1.0）。
        """
        today = self._today()
        for currency in currencies:
            if currency:
                self._required.add(str(currency).upper())
        self._required.add(self.base)

        today_rows = {row.quote: row for row in self.rates_dao.rates_for_date(self.base, today)}
        missing = {c for c in self._required if c != self.base and c not in today_rows}
        to_fetch = (self._required - {self.base}) if force else missing

        if to_fetch:
            for currency in to_fetch:
                self._memo.pop(currency, None)
            self._fetch(to_fetch, today)

        result: Dict[str, RateQuote] = {}
        for currency in sorted(self._required):
            quote = self.get_rate(currency)
            if quote is not None:
                result[currency] = quote
        return result

    def _fetch(self, currencies: Set[str], today: str) -> None:
        """按 providers 顺序抓取尚未获得的货币汇率并写入当日缓存。"""
        remaining = {c.upper() for c in currencies if c.upper() != self.base}
        errors: List[str] = []
        for provider in self.providers:
            if not remaining:
                break
            try:
                if provider == "steam_store":
                    found = self._fetch_steam_store(remaining)
                elif provider == "exchangerate_api":
                    found = self._fetch_exchangerate_api(remaining)
                elif provider == "cache":
                    continue
                else:
                    self._warn(f"未知汇率源 {provider!r}，已跳过")
                    continue
            except SteamError as exc:
                errors.append(f"{provider}: {exc}")
                continue
            if found:
                self.rates_dao.upsert_many(self.base, today, found, provider)
                remaining -= set(found)
        if errors:
            self._warn("汇率接口异常：" + "；".join(errors))
        if remaining:
            self._warn(f"今日未获取到以下货币汇率，将尝试历史缓存：{', '.join(sorted(remaining))}")

    def _fetch_steam_store(self, currencies: Set[str]) -> Dict[str, float]:
        """Steam 商店参考游戏价格反推（区域定价比例，仅作市场汇率不可用时的降级）。

        Raises:
            SteamError: 参考游戏在国区不可售/无价格，无法建立基准。
        """
        base_country = COUNTRY_BY_CURRENCY.get(self.base, "cn")
        ref_base = self.store_api.get_price(self.reference_appid, base_country)
        if (
            not ref_base.available
            or not ref_base.price_minor
            or (ref_base.currency or "").upper() != self.base
        ):
            raise SteamError(
                f"参考游戏 {self.reference_appid} 在基准货币 {self.base} 对应地区不可用（锁区/免费/接口变更），"
                "无法反推 Steam 汇率"
            )
        base_major = price_minor_to_major(ref_base.price_minor, self.base)
        found: Dict[str, float] = {}
        for currency in sorted(currencies):
            country = COUNTRY_BY_CURRENCY.get(currency)
            if not country:
                continue
            info = self.store_api.get_price(self.reference_appid, country)
            if not info.available or not info.price_minor or info.price_minor <= 0:
                continue
            if (info.currency or "").upper() != currency:
                # 实际货币与预期不符（例如 EUR 区返回了其他货币），跳过避免写入错误汇率
                continue
            quote_major = price_minor_to_major(info.price_minor, currency)
            rate = base_major / quote_major
            if 1e-6 < rate < 1e6:
                found[currency] = rate
        if not found:
            raise SteamError("Steam 商店汇率反推未得到任何可用货币")
        self._warn(
            "以下货币改用 Steam 商店参考游戏价格比例反推（反映的是区域定价策略，并非市场汇率，仅供参考）："
            + "、".join(sorted(found))
        )
        return found

    def _fetch_exchangerate_api(self, currencies: Set[str]) -> Dict[str, float]:
        """第三方汇率 API（open.er-api.com，返回 1 CNY = rates[X] X）。

        Raises:
            SteamParseError / SteamError: 响应异常或接口声明失败。
        """
        data = self.third_party_http.get_json(self.third_party_url)
        if not isinstance(data, dict):
            raise SteamParseError("第三方汇率接口返回非 JSON 对象")
        if "result" in data and str(data.get("result")).lower() != "success":
            raise SteamError(f"第三方汇率接口返回失败：{data.get('error-type') or data.get('result')}")
        rates = data.get("rates")
        if not isinstance(rates, dict):
            raise SteamParseError("第三方汇率接口缺少 rates 字段")
        found: Dict[str, float] = {}
        for currency in currencies:
            per_base = rates.get(currency)
            if per_base is None:
                continue
            try:
                per_base = float(per_base)
            except (TypeError, ValueError):
                continue
            if per_base <= 0:
                continue
            rate = 1.0 / per_base
            if 1e-6 < rate < 1e6:
                found[currency] = rate
        if not found:
            raise SteamError("第三方汇率接口未包含任何所需货币")
        return found

    # ------------------------------------------------------------------ 查询
    def get_rate(self, currency: str) -> Optional[RateQuote]:
        """查询 ``1 currency = ? CNY``；必要时懒加载抓取或回退历史缓存。

        Args:
            currency: ISO 4217 货币代码

        Returns:
            RateQuote；若今日无汇率且无任何历史缓存，返回 None（调用方应告警并跳过折算）。
        """
        cur = currency.upper()
        today = self._today()
        if cur == self.base:
            return RateQuote(cur, 1.0, "identity", today, False)
        cached = self._memo.get(cur)
        if cached is not None and cached.rate_date == today:
            return cached

        row = next((r for r in self.rates_dao.rates_for_date(self.base, today) if r.quote == cur), None)
        if row is not None:
            quote = RateQuote(cur, row.rate, row.source, today, False)
            self._memo[cur] = quote
            return quote

        # 今日缺失：若是新出现的货币（不在 refresh 的 required 中），立刻尝试抓取一次
        if cur not in self._required:
            self._required.add(cur)
            self._fetch({cur}, today)
            row = next((r for r in self.rates_dao.rates_for_date(self.base, today) if r.quote == cur), None)
            if row is not None:
                quote = RateQuote(cur, row.rate, row.source, today, False)
                self._memo[cur] = quote
                return quote

        # 降级：任意历史日期中最近的一条记录
        stale = self.rates_dao.latest_for_quote(self.base, cur)
        if stale is not None:
            if cur not in self._stale_warned:
                self._stale_warned.add(cur)
                self._warn(
                    f"{cur} 无今日汇率，降级使用 {stale.rate_date} 的缓存汇率 {stale.rate:.6f}（来源 {stale.source}）"
                )
            quote = RateQuote(cur, stale.rate, "stale_cache", stale.rate_date, True)
            self._memo[cur] = quote
            return quote

        self._warn(f"缺少 {cur} 的汇率且无历史缓存，相关价格无法折算为 {self.base}")
        return None

    def convert_to_cny(self, price_minor: Optional[int], currency: Optional[str]) -> Optional[float]:
        """把某货币最小单位价格折算为基准货币；汇率缺失时返回 None。

        Args:
            price_minor: 最小货币单位价格
            currency: 货币代码

        Returns:
            折算后的人民币金额（2 位小数）或 None。
        """
        if price_minor is None or not currency:
            return None
        quote = self.get_rate(currency)
        if quote is None:
            return None
        return convert_minor_to_cny(price_minor, currency, quote.rate)

    convert_to_base = convert_to_cny
