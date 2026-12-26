"""愿望单比价与调度决策（纯函数，不访问数据库/网络，便于精确测试边界）。

核心规则（功能一 1.3）：
1. 锁区/不可用/无法折算的账号标记为“不可用”，不参与最低价计算，也**不会**被删除；
2. 在可用报价中找最低价 ``P_min``；
3. 目标账号集合 = {账号 i | P_i - P_min <= 容差}（默认 1.00 CNY，含等号，并列最低全部保留）；
4. 目标账号中当前不在愿望单的 → 执行 add；
   非目标账号中当前在愿望单的 → 执行 remove。

金额比较统一换算为“分”（整数）后进行，避免浮点误差让“恰好 1.00 元”被误判为超出容差。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set

ACTION_ADD = "add"
ACTION_REMOVE = "remove"


@dataclass(frozen=True)
class AccountOffer:
    """某账号对某游戏的报价（已折算 CNY）。"""

    account_id: int
    account_label: str
    appid: int
    price_cny: Optional[float] = None
    available: bool = True
    currency: Optional[str] = None
    price_minor: Optional[int] = None
    note: str = ""

    @property
    def usable(self) -> bool:
        """是否可用于比价：地区可售且成功折算为 CNY。"""
        return self.available and self.price_cny is not None


@dataclass(frozen=True)
class PlannedAction:
    """一条待执行（或 dry-run 展示）的愿望单操作。"""

    appid: int
    game_name: Optional[str]
    account_id: int
    account_label: str
    action: str  # add / remove
    reason: str
    price_cny: Optional[float] = None


@dataclass
class AppDecision:
    """单个游戏在所有账号上的比价结果与调度动作。"""

    appid: int
    game_name: Optional[str]
    min_price_cny: Optional[float]
    target_account_ids: List[int] = field(default_factory=list)
    unavailable_account_ids: List[int] = field(default_factory=list)
    actions: List[PlannedAction] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def to_cents(price_cny: float) -> int:
    """人民币元 → 分（四舍五入为整数）。"""
    return int(round(float(price_cny) * 100))


def plan_app_decision(
    appid: int,
    game_name: Optional[str],
    offers: Sequence[AccountOffer],
    current_wishlist_account_ids: Iterable[int],
    tolerance_cny: float = 1.00,
    *,
    owned_appids: Optional[Set[int]] = None,
    protected_dlc: bool = False,
    currency_symbol: str = "¥",
) -> AppDecision:
    """对单个 AppID 生成调度决策。

    Args:
        appid: 游戏 AppID
        game_name: 游戏名（仅用于展示/审计）
        offers: 收集到的各账号报价（可包含不可用报价）
        current_wishlist_account_ids: 当前愿望单中包含该游戏的账号 ID 集合
        tolerance_cny: 允许的差价（基准货币元），默认 1.00；差价恰好等于该值仍保留
        owned_appids: 任一账号已直接拥有的 AppID 集合；已拥有游戏只移除愿望单、不再添加
        protected_dlc: True 表示这是已拥有基础游戏的未拥有 DLC，必须保留愿望单

    Returns:
        AppDecision：最低价、目标账号集合、不可用账号、add/remove 动作与说明。
    """
    current = {int(i) for i in current_wishlist_account_ids}
    tolerance_cents = to_cents(max(tolerance_cny, 0.0))
    notes: List[str] = []

    if protected_dlc and appid not in (owned_appids or set()):
        notes.append("对应基础游戏已直接拥有，但此 DLC 未实际拥有，保留愿望单条目")
        return AppDecision(
            appid=appid,
            game_name=game_name,
            min_price_cny=min((o.price_cny for o in offers if o.usable), default=None),
            target_account_ids=[],
            unavailable_account_ids=[],
            actions=[],
            notes=notes,
        )

    if owned_appids and appid in owned_appids:
        notes.append("该游戏已在账号中直接拥有，从所有愿望单中移除且不再添加")
        remove_actions = [
            PlannedAction(
                appid=appid,
                game_name=game_name,
                account_id=account_id,
                account_label=next(
                    (o.account_label for o in offers if o.account_id == account_id), f"#{account_id}"
                ),
                action=ACTION_REMOVE,
                reason="已在账号中直接拥有，清理愿望单（未实际拥有的 DLC 不受影响）",
            )
            for account_id in sorted(current)
        ]
        return AppDecision(
            appid=appid,
            game_name=game_name,
            min_price_cny=None,
            target_account_ids=[],
            unavailable_account_ids=[],
            actions=remove_actions,
            notes=notes,
        )

    usable = [o for o in offers if o.usable]
    unavailable = [o for o in offers if not o.usable]
    unavailable_ids = sorted(o.account_id for o in unavailable)

    if not usable:
        notes.append("没有任何账号提供可用报价（全部锁区或汇率缺失），不执行任何操作")
        return AppDecision(
            appid=appid,
            game_name=game_name,
            min_price_cny=None,
            target_account_ids=[],
            unavailable_account_ids=unavailable_ids,
            actions=[],
            notes=notes,
        )

    priced = [(o, to_cents(o.price_cny or 0.0)) for o in usable]
    min_cents = min(c for _, c in priced)
    min_price_cny = round(min_cents / 100.0, 2)

    # 目标账号集合：差价 <= 容差（含等号）；并列最低价天然全部入选
    target_pairs = [(o, c) for o, c in priced if c - min_cents <= tolerance_cents]
    target_ids = sorted(o.account_id for o, _ in target_pairs)
    target_id_set = set(target_ids)

    actions: List[PlannedAction] = []

    # 规则 1：目标账号且当前不在愿望单 → add
    for offer, cents in sorted(target_pairs, key=lambda pair: pair[0].account_id):
        if offer.account_id in current:
            continue
        diff = cents - min_cents
        actions.append(
            PlannedAction(
                appid=appid,
                game_name=game_name,
                account_id=offer.account_id,
                account_label=offer.account_label,
                action=ACTION_ADD,
                reason=(
                    f"报价 {currency_symbol}{offer.price_cny:.2f}，仅比最低价高 {currency_symbol}{diff / 100:.2f}"
                    f"（≤ 容差 {currency_symbol}{tolerance_cny:.2f}）；当前不在愿望单 → 添加"
                ),
                price_cny=offer.price_cny,
            )
        )

    # 规则 2：可用但不在目标集合、且当前在愿望单 → remove
    for offer, cents in sorted(priced, key=lambda pair: pair[0].account_id):
        if offer.account_id in target_id_set or offer.account_id not in current:
            continue
        diff = cents - min_cents
        actions.append(
            PlannedAction(
                appid=appid,
                game_name=game_name,
                account_id=offer.account_id,
                account_label=offer.account_label,
                action=ACTION_REMOVE,
                reason=(
                    f"报价 {currency_symbol}{offer.price_cny:.2f}，比最低价高 {currency_symbol}{diff / 100:.2f}"
                    f"（> 容差 {currency_symbol}{tolerance_cny:.2f}） → 从愿望单移除"
                ),
                price_cny=offer.price_cny,
            )
        )

    # 规则 3：不可用账号（锁区等）不删除，仅说明
    for offer in sorted(unavailable, key=lambda o: o.account_id):
        if offer.account_id in current:
            reason = offer.note or ("地区锁区/不可售" if not offer.available else "缺少汇率，无法折算")
            notes.append(f"账号 {offer.account_label} 报价不可用（{reason}），保留其愿望单条目，不执行删除")

    # 规则 4：在愿望单里但完全没有报价记录的账号（例如探测被关闭/失败），保持原状
    offered_ids = {o.account_id for o in offers}
    for account_id in sorted(current - offered_ids):
        notes.append(f"账号 #{account_id} 当前在愿望单中但缺少报价记录，保持原状")

    return AppDecision(
        appid=appid,
        game_name=game_name,
        min_price_cny=min_price_cny,
        target_account_ids=target_ids,
        unavailable_account_ids=unavailable_ids,
        actions=actions,
        notes=notes,
    )


def flatten_actions(decisions: Sequence[AppDecision]) -> List[PlannedAction]:
    """把所有游戏的决策展开为按 (appid, 账号) 有序的动作列表。"""
    actions: List[PlannedAction] = []
    for decision in sorted(decisions, key=lambda d: d.appid):
        actions.extend(decision.actions)
    return actions


def summarize_decisions(decisions: Sequence[AppDecision]) -> Dict[str, int]:
    """统计决策概览：游戏数、目标账号次数、add/remove 数量、不可用报价数。"""
    actions = flatten_actions(decisions)
    return {
        "apps": len(decisions),
        "targets": sum(len(d.target_account_ids) for d in decisions),
        "adds": sum(1 for a in actions if a.action == ACTION_ADD),
        "removes": sum(1 for a in actions if a.action == ACTION_REMOVE),
        "unavailable": sum(len(d.unavailable_account_ids) for d in decisions),
    }
