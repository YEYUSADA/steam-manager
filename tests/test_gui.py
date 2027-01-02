"""可视化界面后端测试：数据汇总、配置/账号 API、商店加愿望单自动写低价区、启动、任务管理。"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest

from steam_manager.cli.context import AppContext
from steam_manager.gui import images as gui_images
from steam_manager.gui.images import (
    ImageCache,
    ImageNotFound,
    asset_url_map,
    build_asset_url,
    sniff_content_type,
)
from steam_manager.gui.jobs import JobManager
from steam_manager.gui.server import create_gui_server
from steam_manager.gui.store_proxy import (
    STORE_RELAY_PREFIX,
    StoreProxy,
    StoreProxyError,
    decode_relay_target,
    encode_relay_target,
    rewrite_store_html,
    sanitize_relay_url,
    sanitize_set_cookie,
    sanitize_store_url,
)
from steam_manager.steam_api.endpoints import PriceInfo, StoreApi, StoreSessionApi, WishlistEntry
from steam_manager.steam_api.exchange import ExchangeRateService, RateQuote
from steam_manager.storage.db import now_iso
from steam_manager.storage.models import PriceQuote, WishlistItem
from steam_manager.switcher.launcher import LaunchResult, LaunchService
from steam_manager.wishlist.service import WishlistService

SID_MAIN = "76561198000000001"
SID_ALT1 = "76561198000000002"
SID_ALT2 = "76561198000000003"


# ---------------------------------------------------------------------- 测试数据
class Fixture:
    """预置三账号（CN/US/TR）、汇率、愿望单与游戏库数据的临时环境。"""

    def __init__(self, tmp_path: Path) -> None:
        self.config_path = tmp_path / "data" / "config.yaml"
        ctx = AppContext.create(self.config_path)
        repos = ctx.repos
        self.main = repos.accounts.add(
            label="main", steam_id64=SID_MAIN, account_name="main_login", wallet_country="cn", wallet_currency="CNY"
        )
        self.alt1 = repos.accounts.add(
            label="alt1", steam_id64=SID_ALT1, account_name="alt1_login", wallet_country="us", wallet_currency="USD"
        )
        self.alt2 = repos.accounts.add(
            label="alt2", steam_id64=SID_ALT2, account_name="alt2_login", wallet_country="tr", wallet_currency="USD"
        )
        # 给每个账号写入一个假的商店 Cookie（只用于让商店会话可用；HTTP 调用都会在测试里被替换）
        for account in (self.main, self.alt1, self.alt2):
            ctx.secrets.update(
                account.id,
                cookies={
                    "sessionid": "sid",
                    "steamLoginSecure": f"{account.steam_id64}||a.b.c",
                },
            )
        today = date.today().isoformat()
        repos.rates.upsert_many("CNY", today, {"USD": 7.0}, "exchangerate_api")

        ts = now_iso()
        # 愿望单：main 与 alt1 有 Portal 2（620）；alt2 没有
        repos.wishlist.replace_wishlist(self.main.id, [WishlistItem(self.main.id, 620, "Portal 2", 0, None, ts)])
        repos.wishlist.replace_wishlist(self.alt1.id, [WishlistItem(self.alt1.id, 620, "Portal 2", 0, None, ts)])
        repos.wishlist.replace_wishlist(self.alt2.id, [])
        repo = repos.wishlist
        repo.upsert_quotes(
            [
                PriceQuote(self.main.id, 620, 9900, "CNY", 99.0, True, "cn", "wishlist_scan", ts),
                PriceQuote(self.alt1.id, 620, 1999, "USD", 139.93, True, "us", "wishlist_scan", ts),
                PriceQuote(self.alt2.id, 620, 999, "USD", 69.93, True, "tr", "probe", ts),
            ]
        )
        # 游戏库：main 直接拥有 620、440；alt1 直接拥有 440，家庭库可见 620（来源 main）与 999（外部成员）
        repos.library.replace_direct_games(self.main.id, [(620, "Portal 2"), (440, "Team Fortress 2")])
        repos.library.replace_direct_games(self.alt1.id, [(440, "Team Fortress 2")])
        from steam_manager.storage.models import OwnedGame

        repos.library.replace_family_games(
            self.alt1.id,
            [
                OwnedGame(
                    account_id=self.alt1.id,
                    appid=620,
                    name="Portal 2",
                    is_family_shared=True,
                    source_account_id=self.main.id,
                    source="family_api",
                    scanned_at=ts,
                ),
                OwnedGame(
                    account_id=self.alt1.id,
                    appid=999,
                    name="Family Only",
                    is_family_shared=True,
                    source_account_id=None,
                    source="family_api",
                    scanned_at=ts,
                ),
            ],
            source="family_api",
        )
        repos.app_names.upsert_many({620: "传送门 2", 440: "军团要塞 2"})
        ctx.close()


@pytest.fixture()
def server(tmp_path: Path):
    fx = Fixture(tmp_path)
    srv = create_gui_server(fx.config_path, host="127.0.0.1", port=0).start_background()
    srv.fixture = fx  # type: ignore[attr-defined]
    yield srv
    srv.close()


def http_json(
    server: Any, path: str, method: str = "GET", body: Optional[Dict[str, Any]] = None
) -> Tuple[int, Any]:
    url = server.url.rstrip("/") + path
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            raw = resp.read()
            ctype = resp.headers.get("content-type", "")
            return resp.status, json.loads(raw.decode("utf-8")) if "json" in ctype else raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return exc.code, raw


def wait_job(server: Any, job_id: str, timeout: float = 15.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = server.jobs.get(job_id)
        if job is not None and job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError(f"任务未在 {timeout} 秒内结束：{server.jobs.get(job_id)!r}")


def flat_job_text(job: Dict[str, Any]) -> str:
    return "\n".join(line["text"] for line in job.get("lines", []))


# ---------------------------------------------------------------------- 静态与只读数据
def test_static_pages_and_health(server):
    status, raw = http_json(server, "/")
    assert status == 200
    html = raw.decode("utf-8")
    assert "steam游戏管家" in html and "多账号管家" not in html
    assert 'data-page="jobs"' in html and 'id="navJobsCount"' in html and 'id="basePill"' in html
    assert '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">' in html
    assert "/static/favicon.svg" in html
    status, css = http_json(server, "/static/style.css")
    assert status == 200 and b".wl-row" in css
    status, js = http_json(server, "/static/app.js")
    assert status == 200 and b"/api/jobs/launch" in js and b"/api/store/gateway" in js
    assert b"/api/login/reset" in js and b"/cancel" in js and b"/confirm" in js
    assert b"auto: true" in js and b"base_currency" in js and b"queue-grid" in js
    assert b"filter-bar" in js and b"search-field" in js and b"toggle-chip" in js and b"result-count" in js
    status, css = http_json(server, "/static/style.css")
    assert status == 200 and b".queue-grid" in css and b".global-header" in css
    assert b".filter-bar" in css and b".toggle-chip" in css and b".result-count" in css
    status, icon = http_json(server, "/static/favicon.svg")
    assert status == 200 and b"<svg" in icon and b"<circle" in icon
    status, ico = http_json(server, "/static/favicon.ico")
    assert status == 200 and ico[:4] == b"\x00\x00\x01\x00"
    status, ico2 = http_json(server, "/favicon.ico")
    assert status == 200 and ico2[:4] == b"\x00\x00\x01\x00"
    status, health = http_json(server, "/api/health")
    assert status == 200 and health["ok"] is True and health["version"] == "0.7.8"
    status, _ = http_json(server, "/api/nope")
    assert status == 404


def test_wishlist_payload_has_names_regional_prices_targets_actions_and_images(server):
    status, data = http_json(server, "/api/wishlist")
    assert status == 200
    assert data["stats"]["total"] == 1
    # main 已直接拥有 620：只移除愿望单、不再添加
    assert data["stats"]["adds"] == 0 and data["stats"]["removes"] == 2
    game = data["games"][0]
    assert game["appid"] == 620 and game["name"] == "传送门 2"  # 优先中文名
    assert game["is_owned"] is True and game["owned_by"] == ["main"]
    assert game["is_unowned_dlc"] is False
    assert game["name_en"] == "Portal 2"
    assert game["images"]["header"] == "/api/image/620/header"
    assert game["images"]["library"] == "/api/image/620/library"
    assert game["min_price_cny"] is None
    assert game["target_accounts"] == []
    offers = {o["account_label"]: o for o in game["offers"]}
    assert offers["main"]["local_price"] == "¥99.00" and offers["main"]["in_wishlist"] is True
    assert offers["main"]["is_target"] is False
    assert offers["alt1"]["local_price"] == "$19.99" and abs(offers["alt1"]["price_cny"] - 139.93) < 0.01
    assert offers["alt2"]["is_lowest"] is False and offers["alt2"]["is_target"] is False
    assert offers["alt2"]["in_wishlist"] is False and offers["alt2"]["local_price"] == "$9.99"
    actions = {(a["account_label"], a["action"]) for a in game["actions"]}
    assert actions == {("main", "remove"), ("alt1", "remove")}
    assert all(a["reason"] for a in game["actions"])
    assert any("直接拥有" in n for n in game["notes"])


def test_library_payload_groups_sources_and_launch_candidates(server):
    status, data = http_json(server, "/api/library")
    assert status == 200
    assert data["stats"]["total"] == 3  # 620 / 440 / 999
    games = {g["appid"]: g for g in data["games"]}
    portal = games[620]
    assert portal["name"] == "传送门 2" and portal["has_direct"] is True
    assert [d["label"] for d in portal["direct_accounts"]] == ["main"]
    assert [f["label"] for f in portal["family_accounts"]] == ["alt1"]
    assert portal["family_accounts"][0]["owner_label"] == "main"
    assert portal["family_accounts"][0]["owner_text"] == "main"
    assert portal["owner_labels"] == ["main"]
    # 有直接拥有者时，候选只能是直接拥有账号（家庭库可见账号不可启动）
    assert [(c["label"], c["is_family"]) for c in portal["launch_candidates"]] == [("main", False)]

    family_only = games[999]
    assert family_only["has_direct"] is False and family_only["is_family_only"] is True
    assert family_only["name"] == "Family Only"  # 无中文名回退英文名
    assert family_only["external_owners"] == ["其他家庭成员"]
    assert family_only["family_accounts"][0]["owner_text"] == "其他家庭成员"
    assert [(c["label"], c["is_family"]) for c in family_only["launch_candidates"]] == [("alt1", True)]
    assert "其他家庭成员" in family_only["launch_candidates"][0]["origin"]

    tf2 = games[440]
    assert sorted(d["label"] for d in tf2["direct_accounts"]) == ["alt1", "main"]
    assert sorted(c["label"] for c in tf2["launch_candidates"]) == ["alt1", "main"]


def test_accounts_payload_reports_credential_status_without_leaking_secrets(server):
    status, data = http_json(server, "/api/accounts")
    assert status == 200
    assert [a["label"] for a in data["accounts"]] == ["main", "alt1", "alt2"]
    for account in data["accounts"]:
        assert account["has_cookie"] is True
        assert account["has_shared_secret"] is False and account["has_api_key"] is False
    main = data["accounts"][0]
    assert main["country"] == "CN" and main["currency"] == "CNY"
    assert main["wishlist_count"] == 1 and main["direct_count"] == 2 and main["family_count"] == 0
    raw = json.dumps(data, ensure_ascii=False)
    assert "steamLoginSecure" not in raw and "a.b.c" not in raw


def test_rates_payload_config_read_and_update(server):
    status, rates = http_json(server, "/api/rates")
    assert status == 200 and rates["base"] == "CNY"
    rows = {r["currency"]: r for r in rates["rows"]}
    assert rows["CNY"]["is_base"] is True and rows["CNY"]["rate"] == 1.0
    assert rows["USD"]["stale"] is False and abs(rows["USD"]["rate"] - 7.0) < 1e-9
    assert rows["USD"]["source"] == "exchangerate_api"

    status, cfg = http_json(server, "/api/config")
    assert status == 200 and cfg["wishlist"]["price_tolerance_cny"] == 1.0
    assert cfg["version"]

    status, res = http_json(
        server,
        "/api/config",
        method="POST",
        body={"proxy": "http://127.0.0.1:7890", "tolerance_cny": 2.5, "install_path": "E:/Steam"},
    )
    assert status == 200
    assert "http.proxy" in res["saved"] and "wishlist.price_tolerance_cny" in res["saved"]
    assert res["config"]["http"]["proxy"] == "http://127.0.0.1:7890"
    assert res["config"]["wishlist"]["price_tolerance_cny"] == 2.5
    assert res["config"]["steam"]["install_path"] == "E:/Steam"

    # 非法值拒绝且不落盘
    status, err = http_json(server, "/api/config", method="POST", body={"proxy": "127.0.0.1:7890"})
    assert status == 400 and "http://" in err["error"]
    status, err = http_json(server, "/api/config", method="POST", body={"tolerance_cny": -1})
    assert status == 400
    status, cfg2 = http_json(server, "/api/config")
    assert cfg2["http"]["proxy"] == "http://127.0.0.1:7890" and cfg2["wishlist"]["price_tolerance_cny"] == 2.5

    # 基准货币可切换，默认 CNY
    assert cfg2["exchange"]["base_currency"] == "CNY" and cfg2["exchange"]["base_symbol"] == "¥"
    today = date.today().isoformat()
    ctx_rates = AppContext.create(server.fixture.config_path)
    ctx_rates.repos.rates.upsert_many("USD", today, {"CNY": 0.14, "EUR": 0.92}, "exchangerate_api")
    ctx_rates.close()
    status, res = http_json(server, "/api/config", method="POST", body={"base_currency": "USD"})
    assert status == 200 and "exchange.base_currency" in res["saved"]
    assert res["config"]["exchange"]["base_currency"] == "USD"
    assert res["config"]["exchange"]["base_symbol"] == "$"
    status, rates = http_json(server, "/api/rates")
    assert rates["base"] == "USD" and rates["base_symbol"] == "$"
    assert rates["supported"] == ["CNY", "HKD", "TWD", "USD", "EUR", "GBP", "JPY", "CAD"]
    assert "ExchangeRate-API" in rates["source_note"]
    assert {r["currency"]: r["is_base"] for r in rates["rows"]}["USD"] is True
    status, err = http_json(server, "/api/config", method="POST", body={"base_currency": "FAKE"})
    assert status == 400
    status, err = http_json(server, "/api/config", method="POST", body={"base_currency": "KRW"})
    assert status == 400


def test_account_add_toggle_delete_via_api(server):
    status, res = http_json(
        server,
        "/api/accounts",
        method="POST",
        body={
            "label": "newbie",
            "steam_id": "76561198000000009",
            "account_name": "newbie_login",
            "country": "",
            "currency": "",
            "guard": True,
        },
    )
    assert status == 201
    assert res["account"]["label"] == "newbie"
    assert any("未配置钱包地区" in w for w in res["warnings"])
    assert any("Steam Guard" in w for w in res["warnings"])

    status, err = http_json(
        server,
        "/api/accounts",
        method="POST",
        body={"label": "newbie", "steam_id": "76561198000000009"},
    )
    assert status == 400 and "已存在" in err["error"]
    status, err = http_json(server, "/api/accounts", method="POST", body={"label": "bad", "steam_id": "123"})
    assert status == 400 and "SteamID64" in err["error"]

    status, data = http_json(server, "/api/accounts")
    newbie = [a for a in data["accounts"] if a["label"] == "newbie"][0]
    assert newbie["enabled"] is True and newbie["guard_enabled"] is True and newbie["has_cookie"] is False

    status, res = http_json(
        server, "/api/accounts/newbie/enabled", method="POST", body={"enabled": False}
    )
    assert status == 200 and res["enabled"] is False
    status, data = http_json(server, "/api/accounts")
    assert [a for a in data["accounts"] if a["label"] == "newbie"][0]["enabled"] is False

    status, res = http_json(server, "/api/accounts/newbie", method="DELETE")
    assert status == 200 and res["ok"] is True
    status, data = http_json(server, "/api/accounts")
    assert [a["label"] for a in data["accounts"]] == ["main", "alt1", "alt2"]
    status, _ = http_json(server, "/api/accounts/newbie", method="DELETE")
    assert status == 404


# ---------------------------------------------------------------------- 商店搜索
def test_store_search_expands_aliases_and_localizes_names(server, monkeypatch):
    calls: List[Dict[str, Any]] = []

    def fake_get_json(self, url, params=None, **kwargs):
        calls.append(dict(params or {}))
        term = (params or {}).get("term", "")
        if "Stardew" in term:
            return {"items": [{"id": 413150, "name": "Stardew Valley"}]}
        return {"items": []}

    monkeypatch.setattr("steam_manager.steam_api.http.HttpJsonClient.get_json", fake_get_json)
    monkeypatch.setattr(
        StoreApi,
        "get_localized_names",
        lambda self, appids, **kwargs: {413150: "星露谷物语"},
    )

    query = urllib.parse.quote("星露谷")
    status, data = http_json(server, f"/api/store/search?q={query}")
    assert status == 200
    assert data["items"] and data["items"][0]["appid"] == 413150
    assert data["items"][0]["name"] == "星露谷物语"
    assert data["items"][0]["images"]["capsule_big"] == "/api/image/413150/capsule_big"
    assert any("Stardew Valley" in str(c.get("term", "")) for c in calls)
    status, empty = http_json(server, "/api/store/search?q=")
    assert status == 200 and empty["items"] == []


# ---------------------------------------------------------------------- 任务：愿望单
def test_job_wishlist_scan_dry_run_plans_actions_without_writing(server, monkeypatch):
    def fake_wishlist(self, steam_id):
        if steam_id == SID_MAIN:
            return [WishlistEntry(appid=620, name="Portal 2", priority=1)]
        return []

    prices = {"CN": ("CNY", 9900), "US": ("USD", 1999), "TR": ("USD", 999)}

    def fake_prices(self, appids, country_code, default_currency=None):
        currency, minor = prices[country_code.upper()]
        return {int(a): PriceInfo(int(a), True, currency, minor) for a in appids}

    monkeypatch.setattr(StoreApi, "get_wishlist", fake_wishlist)
    monkeypatch.setattr(StoreApi, "get_prices_bulk", fake_prices)
    session_calls: List[Tuple[str, int]] = []
    monkeypatch.setattr(StoreSessionApi, "add_to_wishlist", lambda self, appid: session_calls.append(("add", appid)))
    monkeypatch.setattr(
        StoreSessionApi, "remove_from_wishlist", lambda self, appid: session_calls.append(("remove", appid))
    )

    status, job = http_json(server, "/api/jobs/wishlist-scan", method="POST", body={})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["dry_run"] is True
    assert finished["result"]["planned_adds"] == 0 and finished["result"]["planned_removes"] == 1
    assert finished["result"]["executed_ok"] == 0
    text = flat_job_text(finished)
    assert "Portal 2" in text and "计划：- 移除 [main]" in text
    assert "DRY-RUN" in text
    assert session_calls == []  # dry-run 绝不调用 Steam 写接口
    # 扫描结果已写入本地数据库（成员/报价），供汇总页展示
    status, payload = http_json(server, "/api/wishlist")
    assert payload["stats"]["adds"] == 0 and payload["stats"]["removes"] == 1


def test_job_wishlist_apply_executes_add_and_remove(server, monkeypatch):
    def fake_wishlist(self, steam_id):
        return [WishlistEntry(appid=620, name="Portal 2", priority=1)] if steam_id == SID_MAIN else []

    prices = {"CN": ("CNY", 9900), "US": ("USD", 1999), "TR": ("USD", 999)}

    def fake_prices(self, appids, country_code, default_currency=None):
        currency, minor = prices[country_code.upper()]
        return {int(a): PriceInfo(int(a), True, currency, minor) for a in appids}

    calls: List[Tuple[str, int]] = []
    monkeypatch.setattr(StoreApi, "get_wishlist", fake_wishlist)
    monkeypatch.setattr(StoreApi, "get_prices_bulk", fake_prices)
    monkeypatch.setattr(StoreSessionApi, "add_to_wishlist", lambda self, appid: calls.append(("add", appid)))
    monkeypatch.setattr(StoreSessionApi, "remove_from_wishlist", lambda self, appid: calls.append(("remove", appid)))

    status, job = http_json(server, "/api/jobs/wishlist-apply", method="POST", body={})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["executed_ok"] == 1 and finished["result"]["executed_failed"] == 0
    assert sorted(calls) == [("remove", 620)]
    text = flat_job_text(finished)
    assert "成功：[main] 移除" in text
    # DB 成员表已更新：620 已直接拥有，所有账号愿望单均已清理
    status, payload = http_json(server, "/api/wishlist")
    assert payload["games"] == []


def test_job_wishlist_add_fetches_prices_and_adds_to_lowest_account(server, monkeypatch):
    prices = {"CN": ("CNY", 9900), "US": ("USD", 1999), "TR": ("USD", 999)}

    def fake_prices(self, appids, country_code, default_currency=None):
        currency, minor = prices[country_code.upper()]
        return {int(a): PriceInfo(int(a), True, currency, minor) for a in appids}

    calls: List[Tuple[str, int]] = []
    monkeypatch.setattr(StoreApi, "get_localized_names", lambda self, appids, **kw: {int(a): "测试新游戏" for a in appids})
    monkeypatch.setattr(StoreApi, "get_prices_bulk", fake_prices)
    monkeypatch.setattr(StoreSessionApi, "add_to_wishlist", lambda self, appid: calls.append(("add", appid)))
    monkeypatch.setattr(StoreSessionApi, "remove_from_wishlist", lambda self, appid: calls.append(("remove", appid)))

    status, job = http_json(server, "/api/jobs/wishlist-add", method="POST", body={"appid": 9999, "name": "备用名"})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    result = finished["result"]
    assert result["name"] == "测试新游戏" and result["added"] == ["alt2"] and result["failed"] == []
    assert result["targets"] == ["alt2"] and abs(result["min_price_cny"] - 69.93) < 0.01
    assert calls == [("add", 9999)]
    text = flat_job_text(finished)
    assert "yeyu" not in text and "alt2（TR USD）：$9.99 ≈ ¥69.93" in text
    assert "最低价 ¥69.93" in text and "✓ 已添加到 [alt2]" in text
    # 报价与中文本地化名、愿望单成员已入库
    status, payload = http_json(server, "/api/wishlist")
    added = [g for g in payload["games"] if g["appid"] == 9999][0]
    assert added["name"] == "测试新游戏" and added["in_wishlist_accounts"] == ["alt2"]
    # 重复加入：已在低价区账号愿望单 → 成功但不再调用写接口
    status, job2 = http_json(server, "/api/jobs/wishlist-add", method="POST", body={"appid": 9999})
    assert status == 202
    finished2 = wait_job(server, job2["id"])
    assert finished2["status"] == "success"
    assert finished2["result"]["added"] == [] and finished2["result"]["already"] == ["alt2"]
    assert "已" in finished2["result"]["message"]
    assert calls == [("add", 9999)]


def test_job_wishlist_add_fails_clearly_when_all_regions_unavailable(server, monkeypatch):
    monkeypatch.setattr(StoreApi, "get_localized_names", lambda self, appids, **kw: {7777: "锁区游戏"})
    monkeypatch.setattr(
        StoreApi,
        "get_prices_bulk",
        lambda self, appids, country_code, default_currency=None: {
            7777: PriceInfo(7777, False, None, None)
        },
    )
    status, job = http_json(server, "/api/jobs/wishlist-add", method="POST", body={"appid": 7777})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "failed"
    assert "没有任何可用报价" in finished["error"]
    status, err = http_json(server, "/api/jobs/wishlist-add", method="POST", body={"appid": "abc"})
    assert status == 400


def test_job_wishlist_remove_removes_from_all_accounts_holding_game(server, monkeypatch):
    calls: List[Tuple[str, int]] = []
    monkeypatch.setattr(StoreSessionApi, "add_to_wishlist", lambda self, appid: calls.append(("add", appid)))
    monkeypatch.setattr(StoreSessionApi, "remove_from_wishlist", lambda self, appid: calls.append(("remove", appid)))

    status, job = http_json(server, "/api/jobs/wishlist-remove", method="POST", body={"appid": 620})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert sorted(finished["result"]["removed"]) == ["alt1", "main"]
    assert calls == [("remove", 620), ("remove", 620)]
    status, payload = http_json(server, "/api/wishlist")
    assert payload["stats"]["total"] == 0

    status, job2 = http_json(server, "/api/jobs/wishlist-remove", method="POST", body={"appid": 620})
    assert status == 202
    finished2 = wait_job(server, job2["id"])
    assert finished2["status"] == "failed" and "不在任何" in finished2["error"]


def test_owned_game_cleans_wishlist_but_keeps_unowned_dlc(server):
    """已直接拥有的游戏清理愿望单；对应游戏未实际拥有的 DLC 必须保留。"""
    fx = server.fixture
    from steam_manager.cli.context import AppContext

    ctx = AppContext.create(fx.config_path)
    repos = ctx.repos
    repos.library.replace_direct_games(fx.alt1.id, [(440, "Team Fortress 2"), (7002, "Owned DLC")])
    repos.app_meta.upsert(620, app_type="game", dlc_appids=[7001, 7002])
    repos.app_meta.upsert(7001, app_type="dlc", fullgame_appid=620)
    repos.app_meta.upsert(7002, app_type="dlc", fullgame_appid=620)
    for account in (fx.main, fx.alt1):
        repos.wishlist.add_membership(account.id, 7001, "Unowned DLC")
        repos.wishlist.add_membership(account.id, 7002, "Owned DLC")
    ctx.close()

    status, data = http_json(server, "/api/wishlist")
    assert status == 200
    games = {g["appid"]: g for g in data["games"]}
    assert games[620]["is_owned"] is True
    assert {(a["account_label"], a["action"]) for a in games[620]["actions"]} == {
        ("main", "remove"), ("alt1", "remove")
    }
    # 7001 是已拥有基础游戏 620 的 DLC，但无人直接拥有 → 保护，不生成删除动作
    assert games[7001]["is_unowned_dlc"] is True and games[7001]["is_owned"] is False
    assert games[7001]["actions"] == []
    assert any("未实际拥有" in n for n in games[7001]["notes"])
    # 7002 是已直接拥有的 DLC → 正常清理
    assert games[7002]["is_owned"] is True
    assert any(a["action"] == "remove" for a in games[7002]["actions"])


# ---------------------------------------------------------------------- 任务：启动游戏
def _patch_launch_env(monkeypatch, tmp_path: Path) -> List[Tuple[str, int]]:
    calls: List[Tuple[str, int]] = []

    def fake_launch(self, account, appid, game_name=None):
        calls.append((account.label, appid))
        return LaunchResult(appid, game_name or f"App {appid}", account.id, account.label, True, False, False)

    monkeypatch.setattr("steam_manager.gui.jobs.steam_exe_path", lambda cfg: tmp_path / "Steam" / "steam.exe")
    monkeypatch.setattr("steam_manager.gui.jobs.elevation.requires_elevation_for_steam", lambda exe: False)
    monkeypatch.setattr("steam_manager.gui.jobs.game_installed.is_app_installed", lambda *a, **kw: True)
    monkeypatch.setattr(LaunchService, "launch", fake_launch)
    return calls


def test_job_launch_direct_and_family_candidates_and_rejections(server, tmp_path, monkeypatch):
    calls = _patch_launch_env(monkeypatch, tmp_path)

    # 1) 直接拥有账号：main 启动 620
    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620, "account": "main"})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["switched"] is True and finished["result"]["account"] == "main"
    assert calls == [("main", 620)]
    assert "传送门 2" in flat_job_text(finished)

    # 2) alt1 只是家庭库可见，但有人直接拥有 → 按归属优先级拒绝
    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620, "account": "alt1"})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "failed" and "只是家庭库可见账号" in finished["error"]
    assert calls == [("main", 620)]

    # 3) 仅家庭共享的游戏 999：允许家庭库可见账号 alt1 启动，并给出共享提示
    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 999, "account": "alt1"})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert calls[-1] == ("alt1", 999)
    assert "家庭库共享" in flat_job_text(finished) and "其他家庭成员" in flat_job_text(finished)

    # 4) 账号不在候选 / 缺参数
    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620, "account": "alt2"})
    finished = wait_job(server, job["id"])
    assert finished["status"] == "failed" and "不在可启动候选内" in finished["error"]
    status, err = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620})
    assert status == 400


def test_job_launch_uses_elevation_when_steam_requires_admin(server, tmp_path, monkeypatch):
    relaunches: List[List[str]] = []
    monkeypatch.setattr("steam_manager.gui.jobs.steam_exe_path", lambda cfg: tmp_path / "Steam" / "steam.exe")
    monkeypatch.setattr("steam_manager.gui.jobs.elevation.requires_elevation_for_steam", lambda exe: True)

    from steam_manager.switcher.elevation import ElevationResult

    def fake_relaunch(args):
        relaunches.append(list(args))
        return ElevationResult(True, 0)

    monkeypatch.setattr("steam_manager.gui.jobs.elevation.relaunch_elevated", fake_relaunch)
    monkeypatch.setattr(
        LaunchService,
        "launch",
        lambda self, account, appid, game_name=None: (_ for _ in ()).throw(AssertionError("不应在非管理员进程中直接启动")),
    )

    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620, "account": "main"})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["elevated"] is True
    assert len(relaunches) == 1
    args = relaunches[0]
    assert args[0] == "--config" and args[2:4] == ["launch", "620"]
    assert "--account" in args and "main" in args and "--yes" in args
    assert "管理员权限" in flat_job_text(finished)


def test_job_launch_waits_for_download_confirmation(server, tmp_path, monkeypatch):
    calls = _patch_launch_env(monkeypatch, tmp_path)
    monkeypatch.setattr("steam_manager.gui.jobs.game_installed.is_app_installed", lambda *a, **kw: False)
    downloads: List[int] = []
    monkeypatch.setattr(
        "steam_manager.gui.jobs.game_installed.install_game",
        lambda appid, cfg, **kw: downloads.append(appid),
    )

    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620, "account": "main"})
    assert status == 202
    deadline = time.time() + 10
    snap = None
    while time.time() < deadline:
        snap = server.jobs.get(job["id"])
        if snap and snap["needs_confirm"]:
            break
        time.sleep(0.05)
    assert snap is not None and snap["needs_confirm"] is True
    assert "尚未下载" in snap["confirm_message"] and "main" in snap["confirm_message"]
    assert calls == [("main", 620)]

    status, confirmed = http_json(server, f"/api/jobs/{job['id']}/confirm", method="POST", body={"confirm": True})
    assert status == 200
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["needs_download"] is True and finished["result"]["download_started"] is True
    assert downloads == [620]
    assert "steam://install/620" in flat_job_text(finished)


def test_job_launch_download_declined_keeps_account_logged_in(server, tmp_path, monkeypatch):
    _patch_launch_env(monkeypatch, tmp_path)
    monkeypatch.setattr("steam_manager.gui.jobs.game_installed.is_app_installed", lambda *a, **kw: False)
    downloads: List[int] = []
    monkeypatch.setattr(
        "steam_manager.gui.jobs.game_installed.install_game",
        lambda appid, cfg, **kw: downloads.append(appid),
    )

    status, job = http_json(server, "/api/jobs/launch", method="POST", body={"appid": 620, "account": "main"})
    assert status == 202
    deadline = time.time() + 10
    while time.time() < deadline:
        if server.jobs.get(job["id"])["needs_confirm"]:
            break
        time.sleep(0.05)
    status, _ = http_json(server, f"/api/jobs/{job['id']}/confirm", method="POST", body={"confirm": False})
    assert status == 200
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success"
    assert finished["result"]["download_started"] is False
    assert downloads == []
    assert "已切换到账号" in finished["result"]["message"]


# ---------------------------------------------------------------------- 任务：汇率 / 并发 / 登录状态
def test_job_rates_refresh_and_reprice(server, monkeypatch):
    today = date.today().isoformat()

    def fake_refresh(self, currencies=(), *, force=False):
        assert force is True
        return {
            "CNY": RateQuote("CNY", 1.0, "identity", today, False),
            "USD": RateQuote("USD", 7.2, "exchangerate_api", today, False),
        }

    monkeypatch.setattr(ExchangeRateService, "refresh_daily", fake_refresh)
    monkeypatch.setattr(WishlistService, "reprice_quotes", lambda self: 3)

    status, job = http_json(server, "/api/jobs/rates-refresh", method="POST", body={})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["repriced"] == 3
    text = flat_job_text(finished)
    assert "USD: 1 USD = 7.200000 CNY" in text and "重算历史报价：更新 3 条" in text


def test_job_manager_queues_tasks_tracks_progress_and_supports_cancel(tmp_path):
    fx = Fixture(tmp_path)
    manager = JobManager(fx.config_path)
    gate = threading.Event()
    second_started = threading.Event()

    def slow(ctx, job):
        job.set_progress(35, "处理中")
        job.log("开始慢任务")
        job.wait_or_cancel(10)
        return {"message": "慢任务完成"}

    def quick(ctx, job):
        second_started.set()
        job.log("第二个任务执行")
        return {"message": "第二个任务完成"}

    first = manager.submit("slow", "慢任务", slow)
    second = manager.submit("quick", "第二个任务", quick)
    third = manager.submit("quick", "第三个任务", quick)
    assert first["status"] == "running"
    assert second["status"] == "queued" and second["queue_position"] == 1
    assert third["status"] == "queued" and third["queue_position"] == 2
    assert manager.summary()["queued"] == 2

    # 取消排队中的第三个任务，立即生效
    cancelled = manager.cancel(third["id"])
    assert cancelled["status"] == "cancelled"
    assert manager.summary()["queued"] == 1

    try:
        # 等待慢任务真正进入 runner 后再请求终止
        deadline = time.time() + 5
        while time.time() < deadline and "开始慢任务" not in [
            line["text"] for line in manager.get(first["id"])["lines"]
        ]:
            time.sleep(0.02)
        # 运行中的任务可请求终止（协作式）
        running = manager.cancel(first["id"])
        assert running["cancel_requested"] is True
        deadline = time.time() + 10
        snap = None
        while time.time() < deadline:
            snap = manager.get(first["id"])
            if snap and snap["status"] != "running" and snap["status"] != "cancelling":
                break
            time.sleep(0.05)
        assert snap is not None and snap["status"] == "cancelled"
        # 第一个任务结束后，队列中的第二个自动启动
        assert second_started.wait(5)
    finally:
        gate.set()
    finished = manager.get(first["id"])
    assert finished["status"] == "cancelled"
    deadline = time.time() + 10
    while time.time() < deadline:
        snap2 = manager.get(second["id"])
        if snap2 and snap2["status"] != "running" and snap2["status"] != "queued":
            break
        time.sleep(0.05)
    assert snap2["status"] == "success" and snap2["result"] == {"message": "第二个任务完成"}
    texts = [line["text"] for line in manager.get(first["id"])["lines"]]
    assert "开始慢任务" in texts


def test_parallel_job_is_queued_and_cancellable_via_http(server, monkeypatch):
    gate = threading.Event()

    def slow_rates(ctx, job):
        job.log("等待中")
        gate.wait(10)
        return {"message": "ok"}

    monkeypatch.setattr("steam_manager.gui.server.job_rates_refresh", slow_rates)
    status, first = http_json(server, "/api/jobs/rates-refresh", method="POST", body={})
    assert status == 202
    status, second = http_json(server, "/api/jobs/rates-refresh", method="POST", body={})
    assert status == 202 and second["status"] == "queued"
    status, cancelled = http_json(server, f"/api/jobs/{second['id']}/cancel", method="POST", body={})
    assert status == 200 and cancelled["status"] == "cancelled"
    gate.set()
    finished = wait_job(server, first["id"])
    assert finished["status"] == "success"
    status, listing = http_json(server, "/api/jobs")
    assert status == 200 and listing["summary"]["success"] == 1
    assert listing["summary"]["cancelled"] == 1 and listing["summary"]["total"] == 2


def test_login_status_and_validation(server):
    status, st = http_json(server, "/api/login/status")
    assert status == 200 and st["active"] is False and st["done"] is True and st["items"] == []
    assert st["result"] is None
    status, _ = http_json(server, "/api/login/qr.svg")
    assert status == 404
    status, st = http_json(server, "/api/login/stop", method="POST", body={})
    assert status == 200 and st["active"] is False


def test_qr_login_only_scans_and_auto_identifies_account(server, monkeypatch):
    """扫码登录无需选择账号：扫码后自动识别账号名、绑定并保存 Cookie，并同步显示在任务队列。"""

    import steam_manager.gui.server as gui_server_mod
    from steam_manager.auth.account_binder import BoundProfile
    from steam_manager.auth.web_login import AuthTokens, QrChallenge
    from steam_manager.gui.server import _quiet_context

    tokens = AuthTokens(access_token="jwt-a.b.c", refresh_token="jwt-r.b.c", account_name="alt1_login")

    class FakeWebLogin:
        def __init__(self, client):
            self.http = client
            self.last_steam_id = SID_ALT1

        def begin_qr(self):
            return QrChallenge(client_id="cid-1", request_id="rid-1", challenge_url="https://s.team/q/1", interval=1)

        def poll(self, challenge):
            return tokens

        def finalize_web_session(self, tokens_arg, include_community=False):
            assert include_community is True
            return {"sessionid": "sid-qr", "steamLoginSecure": f"{SID_ALT1}||qr"}

        def collect_domain_cookies(self, host):
            return {"sessionid": "csid-qr"} if host == "steamcommunity.com" else {}

    class FakeBinder:
        def __init__(self, ctx, login=None):
            self.ctx = ctx
            self.login = login

        def bind(self, account_id, **kw):
            assert kw["steam_id64"] == SID_ALT1 and kw["cookies"]["sessionid"] == "sid-qr"
            assert kw["community_cookies"] == {"sessionid": "csid-qr"}
            self.ctx.secrets.update(account_id, cookies=kw["cookies"])
            account = self.ctx.repos.accounts.get_by_id(account_id)
            return BoundProfile(
                account_id=account.id, label=account.label, steam_id64=SID_ALT1,
                account_name="alt1_login", wallet_country="us", wallet_currency="USD",
                has_web_api_key=True, has_cookie=True,
            )

    monkeypatch.setattr(gui_server_mod, "SteamWebLogin", FakeWebLogin)
    monkeypatch.setattr(gui_server_mod, "AccountBinder", FakeBinder)

    status, st = http_json(server, "/api/login/start", method="POST", body={})
    assert status == 200 and st["active"] is True and st["job_id"], st
    deadline = time.time() + 8
    cur = st
    while time.time() < deadline:
        _, cur = http_json(server, "/api/login/status")
        if not cur["active"]:
            break
        time.sleep(0.05)
    assert cur["active"] is False and cur["error"] is None, cur
    # 自动识别到已有账号 alt1（按 SteamID64 匹配，无需手动选择或填写别名）
    assert cur["saved"] == ["alt1"] and cur["result"]["label"] == "alt1"
    assert cur["result"]["account_name"] == "alt1_login" and cur["result"]["has_cookie"] is True
    assert cur["items"][0]["label"] == "alt1" and cur["items"][0]["steam_id64"] == SID_ALT1

    with _quiet_context(server.config_path) as ctx:
        acc = ctx.repos.accounts.get_by_label("alt1")
        assert ctx.secrets.get(acc.id).cookies["sessionid"] == "sid-qr"

    # 任务队列中显示扫码登录任务（含进度与“请牢记密码”提示）
    status, jobs = http_json(server, "/api/jobs")
    assert status == 200
    login_jobs = [j for j in jobs["jobs"] if j["kind"] == "qr-login"]
    assert login_jobs and login_jobs[0]["id"] == st["job_id"]
    job = login_jobs[0]
    assert job["status"] == "success" and job["progress"] == 100
    assert "请牢记该账号的登录名与密码" in job["result"]["message"]
    assert any("二维码" in line["text"] for line in job["lines"])


def test_qr_login_succeeds_when_community_unreachable(server, monkeypatch):
    """加速器网络（steamcommunity.com 超时）下，扫码登录仍应识别账号并保存商店 Cookie。"""
    import httpx

    import steam_manager.gui.server as gui_server_mod
    from steam_manager.gui.server import _quiet_context

    new_sid = "76561198000000077"
    calls = {"community": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        if "BeginAuthSessionViaQR" in url.path:
            return httpx.Response(200, json={"response": {
                "client_id": "cid", "request_id": "rid",
                "challenge_url": "https://s.team/q/77", "interval": 1,
            }})
        if "PollAuthSessionStatus" in url.path:
            return httpx.Response(200, json={"response": {
                "access_token": "a.b.c", "refresh_token": "r.b.c", "account_name": "qr_new_user",
            }})
        if url.path == "/jwt/finalizelogin":
            return httpx.Response(200, json={"steamID": new_sid, "transfer_info": [
                {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "n1", "auth": "a1"}},
                {"url": "https://steamcommunity.com/login/settoken", "params": {"nonce": "n2", "auth": "a2"}},
            ]})
        if url.host == "store.steampowered.com" and url.path == "/login/settoken":
            return httpx.Response(302, headers=[
                ("location", "https://store.steampowered.com/"),
                ("set-cookie", f"steamLoginSecure={new_sid}%7C%7Ctok; Domain=.store.steampowered.com; Path=/"),
            ])
        if url.host == "steamcommunity.com":
            calls["community"] += 1
            raise httpx.ConnectTimeout("community blocked", request=request)
        if url.host == "store.steampowered.com" and url.path.startswith("/api/getfundwalletinfo"):
            return httpx.Response(200, json={
                "success": 1, "currency": "CNY", "country_code": "CN",
                "user_wallet": {"amount": "0", "currency": "CNY"},
            })
        raise AssertionError(f"unexpected request: {url}")

    monkeypatch.setattr(
        gui_server_mod,
        "build_login_http_client",
        lambda proxy=None, timeout=20.0: httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ),
    )
    monkeypatch.setattr("steam_manager.auth.web_login.time.sleep", lambda _s: None)

    status, st = http_json(server, "/api/login/start", method="POST", body={})
    assert status == 200 and st["active"] is True
    deadline = time.time() + 10
    cur = st
    while time.time() < deadline:
        _, cur = http_json(server, "/api/login/status")
        if not cur["active"]:
            break
        time.sleep(0.05)
    assert cur["error"] is None and cur["saved"] == ["qr_new_user"], cur
    assert cur["result"]["steam_id64"] == new_sid and cur["result"]["has_cookie"] is True
    assert cur["result"]["wallet_country"] == "CN" and cur["result"]["wallet_currency"] == "CNY"
    # 社区域重试 3 次后放弃，但不影响商店登录
    assert calls["community"] == 3
    with _quiet_context(server.config_path) as ctx:
        acc = ctx.repos.accounts.get_by_label("qr_new_user")
        assert acc is not None and acc.steam_id64 == new_sid
        assert ctx.secrets.get(acc.id).cookies["steamLoginSecure"].startswith(new_sid)


def test_qr_login_job_can_be_cancelled_from_queue(server, monkeypatch):
    """任务队列中终止扫码登录任务会停止登录流程，并标记为已终止。"""
    import threading

    import steam_manager.gui.server as gui_server_mod
    from steam_manager.auth.web_login import QrChallenge

    gate = threading.Event()

    class SlowLogin:
        def __init__(self, client):
            self.last_steam_id = SID_ALT1

        def begin_qr(self):
            return QrChallenge(client_id="cid-2", request_id="rid-2", challenge_url="https://s.team/q/2", interval=1)

        def poll(self, challenge):
            gate.wait(2.0)
            return None

        def finalize_web_session(self, tokens, include_community=False):  # pragma: no cover - 不应到达
            raise AssertionError("取消后不应继续绑定")

    monkeypatch.setattr(gui_server_mod, "SteamWebLogin", SlowLogin)
    status, st = http_json(server, "/api/login/start", method="POST", body={})
    assert status == 200 and st["job_id"]
    deadline = time.time() + 5
    while time.time() < deadline:
        _, cur = http_json(server, "/api/login/status")
        if cur["active"] and cur["generation"] >= 1:
            break
        time.sleep(0.05)
    assert cur["active"] is True
    status, cancelled = http_json(server, f"/api/jobs/{st['job_id']}/cancel", method="POST", body={})
    assert status == 200
    gate.set()
    deadline = time.time() + 8
    while time.time() < deadline:
        _, cur = http_json(server, "/api/login/status")
        if not cur["active"]:
            break
        time.sleep(0.05)
    assert cur["active"] is False and cur["saved"] == []
    status, job = http_json(server, f"/api/jobs/{st['job_id']}")
    assert status == 200 and job["status"] == "cancelled"
    assert cur["error"] is None or "取消" in job["lines"][-1]["text"] or job["status"] == "cancelled"


# ---------------------------------------------------------------------- 图片动态解析
def _image_config(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    return data / "config.yaml"


def test_build_asset_url_and_asset_url_map():
    fmt = "steam/apps/5660540/${FILENAME}?t=1797610662"
    assert (
        build_asset_url(fmt, "ab/hash/header_schinese.jpg")
        == "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/5660540/ab/hash/header_schinese.jpg?t=1797610662"
    )
    assert build_asset_url("", "https://example.com/a.jpg") == "https://example.com/a.jpg"
    assert build_asset_url("", "relative.jpg") == ""
    assets = {
        "asset_url_format": "steam/apps/3978320/${FILENAME}?t=1",
        "header": "h/header.jpg",
        "main_capsule": "c/main.jpg",
        "small_capsule": "s/small.jpg",
        "library_capsule": "l/lib.jpg",
        "library_capsule_2x": "l2/lib.jpg",
        "library_hero": "hero/h.jpg",
    }
    urls = asset_url_map(assets)
    assert urls["header"][0].endswith("/h/header.jpg?t=1")
    assert urls["capsule"][0].endswith("/s/small.jpg?t=1")
    assert urls["capsule_big"][0].endswith("/c/main.jpg?t=1")
    assert urls["library"][0].endswith("/l2/lib.jpg?t=1") and urls["library"][1].endswith("/l/lib.jpg?t=1")
    assert urls["library_hero"][0].endswith("/hero/h.jpg?t=1")
    assert urls["logo"] == []


def test_legacy_urls_and_sniff_content_type():
    assert gui_images.legacy_urls(5660540, "header") == [
        "https://cdn.cloudflare.steamstatic.com/steam/apps/5660540/header.jpg"
    ]
    assert sniff_content_type(b"\x89PNG\r\n\x1a\nrest", "image/jpeg") == "image/png"
    assert sniff_content_type(b"\xff\xd8\xff\xe0rest", "image/png") == "image/jpeg"
    assert sniff_content_type(b"RIFFxxxxWEBPxxxx", "image/jpeg") == "image/webp"
    assert sniff_content_type(b"GIF89a....", "image/jpeg") == "image/gif"


def test_image_cache_uses_legacy_cdn_first_and_disk_cache(tmp_path, monkeypatch):
    config_path = _image_config(tmp_path)
    cache = ImageCache(config_path)
    downloads: List[str] = []
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 200

    def fake_download(url, proxy):
        downloads.append(url)
        if url.endswith("/steam/apps/5660540/header.jpg"):
            return jpeg, "image/jpeg"
        return None

    monkeypatch.setattr(cache, "_download", fake_download)
    data, ctype = cache.fetch(5660540, "header")
    assert data == jpeg and ctype == "image/jpeg"
    assert downloads == ["https://cdn.cloudflare.steamstatic.com/steam/apps/5660540/header.jpg"]
    cache.close()

    # 新实例直接命中磁盘缓存，不再发起任何下载
    cache2 = ImageCache(config_path)
    monkeypatch.setattr(
        cache2, "_download", lambda url, proxy: (_ for _ in ()).throw(AssertionError("不应再次下载"))
    )
    data2, ctype2 = cache2.fetch(5660540, "header")
    assert data2 == jpeg and ctype2 == "image/jpeg"
    cache2.close()


def test_image_cache_uses_dynamic_store_assets_for_new_games(tmp_path, monkeypatch):
    config_path = _image_config(tmp_path)
    cache = ImageCache(config_path)
    png = b"\x89PNG\r\n\x1a\n" + b"1" * 400
    downloads: List[str] = []
    asset_url = (
        "https://shared.akamai.steamstatic.com/store_item_assets/"
        "steam/apps/5660540/abc/header_schinese.jpg?t=9"
    )

    def fake_download(url, proxy):
        downloads.append(url)
        return (png, "application/octet-stream") if url == asset_url else None

    monkeypatch.setattr(cache, "_download", fake_download)
    monkeypatch.setattr(
        cache,
        "_fetch_assets_remote",
        lambda appid, proxy: {
            "asset_url_format": "steam/apps/5660540/${FILENAME}?t=9",
            "header": "abc/header_schinese.jpg",
        },
    )
    data, ctype = cache.fetch(5660540, "header")
    assert data == png and ctype == "image/png"
    assert downloads[0] == "https://cdn.cloudflare.steamstatic.com/steam/apps/5660540/header.jpg"
    assert downloads[-1] == asset_url
    cached = json.loads(
        (config_path.parent / "cache" / "assets" / "5660540.json").read_text(encoding="utf-8")
    )
    assert cached["urls"]["header"] == [asset_url]
    cache.close()


def test_image_cache_appdetails_fallback_and_remembers_missing(tmp_path, monkeypatch):
    config_path = _image_config(tmp_path)
    cache = ImageCache(config_path)
    jpeg = b"\xff\xd8\xff\xe0" + b"2" * 300
    called: List[str] = []

    def fake_download(url, proxy):
        called.append(url)
        return (jpeg, "image/jpeg") if url == "https://cdn.example/appdetails-header.jpg" else None

    monkeypatch.setattr(cache, "_download", fake_download)
    monkeypatch.setattr(cache, "_fetch_assets_remote", lambda appid, proxy: None)
    monkeypatch.setattr(
        cache,
        "_fetch_appdetails_images",
        lambda appid, proxy: {"header": ["https://cdn.example/appdetails-header.jpg"]},
    )
    data, ctype = cache.fetch(391540, "header")
    assert data == jpeg and ctype == "image/jpeg"
    assert called[-1] == "https://cdn.example/appdetails-header.jpg"

    # 完全找不到图片：抛 ImageNotFound，并记住缺失（第二次不再重试下载）
    called.clear()
    monkeypatch.setattr(cache, "_fetch_appdetails_images", lambda appid, proxy: {})
    with pytest.raises(ImageNotFound):
        cache.fetch(999999, "library")
    attempts = len(called)
    with pytest.raises(ImageNotFound):
        cache.fetch(999999, "library")
    assert len(called) == attempts
    with pytest.raises(ImageNotFound):
        cache.fetch(5660540, "not-a-kind")
    cache.close()


def test_image_cache_rejects_non_image_responses(tmp_path):
    config_path = _image_config(tmp_path)
    cache = ImageCache(config_path)

    class FakeResp:
        status_code = 200
        content = b"<!DOCTYPE html>not an image"
        headers = {"content-type": "text/html"}

    class FakeClient:
        def get(self, url):
            return FakeResp()

    cache._client = FakeClient()  # type: ignore[assignment]
    with pytest.raises(ImageNotFound):
        cache.fetch(777777, "header")
    cache._client = None


def test_real_game_image_endpoint_for_new_and_old_games(server, tmp_path, monkeypatch):
    """通过 HTTP 图片接口 + 模拟 CDN 验证新游戏（assets 带哈希）与老游戏（旧 CDN）两条路径。"""
    jpeg = b"\xff\xd8\xff\xe0" + b"x" * 500
    asset_url = (
        "https://shared.akamai.steamstatic.com/store_item_assets/"
        "steam/apps/3978320/c73/main_capsule.jpg?t=1"
    )
    requested: List[str] = []

    def fake_download(url, proxy):
        requested.append(url)
        if url == asset_url:
            return jpeg, "image/jpeg"
        return None

    monkeypatch.setattr(server.images, "_download", fake_download)
    monkeypatch.setattr(
        server.images,
        "_fetch_assets_remote",
        lambda appid, proxy: {
            "asset_url_format": "steam/apps/3978320/${FILENAME}?t=1",
            "main_capsule": "c73/main_capsule.jpg",
        },
    )
    status, raw = http_json(server, "/api/image/3978320/capsule_big")
    assert status == 200 and raw == jpeg
    assert requested[0].endswith("/steam/apps/3978320/capsule_616x353.jpg")
    assert requested[-1] == asset_url


def test_image_cache_falls_back_to_us_context_for_country_restricted_game(tmp_path, monkeypatch):
    """地区受限/成人游戏在 CN 下无 assets，需回退 US/english 并带年龄 Cookie 取图。"""
    config_path = _image_config(tmp_path)
    cache = ImageCache(config_path)
    jpeg = b"\xff\xd8\xff\xe0" + b"a" * 300
    asset_url = (
        "https://shared.akamai.steamstatic.com/store_item_assets/"
        "steam/apps/4327690/3e47115faec61efa2b1de99becc5c0f5b8190708/header.jpg?t=1797391287"
    )
    calls: List[Dict[str, Any]] = []

    class FakeResp:
        def __init__(self, data: Dict[str, Any]):
            self._data = data
            self.status_code = 200

        def json(self):
            return self._data

    class FakeClient:
        def get(self, url, params=None, headers=None):
            calls.append({"url": url, "params": params, "headers": headers or {}})
            payload = json.loads((params or {}).get("input_json", "{}"))
            cc = payload.get("context", {}).get("country_code")
            if cc == "CN":
                return FakeResp(
                    {
                        "response": {
                            "store_items": [
                                {
                                    "appid": 4327690,
                                    "success": 15,
                                    "visible": False,
                                    "unvailable_for_country_restriction": True,
                                }
                            ]
                        }
                    }
                )
            return FakeResp(
                {
                    "response": {
                        "store_items": [
                            {
                                "appid": 4327690,
                                "success": 1,
                                "assets": {
                                    "asset_url_format": "steam/apps/4327690/${FILENAME}?t=1797391287",
                                    "header": "3e47115faec61efa2b1de99becc5c0f5b8190708/header.jpg",
                                },
                            }
                        ]
                    }
                }
            )

    monkeypatch.setattr(cache, "_client_for", lambda proxy: FakeClient())
    monkeypatch.setattr(
        cache,
        "_download",
        lambda url, proxy: (jpeg, "image/jpeg") if url == asset_url else None,
    )
    data, ctype = cache.fetch(4327690, "header")
    assert data == jpeg and ctype == "image/jpeg"
    assert [c["params"]["input_json"].find('"CN"') >= 0 for c in calls] == [True, False]
    assert "birthtime=" in gui_images.MATURE_COOKIES
    cache.close()


# ---------------------------------------------------------------------- 商店代理（网关）


def test_store_url_whitelist_and_relay_tokens():
    assert sanitize_store_url("") == "https://store.steampowered.com/?l=schinese"
    assert sanitize_store_url("/app/5660540/") == "https://store.steampowered.com/app/5660540/"
    assert (
        sanitize_store_url("http://store.steampowered.com/app/620/?l=schinese")
        == "https://store.steampowered.com/app/620/?l=schinese"
    )
    for bad in (
        "https://evil.example.com/app/620/",
        "https://store.steampowered.com.evil.com/app/620/",
        "ftp://store.steampowered.com/app/620/",
    ):
        with pytest.raises(StoreProxyError):
            sanitize_store_url(bad)

    relay_url = "https://store.steampowered.com/dynamicstore/saledata/?cc=HK&l=schinese"
    assert decode_relay_target(encode_relay_target(relay_url)) == relay_url
    api_url = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json=x"
    assert decode_relay_target(encode_relay_target(api_url)) == api_url
    with pytest.raises(StoreProxyError):
        sanitize_relay_url("https://evil.example.com/x")
    for bad_token in (
        "!!!not-base64!!!",
        base64.urlsafe_b64encode(b"https://evil.example.com/").decode().rstrip("="),
    ):
        with pytest.raises(StoreProxyError):
            decode_relay_target(bad_token)


def test_rewrite_store_html_injects_base_patch_script_and_absolute_embed():
    html = (
        '<html><head><meta http-equiv="Content-Security-Policy" content="frame-ancestors none">'
        "<title>Steam</title></head><body><a href=\"/app/1/\">x</a></body></html>"
    )
    out = rewrite_store_html(html, client_origin="http://127.0.0.1:8793")
    assert "Content-Security-Policy" not in out
    assert '<base href="https://store.steampowered.com/">' in out
    # 中转 + 路由地址改写补丁（全部指向本地网关，避免页面跳到真实 Steam 域名）
    assert "api/store/relay/" in out and "navigation.navigate" in out
    assert "location.origin+a.pathname+a.search+a.hash" in out
    assert "location.origin+'/api/store/relay/'" in out
    assert 'src="http://127.0.0.1:8793/static/store-embed.js"' in out
    assert out.index("<base") < out.index("store-embed.js") < out.index("</body>")

    out2 = rewrite_store_html('<html><head><base href="https://x/"></head><body></body></html>')
    assert out2.count("<base ") == 1 and "/static/store-embed.js" in out2 and "127.0.0.1" not in out2

    out3 = rewrite_store_html("<div>hi</div>")
    assert "<base" in out3 and "/static/store-embed.js" in out3 and "api/store/relay/" in out3


def test_sanitize_set_cookie_strips_domain_secure_samesite():
    raw = "steamCountry=HK%7Cabc; Domain=store.steampowered.com; Path=/; Secure; HttpOnly; SameSite=None"
    out = sanitize_set_cookie(raw)
    assert out == "steamCountry=HK%7Cabc; Path=/; HttpOnly"
    raw2 = "birthtime=123; expires=Wed, 01 Jan 2027 00:00:00 GMT; Max-Age=999; path=/"
    assert sanitize_set_cookie(raw2) == raw2


def test_store_gateway_serves_pages_by_real_path_and_forwards_cookies(server, monkeypatch):
    captured: List[Dict[str, Any]] = []

    def fake_fetch(url, cookies=None, client_origin="", *, method="GET", content=None, content_type=None):
        captured.append(
            {
                "url": url,
                "cookies": cookies,
                "origin": client_origin,
                "method": method,
                "content": content,
                "ct": content_type,
            }
        )
        return (
            200,
            b"<!DOCTYPE html><html><head></head><body>store ok</body></html>",
            ["steamCountry=HK; Path=/; HttpOnly"],
            url,
        )

    monkeypatch.setattr(server.store_proxy, "fetch", fake_fetch)
    gw = server.store_gateway
    assert gw.origin.startswith("http://127.0.0.1:")
    status, info = http_json(server, "/api/store/gateway")
    assert status == 200 and info["origin"] == gw.origin and info["port"] == gw.server_address[1]

    # 真实路径原样代理（/app/<id>/ 是 Steam 前端路由挂载评论、媒体轮播的关键）
    request = urllib.request.Request(
        gw.origin + "/app/3978320/?l=schinese",
        headers={"Cookie": "steamCountry=HK; foo=bar"},
    )
    with urllib.request.urlopen(request, timeout=10) as resp:
        body = resp.read()
        assert resp.status == 200 and b"store ok" in body
        assert resp.headers.get("Content-Type", "").startswith("text/html")
        assert resp.headers.get("Set-Cookie") == "steamCountry=HK; Path=/; HttpOnly"
        assert resp.headers.get("X-Frame-Options") is None
        assert resp.headers.get("Content-Security-Policy") is None
    assert captured[0]["url"] == "https://store.steampowered.com/app/3978320/?l=schinese"
    assert captured[0]["cookies"] == "steamCountry=HK; foo=bar"
    assert captured[0]["origin"] == server.origin
    assert captured[0]["method"] == "GET"

    # 表单 POST（如年龄验证）：转发为对 Steam 的 POST，并返回改写后的页面
    payload = b"ageDay=1&ageMonth=1&ageYear=1990"
    post = urllib.request.Request(
        gw.origin + "/agecheck/agecheckpost/?l=schinese",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": "wants_mature_content=1"},
    )
    with urllib.request.urlopen(post, timeout=10) as resp:
        assert resp.status == 200 and b"store ok" in resp.read()
    assert captured[1]["method"] == "POST" and captured[1]["content"] == payload
    assert captured[1]["ct"].startswith("application/x-www-form-urlencoded")
    assert captured[1]["cookies"] == "wants_mature_content=1"
    assert captured[1]["url"] == "https://store.steampowered.com/agecheck/agecheckpost/?l=schinese"

    # 网关本地提供嵌入脚本（通知外层地址 / 改写链接 / 表单）
    with urllib.request.urlopen(gw.origin + "/static/store-embed.js", timeout=10) as resp:
        script = resp.read()
        assert resp.status == 200 and b"postMessage" in script and b"steam-store" in script
        assert "javascript" in resp.headers.get("Content-Type", "")

    # 旧 token 代理路由已移除
    status, _ = http_json(server, "/api/store/p/xxx")
    assert status == 404
    status, _ = http_json(server, "/api/store/proxy?url=x")
    assert status == 404


def test_store_gateway_error_page_on_proxy_failure(server, monkeypatch):
    def boom(*args, **kwargs):
        raise StoreProxyError("访问 Steam 商店失败（请检查网络/代理设置）")

    monkeypatch.setattr(server.store_proxy, "fetch", boom)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(server.store_gateway.origin + "/app/620/", timeout=10)
    body = excinfo.value.read().decode("utf-8")
    assert excinfo.value.code == 502 and "无法打开 Steam 商店页面" in body
    assert "访问 Steam 商店失败" in body


def test_store_gateway_relay_forwards_get_post_and_eresult_headers(server, monkeypatch):
    captured: List[Dict[str, Any]] = []

    def fake_relay(url, *, method="GET", content=None, content_type=None, cookies=None, extra_headers=None):
        captured.append(
            {
                "url": url,
                "method": method,
                "content": content,
                "ct": content_type,
                "cookies": cookies,
                "extra_headers": extra_headers,
            }
        )
        payload = json.dumps({"ok": True, "n": len(content or b"")}).encode()
        return (
            200,
            payload,
            "application/json; charset=utf-8",
            ["sid=1; Path=/"],
            {"x-eresult": "1", "x-error_message": "eresult 1"},
        )

    monkeypatch.setattr(server.store_proxy, "relay", fake_relay)
    gw = server.store_gateway
    url = "https://store.steampowered.com/dynamicstore/saledata/?cc=HK"
    token = encode_relay_target(url)

    request = urllib.request.Request(
        gw.origin + STORE_RELAY_PREFIX + token,
        headers={"Cookie": "steamCountry=HK", "X-Requested-With": "XMLHttpRequest"},
    )
    with urllib.request.urlopen(request, timeout=10) as resp:
        assert json.loads(resp.read()) == {"ok": True, "n": 0}
        assert resp.headers.get("Set-Cookie") == "sid=1; Path=/"
        assert resp.headers.get("x-eresult") == "1"
        assert resp.headers.get("x-error_message") == "eresult 1"
    assert captured[0]["method"] == "GET" and captured[0]["url"] == url
    assert captured[0]["cookies"] == "steamCountry=HK"
    assert captured[0]["extra_headers"] == {"X-Requested-With": "XMLHttpRequest"}

    payload = b"country=CN&x=1"
    post = urllib.request.Request(
        gw.origin + STORE_RELAY_PREFIX + token,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(post, timeout=10) as resp:
        assert json.loads(resp.read())["n"] == len(payload)
        assert resp.headers.get("x-eresult") == "1"
    assert captured[1]["method"] == "POST" and captured[1]["content"] == payload
    assert captured[1]["ct"].startswith("application/x-www-form-urlencoded")

    bad = base64.urlsafe_b64encode(b"https://evil.example.com/x").decode().rstrip("=")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(gw.origin + STORE_RELAY_PREFIX + bad, timeout=10)
    assert excinfo.value.code == 400 and "仅支持" in json.loads(excinfo.value.read())["error"]


def test_store_proxy_relay_returns_forward_headers(tmp_path):
    """StoreProxy.relay 必须把 x-eresult / x-error_message 回传给页面脚本（否则成就等接口报 eResult 2）。"""
    proxy = StoreProxy(tmp_path / "config.yaml")

    class FakeCookies:
        def clear(self) -> None:
            pass

    class FakeResp:
        status_code = 200
        content = b"\x08\x01"
        headers = httpx.Headers(
            {
                "content-type": "application/octet-stream",
                "x-eresult": "1",
                "x-error_message": "eresult 1",
                "set-cookie": "a=1; Domain=store.steampowered.com; Path=/; Secure",
            }
        )

    class FakeClient:
        cookies = FakeCookies()

        def request(self, method, url, headers=None, content=None):
            assert method == "GET"
            assert url == "https://store.steampowered.com/um/Player/GetGameAchievements/"
            return FakeResp()

    proxy._client_for = lambda p: FakeClient()  # type: ignore[assignment]
    status, body, ctype, cookies, forward = proxy.relay(
        "https://store.steampowered.com/um/Player/GetGameAchievements/"
    )
    assert status == 200 and body == b"\x08\x01" and ctype == "application/octet-stream"
    assert cookies == ["a=1; Path=/"]
    assert forward == {"x-eresult": "1", "x-error_message": "eresult 1"}
    proxy.close()


# ---------------------------------------------------------------------- 商店比价接口
def test_store_compare_cached_prices_targets_and_wishlist_state(server):
    status, data = http_json(server, "/api/store/compare?appid=620")
    assert status == 200
    assert data["appid"] == 620 and data["name"] == "传送门 2"
    assert data["has_quotes"] is True and data["is_owned"] is True
    assert data["min_price_cny"] is None and data["target_accounts"] == []
    assert data["owned_by"] == ["main"] and abs(data["lowest_price_cny"] - 69.93) < 0.01
    assert data["in_wishlist_accounts"] == ["main", "alt1"]
    offers = {o["account_label"]: o for o in data["offers"]}
    assert offers["alt2"]["is_lowest"] and not offers["alt2"]["is_target"] and not offers["alt2"]["in_wishlist"]
    assert offers["main"]["in_wishlist"] and not offers["main"]["is_target"]
    assert abs(offers["main"]["price_cny"] - 99.0) < 0.01 and offers["main"]["local_price"] == "¥99.00"
    actions = {(a["account_label"], a["action"]) for a in data["actions"]}
    assert {("main", "remove"), ("alt1", "remove")} <= actions
    assert data["missing_accounts"] == []
    assert data["images"]["capsule_big"] == "/api/image/620/capsule_big"
    assert data["store_url"] == "https://store.steampowered.com/app/620/"

    status, empty = http_json(server, "/api/store/compare?appid=999999")
    assert status == 200 and empty["has_quotes"] is False and empty["offers"] == []
    assert len(empty["missing_accounts"]) == 3
    status, err = http_json(server, "/api/store/compare?appid=abc")
    assert status == 400


def test_store_compare_refresh_fetches_prices_and_caches_quotes(server, monkeypatch):
    prices = {"CN": ("CNY", 4800), "US": ("USD", 999), "TR": ("USD", 659)}

    def fake_prices(self, appids, country_code, default_currency=None):
        currency, minor = prices[country_code.upper()]
        return {int(a): PriceInfo(int(a), True, currency, minor) for a in appids}

    monkeypatch.setattr(StoreApi, "get_prices_bulk", fake_prices)
    monkeypatch.setattr(
        StoreApi, "get_localized_names", lambda self, appids, **kw: {3978320: "13 柱庭 / Cabal 13"}
    )
    status, data = http_json(
        server, "/api/store/compare", method="POST", body={"appid": 3978320, "refresh": True}
    )
    assert status == 200 and data["refreshed"] is True and data["name"] == "13 柱庭 / Cabal 13"
    assert data["has_quotes"] is True and data["errors"] == []
    # 48.00 CNY / 69.93 USD / 46.13 USD -> alt2（TR）最低，其余超过容差 ¥1.00
    assert abs(data["min_price_cny"] - 46.13) < 0.01
    assert data["target_accounts"] == ["alt2"]
    assert data["missing_accounts"] == []
    offers = {o["account_label"]: o for o in data["offers"]}
    assert offers["alt2"]["local_price"] == "$6.59" and offers["alt2"]["is_lowest"]
    assert offers["main"]["local_price"] == "¥48.00"

    # 报价与中文名已落库：之后的缓存读取也有数据
    status, cached = http_json(server, "/api/store/compare?appid=3978320")
    assert status == 200 and cached["has_quotes"] is True
    assert cached["name"] == "13 柱庭 / Cabal 13" and abs(cached["min_price_cny"] - 46.13) < 0.01

    status, err = http_json(server, "/api/store/compare", method="POST", body={"appid": "x", "refresh": True})
    assert status == 400


def test_store_compare_auto_refreshes_on_entering_game_page(server, monkeypatch):
    calls: List[int] = []
    prices = {"CN": ("CNY", 4800), "US": ("USD", 999), "TR": ("USD", 659)}

    def fake_prices(self, appids, country_code, default_currency=None):
        calls.append(int(appids[0]))
        currency, minor = prices[country_code.upper()]
        return {int(a): PriceInfo(int(a), True, currency, minor) for a in appids}

    monkeypatch.setattr(StoreApi, "get_prices_bulk", fake_prices)
    monkeypatch.setattr(StoreApi, "get_localized_names", lambda self, appids, **kw: {4327690: "测试游戏"})

    payload = {"appid": 4327690, "auto": True}
    status, first = http_json(server, "/api/store/compare", method="POST", body=payload)
    assert status == 200 and first["refreshed"] is True and first["auto"] is True
    assert first["has_quotes"] is True and len(calls) == 3
    # 10 分钟内重复进入同一游戏页直接复用缓存，不重复请求 Steam
    status, second = http_json(server, "/api/store/compare", method="POST", body=payload)
    assert status == 200 and second["refreshed"] is False and len(calls) == 3
    assert abs(second["min_price_cny"] - first["min_price_cny"]) < 0.01


def test_gui_logging_writes_timestamped_file_and_trims_http_spam(tmp_path, caplog):
    """后台日志落盘带时间戳；HTTP 轮询访问日志为 DEBUG，不再刷满控制台。"""
    import logging

    from steam_manager.cli.gui_cmds import setup_gui_logging
    from steam_manager.gui.server import create_gui_server

    cfg = tmp_path / "config.yaml"
    log_path = setup_gui_logging(cfg)
    assert log_path is not None and log_path.parent == cfg.parent / "logs"
    target = logging.getLogger("steam_manager")
    try:
        target.info("测试后台操作日志")
        for handler in target.handlers:
            handler.flush()
        text = log_path.read_text(encoding="utf-8")
        assert "测试后台操作日志" in text
        assert "[" in text and "] [INFO" in text
    finally:
        for handler in list(target.handlers):
            if getattr(handler, "_steam_manager_gui_console", False) or (
                isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == log_path.resolve()
            ):
                target.removeHandler(handler)
                handler.close()

    fx = Fixture(tmp_path)
    srv = create_gui_server(fx.config_path, host="127.0.0.1", port=0).start_background()
    try:
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="steam_manager.gui.server"):
            status, _ = http_json(srv, "/api/jobs")
            assert status == 200
        assert not any("HTTP GET" in rec.getMessage() for rec in caplog.records)
    finally:
        srv.close()


def test_wishlist_sync_reports_progress_and_batches_dlc_meta(server, monkeypatch):
    """同步过程逐账号上报进度日志，且只批量查询愿望单候选的 DLC 元数据（不逐个扫已拥有游戏）。"""
    from steam_manager.steam_api.endpoints import AppMeta

    batch_calls: List[List[int]] = []

    def fake_items_meta(self, appids, **kw):
        batch_calls.append([int(a) for a in appids])
        return {int(a): AppMeta(int(a), "game", None, ()) for a in appids}

    monkeypatch.setattr(StoreApi, "get_items_meta", fake_items_meta)
    monkeypatch.setattr(
        StoreApi,
        "get_wishlist",
        lambda self, steam_id64: [WishlistEntry(3978320, "13 柱庭 / Cabal 13")],
    )
    monkeypatch.setattr(
        StoreApi,
        "get_prices_bulk",
        lambda self, appids, country_code, default_currency=None: {
            int(a): PriceInfo(int(a), True, "USD", 999) for a in appids
        },
    )
    status, job = http_json(server, "/api/jobs/wishlist-scan", method="POST", body={})
    assert status == 202
    finished = wait_job(server, job["id"])
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["progress"] == 100
    texts = [line["text"] for line in finished["lines"]]
    assert any("扫描账号 [main]" in t for t in texts)
    # 只对愿望单候选（3978320）批量查询一次元数据，而不是逐个查询全部已拥有游戏
    assert batch_calls == [[3978320]]
