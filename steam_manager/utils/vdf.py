"""VDF 解析与序列化（Steam 客户端配置文件读写基础）。

为什么自己写：Steam 配置文件没有官方库，第三方 ``vdf`` 包对嵌套/空块/转义的行为
不完全一致，而本工具只需要处理账密无关的少数字段，自己实现便于精确控制
“写回时不破坏其他字段结构”。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union

VdfValue = Union[str, Dict[str, Any]]
Token = Tuple[str, str]  # (kind, value)，kind ∈ {STR, LBRACE, RBRACE}


class VdfParseError(ValueError):
    """VDF 文本格式错误。"""


def _tokenize(text: str) -> List[Token]:
    """把 VDF 文本切分为 token 流。

    转义规则与 Steam 一致：``\\"`` → ``"``、``\\\\`` → ``\\``、``\\n``/``\\t`` 还原为
    控制字符；其他 ``\\x``（如 Windows 路径 ``C:\\Program Files``）保留反斜杠，
    避免破坏路径类字段。
    """
    tokens: List[Token] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            # 行注释：跳到行尾
            newline = text.find("\n", i)
            i = n if newline == -1 else newline + 1
            continue
        if ch == "{":
            tokens.append(("LBRACE", "{"))
            i += 1
            continue
        if ch == "}":
            tokens.append(("RBRACE", "}"))
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: List[str] = []
            closed = False
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == '"':
                        buf.append('"')
                        i += 2
                        continue
                    if nxt == "\\":
                        buf.append("\\")
                        i += 2
                        continue
                    if nxt == "n":
                        buf.append("\n")
                        i += 2
                        continue
                    if nxt == "t":
                        buf.append("\t")
                        i += 2
                        continue
                    buf.append(c)
                    i += 1
                    continue
                if c == '"':
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise VdfParseError("存在未闭合的引号字符串")
            tokens.append(("STR", "".join(buf)))
            continue
        # 非引号裸 token（Steam 少数文件会省略引号）
        start = i
        while i < n and text[i] not in ' \t\r\n{}"':
            i += 1
        tokens.append(("STR", text[start:i]))
    return tokens


def _parse_block(tokens: List[Token], pos: int, depth: int) -> Tuple[Dict[str, Any], int]:
    """递归下降解析一个块，返回 (字典, 新位置)。"""
    result: Dict[str, Any] = {}
    n = len(tokens)
    while pos < n:
        kind, value = tokens[pos]
        if kind == "RBRACE":
            if depth == 0:
                raise VdfParseError("多余的 '}'")
            return result, pos + 1
        if kind != "STR":
            raise VdfParseError(f"期望键名，实际遇到 {value!r}")
        key = value
        pos += 1
        if pos >= n:
            raise VdfParseError(f"键 {key!r} 缺少值")
        next_kind, next_value = tokens[pos]
        if next_kind == "LBRACE":
            child, pos = _parse_block(tokens, pos + 1, depth + 1)
            result[key] = child
        elif next_kind == "STR":
            result[key] = next_value
            pos += 1
        else:
            raise VdfParseError(f"键 {key!r} 后出现意外的 '}}'")
    if depth > 0:
        raise VdfParseError("块未闭合（缺少 '}'）")
    return result, pos


def parse_vdf(text: str) -> Dict[str, Any]:
    """解析 VDF 文本为嵌套字典。

    Args:
        text: VDF 文本

    Returns:
        顶层键值字典（保留原始大小写与顺序）。

    Raises:
        VdfParseError: 语法错误。
    """
    tokens = _tokenize(text)
    if not tokens:
        return {}
    data, pos = _parse_block(tokens, 0, 0)
    if pos != len(tokens):  # pragma: no cover - _parse_block 已消费到末尾
        raise VdfParseError("VDF 末尾存在无法解析的内容")
    return data


def _escape(text: str) -> str:
    """转义 VDF 字符串值中的反斜杠、引号与控制字符。"""
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def _dump_block(data: Dict[str, Any], indent: int, lines: List[str]) -> None:
    """把字典按 Steam 风格（Tab 缩进）写入行列表。"""
    pad = "\t" * indent
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(f'{pad}"{_escape(str(key))}"')
            lines.append(f"{pad}{{")
            _dump_block(value, indent + 1, lines)
            lines.append(f"{pad}}}")
        else:
            lines.append(f'{pad}"{_escape(str(key))}"\t\t"{_escape(str(value))}"')


def dump_vdf(data: Dict[str, Any]) -> str:
    """把嵌套字典序列化为 VDF 文本（末尾带换行）。"""
    lines: List[str] = []
    _dump_block(data, 0, lines)
    return "\n".join(lines) + "\n"


def load_vdf(path: Union[str, Path]) -> Dict[str, Any]:
    """读取并解析 VDF 文件（UTF-8，容错 BOM）。

    Raises:
        FileNotFoundError: 文件不存在。
        VdfParseError: 语法错误。
    """
    text = Path(path).read_text(encoding="utf-8-sig")
    return parse_vdf(text)


def save_vdf(path: Union[str, Path], data: Dict[str, Any]) -> None:
    """原子写入 VDF 文件：先写同目录临时文件再 ``os.replace`` 替换。"""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(dump_vdf(data), encoding="utf-8")
    os.replace(tmp, path)


def get_ci(data: Dict[str, Any], key: str, default: Any = None) -> Any:
    """大小写不敏感地读取字典键（VDF 键名在 Steam 中不区分大小写）。"""
    if key in data:
        return data[key]
    lowered = key.lower()
    for k, v in data.items():
        if str(k).lower() == lowered:
            return v
    return default


def set_ci(data: Dict[str, Any], key: str, value: Any) -> None:
    """大小写不敏感地写入字典键：已存在不同大小写的同名键时复用原键名。"""
    lowered = key.lower()
    for k in list(data.keys()):
        if str(k).lower() == lowered:
            data[k] = value
            return
    data[key] = value
