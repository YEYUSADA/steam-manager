"""功能二（游戏库）扫描：通过 Steam Web API 获取每个账号“直接拥有”的游戏。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.config import Config
from steam_manager.steam_api.endpoints import StoreApi
from steam_manager.steam_api.errors import SteamError
from steam_manager.storage.dao import Repositories
from steam_manager.storage.models import Account

logger = logging.getLogger(__name__)


@dataclass
class LibraryScanSummary:
    """游戏库扫描结果摘要。"""

    scanned: List[str] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    game_counts: Dict[str, int] = field(default_factory=dict)


class LibraryScanner:
    """直接拥有游戏扫描器（``owned_games.is_family_shared = False``）。"""

    def __init__(
        self,
        *,
        config: Config,
        repos: Repositories,
        store_api: StoreApi,
        secrets: SecretsRepository,
        warn: Optional[Callable[[str], None]] = None,
    ) -> None:
        """初始化。

        Args:
            config: 全局配置（可提供全局 ``steam_api.web_api_key`` 兜底）
            repos: 数据访问聚合
            store_api: 公开 Steam API
            secrets: 账号凭据仓库（读取账号级 API Key）
            warn: 告警回调
        """
        self.config = config
        self.repos = repos
        self.store_api = store_api
        self.secrets = secrets
        self._warn = warn or (lambda msg: logger.warning(msg))

    def scan_accounts(self, accounts: Sequence[Account]) -> LibraryScanSummary:
        """扫描一批账号的直接拥有游戏。

        单个账号失败（缺少 API Key、资料私密、接口失败）只跳过该账号并保留其
        旧数据，不影响其他账号。
        """
        summary = LibraryScanSummary()
        fallback_key = str(self.config.get("steam_api.web_api_key", "") or "")
        for account in accounts:
            api_key = self.secrets.get(account.id).web_api_key or fallback_key
            if not api_key:
                reason = "未配置 Steam Web API Key（账号级或全局 steam_api.web_api_key），跳过游戏库扫描"
                summary.skipped.append((account.label, reason))
                self._warn(f"[{account.label}] {reason}")
                continue
            try:
                games = self.store_api.get_owned_games(api_key, account.steam_id64)
            except SteamError as exc:
                reason = f"获取已拥有游戏失败，跳过（保留旧数据）：{exc}"
                summary.skipped.append((account.label, reason))
                self._warn(f"[{account.label}] {reason}")
                continue
            self.repos.library.replace_direct_games(account.id, games)
            summary.scanned.append(account.label)
            summary.game_counts[account.label] = len(games)
        return summary
