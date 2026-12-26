"""Windows 管理员权限检测与自动提权重入（账号切换 / 启动游戏用）。

背景：如果 ``steam.exe`` 被设置为"以管理员身份运行"（注册表 AppCompatFlags\\Layers
里含 ``RUNASADMIN``），或者 Steam 客户端本身是以管理员身份启动的，那么普通权限进程：

- 启动 ``steam.exe -shutdown`` / ``steam.exe -applaunch`` 会得到 WinError 740
  （"请求的操作需要提升"）；
- ``taskkill /IM steam.exe /F`` 因权限不足而失败。

结果是"无法关闭 Steam 客户端"，账号切换中止。本模块在真正操作 Steam 之前检测这种
权限不匹配，通过 UAC 以管理员身份重新运行本程序（只弹一次"是"），由提权后的进程完成
关闭 → 改写登录配置 → 启动 → 等待登录 → applaunch 的完整流程。
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_STEAM_PROCESS_NAME = "steam.exe"
_APPCOMPAT_LAYERS_SUBPATH = r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"
_ERROR_CANCELLED = 1223  # 用户在 UAC 弹窗点了"否"
_ERROR_ELEVATION_REQUIRED = 740


@dataclass
class ElevationResult:
    """提权重启的结果。"""

    started: bool       # 是否成功以管理员身份启动并等待其结束
    exit_code: int      # 提权进程的退出码（started=False 时为 1）
    message: str = ""   # 失败原因（用户取消 / 系统错误）


def is_elevated() -> bool:
    """当前进程是否以管理员（提升）权限运行；非 Windows 恒为 True。"""
    if os.name != "nt":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 - 取不到就当非管理员
        return False


def _read_appcompat_layers() -> Dict[str, str]:
    """读取 HKCU/HKLM 的 AppCompatFlags\\Layers（程序兼容性"以管理员身份运行"等标志）。"""
    if os.name != "nt":
        return {}
    import winreg

    layers: Dict[str, str] = {}
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            key = winreg.OpenKey(root, _APPCOMPAT_LAYERS_SUBPATH)
        except OSError:
            continue
        try:
            index = 0
            while True:
                try:
                    name, value, _kind = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                if isinstance(name, str) and isinstance(value, str):
                    layers[name] = value
        finally:
            winreg.CloseKey(key)
    return layers


def _normalize_exe_path(path: str) -> str:
    """统一路径比较形式：斜杠转反斜杠、小写、去掉末尾分隔符。"""
    return path.strip().replace("/", "\\").rstrip("\\").lower()


def layers_for_exe(exe_path: Path, layers: Optional[Dict[str, str]] = None) -> List[str]:
    """返回注册表兼容性标志中与 exe_path 匹配的层值列表（如 ``~ RUNASADMIN``）。

    Args:
        exe_path: 可执行文件路径
        layers: 测试注入的 Layers 映射；None 时读取真实注册表

    Returns:
        匹配到的层值（大小写保留原样）。
    """
    mapping = _read_appcompat_layers() if layers is None else layers
    target = _normalize_exe_path(str(exe_path))
    return [str(value) for name, value in mapping.items() if _normalize_exe_path(str(name)) == target]


def _steam_pids() -> List[int]:
    """当前运行中的 steam.exe 进程号列表。"""
    import psutil

    pids: List[int] = []
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() == _STEAM_PROCESS_NAME:
                pids.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return pids


def _can_terminate(pid: int) -> bool:
    """当前进程是否有权限结束 pid（用来判断 Steam 是否以更高权限运行）。"""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:  # noqa: BLE001
        return True


def requires_elevation_for_steam(steam_exe: Path) -> bool:
    """当前权限是否不足以控制 Steam（需要以管理员身份重新运行本程序）。

    判定（任一成立即需要）：
    - 当前不是管理员，且注册表兼容性标志把 steam.exe 设为 ``RUNASADMIN``
      （普通权限调用 steam.exe 会得到 WinError 740）；
    - 当前不是管理员，且有 steam.exe 进程正在运行但本进程无权结束它
      （说明 Steam 以管理员身份启动）。
    """
    if os.name != "nt" or is_elevated():
        return False
    for value in layers_for_exe(steam_exe):
        if "RUNASADMIN" in value.upper():
            logger.info("检测到 %s 的兼容性标志含 RUNASADMIN（以管理员身份运行）", steam_exe)
            return True
    for pid in _steam_pids():
        if not _can_terminate(pid):
            logger.info("Steam 进程 pid=%s 以更高权限运行，当前普通权限无法关闭它", pid)
            return True
    return False


def self_command(args: Sequence[str]) -> List[str]:
    """构造重新运行本程序的命令行（兼容 PyInstaller 打包与源码运行）。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, "-m", "steam_manager", *args]


def _shell_execute_runas(executable: str, parameters: str, directory: str) -> Tuple[bool, int, int]:
    """以管理员身份启动可执行文件并等待其退出。

    Returns:
        ``(ok, exit_code, error_code)``；ok=False 时 error_code 为 Win32 错误码
        （1223 表示用户在 UAC 弹窗取消）。
    """
    from ctypes import wintypes

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    info.fMask = 0x00000040 | 0x00000100  # SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = executable
    info.lpParameters = parameters or None
    info.lpDirectory = directory or None
    info.nShow = 1  # SW_SHOWNORMAL
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        return (False, 1, int(ctypes.get_last_error()))
    if not info.hProcess:
        return (True, 0, 0)
    try:
        kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)  # INFINITE
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code)):
            return (True, int(code.value), 0)
        return (True, 0, 0)
    finally:
        kernel32.CloseHandle(info.hProcess)


def relaunch_elevated(args: Sequence[str]) -> ElevationResult:
    """以管理员身份重新运行本程序（参数为 ``args``，不含程序名）并等待其结束。

    会触发一次 UAC 弹窗；用户点"是"后在新控制台窗口执行，本函数阻塞到该窗口结束。
    """
    if os.name != "nt":
        return ElevationResult(False, 1, "自动提权仅支持 Windows")
    cmd = self_command(args)
    parameters = subprocess.list2cmdline(cmd[1:])
    logger.info("请求以管理员身份重新运行：%s %s", cmd[0], parameters)
    try:
        ok, exit_code, error = _shell_execute_runas(cmd[0], parameters, os.getcwd())
    except OSError as exc:
        return ElevationResult(False, 1, f"请求管理员权限失败：{exc}")
    if not ok:
        if error == _ERROR_CANCELLED:
            return ElevationResult(False, 1, "已取消管理员授权（UAC 弹窗被关闭）")
        if error == _ERROR_ELEVATION_REQUIRED:
            return ElevationResult(False, 1, "系统拒绝提升权限（WinError 740）")
        return ElevationResult(False, 1, f"请求管理员权限失败（WinError {error}）")
    return ElevationResult(True, exit_code)
