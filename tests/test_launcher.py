"""账号切换与启动编排测试（monkeypatch 进程/注册表，模拟真实 Steam 登录写 vdf）。"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import pytest

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.auth.vault import Vault
from steam_manager.config import Config
from steam_manager.storage.dao import Repositories
from steam_manager.storage.db import Database
from steam_manager.switcher import process as process_ctl
from steam_manager.switcher import registry, steamconfig
from steam_manager.switcher.launcher import LaunchError, LaunchService
from steam_manager.switcher.loginusers import LoginUsersManager

SID_MAIN = "76561198000000001"
SID_ALT = "76561198000000002"
SHARED_SECRET = "cnOgv/KdpLoP6Nbh0GMkXkPXALQ="


def write_loginusers(
    steam_dir: Path,
    most_recent: str,
    ts_main: int = 1000,
    ts_alt: int = 2000,
    *,
    new_format: bool = False,
) -> Path:
    """写 loginusers.vdf。

    new_format=True 模拟 2024+ 新版 Steam：只有 ``AutoLogin`` 标记与小写 ``timestamp``，
    没有旧版的 ``MostRecent`` / ``Timestamp``（这正是线上切换失败的原因）。
    """
    path = steam_dir / "config" / "loginusers.vdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    if new_format:
        path.write_text(
            f'''"users"
{{
\t"{SID_MAIN}"
\t{{
\t\t"AccountName"\t\t"main_login"
\t\t"PersonaName"\t\t"Main"
\t\t"RememberPassword"\t\t"1"
\t\t"AutoLogin"\t\t"{'1' if most_recent == 'main' else '0'}"
\t\t"timestamp"\t\t"{ts_main}"
\t}}
\t"{SID_ALT}"
\t{{
\t\t"AccountName"\t\t"alt_login"
\t\t"PersonaName"\t\t"Alt"
\t\t"RememberPassword"\t\t"1"
\t\t"AutoLogin"\t\t"{'1' if most_recent == 'alt' else '0'}"
\t\t"timestamp"\t\t"{ts_alt}"
\t}}
}}
''',
            encoding="utf-8",
        )
        return path
    path.write_text(
        f'''"users"
{{
\t"{SID_MAIN}"
\t{{
\t\t"AccountName"\t\t"main_login"
\t\t"PersonaName"\t\t"Main"
\t\t"RememberPassword"\t\t"1"
\t\t"MostRecent"\t\t"{'1' if most_recent == 'main' else '0'}"
\t\t"Timestamp"\t\t"{ts_main}"
\t}}
\t"{SID_ALT}"
\t{{
\t\t"AccountName"\t\t"alt_login"
\t\t"PersonaName"\t\t"Alt"
\t\t"RememberPassword"\t\t"1"
\t\t"MostRecent"\t\t"{'1' if most_recent == 'alt' else '0'}"
\t\t"Timestamp"\t\t"{ts_alt}"
\t}}
}}
''',
        encoding="utf-8",
    )
    return path


class Env:
    """测试环境：临时 Steam 目录 + 内存数据库 + 可控的假进程/假注册表。"""

    def __init__(self, tmp_path: Path, *, new_format: bool = False) -> None:
        self.steam_dir = tmp_path / "Steam"
        (self.steam_dir / "config").mkdir(parents=True, exist_ok=True)
        (self.steam_dir / "steam.exe").write_bytes(b"")
        self.loginusers = write_loginusers(self.steam_dir, "main", new_format=new_format)
        self.config_dir = tmp_path / "cfg"
        self.config = Config(
            path=self.config_dir / "config.yaml",
            data={
                "steam": {
                    "install_path": str(self.steam_dir),
                    "login_timeout_seconds": 2,
                    "poll_interval_seconds": 0.01,
                    "shutdown_timeout_seconds": 0.5,
                }
            },
        )
        self.config.ensure_dirs()
        self.db = Database(":memory:")
        self.repos = Repositories(self.db)
        self.secrets = SecretsRepository(self.repos.accounts, Vault(self.config.vault_path))
        self.main = self.repos.accounts.add(
            label="main", steam_id64=SID_MAIN, account_name="main_login", wallet_country="cn"
        )
        self.alt = self.repos.accounts.add(
            label="alt", steam_id64=SID_ALT, account_name="alt_login", wallet_country="us"
        )
        self.running = True
        self.auto_login: Optional[str] = "main_login"
        self.login_success = True
        self.login_target_sid = SID_ALT
        self.calls: List[object] = []
        self.notifications: List[str] = []
        self.prompts: List[str] = []

    # 假进程控制
    def is_running(self) -> bool:
        return self.running

    def shutdown(self, steam_exe, timeout=30.0, poll_interval=0.5, kill_timeout=10.0) -> bool:
        self.calls.append("shutdown")
        self.running = False
        return True

    def start(self, steam_exe) -> None:
        self.calls.append("start")
        self.running = True
        if self.login_success:
            # 模拟 Steam 登录成功：重写 MostRecent 与 Timestamp
            # 注意用独立的假备份目录，避免污染被测 LaunchService 的备份目录
            manager = LoginUsersManager(self.loginusers, self.steam_dir / "fake_backups")
            manager.set_most_recent(self.login_target_sid, create_backup=False)
            old = manager.get_timestamp(self.login_target_sid) or 0
            manager.set_field(self.login_target_sid, "Timestamp", str(old + 50))

    def launch(self, steam_exe, appid: int) -> None:
        self.calls.append(("launch", appid))

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(process_ctl, "is_steam_running", self.is_running)
        monkeypatch.setattr(process_ctl, "shutdown_steam", self.shutdown)
        monkeypatch.setattr(process_ctl, "start_steam", self.start)
        monkeypatch.setattr(process_ctl, "launch_game", self.launch)
        monkeypatch.setattr(registry, "read_auto_login_user", lambda: self.auto_login)

        def write_auto(name: str) -> None:
            self.auto_login = name
            self.calls.append(("auto_login", name))

        def delete_auto() -> None:
            self.auto_login = None
            self.calls.append(("auto_login", None))

        monkeypatch.setattr(registry, "write_auto_login_user", write_auto)
        monkeypatch.setattr(registry, "delete_auto_login_user", delete_auto)

    def service(self, guard_code_prompt: bool = True) -> LaunchService:
        return LaunchService(
            config=self.config,
            repos=self.repos,
            secrets=self.secrets,
            notify=self.notifications.append,
            prompt_guard=self.prompts.append,
        )


@pytest.fixture()
def env(tmp_path, monkeypatch) -> Env:
    environment = Env(tmp_path)
    environment.install(monkeypatch)
    yield environment
    environment.db.close()


def test_same_account_running_launches_directly_without_switching(env: Env):
    result = env.service().launch(env.main, 620, "Portal 2")

    assert result.switched is False and result.same_account is True and result.guard_used is False
    assert env.calls == [("launch", 620)]  # 不关客户端、不写注册表
    assert not list(env.config.backup_dir.glob("loginusers.*.vdf.bak"))
    history = env.repos.launches.recent()
    assert len(history) == 1 and history[0]["account_id"] == env.main.id and history[0]["appid"] == 620


def test_switch_account_full_flow_backup_vdf_registry_and_applaunch(env: Env):
    result = env.service().launch(env.alt, 440, "Team Fortress 2")

    assert result.switched is True and result.same_account is False
    assert result.game_name == "Team Fortress 2" and result.account_label == "alt"
    # 串行步骤顺序：关闭 → 注册表写入 → 启动 → applaunch
    assert env.calls == ["shutdown", ("auto_login", "alt_login"), "start", ("launch", 440)]

    manager = LoginUsersManager(env.loginusers, env.config.backup_dir)
    assert manager.get_most_recent() == SID_ALT
    assert manager.get_field(SID_MAIN, "MostRecent") == "0"
    assert manager.get_account_name(SID_ALT) == "alt_login"
    assert env.auto_login == "alt_login"

    # 备份存在且内容是切换前（main 为 MostRecent）的状态
    backups = list(env.config.backup_dir.glob("loginusers.*.vdf.bak"))
    assert len(backups) == 1
    backup_text = backups[0].read_text(encoding="utf-8")
    assert '"MostRecent"\t\t"1"' in backup_text
    by_sid = LoginUsersManager(backups[0], env.config.backup_dir).list_users()
    assert by_sid[SID_MAIN]["MostRecent"] == "1" and by_sid[SID_ALT]["MostRecent"] == "0"

    assert env.repos.launches.recent()[0]["account_id"] == env.alt.id
    assert any("已回滚" not in n for n in env.notifications) and any("登录成功" in n for n in env.notifications)


def test_login_timeout_rolls_back_vdf_and_registry_and_does_not_launch(env: Env):
    env.login_success = False
    env.config.set("steam.login_timeout_seconds", 0.05, save=False)

    with pytest.raises(LaunchError, match="超时"):
        env.service().launch(env.alt, 440, "Team Fortress 2")

    # 回滚：loginusers.vdf 恢复为 main=1 / alt=0；注册表恢复原值
    manager = LoginUsersManager(env.loginusers, env.config.backup_dir)
    assert manager.get_most_recent() == SID_MAIN
    assert manager.get_field(SID_ALT, "MostRecent") == "0"
    assert env.auto_login == "main_login"
    assert not any(isinstance(c, tuple) and c[0] == "launch" for c in env.calls)
    assert env.repos.launches.recent() == []
    assert any("回滚 loginusers.vdf" in n for n in env.notifications)
    assert any("回滚注册表" in n for n in env.notifications)


def test_rollback_deletes_registry_value_when_it_was_absent_before(env: Env):
    env.auto_login = None
    env.login_success = False
    env.config.set("steam.login_timeout_seconds", 0.05, save=False)

    with pytest.raises(LaunchError):
        env.service().launch(env.alt, 440)
    assert env.auto_login is None  # 原先没有 AutoLoginUser → 回滚为删除
    assert LoginUsersManager(env.loginusers, env.config.backup_dir).get_most_recent() == SID_MAIN


def test_switch_requires_account_name_and_existing_vdf_user(env: Env, tmp_path: Path):
    env.repos.accounts.update(env.alt.id, account_name="")
    alt = env.repos.accounts.get_by_id(env.alt.id)  # 重新读取，拿到更新后的 account_name
    with pytest.raises(LaunchError, match="account_name"):
        env.service().launch(alt, 440)

    # 账号不在 loginusers.vdf 中
    stranger = env.repos.accounts.add(label="stranger", steam_id64="76561198000000009", account_name="stranger_login")
    with pytest.raises(LaunchError, match="没有 SteamID"):
        env.service().launch(stranger, 440)
    assert env.calls == []


def test_same_recent_account_but_steam_not_running_starts_and_waits(env: Env):
    env.running = False
    env.login_target_sid = SID_MAIN
    env.calls.clear()

    result = env.service().launch(env.main, 620, "Portal 2")

    assert result.switched is False and result.same_account is True
    assert env.calls == ["start", ("launch", 620)]
    assert env.auto_login == "main_login"  # 不改注册表


def test_guard_with_shared_secret_generates_code_without_blocking(env: Env):
    env.repos.accounts.update(env.alt.id, guard_enabled=True)
    secrets = env.secrets.get(env.alt.id)
    secrets.shared_secret = SHARED_SECRET
    env.secrets.save(secrets)
    env.running = True
    env.login_target_sid = SID_ALT
    alt = env.repos.accounts.get_by_id(env.alt.id)  # guard_enabled 已更新，需重新读取

    result = env.service().launch(alt, 440, "TF2")

    assert result.guard_used is True and result.switched is True
    # Guard 提示只展示，不再阻塞等待回车（旧实现在此 input() 会让人以为卡死/启动失败）
    assert env.prompts == []
    guard_messages = [n for n in env.notifications if "Steam Guard 令牌" in n]
    assert len(guard_messages) == 1
    # 令牌为 5 位 Steam 字母表字符
    assert any(ch in "23456789BCDFGHJKMNPQRTVWXY" for ch in guard_messages[0])
    assert ("launch", 440) in env.calls


def test_guard_without_shared_secret_only_notifies(env: Env):
    env.repos.accounts.update(env.alt.id, guard_enabled=True)
    env.running = True
    env.login_target_sid = SID_ALT
    alt = env.repos.accounts.get_by_id(env.alt.id)

    result = env.service().launch(alt, 440, "TF2")

    assert result.guard_used is True
    assert env.prompts == []
    assert any("未配置 shared_secret" in n and "Steam 窗口" in n for n in env.notifications)
    assert ("launch", 440) in env.calls


def test_new_steam_autologin_only_format_read_write_and_launch(tmp_path, monkeypatch):
    """新版 loginusers.vdf（只有 AutoLogin + 小写 timestamp）下：
    1) 能识别当前账号；2) 同账号直接启动；3) 切换账号能写入两种标记并成功判定登录。"""
    env = Env(tmp_path, new_format=True)
    env.install(monkeypatch)
    try:
        manager = LoginUsersManager(env.loginusers, env.config.backup_dir)
        assert manager.get_most_recent() == SID_MAIN  # 旧逻辑只认 MostRecent → None

        # 同账号在运行：直接 applaunch，不关闭 Steam
        result = env.service().launch(env.main, 620, "Portal 2")
        assert result.same_account is True and result.switched is False
        assert env.calls == [("launch", 620)]

        # 切换到 alt：写 AutoLogin + MostRecent 两种标记，等待登录后 applaunch
        env.calls.clear()
        env.login_target_sid = SID_ALT
        switched = env.service().launch(env.alt, 440, "Team Fortress 2")
        assert switched.switched is True and switched.same_account is False
        assert env.calls == ["shutdown", ("auto_login", "alt_login"), "start", ("launch", 440)]

        users = LoginUsersManager(env.loginusers, env.config.backup_dir).list_users()
        assert users[SID_ALT]["AutoLogin"] == "1" and users[SID_MAIN]["AutoLogin"] == "0"
        assert users[SID_ALT]["MostRecent"] == "1" and users[SID_MAIN]["MostRecent"] == "0"
        assert env.auto_login == "alt_login"
        assert env.repos.launches.recent()[0]["account_id"] == env.alt.id
    finally:
        env.db.close()


def test_new_format_autologin_mismatch_with_registry_triggers_switch(tmp_path, monkeypatch):
    """新版格式下目标账号已标记 AutoLogin，但注册表 AutoLoginUser 指向别人 → 必须走切换。"""
    env = Env(tmp_path, new_format=True)
    env.install(monkeypatch)
    try:
        env.running = False
        env.auto_login = "alt_login"  # 注册表指向 alt，而 loginusers 标记 main
        env.login_target_sid = SID_MAIN
        env.calls.clear()

        result = env.service().launch(env.main, 620, "Portal 2")

        assert result.switched is True
        assert env.calls == [("auto_login", "main_login"), "start", ("launch", 620)]
    finally:
        env.db.close()


def test_steam_not_found_raises_launch_error(env: Env, monkeypatch):
    env.config.set("steam.install_path", str(env.steam_dir / "missing_dir"), save=False)
    monkeypatch.setattr("steam_manager.switcher.paths.read_steam_path", lambda: None)
    monkeypatch.setattr("steam_manager.switcher.paths.resolve_steam_dir", lambda config: None)

    with pytest.raises(LaunchError, match="Steam"):
        env.service().launch(env.main, 620)


def test_not_running_and_auto_login_registry_mismatch_triggers_real_switch(env: Env):
    # MostRecent 指向 main，但注册表 AutoLoginUser 指向 alt：直接启动会登录错账号，
    # 必须走切换分支重写注册表并备份/更新 loginusers.vdf
    env.running = False
    env.auto_login = "alt_login"
    env.login_target_sid = SID_MAIN
    env.calls.clear()

    result = env.service().launch(env.main, 620, "Portal 2")

    assert result.switched is True and result.same_account is False
    assert env.calls == [("auto_login", "main_login"), "start", ("launch", 620)]
    assert env.auto_login == "main_login"
    assert len(list(env.config.backup_dir.glob("loginusers.*.vdf.bak"))) == 1
    assert LoginUsersManager(env.loginusers, env.config.backup_dir).get_most_recent() == SID_MAIN


def test_launch_when_steam_not_running_and_other_account_recent_needs_no_shutdown(env: Env):
    env.running = False
    env.login_target_sid = SID_ALT
    env.calls.clear()

    result = env.service().launch(env.alt, 440)

    assert result.switched is True
    assert env.calls == [("auto_login", "alt_login"), "start", ("launch", 440)]  # 未运行 → 不调用 shutdown
    assert LoginUsersManager(env.loginusers, env.config.backup_dir).get_most_recent() == SID_ALT


def test_shutdown_steam_winerror_740_fails_fast_without_taskkill(monkeypatch):
    """steam.exe 勾选了“以管理员身份运行”时，普通权限调用 -shutdown 会立即得到 WinError 740：
    不应再白等 30 秒并尝试注定失败的 taskkill。"""
    from types import SimpleNamespace

    monkeypatch.setattr(process_ctl, "_require_windows", lambda: None)
    monkeypatch.setattr(process_ctl, "is_steam_running", lambda: True)

    def raise_740(*args, **kwargs):
        exc = OSError(13, "请求的操作需要提升。")
        exc.winerror = 740
        raise exc

    taskkill_calls: List[object] = []
    monkeypatch.setattr(
        process_ctl,
        "subprocess",
        SimpleNamespace(Popen=raise_740, run=lambda *a, **k: taskkill_calls.append(a), DEVNULL=-3),
    )

    assert process_ctl.shutdown_steam(Path("C:/fake/steam.exe"), timeout=5.0, poll_interval=0.01) is False
    assert taskkill_calls == []


def test_start_steam_winerror_740_explains_admin_required(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(process_ctl, "_require_windows", lambda: None)

    def raise_740(*args, **kwargs):
        exc = OSError(13, "请求的操作需要提升。")
        exc.winerror = 740
        raise exc

    monkeypatch.setattr(process_ctl, "subprocess", SimpleNamespace(Popen=raise_740, DEVNULL=-3))

    with pytest.raises(process_ctl.SteamProcessError, match="管理员"):
        process_ctl.start_steam(Path("C:/fake/steam.exe"))


def test_launch_shutdown_failure_message_mentions_admin_and_rolls_back(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.install(monkeypatch)
    monkeypatch.setattr(process_ctl, "shutdown_steam", lambda *a, **k: False)
    try:
        with pytest.raises(LaunchError, match="管理员"):
            env.service().launch(env.alt, 440, "Team Fortress 2")
        assert env.repos.launches.recent() == []
        assert LoginUsersManager(env.loginusers, env.config.backup_dir).get_most_recent() == SID_MAIN
        assert ("launch", 440) not in env.calls
    finally:
        env.db.close()


def _write_config_vdf(env: Env, chooser: str = "1") -> Path:
    """在 env 的 Steam 目录写入带 AlwaysShowUserChooser 的 config.vdf。"""
    path = env.steam_dir / "config" / "config.vdf"
    path.write_text(
        '"InstallConfigStore"\n'
        "{\n"
        '\t"WebStorage"\n'
        "\t{\n"
        '\t\t"Auth"\n'
        "\t\t{\n"
        f'\t\t\t"AlwaysShowUserChooser"\t\t"{chooser}"\n'
        "\t\t}\n"
        "\t}\n"
        "}\n",
        encoding="utf-8",
    )
    return path


def test_switch_disables_always_show_user_chooser_and_backs_up_config(env: Env):
    """切换账号时把 AlwaysShowUserChooser 置 0（先备份），否则 Steam 启动后停在头像选择页。"""
    config_path = _write_config_vdf(env, "1")
    env.calls.clear()

    result = env.service().launch(env.alt, 440, "Team Fortress 2")

    assert result.switched is True
    assert steamconfig.read_always_show_user_chooser(config_path) == "0"
    backups = list(env.config.backup_dir.glob("steam_config.*.vdf.bak"))
    assert len(backups) == 1 and '"AlwaysShowUserChooser"\t\t"1"' in backups[0].read_text(encoding="utf-8")
    assert any("始终显示账号选择器" in n and "自动登录" in n for n in env.notifications)
    assert env.calls == ["shutdown", ("auto_login", "alt_login"), "start", ("launch", 440)]


def test_same_recent_account_not_running_also_disables_user_chooser(env: Env):
    """同账号但客户端未运行的分支：启动前同样关闭账号选择器，否则也会停在头像页。"""
    config_path = _write_config_vdf(env, "1")
    env.running = False
    env.login_target_sid = SID_MAIN
    env.calls.clear()

    result = env.service().launch(env.main, 620, "Portal 2")

    assert result.same_account is True
    assert steamconfig.read_always_show_user_chooser(config_path) == "0"
    assert any("始终显示账号选择器" in n for n in env.notifications)
    assert env.calls == ["start", ("launch", 620)]


def test_failure_to_disable_user_chooser_aborts_and_rolls_back(tmp_path, monkeypatch):
    """无法改写 config.vdf 时明确报错并回滚，不启动 Steam。"""
    import steam_manager.switcher.launcher as launcher_mod

    env = Env(tmp_path)
    env.install(monkeypatch)
    config_path = _write_config_vdf(env, "1")

    def boom(path, backup_dir):
        raise OSError("拒绝访问")

    monkeypatch.setattr(launcher_mod, "disable_always_show_user_chooser", boom)
    try:
        with pytest.raises(LaunchError, match="自动登录"):
            env.service().launch(env.alt, 440, "Team Fortress 2")
        assert env.auto_login == "main_login"  # 注册表已回滚
        assert LoginUsersManager(env.loginusers, env.config.backup_dir).get_most_recent() == SID_MAIN
        assert ("launch", 440) not in env.calls
        assert steamconfig.read_always_show_user_chooser(config_path) == "1"
    finally:
        env.db.close()
