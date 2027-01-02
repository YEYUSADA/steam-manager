"""配置加载与持久化。

配置以 YAML 文件为唯一事实来源（默认 ``~/.steam-manager/config.yaml``），
数据库、备份、密钥、日志等运行时文件统一放在配置文件所在目录（data_dir）。
这样用户只需备份/迁移一个目录即可迁移全部状态。
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

APP_NAME = "steam-manager"
ENV_HOME = "STEAM_MANAGER_HOME"
ENV_CONFIG = "STEAM_MANAGER_CONFIG"

# 内置默认值：与 config.example.yaml 保持一致，缺省字段由 deep_merge 自动补齐
DEFAULT_CONFIG: Dict[str, Any] = {
    "steam": {
        "install_path": "",
        "exe_name": "steam.exe",
        "login_timeout_seconds": 60,
        "shutdown_timeout_seconds": 30,
        "poll_interval_seconds": 1.0,
    },
    "http": {
        "min_delay_seconds": 1.0,
        "max_delay_seconds": 2.0,
        "max_retries": 3,
        "backoff_base_seconds": 1.5,
        "timeout_seconds": 20.0,
        # 显式代理（如 http://127.0.0.1:7890）；留空则沿用 HTTP_PROXY/HTTPS_PROXY 环境变量或直连
        "proxy": "",
    },
    "wishlist": {
        "price_tolerance_cny": 1.00,
        "probe_missing_accounts": True,
        "price_batch_size": 40,
        "max_wishlist_pages": 20,
    },
    "exchange": {
        "base_currency": "CNY",
        # 真实市场汇率优先；steam_store 反推的是 Valve 区域定价比例而非市场汇率，仅作降级
        "providers": ["exchangerate_api", "steam_store"],
        "reference_appid": 620,
        "exchangerate_api_url": "https://open.er-api.com/v6/latest/CNY",
    },
    "family": {
        "groups": {},
        "manual_shared": {},
        "excluded_appids": [],
        "local_cache_candidates": [],
        "local_cache_keys": [
            "FamilySharedApps",
            "SharedLibraryApps",
            "FamilySharedAppIDs",
            "SharedApps",
        ],
    },
    "steam_api": {
        "web_api_key": "",
        "language": "schinese",
    },
    # SteamPY（steampy.com）第三方价格：实时拉取 CDK 最低价 / 代购价 / 余额购价（人民币）
    "steampy": {
        "enabled": True,
        "low_price_ratio": 0.70,
        # 低价 Key 参照价：cn=国区实际价格（默认）；lowest=所有地区账户最低价
        "baseline": "cn",
        # 0 表示实时查询，不使用价格缓存（仅缓存 Steam 购买选项列表）
        "cache_hours": 0,
        "sub_cache_days": 30,
        "delay_seconds": 0.25,
        # 并发查询线程数（首次同步对每个 AppID 各 1 次 Steam 商店页 + 多次 SteamPY）
        "max_workers": 4,
        # 开启开关后自动连续实时扫描的轮数与间隔（完成后自动停止，需手动重启）
        "live_rounds": 5,
        "live_interval_seconds": 60,
        # 可选 SteamPY 登录令牌（浏览器 localStorage 中的 accessToken）：
        # 配置后可在商店侧栏 / 愿望单详情展示当前在售 CDK 报价前 5 名（该接口需要登录）
        "access_token": "",
    },
}


def default_config_path() -> Path:
    """返回默认配置文件路径。

    Returns:
        优先使用环境变量 ``STEAM_MANAGER_CONFIG``；其次 ``STEAM_MANAGER_HOME``；
        最后 ``~/.steam-manager/config.yaml``。
    """
    env_cfg = os.environ.get(ENV_CONFIG)
    if env_cfg:
        return Path(env_cfg).expanduser()
    home = os.environ.get(ENV_HOME)
    base = Path(home).expanduser() if home else Path.home() / ".steam-manager"
    return base / "config.yaml"


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并两个字典，``override`` 优先，且不修改入参。

    Args:
        base: 基础字典（通常是默认配置）
        override: 用户配置

    Returns:
        合并后的新字典；两边都是 dict 时递归合并，否则直接覆盖。
    """
    result: Dict[str, Any] = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def parse_cli_value(raw: str) -> Any:
    """把 ``config set`` 的命令行文本解析为合适的 Python 类型。

    使用 YAML 字面量解析，因此 ``true``/``3``/``[620, 440]`` 会得到 bool/int/list，
    解析失败或为空时回退为原始字符串。
    """
    text = raw.strip()
    if text == "":
        return ""
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError:
        return raw
    # YAML 会把 "on"/"yes"/"2026-01-01" 解析为 bool/date，这里只接受常见标量类型
    if value is None or isinstance(value, (bool, int, float, str, list, dict)):
        return value
    return raw


class Config:
    """配置访问器：支持点路径读写并自动落盘。"""

    def __init__(self, path: Optional[Path] = None, data: Optional[Dict[str, Any]] = None) -> None:
        """初始化配置对象。

        Args:
            path: 配置文件路径，默认使用 :func:`default_config_path`
            data: 直接注入配置（测试用）；注入时不会读取磁盘
        """
        self.path: Path = Path(path).expanduser() if path else default_config_path()
        if data is not None:
            self._data = deep_merge(DEFAULT_CONFIG, data)
        else:
            self._data = self._load_from_disk()

    def _load_from_disk(self) -> Dict[str, Any]:
        """从磁盘加载 YAML 并与默认值合并；文件不存在时返回默认配置副本。"""
        if not self.path.exists():
            return copy.deepcopy(DEFAULT_CONFIG)
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"配置文件格式错误（顶层必须是映射）: {self.path}")
        return deep_merge(DEFAULT_CONFIG, raw)

    # ------------------------------------------------------------------ 读写
    @property
    def data(self) -> Dict[str, Any]:
        """返回配置的只读视图（实际为内部字典，调用方不要原地修改）。"""
        return self._data

    def get(self, dotted_key: str, default: Any = None) -> Any:
        """按点路径读取配置。

        Args:
            dotted_key: 形如 ``http.max_retries`` 的路径
            default: 不存在时返回的默认值

        Returns:
            配置值或 ``default``。
        """
        node: Any = self._data
        for part in dotted_key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node

    def set(self, dotted_key: str, value: Any, *, save: bool = True) -> None:
        """按点路径写入配置并默认立即保存。

        Args:
            dotted_key: 形如 ``steam.install_path`` 的路径，中间层不存在会自动创建
            value: 新值
            save: 是否立即写回 YAML 文件
        """
        parts = dotted_key.split(".")
        node = self._data
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[parts[-1]] = value
        if save:
            self.save()

    def reload(self) -> None:
        """丢弃内存修改，重新从磁盘读取。"""
        self._data = self._load_from_disk()

    def save(self) -> None:
        """原子写回 YAML 文件（先写临时文件再替换，避免写一半损坏配置）。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            yaml.safe_dump(self._data, allow_unicode=True, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    # ------------------------------------------------------------------ 路径
    @property
    def data_dir(self) -> Path:
        """运行时数据目录（配置文件所在目录）。"""
        return self.path.parent

    @property
    def db_path(self) -> Path:
        """SQLite 数据库文件路径。"""
        return self.data_dir / "steam_manager.db"

    @property
    def vault_path(self) -> Path:
        """Fernet 密钥文件路径（用于加密账号凭据）。"""
        return self.data_dir / "vault.key"

    @property
    def backup_dir(self) -> Path:
        """loginusers.vdf 等本地文件的备份目录。"""
        return self.data_dir / "backups"

    @property
    def log_dir(self) -> Path:
        """日志目录。"""
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        """确保运行时目录存在。"""
        for directory in (self.data_dir, self.backup_dir, self.log_dir):
            directory.mkdir(parents=True, exist_ok=True)
