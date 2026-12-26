"""交互式中文菜单：给不熟悉命令行的用户（Windows 便携版双击使用）。

菜单本身是 Python 代码，输出走 rich 控制台；启动时入口已把 stdio 切到 UTF-8，
因此不会像批处理文件那样在中文 Windows 的 GBK 控制台出现乱码或解析错误。
每条菜单项等价于执行本程序的一条子命令（以子进程方式运行，输出与直接敲命令一致）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Sequence

import typer

from steam_manager.cli import ui

InputFn = Callable[[str], str]
RunFn = Callable[[Sequence[str]], int]


def _menu_text() -> str:
    """主菜单文字。"""
    return "\n".join(
        [
            "============================================================",
            "  Steam 管家助手  v0.5.0  （Windows 便携版）",
            "============================================================",
            "   1. 查看命令帮助",
            "   2. 添加账号（别名 / SteamID64 / 钱包地区）",
            "   3. 查看账号列表",
            "   4. 扫码登录商店并保存 Cookie（需要手机 Steam 令牌）",
            "   5. 扫描愿望单并比价（仅预览，不修改 Steam）",
            "   6. 更新汇率（联网刷新汇率并重算已有报价）",
            "   7. 查看愿望单报告",
            "   8. 执行愿望单增删（会真正修改 Steam 愿望单）",
            "   9. 扫描游戏库（含 Steam 家庭组共享游戏与中文名）",
            "  10. 搜索游戏（中文名 / 英文名 / AppID）",
            "  11. 启动游戏（会切换 Steam 账号，谨慎）",
            "  12. 打开使用说明",
            "  13. 打开可视化界面（推荐：浏览器里看愿望单/游戏库/商店，可点击启动）",
            "  14. 账号密码 + 令牌登录（授权后自动绑定 SteamID / 钱包 / Web API Key）",
            "   0. 退出",
            "============================================================",
        ]
    )


def _self_command() -> List[str]:
    """返回重新调用本程序的命令前缀（兼容 PyInstaller 打包与源码运行）。"""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "steam_manager"]


def run_cli(args: Sequence[str]) -> int:
    """以子进程执行本程序的一条子命令，沿用当前控制台输入输出。"""
    try:
        return subprocess.run(_self_command() + list(args)).returncode
    except OSError as exc:
        ui.error(f"无法启动子命令：{exc}")
        return 1


def _ask(prompt: str, input_fn: InputFn) -> Optional[str]:
    """读取一行输入；EOF / Ctrl+C 返回 None 表示取消。"""
    try:
        return input_fn(prompt)
    except (EOFError, KeyboardInterrupt):
        return None


def _pause(input_fn: InputFn, out: Callable[[str], None]) -> None:
    out("")
    out("按回车返回主菜单…")
    try:
        input_fn("")
    except (EOFError, KeyboardInterrupt):
        pass


def _guide_path() -> Optional[Path]:
    """查找 使用说明.txt（优先 exe 同目录，其次当前目录）。"""
    candidates: List[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "使用说明.txt")
    candidates.append(Path.cwd() / "使用说明.txt")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _open_guide(out: Callable[[str], None]) -> None:
    """用系统默认程序打开 使用说明.txt。"""
    path = _guide_path()
    if path is None:
        out("未找到 使用说明.txt（请确认它与 steam-manager.exe 放在同一目录）。")
        return
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            out(f"使用说明位置：{path}")
    except OSError as exc:
        out(f"打开失败：{exc}；请手动打开 {path}")


def _cmd_add(input_fn: InputFn, run_fn: RunFn, out: Callable[[str], None]) -> None:
    """菜单 2：交互收集账号信息并调用 account add。"""
    out("[添加账号] 每项输入后回车；标“可留空”的直接回车；请勿输入空格。")
    fields = [
        ("label", "1/6 账号别名（英文/数字，如 main）：", True),
        ("sid", "2/6 SteamID64（17 位数字，个人资料 URL 中那串）：", True),
        ("login", "3/6 Steam 客户端登录名（可留空）：", False),
        ("country", "4/6 钱包地区代码，如 cn/tr/kz/ua/ru/bd（可留空）：", False),
        ("currency", "5/6 钱包货币，如 CNY/USD/KZT/UAH/RUB（可留空）：", False),
        ("apikey", "6/6 Steam Web API Key（可留空，游戏库扫描需要）：", False),
    ]
    values: dict = {}
    for key, prompt, required in fields:
        raw = _ask(prompt, input_fn)
        if raw is None:
            out("已取消。")
            return
        value = raw.strip()
        if required and not value:
            out("必填项不能为空，已取消添加。")
            return
        values[key] = value
    args = ["account", "add", "-l", values["label"], "--steam-id", values["sid"]]
    if values["login"]:
        args += ["--account-name", values["login"]]
    if values["country"]:
        args += ["--country", values["country"]]
    if values["currency"]:
        args += ["--currency", values["currency"]]
    if values["apikey"]:
        args += ["--web-api-key", values["apikey"]]
    run_fn(args)


def _cmd_login(input_fn: InputFn, run_fn: RunFn, out: Callable[[str], None]) -> None:
    """菜单 4：扫码登录商店。"""
    out("[扫码登录商店] 会自动打开本地授权网页并逐个显示二维码；")
    out("用手机 Steam App 的「Steam 令牌」扫码确认。直接回车 = 所有尚未保存商店 Cookie 的启用账号。")
    raw = _ask("要登录的账号别名（多个用空格分隔，可留空）：", input_fn)
    if raw is None:
        out("已取消。")
        return
    labels = raw.split()
    run_fn(["account", "login", *labels])


def _cmd_login_password(input_fn: InputFn, run_fn: RunFn, out: Callable[[str], None]) -> None:
    """菜单 14：账号密码 + 令牌登录，并在授权后自动绑定账号信息。

    密码不经过菜单参数传递（避免进入命令行/进程列表），由子命令交互时隐藏输入。
    """
    out("[账号密码 + 令牌登录] 启动后按提示输入密码（不回显）；")
    out("登录成功后自动获取并绑定 Steam 客户端登录名、SteamID、钱包地区/货币与 Web API Key。")
    label = _ask("账号别名（已有账号可直接复用，新建账号必填）：", input_fn)
    if label is None:
        out("已取消。")
        return
    login_name = _ask("Steam 登录名（已有账号可留空，自动复用）：", input_fn)
    if login_name is None:
        out("已取消。")
        return
    guard_code = _ask("Steam Guard 5 位令牌 / 邮箱验证码（可留空，已配 shared_secret 会自动生成）：", input_fn)
    if guard_code is None:
        out("已取消。")
        return
    create_key = _ask("是否允许自动创建 Web API Key（仅在该账号尚未注册时）？[y/N]：", input_fn)
    if create_key is None:
        out("已取消。")
        return
    save_pwd = _ask("是否加密保存密码到本机？[y/N]：", input_fn)
    if save_pwd is None:
        out("已取消。")
        return
    args = ["account", "login-password", "--auto-bind"]
    if label.strip():
        args += ["--label", label.strip()]
    if login_name.strip():
        args += ["--account-name", login_name.strip()]
    if guard_code.strip():
        args += ["--guard-code", guard_code.strip()]
    if create_key.strip().upper() in ("Y", "YES"):
        args.append("--create-api-key")
    if save_pwd.strip().upper() in ("Y", "YES"):
        args.append("--save-password")
    run_fn(args)


def _cmd_search(input_fn: InputFn, run_fn: RunFn, out: Callable[[str], None]) -> None:
    """菜单 10：搜索游戏库。"""
    raw = _ask("输入游戏名关键字（中文名 / 英文名 / 常见俗称均可）或 AppID：", input_fn)
    if raw is None or not raw.strip():
        out("已取消。")
        return
    run_fn(["search", raw.strip()])


def _cmd_launch(input_fn: InputFn, run_fn: RunFn, out: Callable[[str], None]) -> None:
    """菜单 11：启动游戏（含账号切换提醒）。"""
    out("[启动游戏] 会先关闭 Steam，切换账号配置后重新启动 Steam（首次会自动备份 loginusers.vdf）。")
    out("若对应账号启用了 Steam Guard，请在 Steam 窗口按提示完成验证（程序会自动等待，无需在此按回车）。")
    raw = _ask("输入游戏名关键字（中文名 / 英文名 / AppID 均可）：", input_fn)
    if raw is None or not raw.strip():
        out("已取消。")
        return
    run_fn(["launch", raw.strip()])


def interactive_menu(
    *,
    input_fn: InputFn = input,
    run_fn: RunFn = run_cli,
    out: Callable[[str], None] = ui.console.print,
) -> int:
    """运行交互式菜单主循环，返回进程退出码。

    Args:
        input_fn: 读取一行输入的函数（测试注入用）
        run_fn: 执行一条子命令的函数（测试注入用）
        out: 输出一行文字的函数（测试注入用）
    """
    while True:
        out(_menu_text())
        try:
            raw = input_fn("请输入序号后回车：")
        except (EOFError, KeyboardInterrupt):
            out("")
            return 0
        choice = raw.strip()
        if choice in ("0", "q", "Q", "exit", "quit"):
            out("再见！")
            return 0
        if choice == "1":
            run_fn(["--help"])
        elif choice == "2":
            _cmd_add(input_fn, run_fn, out)
        elif choice == "3":
            run_fn(["account", "list"])
        elif choice == "4":
            _cmd_login(input_fn, run_fn, out)
        elif choice == "5":
            out("[预览比价] 正在抓取愿望单与各地区报价（每请求随机等待 1~2 秒，可能需要几分钟）…")
            out("提示：当天首次同步会自动获取今日汇率；如需强制刷新汇率请选第 6 项。")
            run_fn(["wishlist", "sync", "--dry-run"])
        elif choice == "6":
            out("[更新汇率] 联网刷新各账号货币的最新汇率，并按新汇率重算已有报价…")
            run_fn(["rates", "refresh"])
        elif choice == "7":
            run_fn(["wishlist", "report", "--limit", "50", "--history", "8"])
        elif choice == "8":
            out("[真正增删] 警告：会真实修改 Steam 愿望单！建议先做过第 5 项预览并核对清单。")
            confirm = _ask("确认执行请输入 YES（直接回车返回）：", input_fn)
            if confirm is None or confirm.strip().upper() != "YES":
                out("已取消。")
            else:
                run_fn(["wishlist", "sync"])
        elif choice == "9":
            out("[扫描游戏库] 直接拥有游戏需要 Web API Key；家庭组共享游戏使用已保存的商店登录会话。")
            run_fn(["library", "scan"])
        elif choice == "10":
            _cmd_search(input_fn, run_fn, out)
        elif choice == "11":
            _cmd_launch(input_fn, run_fn, out)
        elif choice == "12":
            _open_guide(out)
            continue  # 打开说明后直接回主菜单，不等回车
        elif choice == "13":
            out("[可视化界面] 启动本地服务并自动打开浏览器；关闭浏览器页面不会结束服务。")
            out("按 Ctrl+C 可停止服务并回到本菜单。")
            run_fn(["gui"])
        elif choice == "14":
            _cmd_login_password(input_fn, run_fn, out)
        else:
            out("输入无效，请重新选择。")
        _pause(input_fn, out)


def menu_command() -> None:
    """打开交互式中文菜单（供 Windows 便携版双击使用）。"""
    code = interactive_menu()
    if code:
        raise typer.Exit(code=code)
