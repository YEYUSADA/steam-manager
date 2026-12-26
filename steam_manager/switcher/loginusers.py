"""``loginusers.vdf`` 读写：备份、原子写入与回滚。

文件结构（Steam 客户端维护，新旧版本字段略有差异）::

    "users"
    {
        "7656119xxxxxxxxxx"
        {
            "AccountName"      "login_name"
            "PersonaName"      "nickname"
            "RememberPassword" "1"
            "MostRecent"       "1"      // 旧版客户端：当前/最近登录账号标记
            "AutoLogin"        "1"      // 2024+ 新版客户端：自动登录账号标记（与 MostRecent 互斥）
            "Timestamp"        "1712345678"   // 新版写作小写 "timestamp"，读取时不区分大小写
            "WantsOfflineMode" "0"
            "SkipOfflineModeWarning" "0"
        }
    }

2026 年实测新版 Steam 客户端不再写 ``MostRecent``，改用 ``AutoLogin=1`` 标记当前账号、
并用小写 ``timestamp`` 记录登录时间。因此：

* 读取“当前账号”时同时识别 ``MostRecent=1`` 与 ``AutoLogin=1``（按 timestamp 取最新）；
* 切换账号写入时两个标记一起改写，兼容新旧客户端；
* ``Timestamp`` 由 Steam 在真正登录成功时重写，作为“登录完成”的判定信号（见 launcher）。
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from steam_manager.utils.vdf import VdfParseError, get_ci, load_vdf, save_vdf, set_ci

logger = logging.getLogger(__name__)


class LoginUsersError(RuntimeError):
    """loginusers.vdf 读写失败（文件缺失、结构异常、账号不存在等）。"""


class LoginUsersManager:
    """loginusers.vdf 的安全读写门面。"""

    def __init__(self, path: Path, backup_dir: Path, keep_backups: int = 20) -> None:
        """初始化。

        Args:
            path: loginusers.vdf 路径
            backup_dir: 备份目录（位于工具数据目录下，不污染 Steam 目录）
            keep_backups: 最多保留的备份份数（超出后删除最旧的）
        """
        self.path = Path(path)
        self.backup_dir = Path(backup_dir)
        self.keep_backups = max(1, int(keep_backups))

    def exists(self) -> bool:
        """文件是否存在。"""
        return self.path.is_file()

    # ------------------------------------------------------------------ 读取
    def _load_document(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """读取并校验 VDF 文档，返回 (完整文档, users 节点)。

        Raises:
            LoginUsersError: 文件缺失、语法错误或缺少 users 节点。
        """
        if not self.path.is_file():
            raise LoginUsersError(f"loginusers.vdf 不存在：{self.path}")
        try:
            document = load_vdf(self.path)
        except (OSError, VdfParseError) as exc:
            raise LoginUsersError(f"读取 loginusers.vdf 失败：{exc}") from exc
        users = get_ci(document, "users")
        if not isinstance(users, dict):
            raise LoginUsersError("loginusers.vdf 结构异常：缺少 users 节点")
        return document, users

    def list_users(self) -> Dict[str, Dict[str, str]]:
        """返回 ``{steamid64: {字段: 值}}``（过滤掉非字典节点）。"""
        _, users = self._load_document()
        return {str(sid): fields for sid, fields in users.items() if isinstance(fields, dict)}

    def has_user(self, steam_id64: str) -> bool:
        """指定 SteamID64 是否存在于 loginusers.vdf。"""
        try:
            return str(steam_id64) in self.list_users()
        except LoginUsersError:
            return False

    @staticmethod
    def _is_current_flag(fields: Dict[str, Any]) -> bool:
        """账号节点是否带“当前账号”标记（旧版 MostRecent=1 或新版 AutoLogin=1）。"""
        return str(get_ci(fields, "MostRecent", "0")).strip() == "1" or str(
            get_ci(fields, "AutoLogin", "0")
        ).strip() == "1"

    def get_most_recent(self) -> Optional[str]:
        """返回当前/最近登录账号的 SteamID64。

        同时识别旧版 ``MostRecent=1`` 与新版 ``AutoLogin=1``；文件被并发写入导致多个
        标记同时为 1 时，取 ``timestamp`` 最大者，仍相同则取字典序首个，保证行为确定。
        两个标记都不存在时返回 None。
        """
        users = self.list_users()
        candidates = [
            (sid, fields) for sid, fields in users.items() if self._is_current_flag(fields)
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0][0]

        def timestamp(pair: Tuple[str, Dict[str, str]]) -> int:
            raw = get_ci(pair[1], "Timestamp", "0")
            try:
                return int(str(raw))
            except (TypeError, ValueError):
                return 0

        candidates.sort(key=lambda pair: (-timestamp(pair), pair[0]))
        return candidates[0][0]

    def get_field(self, steam_id64: str, field: str) -> Optional[str]:
        """读取某账号的字段值；账号或字段不存在返回 None。"""
        users = self.list_users()
        fields = users.get(str(steam_id64))
        if fields is None:
            return None
        value = get_ci(fields, field)
        return None if value is None else str(value)

    def get_timestamp(self, steam_id64: str) -> Optional[int]:
        """读取 Timestamp 并转为 int（缺失/非数字返回 None）。"""
        raw = self.get_field(steam_id64, "Timestamp")
        if raw is None:
            return None
        try:
            return int(raw.strip())
        except ValueError:
            return None

    def get_account_name(self, steam_id64: str) -> Optional[str]:
        """读取 AccountName（Steam 登录名）。"""
        return self.get_field(steam_id64, "AccountName")

    # ------------------------------------------------------------------ 备份
    def backup(self) -> Optional[Path]:
        """备份当前 loginusers.vdf 到备份目录并轮转旧备份。

        Returns:
            备份文件路径；源文件不存在时返回 None。

        Raises:
            OSError: 复制失败（磁盘满/权限）。
        """
        if not self.path.is_file():
            return None
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        destination = self.backup_dir / f"loginusers.{stamp}.vdf.bak"
        shutil.copy2(self.path, destination)
        self._prune_backups()
        return destination

    def _prune_backups(self) -> None:
        """只保留最近 ``keep_backups`` 份备份（按文件名时间戳排序）。"""
        try:
            backups = sorted(self.backup_dir.glob("loginusers.*.vdf.bak"))
        except OSError:  # pragma: no cover - 目录异常时不影响主流程
            return
        for old in backups[: max(0, len(backups) - self.keep_backups)]:
            try:
                old.unlink()
            except OSError as exc:  # pragma: no cover
                logger.warning("清理旧备份失败 %s: %s", old, exc)

    def restore(self, backup_path: Path) -> None:
        """用指定备份覆盖当前 loginusers.vdf（回滚）。

        Raises:
            LoginUsersError: 备份不存在或复制失败。
        """
        backup_path = Path(backup_path)
        if not backup_path.is_file():
            raise LoginUsersError(f"备份文件不存在，无法回滚：{backup_path}")
        try:
            shutil.copy2(backup_path, self.path)
        except OSError as exc:
            raise LoginUsersError(f"回滚 loginusers.vdf 失败：{exc}") from exc

    # ------------------------------------------------------------------ 写入
    def set_most_recent(self, steam_id64: str, *, create_backup: bool = True) -> Optional[Path]:
        """把目标账号设为当前账号并原子写回，同时兼容新旧 Steam 客户端。

        具体写入：目标账号 ``MostRecent=1`` 且 ``AutoLogin=1``，其余账号两者均置 0
        （新版 Steam 只认 ``AutoLogin``，旧版只认 ``MostRecent``）。
        写入前自动备份（除非 ``create_backup=False``，用于调用方已自行备份的场景）。

        Args:
            steam_id64: 目标账号 SteamID64
            create_backup: 是否在写入前备份当前文件

        Returns:
            备份文件路径（未备份或源文件不存在时为 None）。

        Raises:
            LoginUsersError: 目标账号不在文件中，或文件读取/写入失败。
        """
        document, users = self._load_document()
        target = str(steam_id64)
        if target not in users or not isinstance(users[target], dict):
            raise LoginUsersError(
                f"loginusers.vdf 中不存在账号 {target}；请先用该账号手动登录一次 Steam 客户端"
            )
        for sid, fields in users.items():
            if isinstance(fields, dict):
                flag = "1" if str(sid) == target else "0"
                set_ci(fields, "MostRecent", flag)
                set_ci(fields, "AutoLogin", flag)
        backup_path = self.backup() if create_backup else None
        try:
            save_vdf(self.path, document)
        except OSError as exc:
            raise LoginUsersError(f"写入 loginusers.vdf 失败：{exc}") from exc
        return backup_path

    def set_field(self, steam_id64: str, field: str, value: str) -> None:
        """修改某账号的单个字段（例如修正 AccountName），自动备份并写回。

        Raises:
            LoginUsersError: 账号不存在或写入失败。
        """
        document, users = self._load_document()
        target = str(steam_id64)
        if target not in users or not isinstance(users[target], dict):
            raise LoginUsersError(f"loginusers.vdf 中不存在账号 {steam_id64}")
        set_ci(users[target], field, str(value))
        self.backup()
        try:
            save_vdf(self.path, document)
        except OSError as exc:
            raise LoginUsersError(f"写入 loginusers.vdf 失败：{exc}") from exc
