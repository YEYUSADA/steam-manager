"""SteamPY 价格模块测试：多购买选项解析、0.10 占位值、缓存同步、愿望单合并与配置校验。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest

from steam_manager.config import Config
from steam_manager.steampy.client import (
    PurchaseOption,
    SteamPyAuthError,
    SteamPyClient,
    SteamPyError,
    extract_purchase_options,
    fetch_purchase_options,
    fetch_sub_id,
    options_from_json,
    options_to_json,
    parse_game_response,
)
from steam_manager.steampy.service import STEAMPY_LAST_SYNC_KEY, SteampySyncReport, sync_steampy_prices
from steam_manager.storage.db import now_iso
from steam_manager.storage.models import PriceQuote, WishlistItem


def _config(data=None) -> Config:
    base = {
        "steampy": {
            "enabled": True, "low_price_ratio": 0.7, "cache_hours": 0,
            "sub_cache_days": 30, "delay_seconds": 0, "max_workers": 1,
        },
        "http": {"proxy": "", "timeout_seconds": 5.0},
    }
    if data:
        for key, value in data.items():
            base[key] = {**base.get(key, {}), **value} if isinstance(value, dict) else value
    return Config(data=base)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def _store_html(appid: int, options) -> str:
    """构造与 Steam 商店页一致的购买选项表单片段。"""
    inputs = "".join(
        f'<input type="hidden" name="{kind}" value="{oid}">'
        for kind, oid in options
    )
    return f"<html><title>在 Steam 上购买 App {appid}</title><form>{inputs}</form></html>"


def _py_json(key=None, market=None, dai=None, gid="game", ok=True, message="success"):
    return {
        "success": ok,
        "message": message,
        "result": (
            {"keyPrice": key, "marketPrice": market, "daiPrice": dai, "id": gid}
            if ok else None
        ),
    }


# ---------------------------------------------------------------------- 协议解析
def test_parse_game_response_ignores_placeholder_cdk():
    price = parse_game_response(
        620, "14",
        {"success": True, "result": {"keyPrice": 12.5, "marketPrice": 19.99, "daiPrice": "15.2", "id": "abc"}},
    )
    assert price.found is True and price.key_price == 12.5 and price.market_price == 19.99
    assert price.dai_price == 15.2 and price.game_id == "abc" and price.sub_id == "14" and price.has_cdk

    # 0.10 是 SteamPY 的“无 CDK”占位值，不是 1 毛钱 CDK
    placeholder = parse_game_response(2358720, "847489", _py_json(key=0.10, market=181.97, dai=176.34, gid="g1"))
    assert placeholder.found is True and placeholder.has_cdk is False
    assert placeholder.key_price is None and placeholder.dai_price == 176.34
    assert "暂无 CDK" in placeholder.message

    missing = parse_game_response(1, "2", {"success": False, "message": "暂时没有录入该游戏", "code": 203, "result": None})
    assert missing.found is False and "没有录入" in missing.message

    empty = parse_game_response(1, "2", _py_json(key=None, market=None, dai=None, ok=True))
    assert empty.found is False and "未返回有效价格" in empty.message

    with pytest.raises(SteamPyError):
        parse_game_response(1, "2", ["not", "a", "dict"])


def test_extract_purchase_options_and_json_roundtrip():
    html = _store_html(1623730, [
        ("bundleid", "77692"), ("subid", "576498"), ("subid", "576498"),
        ("bundleid", "38048"), ("bundleid", "96954"),
    ])
    options = extract_purchase_options(html)
    assert options == [
        PurchaseOption("subid", "576498"),
        PurchaseOption("bundleid", "38048"),
        PurchaseOption("bundleid", "77692"),
        PurchaseOption("bundleid", "96954"),
    ]
    assert options_from_json(options_to_json(options)) == options
    assert options_from_json("bad json") == []
    assert extract_purchase_options("") == []


def test_steampy_client_queries_game_endpoint_and_handles_errors():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "subId=576498" in str(request.url):
            return httpx.Response(200, json=_py_json(key=0.10, market=73.33, dai=71.06, gid="g1"))
        if "subId=203" in str(request.url):
            return httpx.Response(200, json=_py_json(ok=False, message="暂时没有录入该游戏"))
        if "subId=500" in str(request.url):
            return httpx.Response(200, text="<html>oops</html>")
        return httpx.Response(502, text="bad gateway")

    client = SteamPyClient(client=_client(handler))
    price = client.get_game_price(1623730, "576498")
    assert price.found and price.key_price is None and price.dai_price == 71.06 and price.has_cdk is False
    assert "steampy.com/xboot/common/plugIn/getGame" in seen[0] and "type=subid" in seen[0]

    missing = client.get_game_price(1, "203")
    assert missing.found is False and "没有录入" in missing.message

    with pytest.raises(SteamPyError, match="JSON"):
        client.get_game_price(1, "500")
    with pytest.raises(SteamPyError, match="HTTP 502"):
        client.get_game_price(1, "501")


def test_get_best_price_picks_lowest_valid_cdk_across_options():
    """实测《Marvel's Spider-Man 2》：主 subid 只有 0.10 占位，bundleid 45901 有真实 CDK ¥26。"""
    options = [PurchaseOption("subid", "1219797"), PurchaseOption("bundleid", "45901")]

    def handler(request: httpx.Request) -> httpx.Response:
        if "subId=1219797" in str(request.url):
            return httpx.Response(200, json=_py_json(key=0.10, market=258.66, dai=250.66, gid="g-main"))
        return httpx.Response(200, json=_py_json(key=26.00, market=468.51, dai=None, gid="g-bundle"))

    client = SteamPyClient(client=_client(handler))
    best = client.get_best_price(2651280, options)
    assert best.found and best.has_cdk and best.key_price == 26.0
    assert best.sub_id == "45901" and best.price_kind == "bundleid" and best.game_id == "g-bundle"
    assert best.dai_price == 250.66 and best.market_price == 258.66
    assert best.options_checked == 2 and best.options_total == 2


def test_get_best_price_all_options_missing_or_failed():
    options = [PurchaseOption("subid", "1"), PurchaseOption("bundleid", "2")]
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_py_json(ok=False, message="暂时没有录入该游戏"))
    missing = SteamPyClient(client=_client(handler)).get_best_price(1, options)
    assert missing.found is False and "没有录入" in missing.message and missing.options_checked == 2

    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")
    failed = SteamPyClient(client=_client(fail_handler)).get_best_price(1, options)
    assert failed.found is False and "HTTP 503" in failed.message


def test_fetch_purchase_options_html_primary_and_appdetails_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "store.steampowered.com" and "/app/620/" in str(request.url):
            return httpx.Response(200, text=_store_html(620, [("subid", "14"), ("bundleid", "99")]))
        if host == "store.steampowered.com" and "/api/appdetails" in str(request.url):
            return httpx.Response(200, json={"621": {"success": True, "data": {"packages": [88, 89]}}})
        return httpx.Response(200, text="<html>nothing</html>")

    with _client(handler) as client:
        opts = fetch_purchase_options(client, 620)
        assert opts == [PurchaseOption("subid", "14"), PurchaseOption("bundleid", "99")]
        assert fetch_sub_id(client, 620) == "14"
        assert fetch_purchase_options(client, 621) == [PurchaseOption("subid", "88"), PurchaseOption("subid", "89")]
        assert fetch_purchase_options(client, 622) == []


# ---------------------------------------------------------------------- 同步与缓存
def test_sync_steampy_prices_fetches_html_options_caches_and_forces(repos):
    calls = {"html": 0, "steampy": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            calls["html"] += 1
            return httpx.Response(200, text=_store_html(620, [("subid", "14")]))
        calls["steampy"] += 1
        return httpx.Response(200, json=_py_json(key=12.5, market=19.99, dai=15.2, gid="Game620"))

    ctx = SimpleNamespace(config=_config({"steampy": {"cache_hours": 24}}), repos=repos)
    now = datetime(2027, 1, 2, 10, 0, 0)
    progress = []
    with _client(handler) as client:
        report = sync_steampy_prices(
            ctx, [620], http_client=client, now=now, on_progress=lambda d, t, m: progress.append((d, t, m))
        )
    assert report.enabled and report.queried == 1 and report.found == 1 and report.failed == 0
    assert calls == {"html": 1, "steampy": 1}
    row = repos.steampy.get(620)
    assert row["found"] is True and row["sub_id"] == "14" and row["key_price"] == 12.5
    assert row["market_price"] == 19.99 and row["dai_price"] == 15.2 and row["game_id"] == "Game620"
    assert options_from_json(row["options_json"]) == [PurchaseOption("subid", "14")]
    saved = repos.settings.get_json(STEAMPY_LAST_SYNC_KEY)
    assert saved["at"] == "2027-01-02 10:00:00" and saved["found"] == 1
    assert progress and progress[-1][0] == 1

    # 缓存有效期内不重复请求
    with _client(handler) as client:
        cached = sync_steampy_prices(ctx, [620], http_client=client, now=datetime(2027, 1, 2, 11, 0, 0))
    assert cached.from_cache == 1 and cached.queried == 0 and calls == {"html": 1, "steampy": 1}

    # 强制刷新复用已缓存的购买选项，不再请求 Steam 商店页
    with _client(handler) as client:
        forced = sync_steampy_prices(ctx, [620], http_client=client, force=True, now=datetime(2027, 1, 2, 11, 5, 0))
    assert forced.queried == 1 and calls == {"html": 1, "steampy": 2}
    assert repos.steampy.get(620)["fetched_at"] == "2027-01-02 11:05:00"

    # 缓存过期后重新请求
    with _client(handler) as client:
        expired = sync_steampy_prices(ctx, [620], http_client=client, now=datetime(2027, 1, 4, 10, 0, 0))
    assert expired.queried == 1 and calls["steampy"] == 3


def test_sync_steampy_handles_no_package_not_recorded_and_failures(repos):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            if "/api/appdetails" in str(request.url):
                if "appids=444" in str(request.url):
                    return httpx.Response(503, text="oops")
                return httpx.Response(200, json={"111": {"success": False}})
            if "/app/111/" in str(request.url):
                return httpx.Response(200, text="<html>站点错误</html>")
            if "/app/222/" in str(request.url):
                return httpx.Response(200, text=_store_html(222, [("subid", "2220")]))
            if "/app/333/" in str(request.url):
                return httpx.Response(200, text=_store_html(333, [("subid", "3330")]))
            if "/app/444/" in str(request.url):
                return httpx.Response(503, text="oops")
            return httpx.Response(200, text="<html>nothing</html>")
        if "subId=2220" in str(request.url):
            return httpx.Response(200, json=_py_json(ok=False, message="暂时没有录入该游戏"))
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
            WishlistItem(account.id, 400, "Placeholder Key", 0, None, ts),
            WishlistItem(account.id, 500, "Dai Only Deal", 0, None, ts),
        ],
    )
    ctx.repos.wishlist.upsert_quotes(
        [
            PriceQuote(account.id, appid, 10000, "CNY", 100.0, True, "cn", "wishlist_scan", ts)
            for appid in (100, 200, 300, 400, 500)
        ]
    )
    ctx.repos.app_names.upsert_many({
        100: "低价 Key 游戏", 200: "小幅优惠", 300: "更贵 Key",
        400: "占位价游戏", 500: "仅代购优惠",
    })
    ctx.repos.steampy.upsert(100, sub_id="1000", key_price=60.0, market_price=70.0, dai_price=65.0, game_id="g100", found=True, fetched_at=ts)
    ctx.repos.steampy.upsert(200, sub_id="2000", key_price=80.0, market_price=90.0, dai_price=85.0, game_id="g200", found=True, fetched_at=ts)
    ctx.repos.steampy.upsert(300, sub_id="3000", key_price=120.0, market_price=130.0, dai_price=125.0, game_id="g300", found=True, fetched_at=ts)
    # 旧版缓存里残留的 0.10 占位值，展示时必须按“无 CDK”处理
    ctx.repos.steampy.upsert(400, sub_id="4000", key_price=0.10, market_price=120.0, dai_price=110.0, game_id="g400", found=True, fetched_at=ts)
    ctx.repos.steampy.upsert(500, sub_id="5000", key_price=None, market_price=90.0, dai_price=60.0, game_id="g500", found=True, fetched_at=ts)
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
    # 仅统计真实在售 CDK Key：100/200/300 有 CDK；400 为 0.10 占位、500 无 CDK
    assert data["steampy"]["found"] == 3
    assert data["steampy"]["cheaper"] == 2  # 100(CDK 60), 200(CDK 80)
    assert data["steampy"]["low_key"] == 1
    assert data["stats"]["steampy_low_key"] == 1

    by_id = {g["appid"]: g for g in data["games"]}
    low = by_id[100]["steampy"]
    assert low["found"] is True and low["key_price"] == 60.0 and low["key_price_cny"] == 60.0
    assert low["has_cdk"] is True and low["is_cheaper"] is True and low["is_low_key"] is True
    assert low["discount_pct"] == 40 and low["url"].endswith("gameId=g100")

    slight = by_id[200]["steampy"]
    assert slight["is_cheaper"] is True and slight["is_low_key"] is False and slight["discount_pct"] == 20

    expensive = by_id[300]["steampy"]
    assert expensive["is_cheaper"] is False and expensive["is_low_key"] is False

    placeholder = by_id[400]["steampy"]
    assert placeholder["key_price"] is None and placeholder["has_cdk"] is False
    assert placeholder["is_low_key"] is False and placeholder["is_cheaper"] is False

    dai_only = by_id[500]["steampy"]
    assert dai_only["has_cdk"] is False and dai_only["is_cheaper"] is False
    assert dai_only["key_price"] is None and dai_only["is_low_key"] is False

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
        # 基准 USD 下：现价 $10（CNY 口径 70 元），SteamPY key ¥56 = $8 < $10，但 > 70*0.7=49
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
    counts = {"html": 0, "steampy": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        _time.sleep(0.09)
        with lock:
            if request.url.host == "store.steampowered.com":
                counts["html"] += 1
                appid = str(request.url).split("/app/")[1].split("/")[0]
                return httpx.Response(200, text=_store_html(int(appid), [("subid", str(int(appid) * 10))]))
            counts["steampy"] += 1
        return httpx.Response(200, json=_py_json(key=9.9, market=19.9, dai=12.9, gid="g"))

    appids = [1001, 1002, 1003, 1004, 1005, 1006]
    ctx = SimpleNamespace(config=_config({"steampy": {"max_workers": 4}}), repos=repos)
    started = _time.monotonic()
    with _client(handler) as client:
        report = sync_steampy_prices(ctx, appids, http_client=client, now=datetime(2027, 1, 2, 10, 0, 0))
    elapsed = _time.monotonic() - started
    assert report.found == 6 and report.failed == 0 and report.queried == 6
    assert counts == {"html": 6, "steampy": 6}
    # 串行至少 6*2*0.09=1.08s；4 并发理论约 0.36s，留足余量断言 < 0.95s
    assert elapsed < 0.95, f"并发查询耗时异常：{elapsed:.3f}s"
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


# ---------------------------------------------------------------------- v0.7.2：参照价 / 实时 / 5 轮扫描
def test_steampy_baseline_cn_vs_lowest(tmp_path):
    """参照价可选国区实际价格（默认）或所有地区账户最低价，低价 Key 判定随之变化。"""
    from steam_manager.cli.context import AppContext
    from steam_manager.gui.data import build_wishlist

    def make(baseline: str, folder: str):
        ctx = AppContext.create(tmp_path / folder / "config.yaml")
        ctx.config.set("steampy.enabled", True, save=False)
        ctx.config.set("steampy.baseline", baseline, save=False)
        ctx.config.set("steampy.low_price_ratio", 0.70, save=False)
        ctx.config.save()
        cn = ctx.repos.accounts.add(
            label="cn", steam_id64="76561198000000001", account_name="cn",
            wallet_country="cn", wallet_currency="CNY",
        )
        tr = ctx.repos.accounts.add(
            label="tr", steam_id64="76561198000000002", account_name="tr",
            wallet_country="tr", wallet_currency="TRY",
        )
        ts = now_iso()
        ctx.repos.wishlist.replace_wishlist(
            cn.id, [WishlistItem(cn.id, 100, "Game", 0, None, ts)]
        )
        ctx.repos.wishlist.upsert_quotes(
            [
                PriceQuote(cn.id, 100, 10000, "CNY", 100.0, True, "cn", "wishlist_scan", ts),
                PriceQuote(tr.id, 100, 2000, "USD", 40.0, True, "tr", "wishlist_scan", ts),
            ]
        )
        ctx.repos.app_names.upsert_many({100: "比价游戏"})
        ctx.repos.steampy.upsert(100, sub_id="1000", key_price=60.0, found=True, fetched_at=ts)
        return ctx

    # 默认 baseline=cn：参照价 100，60 <= 70 → 触发低价 Key
    ctx_cn = make("cn", "cn")
    try:
        data_cn = build_wishlist(ctx_cn)
    finally:
        ctx_cn.close()
    py_cn = data_cn["games"][0]["steampy"]
    assert data_cn["steampy"]["baseline"] == "cn"
    assert py_cn["reference_price"] == 100.0 and py_cn["reference_baseline"] == "cn"
    assert py_cn["is_low_key"] is True

    # baseline=lowest：参照价 40，60 > 28 → 不触发
    ctx_low = make("lowest", "low")
    try:
        data_low = build_wishlist(ctx_low)
    finally:
        ctx_low.close()
    py_low = data_low["games"][0]["steampy"]
    assert py_low["reference_price"] == 40.0 and py_low["reference_baseline"] == "lowest"
    assert py_low["is_low_key"] is False


def test_steampy_default_config_is_realtime():
    """默认配置：缓存 0 小时、参照价 cn、5 轮 / 60 秒自动扫描。"""
    cfg = Config(data={})
    assert cfg.get("steampy.cache_hours") == 0
    assert cfg.get("steampy.baseline") == "cn"
    assert cfg.get("steampy.live_rounds") == 5
    assert cfg.get("steampy.live_interval_seconds") == 60


def test_sync_steampy_realtime_never_uses_price_cache(repos):
    """cache_hours=0 时每次扫描都会重新请求 SteamPY（仅复用购买选项）。"""
    calls = {"html": 0, "steampy": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.steampowered.com":
            calls["html"] += 1
            return httpx.Response(200, text=_store_html(620, [("subid", "14")]))
        calls["steampy"] += 1
        return httpx.Response(200, json=_py_json(key=12.5, market=19.99, dai=15.2, gid="Game620"))

    ctx = SimpleNamespace(config=_config({"steampy": {"cache_hours": 0}}), repos=repos)
    with _client(handler) as client:
        r1 = sync_steampy_prices(ctx, [620], http_client=client, now=datetime(2027, 1, 2, 10, 0, 0))
        r2 = sync_steampy_prices(ctx, [620], http_client=client, now=datetime(2027, 1, 2, 10, 0, 10))
    assert r1.queried == 1 and r2.queried == 1 and r1.from_cache == 0 and r2.from_cache == 0
    assert calls == {"html": 1, "steampy": 2}


def test_job_steampy_live_runs_max_rounds_and_stops(repos, monkeypatch):
    """实时扫描任务最多 5 轮、轮间等待、完成后自动停止并记录日志。"""
    from steam_manager.gui import jobs as gui_jobs

    calls = []

    def fake_sync(ctx, appids, **kw):
        calls.append(list(appids))
        if kw.get("cancel_check"):
            kw["cancel_check"]()
        return SteampySyncReport(enabled=True, total=len(appids), queried=len(appids), found=1)

    monkeypatch.setattr(gui_jobs, "sync_steampy_prices", fake_sync)
    ctx = SimpleNamespace(config=_config(), repos=repos)
    job = gui_jobs.Job(id="j-live", kind="steampy-live", title="SteamPY 实时扫描")

    class Stopper:
        def __init__(self, interval):
            self.interval = interval

    monkeypatch.setattr(gui_jobs.time, "sleep", lambda s: None)
    ts = now_iso()
    acc = repos.accounts.add(label="main", steam_id64="76561198000000001", account_name="main")
    repos.wishlist.replace_wishlist(acc.id, [WishlistItem(acc.id, 620, "Portal 2", 0, None, ts)])
    result = gui_jobs.job_steampy_live(ctx, job, rounds=3, interval_seconds=2)
    assert result["rounds_done"] == 3 and len(calls) == 3
    assert job.progress == 100 and job.status != "failed"
    assert any("自动停止" in line["text"] for line in job.lines)


def test_job_steampy_live_can_cancel_between_rounds(repos, monkeypatch):
    """轮间等待时收到终止指令应立即中止，不再执行下一轮。"""
    from steam_manager.gui import jobs as gui_jobs

    class StopNow(gui_jobs.JobCancelledError):
        pass

    calls = []

    def fake_sync(ctx, appids, **kw):
        calls.append(1)
        return SteampySyncReport(enabled=True, total=len(appids))

    monkeypatch.setattr(gui_jobs, "sync_steampy_prices", fake_sync)
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda s: (_ for _ in ()).throw(StopNow()))
    ts = now_iso()
    acc = repos.accounts.add(label="main", steam_id64="76561198000000001", account_name="main")
    repos.wishlist.replace_wishlist(acc.id, [WishlistItem(acc.id, 620, "Portal 2", 0, None, ts)])
    ctx = SimpleNamespace(config=_config(), repos=repos)
    job = gui_jobs.Job(id="j-live2", kind="steampy-live", title="SteamPY 实时扫描")
    with pytest.raises(gui_jobs.JobCancelledError):
        gui_jobs.job_steampy_live(ctx, job, rounds=5, interval_seconds=3)
    assert len(calls) == 1


def test_config_api_baseline_and_auto_start_live_job(gui_server, monkeypatch):
    """设置页切换参照价、校验非法值；开启开关时自动启动 5 轮实时扫描任务。"""
    from steam_manager.gui import server as gui_server_mod
    from tests.test_gui import http_json

    monkeypatch.setattr(gui_server_mod, "job_steampy_live", lambda ctx, job, **kw: {"rounds_done": 5, **kw})
    status, res = http_json(gui_server, "/api/config", method="POST", body={"steampy_enabled": False})
    assert status == 200
    status, err = http_json(gui_server, "/api/config", method="POST", body={"steampy_baseline": "invalid"})
    assert status == 400 and "参照价" in err["error"]
    status, res = http_json(
        gui_server, "/api/config", method="POST",
        body={"steampy_enabled": True, "steampy_baseline": "lowest"},
    )
    assert status == 200
    assert res["config"]["steampy"]["baseline"] == "lowest"
    assert res["config"]["steampy"]["cache_hours"] == 0
    assert res.get("live_job") and res["live_job"]["kind"] == "steampy-live"

    # 手动重启接口
    status, job = http_json(gui_server, "/api/jobs/steampy-live", method="POST", body={})
    assert status == 202 and job["kind"] == "steampy-live"


def test_single_game_query_and_store_compare_steampy(gui_server, monkeypatch):
    """单款游戏实时查询与商店侧比价均包含 SteamPY 数据。"""
    from steam_manager.gui import data as gui_data
    from tests.test_gui import http_json

    monkeypatch.setattr(
        gui_data,
        "query_steampy_for_app",
        lambda ctx, appid, **kw: {
            "appid": appid, "sub_id": "14", "price_kind": "subid",
            "key_price": 20.0, "market_price": 30.0, "dai_price": 25.0,
            "game_id": "g620", "found": True, "message": "", "fetched_at": now_iso(),
        },
    )
    status, res = http_json(
        gui_server, "/api/steampy/query", method="POST", body={"appid": 620, "reference_price": 100}
    )
    assert status == 200 and res["steampy"]["key_price"] == 20.0
    assert res["steampy"]["is_low_key"] is True and res["steampy"]["reference_price"] == 100.0

    status, cmp = http_json(gui_server, "/api/store/compare", method="POST", body={"appid": 620, "auto": True})
    assert status == 200 and cmp["steampy"] is not None and cmp["steampy"]["found"] is True
    assert cmp["steampy_config"]["baseline"] == "cn"


# ---------------------------------------------------------------------- v0.7.3：在售报价前 5 名
def test_list_quotes_parses_sellers_and_requires_token():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "accessToken=tok" in str(request.headers) or request.headers.get("accessToken") == "tok"
        assert "listSale" in str(request.url) and "sort=keyPrice" in str(request.url)
        return httpx.Response(200, json={
            "success": True,
            "result": {"content": [
                {"id": "s2", "keyPrice": 30.0, "discount": 0.85, "stock": 2, "steamName": "卖家乙"},
                {"id": "s1", "keyPrice": 26.0, "discount": None, "stock": 5, "steamName": "卖家甲"},
                {"id": "s3", "keyPrice": "bad", "stock": 9, "steamName": "卖家丙"},
            ], "totalElements": 2},
        })

    client = SteamPyClient(client=_client(handler), access_token="tok")
    quotes = client.list_quotes("game-1")
    assert [q.seller for q in quotes] == ["卖家甲", "卖家乙"]  # 价格升序
    assert quotes[0].price == 26.0 and quotes[0].stock == 5 and quotes[1].discount == 0.85

    anonymous = SteamPyClient(client=_client(handler))
    assert anonymous.list_quotes("game-1") == ()


def test_get_best_price_attaches_quotes_when_token_configured():
    options = [PurchaseOption("subid", "1")]

    def handler(request: httpx.Request) -> httpx.Response:
        if "getGame" in str(request.url):
            return httpx.Response(200, json=_py_json(key=26.0, market=40.0, dai=38.0, gid="gid-9"))
        return httpx.Response(200, json={"success": True, "result": {"content": [
            {"id": "s1", "keyPrice": 26.0, "stock": 3, "steamName": "甲"},
            {"id": "s2", "keyPrice": 27.5, "stock": 1, "steamName": "乙"},
        ]}})

    client = SteamPyClient(client=_client(handler), access_token="tok")
    best = client.get_best_price(1, options)
    assert best.has_cdk and len(best.quotes) == 2
    assert best.quotes[0].seller == "甲" and best.quotes[0].price == 26.0
    assert best.quotes_message == ""

    no_token = SteamPyClient(client=_client(handler))
    plain = no_token.get_best_price(1, options)
    assert plain.quotes == () and "登录态" in plain.quotes_message


# ---------------------------------------------------------------------- v0.7.4：本地令牌 / 在售 CDK 为准
def test_get_best_price_uses_sale_quotes_over_stale_aggregate(monkeypatch):
    """在售 CDK 报价列表优先于 getGame 聚合价（实测黑神话聚合 ¥399 滞后、在售 ¥171）。"""
    from steam_manager.steampy import browser_token

    monkeypatch.setattr(
        browser_token, "get_access_token", lambda config, **kw: ("tok-local", "本地浏览器")
    )
    options = [PurchaseOption("subid", "847489")]

    def handler(request: httpx.Request) -> httpx.Response:
        if "getGame" in str(request.url):
            # 聚合接口返回过期的 399 元
            return httpx.Response(200, json=_py_json(key=399.0, market=181.97, dai=176.34, gid="811661096296386560"))
        return httpx.Response(200, json={"success": True, "result": {"content": [
            {"id": "s1", "keyPrice": 171.00, "discount": 0.64, "stock": 1, "steamName": "亏****喽"},
            {"id": "s2", "keyPrice": 171.90, "discount": 0.64, "stock": 1, "steamName": "凉****钞"},
        ]}})

    client = SteamPyClient(client=_client(handler), access_token="tok-local")
    best = client.get_best_price(2358720, options)
    assert best.key_price == 171.00 and best.has_cdk
    assert [q.price for q in best.quotes] == [171.00, 171.90]

    # 令牌有效但无在售 CDK：不得拿过期的聚合价冒充
    def empty_sales(request: httpx.Request) -> httpx.Response:
        if "getGame" in str(request.url):
            return httpx.Response(200, json=_py_json(key=399.0, market=181.97, dai=176.34, gid="811661096296386560"))
        return httpx.Response(200, json={"success": True, "result": {"content": []}})

    none = SteamPyClient(client=_client(empty_sales), access_token="tok-local").get_best_price(2358720, options)
    assert none.key_price is None and none.has_cdk is False and "暂无在售 CDK" in none.quotes_message


def test_browser_token_regex_extracts_candidate_without_logging(tmp_path, monkeypatch):
    """本地浏览器存储中的 accessToken 可被提取，候选令牌经接口校验后返回且不写日志。"""
    from steam_manager.steampy import browser_token

    fake_store = tmp_path / "Local Storage" / "leveldb"
    fake_store.mkdir(parents=True)
    (fake_store / "000001.ldb").write_bytes(
        b"prefix\x134accessToken\x01\xb7g\tG\xb81cd438e873a94570aa99801f670da83c\x17\x11"
    )
    monkeypatch.setattr(browser_token, "_candidate_paths", lambda: [("Edge", fake_store / "000001.ldb")])
    monkeypatch.setattr(browser_token, "_verify_token", lambda token, **kw: token == "1cd438e873a94570aa99801f670da83c")
    token, source = browser_token.discover_browser_access_token(force=True)
    assert token == "1cd438e873a94570aa99801f670da83c" and "自动获取" in source


def test_detect_token_endpoint_never_returns_token(gui_server, monkeypatch):
    """检测接口只返回状态与来源，绝不返回令牌本身。"""
    from steam_manager.steampy import browser_token
    from tests.test_gui import http_json

    monkeypatch.setattr(
        browser_token, "discover_browser_access_token", lambda **kw: ("secret-token-value", "已从本机浏览器自动获取")
    )
    status, res = http_json(gui_server, "/api/steampy/detect-token", method="POST", body={})
    assert status == 200 and res["ok"] is True and "自动获取" in res["source"]
    assert "secret-token-value" not in str(res)
    assert res["config"]["token_ok"] is True


# ---------------------------------------------------------------------- v0.7.5：侧栏常显 / 登录失效 / 节流
def test_list_quotes_auth_expired_is_distinct_from_no_listing():
    """SteamPY 判定登录失效时应抛 SteamPyAuthError，且价格结果带 auth_expired 标记。"""
    options = [PurchaseOption("subid", "1")]

    def handler(request: httpx.Request) -> httpx.Response:
        if "getGame" in str(request.url):
            return httpx.Response(200, json=_py_json(key=22.0, market=30.0, dai=28.0, gid="gid-auth"))
        assert "listSale" in str(request.url)
        return httpx.Response(200, json={"code": 401, "success": False, "message": "登录已失效,请重新登录"})

    client = SteamPyClient(client=_client(handler), access_token="expired-tok")
    with pytest.raises(SteamPyAuthError) as err:
        client.list_quotes("gid-auth")
    assert "登录已失效" in str(err.value)

    best = client.get_best_price(1, options)
    assert best.auth_expired is True and best.key_price is None and best.has_cdk is False
    assert "登录已失效" in best.quotes_message and "暂无在售" not in best.quotes_message


def _no_cdk_ctx(tmp_path):
    """含“令牌有效但无在售 CDK”记录与一个无 CDK 报价的账号上下文。"""
    from steam_manager.cli.context import AppContext
    from steam_manager.gui import data as gui_data

    ctx = AppContext.create(tmp_path / "cfg" / "config.yaml")
    ctx.config.set("steampy.enabled", True, save=False)
    ctx.config.save()
    ctx.repos.accounts.add(label="main", steam_id64="76561198000000001", account_name="main", wallet_country="cn", wallet_currency="CNY")
    ts = now_iso()
    ctx.repos.steampy.upsert(
        4001890, sub_id="1404378", price_kind="subid", key_price=None,
        game_id="gid-4001890", found=True, message="SteamPY 当前暂无在售 CDK 报价",
        quotes_json="[]", options_json='[{"kind":"subid","id":"1404378"}]', fetched_at=ts,
    )
    ctx.repos.settings.set_json("steampy_token_status", {"ok": True, "source": "测试令牌"})
    return ctx, gui_data


def test_steampy_payload_marks_no_cdk_state_instead_of_missing_token(tmp_path):
    """令牌有效但无在售 CDK：payload 状态为 empty，文案不再是“未检测到登录态”。"""
    ctx, gui_data = _no_cdk_ctx(tmp_path)
    try:
        row = ctx.repos.steampy.get(4001890)
        cfg = gui_data.steampy_config(ctx)
        assert cfg["token_ok"] is True and cfg["access_token_set"] is False
        payload = gui_data._steampy_payload(
            row, min_price=14.43, reference_price=20.46, reference_baseline="cn",
            reference_note="国区实际价格", cny_rate=1.0, ratio=0.7,
            token_configured=bool(cfg["token_ok"] or cfg["access_token_set"]),
        )
        assert payload["found"] is False and payload["has_cdk"] is False
        assert payload["status"] == "empty"
        assert payload["quotes_message"] == "SteamPY 当前暂无在售 CDK 报价"
        assert "登录态" not in payload["quotes_message"]
        assert payload["url"].endswith("gid-4001890")
    finally:
        ctx.close()


def test_store_compare_auto_always_returns_steampy_block_for_no_cdk_game(gui_server, monkeypatch):
    """商店侧栏对“无在售 CDK”的游戏也必须返回 SteamPY 区块（此前 found=False 会被前端吞掉）。"""
    from steam_manager.gui.server import _quiet_context
    from tests.test_gui import http_json

    with _quiet_context(gui_server.config_path) as ctx:
        ctx.repos.settings.set_json("steampy_token_status", {"ok": True, "source": "测试令牌"})
        ts = now_iso()
        ctx.repos.steampy.upsert(
            620, sub_id="14", found=True, message="SteamPY 当前暂无在售 CDK 报价",
            quotes_json="[]", fetched_at=ts,
        )
    status, cmp = http_json(gui_server, "/api/store/compare", method="POST", body={"appid": 620, "auto": True})
    assert status == 200 and cmp["steampy"] is not None
    assert cmp["steampy"]["has_cdk"] is False and cmp["steampy"]["status"] == "empty"
    assert "暂无在售 CDK" in cmp["steampy"]["quotes_message"]

    status, res = http_json(gui_server, "/api/steampy/query", method="POST", body={"appid": 620, "reference_price": 99})
    assert status == 200 and res["steampy"]["status"] == "empty"


def test_store_compare_auto_throttles_steampy_but_manual_refresh_is_live(tmp_path, monkeypatch):
    """自动检索复用 60 秒内的 SteamPY 结果；显式刷新各区价格时实时查询（throttle=0）。"""
    from steam_manager.cli.context import AppContext
    from steam_manager.gui import data as gui_data
    from steam_manager.steam_api.endpoints import PriceInfo, StoreApi
    from steam_manager.storage.models import PriceQuote

    ctx = AppContext.create(tmp_path / "cfg2" / "config.yaml")
    ctx.config.set("steampy.enabled", True, save=False)
    ctx.config.save()
    acc = ctx.repos.accounts.add(label="main", steam_id64="76561198000000002", account_name="main", wallet_country="cn", wallet_currency="CNY")
    ts = now_iso()
    ctx.repos.wishlist.upsert_quotes([PriceQuote(acc.id, 4001890, 2046, "CNY", 20.46, True, "cn", "store_compare", ts)])
    calls = []

    def fake_query(c, appid, **kw):
        calls.append((appid, kw.get("throttle_seconds")))
        return c.repos.steampy.get(int(appid))

    monkeypatch.setattr(gui_data, "query_steampy_for_app", fake_query)
    monkeypatch.setattr(
        StoreApi, "get_prices_bulk",
        lambda self, appids, country_code, default_currency=None: {int(a): PriceInfo(int(a), True, "CNY", 2046) for a in appids},
    )
    monkeypatch.setattr(StoreApi, "get_localized_names", lambda self, appids, **kw: {})
    try:
        gui_data.build_store_compare(ctx, 4001890, auto=True)
        gui_data.build_store_compare(ctx, 4001890, refresh=True)
    finally:
        ctx.close()
    assert calls == [(4001890, 60.0), (4001890, 0.0)]
