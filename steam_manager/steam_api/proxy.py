"""访问 Steam 等外部服务时的代理地址解析。

优先级：应用配置 ``http.proxy`` → 环境变量（``HTTPS_PROXY`` / ``HTTP_PROXY`` /
``ALL_PROXY``）→ Windows 系统代理（注册表 ``ProxyEnable`` / ``ProxyServer``）。

很多用户使用 Clash / v2rayN 等代理软件的「系统代理」模式——它只写 Windows
注册表而不设置环境变量，而 ``httpx`` 默认只读取环境变量；不解析系统代理时，
登录流程访问 ``api.steampowered.com`` 会出现 ``ReadError`` / 连接被重置。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Optional, Tuple

# 解析来源（展示给用户，便于排查网络问题）
SOURCE_CONFIG = "配置项 http.proxy"
SOURCE_SYSTEM = "Windows 系统代理"
SOURCE_ENV = "环境变量代理"
SOURCE_NONE = "未使用代理（直连）"

_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


def normalize_proxy(raw: str) -> Optional[str]:
    """把用户填写的代理规范化为 httpx 可用的 URL（缺协议时补 ``http://``）。"""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    return text


def parse_windows_proxy_server(server: str) -> Optional[str]:
    """解析 Windows 注册表 ``ProxyServer`` 值为 httpx 代理 URL。

    Args:
        server: 注册表原值；可能是 ``127.0.0.1:7890``，也可能是按协议区分：
            ``http=127.0.0.1:7890;https=127.0.0.1:7890;socks=127.0.0.1:7891``。

    Returns:
        代理 URL；为空或无法解析时返回 None。
    """
    raw = (server or "").strip()
    if not raw:
        return None
    if "=" not in raw:
        # 单个代理地址必须含有效字符，避免 ";;;" 之类的脏值被当成地址
        return normalize_proxy(raw) if any(ch.isalnum() for ch in raw) else None
    items = {}
    for part in raw.split(";"):
        if "=" in part:
            key, _, value = part.partition("=")
            items[key.strip().lower()] = value.strip()
    for key in ("https", "http"):
        if items.get(key):
            return normalize_proxy(items[key])
    socks = items.get("socks")
    if socks:
        return socks if "://" in socks else "socks5://" + socks
    return None


def read_windows_system_proxy() -> Optional[str]:
    """读取当前用户 Windows 系统代理（仅当已启用且配置了地址时返回代理 URL）。"""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore
    except ImportError:  # pragma: no cover - 非 Windows 平台
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            try:
                enabled = bool(winreg.QueryValueEx(key, "ProxyEnable")[0])
            except OSError:
                return None
            if not enabled:
                return None
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
            except OSError:
                return None
    except OSError:
        return None
    return parse_windows_proxy_server(server)


def read_env_proxy() -> Tuple[Optional[str], str]:
    """读取环境变量代理，返回 ``(代理 URL 或 None, 命中的变量名)``。"""
    for name in _ENV_KEYS:
        value = str(os.environ.get(name) or "").strip()
        if value:
            return normalize_proxy(value), name
    return None, ""


def resolve_proxy_info(config: Any) -> Tuple[Optional[str], str]:
    """解析生效代理及其来源。

    Args:
        config: 应用配置对象（读取 ``http.proxy``）；可为 None。

    Returns:
        ``(代理 URL 或 None, 来源说明)``。
    """
    explicit = ""
    if config is not None:
        try:
            explicit = str(config.get("http.proxy", "") or "").strip()
        except Exception:  # noqa: BLE001 - 配置读取异常按未配置处理
            explicit = ""
    if explicit:
        return normalize_proxy(explicit), SOURCE_CONFIG
    env_value, env_name = read_env_proxy()
    if env_value:
        return env_value, f"{SOURCE_ENV} {env_name}"
    system = read_windows_system_proxy()
    if system:
        return system, SOURCE_SYSTEM
    return None, SOURCE_NONE


def resolve_proxy(config: Any) -> Optional[str]:
    """解析生效代理 URL（配置 → 环境变量 → Windows 系统代理）。"""
    proxy, _source = resolve_proxy_info(config)
    return proxy


def network_hint(host: str = "api.steampowered.com") -> str:
    """网络连不上 Steam 接口时的可操作提示。"""
    return (
        f"网络无法连接 {host}（可能被当前网络屏蔽或代理未生效）："
        "请开启代理软件（Clash / v2rayN 等）并在「设置 → HTTP 代理」填写代理端口"
        "（如 http://127.0.0.1:7890），或开启代理软件的「系统代理」后重试"
    )
