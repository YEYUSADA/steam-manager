"""愿望单增删执行器：带审计日志、失败分类与 dry-run。

- **执行前先按账号预检可操作性**（并行、不限速）：无法建立会话或商店 Cookie 已过期的账号，
  其动作直接标记为 ``auth_error`` 失败并给出重新登录指引，不发起注定失败的写请求；
- **按账号并行执行**（每个账号一个线程，账号内串行）：不同账号的商店会话互相独立，
  并行可把整体耗时从「所有动作之和」降到「最大单账号动作数」；
- 每次远程调用仍由 ``HttpJsonClient.post_form`` 的限速装饰器随机等待 1–2 秒；
  瞬时/网络错误按指数退避重试最多 3 次；业务失败直接记录不重试；
- 每条操作（成功/失败/会话失效）都写入 ``audit_log``；
- ``dry_run=True`` 时只返回计划，不发起任何请求、不写审计、不改本地成员表；
- 成功后同步更新本地 ``wishlist_items`` 成员关系，使随后生成的 report 立即反映结果。
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from steam_manager.steam_api.endpoints import StoreSessionApi
from steam_manager.steam_api.errors import SteamAuthError, SteamError, SteamSessionExpiredError
from steam_manager.storage.dao import Repositories
from steam_manager.wishlist.comparator import ACTION_ADD, ACTION_REMOVE, PlannedAction

logger = logging.getLogger(__name__)

DEFAULT_WRITE_WORKERS = 6


@dataclass
class ExecutionReport:
    """增删执行结果。"""

    dry_run: bool
    planned: List[PlannedAction] = field(default_factory=list)
    succeeded: List[PlannedAction] = field(default_factory=list)
    failed: List[Tuple[PlannedAction, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """是否全部成功（dry-run 视为成功）。"""
        return len(self.failed) == 0


class WishlistExecutor:
    """执行调度动作；每个账号的商店会话按需创建并复用。"""

    def __init__(
        self,
        *,
        repos: Repositories,
        session_factory: Callable[[int], StoreSessionApi],
        warn: Optional[Callable[[str], None]] = None,
        max_workers: int = DEFAULT_WRITE_WORKERS,
    ) -> None:
        """初始化。

        Args:
            repos: 数据访问聚合（审计日志 + 成员表）
            session_factory: 按 account_id 构造带 Cookie 的商店会话；缺少/无效
                Cookie 时应抛出 :class:`SteamAuthError`
            warn: 告警回调
            max_workers: 按账号并行执行的最大线程数
        """
        self.repos = repos
        self.session_factory = session_factory
        self._warn = warn or (lambda msg: logger.warning(msg))
        self._sessions: Dict[int, StoreSessionApi] = {}
        self._workers = max(1, int(max_workers))
        # DB 写入有锁保护，但 report 列表需要自己的锁避免多线程 append 竞态
        self._report_lock = threading.Lock()

    def execute(
        self,
        actions: Sequence[PlannedAction],
        *,
        dry_run: bool = False,
        cancel_check: Optional[Callable[[], None]] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
    ) -> ExecutionReport:
        """执行一批动作（先预检账号可操作性，再按账号并行执行）。

        Args:
            actions: 调度动作列表
            dry_run: True 时只返回 planned，不做任何修改

        Returns:
            ExecutionReport。

        Raises:
            SteamSessionExpiredError: 预检发现全部账号不可操作。
        """
        report = ExecutionReport(dry_run=dry_run, planned=list(actions))
        if dry_run:
            return report
        total = len(actions)
        if not total:
            return report

        # -------- 阶段 1：按账号预检可操作性（并行，快速失败） --------
        by_account: Dict[int, List[PlannedAction]] = defaultdict(list)
        labels: Dict[int, str] = {}
        for action in actions:
            by_account[action.account_id].append(action)
            labels.setdefault(action.account_id, action.account_label)

        if on_progress:
            on_progress(0, total, f"预检 {len(by_account)} 个账号的可操作性…")
        operable: Dict[int, str] = {}
        inoperable: Dict[int, str] = {}
        with ThreadPoolExecutor(
            max_workers=min(self._workers, len(by_account)), thread_name_prefix="preflight"
        ) as pool:
            futures = {pool.submit(self._check_account, account_id): account_id for account_id in by_account}
            for future in as_completed(futures):
                if cancel_check:
                    cancel_check()
                account_id, ok, message = future.result()
                if ok:
                    operable[account_id] = message
                else:
                    inoperable[account_id] = message

        for account_id, message in inoperable.items():
            label = labels.get(account_id, f"#{account_id}")
            self._warn(
                f"预检账号 [{label}] 失败（不可操作）：{message}；"
                f"该账号的 {len(by_account[account_id])} 条操作已跳过，请到账号页重新登录后重试"
            )
            for action in by_account[account_id]:
                self._record(action, "auth_error", f"预检失败：{message}")
                report.failed.append((action, f"预检失败：{message}"))
        for account_id, message in operable.items():
            label = labels.get(account_id, f"#{account_id}")
            if on_progress:
                on_progress(0, total, f"预检账号 [{label}]：{message}")

        # -------- 阶段 2：按账号并行执行（账号内串行，保持 Steam 顺序一致性） --------
        runnable_accounts = [aid for aid in by_account if aid in operable]
        progress_state = {"done": 0}
        expired_labels: List[str] = []

        def _run_account(account_id: int) -> None:
            for action in by_account[account_id]:
                if cancel_check:
                    cancel_check()
                if on_progress:
                    on_progress(
                        progress_state["done"],
                        total,
                        f"{'添加' if action.action == ACTION_ADD else '移除'} [{action.account_label}] "
                        f"{action.game_name or action.appid}…",
                    )
                try:
                    session = self._get_session(action.account_id)
                    if action.action == ACTION_ADD:
                        session.add_to_wishlist(action.appid)
                        self._after_success(action, added=True)
                    elif action.action == ACTION_REMOVE:
                        session.remove_from_wishlist(action.appid)
                        self._after_success(action, added=False)
                    else:  # pragma: no cover - 防御性检查
                        raise SteamError(f"未知动作: {action.action}")
                except SteamSessionExpiredError as exc:
                    # 会话在写操作过程中失效：中止该账号（剩余动作不再空跑、也不写审计），
                    # 其余账号继续执行；全部账号结束后统一抛出重新登录指引。
                    detail = f"商店 Cookie 已失效：{exc}"
                    with self._report_lock:
                        self._record(action, "auth_error", detail)
                        report.failed.append((action, detail))
                        if labels.get(account_id) not in expired_labels:
                            expired_labels.append(labels.get(account_id) or f"#{account_id}")
                    self._warn(
                        f"[{action.account_label}] {action.action} {action.appid} 失败：{detail}"
                        f"；该账号剩余 {len(by_account[account_id]) - 1} 条操作已跳过"
                    )
                    return
                except SteamAuthError as exc:
                    detail = f"会话失效或缺少 Cookie：{exc}"
                    with self._report_lock:
                        self._record(action, "auth_error", detail)
                        report.failed.append((action, detail))
                    self._warn(f"[{action.account_label}] {action.action} {action.appid} 失败：{detail}")
                    continue
                except SteamError as exc:
                    detail = f"接口调用失败：{exc}"
                    with self._report_lock:
                        self._record(action, "failed", detail)
                        report.failed.append((action, detail))
                    self._warn(f"[{action.account_label}] {action.action} {action.appid} 失败：{detail}")
                    continue
                with self._report_lock:
                    self._record(action, "success", action.reason)
                    report.succeeded.append(action)
                    progress_state["done"] += 1
                if on_progress:
                    on_progress(
                        progress_state["done"],
                        total,
                        f"[{action.account_label}] 操作成功（{progress_state['done']}/{total}）",
                    )

        with ThreadPoolExecutor(
            max_workers=min(self._workers, max(1, len(runnable_accounts))),
            thread_name_prefix="wishlist-write",
        ) as pool:
            futures = {pool.submit(_run_account, aid): aid for aid in runnable_accounts}
            for future in as_completed(futures):
                future.result()

        if expired_labels:
            error = SteamSessionExpiredError(
                f"账号 [{('、'.join(expired_labels))}] 的商店 Cookie / sessionid 已失效，"
                "愿望单增删已自动中止该账号；请在账号页重新登录该账号（扫码或账号密码）刷新商店 Cookie，然后重新执行"
            )
            # 把已成功/失败的明细挂在异常上，便于上层只重试失败项（避免重复执行已成功动作）
            error.report = report  # type: ignore[attr-defined]
            raise error

        if on_progress:
            on_progress(total, total, f"执行完成（成功 {len(report.succeeded)} / 失败 {len(report.failed)}）")
        return report

    # ------------------------------------------------------------------ 内部
    def _check_account(self, account_id: int) -> Tuple[int, bool, str]:
        """预检单个账号：能否建立会话 + 商店 Cookie 是否仍可写。"""
        try:
            session = self._get_session(account_id)
        except SteamAuthError as exc:
            return account_id, False, str(exc)
        except Exception as exc:  # noqa: BLE001 - Cookie 解析/解密失败都归为会话问题
            return account_id, False, f"无法建立商店会话：{exc}"
        checker = getattr(session, "is_operable", None)
        if checker is None:  # 防御：自定义会话未实现预检时视为可用，由实际写操作兜底
            return account_id, True, "商店 Cookie 可用"
        ok, message = checker()
        return account_id, ok, message

    def _get_session(self, account_id: int) -> StoreSessionApi:
        """获取（并缓存）账号的商店会话；构造失败统一转为 SteamAuthError。"""
        if account_id not in self._sessions:
            try:
                self._sessions[account_id] = self.session_factory(account_id)
            except SteamAuthError:
                raise
            except Exception as exc:  # noqa: BLE001 - Cookie 解析/解密失败都归为会话问题
                raise SteamAuthError(f"无法建立商店会话：{exc}") from exc
        return self._sessions[account_id]

    def _after_success(self, action: PlannedAction, *, added: bool) -> None:
        """远程成功后更新本地成员表（失败只告警，不推翻已成功的远程操作）。"""
        try:
            if added:
                self.repos.wishlist.add_membership(action.account_id, action.appid, action.game_name)
            else:
                self.repos.wishlist.remove_membership(action.account_id, action.appid)
        except Exception as exc:  # noqa: BLE001
            self._warn(f"远程操作已成功，但更新本地愿望单记录失败：{exc}")

    def _record(self, action: PlannedAction, result: str, detail: str) -> None:
        """写审计日志（账号被删除时 account_id 置空但 label 快照保留）。"""
        try:
            self.repos.audit.log(
                account_id=action.account_id,
                account_label=action.account_label,
                appid=action.appid,
                action=action.action,
                result=result,
                detail=detail,
            )
        except Exception as exc:  # noqa: BLE001 - 审计失败不应中断批量执行
            self._warn(f"写入审计日志失败：{exc}")
