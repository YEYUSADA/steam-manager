"""愿望单增删执行器：带审计日志、失败分类与 dry-run。

- 每次远程调用前由 ``HttpJsonClient.post_form`` 的限速装饰器随机等待 1–2 秒，
  瞬时/网络错误按指数退避重试最多 3 次；业务失败直接记录不重试；
- 每条操作（成功/失败/会话失效）都写入 ``audit_log``；
- ``dry_run=True`` 时只返回计划，不发起任何请求、不写审计、不改本地成员表；
- 成功后同步更新本地 ``wishlist_items`` 成员关系，使随后生成的 report 立即反映结果。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from steam_manager.steam_api.endpoints import StoreSessionApi
from steam_manager.steam_api.errors import SteamAuthError, SteamError, SteamSessionExpiredError
from steam_manager.storage.dao import Repositories
from steam_manager.wishlist.comparator import ACTION_ADD, ACTION_REMOVE, PlannedAction

logger = logging.getLogger(__name__)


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
    ) -> None:
        """初始化。

        Args:
            repos: 数据访问聚合（审计日志 + 成员表）
            session_factory: 按 account_id 构造带 Cookie 的商店会话；缺少/无效
                Cookie 时应抛出 :class:`SteamAuthError`
            warn: 告警回调
        """
        self.repos = repos
        self.session_factory = session_factory
        self._warn = warn or (lambda msg: logger.warning(msg))
        self._sessions: Dict[int, StoreSessionApi] = {}

    def execute(
        self,
        actions: Sequence[PlannedAction],
        *,
        dry_run: bool = False,
        cancel_check: Optional[Callable[[], None]] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
    ) -> ExecutionReport:
        """执行一批动作。

        Args:
            actions: 调度动作列表
            dry_run: True 时只返回 planned，不做任何修改

        Returns:
            ExecutionReport。
        """
        report = ExecutionReport(dry_run=dry_run, planned=list(actions))
        if dry_run:
            return report
        total = len(actions)
        for index, action in enumerate(actions, start=1):
            if cancel_check:
                cancel_check()
            if on_progress:
                on_progress(
                    index - 1,
                    total,
                    f"{'添加' if action.action == ACTION_ADD else '移除'} [{action.account_label}] {action.game_name or action.appid}（{index}/{total}）…",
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
                # 会话在写操作过程中失效：继续对同一账号/其余动作发请求只会全部失败，
                # 立即中止并给出明确的重新登录指引（此前成功的动作已写入成员表与审计）。
                detail = f"商店 Cookie 已失效：{exc}"
                self._record(action, "auth_error", detail)
                report.failed.append((action, detail))
                self._warn(f"[{action.account_label}] {action.action} {action.appid} 失败：{detail}")
                if on_progress:
                    on_progress(index, total, f"[{action.account_label}] 商店 Cookie 已失效（{index}/{total}）")
                raise SteamSessionExpiredError(
                    f"账号 [{action.account_label}] 的商店 Cookie / sessionid 已失效，"
                    "愿望单增删已自动中止；请在账号页重新登录该账号（扫码或账号密码）刷新商店 Cookie，然后重新执行"
                ) from exc
            except SteamAuthError as exc:
                detail = f"会话失效或缺少 Cookie：{exc}"
                self._record(action, "auth_error", detail)
                report.failed.append((action, detail))
                self._warn(f"[{action.account_label}] {action.action} {action.appid} 失败：{detail}")
                if on_progress:
                    on_progress(index, total, f"[{action.account_label}] 操作失败（{index}/{total}）")
                continue
            except SteamError as exc:
                detail = f"接口调用失败：{exc}"
                self._record(action, "failed", detail)
                report.failed.append((action, detail))
                self._warn(f"[{action.account_label}] {action.action} {action.appid} 失败：{detail}")
                if on_progress:
                    on_progress(index, total, f"[{action.account_label}] 操作失败（{index}/{total}）")
                continue
            self._record(action, "success", action.reason)
            report.succeeded.append(action)
            if on_progress:
                on_progress(index, total, f"[{action.account_label}] 操作成功（{index}/{total}）")
        return report

    # ------------------------------------------------------------------ 内部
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
