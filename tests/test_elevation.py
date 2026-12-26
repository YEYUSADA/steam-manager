"""管理员权限检测与自动提权重入（switcher/elevation.py）单元测试。"""

from __future__ import annotations

import sys
from pathlib import Path

from steam_manager.switcher import elevation


def _setup(monkeypatch, *, elevated: bool = False, layers=(), pids=(), terminable: bool = True) -> None:
    monkeypatch.setattr(elevation, "is_elevated", lambda: elevated)
    monkeypatch.setattr(elevation, "layers_for_exe", lambda _exe: list(layers))
    monkeypatch.setattr(elevation, "_steam_pids", lambda: list(pids))
    monkeypatch.setattr(elevation, "_can_terminate", lambda _pid: terminable)


def test_layers_for_exe_matches_case_slashes_and_ignores_other_exes():
    layers = {
        "E:\\Steam\\Steam.exe": "~ DISABLEDXMAXIMIZEDWINDOWEDMODE RUNASADMIN",
        "C:\\Other\\app.exe": "~ RUNASADMIN",
    }
    expected = ["~ DISABLEDXMAXIMIZEDWINDOWEDMODE RUNASADMIN"]
    assert elevation.layers_for_exe(Path("e:/steam/steam.exe"), layers) == expected
    assert elevation.layers_for_exe(Path("E:\\Steam\\Steam.exe"), layers) == expected
    assert elevation.layers_for_exe(Path("E:/Steam/steam.exe/"), layers) == expected
    assert elevation.layers_for_exe(Path("D:\\Steam\\steam.exe"), layers) == []


def test_requires_elevation_false_when_already_admin(monkeypatch):
    _setup(monkeypatch, elevated=True, layers=["~ RUNASADMIN"], pids=[29668], terminable=False)
    assert elevation.requires_elevation_for_steam(Path("E:/Steam/steam.exe")) is False


def test_requires_elevation_true_when_steam_exe_has_runasadmin_layer(monkeypatch):
    _setup(monkeypatch, layers=["~ DISABLEDXMAXIMIZEDWINDOWEDMODE RUNASADMIN"])
    assert elevation.requires_elevation_for_steam(Path("E:/Steam/steam.exe")) is True


def test_requires_elevation_true_when_running_steam_cannot_be_terminated(monkeypatch):
    _setup(monkeypatch, layers=[], pids=[29668], terminable=False)
    assert elevation.requires_elevation_for_steam(Path("E:/Steam/steam.exe")) is True


def test_requires_elevation_false_when_no_runasadmin_and_steam_controllable(monkeypatch):
    _setup(monkeypatch, layers=["HIGHDPIAWARE"], pids=[29668], terminable=True)
    assert elevation.requires_elevation_for_steam(Path("E:/Steam/steam.exe")) is False


def test_self_command_frozen_runs_exe_directly(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "C:\\tools\\steam-manager.exe")
    assert elevation.self_command(["launch", "620"]) == ["C:\\tools\\steam-manager.exe", "launch", "620"]


def test_self_command_source_uses_python_dash_m(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    cmd = elevation.self_command(["launch", "620"])
    assert cmd[0] == sys.executable
    assert cmd[1:3] == ["-m", "steam_manager"]
    assert cmd[3:] == ["launch", "620"]


def test_relaunch_elevated_success_passes_full_command_line(monkeypatch):
    monkeypatch.setattr(elevation.os, "name", "nt")
    captured = {}

    def fake_run(executable: str, parameters: str, directory: str):
        captured.update(executable=executable, parameters=parameters, directory=directory)
        return (True, 0, 0)

    monkeypatch.setattr(elevation, "_shell_execute_runas", fake_run)
    monkeypatch.setattr(elevation, "self_command", lambda args: ["C:/tools/steam-manager.exe", *args])

    result = elevation.relaunch_elevated(
        ["launch", "413150", "--account", "alice", "--yes", "--elevated-child"]
    )
    assert result.started is True and result.exit_code == 0 and result.message == ""
    assert captured["executable"] == "C:/tools/steam-manager.exe"
    assert captured["parameters"].startswith("launch 413150")
    assert "--account alice" in captured["parameters"]
    assert "--elevated-child" in captured["parameters"]


def test_relaunch_elevated_cancelled_by_user(monkeypatch):
    monkeypatch.setattr(elevation.os, "name", "nt")
    monkeypatch.setattr(elevation, "_shell_execute_runas", lambda *a: (False, 1, 1223))
    result = elevation.relaunch_elevated(["launch", "620"])
    assert result.started is False and result.exit_code == 1
    assert "已取消管理员授权" in result.message


def test_relaunch_elevated_system_error_reports_winerror(monkeypatch):
    monkeypatch.setattr(elevation.os, "name", "nt")
    monkeypatch.setattr(elevation, "_shell_execute_runas", lambda *a: (False, 1, 5))
    result = elevation.relaunch_elevated(["launch", "620"])
    assert result.started is False and "WinError 5" in result.message


def test_relaunch_elevated_propagates_child_exit_code(monkeypatch):
    monkeypatch.setattr(elevation.os, "name", "nt")
    monkeypatch.setattr(elevation, "_shell_execute_runas", lambda *a: (True, 3, 0))
    result = elevation.relaunch_elevated(["launch", "620"])
    assert result.started is True and result.exit_code == 3
