"""比价器边界测试：容差含等号、并列最低、锁区、add/remove 方向。"""

from __future__ import annotations

from steam_manager.wishlist.comparator import (
    ACTION_ADD,
    ACTION_REMOVE,
    AccountOffer,
    flatten_actions,
    plan_app_decision,
    summarize_decisions,
)


def offer(account_id: int, price, *, available: bool = True, note: str = "") -> AccountOffer:
    """快捷构造报价。"""
    return AccountOffer(
        account_id=account_id,
        account_label=f"acc{account_id}",
        appid=100,
        price_cny=price,
        available=available,
        note=note,
    )


def test_tolerance_one_yuan_exactly_kept_and_removed_beyond():
    # A=10.00 最低；B=11.00 差价恰好 1.00 应保留；C=11.01 超出 1 分应移除
    offers = [offer(1, 10.00), offer(2, 11.00), offer(3, 11.01)]
    decision = plan_app_decision(100, "Game", offers, current_wishlist_account_ids=[1, 2, 3], tolerance_cny=1.00)
    assert decision.min_price_cny == 10.00
    assert decision.target_account_ids == [1, 2]
    assert [(a.account_id, a.action) for a in decision.actions] == [(3, ACTION_REMOVE)]
    assert "¥1.01" in decision.actions[0].reason


def test_float_precision_does_not_break_exact_boundary():
    # 0.1 + 0.2 类浮点误差场景：68.00 与 69.00 的差价应判定为恰好 1.00
    offers = [offer(1, 68.00), offer(2, 69.00)]
    decision = plan_app_decision(100, "Game", offers, current_wishlist_account_ids=[1, 2], tolerance_cny=1.0)
    assert decision.target_account_ids == [1, 2]
    assert decision.actions == []


def test_tied_lowest_are_all_kept():
    offers = [offer(1, 50.00), offer(2, 50.00), offer(3, 60.00)]
    decision = plan_app_decision(100, "Game", offers, [1, 2, 3])
    assert decision.target_account_ids == [1, 2]
    assert [(a.account_id, a.action) for a in decision.actions] == [(3, ACTION_REMOVE)]


def test_unavailable_region_locked_is_not_removed_and_not_min():
    # 账号 2 锁区（available=False，即使 price_cny 很低也不能参与最低价），不应被删除
    offers = [offer(1, 70.00), offer(2, 1.00, available=False, note="地区锁区/不可售"), offer(3, 90.00)]
    decision = plan_app_decision(100, "Game", offers, [1, 2, 3])
    assert decision.min_price_cny == 70.00
    assert decision.target_account_ids == [1]
    assert decision.unavailable_account_ids == [2]
    assert [(a.account_id, a.action) for a in decision.actions] == [(3, ACTION_REMOVE)]
    assert any("保留其愿望单条目" in note and "锁区" in note for note in decision.notes)


def test_price_missing_due_to_exchange_rate_is_unavailable():
    offers = [offer(1, 30.00), offer(2, None, available=True, note="缺少汇率，无法折算")]
    decision = plan_app_decision(100, "Game", offers, [1, 2])
    assert decision.target_account_ids == [1]
    assert decision.unavailable_account_ids == [2]
    # 账号 2 在愿望单中但不可用 → 不删除
    assert decision.actions == []
    assert any("缺少汇率" in note for note in decision.notes)


def test_all_unavailable_yields_no_actions():
    offers = [offer(1, None, available=False), offer(2, None, available=True, note="缺少汇率")]
    decision = plan_app_decision(100, "Game", offers, [1, 2])
    assert decision.min_price_cny is None
    assert decision.target_account_ids == []
    assert decision.actions == []
    assert decision.notes and "不执行任何操作" in decision.notes[0]


def test_cheaper_account_without_item_gets_add_and_expensive_one_gets_remove():
    # 账号 2 更便宜（探测报价）但不在愿望单 → add；账号 1 在愿望单但超出容差 → remove
    offers = [offer(1, 80.00), offer(2, 79.00)]
    decision = plan_app_decision(100, "Game", offers, current_wishlist_account_ids=[1], tolerance_cny=0.0)
    assert decision.target_account_ids == [2]
    assert [(a.account_id, a.action) for a in decision.actions] == [(2, ACTION_ADD), (1, ACTION_REMOVE)]
    assert "当前不在愿望单" in decision.actions[0].reason


def test_add_only_when_existing_wishlist_entry_is_within_tolerance():
    # 账号 2 更便宜（¥79，不在愿望单 → add）；账号 1 ¥80 差价恰好 ¥1.00 ≤ 容差 → 保留不删
    offers = [offer(2, 79.00), offer(1, 80.00)]
    decision = plan_app_decision(100, "Game", offers, current_wishlist_account_ids=[1], tolerance_cny=1.0)
    assert decision.target_account_ids == [1, 2]
    assert [(a.account_id, a.action) for a in decision.actions] == [(2, ACTION_ADD)]


def test_tolerance_zero_keeps_only_min_price():
    offers = [offer(1, 10.00), offer(2, 10.01)]
    decision = plan_app_decision(100, "Game", offers, [1, 2], tolerance_cny=0.0)
    assert decision.target_account_ids == [1]
    assert [(a.account_id, a.action) for a in decision.actions] == [(2, ACTION_REMOVE)]


def test_account_in_wishlist_without_quote_is_left_untouched():
    # 账号 3 当前在愿望单中，但完全没有报价记录（例如探测关闭/失败）→ 不应被误删
    offers = [offer(1, 10.00), offer(2, 11.50)]
    decision = plan_app_decision(100, "Game", offers, current_wishlist_account_ids=[1, 2, 3])
    assert decision.target_account_ids == [1]
    assert [(a.account_id, a.action) for a in decision.actions] == [(2, ACTION_REMOVE)]
    assert any("#3" in note and "保持原状" in note for note in decision.notes)


def test_negative_or_zero_tolerance_is_clamped_and_summary_counts():
    decision = plan_app_decision(100, "Game", [offer(1, 10), offer(2, 12)], [1, 2], tolerance_cny=-5)
    assert decision.target_account_ids == [1]  # 负容差按 0 处理
    summary = summarize_decisions([decision])
    assert summary == {"apps": 1, "targets": 1, "adds": 0, "removes": 1, "unavailable": 0}
    assert len(flatten_actions([decision])) == 1
