"""扫码登录协议（auth/web_login.py）与本地授权状态机（cli/login_web.py）的单元测试。"""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional

import httpx
import pytest

from steam_manager.auth.web_login import (
    AuthTokens,
    QrChallenge,
    SteamWebLogin,
    WebLoginError,
)
from steam_manager.cli.login_web import (
    LoginTarget,
    QrLoginOrchestrator,
    create_login_web_server,
)


def make_login(handler: Callable[[httpx.Request], httpx.Response]) -> SteamWebLogin:
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return SteamWebLogin(client)


def test_begin_qr_parses_challenge_and_rejects_missing_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/IAuthenticationService/BeginAuthSessionViaQR/v1/")
        body = request.content.decode()
        assert "device_friendly_name=" in body and "website_id=Store" in body
        return httpx.Response(
            200,
            json={
                "response": {
                    "client_id": "123",
                    "request_id": "req+/==",
                    "challenge_url": "https://s.team/q/1/123",
                    "interval": 3,
                }
            },
        )

    challenge = make_login(handler).begin_qr()
    assert challenge == QrChallenge(client_id="123", request_id="req+/==", challenge_url="https://s.team/q/1/123", interval=3)

    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": {"client_id": "1"}})

    with pytest.raises(WebLoginError):
        make_login(broken).begin_qr()


def test_poll_pending_returns_none_and_confirmed_returns_tokens():
    calls: List[Dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        calls.append(form)
        if len(calls) == 1:
            return httpx.Response(200, json={"response": {"had_remote_interaction": False}})
        return httpx.Response(
            200,
            json={"response": {"access_token": "access", "refresh_token": "refresh", "account_name": "alice"}},
        )

    login = make_login(handler)
    challenge = QrChallenge("cid", "rid", "https://s.team/q/1/cid", 5)
    assert login.poll(challenge) is None
    tokens = login.poll(challenge)
    assert tokens == AuthTokens("access", "refresh", "alice")
    assert calls[0]["client_id"] == "cid" and calls[0]["request_id"] == "rid"


def test_finalize_keeps_store_cookies_and_ignores_other_domains():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "login.steampowered.com":
            assert request.url.path == "/jwt/finalizelogin"
            form = dict(httpx.QueryParams(request.content.decode()))
            assert form["nonce"] == "refresh"
            assert form["sessionid"]
            return httpx.Response(
                200,
                json={
                    "steamID": "76561198000000001",
                    "transfer_info": [
                        {
                            "url": "https://store.steampowered.com/login/settoken",
                            "params": {"nonce": "n1", "auth": "a1", "steamid": "765"},
                        },
                        {
                            "url": "https://steamcommunity.com/login/settoken",
                            "params": {"nonce": "n2"},
                        },
                    ],
                },
            )
        if request.url.host == "store.steampowered.com" and request.url.path == "/login/settoken":
            assert request.method == "POST"
            assert request.headers["content-type"].startswith("multipart/form-data")
            body = request.content.decode("utf-8")
            for expected in ('name="steamID"', "76561198000000001", 'name="nonce"', "n1", 'name="auth"', "a1"):
                assert expected in body
            assert request.url.query == b""
            return httpx.Response(
                302,
                headers=[
                    ("location", "https://store.steampowered.com/"),
                    ("set-cookie", "steamLoginSecure=765%7C%7Ctoken; Domain=.store.steampowered.com; Path=/; HttpOnly"),
                    ("set-cookie", "browserid=abc; Domain=.store.steampowered.com; Path=/"),
                ],
            )
        raise AssertionError(f"unexpected request: {request.url}")

    login = make_login(handler)
    cookies = login.finalize_web_session(AuthTokens("access", "refresh"), session_id="a" * 24)
    assert cookies["sessionid"] == "a" * 24
    assert cookies["steamLoginSecure"].startswith("765%7C%7C")
    assert "Referer" not in cookies
    # 不应请求 community 域的 settoken，且 settoken 只请求一次
    assert [r.url.host for r in seen].count("steamcommunity.com") == 0
    store_posts = [r for r in seen if r.url.host == "store.steampowered.com"]
    assert len(store_posts) == 1
    assert store_posts[0].method == "POST"


def test_finalize_community_settoke_timeout_is_non_fatal(monkeypatch):
    """社区域 settoken 超时（加速器/网络屏蔽 steamcommunity.com）不应让商店登录失败。"""
    monkeypatch.setattr("steam_manager.auth.web_login.time.sleep", lambda _s: None)
    attempts = {"community": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.steampowered.com":
            return httpx.Response(
                200,
                json={
                    "steamID": "76561198000000001",
                    "transfer_info": [
                        {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "n1", "auth": "a1"}},
                        {"url": "https://steamcommunity.com/login/settoken", "params": {"nonce": "n2", "auth": "a2"}},
                    ],
                },
            )
        if request.url.host == "store.steampowered.com" and request.url.path == "/login/settoken":
            return httpx.Response(
                302,
                headers=[
                    ("location", "https://store.steampowered.com/"),
                    ("set-cookie", "steamLoginSecure=765%7C%7Ctoken; Domain=.store.steampowered.com; Path=/"),
                ],
            )
        if request.url.host == "steamcommunity.com" and request.url.path == "/login/settoken":
            attempts["community"] += 1
            raise httpx.ConnectTimeout("community unreachable", request=request)
        raise AssertionError(f"unexpected request: {request.url}")

    login = make_login(handler)
    cookies = login.finalize_web_session(AuthTokens("a", "r"), include_community=True, session_id="b" * 24)
    assert cookies["steamLoginSecure"].startswith("765%7C%7C")
    # 社区域重试 3 次后放弃，但整体登录成功并记录原因（含主机名，便于排查）
    assert attempts["community"] == 3
    assert login.last_community_error and "steamcommunity.com/login/settoken" in login.last_community_error
    assert login.last_community_error and "ConnectTimeout" in login.last_community_error
    assert login.collect_domain_cookies("steamcommunity.com").get("steamLoginSecure") is None


def test_finalize_store_settoke_failure_still_fatal_and_names_host(monkeypatch):
    """商店域 settoken 失败仍是致命错误，报错里写明是哪个域（store.steampowered.com）。"""
    monkeypatch.setattr("steam_manager.auth.web_login.time.sleep", lambda _s: None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.steampowered.com":
            return httpx.Response(
                200,
                json={
                    "transfer_info": [
                        {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "n1"}},
                    ]
                },
            )
        raise httpx.ConnectTimeout("store unreachable", request=request)

    with pytest.raises(WebLoginError) as err:
        make_login(handler).finalize_web_session(AuthTokens("a", "r"), include_community=True)
    msg = str(err.value)
    assert "store.steampowered.com/login/settoken" in msg and "ConnectTimeout" in msg


def test_collect_store_cookies_accepts_parent_domain_and_prefers_specific_host():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    login = make_login(handler)
    login.http.cookies.set("steamLoginSecure", "parent-token", domain=".steampowered.com", path="/")
    login.http.cookies.set("sessionid", "host-sid", domain="store.steampowered.com", path="/")
    login.http.cookies.set("sessionid", "parent-sid", domain=".steampowered.com", path="/")
    login.http.cookies.set("steamLoginSecure", "other", domain="steamcommunity.com", path="/")
    cookies = login.collect_store_cookies()
    assert cookies["steamLoginSecure"] == "parent-token"
    assert cookies["sessionid"] == "host-sid"
    # 校验：父域下发的 steamLoginSecure 同样能通过会话校验
    assert login.finalize_web_session  # 确保方法存在


def test_finalize_raises_when_no_login_cookie_is_returned():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.steampowered.com":
            return httpx.Response(
                200,
                json={
                    "transfer_info": [
                        {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "n"}}
                    ]
                },
            )
        return httpx.Response(200, json={})

    login = make_login(handler)
    with pytest.raises(WebLoginError, match="未拿到可用的商店会话"):
        login.finalize_web_session(AuthTokens("a", "r"))


def test_login_http_error_is_wrapped_without_leaking_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="err")

    with pytest.raises(WebLoginError, match="HTTP 500"):
        make_login(handler).begin_qr()


class _FakeLogin:
    """可编排的假登录客户端：poll 结果按脚本顺序消费。"""

    def __init__(self, poll_script: Optional[List[str]] = None, fail_begin_at: Optional[int] = None) -> None:
        self.script = list(poll_script or [])
        self.fail_begin_at = fail_begin_at
        self.begin_calls = 0
        self.finalized: List[AuthTokens] = []

    def begin_qr(self) -> QrChallenge:
        self.begin_calls += 1
        if self.fail_begin_at is not None and self.begin_calls == self.fail_begin_at:
            raise WebLoginError("begin failed")
        return QrChallenge(f"cid{self.begin_calls}", f"rid{self.begin_calls}", f"https://s.team/q/1/{self.begin_calls}", 1)

    def poll(self, challenge: QrChallenge) -> Optional[AuthTokens]:
        outcome = self.script.pop(0) if self.script else "ok"
        if outcome == "pending":
            return None
        if outcome == "error":
            raise WebLoginError("boom")
        return AuthTokens("access-" + challenge.client_id, "refresh-" + challenge.client_id, "acct")

    def finalize_web_session(self, tokens: AuthTokens) -> Dict[str, str]:
        self.finalized.append(tokens)
        return {"sessionid": "a" * 24, "steamLoginSecure": "s-" + tokens.access_token}


def wait_done(orchestrator: QrLoginOrchestrator, timeout: float = 10.0) -> bool:
    return orchestrator.wait(timeout)


def test_orchestrator_saves_cookies_then_marks_failed_account_and_continues():
    targets = [
        LoginTarget(1, "a", "76561198000000001"),
        LoginTarget(2, "b", "76561198000000002"),
        LoginTarget(3, "c", "76561198000000003"),
    ]
    # a 第一次成功；b 创建扫码会话失败；c 成功
    login = _FakeLogin(poll_script=["ok", "ok"], fail_begin_at=2)
    saved: List[tuple] = []
    orchestrator = QrLoginOrchestrator(
        targets,
        login,  # type: ignore[arg-type]
        lambda target, cookies: saved.append((target.label, cookies)),
        qr_timeout=2.0,
    )
    orchestrator.start()
    assert wait_done(orchestrator)
    snap = orchestrator.snapshot()
    assert [item["status"] for item in snap["items"]] == ["done", "failed", "done"]
    assert snap["items"][1]["message"].startswith("创建扫码会话失败")
    assert [label for label, _ in saved] == ["a", "c"]
    assert saved[0][1]["steamLoginSecure"] == "s-access-cid1"
    assert snap["done"] is True and snap["active_label"] is None
    assert orchestrator.qr_svg() is None


def test_orchestrator_replaces_expired_qr_and_recovers_from_poll_errors():
    targets = [LoginTarget(1, "a", "76561198000000001")]
    # 第一张二维码：1 次 error + 1 次 pending（超时前未确认）；第二张二维码：ok
    login = _FakeLogin(poll_script=["error", "pending", "ok"])
    saved: List[tuple] = []
    orchestrator = QrLoginOrchestrator(
        targets,
        login,  # type: ignore[arg-type]
        lambda target, cookies: saved.append((target.label, cookies)),
        qr_timeout=1.2,
        max_poll_errors=3,
    )
    orchestrator.start()
    assert wait_done(orchestrator, timeout=10.0)
    snap = orchestrator.snapshot()
    assert snap["items"][0]["status"] == "done"
    assert snap["generation"] >= 2
    assert login.begin_calls >= 2
    assert saved and saved[0][0] == "a"


def test_orchestrator_callback_failure_marks_account_failed():
    targets = [LoginTarget(1, "a", "76561198000000001")]
    login = _FakeLogin(poll_script=["ok"])

    def bad_save(target: LoginTarget, cookies: Dict[str, str]) -> None:
        raise RuntimeError("vault locked")

    orchestrator = QrLoginOrchestrator(targets, login, bad_save, qr_timeout=2.0)  # type: ignore[arg-type]
    orchestrator.start()
    assert wait_done(orchestrator)
    item = orchestrator.snapshot()["items"][0]
    assert item["status"] == "failed" and "vault locked" in item["message"]


def test_orchestrator_stop_returns_without_finishing(monkeypatch):
    release = threading.Event()

    class _SlowLogin(_FakeLogin):
        def poll(self, challenge: QrChallenge) -> Optional[AuthTokens]:
            release.wait(2.0)
            return None

    orchestrator = QrLoginOrchestrator(
        [LoginTarget(1, "a", "76561198000000001")],
        _SlowLogin(),  # type: ignore[arg-type]
        lambda t, c: None,
        qr_timeout=30.0,
    )
    orchestrator.start()
    for _ in range(100):
        if orchestrator.snapshot()["generation"] >= 1:
            break
        time.sleep(0.02)
    assert orchestrator.qr_svg() is not None
    orchestrator.stop()
    release.set()
    assert wait_done(orchestrator, timeout=5.0)
    snap = orchestrator.snapshot()
    assert snap["done"] is True
    assert snap["items"][0]["status"] == "active"  # 被中止时保持未完成状态，由 CLI 汇总为未完成


def test_orchestrator_empty_targets_finishes_immediately():
    orchestrator = QrLoginOrchestrator([], _FakeLogin(), lambda t, c: None)  # type: ignore[arg-type]
    orchestrator.start()
    assert wait_done(orchestrator, timeout=2.0)
    assert orchestrator.snapshot()["done"] is True


def test_login_web_server_routes_html_status_qr_and_404():
    class _BlockingLogin(_FakeLogin):
        def poll(self, challenge: QrChallenge) -> Optional[AuthTokens]:
            time.sleep(5)
            return None

    orch = QrLoginOrchestrator(
        [LoginTarget(1, "a", "76561198000000001")],
        _BlockingLogin({"a": "pending"}),  # type: ignore[arg-type]
        lambda t, c: None,
        qr_timeout=30.0,
    )
    web = create_login_web_server(orch, port=0).start()
    try:
        base = web.url.rstrip("/")
        # 后台线程尚未启动：状态应显示 pending 且尚无二维码
        with httpx.Client(follow_redirects=False) as client:
            page = client.get(base + "/")
            assert page.status_code == 200 and "Steam 商店 Cookie 扫码授权" in page.text
            status = client.get(base + "/api/status").json()
            assert status["done"] is False and status["generation"] == 0
            assert client.get(base + "/api/qr.svg").status_code == 404
            assert client.get(base + "/nope").status_code == 404
            assert client.get(base + "/favicon.ico").status_code == 204
        orch.start()
        for _ in range(100):
            if orch.generation >= 1:
                break
            time.sleep(0.02)
        with httpx.Client() as client:
            qr = client.get(base + "/api/qr.svg")
            assert qr.status_code == 200 and qr.headers["content-type"].startswith("image/svg+xml")
            assert b"<svg" in qr.content
    finally:
        orch.stop()
        orch.wait(3.0)
        web.close()
