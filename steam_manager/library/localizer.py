"""游戏库中文本地化名称补全：把商店返回的简体中文名写入 ``app_names`` 缓存表。

为什么需要：``IPlayerService/GetOwnedGames`` 只返回英文名（如 ``Cyberpunk 2077``），
用户用“赛博朋克”搜索就搜不到；``IStoreBrowseService/GetItems`` 可按语言返回商店展示名，
批量写入缓存后搜索与列表都能显示中文名，同时英文原名仍保留可搜。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from steam_manager.steam_api.endpoints import StoreApi
from steam_manager.storage.dao import Repositories

logger = logging.getLogger(__name__)


@dataclass
class LocalizeResult:
    """一次本地化补全的结果。"""

    requested: int = 0  # 本次请求的 AppID 数
    fetched: int = 0    # 商店返回了名称的数量
    updated: int = 0    # 写入缓存表的数量


class AppNameLocalizer:
    """批量补全 ``app_names`` 表。"""

    def __init__(
        self,
        *,
        store_api: StoreApi,
        repos: Repositories,
        warn: Optional[Callable[[str], None]] = None,
        batch_size: int = 120,
        language: str = "schinese",
    ) -> None:
        """初始化。

        Args:
            store_api: 公开商店接口
            repos: 数据访问聚合
            warn: 告警回调
            batch_size: 单批 AppID 数
            language: 目标语言（默认简体中文）
        """
        self.store_api = store_api
        self.repos = repos
        self._warn = warn or (lambda msg: logger.warning(msg))
        self.batch_size = max(1, int(batch_size))
        self.language = language

    def localize(self, appids: Optional[Iterable[int]] = None, *, force: bool = False) -> LocalizeResult:
        """为缺少中文名的 AppID 拉取商店展示名并写入缓存。

        Args:
            appids: 指定 AppID 集合；None 表示数据库中全部游戏库 AppID
            force: True 时忽略缓存，重新获取所有目标 AppID 的名称

        Returns:
            LocalizeResult。
        """
        if appids is None:
            targets = sorted({game.appid for game in self.repos.library.list_games()})
        else:
            targets = sorted({int(a) for a in appids})
        existing = self.repos.app_names.all_names()
        if not force:
            targets = [appid for appid in targets if appid not in existing]
        result = LocalizeResult(requested=len(targets))
        if not targets:
            return result
        fetched: dict = {}
        for start in range(0, len(targets), self.batch_size):
            chunk = targets[start : start + self.batch_size]
            names = self.store_api.get_localized_names(
                chunk, language=self.language, batch_size=self.batch_size
            )
            fetched.update(names)
        result.fetched = len(fetched)
        if fetched:
            result.updated = self.repos.app_names.upsert_many(fetched)
        if result.fetched == 0 and result.requested > 0:
            self._warn("未能从商店接口获取到游戏中文名（网络或接口异常）；中文搜索可能不可用，英文名与 AppID 仍可搜索")
        return result
