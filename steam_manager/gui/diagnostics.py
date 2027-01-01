"""本地服务诊断：端口、代理、日志尾部、失败任务与排查建议。

供前端“连接异常 / 任务失败”弹窗和 ``/api/diagnostics`` 使用，也用于启动自检。
所有函数只读本地状态，不访问外网。
"""

from __future__ import annotations

import os
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from steam_manager import __version__
from steam_manager.config import Config
from steam_manager.storage.db import now_iso

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

BASE_SUGGESTIONS = [
    "确认启动服务的 cmd 窗口仍然开着；关闭窗口后服务会一起退出，请重新运行 开始使用.cmd。",
    "如果 cmd 提示端口被占用：程序会自动尝试下一个端口（8766、8767…），请以 cmd 窗口打印的地址为准。",
    "如果页面一直显示“连接中”：直接访问 http://127.0.0.1:8765/api/health ，能返回 {\"ok\": true} 说明服务正常，"
    "是浏览器或代理拦截了本地地址；请把 127.0.0.1、localhost 加入代理软件/扩展的绕过列表，或暂时关闭代理后刷新。",
    "仍无法解决：点“复制诊断信息”或“下载诊断报告”反馈日志，也可打开日志目录查看当日 gui 日志。",
]


def read_windows_system_proxy() -> Dict[str, Any]:
    """读取 Windows 当前用户的系统代理设置（WinINET）。"""
    info: Dict[str, Any] = {
        "supported": sys.platform == "win32",
        "enabled": False,
        "server": "",
        "override": "",
        "bypass_local": True,
    }
    if sys.platform != "win32":
        return info
    try:
        import winreg  # type: ignore
    except ImportError:
        return info
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:

            def _get(name: str) -> Any:
                try:
                    return winreg.QueryValueEx(key, name)[0]
                except OSError:
                    return None

            enabled = bool(_get("ProxyEnable"))
            server = str(_get("ProxyServer") or "")
            override = str(_get("ProxyOverride") or "")
    except OSError:
        return info
    info.update(
        enabled=enabled,
        server=server,
        override=override,
        bypass_local=proxy_bypasses_local(override),
    )
    return info


def proxy_bypasses_local(override: str) -> bool:
    """判断代理绕过列表是否覆盖 127.0.0.1 / localhost。"""
    for token in (override or "").split(";"):
        item = token.strip().lower()
        if not item:
            continue
        if item in {"<local>", "*", "127.0.0.1", "localhost", "127.*", "localhost:*"}:
            return True
        if item.startswith("127.") or item.startswith("localhost") or item.startswith("[::1]"):
            return True
    return False


def env_proxy_info() -> Dict[str, str]:
    """当前进程里的代理相关环境变量（非空项）。"""
    return {key: os.environ[key] for key in PROXY_ENV_KEYS if os.environ.get(key)}


def log_file_path(config_path: Optional[Path] = None) -> Path:
    """当日 GUI 日志文件路径。"""
    cfg = Config(config_path)
    return cfg.log_dir / f"gui-{date.today().isoformat()}.log"


def tail_lines(path: Path, lines: int = 40) -> List[str]:
    """读取文件末尾若干行（不存在/不可读返回空列表）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            data = handle.readlines()
    except OSError:
        return []
    return [line.rstrip("\r\n") for line in data[-max(1, int(lines)):] if line.strip()]


def local_health(host: str, port: int, *, timeout: float = 2.0) -> Dict[str, Any]:
    """绕过代理直连本机 ``/api/health``，确认服务自身可达。"""
    url = f"http://{host}:{port}/api/health"
    started = time.perf_counter()
    try:
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=False) as client:
            response = client.get(url)
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        return {
            "ok": response.status_code == 200,
            "status": response.status_code,
            "latency_ms": elapsed,
            "url": url,
        }
    except httpx.HTTPError as exc:
        return {"ok": False, "status": None, "latency_ms": None, "url": url, "error": str(exc)}


def _proxy_warnings(system_proxy: Dict[str, Any], env_proxy: Dict[str, str]) -> Tuple[List[str], List[str]]:
    """根据代理配置生成警告与建议。"""
    warnings: List[str] = []
    suggestions: List[str] = []
    if system_proxy.get("enabled") and not system_proxy.get("bypass_local", True):
        server = system_proxy.get("server") or "(未设置地址)"
        warnings.append(f"检测到 Windows 系统代理 {server}，但绕过列表未包含 127.0.0.1 / localhost。")
        suggestions.append(
            "在系统代理（或 FlClash/Clash 等代理软件）的绕过列表中加入 127.0.0.1、localhost，"
            "或暂时关闭“系统代理”后刷新页面。"
        )
    env_http = env_proxy.get("HTTP_PROXY") or env_proxy.get("http_proxy") or ""
    env_https = env_proxy.get("HTTPS_PROXY") or env_proxy.get("https_proxy") or ""
    no_proxy = (env_proxy.get("NO_PROXY") or env_proxy.get("no_proxy") or "").lower()
    if (env_http or env_https) and not any(tok in no_proxy for tok in ("127.0.0.1", "localhost", "*")):
        warnings.append(f"检测到环境变量代理（{env_http or env_https}）且 NO_PROXY 未包含 127.0.0.1 / localhost。")
        suggestions.append(
            "在启动服务的 cmd 窗口执行 set NO_PROXY=127.0.0.1,localhost,::1 后重新启动，"
            "或清除 HTTP_PROXY / HTTPS_PROXY 环境变量。"
        )
    return warnings, suggestions


def collect_diagnostics(
    config_path: Optional[Path] = None,
    *,
    server: Any = None,
    log_lines: int = 40,
) -> Dict[str, Any]:
    """收集服务诊断信息（进程、端口、网关、代理、日志尾部、失败任务）。"""
    cfg = Config(config_path)
    log_path = log_file_path(cfg.path)
    system_proxy = read_windows_system_proxy()
    env_proxy = env_proxy_info()
    warnings, suggestions = _proxy_warnings(system_proxy, env_proxy)
    suggestions = suggestions + list(BASE_SUGGESTIONS)

    report: Dict[str, Any] = {
        "time": now_iso(),
        "version": __version__,
        "pid": os.getpid(),
        "platform": sys.platform,
        "config_path": str(cfg.path),
        "data_dir": str(cfg.data_dir),
        "log_file": str(log_path),
        "log_exists": log_path.is_file(),
        "log_tail": tail_lines(log_path, log_lines),
        "system_proxy": system_proxy,
        "env_proxy": env_proxy,
        "service": {"reachable": None, "url": "", "port": None, "gateway": {}},
        "warnings": warnings,
        "suggestions": suggestions,
        "failed_jobs": [],
    }

    if server is not None:
        try:
            host, port = server.server_address[:2]
            url = f"http://{host}:{port}/"
            gw = getattr(server, "store_gateway", None)
            gateway: Dict[str, Any] = {}
            if gw is not None:
                gw_host, gw_port = gw.server_address[:2]
                gateway = {
                    "origin": gw.origin,
                    "host": gw_host,
                    "port": gw_port,
                    "running": bool(getattr(gw, "_thread", None) is not None),
                }
            health = local_health(host, port)
            report["service"] = {
                "reachable": bool(health.get("ok")),
                "url": url,
                "host": host,
                "port": port,
                "health": health,
                "gateway": gateway,
                "started_at": getattr(server, "started_at", ""),
                "session_check_running": bool(getattr(getattr(server, "session_guard", None), "running", False)),
            }
            if not health.get("ok"):
                warnings.append(f"本地自检未能直连 {url}api/health：{health.get('error') or health.get('status')}")
                suggestions.insert(0, "服务可能仍在启动或已卡住：请重新运行 开始使用.cmd，并查看下方日志。")
            try:
                jobs = server.jobs.list()
                report["failed_jobs"] = [
                    {
                        "id": job.get("id"),
                        "kind": job.get("kind"),
                        "title": job.get("title"),
                        "error": job.get("error"),
                        "finished_at": job.get("finished_at"),
                    }
                    for job in jobs
                    if job.get("status") == "failed"
                ][:8]
            except Exception:  # noqa: BLE001 - 诊断信息尽力而为
                pass
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"读取服务状态失败：{exc}")
    else:
        warnings.append("未连接服务实例（前端也可能无法访问 /api/diagnostics：请确认服务进程仍在运行）。")

    report["warnings"] = warnings
    report["suggestions"] = suggestions
    return report


def format_diagnostics_text(report: Dict[str, Any]) -> str:
    """把诊断字典格式化为可复制的纯文本报告。"""
    lines: List[str] = []
    lines.append("steam游戏管家 诊断报告")
    lines.append(f"时间: {report.get('time')}  版本: v{report.get('version')}  平台: {report.get('platform')}")
    lines.append(f"PID: {report.get('pid')}")
    lines.append(f"配置文件: {report.get('config_path')}")
    lines.append(f"日志文件: {report.get('log_file')}（存在: {report.get('log_exists')}）")
    service = report.get("service") or {}
    lines.append(
        f"服务地址: {service.get('url') or '-'}  端口: {service.get('port') or '-'}  "
        f"自检可达: {service.get('reachable')}  启动时间: {service.get('started_at') or '-'}"
    )
    gateway = service.get("gateway") or {}
    if gateway:
        lines.append(f"商店网关: {gateway.get('origin')}（运行: {gateway.get('running')}）")
    system_proxy = report.get("system_proxy") or {}
    lines.append(
        f"Windows 系统代理: 启用={system_proxy.get('enabled')} 地址={system_proxy.get('server') or '-'} "
        f"绕过本地={system_proxy.get('bypass_local')}"
    )
    env_proxy = report.get("env_proxy") or {}
    lines.append(f"环境变量代理: {env_proxy or '无'}")
    warnings = report.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("【检测到的异常】")
        lines.extend(f"- {item}" for item in warnings)
    suggestions = report.get("suggestions") or []
    if suggestions:
        lines.append("")
        lines.append("【排查建议】")
        lines.extend(f"{index}. {item}" for index, item in enumerate(suggestions, start=1))
    failed_jobs = report.get("failed_jobs") or []
    if failed_jobs:
        lines.append("")
        lines.append("【最近失败任务】")
        for job in failed_jobs:
            lines.append(f"- [{job.get('finished_at') or ''}] {job.get('title')}: {job.get('error') or ''}")
    log_tail = report.get("log_tail") or []
    lines.append("")
    lines.append("【最近日志】")
    lines.extend(log_tail[-40:] if log_tail else ["(暂无日志)"])
    return "\n".join(lines) + "\n"


def open_log_dir(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """在资源管理器中打开日志目录（仅 Windows 支持）。"""
    cfg = Config(config_path)
    directory = cfg.log_dir
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        return {"opened": False, "path": str(directory), "error": "当前系统不支持自动打开文件夹"}
    try:
        os.startfile(str(directory))  # type: ignore[attr-defined]
        return {"opened": True, "path": str(directory)}
    except OSError as exc:
        return {"opened": False, "path": str(directory), "error": str(exc)}
