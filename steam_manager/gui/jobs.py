"""可视化界面的后台任务：日志流式收集 + 顺序执行（同一时刻只跑一个重任务）。"""

from __future__ import annotations

import io
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rich.console import Console

from steam_manager.cli.context import AppContext
from steam_manager.gui.data import RATE_SOURCE_TEXT, base_symbol, format_local_price
from steam_manager.library.localizer import AppNameLocalizer
from steam_manager.steam_api.errors import SteamError
from steam_manager.steampy.service import sync_steampy_prices
from steam_manager.storage.db import now_iso
from steam_manager.switcher import elevation
from steam_manager.switcher import installed as game_installed
from steam_manager.switcher.paths import steam_exe_path
from steam_manager.wishlist.comparator import (
    ACTION_ADD,
    ACTION_REMOVE,
    PlannedAction,
    plan_app_decision,
)

JobRunner = Callable[[AppContext, "Job"], Optional[Dict[str, Any]]]

# 上次比价预演计划的 settings 键与有效期：1 小时内执行增删可直接复用，无需重新扫描
LAST_PLAN_KEY = "wishlist_last_plan"
LAST_FAILED_KEY = "wishlist_failed_actions"
PLAN_FRESH_SECONDS = 3600
logger = logging.getLogger(__name__)


class JobBusyError(RuntimeError):
    """已有任务正在执行（兼容旧接口；现在任务改为入队而非拒绝）。"""


class JobCancelledError(RuntimeError):
    """任务被用户主动终止。"""


@dataclass
class Job:
    """一次后台任务（日志行 + 进度 + 结果 + 状态）。

    status: queued / running / cancelling / success / failed / cancelled
    """

    id: str
    kind: str
    title: str
    status: str = "queued"
    lines: List[Dict[str, str]] = field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: str = field(default_factory=now_iso)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    progress: int = 0
    progress_text: str = ""
    cancel_requested: bool = False
    needs_confirm: bool = False
    confirm_message: str = ""
    queue_position: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _confirm_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _confirm_value: Optional[bool] = None
    _runner: Any = field(default=None, repr=False)
    _cancel_hook: Any = field(default=None, repr=False)

    def log(self, text: str, level: str = "info") -> None:
        """追加一行日志，并同步写入带时间戳的后台运行日志（cmd 窗口 + 日志文件）。"""
        now = datetime.now()
        line = {
            "time": now.strftime("%H:%M:%S"),
            "level": level,
            "text": str(text),
        }
        with self._lock:
            self.lines.append(line)
            if len(self.lines) > 2000:
                del self.lines[:500]
        log_level = {"warn": logging.WARNING, "error": logging.ERROR, "success": logging.INFO}.get(
            level, logging.INFO
        )
        logger.log(log_level, "[%s] %s", self.title, text)

    def warn(self, text: str) -> None:
        """告警回调（传给业务服务的 warn 参数）。"""
        self.log(text, "warn")

    def set_progress(self, percent: int, text: str = "") -> None:
        """更新任务进度（0~100）与进度说明。"""
        with self._lock:
            self.progress = max(0, min(100, int(percent)))
            if text:
                self.progress_text = text

    def check_cancel(self) -> None:
        """在耗时循环中执行协作式取消检查。

        Raises:
            JobCancelledError: 用户已请求终止任务。
        """
        if self._cancel_event.is_set() or self.cancel_requested:
            raise JobCancelledError("任务已被用户终止")

    def wait_or_cancel(self, seconds: float, interval: float = 0.2) -> bool:
        """等待一段时间；被终止时立即返回 False。"""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            self.check_cancel()
            if self._cancel_event.wait(min(interval, max(0.0, deadline - time.monotonic()))):
                self.check_cancel()
        self.check_cancel()
        return True

    def request_confirmation(self, message: str, *, timeout: float = 600.0) -> Optional[bool]:
        """暂停任务等待用户在任务队列窗口确认（如“未下载游戏，是否下载”）。

        Returns:
            True=用户确认，False=用户拒绝，None=超时或任务被终止。
        """
        with self._lock:
            self.needs_confirm = True
            self.confirm_message = message
            self.progress_text = "等待用户确认"
            self._confirm_event.clear()
            self._confirm_value = None
        self.log(message, "warn")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._cancel_event.wait(0.2):
                self.check_cancel()
            if self._confirm_event.is_set():
                with self._lock:
                    value = self._confirm_value
                    self.needs_confirm = False
                    self.confirm_message = ""
                    self._confirm_event.clear()
                    self._confirm_value = None
                return value
        with self._lock:
            self.needs_confirm = False
            self.confirm_message = ""
        return None

    def submit_confirmation(self, value: bool) -> bool:
        """提交用户确认结果。"""
        with self._lock:
            if not self.needs_confirm:
                return False
            self._confirm_value = bool(value)
            self._confirm_event.set()
            return True

    def snapshot(self) -> Dict[str, Any]:
        """可 JSON 序列化的状态快照。"""
        with self._lock:
            lines = list(self.lines)
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "lines": lines,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "progress": self.progress,
            "progress_text": self.progress_text,
            "cancel_requested": self.cancel_requested,
            "needs_confirm": self.needs_confirm,
            "confirm_message": self.confirm_message,
            "queue_position": self.queue_position,
        }


def finish_external_job(
    job: Job,
    *,
    status: str,
    result: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
    message: str = "",
) -> None:
    """结束一个由交互式流程驱动的任务条目（见 :meth:`JobManager.track_external`）。

    Args:
        job: 任务对象
        status: ``success`` / ``failed`` / ``cancelled``
        result: 成功时的结果摘要
        error: 失败原因
        message: 成功时显示的一句话结果（也写入日志）
    """
    with job._lock:
        if job.status in ("success", "failed", "cancelled"):
            return
        job.status = status
        job.result = result if status == "success" else None
        job.error = error if status == "failed" else None
        job.finished_at = now_iso()
        job.needs_confirm = False
        job._cancel_hook = None
        if status == "success":
            job.progress = 100
            job.progress_text = "已完成"
    if status == "success":
        job.log(message or "任务完成。", "success")
    elif status == "failed":
        job.log(error or "任务失败", "error")
    else:
        job.log("任务已终止", "warn")


class JobManager:
    """后台任务队列：提交即入队，串行执行（避免并发修改 Steam 状态），支持取消与进度查询。"""

    def __init__(self, config_path: Optional[Path], max_jobs: int = 60) -> None:
        self._config_path = config_path
        self._max_jobs = max(1, int(max_jobs))
        self._lock = threading.RLock()
        self._jobs: Dict[str, Job] = {}
        self._order: List[str] = []
        self._pending: List[str] = []
        self._active: Optional[Job] = None
        self._seq = 0

    def active_snapshot(self) -> Optional[Dict[str, Any]]:
        """正在运行的任务快照；没有则返回 None。"""
        with self._lock:
            if self._active is not None and self._active.status in ("running", "cancelling"):
                return self._active.snapshot()
            return None

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        """按 ID 取任务快照。"""
        with self._lock:
            job = self._jobs.get(job_id)
            return job.snapshot() if job is not None else None

    def list(self) -> List[Dict[str, Any]]:
        """最近的任务列表（新的在前）。"""
        with self._lock:
            jobs = [self._jobs[job_id] for job_id in reversed(self._order) if job_id in self._jobs]
            for index, job_id in enumerate(self._pending, start=1):
                job = self._jobs.get(job_id)
                if job is not None:
                    job.queue_position = index
        return [job.snapshot() for job in jobs]

    def summary(self) -> Dict[str, int]:
        """任务队列概览统计。"""
        with self._lock:
            jobs = [self._jobs[jid] for jid in self._order if jid in self._jobs]
        return {
            "total": len(jobs),
            "queued": sum(1 for j in jobs if j.status == "queued"),
            "running": sum(1 for j in jobs if j.status in ("running", "cancelling")),
            "success": sum(1 for j in jobs if j.status == "success"),
            "failed": sum(1 for j in jobs if j.status == "failed"),
            "cancelled": sum(1 for j in jobs if j.status == "cancelled"),
        }

    def submit(self, kind: str, title: str, runner: JobRunner) -> Dict[str, Any]:
        """把任务加入队列；若无正在执行的任务则立即启动。"""
        with self._lock:
            self._seq += 1
            job = Job(id=f"j{self._seq:04d}-{int(time.time())}", kind=kind, title=title, _runner=runner)
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._pending.append(job.id)
            job.queue_position = len(self._pending)
            job.log(f"任务已加入队列（当前排队第 {job.queue_position} 位）")
            while len(self._order) > self._max_jobs:
                old_id = self._order.pop(0)
                self._jobs.pop(old_id, None)
                if old_id in self._pending:
                    self._pending.remove(old_id)
            self._pump_locked()
            return job.snapshot()

    def cancel(self, job_id: str) -> Dict[str, Any]:
        """取消排队中的任务，或请求终止正在运行的任务。"""
        hook = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"任务不存在：{job_id}")
            if job.status == "queued":
                if job_id in self._pending:
                    self._pending.remove(job_id)
                job.cancel_requested = True
                job.status = "cancelled"
                job.finished_at = now_iso()
                job.queue_position = 0
                job.log("任务已在队列中取消（未开始执行）", "warn")
                return job.snapshot()
            if job.status in ("running", "cancelling"):
                job.cancel_requested = True
                job._cancel_event.set()
                job._confirm_event.set()
                if job.status != "cancelling":
                    job.status = "cancelling"
                    job.log("收到终止指令，正在安全中止当前步骤…", "warn")
                hook = job._cancel_hook
                snapshot = job.snapshot()
            else:
                return job.snapshot()
        if hook is not None:
            # 交互式外部任务（扫码/密码登录）：终止任务即停止登录流程（锁外调用，避免阻塞队列查询）
            try:
                hook()
            except Exception as exc:  # noqa: BLE001 - 终止钩子失败不影响取消结果
                logger.debug("任务 [%s] 的取消钩子执行失败：%s", job_id, exc)
        return snapshot

    def track_external(
        self,
        kind: str,
        title: str,
        *,
        cancel_hook: Optional[Callable[[], None]] = None,
    ) -> Job:
        """登记一个由交互式流程（扫码/密码登录）驱动的任务队列条目。

        这类任务不占用串行执行槽（不阻塞也不被其他任务阻塞），只用于在任务队列中
        展示进度/日志，并允许用户从任务队列终止它（触发 ``cancel_hook``）。
        调用方负责在流程结束时调用 :func:`finish_external_job` 收尾。
        """
        with self._lock:
            self._seq += 1
            job = Job(id=f"j{self._seq:04d}-{int(time.time())}", kind=kind, title=title)
            job.status = "running"
            job.started_at = now_iso()
            job._cancel_hook = cancel_hook
            job.log("任务已加入队列（交互式流程，实时同步进度）")
            job.log("开始执行任务…")
            self._jobs[job.id] = job
            self._order.append(job.id)
            while len(self._order) > self._max_jobs:
                old_id = self._order.pop(0)
                self._jobs.pop(old_id, None)
                if old_id in self._pending:
                    self._pending.remove(old_id)
            return job

    def _pump_locked(self) -> None:
        """在所有排队任务中启动下一个（调用方需持有 self._lock）。"""
        if self._active is not None and self._active.status in ("running", "cancelling"):
            return
        while self._pending:
            job_id = self._pending.pop(0)
            job = self._jobs.get(job_id)
            if job is None or job.status != "queued":
                continue
            job.queue_position = 0
            job.status = "running"
            job.started_at = now_iso()
            job.log("开始执行任务…")
            self._active = job
            runner = job._runner
            job._runner = None
            threading.Thread(target=self._run, args=(job, runner), name=f"job-{job.kind}", daemon=True).start()
            return
        self._active = None

    def _run(self, job: Job, runner: JobRunner) -> None:
        """在后台线程中创建独立 AppContext 执行任务。"""
        ctx: Optional[AppContext] = None
        try:
            quiet = Console(
                file=io.StringIO(), width=160, force_terminal=False, no_color=True, highlight=False
            )
            ctx = AppContext.create(self._config_path, console=quiet)
            ctx.warn = job.warn  # type: ignore[method-assign] - 实例属性覆盖默认 warn（写入日志）
            job.check_cancel()
            result = runner(ctx, job)
            job.check_cancel()
            if isinstance(result, dict):
                job.result = result
            job.status = "success"
            job.set_progress(100, "已完成")
            job.log("任务完成。", "success")
        except JobCancelledError:
            job.status = "cancelled"
            job.error = "任务已被用户终止"
            job.log("任务已终止。", "warn")
        except Exception as exc:  # noqa: BLE001 - 任何异常都要变成任务失败而不是线程崩溃
            job.error = str(exc) or type(exc).__name__
            job.status = "failed"
            job.log(job.error, "error")
        finally:
            job.finished_at = now_iso()
            job.needs_confirm = False
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._active = None
                self._pump_locked()


# ---------------------------------------------------------------------- 任务实现
def job_wishlist_sync(
    ctx: AppContext,
    job: Job,
    *,
    dry_run: bool,
    force_rates: bool = False,
    use_cached_plan: bool = True,
    retry_failed: bool = True,
) -> Dict[str, Any]:
    """愿望单扫描 + 比价 + 计划（dry_run）或真正执行增删。

    执行增删时若 1 小时内已成功执行过扫描比价（DRY-RUN），直接复用上次预演计划，
    跳过约 1–2 分钟的重新扫描；传 ``use_cached_plan=False`` 可强制重新扫描。
    """
    if not dry_run and retry_failed:
        pending_failed = _load_failed_actions(ctx)
        if pending_failed is not None:
            return _execute_failed_actions(ctx, job, pending_failed)
    if not dry_run and use_cached_plan:
        cached = _load_fresh_plan(ctx, job)
        if cached is not None:
            return _execute_cached_plan(ctx, job, cached, force_rates=force_rates)
    service = ctx.wishlist_service()
    mode = "预览比价（DRY-RUN，不修改 Steam）" if dry_run else "执行愿望单增删（会真正修改 Steam 愿望单）"
    symbol = base_symbol(ctx)
    job.set_progress(5, "准备扫描愿望单")
    job.log(
        f"开始{mode}；容差 {symbol}{service.tolerance_cny:.2f}；每请求随机延迟 "
        f"{ctx.retry_policy.min_delay:g}–{ctx.retry_policy.max_delay:g} 秒，失败最多重试 {ctx.retry_policy.max_retries} 次"
    )
    if force_rates:
        job.log("已请求强制刷新今日汇率（ignore 今日缓存）")

    last_progress_text = {"value": ""}

    def on_progress(percent: int, text: str) -> None:
        job.set_progress(percent, text)
        # 只记录阶段/账号级进度日志，避免与逐条成功/失败日志重复刷屏
        if text and text != last_progress_text["value"] and not text.startswith(("添加 [", "移除 [")):
            last_progress_text["value"] = text
            job.log(text)

    outcome = service.sync(
        dry_run=dry_run,
        force_rates=force_rates,
        cancel_check=job.check_cancel,
        on_progress=on_progress,
    )
    job.check_cancel()
    steampy_stats: Optional[Dict[str, Any]] = None
    if bool(ctx.config.get("steampy.enabled", True)):
        py_appids = sorted({decision.appid for decision in outcome.decisions})
        if py_appids:
            total_py = len(py_appids)
            job.set_progress(89, f"同步 SteamPY 价格（{total_py} 款）…")
            job.log(f"同步 SteamPY 价格（steampy.com）：共 {total_py} 款，按配置阈值 {float(ctx.config.get('steampy.low_price_ratio', 0.70)) * 100:.0f}% 标记低价 Key")

            def on_py_progress(done: int, total: int, text: str) -> None:
                job.set_progress(89 + int(4 * done / max(1, total)), f"同步 SteamPY 价格 {done}/{total}")
                if done == 1 or done == total or done % 20 == 0:
                    job.log(text)

            try:
                py_report = sync_steampy_prices(
                    ctx,
                    py_appids,
                    on_progress=on_py_progress,
                    cancel_check=job.check_cancel,
                )
                steampy_stats = py_report.as_dict()
                job.log(
                    f"SteamPY 价格同步完成：找到 {py_report.found} 款，未录入 {py_report.not_found} 款，"
                    f"失败 {py_report.failed} 款，缓存命中 {py_report.from_cache} 款"
                )
            except JobCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - SteamPY 属于增强信息，失败不影响愿望单主流程
                logger.warning("SteamPY 价格同步失败（不影响愿望单比价）：%s", exc)
                job.warn(f"SteamPY 价格同步失败（不影响愿望单比价）：{exc}")
                steampy_stats = {"enabled": True, "error": str(exc)}
    job.check_cancel()
    job.set_progress(93, "生成比价决策")
    summary = outcome.scan
    scanned_text = "、".join(
        f"{label}({summary.item_counts.get(label, 0)})" for label in summary.scanned
    ) or "无"
    job.log(f"扫描完成账号：{scanned_text}；补探测报价 {outcome.probed_quotes} 条；按当前汇率重算 {outcome.repriced_quotes} 条")
    for label, reason in summary.skipped:
        job.warn(f"跳过账号 [{label}]（不参与比价，也不会被增删）：{reason}")

    labels = {a.id: a.label for a in ctx.repos.accounts.list_all()}
    add_planned = remove_planned = 0
    decisions_total = max(1, len(outcome.decisions))
    for index, decision in enumerate(outcome.decisions, start=1):
        job.check_cancel()
        if index == 1 or index % 20 == 0 or index == decisions_total:
            job.set_progress(93 + int(3 * index / decisions_total), f"输出比价决策 {index}/{decisions_total}")
        name = decision.game_name or f"App {decision.appid}"
        min_price = f"{symbol}{decision.min_price_cny:.2f}" if decision.min_price_cny is not None else "-"
        targets = "、".join(labels.get(i, f"#{i}") for i in decision.target_account_ids) or "无"
        action_text = "、".join(
            f"{'+' if a.action == ACTION_ADD else '-'} {a.account_label}" for a in decision.actions
        ) or "无需操作"
        add_planned += sum(1 for a in decision.actions if a.action == ACTION_ADD)
        remove_planned += sum(1 for a in decision.actions if a.action == ACTION_REMOVE)
        job.log(f"{name}（AppID {decision.appid}）｜最低价 {min_price}｜目标账号：{targets}｜计划：{action_text}")
        for note in decision.notes:
            job.log(f"    说明：{note}")

    execution = outcome.execution
    planned = execution.planned if execution else []
    if not dry_run and execution is not None:
        if execution.failed:
            _save_failed_actions(ctx, execution.failed)
        else:
            _clear_failed_actions(ctx)
    job.set_progress(96, "等待执行增删" if not dry_run else "即将完成")
    if not planned:
        job.log("无需执行任何增删操作：当前愿望单已满足比价规则，或没有可用报价。", "success")
        return {
            "dry_run": dry_run,
            "scanned": summary.scanned,
            "skipped": len(summary.skipped),
            "planned_adds": 0,
            "planned_removes": 0,
            "executed_ok": 0,
            "executed_failed": 0,
            "steampy": steampy_stats,
        }

    if dry_run:
        for index, action in enumerate(planned, start=1):
            job.check_cancel()
            job.set_progress(96 + int(4 * index / max(1, len(planned))), f"生成计划 {index}/{len(planned)}")
            mark = "+ 添加" if action.action == ACTION_ADD else "- 移除"
            price = f"{symbol}{action.price_cny:.2f}" if action.price_cny is not None else "-"
            job.log(f"计划：{mark} [{action.account_label}] {action.game_name or 'App ' + str(action.appid)}（报价 {price}）")
        job.log(f"DRY-RUN 共计划 {len(planned)} 条操作（未修改 Steam）；可点“执行增删”应用到 Steam。", "success")
        _save_plan(ctx, planned, add_planned, remove_planned)
        _clear_failed_actions(ctx)
        return {
            "dry_run": True,
            "scanned": summary.scanned,
            "skipped": len(summary.skipped),
            "planned_adds": add_planned,
            "planned_removes": remove_planned,
            "executed_ok": 0,
            "executed_failed": 0,
            "steampy": steampy_stats,
        }

    failed_keys = {}
    if execution:
        for action, reason in execution.failed:
            failed_keys[(action.account_id, action.action, action.appid)] = reason
            job.warn(f"失败：[{action.account_label}] {action.action} {action.appid} — {reason}")
    succeeded = 0
    if execution:
        for action in execution.succeeded:
            succeeded += 1
            job.log(f"成功：[{action.account_label}] {'添加' if action.action == ACTION_ADD else '移除'} {action.game_name or action.appid}", "success")
    failed = len(execution.failed) if execution else 0
    job.log(f"执行结果：成功 {succeeded} 条，失败 {failed} 条。")
    result = {
        "dry_run": False,
        "scanned": summary.scanned,
        "skipped": len(summary.skipped),
        "planned_adds": add_planned,
        "planned_removes": remove_planned,
        "executed_ok": succeeded,
        "executed_failed": failed,
        "steampy": steampy_stats,
    }
    job.result = result
    if failed:
        raise RuntimeError(f"有 {failed} 条操作失败（详见日志；常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）")
    return result


def _load_fresh_plan(ctx: AppContext, job: Job) -> Optional[Dict[str, Any]]:
    """读取仍在 1 小时有效期内的上次比价预演计划；过期/损坏返回 None。"""
    saved = ctx.repos.settings.get_json(LAST_PLAN_KEY)
    if not isinstance(saved, dict) or not saved.get("actions"):
        return None
    try:
        saved_at = datetime.strptime(str(saved.get("at") or ""), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    age = (datetime.now() - saved_at).total_seconds()
    if age < 0 or age > PLAN_FRESH_SECONDS:
        return None
    job.log(
        f"检测到 {int(age // 60)} 分钟前刚完成扫描比价（{saved.get('planned_adds', 0)} 加 / "
        f"{saved.get('planned_removes', 0)} 删），直接使用上次预演计划执行，跳过重新扫描；"
        "如需按最新数据执行，请先运行「扫描愿望单并比价」。"
    )
    return saved


def _execute_cached_plan(
    ctx: AppContext, job: Job, saved: Dict[str, Any], *, force_rates: bool
) -> Dict[str, Any]:
    """跳过扫描，直接执行上次预演计划中的动作。"""
    service = ctx.wishlist_service()
    actions: List[PlannedAction] = []
    for item in saved.get("actions") or []:
        try:
            actions.append(
                PlannedAction(
                    appid=int(item["appid"]),
                    game_name=item.get("game_name") or None,
                    account_id=int(item["account_id"]),
                    account_label=str(item.get("account_label") or ""),
                    action=str(item.get("action") or ""),
                    price_cny=item.get("price_cny"),
                    reason=str(item.get("reason") or ""),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            job.warn(f"上次计划中有无法解析的条目，已跳过：{exc}")
    if not actions:
        job.log("上次预演计划为空或无法解析，将重新扫描。", "warn")
        return job_wishlist_sync(ctx, job, dry_run=False, force_rates=force_rates, use_cached_plan=False)

    job.set_progress(80, f"按上次预演计划执行 {len(actions)} 项操作…")

    def exec_progress(done: int, total: int, message: str) -> None:
        job.set_progress(80 + int(18 * done / max(1, total)), message)

    try:
        execution = service.executor.execute(
            actions, dry_run=False, cancel_check=job.check_cancel, on_progress=exec_progress
        )
    except SteamError as exc:
        report = getattr(exc, "report", None)
        if report is not None:
            _save_failed_actions(ctx, report.failed)
        raise
    if execution.failed:
        _save_failed_actions(ctx, execution.failed)
    else:
        _clear_failed_actions(ctx)
    for action, reason in execution.failed:
        job.warn(f"失败：[{action.account_label}] {action.action} {action.appid} — {reason}")
    for action in execution.succeeded:
        job.log(
            f"成功：[{action.account_label}] {'添加' if action.action == ACTION_ADD else '移除'} "
            f"{action.game_name or action.appid}",
            "success",
        )
    failed = len(execution.failed)
    job.log(f"执行结果：成功 {len(execution.succeeded)} 条，失败 {failed} 条。")
    result = {
        "dry_run": False,
        "from_cached_plan": True,
        "plan_age_minutes": int((datetime.now() - datetime.strptime(str(saved.get("at")), "%Y-%m-%d %H:%M:%S")).total_seconds() // 60),
        "scanned": [],
        "skipped": 0,
        "planned_adds": int(saved.get("planned_adds") or 0),
        "planned_removes": int(saved.get("planned_removes") or 0),
        "executed_ok": len(execution.succeeded),
        "executed_failed": failed,
        "steampy": {"enabled": bool(ctx.config.get("steampy.enabled", True)), "cached": True},
    }
    job.result = result
    if failed:
        raise RuntimeError(
            f"有 {failed} 条操作失败（详见日志；常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）"
        )
    return result


def _save_failed_actions(ctx: AppContext, failed: List[Tuple[PlannedAction, str]]) -> None:
    """保存失败动作，供二次执行只跑失败部分（不重复执行已成功动作）。"""
    if not failed:
        _clear_failed_actions(ctx)
        return
    payload = {
        "at": now_iso(),
        "actions": [
            {
                "appid": action.appid,
                "game_name": action.game_name,
                "account_id": action.account_id,
                "account_label": action.account_label,
                "action": action.action,
                "price_cny": action.price_cny,
                "reason": action.reason,
                "last_error": reason,
            }
            for action, reason in failed
        ],
    }
    try:
        ctx.repos.settings.set_json(LAST_FAILED_KEY, payload)
        logger.info("已记录 %d 条失败动作，二次执行将只重试这些项", len(failed))
    except Exception as exc:  # noqa: BLE001
        logger.debug("保存失败动作失败：%s", exc)


def _clear_failed_actions(ctx: AppContext) -> None:
    """清空失败动作记录。"""
    try:
        ctx.repos.settings.set_json(LAST_FAILED_KEY, {})
    except Exception:  # noqa: BLE001
        pass


def _load_failed_actions(ctx: AppContext) -> Optional[List[Dict[str, Any]]]:
    """读取尚未重试成功的失败动作（最近 24 小时内）。"""
    saved = ctx.repos.settings.get_json(LAST_FAILED_KEY)
    if not isinstance(saved, dict) or not saved.get("actions"):
        return None
    try:
        saved_at = datetime.strptime(str(saved.get("at") or ""), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    if (datetime.now() - saved_at).total_seconds() > 86400:
        return None
    return list(saved["actions"])


def _execute_failed_actions(ctx: AppContext, job: "Job", items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """只执行上次失败的愿望单动作，跳过已成功项，避免重复操作产生错误。"""
    service = ctx.wishlist_service()
    actions: List[PlannedAction] = []
    for item in items:
        try:
            actions.append(
                PlannedAction(
                    appid=int(item["appid"]),
                    game_name=item.get("game_name") or None,
                    account_id=int(item["account_id"]),
                    account_label=str(item.get("account_label") or ""),
                    action=str(item.get("action") or ""),
                    price_cny=item.get("price_cny"),
                    reason=str(item.get("reason") or ""),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    if not actions:
        _clear_failed_actions(ctx)
        return job_wishlist_sync(ctx, job, dry_run=False, retry_failed=False)

    job.log(
        f"检测到上次执行有 {len(actions)} 条失败动作，本次<b>只重试失败部分</b>、"
        "不重复执行已成功的操作（避免重复增删导致报错）。"
    )
    job.set_progress(75, f"重试失败的 {len(actions)} 条操作…")

    def exec_progress(done: int, total: int, message: str) -> None:
        job.set_progress(75 + int(23 * done / max(1, total)), message)

    try:
        execution = service.executor.execute(
            actions, dry_run=False, cancel_check=job.check_cancel, on_progress=exec_progress
        )
    except SteamError as exc:
        report = getattr(exc, "report", None)
        if report is not None:
            _save_failed_actions(ctx, report.failed)
        raise
    if execution.failed:
        _save_failed_actions(ctx, execution.failed)
    else:
        _clear_failed_actions(ctx)
    for action, reason in execution.failed:
        job.warn(f"重试失败：[{action.account_label}] {action.action} {action.appid} — {reason}")
    for action in execution.succeeded:
        job.log(
            f"重试成功：[{action.account_label}] {'添加' if action.action == ACTION_ADD else '移除'} "
            f"{action.game_name or action.appid}",
            "success",
        )
    failed = len(execution.failed)
    job.log(f"失败项重试结果：成功 {len(execution.succeeded)} 条，仍失败 {failed} 条。")
    result = {
        "dry_run": False,
        "retry_failed_only": True,
        "from_cached_plan": False,
        "scanned": [],
        "skipped": 0,
        "planned_adds": 0,
        "planned_removes": 0,
        "executed_ok": len(execution.succeeded),
        "executed_failed": failed,
        "steampy": {"enabled": bool(ctx.config.get("steampy.enabled", True)), "cached": True},
    }
    job.result = result
    if failed:
        raise RuntimeError(f"仍有 {failed} 条操作失败（详见日志；常见原因：商店 Cookie 过期，请到“账号”页重新登录）")
    return result


def _save_plan(
    ctx: AppContext,
    planned: List[PlannedAction],
    add_count: int,
    remove_count: int,
) -> None:
    """把本次 DRY-RUN 计划保存到 settings，供 1 小时内的「执行增删」直接复用。"""
    payload = {
        "at": now_iso(),
        "planned_adds": add_count,
        "planned_removes": remove_count,
        "actions": [
            {
                "appid": action.appid,
                "game_name": action.game_name,
                "account_id": action.account_id,
                "account_label": action.account_label,
                "action": action.action,
                "price_cny": action.price_cny,
                "reason": action.reason,
            }
            for action in planned
        ],
    }
    try:
        ctx.repos.settings.set_json(LAST_PLAN_KEY, payload)
        logger.info("已保存本次比价计划（%d 项），1 小时内执行增删可直接复用", len(planned))
    except Exception as exc:  # noqa: BLE001 - 计划保存失败不影响 dry-run 本身
        logger.debug("保存比价计划失败：%s", exc)


def job_wishlist_add(
    ctx: AppContext, job: Job, *, appid: int, hint_name: Optional[str] = None
) -> Dict[str, Any]:
    """商店页“加入愿望单”：查询各区价格 → 按容差找出低价区账号 → 自动添加到这些账号的 Steam 愿望单。"""
    service = ctx.wishlist_service()
    scanner = service.scanner
    accounts = [a for a in ctx.repos.accounts.list_all(enabled_only=True) if a.country_code]
    if not accounts:
        raise RuntimeError("没有启用了钱包地区的账号，无法查询各区价格；请先在“账号”页添加账号并填写钱包地区")
    labels = {a.id: a.label for a in accounts}

    currencies = {str(a.wallet_currency).upper() for a in accounts if a.wallet_currency}
    scanner.rates.refresh_daily(currencies)

    zh_names: Dict[int, str] = {}
    try:
        zh_names = ctx.store_api.get_localized_names([appid])
    except SteamError as exc:
        job.warn(f"获取游戏本地化名称失败（不影响加入愿望单）：{exc}")
    if zh_names:
        ctx.repos.app_names.upsert_many(zh_names)
    game_name = zh_names.get(appid) or hint_name or f"App {appid}"
    job.log(f"正在查询 {game_name}（AppID {appid}）在各钱包地区的价格…")

    ts = now_iso()
    quotes = []
    for index, account in enumerate(accounts, start=1):
        job.check_cancel()
        job.set_progress(10 + int(60 * index / len(accounts)), f"查询 {account.label} 报价")
        try:
            prices = ctx.store_api.get_prices_bulk(
                [appid], account.country_code, default_currency=account.wallet_currency
            )
        except SteamError as exc:
            job.warn(f"[{account.label}] 查询价格失败：{exc}")
            continue
        quote = scanner._build_quote(account, appid, prices.get(appid), source="store_add", ts=ts)
        quotes.append(quote)
        region = (account.country_code or "").upper() or "-"
        if quote.is_available and quote.price_minor is not None:
            local = format_local_price(quote.currency, quote.price_minor)
            cny = f"{base_symbol(ctx)}{quote.price_cny:.2f}" if quote.price_cny is not None else "汇率缺失"
            job.log(f"  {account.label}（{region} {account.wallet_currency or '-'}）：{local} ≈ {cny}")
        else:
            job.log(f"  {account.label}（{region}）：锁区/不可售或无价格")
    job.set_progress(75, "报价查询完成，正在比价")
    if not quotes:
        raise RuntimeError("未能查询到任何地区的价格，请检查网络/代理配置")
    ctx.repos.wishlist.upsert_quotes(quotes)

    current = ctx.repos.wishlist.wishlist_accounts_by_appid().get(appid, [])
    offers = [service._offer(labels[q.account_id], q) for q in quotes if q.account_id in labels]
    decision = plan_app_decision(
        appid=appid,
        game_name=game_name,
        offers=offers,
        current_wishlist_account_ids=current,
        tolerance_cny=service.tolerance_cny,
    )
    for note in decision.notes:
        job.log(f"说明：{note}")
    if not decision.target_account_ids:
        raise RuntimeError("没有任何可用报价（全部锁区或汇率缺失），无法判断低价区，未加入愿望单")
    target_labels = [labels[i] for i in decision.target_account_ids if i in labels]
    min_price = decision.min_price_cny
    job.log(
        f"最低价 {base_symbol(ctx)}{min_price:.2f}；符合容差 {base_symbol(ctx)}{service.tolerance_cny:.2f} 的低价区账号："
        + "、".join(target_labels)
    )

    add_actions = [a for a in decision.actions if a.action == ACTION_ADD]
    already = [labels[i] for i in decision.target_account_ids if i in labels and i in set(current)]
    if not add_actions:
        job.log("目标低价区账号已经在愿望单中，无需重复添加。", "success")
        game_name_note = f"「{game_name}」已存在于低价区账号愿望单：{'、'.join(already) or '、'.join(target_labels)}"
        return {
            "appid": appid,
            "name": game_name,
            "min_price_cny": min_price,
            "targets": target_labels,
            "added": [],
            "already": already,
            "failed": [],
            "message": game_name_note,
        }

    for action in add_actions:
        job.log(f"准备添加：[{action.account_label}] {action.reason}")
    execution = service.executor.execute(add_actions, dry_run=False, cancel_check=job.check_cancel)
    job.set_progress(95, "写入愿望单完成")
    added = [a.account_label for a in execution.succeeded]
    for action in execution.succeeded:
        job.log(f"✓ 已添加到 [{action.account_label}] 的 Steam 愿望单", "success")
    failed = [
        {"account": action.account_label, "reason": reason}
        for action, reason in execution.failed
    ]
    for action, reason in execution.failed:
        job.warn(f"✗ [{action.account_label}] 添加失败：{reason}")
    result: Dict[str, Any] = {
        "appid": appid,
        "name": game_name,
        "min_price_cny": min_price,
        "targets": target_labels,
        "added": added,
        "already": already,
        "failed": failed,
        "message": (
            f"「{game_name}」已加入低价区账号愿望单：{'、'.join(added)}"
            + (f"；另有 {len(failed)} 个账号失败" if failed else "")
            if added
            else f"「{game_name}」未能加入任何账号"
        ),
    }
    job.result = result
    if not added:
        raise RuntimeError("所有目标账号添加均失败（常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）")
    return result


def job_wishlist_remove(ctx: AppContext, job: Job, *, appid: int) -> Dict[str, Any]:
    """从所有当前包含该游戏的账号愿望单中移除它。"""
    service = ctx.wishlist_service()
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    labels = {a.id: a.label for a in accounts}
    members = [i for i in ctx.repos.wishlist.wishlist_accounts_by_appid().get(appid, []) if i in labels]
    if not members:
        raise RuntimeError("该游戏当前不在任何启用账号的愿望单中")
    name = ctx.repos.app_names.all_names().get(appid)
    if not name:
        for item in ctx.repos.wishlist.list_wishlist():
            if item.appid == appid and item.name:
                name = item.name
                break
    game_name = name or f"App {appid}"
    actions = [
        PlannedAction(
            appid=appid,
            game_name=game_name,
            account_id=account_id,
            account_label=labels[account_id],
            action=ACTION_REMOVE,
            reason="在愿望单汇总中手动移除",
        )
        for account_id in members
    ]
    job.log(f"从 {len(actions)} 个账号的愿望单移除 {game_name}（AppID {appid}）：{'、'.join(a.account_label for a in actions)}")
    execution = service.executor.execute(actions, dry_run=False, cancel_check=job.check_cancel)
    removed = [a.account_label for a in execution.succeeded]
    for action in execution.succeeded:
        job.log(f"✓ 已从 [{action.account_label}] 的愿望单移除", "success")
    failed = [{"account": a.account_label, "reason": r} for a, r in execution.failed]
    for action, reason in execution.failed:
        job.warn(f"✗ [{action.account_label}] 移除失败：{reason}")
    result = {
        "appid": appid,
        "name": game_name,
        "removed": removed,
        "failed": failed,
        "message": f"已从 {'、'.join(removed)} 移除「{game_name}」" if removed else f"移除「{game_name}」失败",
    }
    job.result = result
    if not removed:
        raise RuntimeError("所有账号移除均失败（常见原因：商店 Cookie 过期，请到“账号”页重新扫码登录）")
    return result


def job_library_scan(ctx: AppContext, job: Job) -> Dict[str, Any]:
    """扫描全部游戏库：直接拥有 + 家庭库（Steam 家庭组接口/推算/旧版缓存）+ 中文名补全。"""
    accounts = ctx.repos.accounts.list_all(enabled_only=True)
    if not accounts:
        raise RuntimeError("没有启用的账号，请先在“账号”页添加账号")
    job.set_progress(5, "扫描直接拥有游戏")
    job.log(f"扫描 {len(accounts)} 个账号的直接拥有游戏（IPlayerService/GetOwnedGames）…")
    result = ctx.library_scanner().scan_accounts(accounts)
    job.check_cancel()
    job.set_progress(35, "扫描家庭共享库")
    if result.scanned:
        counts = "、".join(f"{label}({result.game_counts.get(label, 0)})" for label in result.scanned)
        job.log(f"直接拥有游戏已更新：{counts}", "success")
    for label, reason in result.skipped:
        job.warn(f"跳过账号 [{label}]：{reason}")

    job.log("执行家庭库扫描：Steam 家庭组接口（主）+ 阶段 A 推算 + 阶段 B 旧版本地缓存…")
    family = ctx.family_service().scan_all()
    if family.api:
        job.log("Steam 家庭组接口：" + "、".join(f"{k}({v})" for k, v in family.api.items()), "success")
    if family.inferred:
        job.log("阶段 A 推算：" + "、".join(f"{k}({v})" for k, v in family.inferred.items()), "success")
    if family.local:
        job.log("阶段 B 本地缓存：" + "、".join(f"{k}({v})" for k, v in family.local.items()), "success")
    if not family.api and not family.inferred and not family.local:
        job.warn(
            "家庭库扫描未产出记录：请确认各账号已扫码登录（用于 Steam 家庭组接口）且确实已加入 Steam 家庭组"
        )

    job.check_cancel()
    job.set_progress(65, "补全中文名")
    localized: Dict[str, int] = {"requested": 0, "updated": 0}
    if ctx.repos.library.list_games():
        job.log("补全游戏中文名称（商店接口，用于中文展示与搜索）…")
        localize = AppNameLocalizer(
            store_api=ctx.store_api, repos=ctx.repos, warn=ctx.warn
        ).localize()
        localized = {"requested": localize.requested, "updated": localize.updated}
        if localize.requested:
            job.log(f"中文名补全：新增/更新 {localize.updated} 个（共查询 {localize.requested} 个）", "success")

    games = ctx.repos.library.list_games()
    payload = {
        "direct_accounts": len(result.scanned),
        "family_api_rows": sum(family.api.values()),
        "family_inferred_rows": sum(family.inferred.values()),
        "family_local_rows": sum(family.local.values()),
        "games_rows": len(games),
        "localized": localized["updated"],
        "message": f"游戏库扫描完成：共 {len(games)} 条库记录，中文名更新 {localized['updated']} 个",
    }
    return payload


def job_rates_refresh(ctx: AppContext, job: Job) -> Dict[str, Any]:
    """强制联网刷新所需货币汇率，并重算已有报价的 CNY 金额。"""
    service = ctx.wishlist_service()
    base = str(ctx.config.get("exchange.base_currency", "CNY")).upper()
    currencies = {
        str(a.wallet_currency).upper()
        for a in ctx.repos.accounts.list_all(enabled_only=True)
        if a.wallet_currency
    }
    currencies.add(base)
    targets = sorted(currencies)
    job.log("正在联网刷新汇率（忽略今日缓存）：" + "、".join(targets) + " …")
    refreshed = service.scanner.rates.refresh_daily(targets, force=True)
    rows = [refreshed[c] for c in targets if c in refreshed]
    if not rows:
        raise RuntimeError("未获取到任何汇率（请检查网络/代理配置）")
    for index, quote in enumerate(rows, start=1):
        job.check_cancel()
        job.set_progress(10 + int(50 * index / len(rows)), f"处理 {quote.currency}")
        suffix = "（历史缓存）" if quote.stale and quote.source != "identity" else ""
        job.log(f"{quote.currency}: 1 {quote.currency} = {quote.rate:.6f} {base}｜{RATE_SOURCE_TEXT.get(quote.source, quote.source)}{suffix}")
    stale = [q.currency for q in rows if q.stale and q.source != "identity"]
    if stale:
        job.warn("以下货币未能获取今日汇率，正在使用历史缓存：" + "、".join(stale))
    updated = service.reprice_quotes()
    job.log(f"已按当前汇率重算历史报价：更新 {updated} 条", "success")
    return {
        "currencies": [q.currency for q in rows],
        "stale": stale,
        "repriced": updated,
        "message": f"汇率已刷新（{len(rows)} 种货币），重算报价 {updated} 条",
    }


def job_launch(ctx: AppContext, job: Job, *, appid: int, account_label: str) -> Dict[str, Any]:
    """启动指定账号的游戏（必要时先切换 Steam 账号；权限不足时自动请求 UAC 提权）。"""
    resolver = ctx.resolver()
    resolution = resolver.resolve(appid)
    if resolution is None or not resolution.candidates:
        raise RuntimeError(f"AppID {appid} 没有可启动账号：既没有启用的账号直接拥有它，也没有家庭库共享记录")
    candidates = resolution.candidates
    match = [c for c in candidates if c.account_label == account_label]
    if not match:
        if any(c.account_label == account_label for c in resolution.all_candidates):
            direct_labels = "、".join(c.account_label for c in candidates)
            raise RuntimeError(
                f"账号 [{account_label}] 只是家庭库可见账号；当前有账号直接拥有该游戏（{direct_labels}），"
                "按归属优先级只能从直接拥有账号启动"
            )
        raise RuntimeError(
            f"账号 [{account_label}] 不在可启动候选内；可选账号：{'、'.join(c.account_label for c in candidates)}"
        )
    chosen = match[0]
    account = ctx.repos.accounts.get_by_id(chosen.account_id)
    if account is None or not account.enabled:
        raise RuntimeError(f"账号 [{account_label}] 不存在或已停用")
    game_name = resolution.game_name or f"App {appid}"
    job.log(f"游戏：{game_name}（AppID {appid}）")
    job.log(f"账号：{chosen.account_label}（{chosen.origin_text}）")
    if chosen.is_family:
        owners = "、".join(sorted({c.source_account_label or "其他家庭成员" for c in candidates}))
        job.warn(
            f"家庭库共享游戏（实际拥有者：{owners}）：同一时间通常只能有一个账号游玩某位成员的共享库，"
            "且可能受拥有者在线状态限制。"
        )

    steam_exe = steam_exe_path(ctx.config)
    if elevation.requires_elevation_for_steam(steam_exe):
        job.warn(
            "检测到 Steam 以管理员身份运行（或 steam.exe 勾选了“以管理员身份运行”），当前进程权限不足；"
            "正在请求管理员权限（请在 UAC 弹窗点击“是”），随后会在新的管理员窗口完成切换并启动…"
        )
        args = [
            "--config",
            str(ctx.config.path),
            "launch",
            str(appid),
            "--account",
            account.label,
            "--yes",
        ]
        relaunch = elevation.relaunch_elevated(args)
        if not relaunch.started:
            raise RuntimeError(
                f"{relaunch.message}。解决办法：右键“开始使用.cmd”/终端选择“以管理员身份运行”，"
                "或取消 steam.exe 的“以管理员身份运行”设置后重启 Steam"
            )
        if relaunch.exit_code != 0:
            raise RuntimeError(f"管理员窗口中的启动流程未成功（退出码 {relaunch.exit_code}），请查看该窗口的提示与日志")
        job.log("管理员窗口已完成启动流程。", "success")
        return {
            "appid": appid,
            "account": account.label,
            "name": game_name,
            "elevated": True,
            "message": f"已通过管理员权限启动 {game_name}（账号 {account.label}）",
        }

    job.set_progress(15, "准备切换账号")
    service = ctx.launch_service(notify=lambda message: job.log(message))
    launch_result = service.launch(account, appid, game_name)
    job.check_cancel()
    mode = "切换账号后启动" if launch_result.switched else "当前账号直接启动"
    job.log(f"已向 Steam 发送启动指令：{game_name}（{mode}）", "success")
    job.set_progress(85, "检查本地安装状态")

    # 未下载的游戏：在已登录对应账号后暂停并询问用户是否下载
    result: Dict[str, Any] = {
        "appid": appid,
        "account": account.label,
        "name": game_name,
        "elevated": False,
        "switched": launch_result.switched,
        "same_account": launch_result.same_account,
        "needs_download": False,
        "download_started": False,
        "message": f"已向 Steam 发送启动指令：{game_name}（账号 {account.label}，{mode}）",
    }
    if game_installed.is_app_installed(appid, ctx.config, steam_exe=steam_exe):
        return result

    result["needs_download"] = True
    confirmed = job.request_confirmation(
        f"检测到游戏「{game_name}」（AppID {appid}）尚未下载/安装；Steam 已切换到账号 [{account.label}]。"
        "是否现在下载该游戏？",
        timeout=600.0,
    )
    job.check_cancel()
    if confirmed is True:
        game_installed.install_game(appid, ctx.config, steam_exe=steam_exe)
        job.log(f"已向 Steam 发送下载指令：steam://install/{appid}", "success")
        result["download_started"] = True
        result["message"] = f"已切换到账号 [{account.label}]，并开始下载 {game_name}"
    else:
        job.log("用户未要求下载该游戏；Steam 已保持登录对应账号。", "warn")
        result["message"] = f"已切换到账号 [{account.label}]，未下载 {game_name}"
    return result


def job_steampy_live(
    ctx: AppContext,
    job: "Job",
    *,
    rounds: int = 5,
    interval_seconds: int = 60,
) -> Dict[str, Any]:
    """SteamPY 实时扫描任务：最多 N 轮，每轮完成后间隔 M 秒并自动停止。

    数据不缓存（``force=True``），仅复用 Steam 商店的购买选项列表以减少重复请求。
    每轮之间按秒等待并检查取消信号，用户随时可在任务队列终止。

    Args:
        ctx: 应用上下文
        job: 后台任务对象（提供进度、日志与取消检查）
        rounds: 最大扫描轮数（1~5，默认 5）
        interval_seconds: 每轮完成后的间隔秒数（默认 60）

    Returns:
        扫描统计字典。
    """
    rounds = max(1, min(5, int(rounds)))
    interval_seconds = max(0, min(600, int(interval_seconds)))
    if not bool(ctx.config.get("steampy.enabled", True)):
        job.log("SteamPY 已关闭，未启动实时扫描；请先在设置中开启。", "warn")
        return {"enabled": False, "rounds_done": 0, "rounds": rounds}
    appids = sorted({int(item.appid) for item in ctx.repos.wishlist.list_wishlist() if item.appid})
    if not appids:
        job.log("愿望单为空，SteamPY 实时扫描无需执行。", "warn")
        return {"enabled": True, "rounds_done": 0, "rounds": rounds, "appids": 0}
    job.log(
        f"启动 SteamPY 实时扫描：共 {len(appids)} 款，最多 {rounds} 轮，"
        f"每轮间隔 {interval_seconds} 秒；完成后自动停止，如需继续请手动重启。"
    )
    round_stats: List[Dict[str, Any]] = []
    for index in range(1, rounds + 1):
        job.check_cancel()
        job.set_progress(int(100 * (index - 1) / rounds), f"第 {index}/{rounds} 轮 SteamPY 实时扫描…")

        def on_py_progress(done: int, total: int, text: str) -> None:
            job.set_progress(
                int(100 * (index - 1) / rounds) + int(100 / rounds * done / max(1, total)),
                f"第 {index}/{rounds} 轮：{done}/{total}",
            )
            if done == 1 or done == total or done % 40 == 0:
                job.log(text)

        report = sync_steampy_prices(
            ctx,
            appids,
            force=True,
            on_progress=on_py_progress,
            cancel_check=job.check_cancel,
        )
        stat = report.as_dict()
        round_stats.append(stat)
        job.log(
            f"第 {index}/{rounds} 轮完成：找到 {report.found} 款，未录入 {report.not_found} 款，"
            f"失败 {report.failed} 款" + (f"，缓存命中 {report.from_cache} 款" if report.from_cache else ""),
            "success" if report.failed == 0 else "warn",
        )
        if index < rounds and interval_seconds > 0:
            job.set_progress(int(100 * index / rounds), f"第 {index}/{rounds} 轮完成，等待 {interval_seconds} 秒…")
            # 分段等待，保证任务可被实时终止
            for _ in range(interval_seconds):
                job.check_cancel()
                time.sleep(1)
    job.set_progress(100, "SteamPY 实时扫描完成（已自动停止，可手动重启）")
    job.log("SteamPY 实时扫描已自动停止；如需继续监控请再次点击“启动实时扫描”。", "success")
    return {
        "enabled": True,
        "rounds": rounds,
        "rounds_done": len(round_stats),
        "interval_seconds": interval_seconds,
        "appids": len(appids),
        "rounds_stats": round_stats,
    }
