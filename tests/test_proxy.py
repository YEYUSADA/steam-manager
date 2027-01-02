"""代理解析（配置 → 环境变量 → Windows 系统代理）与登录网络容错测试。"""

from __future__ import annotations

from steam_manager.steam_api import proxy as proxy_mod
from steam_manager.steam_api.proxy import (
    SOURCE_CONFIG,
    SOURCE_ENV,
    SOURCE_NONE,
    SOURCE_SYSTEM,
    normalize_proxy,
    parse_windows_proxy_server,
    resolve_proxy,
    resolve_proxy_info,
)


def test_parse_windows_proxy_server_variants():
    """注册表 ProxyServer 的两种格式（单地址 / 按协议区分）都能解析为代理 URL。"""
    assert parse_windows_proxy_server("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert parse_windows_proxy_server("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert (
        parse_windows_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7891;ftp=127.0.0.1:7892")
        == "http://127.0.0.1:7891"
    )
    assert parse_windows_proxy_server("socks=127.0.0.1:7891") == "socks5://127.0.0.1:7891"
    assert parse_windows_proxy_server("") is None
    assert parse_windows_proxy_server(";;;") is None
    assert normalize_proxy("  127.0.0.1:7890  ") == "http://127.0.0.1:7890"


def test_resolve_proxy_priority_config_env_system(monkeypatch):
    """优先级：显式配置 http.proxy > 环境变量 > Windows 系统代理 > 直连。"""
    monkeypatch.setattr(proxy_mod, "read_env_proxy", lambda: (None, ""))
    monkeypatch.setattr(proxy_mod, "read_windows_system_proxy", lambda: "http://127.0.0.1:7890")

    # 显式配置最优先
    assert resolve_proxy_info({"http.proxy": "127.0.0.1:8888"}) == ("http://127.0.0.1:8888", SOURCE_CONFIG)
    # 未配置时自动读取 Windows 系统代理（Clash / v2rayN 开启「系统代理」即可，无需手填）
    assert resolve_proxy_info({"http.proxy": ""}) == ("http://127.0.0.1:7890", SOURCE_SYSTEM)
    assert resolve_proxy({"http.proxy": "   "}) == "http://127.0.0.1:7890"
    assert resolve_proxy(None) == "http://127.0.0.1:7890"

    # 环境变量优先于系统代理
    monkeypatch.setattr(proxy_mod, "read_env_proxy", lambda: ("http://127.0.0.1:52853", "HTTPS_PROXY"))
    assert resolve_proxy_info({}) == ("http://127.0.0.1:52853", f"{SOURCE_ENV} HTTPS_PROXY")

    # 都没有 → 直连
    monkeypatch.setattr(proxy_mod, "read_env_proxy", lambda: (None, ""))
    monkeypatch.setattr(proxy_mod, "read_windows_system_proxy", lambda: None)
    assert resolve_proxy_info({}) == (None, SOURCE_NONE)


def test_network_hint_mentions_proxy_settings():
    hint = proxy_mod.network_hint()
    assert "api.steampowered.com" in hint and "系统代理" in hint and "http://127.0.0.1:7890" in hint


def test_app_context_uses_system_proxy_when_config_blank(tmp_path, monkeypatch):
    """配置未填 http.proxy 时，AppContext 的 HTTP 客户端自动使用 Windows 系统代理。"""
    from steam_manager.cli.context import AppContext
    from steam_manager.steam_api import proxy as proxy_mod2

    monkeypatch.setattr(proxy_mod2, "read_env_proxy", lambda: (None, ""))
    monkeypatch.setattr(proxy_mod2, "read_windows_system_proxy", lambda: "http://127.0.0.1:7899")
    ctx = AppContext.create(tmp_path / "data" / "config.yaml")
    try:
        # AppContext 内部持有解析后的代理，供凭证/登录/接口请求复用
        assert getattr(ctx, "_proxy", None) == "http://127.0.0.1:7899"
    finally:
        ctx.close()
