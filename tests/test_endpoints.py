"""Steam 接口封装测试（httpx.MockTransport 模拟 Steam 响应）。"""

from __future__ import annotations

import json

import httpx
import pytest

from steam_manager.steam_api.endpoints import StoreApi, StoreSessionApi
from steam_manager.steam_api.errors import (
    SteamApiKeyMissingError,
    SteamAuthError,
    SteamError,
    SteamPrivateWishlistError,
    SteamSessionExpiredError,
    SteamTransientError,
)
from steam_manager.steam_api.http import HttpJsonClient
from steam_manager.steam_api.ratelimit import RetryPolicy

POLICY = RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=1, backoff_base=0.001, max_backoff=0.01, jitter=0.0)


def make_client(handler, policy: RetryPolicy = POLICY, cookies=None) -> HttpJsonClient:
    transport = httpx.MockTransport(handler)
    raw = httpx.Client(transport=transport)
    return HttpJsonClient(client=raw, retry_policy=policy, cookies=cookies)


def make_api(handler, **kwargs) -> StoreApi:
    return StoreApi(make_client(handler), **kwargs)


# ---------------------------------------------------------------- HTTP 客户端
def test_http_client_retries_503_then_succeeds():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler)
    assert client.get_json("https://example.test/x") == {"ok": True}
    assert calls["n"] == 2


def test_http_client_does_not_retry_403_and_maps_to_auth_error():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(403, text="forbidden")

    client = make_client(handler)
    with pytest.raises(SteamAuthError):
        client.get_json("https://example.test/x")
    assert calls["n"] == 1


def test_http_client_explicit_proxy_is_applied_to_owned_client():
    client = HttpJsonClient(retry_policy=POLICY, timeout=5.0, proxy=" http://127.0.0.1:7890 ")
    try:
        assert client.proxy == "http://127.0.0.1:7890"
        # 显式 proxy 会在底层 httpx.Client 上注册 all:// 挂载
        assert any(str(key.pattern) == "all://" for key in client._client._mounts)
    finally:
        client.close()

    blank = HttpJsonClient(retry_policy=POLICY, timeout=5.0, proxy="   ")
    try:
        assert blank.proxy is None
    finally:
        blank.close()


def test_http_client_non_json_response_is_retried_then_transient_error():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text="not json: gateway truncated")

    client = make_client(handler)
    with pytest.raises(SteamTransientError):
        client.get_json("https://example.test/x")
    assert calls["n"] == 2  # 首次 + 1 次重试


def test_http_client_html_login_page_fails_fast_without_retry():
    """接口被重定向到登录/验证 HTML 页：重试无意义，立即抛不可重试的解析错误。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text="<!DOCTYPE html><html><body>login</body></html>")

    client = make_client(handler)
    with pytest.raises(SteamError, match="网页而非 JSON"):
        client.get_json("https://example.test/x")
    assert calls["n"] == 1


# ---------------------------------------------------------------- 愿望单
def test_get_wishlist_paginates_until_empty_page():
    seen_pages = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert "/wishlist/profiles/76561198000000001/wishlistdata/" in request.url.path
        page = request.url.params.get("p", "0")
        seen_pages.append(page)
        if page == "0":
            return httpx.Response(
                200,
                json={
                    "440": {"name": "Team Fortress 2", "priority": 2},
                    "620": {"name": "Portal 2", "priority": 1},
                },
            )
        if page == "1":
            return httpx.Response(200, json={"730": {"name": "Counter-Strike 2"}})
        return httpx.Response(200, json={})

    entries = make_api(handler).get_wishlist("76561198000000001")
    assert [e.appid for e in entries] == [440, 620, 730]
    assert entries[1].name == "Portal 2"
    assert entries[0].priority == 2
    assert seen_pages == ["0", "1", "2"]


@pytest.mark.parametrize("response", [httpx.Response(200, text="null"), httpx.Response(200, json={"success": 2})])
def test_private_wishlist_detected(response):
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    with pytest.raises(SteamPrivateWishlistError):
        make_api(handler).get_wishlist("76561198000000001")


def test_wishlist_falls_back_to_legacy_service_when_wishlistdata_breaks():
    def handler(request: httpx.Request) -> httpx.Response:
        if "wishlistdata" in request.url.path:
            return httpx.Response(404, text="not found")
        if "IWishlistService/GetWishlist" in request.url.path:
            return httpx.Response(
                200,
                json={"response": {"items": [{"appid": 440, "priority": 3, "date_added": 1600000000}]}},
            )
        raise AssertionError(f"unexpected url {request.url}")

    entries = make_api(handler).get_wishlist("76561198000000001")
    assert len(entries) == 1
    assert entries[0].appid == 440 and entries[0].name is None
    assert entries[0].added_at == "1600000000"


def test_wishlist_data_unavailable_is_remembered_across_accounts_in_one_run():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if "wishlistdata" in request.url.path:
            return httpx.Response(200, text="<html>login page</html>")
        assert "IWishlistService/GetWishlist" in request.url.path
        steamid = request.url.params["steamid"]
        return httpx.Response(
            200,
            json={"response": {"items": [{"appid": 440 if steamid.endswith("1") else 620}]}},
        )

    api = make_api(handler)
    first = api.get_wishlist("76561198000000001")
    second = api.get_wishlist("76561198000000002")
    assert [e.appid for e in first] == [440]
    assert [e.appid for e in second] == [620]
    # HTML 登录页属于接口改版，快速失败不重试：只尝试 1 次 wishlistdata，第二个账号直接回退
    assert sum("wishlistdata" in p for p in paths) == 1
    assert sum("IWishlistService" in p for p in paths) == 2


def test_wishlist_fallback_empty_list_is_not_treated_as_empty_wishlist():
    # wishlistdata 404 时回退 v1；v1 空列表无法区分私密/为空 → 必须报错跳过而不是返回 []
    def handler(request: httpx.Request) -> httpx.Response:
        if "wishlistdata" in request.url.path:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, json={"response": {"items": []}})

    with pytest.raises(SteamError, match="无法区分"):
        make_api(handler).get_wishlist("76561198000000001")


def test_wishlist_page_limit_raises_instead_of_truncating():
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("p", "0"))
        # 每页都返回新内容，模拟异常分页
        return httpx.Response(200, json={str(1000 + page): {"name": f"G{page}"}})

    api = make_api(handler, max_wishlist_pages=3)
    with pytest.raises(SteamError, match="页上限"):
        api.get_wishlist("76561198000000001")


def test_wishlist_empty_public_returns_empty_list():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    assert make_api(handler).get_wishlist("76561198000000001") == []


# ---------------------------------------------------------------- 报价
def test_get_price_available_locked_and_free():
    prices = {
        "620": {
            "success": 1,
            "data": {
                "name": "Portal 2",
                "is_free": False,
                "price_overview": {"currency": "CNY", "initial": 6800, "final": 6800},
            },
        },
        "999": {"success": 0},
        "400": {"success": 1, "data": {"name": "Free Game", "is_free": True}},
        "401": {"success": 1, "data": {"name": "No Price", "is_free": False}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        appid = request.url.params["appids"]
        assert request.url.params["cc"] == "cn"
        return httpx.Response(200, json={appid: prices[appid]})

    api = make_api(handler)
    paid = api.get_price(620, "CN")
    assert paid.available and paid.price_minor == 6800 and paid.currency == "CNY" and paid.name == "Portal 2"

    locked = api.get_price(999, "CN")
    assert locked.available is False and locked.price_minor is None

    free = api.get_price(400, "CN")
    assert free.available and free.is_free and free.price_minor == 0

    no_price = api.get_price(401, "CN")
    assert no_price.available is False


def test_get_prices_bulk_parses_prices_unavailable_and_falls_back_for_ambiguous():
    appdetails_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "IStoreBrowseService/GetItems" in request.url.path:
            payload = json.loads(request.url.params["input_json"])
            assert payload["context"]["country_code"] == "US"
            assert [item["appid"] for item in payload["ids"]] == [100, 200, 300]
            return httpx.Response(
                200,
                json={
                    "response": {
                        "store_items": [
                            {
                                "appid": 100,
                                "name": "Game A",
                                "best_purchase_option": {"final_price_in_cents": "1999", "currency_code": "USD"},
                            },
                            {"appid": 200, "name": "Game B", "unvailable_in_country": True},
                            {"appid": 300, "name": "Game C"},
                        ]
                    }
                },
            )
        if request.url.path.endswith("/api/appdetails"):
            appid = request.url.params["appids"]
            appdetails_calls.append(appid)
            return httpx.Response(
                200,
                json={appid: {"success": 1, "data": {"name": "Game C", "is_free": True}}},
            )
        raise AssertionError(request.url)

    prices = make_api(handler).get_prices_bulk([100, 200, 300, 100], "us")
    assert set(prices) == {100, 200, 300}
    assert prices[100].available and prices[100].price_minor == 1999 and prices[100].currency == "USD"
    assert prices[200].available is False
    assert prices[300].available and prices[300].is_free and prices[300].price_minor == 0
    assert appdetails_calls == ["300"]  # 只有无法判定的 300 回退逐个查询


def test_get_prices_bulk_uses_default_currency_or_region_when_currency_code_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        if "IStoreBrowseService/GetItems" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "store_items": [
                            {
                                "appid": 100,
                                "name": "Game A",
                                "success": 1,
                                "visible": True,
                                # 实测响应只有展示价格，没有 currency_code
                                "best_purchase_option": {
                                    "final_price_in_cents": "399",
                                    "formatted_final_price": "$3.99",
                                },
                            }
                        ]
                    }
                },
            )
        raise AssertionError(f"不应回退 appdetails: {request.url}")

    api = make_api(handler)
    explicit = api.get_prices_bulk([100], "tr", default_currency="usd")
    assert explicit[100].available and explicit[100].price_minor == 399
    assert explicit[100].currency == "USD"
    # 未显式传入：按地区推断（土耳其为 USD 结算）
    inferred = api.get_prices_bulk([100], "tr")
    assert inferred[100].currency == "USD"


def test_get_prices_bulk_restriction_flags_and_invisible_items_are_unavailable():
    appdetails_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "IStoreBrowseService/GetItems" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "store_items": [
                            {
                                "appid": 1,
                                "name": "RU Restricted",
                                "success": 15,
                                "visible": False,
                                "unvailable_for_country_restriction": True,
                            },
                            {"appid": 2, "name": "Old Flag", "unvailable_in_country": True},
                            {"appid": 3, "name": "Bad Success", "success": 15},
                        ]
                    }
                },
            )
        if request.url.path.endswith("/api/appdetails"):
            appdetails_calls.append(request.url.params["appids"])
            raise AssertionError("锁区/不可用不应回退 appdetails")
        raise AssertionError(request.url)

    prices = make_api(handler).get_prices_bulk([1, 2, 3], "ru", default_currency="RUB")
    assert all(prices[appid].available is False for appid in (1, 2, 3))
    assert appdetails_calls == []


def test_get_prices_bulk_falls_back_entirely_when_bulk_endpoint_fails():
    appdetails_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "IStoreBrowseService/GetItems" in request.url.path:
            return httpx.Response(503, text="unavailable")
        if request.url.path.endswith("/api/appdetails"):
            appid = request.url.params["appids"]
            appdetails_calls.append(appid)
            return httpx.Response(
                200,
                json={
                    appid: {
                        "success": 1,
                        "data": {
                            "name": f"Game {appid}",
                            "is_free": False,
                            "price_overview": {"currency": "CNY", "final": 1000, "initial": 1000},
                        },
                    }
                },
            )
        raise AssertionError(request.url)

    prices = make_api(handler).get_prices_bulk([10, 20], "cn")
    assert appdetails_calls == ["10", "20"]
    assert prices[10].price_minor == 1000 and prices[20].available


# ---------------------------------------------------------------- 游戏库
def test_get_owned_games_sorted_and_auth_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("steamid") == "private":
            return httpx.Response(200, json={"response": {}})
        assert request.url.params["key"] == "KEY"
        return httpx.Response(
            200,
            json={
                "response": {
                    "game_count": 2,
                    "games": [{"appid": 620, "name": "Portal 2"}, {"appid": 440, "name": "Team Fortress 2"}],
                }
            },
        )

    api = make_api(handler)
    assert api.get_owned_games("KEY", "76561198000000001") == [(440, "Team Fortress 2"), (620, "Portal 2")]
    with pytest.raises(SteamAuthError):
        api.get_owned_games("KEY", "private")
    with pytest.raises(SteamApiKeyMissingError):
        api.get_owned_games("", "76561198000000001")


def test_get_owned_games_empty_public_library_is_not_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": {"game_count": 0}})

    assert make_api(handler).get_owned_games("KEY", "76561198000000001") == []


# ---------------------------------------------------------------- 愿望单写操作
def test_store_session_add_and_remove_forms_and_headers():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"success": 1})

    http = make_client(handler, cookies={"sessionid": "SESSION123", "steamLoginSecure": "LOGIN"})
    session = StoreSessionApi(http, "SESSION123", access_token="TOKEN")

    session.add_to_wishlist(620)
    session.remove_from_wishlist(620)

    add_req, remove_req = requests
    assert add_req.url.path == "/api/addtowishlist"
    assert remove_req.url.path == "/api/removefromwishlist"
    for req in requests:
        body = req.content.decode()
        assert "sessionid=SESSION123" in body
        assert "appid=620" in body
        assert "access_token=TOKEN" in body
        assert req.headers["origin"] == "https://store.steampowered.com"
        assert req.headers["x-requested-with"] == "XMLHttpRequest"


def test_store_session_failure_classification():
    def not_logged_in(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": 0, "message": "Not logged in"})

    def other_failure(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": 0, "message": "Something else"})

    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    session_auth = StoreSessionApi(make_client(not_logged_in), "sid")
    with pytest.raises(SteamAuthError):
        session_auth.add_to_wishlist(1)

    session_other = StoreSessionApi(make_client(other_failure), "sid")
    with pytest.raises(SteamError):
        session_other.remove_from_wishlist(1)

    session_garbage = StoreSessionApi(make_client(garbage), "sid")
    with pytest.raises(SteamError):
        session_garbage.add_to_wishlist(1)


def test_store_session_expired_cookie_wishlist_count_zero():
    """Steam 商店会话失效返回 {"success": false, "wishlistCount": 0} 时归类为会话过期。"""

    def expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "wishlistCount": 0})

    def normal_failure(request: httpx.Request) -> httpx.Response:
        # wishlistCount 是当前愿望单总数，非 0 时属于普通业务失败
        return httpx.Response(200, json={"success": False, "wishlistCount": 81})

    expired_session = StoreSessionApi(make_client(expired), "sid")
    with pytest.raises(SteamSessionExpiredError, match="重新登录"):
        expired_session.remove_from_wishlist(40700)
    with pytest.raises(SteamSessionExpiredError, match="重新登录"):
        expired_session.add_to_wishlist(40700)

    other_session = StoreSessionApi(make_client(normal_failure), "sid")
    with pytest.raises(SteamError) as exc_info:
        other_session.remove_from_wishlist(40700)
    assert not isinstance(exc_info.value, SteamSessionExpiredError)
