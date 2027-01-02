"""从本机 Chromium 系浏览器 Local Storage 自动发现 SteamPY accessToken。

用户已在浏览器登录 steampy.com 时，其 ``accessToken`` 会保存在 Edge / Chrome / QQ 浏览器
用户目录的 ``Local Storage/leveldb`` 文件中。本模块只读扫描这些文件（不修改浏览器数据），
提取候选令牌并调用 SteamPY 的公开登录校验接口确认其有效性，**绝不把令牌写入日志或 API**。

设计要点：
- LevelDB 的 ``.ldb`` 文件带前缀压缩与压缩块，直接解析实现复杂且易受版本影响；
  因此采用「特征正则 + 在线校验」的稳健方案：先找出形如 ``accessToken<字节>32位十六进制``
  的候选，再用真实接口验证哪个令牌有效；
- 令牌只在内存中缓存 10 分钟，界面点「重新检测本地登录态」可强制刷新。
"""

from __future__ import annotations

import glob
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

STEAMPY_BASE = "https://steampy.com"
VERIFY_PATH = "/xboot/steamGame/getOne"
VERIFY_GAME_ID = "811661096296386560"  # 黑神话：悟空（仅用于确认令牌是否有效）

# LevelDB 中 accessToken 的键随后跟着长度/类型字节和十六进制值
_TOKEN_RE = re.compile(rb"accessToken.{0,16}?([0-9a-fA-F]{16,64})")

# Chromium 系浏览器默认用户目录（按用户实际使用概率排序）
_BROWSER_ROOTS = (
    ("Edge", "%LOCALAPPDATA%", r"Microsoft\Edge\User Data"),
    ("Chrome", "%LOCALAPPDATA%", r"Google\Chrome\User Data"),
    ("QQ 浏览器", "%LOCALAPPDATA%", r"Tencent\QQBrowser\User Data"),
    ("Chromium", "%LOCALAPPDATA%", r"Chromium\User Data"),
    ("360 浏览器", "%LOCALAPPDATA%", r"360Chrome\Chrome\User Data"),
)

_CACHE_TTL = 600.0
# 未找到/已失效时的短期负缓存：避免每次同步都全量重读浏览器 LevelDB 文件
_NEGATIVE_TTL = 60.0
_cache_lock = threading.Lock()
_cache: Tuple[float, Optional[str], str] = (0.0, None, "")


def _candidate_paths() -> List[Tuple[str, Path]]:
    """列出本机存在的浏览器 Local Storage/leveldb 文件（只读）。"""
    files: List[Tuple[str, Path]] = []
    for browser, env_key, relative in _BROWSER_ROOTS:
        base = Path(os.path.expandvars(env_key)) / relative
        if not base.is_dir():
            continue
        for path in glob.glob(str(base / "*" / "Local Storage" / "leveldb" / "*")):
            name = os.path.basename(path)
            if not os.path.isfile(path) or name in ("LOCK", "CURRENT", "LOG", "LOG.old") or "MANIFEST" in name:
                continue
            files.append((browser, Path(path)))
    return files


def _extract_candidates() -> List[str]:
    """从本地存储文件中提取去重后的候选令牌。"""
    seen: set[str] = set()
    out: List[str] = []
    for _browser, path in _candidate_paths():
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for match in _TOKEN_RE.finditer(data):
            token = match.group(1).decode("ascii")
            if token not in seen:
                seen.add(token)
                out.append(token)
                if len(out) >= 30:
                    return out
    return out


def _verify_token(token: str, *, proxy: Optional[str], timeout: float) -> bool:
    """用 SteamPY 登录接口校验候选令牌是否真实有效。"""
    try:
        with httpx.Client(
            timeout=timeout,
            proxy=proxy or None,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                ),
                "Accept": "application/json, text/plain, */*",
            },
            trust_env=proxy is None,
        ) as client:
            resp = client.get(
                f"{STEAMPY_BASE}{VERIFY_PATH}",
                params={"gameId": VERIFY_GAME_ID},
                headers={"accessToken": token},
            )
            if resp.status_code != 200:
                return False
            payload = resp.json()
            return bool(payload.get("success")) and payload.get("code") == 200
    except (httpx.HTTPError, ValueError):
        return False


def discover_browser_access_token(
    *,
    proxy: Optional[str] = None,
    timeout: float = 8.0,
    force: bool = False,
) -> Tuple[Optional[str], str]:
    """自动从本机浏览器读取并验证 SteamPY accessToken。

    Args:
        proxy: 显式 HTTP 代理；None 时沿用环境变量
        timeout: 单次校验超时秒数
        force: True 时忽略内存缓存强制重新检测

    Returns:
        ``(令牌或 None, 可读的来源/失败原因)``；调用方不得把令牌写入日志或返回前端。
    """
    global _cache
    with _cache_lock:
        cached_at, cached_token, cached_source = _cache
        age = time.monotonic() - cached_at
        if not force and cached_source:
            if cached_token and age < _CACHE_TTL:
                return cached_token, cached_source
            if not cached_token and age < _NEGATIVE_TTL:
                return None, cached_source

    candidates = _extract_candidates()
    if not candidates:
        reason = "本机浏览器未找到 SteamPY 登录态；请先用 Edge/Chrome 登录 steampy.com 后点「重新检测本地登录态」"
        with _cache_lock:
            _cache = (time.monotonic(), None, reason)
        return None, reason

    for token in candidates:
        if _verify_token(token, proxy=proxy, timeout=timeout):
            source = "已从本机浏览器 Local Storage 自动获取并验证（无需手动填写）"
            with _cache_lock:
                _cache = (time.monotonic(), token, source)
            logger.info("SteamPY 登录令牌自动获取成功（来源：本地浏览器存储）")
            return token, source

    reason = "本机找到候选令牌但均已失效；请先在浏览器重新登录 steampy.com，再点「重新检测本地登录态」"
    with _cache_lock:
        _cache = (time.monotonic(), None, reason)
    return None, reason


def get_access_token(
    config: object,
    *,
    proxy: Optional[str] = None,
    force: bool = False,
) -> Tuple[Optional[str], str]:
    """优先使用配置中的令牌，否则自动从本机浏览器获取。

    Args:
        config: 应用配置（读取 ``steampy.access_token``）
        proxy: 显式代理
        force: 强制重新检测本地浏览器登录态

    Returns:
        ``(令牌或 None, 来源说明)``。
    """
    configured = str(config.get("steampy.access_token", "") or "").strip() if config is not None else ""
    if configured:
        return configured, "来自配置文件中的 accessToken"
    return discover_browser_access_token(proxy=proxy, force=force)


def clear_access_token_cache() -> None:
    """清空内存中的令牌缓存。"""
    global _cache
    with _cache_lock:
        _cache = (0.0, None, "")
