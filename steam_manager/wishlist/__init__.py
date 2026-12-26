"""功能一：多地区愿望单比价与自动调度。"""

from __future__ import annotations

from steam_manager.wishlist.comparator import (
    ACTION_ADD,
    ACTION_REMOVE,
    AccountOffer,
    AppDecision,
    PlannedAction,
    flatten_actions,
    plan_app_decision,
    summarize_decisions,
    to_cents,
)
from steam_manager.wishlist.executor import ExecutionReport, WishlistExecutor
from steam_manager.wishlist.scanner import ScanSummary, WishlistScanner
from steam_manager.wishlist.service import AppReport, SyncOutcome, WishlistService

__all__ = [
    "ACTION_ADD",
    "ACTION_REMOVE",
    "AccountOffer",
    "AppDecision",
    "AppReport",
    "ExecutionReport",
    "PlannedAction",
    "ScanSummary",
    "SyncOutcome",
    "WishlistExecutor",
    "WishlistScanner",
    "WishlistService",
    "flatten_actions",
    "plan_app_decision",
    "summarize_decisions",
    "to_cents",
]
