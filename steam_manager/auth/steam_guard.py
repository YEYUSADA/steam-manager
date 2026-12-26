"""Steam Guard 令牌算法（与 steam-totp 等价，无第三方依赖）。

Steam 的 TOTP 与 RFC 6238 的差异只在“动态截断后如何映射为字符”：
HMAC-SHA1 → 动态截断得到 31 位整数 → 按 Steam 自定义字母表连续取模 5 次。
时间步长同样为 30 秒，密钥为 base64 编码的 shared_secret。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import struct
import time
from typing import Optional

# Steam 令牌字母表：剔除了易混淆的 0/O、1/I/L、U 等字符
STEAM_ALPHABET = "23456789BCDFGHJKMNPQRTVWXY"
CODE_LENGTH = 5
TIME_STEP_SECONDS = 30
_HEX_ONLY_RE = re.compile(r"^[0-9A-Fa-f]+$")
HEX_SECRET_MIN_LENGTH = 32  # 至少 16 字节才按“十六进制密钥”识别


class SteamGuardError(ValueError):
    """shared_secret 非法或无法生成令牌。"""


def normalize_shared_secret(shared_secret: str) -> str:
    """清理用户粘贴的 shared_secret（去空白、统一为 base64、补齐 padding）。

    Steam Guard 的 ``shared_secret`` 是 maFile 中的 base64 字符串（通常 28 个字符，
    可缺省末尾 ``=``）。注意：32 位十六进制字符串是 **Steam Web API Key**，不是
    shared_secret；若误填会生成错误的令牌码，因此这里显式拒绝并给出提示。

    Args:
        shared_secret: ``maFiles`` 中复制的 base64 密钥

    Returns:
        规范化的 base64 字符串。

    Raises:
        SteamGuardError: 看起来是 Web API Key、不是合法 base64，或解码后为空。
    """
    compact = "".join(shared_secret.split())
    if len(compact) >= HEX_SECRET_MIN_LENGTH and len(compact) % 2 == 0 and _HEX_ONLY_RE.match(compact):
        raise SteamGuardError(
            "shared_secret 看起来是 Steam Web API Key（32 位十六进制）；"
            "Web API Key 请用 --web-api-key 保存，shared_secret 应为 maFile 中的 base64 字符串"
        )
    # 允许 URL-safe 字符并补齐 padding，方便直接粘贴
    secret = compact.replace("-", "+").replace("_", "/")
    padding = (-len(secret)) % 4
    secret += "=" * padding
    try:
        raw = base64.b64decode(secret, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SteamGuardError("shared_secret 不是合法的 base64 字符串") from exc
    if not raw:
        raise SteamGuardError("shared_secret 解码后为空")
    return secret


def generate_twofactor_code(shared_secret: str, timestamp: Optional[float] = None) -> str:
    """生成 5 位 Steam Guard 令牌。

    Args:
        shared_secret: base64 编码的共享密钥
        timestamp: Unix 时间戳（秒），默认当前时间；测试时可注入固定值

    Returns:
        5 位大写令牌（字符集 ``23456789BCDFGHJKMNPQRTVWXY``）。

    Raises:
        SteamGuardError: 密钥非法。
    """
    secret = normalize_shared_secret(shared_secret)
    key = base64.b64decode(secret)
    ts = int(time.time() if timestamp is None else timestamp)
    counter = ts // TIME_STEP_SECONDS
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    # 动态截断：取最后一个字节低 4 位作为偏移，读取 4 字节并清掉符号位
    offset = digest[19] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    chars = []
    for _ in range(CODE_LENGTH):
        chars.append(STEAM_ALPHABET[value % len(STEAM_ALPHABET)])
        value //= len(STEAM_ALPHABET)
    return "".join(chars)


def seconds_remaining(timestamp: Optional[float] = None) -> int:
    """当前令牌距离过期还剩多少秒（1–30）。"""
    ts = int(time.time() if timestamp is None else timestamp)
    return TIME_STEP_SECONDS - (ts % TIME_STEP_SECONDS)


def validate_shared_secret(shared_secret: str) -> None:
    """校验 shared_secret 是否可用。

    Raises:
        SteamGuardError: 非法密钥。
    """
    normalize_shared_secret(shared_secret)
