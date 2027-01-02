"""账号登录态每日校验、诊断接口、健康检查与端口回退测试。"""

from __future__ import annotations

import socket
import urllib.request
from datetime import date, datetime
from typing import Any, List, Optional, Tuple

import httpx

from steam_manager.auth.session_guard import (
    SESSION_CHECK_KEY,
    SessionGuard,
    check_store_session,
    check_web_api_key,
)
from steam_manager.cli.context import AppContext
from tests.test_gui import flat_job_text, http_json, wait_job  # noqa: E402


def _make_ctx(tmp_path) -> Tuple[AppContext, Any]:
    config_path = tmp_path / "data" / "config.yaml"
    ctx = AppContext.create(config_path)
    main = ctx.repos.accounts.add(
        label="main", steam_id64="76561198000000001", account_name="main_login", wallet_country="cn", wallet_currency="CNY"
    )
    ctx.secrets.update(
        main.id,
        cookies={"sessionid": "sid", "steamLoginSecure": "76561198000000001||x"},
        password="saved-pw",
        web_api_key="APIKEY",
    )
    ctx.repos.accounts.add(
        label="alt", steam_id64="76561198000000002", account_name="alt_login", wallet_country="us", wallet_currency="USD"
    )
    return ctx, config_path


def test_session_guard_daily_check_caches_and_classifies(tmp_path):
    calls: List[Tuple[str, Optional[str]]] = []

    def store_checker(cookies, **kw):
        calls.append(("store", (cookies or {}).get("sessionid")))
        if not cookies:
            return "missing", "未保存商店 Cookie，请先登录"
        return "valid", "商店 Cookie 有效"

    def api_checker(key, sid, **kw):
        calls.append(("api", key))
        if not key:
            return "missing", "未配置 Web API Key"
        return "valid", "Web API Key 可用"

    ctx, config_path = _make_ctx(tmp_path)
    try:
        guard = SessionGuard(config_path, store_checker=store_checker, api_checker=api_checker)
        first = guard.run_daily_check(ctx, now=datetime(2027, 1, 2, 9, 0, 0))
        assert first["date"] == "2027-01-02" and first.get("skipped") is not True
        assert first["summary"] == {"total": 2, "valid": 1, "needs_relogin": 1, "error": 0}
        main_item = first["items"]["main"]
        alt_item = first["items"]["alt"]
        assert main_item["store_status"] == "valid" and main_item["needs_relogin"] is False
        assert main_item["api_key_status"] == "valid"
        assert alt_item["store_status"] == "missing" and alt_item["needs_relogin"] is True
        assert alt_item["api_key_status"] == "missing"
        # 写入 settings
        stored = ctx.repos.settings.get_json(SESSION_CHECK_KEY)
        assert stored["date"] == "2027-01-02" and stored["summary"]["valid"] == 1
        assert len(calls) == 4

        # 同一天再次调用直接复用（不联网）
        second = guard.run_daily_check(ctx, now=datetime(2027, 1, 2, 20, 0, 0))
        assert second.get("skipped") is True and len(calls) == 4

        # 强制刷新重新校验
        forced = guard.run_daily_check(ctx, force=True, now=datetime(2027, 1, 2, 20, 5, 0))
        assert forced.get("skipped") is not True and len(calls) == 8

        # 次日重新校验
        next_day = guard.run_daily_check(ctx, now=datetime(2027, 1, 3, 0, 1, 0))
        assert next_day["date"] == "2027-01-03" and len(calls) == 12
    finally:
        ctx.close()


def test_session_guard_network_error_is_not_treated_as_expired(tmp_path):
    ctx, config_path = _make_ctx(tmp_path)
    try:
        guard = SessionGuard(
            config_path,
            store_checker=lambda cookies, **kw: ("error", "网络异常，暂时无法校验"),
            api_checker=lambda key, sid, **kw: ("error", "网络异常，暂时无法校验"),
        )
        result = guard.run_daily_check(ctx, now=datetime(2027, 1, 2, 9, 0, 0))
        assert all(not item["needs_relogin"] for item in result["items"].values())
        assert result["summary"]["error"] == 2 and result["summary"]["needs_relogin"] == 0
    finally:
        ctx.close()


def test_session_guard_runs_daily_check_in_background(tmp_path):
    ctx, config_path = _make_ctx(tmp_path)
    ctx.close()
    guard = SessionGuard(
        config_path,
        store_checker=lambda cookies, **kw: ("valid", "ok") if cookies else ("missing", "no cookie"),
        api_checker=lambda key, sid, **kw: ("valid", "ok") if key else ("missing", "no key"),
    )
    assert guard.start_async(force=True) is True
    guard.wait(15)
    assert guard.running is False
    verify = AppContext.create(config_path)
    try:
        stored = verify.repos.settings.get_json(SESSION_CHECK_KEY)
        assert stored["date"] == date.today().isoformat()
        assert stored["summary"]["total"] == 2
        assert stored["items"]["main"]["store_status"] == "valid"
        assert stored["items"]["alt"]["needs_relogin"] is True
    finally:
        verify.close()


def test_check_store_session_and_api_key_with_mock_transport():
    def store_client(status: int, location: Optional[str] = None) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "https://store.steampowered.com/account/"
            headers = {"location": location} if location else {}
            return httpx.Response(status, headers=headers)

        return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)

    cookies = {"sessionid": "s", "steamLoginSecure": "1||x"}
    client = store_client(302, "https://store.steampowered.com/login/?redir=account%2F")
    try:
        status, message = check_store_session(cookies, client=client)
    finally:
        client.close()
    assert status == "expired" and "过期" in message

    client = store_client(200)
    try:
        assert check_store_session(cookies, client=client)[0] == "valid"
    finally:
        client.close()

    client = store_client(503)
    try:
        assert check_store_session(cookies, client=client)[0] == "error"
    finally:
        client.close()

    assert check_store_session(None)[0] == "missing"
    assert check_store_session({"sessionid": "s"})[0] == "missing"

    def api_client(status: int, payload: Any = None) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            assert "IPlayerService/GetOwnedGames" in str(request.url)
            if payload is None:
                return httpx.Response(status, text="err")
            return httpx.Response(status, json=payload)

        return httpx.Client(transport=httpx.MockTransport(handler))

    client = api_client(200, {"response": {"game_count": 2, "games": []}})
    try:
        assert check_web_api_key("KEY", "76561198000000001", client=client)[0] == "valid"
    finally:
        client.close()

    client = api_client(403)
    try:
        assert check_web_api_key("BAD", "76561198000000001", client=client)[0] == "invalid"
    finally:
        client.close()

    client = api_client(200, {"unexpected": True})
    try:
        assert check_web_api_key("KEY", "76561198000000001", client=client)[0] == "invalid"
    finally:
        client.close()

    assert check_web_api_key(None, "76561198000000001")[0] == "missing"


def test_build_accounts_merges_session_status_and_has_password(tmp_path):
    from steam_manager.gui.data import build_accounts

    ctx, _ = _make_ctx(tmp_path)
    try:
        ctx.repos.settings.set_json(
            SESSION_CHECK_KEY,
            {
                "date": date.today().isoformat(),
                "checked_at": "2027-01-02 09:00:00",
                "summary": {"total": 2, "valid": 1, "needs_relogin": 1, "error": 0},
                "items": {
                    "main": {
                        "account_id": 1,
                        "label": "main",
                        "store_status": "valid",
                        "store_message": "商店 Cookie 有效",
                        "api_key_status": "valid",
                        "api_key_message": "Web API Key 可用",
                        "needs_relogin": False,
                        "checked_at": "2027-01-02 09:00:00",
                    },
                    "alt": {
                        "account_id": 2,
                        "label": "alt",
                        "store_status": "missing",
                        "store_message": "未保存商店 Cookie，请先登录",
                        "api_key_status": "missing",
                        "api_key_message": "未配置 Web API Key",
                        "needs_relogin": True,
                        "checked_at": "2027-01-02 09:00:00",
                    },
                },
            },
        )
        data = build_accounts(ctx)
    finally:
        ctx.close()
    accounts = {a["label"]: a for a in data["accounts"]}
    assert accounts["main"]["session_status"] == "valid" and accounts["main"]["needs_relogin"] is False
    assert accounts["main"]["has_password"] is True and accounts["main"]["api_key_status"] == "valid"
    assert accounts["alt"]["session_status"] == "missing" and accounts["alt"]["needs_relogin"] is True
    assert accounts["alt"]["has_password"] is False
    assert "saved-pw" not in str(data) and "APIKEY" not in str(data)
    assert data["session_check"]["date"] == date.today().isoformat()
    assert data["session_check"]["today"] == date.today().isoformat()
    assert data["session_check"]["running"] is False


# ---------------------------------------------------------------------- HTTP 接口
def test_health_and_diagnostics_endpoints(gui_server, monkeypatch):
    from steam_manager.gui import diagnostics as gui_diagnostics

    status, health = http_json(gui_server, "/api/health")
    assert status == 200 and health["ok"] is True
    assert health["port"] == gui_server.server_address[1]
    assert health["gateway_port"] == gui_server.store_gateway.server_address[1]
    assert health["pid"] > 0 and health["started_at"]

    status, report = http_json(gui_server, "/api/diagnostics")
    assert status == 200
    assert report["version"] == health["version"]
    assert report["service"]["port"] == gui_server.server_address[1]
    assert report["service"]["reachable"] is True
    assert report["service"]["gateway"]["port"] == gui_server.store_gateway.server_address[1]
    assert isinstance(report["suggestions"], list) and any("连接中" in s for s in report["suggestions"])
    assert report["log_file"].endswith(".log") and "system_proxy" in report and "env_proxy" in report

    url = gui_server.url.rstrip("/") + "/api/diagnostics/export"
    with urllib.request.urlopen(url, timeout=10) as resp:
        body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "attachment" in (resp.headers.get("Content-Disposition") or "")
        assert "steam游戏管家 诊断报告" in body and "【排查建议】" in body

    opened = {}
    monkeypatch.setattr(
        gui_diagnostics.os,
        "startfile",
        lambda path: opened.setdefault("path", path),
        raising=False,
    )
    status, res = http_json(gui_server, "/api/diagnostics/open-log", method="POST", body={})
    assert status == 200 and res["opened"] is True and res["path"].endswith("logs")
    assert opened["path"] == res["path"]


def test_gui_accounts_check_sessions_endpoint(gui_server, monkeypatch):

    called = {}

    def fake_start(force=False):
        called["force"] = force
        return True

    monkeypatch.setattr(gui_server.session_guard, "start_async", fake_start)
    status, payload = http_json(gui_server, "/api/accounts")
    assert status == 200 and payload["session_check"]["running"] is False

    status, res = http_json(gui_server, "/api/accounts/check-sessions", method="POST", body={"force": True})
    assert status == 200 and res == {"started": True, "running": True}
    assert called == {"force": True}


def test_diagnostics_proxy_bypass_helpers():
    from steam_manager.gui.diagnostics import proxy_bypasses_local

    assert proxy_bypasses_local("localhost;127.*;10.*") is True
    assert proxy_bypasses_local("<local>") is True
    assert proxy_bypasses_local("*") is True
    assert proxy_bypasses_local("*.example.com;192.168.*") is False
    assert proxy_bypasses_local("") is False


# ---------------------------------------------------------------------- 端口回退
def test_create_gui_server_falls_back_when_port_is_busy(tmp_path):
    from steam_manager.cli.gui_cmds import create_gui_server_with_fallback

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        server, changed = create_gui_server_with_fallback(
            tmp_path / "data" / "config.yaml", "127.0.0.1", busy_port, max_attempts=3
        )
    finally:
        blocker.close()
    try:
        assert changed is True
        assert server.server_address[1] != busy_port
        # 直连健康检查正常
        import httpx

        server.start_background()
        with httpx.Client(trust_env=False, timeout=5) as client:
            resp = client.get(server.url.rstrip("/") + "/api/health")
        assert resp.status_code == 200 and resp.json()["ok"] is True
    finally:
        server.close()


def test_startup_self_check_reports_unreachable_port():
    from steam_manager.gui.diagnostics import local_health

    # 未监听端口应快速返回不可达，不抛异常
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    free_port = sock.getsockname()[1]
    sock.close()
    result = local_health("127.0.0.1", free_port, timeout=1.0)
    assert result["ok"] is False and result["status"] is None and result["error"]


def test_gui_static_includes_diagnostics_accounts_and_steampy_ui(gui_server):
    """前端静态资源包含诊断弹窗、登录态校验、保存密码登录与 SteamPY 界面。"""

    status, js = http_json(gui_server, "/static/app.js")
    assert status == 200
    text = js.decode("utf-8")
    for needle in (
        "/api/diagnostics",
        "/api/diagnostics/export",
        "/api/diagnostics/open-log",
        "/api/accounts/check-sessions",
        "passSavePwd",
        "login-remind",
        "/api/login/password",
        "请牢记该账号的登录名与密码",
        "passRetryBtn",
        "当前生效代理",
        "AbortController",
        "openDiagnosticsModal",
        "SteamPY",
        "cfgSteampyEnabled",
        "cfgSteampyRatio",
        "cfgSteampyBaseline",
        "cfgSteampyDetect",
        "/api/steampy/detect-token",
        "py-token-status",
        "py-quotes",
        "在售 CDK 报价",
        "直接使用上次预演计划",
        "cfgSteampyLive",
        "/api/steampy/query",
        "/api/jobs/steampy-live",
        "querySteampySingle",
        "data-py=",
        "国区实际价格",
        "所有地区账户最低价",
        "steampyBadgeHtml",
        "steampyBoxHtml",
        "syncSteampyEverywhere",
        "cmp-py",
        "py-box",
        "暂无在售 CDK 报价",
        "正在实时查询在售 CDK 报价",
        "低价 Key",
        "连接异常 · 点击查看诊断",
        "检查账号状态",
    ):
        assert needle in text, needle
    status, css = http_json(gui_server, "/static/style.css")
    css_text = css.decode("utf-8")
    for needle in (".diag-log", ".diag-problem", ".py-line.lowkey", ".chip.gold", "conn-bad"):
        assert needle in css_text


def test_gui_server_handles_client_disconnect_without_traceback(caplog):
    """客户端主动断连（WinError 10053 等）只记一行日志，不再打印 traceback。"""
    import logging
    from types import SimpleNamespace

    from steam_manager.gui.server import GuiServer

    srv = object.__new__(GuiServer)
    try:
        raise ConnectionAbortedError("WinError 10053")
    except ConnectionAbortedError:
        with caplog.at_level(logging.INFO, logger="steam_manager.gui.server"):
            GuiServer.handle_error(srv, SimpleNamespace(command="GET", path="/api/health"), ("127.0.0.1", 1))
    msgs = [r.getMessage() for r in caplog.records]
    assert any("连接已中断" in m for m in msgs)
    assert not any("处理客户端请求时发生异常" in m for m in msgs)


def test_store_session_check_follows_region_redirect_and_reports_hint():
    """非登录 302（地区/语言跳转）应跟随并判为有效；登录跳转仍判为过期。"""
    import httpx

    from steam_manager.auth.session_guard import check_store_session

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/account/":
            return httpx.Response(302, headers={"location": "/?l=schinese&cc=cn"})
        if request.url.path == "/":
            return httpx.Response(200, text="<html>account ok</html>")
        return httpx.Response(404)

    def make_client(cookies, *, proxy, timeout):
        return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)

    cookies = {"sessionid": "sid-x", "steamLoginSecure": "7656||a.b.c"}
    status, message = check_store_session(cookies, client=make_client(None, proxy=None, timeout=5))
    assert status == "valid" and "跳转" in message and "Cookie 有效" in message

    def login_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/account/":
            return httpx.Response(302, headers={"location": "https://store.steampowered.com/login/"})
        return httpx.Response(200)

    status2, message2 = check_store_session(
        {"sessionid": "sid-x", "steamLoginSecure": "7656||a.b.c"},
        client=httpx.Client(transport=httpx.MockTransport(login_handler), follow_redirects=False),
    )
    assert status2 == "expired" and "重新登录" in message2


def test_store_session_api_is_operable_rules(monkeypatch):
    """预检：200 可用；302/401 过期；5xx 与网络异常放行执行。"""
    from steam_manager.steam_api.endpoints import StoreSessionApi

    # conftest autouse 已替换类方法，这里还原为真实实现后再验证
    monkeypatch.setattr(StoreSessionApi, "is_operable", StoreSessionApi._real_is_operable)

    class FakeHttp:
        def __init__(self, status=None, exc=None):
            self.status = status
            self.exc = exc

        def fetch_status(self, url):
            if self.exc is not None:
                raise self.exc
            return self.status

    session = StoreSessionApi.__new__(StoreSessionApi)
    session.http = FakeHttp(200)
    assert session.is_operable() == (True, "商店 Cookie 可用")
    session.http = FakeHttp(302)
    ok, message = session.is_operable()
    assert ok is False and "重新登录" in message
    session.http = FakeHttp(503)
    ok3, message3 = session.is_operable()
    assert ok3 is True and "放行" in message3
    session.http = FakeHttp(exc=TimeoutError("timed out"))
    ok4, message4 = session.is_operable()
    assert ok4 is True and "网络异常" in message4


def test_job_apply_reuses_plan_scanned_within_one_hour(gui_server, monkeypatch):
    """1 小时内执行过扫描比价时，「执行增删」直接复用上次预演计划，不再重新扫描。"""
    from steam_manager.gui import jobs as gui_jobs
    from steam_manager.steam_api.endpoints import PriceInfo, StoreApi, WishlistEntry

    scan_calls = {"n": 0}
    real_save = gui_jobs._save_plan

    def spy_save(ctx, planned, add_count, remove_count):
        scan_calls["n"] += 1
        assert planned, "dry-run 应产出计划"
        return real_save(ctx, planned, add_count, remove_count)

    monkeypatch.setattr(gui_jobs, "_save_plan", spy_save)

    def fake_wishlist(self, steam_id64):
        return [WishlistEntry(appid=620, name="Portal 2", priority=1)]

    def fake_prices(self, appids, cc, default_currency=None):
        minor = 9900 if str(cc).lower() == "cn" else 999
        currency = "CNY" if str(cc).lower() == "cn" else "USD"
        return {int(a): PriceInfo(int(a), True, currency, minor) for a in appids}

    monkeypatch.setattr(StoreApi, "get_wishlist", fake_wishlist)
    monkeypatch.setattr(StoreApi, "get_prices_bulk", fake_prices)
    monkeypatch.setattr(StoreApi, "get_localized_names", lambda self, appids, **kw: {})
    write_calls: List[str] = []
    monkeypatch.setattr(
        "steam_manager.steam_api.endpoints.StoreSessionApi.add_to_wishlist",
        lambda self, appid: write_calls.append(("add", appid)),
    )
    monkeypatch.setattr(
        "steam_manager.steam_api.endpoints.StoreSessionApi.remove_from_wishlist",
        lambda self, appid: write_calls.append(("remove", appid)),
    )
    status, job = http_json(gui_server, "/api/jobs/wishlist-scan", method="POST", body={})
    assert status == 202
    finished = wait_job(gui_server, job["id"], timeout=40.0)
    assert finished["status"] == "success" and scan_calls["n"] == 1

    status, job2 = http_json(gui_server, "/api/jobs/wishlist-apply", method="POST", body={})
    assert status == 202
    finished2 = wait_job(gui_server, job2["id"], timeout=40.0)
    assert finished2["status"] == "success", flat_job_text(finished2)
    assert finished2["result"]["from_cached_plan"] is True
    assert any("直接使用上次预演计划" in line["text"] for line in finished2["lines"])
    # Fixture 中 main 直接拥有 620 → dry-run 计划为 3 个账号全部移除
    assert finished2["result"]["executed_ok"] == 3
    assert write_calls == [("remove", 620)] * 3


def test_job_apply_retries_only_failed_actions(gui_server, monkeypatch):
    """上次执行存在失败项时，二次执行只重试失败部分，不重复执行已成功动作。"""
    from steam_manager.gui import jobs as gui_jobs

    # 在数据库中预置一条“上次失败”记录
    from steam_manager.gui.server import _quiet_context
    from steam_manager.steam_api.endpoints import StoreSessionApi
    from tests.test_gui import http_json

    with _quiet_context(gui_server.config_path) as ctx:
        ctx.repos.settings.set_json(gui_jobs.LAST_FAILED_KEY, {
            "at": __import__("steam_manager.storage.db", fromlist=["now_iso"]).now_iso(),
            "actions": [{
                "appid": 620, "game_name": "Portal 2", "account_id": ctx.repos.accounts.list_all()[0].id,
                "account_label": "main", "action": "remove", "price_cny": None, "reason": "已拥有",
                "last_error": "上次网络超时",
            }],
        })

    writes = []
    monkeypatch.setattr(StoreSessionApi, "add_to_wishlist", lambda self, appid: writes.append(("add", appid)))
    monkeypatch.setattr(StoreSessionApi, "remove_from_wishlist", lambda self, appid: writes.append(("remove", appid)))

    status, job = http_json(gui_server, "/api/jobs/wishlist-apply", method="POST", body={})
    assert status == 202
    finished = wait_job(gui_server, job["id"], timeout=40.0)
    assert finished["status"] == "success", flat_job_text(finished)
    assert finished["result"]["retry_failed_only"] is True
    assert finished["result"]["executed_ok"] == 1
    assert writes == [("remove", 620)]
    assert any("只重试失败部分" in line["text"] for line in finished["lines"])
    with _quiet_context(gui_server.config_path) as ctx:
        assert not ctx.repos.settings.get_json(gui_jobs.LAST_FAILED_KEY)
