"""``rates`` 子命令测试：离线查看与强制刷新并重算报价。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from typer.testing import CliRunner

from steam_manager.cli.context import AppContext
from steam_manager.cli.main import app
from steam_manager.steam_api.exchange import ExchangeRateService, RateQuote
from steam_manager.storage.models import PriceQuote

runner = CliRunner()


def _seed(tmp_path: Path) -> Path:
    config = tmp_path / "data" / "config.yaml"
    ctx = AppContext.create(config)
    main = ctx.repos.accounts.add(
        label="main", steam_id64="76561198000000001", account_name="main_login",
        wallet_country="us", wallet_currency="USD",
    )
    ctx.repos.rates.upsert_many("CNY", date.today().isoformat(), {"USD": 7.0}, "exchangerate_api")
    ctx.repos.wishlist.upsert_quotes(
        [
            PriceQuote(
                account_id=main.id, appid=620, price_minor=1000, currency="USD",
                price_cny=70.0, is_available=True, country="US", source="appdetails",
            )
        ]
    )
    ctx.close()
    return config


def test_rates_show_lists_cached_rates_offline(tmp_path):
    config = _seed(tmp_path)
    result = runner.invoke(app, ["--config", str(config), "rates", "show"])
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "USD" in text and "7.000000" in text and "今日生效" in text


def test_rates_refresh_forces_fetch_and_reprices_quotes(tmp_path, monkeypatch):
    config = _seed(tmp_path)
    calls = []

    def fake_refresh(self, currencies=(), *, force=False):
        calls.append((sorted(currencies), force))
        self.rates_dao.upsert_many(self.base, self._today(), {"USD": 7.2}, "exchangerate_api")
        return {c: self.get_rate(c) for c in sorted(set(currencies) | {self.base})}

    monkeypatch.setattr(ExchangeRateService, "refresh_daily", fake_refresh)
    result = runner.invoke(app, ["--config", str(config), "rates", "refresh"])
    assert result.exit_code == 0, result.output
    assert calls == [(["CNY", "USD"], True)]
    text = " ".join(result.output.split())
    assert "7.200000" in text and "重算历史报价：更新 1 条" in text

    ctx = AppContext.create(config)
    try:
        quote = ctx.repos.wishlist.list_quotes()[0]
        assert abs((quote.price_cny or 0) - 72.0) < 0.01  # $10 × 7.2
        assert quote.price_minor == 1000 and quote.currency == "USD"
    finally:
        ctx.close()


def test_rates_refresh_warns_when_nothing_fetched(tmp_path, monkeypatch):
    config = _seed(tmp_path)
    monkeypatch.setattr(ExchangeRateService, "refresh_daily", lambda self, currencies=(), *, force=False: {})
    result = runner.invoke(app, ["--config", str(config), "rates", "refresh"])
    assert result.exit_code == 1
    assert "未获取到任何汇率" in " ".join(result.output.split())


def test_rates_show_falls_back_to_stale_cache(tmp_path):
    config = tmp_path / "data" / "config.yaml"
    ctx = AppContext.create(config)
    ctx.repos.accounts.add(
        label="main", steam_id64="76561198000000001", account_name="main_login",
        wallet_country="us", wallet_currency="USD",
    )
    ctx.repos.rates.upsert_many("CNY", "2020-01-01", {"USD": 6.5}, "exchangerate_api")
    ctx.close()
    result = runner.invoke(app, ["--config", str(config), "rates", "show"])
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "6.500000" in text and "历史缓存" in text
    # RateQuote 是 refresh/show 共用的数据类，确认字段未被意外修改
    assert RateQuote("USD", 6.5, "stale_cache", "2020-01-01", True).stale is True
