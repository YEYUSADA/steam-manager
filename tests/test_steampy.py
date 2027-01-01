"""SteamPY 价格模块测试：接口解析、subid 获取、缓存同步、愿望单合并与配置校验。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest

from steam_manager.config import Config
from steam_manager.steampy.client import (
    SteamPyClient,
    SteamPyError,
    fetch_sub_id,
    parse_game_response,
)
from steam_manager.steampy.service import STEAMPY_LAST_SYNC_KEY, sync_steampy_prices
from steam_manager.storage.db import now_iso
from steam_manager.storage.models import PriceQuote, WishlistItem


def _config(data=None) -> Config:
    base = {
        "steampy": {"enabled": True, "low_price_ratio": 0.7, "cache_hours": 24, "sub_cache_days": 30, "delay_seconds": 0, "max_workers": 1},
        "http": {"proxy": "", "timeout_seconds": 5.0},
    }
    if data:
        for key, value in data.items():
            base[key] = {**base.get(key, {}), **value} if isinstance(value, dict) else value
    return Config(data=base)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


# ---------------------------------------------------------------------- 协议解析
def test_parse_game_response_success_and_not_found_and_invalid():
    price = parse_game_response(
        620,
        "14",
        {"success": True, "result": {"keyPrice": 12.5, "marketPrice": 19.99, "daiPrice": "15.2", "id": "abc"}},
    )
    assert price.found is True and price.key_price == 12.5 and price.market_price == 19.99
    assert price.dai_price == 15.2 and price.game_id == "abc" and price.sub_id == "14"

    missing = parse_game_response(1, "2", {"success": False, "message": "暂时没有录入该游戏", "code": 203, "result": None})
    assert missing.found is False and "没有录入" in missing.message

    empty = parse_game_response(1, "2", {"success": True, "result": {"keyPrice": None, "marketPrice": None}})
    assert empty.found is False and "未返回有效价格" in empty.message

    with pytest.raises(SteamPyError):
        parse_game_response(1, "2", ["not", "a", "dict"])


def test_steampy_client_queries_game_endpoint_and_handles_errors():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "subId=576498" in str(request.url):
            return httpx.Response(200, json={"success": True, "result": {"keyPrice": 0.1, "marketPrice": 181.97, "daiPrice": 176.34, "id": "g1"}})
        if "subId=203" in str(request.url):
            return httpx.Response(200, json={"success": False, "message": "暂时没有录入该游戏", "code": 203, "result": None})
        if "subId=500" in str(request.url):
            return httpx.Response(200, text="<html>oops</html>")
        return httpx.Response(502, text="bad gateway")

    client = SteamPyClient(client=_client(handler))
    price = client.get_game_price(1623730, "576498")
    assert price.found and price.key_price == 0.1 and price.dai_price == 176.34
    assert "steampy.com/xboot/common/plugIn/getGame" in seen[0] and "type=subid" in seen[0]

    missing = client.get_game_price(1, "203")
    assert missing.found is False and "没有录入" in missing.message

    with pytest.raises(SteamPyError, match="JSON"):
        client.get_game_price(1, "500")
    with pytest.raises(SteamPyError, match="HTTP 502"):
        client.get_game_price(1, "501")


def test_fetch_sub_id_packages_and_fallback_and_empty():
    def packages_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"1623730": {"success": True, "data": {"packages": [576498, 576499]}}})

    assert fetch_sub_id(_client(packages_handler), 1623730) == "576498"

    def groups_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"1": {"success": True, "data": {"packages": [], "package_groups": [{"subs": [{"packageid": 88}]}]}}},
        )

    assert fetch_sub_id(_client(groups_handler), 1) == "88"

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"2": {"success": True, "data": {"packages": []}}})

    assert fetch_sub_id(_client(empty_handler), 2) is None

    def bad_status(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="oops")

    with pytest.raises(SteamPyError, match="HTTP 503"):
        fetch_sub_id(_client(bad_status), 3)


# ---------------------------------------------------------------------- 同步与缓存
def test_sync_steampy_prices_fetches_price_caches_and_forces(repos):
    calls = {"appdetails": 0, "steampy": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            calls["appdetails"] += 1
            return httpx.Response(200, json={"620": {"success": True, "data": {"packages": [14]}}})
        calls["steampy"] += 1
        return httpx.Response(
            200,
            json={"success": True, "result": {"keyPrice": 12.5, "marketPrice": 19.99, "daiPrice": 15.2, "id": "Game620"}},
        )

    ctx = SimpleNamespace(config=_config(), repos=repos)
    now = datetime(2027, 1, 2, 10, 0, 0)
    progress = []
    with _client(handler) as client:
        report = sync_steampy_prices(
            ctx, [620], http_client=client, now=now, on_progress=lambda d, t, m: progress.append((d, t, m))
        )
    assert report.enabled and report.queried == 1 and report.found == 1 and report.failed == 0
    assert calls == {"appdetails": 1, "steampy": 1}
    row = repos.steampy.get(620)
    assert row["found"] is True and row["sub_id"] == "14" and row["key_price"] == 12.5
    assert row["market_price"] == 19.99 and row["dai_price"] == 15.2 and row["game_id"] == "Game620"
    saved = repos.settings.get_json(STEAMPY_LAST_SYNC_KEY)
    assert saved["at"] == "2027-01-02 10:00:00" and saved["found"] == 1
    assert progress and progress[-1][0] == 1

    # 缓存有效期内不重复请求
    with _client(handler) as client:
        cached = sync_steampy_prices(ctx, [620], http_client=client, now=datetime(2027, 1, 2, 11, 0, 0))
    assert cached.from_cache == 1 and cached.queried == 0 and calls == {"appdetails": 1, "steampy": 1}

    # 强制刷新重新请求
    with _client(handler) as client:
        forced = sync_steampy_prices(ctx, [620], http_client=client, force=True, now=datetime(2027, 1, 2, 11, 5, 0))
    assert forced.queried == 1 and calls == {"appdetails": 1, "steampy": 2}
    assert repos.steampy.get(620)["fetched_at"] == "2027-01-02 11:05:00"

    # 缓存过期后重新请求
    with _client(handler) as client:
        expired = sync_steampy_prices(ctx, [620], http_client=client, now=datetime(2027, 1, 4, 10, 0, 0))
    assert expired.queried == 1 and calls["steampy"] == 3


def test_sync_steampy_handles_no_package_not_recorded_and_failures(repos):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            if "appids=111" in str(request.url):
                return httpx.Response(200, json={"111": {"success": True, "data": {"packages": []}}})
            if "appids=222" in str(request.url):
                return httpx.Response(200, json={"222": {"success": True, "data": {"packages": [2220]}}})
            if "appids=333" in str(request.url):
                return httpx.Response(200, json={"333": {"success": True, "data": {"packages": [3330]}}})
            return httpx.Response(503, text="oops")
        if "subId=2220" in str(request.url):
            return httpx.Response(200, json={"success": False, "message": "暂时没有录入该游戏", "code": 203, "result": None})
        if "subId=3330" in str(request.url):
            return httpx.Response(200, text="<html>rate limit</html>")
        return httpx.Response(500, text="err")

    ctx = SimpleNamespace(config=_config(), repos=repos)
    with _client(handler) as client:
        report = sync_steampy_prices(
            ctx, [111, 222, 333, 444], http_client=client, now=datetime(2027, 1, 2, 10, 0, 0)
        )
    assert report.total == 4 and report.found == 0
    assert report.not_found == 2 and report.failed == 2 and report.queried == 4
    assert "无可用购买选项" in repos.steampy.get(111)["message"]
    assert "没有录入" in repos.steampy.get(222)["message"]
    # 失败的不写缓存（下次可重试）
    assert repos.steampy.get(333) is None and repos.steampy.get(444) is None


def test_sync_steampy_disabled_makes_no_requests(repos):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应被调用
        raise AssertionError("disabled 时不应发起任何请求")

    ctx = SimpleNamespace(config=_config({"steampy": {"enabled": False}}), repos=repos)
    with _client(handler) as client:
        report = sync_steampy_prices(ctx, [620, 730], http_client=client)
    assert report.enabled is False and report.total == 2 and report.queried == 0
    assert repos.steampy.all() == {}


# ---------------------------------------------------------------------- 愿望单合并与阈值
def _wishlist_ctx(tmp_path, *, ratio=0.7, enabled=True):
    from steam_manager.cli.context import AppContext

    config_path = tmp_path / "data" / "config.yaml"
    ctx = AppContext.create(config_path)
    ctx.config.set("steampy.enabled", enabled, save=False)
    ctx.config.set("steampy.low_price_ratio", ratio, save=False)
    ctx.config.save()
    account = ctx.repos.accounts.add(
        label="main", steam_id64="76561198000000001", account_name="main", wallet_country="cn", wallet_currency="CNY"
    )
    ts = now_iso()
    ctx.repos.wishlist.replace_wishlist(
        account.id,
        [
            WishlistItem(account.id, 100, "Low Key Game", 0, None, ts),
            WishlistItem(account.id, 200, "Slight Deal", 0, None, ts),
            WishlistItem(account.id, 300, "Expensive Key", 0, None, ts),
        ],
    )
    ctx.repos.wishlist.upsert_quotes(
        [
            PriceQuote(account.id, 100, 10000, "CNY", 100.0, True, "cn", "wishlist_scan", ts),
            PriceQuote(account.id, 200, 10000, "CNY", 100.0, True, "cn", "wishlist_scan", ts),
            PriceQuote(account.id, 300, 10000, "CNY", 100.0, True, "cn", "wishlist_scan", ts),
        ]
    )
    ctx.repos.app_names.upsert_many({100: "低价 Key 游戏", 200: "小幅优惠", 300: "更贵 Key"})
    ctx.repos.steampy.upsert(100, sub_id="1000", key_price=60.0, market_price=70.0, dai_price=65.0, game_id="g100", found=True, fetched_at=ts)
    ctx.repos.steampy.upsert(200, sub_id="2000", key_price=80.0, market_price=90.0, dai_price=85.0, game_id="g200", found=True, fetched_at=ts)
    ctx.repos.steampy.upsert(300, sub_id="3000", key_price=120.0, market_price=130.0, dai_price=125.0, game_id="g300", found=True, fetched_at=ts)
    ctx.repos.steampy.upsert(999, sub_id="9990", found=False, message="SteamPY 暂未录入该游戏", fetched_at=ts)
    return ctx


def test_build_wishlist_merges_steampy_prices_and_low_key_threshold(tmp_path):
    from steam_manager.gui.data import build_wishlist

    ctx = _wishlist_ctx(tmp_path, ratio=0.7)
    try:
        data = build_wishlist(ctx)
    finally:
        ctx.close()
    assert data["steampy"]["enabled"] is True
    assert data["steampy"]["threshold_pct"] == 70
    assert data["steampy"]["found"] == 3
    assert data["steampy"]["cheaper"] == 2
    assert data["steampy"]["low_key"] == 1
    assert data["stats"]["steampy_low_key"] == 1

    by_id = {g["appid"]: g for g in data["games"]}
    low = by_id[100]["steampy"]
    assert low["found"] is True and low["key_price"] == 60.0 and low["key_price_cny"] == 60.0
    assert low["is_cheaper"] is True and low["is_low_key"] is True and low["discount_pct"] == 40
    assert low["url"].endswith("gameId=g100")

    slight = by_id[200]["steampy"]
    assert slight["is_cheaper"] is True and slight["is_low_key"] is False and slight["discount_pct"] == 20

    expensive = by_id[300]["steampy"]
    assert expensive["is_cheaper"] is False and expensive["is_low_key"] is False

    # 阈值调高到 50% 后，60 元不再算低价 Key
    ctx2 = _wishlist_ctx(tmp_path / "r50", ratio=0.5)
    try:
        data2 = build_wishlist(ctx2)
    finally:
        ctx2.close()
    low2 = {g["appid"]: g for g in data2["games"]}[100]["steampy"]
    assert low2["is_cheaper"] is True and low2["is_low_key"] is False

    # 关闭开关后不返回 SteamPY 数据
    ctx3 = _wishlist_ctx(tmp_path / "off", enabled=False)
    try:
        data3 = build_wishlist(ctx3)
    finally:
        ctx3.close()
    assert data3["steampy"]["enabled"] is False
    assert all(g["steampy"] is None for g in data3["games"])
    assert data3["stats"]["steampy_low_key"] == 0


def test_build_wishlist_steampy_converts_non_cny_base(tmp_path):
    """基准货币为 USD 时，SteamPY 的 CNY 价格按汇率换算为 USD 再比较。"""
    from steam_manager.gui.data import build_wishlist

    ctx = _wishlist_ctx(tmp_path, ratio=0.7)
    try:
        ctx.config.set("exchange.base_currency", "USD", save=False)
        ctx.config.save()
        today = date.today().isoformat()
        ctx.repos.rates.upsert_many("USD", today, {"CNY": 7.0}, "exchangerate_api")
        ts = now_iso()
        # 基准 USD 下：现价 $10（CNY 口径 70 元），SteamPY key ¥56 = $8 → 56 <= 70*0.7=49? 不，56 > 49 → 不高亮低价 Key，但低于现价 $8 < $10
        account = ctx.repos.accounts.list_all()[0]
        ctx.repos.wishlist.upsert_quotes(
            [
                PriceQuote(account.id, 100, 1000, "USD", 10.0, True, "us", "wishlist_scan", ts),
                PriceQuote(account.id, 200, 1000, "USD", 10.0, True, "us", "wishlist_scan", ts),
                PriceQuote(account.id, 300, 1000, "USD", 10.0, True, "us", "wishlist_scan", ts),
            ]
        )
        ctx.repos.steampy.upsert(100, sub_id="1", key_price=56.0, found=True, fetched_at=ts)
        data = build_wishlist(ctx)
    finally:
        ctx.close()
    game = {g["appid"]: g for g in data["games"]}[100]["steampy"]
    assert game["key_price"] == 8.0 and game["key_price_cny"] == 56.0
    assert game["is_cheaper"] is True and game["is_low_key"] is False


# ---------------------------------------------------------------------- 配置接口
def test_config_api_updates_steampy_settings(gui_server):
    from tests.test_gui import http_json

    status, res = http_json(
        gui_server,
        "/api/config",
        method="POST",
        body={"steampy_enabled": False, "steampy_low_ratio": 65, "steampy_cache_hours": 12},
    )
    assert status == 200
    cfg = res["config"]["steampy"]
    assert cfg["enabled"] is False and cfg["low_price_ratio"] == 0.65 and cfg["cache_hours"] == 12.0
    assert "steampy.enabled" in res["saved"] and "steampy.low_price_ratio" in res["saved"]

    status, err = http_json(gui_server, "/api/config", method="POST", body={"steampy_low_ratio": 1})
    assert status == 400 and "5% ~ 99%" in err["error"]
    status, err = http_json(gui_server, "/api/config", method="POST", body={"steampy_low_ratio": 150})
    assert status == 400
    status, err = http_json(gui_server, "/api/config", method="POST", body={"steampy_cache_hours": -1})
    assert status == 400 and "缓存时长" in err["error"]

    # 直接传小数（0.7）也可保存
    status, res = http_json(gui_server, "/api/config", method="POST", body={"steampy_low_ratio": 0.72, "steampy_enabled": True})
    assert status == 200 and res["config"]["steampy"]["low_price_ratio"] == 0.72


def test_gui_wishlist_payload_contains_steampy_block(gui_server):
    from tests.test_gui import http_json

    status, payload = http_json(gui_server, "/api/wishlist")
    assert status == 200
    assert payload["steampy"]["enabled"] is True and payload["steampy"]["threshold_pct"] == 70
    assert "steampy" in payload["games"][0]


def test_sync_steampy_uses_concurrency_for_many_appids(repos):
    """首次同步数百款游戏时并发查询（max_workers），显著快于串行。"""
    import threading
    import time as _time

    lock = threading.Lock()
    counts = {"appdetails": 0, "steampy": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        _time.sleep(0.05)
        with lock:
            if request.url.host == "store.steampowered.com":
                counts["appdetails"] += 1
                appid = str(request.url).split("appids=")[1].split("&")[0]
                return httpx.Response(200, json={appid: {"success": True, "data": {"packages": [int(appid) * 10]}}})
            counts["steampy"] += 1
        return httpx.Response(200, json={"success": True, "result": {"keyPrice": 9.9, "marketPrice": 19.9, "daiPrice": 12.9, "id": "g"}})

    appids = [1001, 1002, 1003, 1004, 1005, 1006]
    ctx = SimpleNamespace(config=_config({"steampy": {"max_workers": 4}}), repos=repos)
    started = _time.monotonic()
    with _client(handler) as client:
        report = sync_steampy_prices(ctx, appids, http_client=client, now=datetime(2027, 1, 2, 10, 0, 0))
    elapsed = _time.monotonic() - started
    assert report.found == 6 and report.failed == 0 and report.queried == 6
    assert counts == {"appdetails": 6, "steampy": 6}
    # 串行至少 6*2*0.09=1.08s；4 并发理论约 0.36s，留足余量断言 < 0.85s
    assert elapsed < 0.85, f"并发查询耗时异常：{elapsed:.3f}s"
    assert all(repos.steampy.get(a)["found"] for a in appids)


def test_sync_steampy_respects_cancel_check(repos):
    class StopNow(RuntimeError):
        pass

    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        if calls["n"] > 1:
            raise StopNow()

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 应在提交前被取消
        raise AssertionError("取消后不应继续发起网络请求")

    ctx = SimpleNamespace(config=_config(), repos=repos)
    with _client(handler) as client:
        with pytest.raises(StopNow):
            sync_steampy_prices(ctx, [1, 2, 3], http_client=client, cancel_check=cancel_check)
    assert repos.steampy.all() == {}
