"""Steam Guard TOTP 与凭据加密/会话 Cookie 解析测试。"""

from __future__ import annotations

import base64

import pytest

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.auth.session import (
    CookieFormatError,
    load_cookies_file,
    parse_cookie_string,
    parse_netscape_cookies,
)
from steam_manager.auth.steam_guard import (
    STEAM_ALPHABET,
    SteamGuardError,
    generate_twofactor_code,
    seconds_remaining,
    validate_shared_secret,
)
from steam_manager.auth.vault import Vault, VaultError

SECRET = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


# ---------------------------------------------------------------- Steam Guard
def test_totp_code_format_and_determinism():
    code1 = generate_twofactor_code(SECRET, timestamp=1_700_000_000)
    code2 = generate_twofactor_code(SECRET, timestamp=1_700_000_005)  # 同一 30 秒窗口（余 10 秒内）
    code3 = generate_twofactor_code(SECRET, timestamp=1_700_000_030)  # 下一个窗口
    assert code1 == code2
    assert code1 != code3
    assert len(code1) == 5
    assert all(ch in STEAM_ALPHABET for ch in code1)


def test_known_steam_totp_vector():
    # 独立用标准算法手算的向量：secret = base64("0123456789abcdef0123456789abcdef")，ts = 1_700_000_000
    code = generate_twofactor_code(SECRET, timestamp=1_700_000_000)
    assert code == _reference_totp(SECRET, 1_700_000_000)


def _reference_totp(secret_b64: str, timestamp: int) -> str:
    """测试内独立实现（不复用被测函数的分支），防止实现被整体写错。"""
    import hashlib
    import hmac
    import struct

    key = base64.b64decode(secret_b64)
    msg = struct.pack(">Q", timestamp // 30)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    start = digest[-1] & 0x0F
    number = int.from_bytes(digest[start : start + 4], "big") & 0x7FFFFFFF
    out = ""
    for _ in range(5):
        out += STEAM_ALPHABET[number % 26]
        number //= 26
    return out


def test_shared_secret_normalization_accepts_whitespace_and_missing_padding():
    stripped = SECRET.rstrip("=")
    assert generate_twofactor_code(f"  {stripped[:6]} {stripped[6:]}  ", timestamp=1_700_000_000) == generate_twofactor_code(
        SECRET, timestamp=1_700_000_000
    )


def test_web_api_key_is_rejected_as_shared_secret_with_clear_message():
    # 32 位十六进制是 Steam Web API Key，误填为 shared_secret 会静默生成错误令牌码
    with pytest.raises(SteamGuardError, match="Web API Key"):
        validate_shared_secret("5E00130D00170923AEC8E5D0D24337E4")


@pytest.mark.parametrize("bad", ["", "not base64!!!", "===="])
def test_invalid_shared_secret_raises(bad):
    with pytest.raises(SteamGuardError):
        validate_shared_secret(bad)


def test_seconds_remaining_bounds():
    assert 1 <= seconds_remaining(1_700_000_000) <= 30
    assert seconds_remaining(1_700_000_000) == 10  # 1700000000 % 30 == 20
    assert seconds_remaining(1_700_000_010) == 30  # 恰好整除 30 → 新窗口满 30 秒


# ---------------------------------------------------------------- Vault / secrets
def test_vault_roundtrip_and_persistence(tmp_path):
    key_path = tmp_path / "vault.key"
    vault = Vault(key_path)
    token = vault.encrypt("super-secret-password")
    assert token is not None and token != "super-secret-password"
    assert vault.encrypt(None) is None and vault.encrypt("") is None
    assert vault.decrypt(token) == "super-secret-password"
    assert vault.decrypt(None) is None

    # 重新加载同一 key 文件仍可解密
    assert Vault(key_path).decrypt(token) == "super-secret-password"
    assert key_path.exists()
    # 不同密钥无法解密
    with pytest.raises(VaultError):
        Vault(tmp_path / "other.key").decrypt(token)


def test_vault_respects_env_key(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    env_key = Fernet.generate_key().decode()
    monkeypatch.setenv("STEAM_MANAGER_VAULT_KEY", env_key)
    vault = Vault(tmp_path / "vault.key")
    token = vault.encrypt("hello")
    assert Vault(tmp_path / "vault.key").decrypt(token) == "hello"
    assert not (tmp_path / "vault.key").exists()  # 使用环境变量时不落盘密钥


def test_secrets_repository_encrypts_at_rest(tmp_path, repos, monkeypatch):
    monkeypatch.delenv("STEAM_MANAGER_VAULT_KEY", raising=False)
    vault = Vault(tmp_path / "vault.key")
    account = repos.accounts.add(label="main", steam_id64="76561198000000001", account_name="main_login")
    store = SecretsRepository(repos.accounts, vault)
    store.save(
        store.get(account.id).__class__(
            account_id=account.id,
            password="pw",
            shared_secret=SECRET,
            cookies={"sessionid": "sid", "steamLoginSecure": "gibberish"},
            web_api_key="KEY",
        )
    )
    row = repos.accounts.get_encrypted_secrets(account.id)
    assert row is not None
    assert row.password_enc and "pw" != row.password_enc
    # 只断言“不是明文/不是明文 JSON”；不要用短子串（如 "pw"）判断密文，Base64 密文有小概率偶然包含它
    assert row.password_enc != "pw" and row.cookies_enc
    assert "sessionid" not in row.cookies_enc
    loaded = store.get(account.id)
    assert loaded.password == "pw"
    assert loaded.shared_secret == SECRET
    assert loaded.cookies == {"sessionid": "sid", "steamLoginSecure": "gibberish"}
    assert loaded.has_store_session()

    store.update(account.id, password=None, access_token="tok")
    updated = store.get(account.id)
    assert updated.password is None
    assert updated.access_token == "tok"
    assert updated.shared_secret == SECRET  # 未指定字段保持原值


def test_secrets_repository_accepts_writes_from_worker_thread(tmp_path, repos, monkeypatch):
    """扫码授权回调在后台线程写库，不能触发 SQLite 的跨线程限制。"""
    import threading

    monkeypatch.delenv("STEAM_MANAGER_VAULT_KEY", raising=False)
    vault = Vault(tmp_path / "vault.key")
    account = repos.accounts.add(label="main", steam_id64="76561198000000001", account_name="main_login")
    store = SecretsRepository(repos.accounts, vault)
    errors = []

    def worker():
        try:
            store.set_cookies(account.id, {"sessionid": "s" * 24, "steamLoginSecure": "sid||token"})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)
    assert not errors
    assert store.get(account.id).has_store_session()


# ---------------------------------------------------------------- Cookie 解析
def test_parse_cookie_string_formats_and_minimization():
    raw = "foo=bar; sessionid=123; steamLoginSecure=abc%7Cdef; steamCountry=CN%7Cxx; unrelated=1"
    cookies = parse_cookie_string(raw)
    assert cookies == {
        "sessionid": "123",
        "steamLoginSecure": "abc%7Cdef",
        "steamCountry": "CN%7Cxx",
    }

    as_json = '{"sessionid": "123", "steamLoginSecure": {"value": "xyz"}}'
    assert parse_cookie_string(as_json) == {"sessionid": "123", "steamLoginSecure": "xyz"}


def test_parse_cookie_string_missing_required_raises():
    with pytest.raises(CookieFormatError, match="sessionid"):
        parse_cookie_string("steamLoginSecure=abc")
    with pytest.raises(CookieFormatError, match="steamLoginSecure"):
        parse_cookie_string("sessionid=abc; foo=bar")
    with pytest.raises(CookieFormatError):
        parse_cookie_string("malformed-without-equals")


def test_netscape_cookie_file_and_plain_file(tmp_path):
    netscape = (
        "# Netscape HTTP Cookie File\n"
        ".steamcommunity.com\tTRUE\t/\tTRUE\t0\tsessionid\t123\n"
        "#HttpOnly_.store.steampowered.com\tTRUE\t/\tTRUE\t0\tsteamLoginSecure\tabc\n"
        ".example.com\tTRUE\t/\tFALSE\t0\tirrelevant\tx\n"
    )
    path = tmp_path / "cookies.txt"
    path.write_text(netscape, encoding="utf-8")
    assert load_cookies_file(path) == {"sessionid": "123", "steamLoginSecure": "abc"}
    assert parse_netscape_cookies(netscape) == {"sessionid": "123", "steamLoginSecure": "abc"}

    line = tmp_path / "cookies.json"
    line.write_text("sessionid=123; steamLoginSecure=abc", encoding="utf-8")
    assert load_cookies_file(line) == {"sessionid": "123", "steamLoginSecure": "abc"}

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(CookieFormatError):
        load_cookies_file(empty)


def test_database_shared_connection_is_thread_safe(tmp_path):
    """多线程共享同一 SQLite 连接并发读写：不得抛 InterfaceError 或偶发查不到已存在行。"""
    import threading

    from steam_manager.storage.dao import Repositories
    from steam_manager.storage.db import Database, now_iso

    db = Database(tmp_path / "concurrent.db")
    repos = Repositories(db)
    for i in range(3):
        repos.accounts.add(label=f"a{i}", steam_id64=f"7656119800000010{i}", account_name=f"a{i}")
    errors = []
    missing = []

    def reader():
        try:
            for _ in range(300):
                for i in (1, 2, 3):
                    if repos.accounts.get_by_id(i) is None:
                        missing.append(i)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def writer():
        try:
            for k in range(120):
                try:
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO audit_log(account_id, account_label, appid, action, result, detail, created_at) "
                            "VALUES(1, 'a0', 620, 'remove', 'ok', ?, ?)",
                            (str(k), now_iso()),
                        )
                        if k % 2:
                            raise RuntimeError("模拟失败回滚")
                except RuntimeError:
                    pass
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    db.close()
    assert not errors and not missing
