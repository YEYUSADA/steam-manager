"""账号切换 + 启动游戏的串行编排（功能二 2.3）。

流程（Windows）::

    读取 loginusers.vdf 判断当前账号（同时兼容旧版 MostRecent 与新版 AutoLogin 标记）
    ├─ 已是目标账号且 Steam 在运行 → 直接 steam.exe -applaunch <appid>
    ├─ 已是目标账号但 Steam 未运行 → 启动客户端 → 处理 Guard → 等待登录 → applaunch
    └─ 不是目标账号
         1. 备份 loginusers.vdf、记录注册表旧值（失败可回滚）
         2. 优雅关闭 Steam（超时 taskkill /F）
         3. loginusers.vdf: 目标 MostRecent=1 + AutoLogin=1，其余=0
         4. 注册表 HKCU\\Software\\Valve\\Steam\\AutoLoginUser = 目标登录名
         5. config.vdf: AlwaysShowUserChooser=0（关闭“始终显示账号选择器”，修改前备份；
            否则新版客户端启动后仍会停在头像选择页而不是自动登录）
         6. 启动 Steam → 处理 Guard（有令牌只展示 / 手动验证只提示，不阻塞）→ 等待登录
         7. 登录确认后 applaunch，记录 launch_history

“登录完成”的判定：loginusers.vdf 的当前账号标记指向目标账号、Timestamp 相比切换前发生变化
（Steam 在真正登录成功时重写该字段）且 steam.exe 进程存在。登录成功之后发生的失败（例如
applaunch 失败）不再回滚 loginusers.vdf，避免出现“客户端已登录但配置文件被改回去”的
不一致状态。

权限说明：若 Steam 以管理员身份运行（例如 steam.exe 勾选了“以管理员身份运行”），普通权限
进程既无法关闭也无法启动它（WinError 740 / taskkill 权限不足）。CLI 的 ``launch`` 会在调用
本服务前检测并用 UAC 以管理员身份重入自身（见 ``switcher/elevation.py``）；本服务只负责
串行编排，关闭失败时给出包含权限原因的错误信息。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.auth.steam_guard import (
    SteamGuardError,
    generate_twofactor_code,
    seconds_remaining,
)
from steam_manager.config import Config
from steam_manager.storage.dao import Repositories
from steam_manager.storage.models import Account, AccountSecrets
from steam_manager.switcher import process as process_ctl
from steam_manager.switcher import registry
from steam_manager.switcher.loginusers import LoginUsersError, LoginUsersManager
from steam_manager.switcher.paths import loginusers_path, steam_exe_path
from steam_manager.switcher.registry import RegistryUnavailableError
from steam_manager.switcher.steamconfig import config_vdf_path, disable_always_show_user_chooser

logger = logging.getLogger(__name__)


class LaunchError(RuntimeError):
    """切换账号或启动游戏失败。"""


@dataclass
class LaunchResult:
    """一次启动的结果。"""

    appid: int
    game_name: str
    account_id: int
    account_label: str
    switched: bool          # 是否真正执行了账号切换（关闭/改写文件/重启客户端）
    guard_used: bool        # 是否经过 Steam Guard 处理
    same_account: bool      # 目标账号即当前（最近）账号


class LaunchService:
    """账号切换与启动服务。"""

    def __init__(
        self,
        *,
        config: Config,
        repos: Repositories,
        secrets: SecretsRepository,
        notify: Optional[Callable[[str], None]] = None,
        prompt_guard: Optional[Callable[[str], None]] = None,
    ) -> None:
        """初始化。

        Args:
            config: 全局配置
            repos: 数据访问聚合（launch_history）
            secrets: 账号凭据仓库（shared_secret）
            notify: 进度输出回调（CLI 用 rich 展示）
            prompt_guard: Steam Guard 交互回调（保留参数兼容；现在只输出提示，
                不再阻塞等待回车，登录结果由轮询判定）
        """
        self.config = config
        self.repos = repos
        self.secrets = secrets
        self._notify = notify or (lambda message: logger.info(message))
        self._prompt_guard = prompt_guard or (lambda message: input(message + "\n按回车继续…"))

    # ------------------------------------------------------------------ 配置
    @property
    def _login_timeout(self) -> float:
        """等待登录完成的超时（秒）。"""
        return float(self.config.get("steam.login_timeout_seconds", 60))

    @property
    def _shutdown_timeout(self) -> float:
        """等待 Steam 优雅退出的超时（秒）。"""
        return float(self.config.get("steam.shutdown_timeout_seconds", 30))

    @property
    def _poll_interval(self) -> float:
        """登录状态轮询间隔（秒）。"""
        return float(self.config.get("steam.poll_interval_seconds", 1.0))

    # ------------------------------------------------------------------ 主流程
    def launch(self, account: Account, appid: int, game_name: Optional[str] = None) -> LaunchResult:
        """切换到指定账号并启动游戏。

        Args:
            account: 目标账号
            appid: 要启动的游戏 AppID
            game_name: 游戏名（仅用于提示与启动历史）

        Returns:
            LaunchResult。

        Raises:
            LaunchError: Steam 未安装、客户端无法关闭、等待登录超时、回滚失败等。
        """
        game_title = game_name or f"App {appid}"
        try:
            steam_exe = steam_exe_path(self.config)
            login_mgr = LoginUsersManager(loginusers_path(self.config), self.config.backup_dir)
            secrets = self.secrets.get(account.id)
        except Exception as exc:  # noqa: BLE001 - 统一包装为 LaunchError
            raise LaunchError(str(exc)) from exc

        steam_id = account.steam_id64
        running = process_ctl.is_steam_running()
        current = self._safe_most_recent(login_mgr)

        # 情况 1：目标账号已是当前账号且客户端在运行 → 直接启动
        if current == steam_id and running:
            self._notify(f"当前已登录目标账号 [{account.label}]，直接启动 {game_title}（AppID {appid}）")
            self._applaunch(steam_exe, appid)
            self._record(account, appid, game_title)
            return LaunchResult(appid, game_title, account.id, account.label, False, False, True)

        # 情况 2：MostRecent 已是目标账号、客户端未运行，且注册表自动登录账号一致
        # → 启动客户端并等待登录。若 AutoLoginUser 指向别的账号，Steam 实际会登录别人，
        # 因此必须落到切换分支重写注册表（否则只会白白等到超时）。
        if current == steam_id and not running:
            try:
                auto_login = registry.read_auto_login_user()
            except RegistryUnavailableError:
                auto_login = None
            auto_matches = bool(account.account_name) and auto_login == account.account_name
            if auto_matches:
                self._notify(f"目标账号 [{account.label}] 已是最近登录账号，但 Steam 未运行：启动客户端…")
                baseline_ts = self._safe_timestamp(login_mgr, steam_id)
                self._prepare_auto_login(steam_exe)
                self._start(steam_exe)
                guard_used = self._handle_guard(account, secrets)
                self._notify(f"等待账号 [{account.label}] 登录完成（超时 {self._login_timeout:.0f} 秒）…")
                if not self._wait_login(login_mgr, account, baseline_ts):
                    raise LaunchError(
                        f"等待账号 [{account.label}] 登录超时；请检查 Steam 是否被弹窗阻塞，"
                        "或先手动登录一次该账号。"
                    )
                self._notify(f"登录成功：{account.label}")
                self._applaunch(steam_exe, appid)
                self._record(account, appid, game_title)
                return LaunchResult(appid, game_title, account.id, account.label, False, guard_used, True)

        # 情况 3：需要切换账号
        return self._switch_and_launch(login_mgr, steam_exe, account, secrets, appid, game_title, running, current)

    # ------------------------------------------------------------------ 切换分支
    def _switch_and_launch(
        self,
        login_mgr: LoginUsersManager,
        steam_exe: Path,
        account: Account,
        secrets: AccountSecrets,
        appid: int,
        game_title: str,
        running: bool,
        current: Optional[str],
    ) -> LaunchResult:
        """关闭 → 改写配置 → 写注册表 → 启动 → 等待登录（失败回滚）→ applaunch。"""
        steam_id = account.steam_id64
        if not account.account_name:
            raise LaunchError(
                f"账号 [{account.label}] 未配置 account_name（Steam 登录名），无法写入 AutoLoginUser，"
                "请重新执行 account add 或 config 修正。"
            )
        if not login_mgr.exists():
            raise LaunchError(f"未找到 loginusers.vdf：{login_mgr.path}；请先手动登录一次 Steam 客户端")
        if not login_mgr.has_user(steam_id):
            raise LaunchError(
                f"loginusers.vdf 中没有 SteamID {steam_id}（账号 {account.label}）。"
                "请先用该账号在此电脑上手动登录一次 Steam 客户端并勾选“记住我”。"
            )

        current_desc = current or "未知/未登录"
        self._notify(f"切换账号：{current_desc} → {account.label}（登录名 {account.account_name}）")
        baseline_ts = self._safe_timestamp(login_mgr, steam_id)

        vdf_backup: Optional[Path] = None
        prev_auto_login: Optional[str] = None
        registry_touched = False
        try:
            # 先记录注册表旧值，任何后续步骤失败都能恢复到切换前状态
            try:
                prev_auto_login = registry.read_auto_login_user()
            except RegistryUnavailableError:
                prev_auto_login = None

            if running:
                self._notify(f"正在关闭 Steam 客户端（优雅退出，最多等待 {self._shutdown_timeout:.0f} 秒）…")
                if not process_ctl.shutdown_steam(
                    steam_exe, timeout=self._shutdown_timeout, poll_interval=min(self._poll_interval, 1.0)
                ):
                    raise LaunchError(
                        "无法关闭 Steam 客户端（可能以管理员身份运行而本程序权限不足，"
                        "或卡在弹窗/被其他会话占用），已中止切换"
                    )

            try:
                vdf_backup = login_mgr.set_most_recent(steam_id, create_backup=True)
            except LoginUsersError as exc:
                raise LaunchError(str(exc)) from exc
            self._notify(
                f"已写入 loginusers.vdf：MostRecent → {account.label}"
                + (f"（原文件已备份至 {vdf_backup}）" if vdf_backup else "")
            )

            try:
                registry.write_auto_login_user(account.account_name)
                registry_touched = True
            except RegistryUnavailableError as exc:
                raise LaunchError(f"写入注册表失败：{exc}") from exc
            self._notify(f"已写入注册表 AutoLoginUser = {account.account_name}")

            self._prepare_auto_login(steam_exe)
            self._start(steam_exe)
            self._notify("Steam 客户端已启动，正在等待登录完成…")
            guard_used = self._handle_guard(account, secrets)
            if not self._wait_login(login_mgr, account, baseline_ts):
                raise LaunchError(
                    f"等待账号 [{account.label}] 登录超时（{self._login_timeout:.0f} 秒）。"
                    "可能原因：登录令牌过期需要输入密码、Steam Guard 验证未完成、或网络问题。"
                )
            self._notify(f"登录成功：{account.label}")
        except Exception as exc:
            # 登录成功之前的所有失败：回滚 loginusers.vdf 与注册表，尽量恢复原账号
            self._rollback(login_mgr, vdf_backup, registry_touched, prev_auto_login)
            if isinstance(exc, LaunchError):
                raise
            raise LaunchError(f"账号切换失败：{exc}") from exc

        # 登录已确认，此后不再回滚配置文件
        self._applaunch(steam_exe, appid)
        self._record(account, appid, game_title)
        return LaunchResult(appid, game_title, account.id, account.label, True, guard_used, False)

    # ------------------------------------------------------------------ 回滚
    def _rollback(
        self,
        login_mgr: LoginUsersManager,
        vdf_backup: Optional[Path],
        registry_touched: bool,
        prev_auto_login: Optional[str],
    ) -> None:
        """回滚 loginusers.vdf 与注册表 AutoLoginUser（尽力而为，失败只提示）。"""
        if vdf_backup is not None:
            try:
                login_mgr.restore(vdf_backup)
                self._notify(f"已回滚 loginusers.vdf（使用备份 {vdf_backup.name}）")
            except LoginUsersError as exc:
                self._notify(f"回滚 loginusers.vdf 失败：{exc}；备份仍在 {vdf_backup}")
        if registry_touched:
            try:
                if prev_auto_login:
                    registry.write_auto_login_user(prev_auto_login)
                else:
                    registry.delete_auto_login_user()
                self._notify("已回滚注册表 AutoLoginUser")
            except RegistryUnavailableError as exc:
                self._notify(f"回滚注册表失败：{exc}")

    # ------------------------------------------------------------------ 登录等待
    def _wait_login(self, login_mgr: LoginUsersManager, account: Account, baseline_ts: Optional[int]) -> bool:
        """轮询等待目标账号登录成功。

        判定条件（全部满足）：
        - Steam 进程存在；
        - loginusers.vdf 中 MostRecent 指向目标账号；
        - 目标账号的 Timestamp 与切换前不同（Steam 登录成功时会重写）。

        loginusers.vdf 在 Steam 写入瞬间可能短暂不可读，解析失败直接忽略并继续轮询。
        """
        deadline = time.monotonic() + self._login_timeout
        interval = max(0.1, self._poll_interval)
        while time.monotonic() < deadline:
            try:
                if login_mgr.exists():
                    most_recent = login_mgr.get_most_recent()
                    timestamp = login_mgr.get_timestamp(account.steam_id64)
                    if (
                        most_recent == account.steam_id64
                        and timestamp is not None
                        and timestamp != baseline_ts
                        and process_ctl.is_steam_running()
                    ):
                        return True
            except (LoginUsersError, OSError) as exc:
                logger.debug("等待登录期间读取 loginusers.vdf 失败（忽略并重试）：%s", exc)
            time.sleep(interval)
        return False

    # ------------------------------------------------------------------ Guard
    def _handle_guard(self, account: Account, secrets: AccountSecrets) -> bool:
        """处理 Steam Guard：只展示提示，不阻塞等待输入。

        为什么不再 ``input()`` 等回车：新版 Steam 在已保存登录令牌时通常直接自动登录，
        根本不会弹验证框；若在启动后立刻阻塞等回车（旧实现），用户不按回车程序就停住，
        看起来像“启动失败/卡死”。现在由 :meth:`_wait_login` 轮询登录结果，提示只作为
        辅助信息输出；超时未登录时再由错误信息引导手动完成验证。
        """
        if not account.guard_enabled:
            return False
        if secrets.shared_secret:
            try:
                code = generate_twofactor_code(secrets.shared_secret)
                remaining = seconds_remaining()
            except SteamGuardError as exc:
                self._notify(
                    f"已配置的 shared_secret 无法生成令牌（{exc}）；若客户端要求验证，请在 Steam 窗口手动完成。"
                )
            else:
                self._notify(
                    f"Steam Guard 令牌 [{account.label}]：{code}（约 {remaining} 秒内有效）。"
                    "客户端弹出验证框时输入该令牌；若直接自动登录成功则无需操作。"
                )
            return True
        self._notify(
            f"账号 [{account.label}] 启用了 Steam Guard 且未配置 shared_secret："
            "若客户端弹出令牌/邮箱验证，请直接在 Steam 窗口完成，程序会继续等待登录…"
        )
        return True

    # ------------------------------------------------------------------ 小工具
    @staticmethod
    def _safe_most_recent(login_mgr: LoginUsersManager) -> Optional[str]:
        """读取 MostRecent，文件不存在/损坏时返回 None（视为需要切换）。"""
        try:
            return login_mgr.get_most_recent() if login_mgr.exists() else None
        except (LoginUsersError, OSError):
            return None

    @staticmethod
    def _safe_timestamp(login_mgr: LoginUsersManager, steam_id64: str) -> Optional[int]:
        """读取 Timestamp，失败返回 None。"""
        try:
            return login_mgr.get_timestamp(steam_id64)
        except (LoginUsersError, OSError):
            return None

    def _prepare_auto_login(self, steam_exe: Path) -> None:
        """启动 Steam 前关闭“始终显示账号选择器”，保证客户端直接自动登录目标账号。

        新版客户端即使 ``AutoLogin`` / ``AutoLoginUser`` 都指向目标账号，只要
        ``config.vdf`` 里 ``AlwaysShowUserChooser="1"``，启动后仍会停在头像选择页。
        必须在 Steam 关闭状态下修改（调用点都在 ``_start`` 之前），修改前自动备份。

        Raises:
            LaunchError: 无法改写 config.vdf（权限或文件错误）。
        """
        path = config_vdf_path(steam_exe)
        try:
            backup = disable_always_show_user_chooser(path, self.config.backup_dir)
        except OSError as exc:
            raise LaunchError(
                f"无法修改 Steam 配置以启用自动登录（{exc}）。请以管理员身份运行本程序，"
                "或手动关闭 Steam 的“始终显示账号选择器”后重试"
            ) from exc
        if backup is not None:
            self._notify(
                "已关闭 Steam 的“始终显示账号选择器”（AlwaysShowUserChooser=0，"
                f"原配置已备份至 {backup.name}），启动后将直接自动登录目标账号"
            )

    def _start(self, steam_exe: Path) -> None:
        """启动 Steam，失败包装为 LaunchError。"""
        try:
            process_ctl.start_steam(steam_exe)
        except Exception as exc:  # noqa: BLE001
            raise LaunchError(f"启动 Steam 失败：{exc}") from exc

    def _applaunch(self, steam_exe: Path, appid: int) -> None:
        """发送 applaunch，失败包装为 LaunchError。"""
        try:
            process_ctl.launch_game(steam_exe, appid)
        except Exception as exc:  # noqa: BLE001
            raise LaunchError(f"发送启动游戏指令失败：{exc}") from exc

    def _record(self, account: Account, appid: int, game_title: str) -> None:
        """写入启动历史（失败只记日志，不影响游戏已启动的事实）。"""
        try:
            self.repos.launches.record(appid, game_title, account.id, account.label)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入启动历史失败：%s", exc)
