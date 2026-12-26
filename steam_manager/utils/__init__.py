"""通用工具：VDF（Valve Data Format）解析/序列化。

Steam 的 ``loginusers.vdf``、``localconfig.vdf`` 都是 VDF 文本。这里实现一个
覆盖 Steam 实际用法的子集：嵌套 ``"key" { ... }``、``"key" "value"``、``//`` 注释、
双引号字符串转义。解析结果为普通 ``dict``（保持插入顺序），值均为 ``str`` 或 ``dict``。
"""

from __future__ import annotations

from steam_manager.utils.vdf import (
    VdfParseError,
    dump_vdf,
    get_ci,
    load_vdf,
    parse_vdf,
    save_vdf,
    set_ci,
)

__all__ = [
    "VdfParseError",
    "dump_vdf",
    "get_ci",
    "load_vdf",
    "parse_vdf",
    "save_vdf",
    "set_ci",
]
