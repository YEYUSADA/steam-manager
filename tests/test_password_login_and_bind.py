"""账号密码 + 令牌登录协议（auth/password_login.py）与自动绑定（auth/account_binder.py）测试。

全部通过 httpx.MockTransport 模拟 Steam 官方接口，不接触真实账号与凭据。
"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from typer.testing import CliRunner

from steam_manager.auth.account_binder import AccountBinder, AccountBindError
from steam_manager.auth.password_login import (
    PasswordLoginError,
    SteamPasswordLogin,
    WalletInfo,
)
from steam_manager.cli.context import AppContext
from steam_manager.cli.main import app

SID = "76561198000000001"
API_KEY = "0123456789ABCDEF0123456789ABCDEF"
STORE_COOKIES = {"sessionid": "a" * 24, "steamLoginSecure": f"{SID}%7C%7Cjwt-store"}
COMMUNITY_COOKIES = {"sessionid": "b" * 24, "steamLoginSecure": f"{SID}%7C%7Cjwt-community"}


def _make_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


@pytest.fixture()
def rsa_keys():
    """生成测试用 RSA 密钥对，返回 (私钥, 公钥模十六进制, 公钥指数十六进制)。"""
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.public_key().public_numbers()
    return private, format(numbers.n, "x"), format(numbers.e, "x")


def _rsa_response(mod: str, exp: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"response": {"publickey_mod": mod, "publickey_exp": exp, "timestamp": "1700000000"}},
    )


def _finalize_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "steamID": SID,
            "transfer_info": [
                {
                    "url": "https://store.steampowered.com/login/settoken",
                    "params": {"nonce": "n1", "auth": "a1"},
                },
                {
                    "url": "https://steamcommunity.com/login/settoken",
                    "params": {"nonce": "n2", "auth": "a2"},
                },
            ],
        },
    )


def _set_token_response(host: str) -> httpx.Response:
    return httpx.Response(
        302,
        headers=[
            ("location", f"https://{host}/"),
            ("set-cookie", f"steamLoginSecure={SID}%7C%7Cjwt-{host}; Domain=.{host}; Path=/; HttpOnly"),
        ],
    )


# ---------------------------------------------------------------------- 协议层
def test_encrypt_password_uses_rsa_pkcs1v15(rsa_keys):
    private, mod, exp = rsa_keys
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path.endswith("/GetPasswordRSAPublicKey/v1/")
        assert request.url.params["account_name"] == "alice"
        return _rsa_response(mod, exp)

    login = SteamPasswordLogin(_make_client(handler))
    encrypted_b64, timestamp = login.encrypt_password("alice", "P@ssw0rd!测试")
    assert timestamp == "1700000000"
    plaintext = private.decrypt(base64.b64decode(encrypted_b64), padding.PKCS1v15())
    assert plaintext.decode("utf-8") == "P@ssw0rd!测试"
    assert len(seen) == 1


def test_full_password_login_with_totp_finalizes_cookies_and_discovers_wallet_and_key(rsa_keys, monkeypatch):
    """完整链路：RSA → 密码会话 → 手机令牌 → 轮询 → 落地商店/社区 Cookie → 钱包与 API Key。"""
    private, mod, exp = rsa_keys
    monkeypatch.setattr("steam_manager.auth.password_login.generate_twofactor_code", lambda _s: "23456")
    calls: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        calls.append({"url": str(url), "method": request.method, "body": request.content.decode("utf-8", "replace")})
        if url.path.endswith("/GetPasswordRSAPublicKey/v1/"):
            return _rsa_response(mod, exp)
        if url.path.endswith("/BeginAuthSessionViaCredentials/v1/"):
            body = dict(httpx.QueryParams(request.content.decode()))
            assert body["account_name"] == "alice"
            assert body["website_id"] == "Store" and body["platform_type"] == "2"
            assert body["persistence"] == "1" and body["remember_login"] == "true"
            decrypted = private.decrypt(base64.b64decode(body["encrypted_password"]), padding.PKCS1v15())
            assert decrypted == b"correct-horse"
            assert body["encryption_timestamp"] == "1700000000"
            return httpx.Response(
                200,
                json={
                    "response": {
                        "client_id": "111",
                        "request_id": "req+/==",
                        "interval": 1,
                        "steamid": SID,
                        "allowed_confirmations": [{"confirmation_type": 3, "associated_message": ""}],
                    }
                },
            )
        if url.path.endswith("/UpdateAuthSessionWithSteamGuardCode/v1/"):
            body = dict(httpx.QueryParams(request.content.decode()))
            assert body["code"] == "23456" and body["code_type"] == "3" and body["steamid"] == SID
            return httpx.Response(200, headers={"x-eresult": "1"})
        if url.path.endswith("/PollAuthSessionStatus/v1/"):
            body = dict(httpx.QueryParams(request.content.decode()))
            assert body["client_id"] == "111" and body["request_id"] == "req+/=="
            return httpx.Response(
                200,
                json={
                    "response": {
                        "access_token": "access.jwt.value",
                        "refresh_token": "refresh.jwt.value",
                        "account_name": "alice",
                    }
                },
            )
        if url.path == "/jwt/finalizelogin":
            return _finalize_response()
        if url.host == "store.steampowered.com" and url.path == "/login/settoken":
            return _set_token_response("store.steampowered.com")
        if url.host == "steamcommunity.com" and url.path == "/login/settoken":
            return _set_token_response("steamcommunity.com")
        if url.host == "store.steampowered.com" and url.path == "/api/getfundwalletinfo/":
            return httpx.Response(
                200,
                json={
                    "success": 1,
                    "currency": "USD",
                    "country_code": "TR",
                    "user_wallet": {"amount": "1250", "currency": "USD"},
                },
            )
        if url.host == "steamcommunity.com" and url.path == "/dev/apikey":
            return httpx.Response(200, text=f"<html><body><p>Key: {API_KEY}</p></body></html>")
        raise AssertionError(f"unexpected request: {url}")

    login = SteamPasswordLogin(_make_client(handler))
    states: List[str] = []
    result = login.login(
        "alice",
        "correct-horse",
        shared_secret="AAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        on_state=states.append,
        timeout=5.0,
    )
    assert result.account_name == "alice" and result.steam_id64 == SID
    assert result.guard_type == "device"
    assert result.cookies["steamLoginSecure"].startswith(f"{SID}%7C%7C")
    assert result.community_cookies["steamLoginSecure"].startswith(f"{SID}%7C%7C")
    assert result.access_token == "access.jwt.value" and result.refresh_token == "refresh.jwt.value"
    assert any("手机令牌" in s for s in states)

    wallet = login.fetch_wallet_info()
    assert wallet == WalletInfo(country="tr", currency="USD", balance_minor=1250)
    assert login.fetch_web_api_key(result.community_cookies) == API_KEY
    # 敏感字段不得出现在任何请求 URL 中
    all_urls = " ".join(c["url"] for c in calls)
    assert "correct-horse" not in all_urls and "refresh.jwt.value" not in all_urls and "23456" not in all_urls


def test_invalid_password_and_wrong_guard_code_raise_clear_errors(rsa_keys):
    private, mod, exp = rsa_keys

    def bad_password(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetPasswordRSAPublicKey/v1/"):
            return _rsa_response(mod, exp)
        return httpx.Response(200, headers={"x-eresult": "5"}, json={})

    with pytest.raises(PasswordLoginError, match="账号或密码错误"):
        SteamPasswordLogin(_make_client(bad_password)).begin_session("alice", "wrong")

    def bad_code(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GetPasswordRSAPublicKey/v1/"):
            return _rsa_response(mod, exp)
        if request.url.path.endswith("/BeginAuthSessionViaCredentials/v1/"):
            return httpx.Response(
                200,
                json={"response": {"client_id": "1", "request_id": "r", "interval": 1, "steamid": SID,
                                   "allowed_confirmations": [{"confirmation_type": 3}]}},
            )
        return httpx.Response(200, headers={"x-eresult": "88"})

    login = SteamPasswordLogin(_make_client(bad_code))
    session = login.begin_session("alice", "ok")
    with pytest.raises(PasswordLoginError, match="Steam Guard 令牌错误"):
        login.submit_guard_code(session, "99999")


def test_email_code_provider_and_confirmation_polling(rsa_keys):
    private, mod, exp = rsa_keys
    polls = {"n": 0}
    submitted: List[Dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.path.endswith("/GetPasswordRSAPublicKey/v1/"):
            return _rsa_response(mod, exp)
        if url.path.endswith("/BeginAuthSessionViaCredentials/v1/"):
            return httpx.Response(
                200,
                json={
                    "response": {
                        "client_id": "2",
                        "request_id": "r2",
                        "interval": 1,
                        "steamid": SID,
                        "allowed_confirmations": [
                            {"confirmation_type": 2, "associated_message": "g***.com"},
                            {"confirmation_type": 4, "associated_message": ""},
                        ],
                    }
                },
            )
        if url.path.endswith("/UpdateAuthSessionWithSteamGuardCode/v1/"):
            submitted.append(dict(httpx.QueryParams(request.content.decode())))
            return httpx.Response(200, headers={"x-eresult": "1"})
        if url.path.endswith("/PollAuthSessionStatus/v1/"):
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(200, json={"response": {"had_remote_interaction": False}})
            return httpx.Response(
                200,
                json={"response": {"access_token": "a", "refresh_token": "r", "account_name": "alice"}},
            )
        raise AssertionError(f"unexpected request: {url}")

    login = SteamPasswordLogin(_make_client(handler))
    states: List[str] = []
    tokens = login.wait_for_tokens(
        login.begin_session("alice", "pw"),
        timeout=6.0,
        code_provider=lambda _s: "ABCDE",
        on_state=states.append,
    )
    assert tokens.access_token == "a" and tokens.refresh_token == "r"
    assert submitted[0]["code"] == "ABCDE" and submitted[0]["code_type"] == "2"
    assert any("邮箱验证码" in s for s in states)


def test_register_web_api_key_and_extract_variants():
    posts: List[Dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = request.content.decode("utf-8", "replace")
            posts.append({name: value for name, value in re.findall(r'name="(\w+)"\r?\n\r?\n([^\r\n]+)', body)})
            return httpx.Response(200, text=f"<html><body><p>Key: {API_KEY}</p></body></html>",
                                  headers={"set-cookie": "steamLoginSecure=x; Path=/"})
        return httpx.Response(200, text="<html><body>Key: " + API_KEY + "</body></html>")

    login = SteamPasswordLogin(_make_client(handler))
    assert login.register_web_api_key("my-domain.example", community_cookies=COMMUNITY_COOKIES) == API_KEY
    assert posts[0]["domain"] == "my-domain.example"
    assert posts[0]["agreeToTerms"] == "1" and posts[0]["sessionid"] == COMMUNITY_COOKIES["sessionid"]
    assert SteamPasswordLogin.extract_api_key("<h2>Access Denied</h2>") is None
    assert SteamPasswordLogin.extract_api_key(f'Key: {API_KEY.lower()}') == API_KEY


# ---------------------------------------------------------------------- 自动绑定
class _FakeLogin:
    """提供自动发现所需接口的假登录客户端。"""

    def __init__(self, wallet: Optional[WalletInfo] = None, api_key: Optional[str] = None) -> None:
        self.wallet = wallet
        self.api_key = api_key
        self.register_calls: List[str] = []
        self._web = type("_Web", (), {"collect_store_cookies": lambda self: {"steamCountry": "TR|abcd"}})()

    def fetch_wallet_info(self) -> Optional[WalletInfo]:
        return self.wallet

    def fetch_web_api_key(self, community_cookies=None) -> Optional[str]:
        return self.api_key

    def register_web_api_key(self, domain: str, *, community_cookies=None) -> Optional[str]:
        self.register_calls.append(domain)
        self.api_key = API_KEY
        return API_KEY


def _config_with_steam(tmp_path: Path, sample_loginusers: str) -> Path:
    steam_dir = tmp_path / "Steam"
    (steam_dir / "config").mkdir(parents=True, exist_ok=True)
    (steam_dir / "config" / "loginusers.vdf").write_text(sample_loginusers, encoding="utf-8")
    config_path = tmp_path / "data" / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(f"steam:\n  install_path: {steam_dir.as_posix()}\n", encoding="utf-8")
    return config_path


def test_binder_discovers_client_login_name_wallet_and_api_key_and_encrypts_secrets(tmp_path, sample_loginusers):
    config_path = _config_with_steam(tmp_path, sample_loginusers)
    ctx = AppContext.create(config_path)
    account = ctx.repos.accounts.add(label="alt", steam_id64=SID)
    fake = _FakeLogin(wallet=WalletInfo(country="tr", currency="USD", balance_minor=500), api_key=API_KEY)
    profile = AccountBinder(ctx, fake).bind(
        account.id,
        steam_id64=SID,
        account_name_hint="login_from_steam",
        cookies=STORE_COOKIES,
        access_token="access-token",
        password="secret-password",
        auto_bind=True,
        create_api_key=True,
    )
    updated = ctx.repos.accounts.get_by_id(account.id)
    secrets = ctx.secrets.get(account.id)
    assert updated is not None and updated.account_name == "main_login" and updated.persona_name == "Main"
    assert updated.wallet_country == "tr" and updated.wallet_currency == "USD"
    assert secrets.cookies == STORE_COOKIES and secrets.web_api_key == API_KEY
    assert secrets.access_token == "access-token" and secrets.password == "secret-password"
    assert profile.has_web_api_key is True and profile.api_key_created is False
    assert profile.has_cookie is True and fake.register_calls == []
    public = json.dumps(profile.public_dict(), ensure_ascii=False)
    for secret in ("secret-password", API_KEY, "access-token", "jwt-store"):
        assert secret not in public
    ctx.close()


def test_binder_creates_api_key_only_when_authorized_and_rejects_steamid_mismatch(tmp_path, sample_loginusers):
    config_path = _config_with_steam(tmp_path, sample_loginusers)
    ctx = AppContext.create(config_path)
    account = ctx.repos.accounts.add(label="alt", steam_id64=SID)
    fake = _FakeLogin(wallet=None, api_key=None)
    profile = AccountBinder(ctx, fake).bind(
        account.id,
        cookies=STORE_COOKIES,
        auto_bind=True,
        create_api_key=True,
        api_key_domain="local.test",
    )
    assert fake.register_calls == ["local.test"]
    assert profile.has_web_api_key is True and profile.api_key_created is True
    assert profile.wallet_country == "tr"  # 从 steamCountry Cookie 兜底
    assert any("钱包信息接口" in w for w in profile.warnings)
    with pytest.raises(AccountBindError, match="不一致"):
        AccountBinder(ctx, fake).bind(account.id, steam_id64="76561198000000009", cookies=STORE_COOKIES)
    ctx.close()


def _fake_login_result() -> Any:
    from steam_manager.auth.password_login import PasswordLoginResult

    return PasswordLoginResult(
        account_name="alice",
        steam_id64=SID,
        cookies=STORE_COOKIES,
        community_cookies=COMMUNITY_COOKIES,
        access_token="access-token",
        refresh_token="refresh-token",
        guard_type="device",
    )


def test_cli_login_password_and_auto_bind(tmp_path, sample_loginusers, monkeypatch):
    config_path = _config_with_steam(tmp_path, sample_loginusers)
    monkeypatch.setattr("steam_manager.cli.account_cmds.SteamPasswordLogin.login", lambda *a, **kw: _fake_login_result())
    monkeypatch.setattr(_FakeLogin, "fetch_wallet_info", lambda self: WalletInfo("tr", "USD", 100))
    monkeypatch.setattr(_FakeLogin, "fetch_web_api_key", lambda self, community_cookies=None: API_KEY)
    monkeypatch.setattr("steam_manager.cli.account_cmds.AccountBinder", lambda ctx, login=None: AccountBinder(ctx, _FakeLogin()))
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "--config", str(config_path),
            "account", "login-password",
            "--label", "alt",
            "--account-name", "alice",
            "--password", "pw-hidden",
            "--auto-bind",
            "--create-api-key",
            "--save-password",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "main_login" in result.output and "TR / USD" in result.output and "已绑定" in result.output
    assert "pw-hidden" not in result.output and API_KEY not in result.output
    ctx = AppContext.create(config_path)
    account = ctx.repos.accounts.get_by_label("alt")
    assert account is not None and account.steam_id64 == SID and account.account_name == "main_login"
    assert account.wallet_country == "tr" and account.wallet_currency == "USD"
    secrets = ctx.secrets.get(account.id)
    assert secrets.has_store_session() and secrets.web_api_key == API_KEY and secrets.password == "pw-hidden"
    ctx.close()

    # account auto-bind 复用已保存 Cookie 重新绑定
    monkeypatch.setattr("steam_manager.cli.account_cmds.SteamPasswordLogin", lambda client: _FakeLogin())
    result2 = runner.invoke(app, ["--config", str(config_path), "account", "auto-bind", "alt"])
    assert result2.exit_code == 0, result2.output
    assert "自动绑定完成" in result2.output


def test_gui_password_login_and_auto_bind_endpoints(tmp_path, sample_loginusers, monkeypatch):
    """GUI 密码登录：等待验证码 → 提交 → 自动绑定；以及 auto-bind 接口。"""
    from steam_manager.gui.server import create_gui_server
    from tests.test_gui import http_json

    config_path = _config_with_steam(tmp_path, sample_loginusers)
    ctx = AppContext.create(config_path)
    ctx.repos.accounts.add(label="alt", steam_id64=SID)
    ctx.close()

    def fake_login(self, account_name, password, **kwargs):
        provider = kwargs.get("code_provider")
        on_state = kwargs.get("on_state")
        if on_state:
            on_state("需要 Steam Guard 手机令牌")
        if provider:
            code = provider(None)
            assert code == "23456"
        return _fake_login_result()

    monkeypatch.setattr("steam_manager.gui.server.SteamPasswordLogin.login", fake_login)
    monkeypatch.setattr("steam_manager.gui.server.AccountBinder", lambda ctx, login=None: AccountBinder(ctx, _FakeLogin()))
    srv = create_gui_server(config_path, host="127.0.0.1", port=0).start_background()
    try:
        status, st = http_json(srv, "/api/login/password/status")
        assert status == 200 and st["active"] is False and st["result"] is None

        status, err = http_json(srv, "/api/login/password", method="POST", body={"password": ""})
        assert status == 400 and "Steam 密码" in err["error"]
        status, err = http_json(srv, "/api/login/password", method="POST",
                                body={"account_name": "alice", "password": "pw", "shared_secret": "0123456789ABCDEF0123456789ABCDEF"})
        assert status == 400

        status, st = http_json(srv, "/api/login/password", method="POST",
                               body={"label": "alt", "account_name": "alice", "password": "pw", "auto_bind": True})
        assert status == 200 and st["active"] is True
        deadline = time.time() + 5
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if cur["needs_code"]:
                break
            time.sleep(0.05)
        assert cur["needs_code"] is True
        status, _st = http_json(srv, "/api/login/password/code", method="POST", body={"code": "23456"})
        assert status == 200
        deadline = time.time() + 5
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if not cur["active"]:
                break
            time.sleep(0.05)
        assert cur["error"] is None and cur["result"]["label"] == "alt"
        assert cur["result"]["account_name"] == "main_login"
        assert cur["result"]["wallet_country"] == "TR"
        raw = json.dumps(cur, ensure_ascii=False)
        assert "jwt-store" not in raw and API_KEY not in raw and "pw" not in raw

        # 已保存 Cookie 后可直接自动绑定；创建 API Key 必须用户填写域名
        status, err = http_json(srv, "/api/accounts/alt/auto-bind", method="POST", body={"create_api_key": True})
        assert status == 400 and "域名" in err["error"]
        status, bound = http_json(
            srv, "/api/accounts/alt/auto-bind", method="POST",
            body={"create_api_key": True, "api_key_domain": "steam-manager.local"},
        )
        assert status == 200 and bound["steam_id64"] == SID and bound["has_web_api_key"] is True
        assert bound["api_key_created"] is True
        status, err = http_json(srv, "/api/accounts/ghost/auto-bind", method="POST", body={})
        assert status == 404
    finally:
        srv.close()


def test_gui_login_reset_returns_to_empty_prompt(tmp_path, sample_loginusers, monkeypatch):
    config_path = _config_with_steam(tmp_path, sample_loginusers)
    from steam_manager.gui.server import create_gui_server
    from tests.test_gui import http_json

    srv = create_gui_server(config_path, host="127.0.0.1", port=0).start_background()

    def fail_login(self, *args, **kwargs):
        raise PasswordLoginError("密码错误（x-eresult=5）")

    monkeypatch.setattr(SteamPasswordLogin, "login", fail_login)
    try:
        status, _ = http_json(srv, "/api/login/password", method="POST", body={
            "label": "alt", "account_name": "alice", "password": "wrong-pw", "auto_bind": True
        })
        assert status == 200
        deadline = time.time() + 5
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if not cur["active"] and cur["error"]:
                break
            time.sleep(0.05)
        assert cur["error"] and cur["state"] == "登录失败"
        status, res = http_json(srv, "/api/login/reset", method="POST", body={})
        assert status == 200
        assert res["password"]["active"] is False and res["password"]["error"] is None
        assert res["password"]["result"] is None and res["password"]["state"] == ""
        assert res["qr"]["active"] is False and res["qr"]["error"] is None
    finally:
        srv.close()


def test_gui_static_includes_password_login_ui(tmp_path, sample_loginusers):
    config_path = _config_with_steam(tmp_path, sample_loginusers)
    from steam_manager.gui.server import create_gui_server
    from tests.test_gui import http_json

    srv = create_gui_server(config_path, host="127.0.0.1", port=0).start_background()
    try:
        status, js = http_json(srv, "/static/app.js")
        assert status == 200
        text = js.decode("utf-8")
        assert "账号密码登录" in text and "/api/login/password" in text
        # 极简密码登录：只需要登录名 + 密码，其余自动完成
        assert "passName" in text and "passPwd" in text and "passSavePwd" in text
        assert "记住密码" in text and "请牢记该账号的登录名与密码" in text
        assert "unifiedTabQr" in text and "unifiedTabPass" in text
        assert "passLabel" not in text and "passSecret" not in text and "passDomain" not in text
        # 两种登录方式互不串台：显式点了账号密码登录时不会因后台扫码会话而弹出二维码
        assert "if (want === 'password')" in text and "stopQrSilently" in text and "showQrStartError" in text
        status, css = http_json(srv, "/static/style.css")
        assert status == 200 and b".login-tabs" in css and b".login-remind" in css
    finally:
        srv.close()


def test_gui_password_login_with_saved_password(tmp_path, sample_loginusers, monkeypatch):
    """登录态过期后可用已保存的密码与 shared_secret 直接重新登录（无需扫码/重输密码）。"""
    from steam_manager.gui.server import create_gui_server
    from tests.test_gui import http_json

    config_path = _config_with_steam(tmp_path, sample_loginusers)
    ctx = AppContext.create(config_path)
    account = ctx.repos.accounts.add(label="alt", steam_id64=SID, account_name="alice")
    ctx.secrets.update(account.id, password="saved-pw", shared_secret="0123456789ABCDEF0123456789ABCDEF")
    ctx.close()

    captured: Dict[str, Any] = {}

    def fake_login(self, account_name, password, **kwargs):
        captured["password"] = password
        captured["shared_secret"] = kwargs.get("shared_secret")
        return _fake_login_result()

    monkeypatch.setattr("steam_manager.gui.server.SteamPasswordLogin.login", fake_login)
    monkeypatch.setattr(
        "steam_manager.gui.server.AccountBinder",
        lambda ctx, login=None: AccountBinder(ctx, _FakeLogin()),
    )
    srv = create_gui_server(config_path, host="127.0.0.1", port=0).start_background()
    try:
        # 空密码且不指定使用保存密码：仍要求输入
        status, err = http_json(srv, "/api/login/password", method="POST", body={"label": "alt"})
        assert status == 400 and "Steam 密码" in err["error"]
        # 使用保存密码必须指定账号别名
        status, err = http_json(srv, "/api/login/password", method="POST", body={"use_saved_password": True})
        assert status == 400 and "账号别名" in err["error"]

        status, st = http_json(
            srv,
            "/api/login/password",
            method="POST",
            body={"label": "alt", "use_saved_password": True, "auto_bind": True},
        )
        assert status == 200 and st["active"] is True
        deadline = time.time() + 5
        cur = st
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if not cur["active"]:
                break
            time.sleep(0.05)
        assert cur["error"] is None and cur["result"]["label"] == "alt"
        assert captured["password"] == "saved-pw"
        assert captured["shared_secret"] == "0123456789ABCDEF0123456789ABCDEF"

        # 未保存密码的账号：明确提示且失败
        ctx = AppContext.create(config_path)
        ctx.repos.accounts.add(label="nopw", steam_id64="76561198000000009")
        ctx.close()
        status, _ = http_json(
            srv,
            "/api/login/password",
            method="POST",
            body={"label": "nopw", "use_saved_password": True},
        )
        assert status == 200
        deadline = time.time() + 5
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if not cur["active"]:
                break
            time.sleep(0.05)
        assert cur["error"] and "尚未保存密码" in cur["error"]
    finally:
        srv.close()


def test_gui_password_login_shows_progress_in_job_queue(tmp_path, sample_loginusers, monkeypatch):
    """密码登录只提交账号名+密码：进度/结果同步到任务队列，且任务记录不包含密码。"""
    from steam_manager.gui.server import create_gui_server
    from tests.test_gui import http_json

    config_path = _config_with_steam(tmp_path, sample_loginusers)
    ctx = AppContext.create(config_path)
    ctx.repos.accounts.add(label="alt", steam_id64=SID)
    ctx.close()

    def fake_login(self, account_name, password, **kwargs):
        on_state = kwargs.get("on_state")
        if on_state:
            on_state("需要 Steam Guard 手机令牌")
        provider = kwargs.get("code_provider")
        assert provider is not None and provider(None) == "23456"
        return _fake_login_result()

    monkeypatch.setattr("steam_manager.gui.server.SteamPasswordLogin.login", fake_login)
    monkeypatch.setattr("steam_manager.gui.server.AccountBinder", lambda ctx, login=None: AccountBinder(ctx, _FakeLogin()))
    srv = create_gui_server(config_path, host="127.0.0.1", port=0).start_background()
    try:
        status, st = http_json(
            srv, "/api/login/password", method="POST",
            body={"account_name": "alice", "password": "pw-secret", "save_password": True},
        )
        assert status == 200 and st["active"] is True and st["job_id"]
        deadline = time.time() + 5
        cur = st
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if cur["needs_code"]:
                break
            time.sleep(0.05)
        assert cur["needs_code"] is True
        http_json(srv, "/api/login/password/code", method="POST", body={"code": "23456"})
        deadline = time.time() + 5
        while time.time() < deadline:
            _, cur = http_json(srv, "/api/login/password/status")
            if not cur["active"]:
                break
            time.sleep(0.05)
        assert cur["error"] is None and cur["result"]["label"] == "alt"

        status, job = http_json(srv, f"/api/jobs/{st['job_id']}")
        assert status == 200 and job["kind"] == "password-login" and job["status"] == "success"
        assert job["progress"] == 100
        joined = "\n".join(line["text"] for line in job["lines"]) + json.dumps(job["result"], ensure_ascii=False)
        assert "pw-secret" not in joined and "23456" not in joined
        assert "请牢记该账号的登录名与密码" in job["result"]["message"]
        assert any("Steam Guard" in line["text"] for line in job["lines"])
    finally:
        srv.close()


# ---------------------------------------------------------------------- v0.7.7：登录网络容错
def test_password_login_retries_transient_read_error_on_rsa_key(rsa_keys, monkeypatch):
    """获取 RSA 公钥遇到瞬时的 ReadError（连接被重置）会自动重试，而不是直接失败。"""
    _private, mod, exp = rsa_keys
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert "GetPasswordRSAPublicKey" in str(request.url)
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadError("connection reset", request=request)
        return _rsa_response(mod, exp)

    monkeypatch.setattr("steam_manager.auth.password_login.time.sleep", lambda _s: None)
    login = SteamPasswordLogin(_make_client(handler))
    encrypted_b64, timestamp = login.encrypt_password("alice", "pw")
    assert calls["n"] == 3 and timestamp == "1700000000" and encrypted_b64


def test_password_login_network_failure_gives_proxy_hint(rsa_keys, monkeypatch):
    """RSA 公钥请求连续失败时，报错里明确提示检查代理（api.steampowered.com 需代理）。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadError("connection reset by peer", request=request)

    monkeypatch.setattr("steam_manager.auth.password_login.time.sleep", lambda _s: None)
    login = SteamPasswordLogin(_make_client(handler))
    with pytest.raises(PasswordLoginError) as err:
        login.encrypt_password("alice", "pw")
    msg = str(err.value)
    assert calls["n"] == 3
    assert "获取 Steam RSA 公钥失败" in msg and "ReadError" in msg
    assert "api.steampowered.com" in msg and "系统代理" in msg and "HTTP 代理" in msg


def test_qr_login_retries_transient_network_error(rsa_keys, monkeypatch):
    """扫码登录的认证接口同样对瞬时网络错误重试，连续失败时给出代理提示。"""
    from steam_manager.auth.web_login import SteamWebLogin, WebLoginError

    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadError("reset", request=request)
        return httpx.Response(
            200,
            json={
                "response": {
                    "client_id": "cid", "request_id": "rid",
                    "challenge_url": "https://s.team/q/1", "interval": 5,
                }
            },
        )

    monkeypatch.setattr("steam_manager.auth.web_login.time.sleep", lambda _s: None)
    web = SteamWebLogin(_make_client(flaky))
    challenge = web.begin_qr()
    assert calls["n"] == 2 and challenge.client_id == "cid"

    def always_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset", request=request)

    with pytest.raises(WebLoginError) as err:
        SteamWebLogin(_make_client(always_fail)).begin_qr()
    assert "api.steampowered.com" in str(err.value) and "系统代理" in str(err.value)


def test_password_login_succeeds_when_community_unreachable(rsa_keys, monkeypatch):
    """社区域（steamcommunity.com）超时的网络/加速器环境：密码登录仍应成功保存商店 Cookie。"""
    _private, mod, exp = rsa_keys
    monkeypatch.setattr("steam_manager.auth.password_login.time.sleep", lambda _s: None)
    monkeypatch.setattr("steam_manager.auth.web_login.time.sleep", lambda _s: None)
    seen_hosts: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        seen_hosts.append(url.host)
        if url.path.endswith("/GetPasswordRSAPublicKey/v1/"):
            return _rsa_response(mod, exp)
        if url.path.endswith("/BeginAuthSessionViaCredentials/v1/"):
            return httpx.Response(
                200,
                json={
                    "response": {
                        "client_id": "cid",
                        "request_id": "rid",
                        "steamid": SID,
                        "interval": 5,
                        "allowed_confirmations": [{"confirmation_type": 3, "associated_message": ""}],
                    }
                },
            )
        if url.path.endswith("/UpdateAuthSessionWithSteamGuardCode/v1/"):
            return httpx.Response(200, json={})
        if url.path.endswith("/PollAuthSessionStatus/v1/"):
            return httpx.Response(
                200,
                json={"response": {"access_token": "a.b.c", "refresh_token": "r.b.c", "account_name": "alice"}},
            )
        if url.path == "/jwt/finalizelogin":
            return _finalize_response()
        if url.host == "store.steampowered.com" and url.path == "/login/settoken":
            return _set_token_response("store.steampowered.com")
        if url.host == "steamcommunity.com":
            raise httpx.ConnectTimeout("community blocked", request=request)
        raise AssertionError(f"unexpected request: {url}")

    login = SteamPasswordLogin(_make_client(handler))
    result = login.login("alice", "pw", shared_secret="AAAAAAAAAAAAAAAAAAAAAAAAAAA=", timeout=5.0)
    assert result.cookies.get("steamLoginSecure")
    assert result.cookies["steamLoginSecure"].startswith(f"{SID}%7C%7C")
    assert result.community_cookies == {}
    assert login._web.last_community_error and "steamcommunity.com" in login._web.last_community_error
    # 没有社区域登录态时直接跳过 Web API Key 读取（不再请求社区，也不会白等超时）
    before = len(seen_hosts)
    assert login.fetch_web_api_key(result.community_cookies) is None
    assert len(seen_hosts) == before
