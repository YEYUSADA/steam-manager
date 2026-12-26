"""Steam 商店会话 Cookie 的解析与校验。

愿望单增删接口（``/api/addtowishlist``、``/api/removefromwishlist``）需要登录态：
至少包含 ``sessionid`` 以及 ``steamLoginSecure``（或 ``steamRememberLogin``）。
Cookie 来源可以是浏览器导出的 JSON、``key=value; key2=value2`` 字符串，
或 Netscape 格式的 ``cookies.txt``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Mapping


class CookieFormatError(ValueError):
    """Cookie 输入无法解析。"""


def minimal_cookie_dict(cookies: Mapping[str, str]) -> Dict[str, str]:
    """只保留调用 Steam 商店接口真正需要的 Cookie，减少敏感信息落库范围。

    除必需键外，保留所有 ``steam*`` 前缀的 Cookie（不同登录方式键名略有差异）。
    """
    keep: Dict[str, str] = {}
    for key, value in cookies.items():
        name = key.strip()
        if not name or value is None:
            continue
        if name in {"sessionid", "steamLoginSecure", "steamRememberLogin", "steamCountry"}:
            keep[name] = str(value).strip()
        elif name.startswith("steam"):
            keep[name] = str(value).strip()
    return keep


def validate_session_cookies(cookies: Mapping[str, str]) -> None:
    """校验 Cookie 是否满足愿望单写操作的最低要求。

    Args:
        cookies: Cookie 字典

    Raises:
        CookieFormatError: 缺少 sessionid 或登录态 Cookie。
    """
    if not cookies.get("sessionid"):
        raise CookieFormatError("Cookie 缺少 sessionid")
    if not (cookies.get("steamLoginSecure") or cookies.get("steamRememberLogin")):
        raise CookieFormatError("Cookie 缺少 steamLoginSecure / steamRememberLogin（未登录态）")


def parse_cookie_string(raw: str) -> Dict[str, str]:
    """解析 ``key=value; key2=value2`` 或 JSON 字符串。

    Args:
        raw: Cookie 文本

    Returns:
        规范化后的最小 Cookie 字典。

    Raises:
        CookieFormatError: 无法解析或缺少必需键。
    """
    text = raw.strip()
    if not text:
        raise CookieFormatError("Cookie 为空")
    cookies: Dict[str, str] = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CookieFormatError("Cookie JSON 解析失败") from exc
        if not isinstance(data, dict):
            raise CookieFormatError("Cookie JSON 必须是对象")
        for key, value in data.items():
            if isinstance(value, dict) and "value" in value:  # 兼容浏览器扩展导出的 {name:{value:...}}
                value = value["value"]
            cookies[str(key)] = str(value)
    else:
        for chunk in text.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "=" not in chunk:
                raise CookieFormatError(f"Cookie 片段缺少 '=': {chunk[:20]}")
            key, value = chunk.split("=", 1)
            cookies[key.strip()] = value.strip()
    result = minimal_cookie_dict(cookies)
    validate_session_cookies(result)
    return result


def parse_netscape_cookies(text: str) -> Dict[str, str]:
    """解析 Netscape ``cookies.txt`` 格式（浏览器扩展导出）。

    每行 7 个制表符分隔字段：domain, flag, path, secure, expiry, name, value；
    ``#HttpOnly_`` 前缀会被忽略。
    """
    cookies: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        line = line.replace("#HttpOnly_", "", 1)
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        cookies[parts[5].strip()] = parts[6].strip()
    result = minimal_cookie_dict(cookies)
    validate_session_cookies(result)
    return result


def load_cookies_file(path: Path) -> Dict[str, str]:
    """从文件加载 Cookie，自动识别 JSON / Netscape / 单行字符串格式。

    Args:
        path: Cookie 文件路径

    Returns:
        最小 Cookie 字典。

    Raises:
        FileNotFoundError: 文件不存在。
        CookieFormatError: 内容无法识别或缺少必需 Cookie。
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        raise CookieFormatError(f"Cookie 文件为空: {path}")
    if stripped.startswith("{") or stripped.startswith('"'):
        return parse_cookie_string(stripped)
    if "\t" in stripped:
        return parse_netscape_cookies(text)
    # 多行 key=value 形式：合并为一行再解析
    joined = "; ".join(line.strip() for line in stripped.splitlines() if line.strip())
    return parse_cookie_string(joined)
