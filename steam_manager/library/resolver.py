"""游戏搜索与归属判定（功能二 2.2）。

启动账号优先级：
1. 直接拥有该游戏的账号集合（``is_family_shared = False``）；
2. 若无人直接拥有，则家庭库中可见该游戏的账号集合（``is_family_shared = True``）；
3. 都没有 → 无候选，不启动。

“最近使用的账号”来自 ``launch_history``：先找该游戏最近一次启动账号，再回退到
全局最近一次启动账号，作为交互选择的默认项。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from steam_manager.library.aliases import expand_aliases
from steam_manager.storage.dao import Repositories
from steam_manager.storage.models import OwnedGame

KIND_DIRECT = "direct"
KIND_FAMILY = "family"

SOURCE_LABELS: Dict[str, str] = {
    "web_api": "Web API 直接拥有",
    "family_api": "家庭库（Steam 家庭组）",
    "family_inferred": "家庭库（家庭组推算）",
    "local_cache": "家庭库（本地缓存）",
}


@dataclass(frozen=True)
class LaunchCandidate:
    """一个可用于启动该游戏的账号候选。"""

    appid: int
    game_name: str
    account_id: int
    account_label: str
    kind: str  # direct / family
    source: str = ""                       # web_api / family_inferred / local_cache
    source_account_label: Optional[str] = None  # 家庭库游戏的实际拥有者

    @property
    def is_family(self) -> bool:
        """是否为家庭共享库游戏。"""
        return self.kind == KIND_FAMILY

    @property
    def origin_text(self) -> str:
        """来源的人类可读描述。"""
        base = SOURCE_LABELS.get(self.source, self.source or "-")
        if self.is_family and self.source_account_label:
            return f"{base}，拥有者：{self.source_account_label}"
        if self.is_family and self.source == "family_api":
            return f"{base}，拥有者为其他家庭成员"
        if self.is_family and self.source in {"local_cache", "family_inferred"}:
            return f"{base}，拥有者未知（未登记或未扫描直接库）"
        return base


@dataclass
class GameHit:
    """搜索命中的游戏（跨账号聚合）。"""

    appid: int
    game_name: str
    direct_accounts: List[str] = field(default_factory=list)
    family_accounts: List[str] = field(default_factory=list)

    @property
    def direct_count(self) -> int:
        return len(self.direct_accounts)

    @property
    def family_count(self) -> int:
        return len(self.family_accounts)


@dataclass
class Resolution:
    """某 AppID 的归属判定结果。"""

    appid: int
    game_name: str
    candidates: List[LaunchCandidate]   # 按优先级筛出的候选（直接拥有优先）
    all_candidates: List[LaunchCandidate]
    has_direct: bool


class LibraryResolver:
    """基于 owned_games 的搜索、归属判定与默认候选。"""

    def __init__(self, repos: Repositories) -> None:
        self.repos = repos

    # ------------------------------------------------------------------ 搜索
    def search(self, keyword: str) -> List[GameHit]:
        """按关键字搜索启用账号可见的游戏。

        支持：中文官方名、英文原名（大小写不敏感）、常见中文俗称（见 aliases 模块）、
        AppID 精确匹配。展示名优先使用中文名，没有中文名时回退英文名。

        Args:
            keyword: 游戏名关键字（中/英文或俗称）或 AppID

        Returns:
            聚合后的 GameHit 列表：AppID 精确匹配优先，其次名称前缀匹配，再按名称排序。
        """
        keyword = keyword.strip()
        if not keyword:
            return []
        enabled = {a.id: a.label for a in self.repos.accounts.list_all(enabled_only=True)}
        zh_names = self.repos.app_names.all_names()

        # 关键字本身 + 命中的中文俗称展开出的英文关键词，合并去重
        queries = [keyword]
        for term in expand_aliases(keyword):
            if term.lower() != keyword.lower() and term not in queries:
                queries.append(term)
        unique_rows: Dict[Tuple[int, int, bool], OwnedGame] = {}
        for query in queries:
            for game in self.repos.library.find_games(query):
                if game.account_id not in enabled:
                    continue
                unique_rows[(game.account_id, game.appid, game.is_family_shared)] = game
        rows = list(unique_rows.values())

        grouped: Dict[int, GameHit] = {}
        for game in rows:
            hit = grouped.get(game.appid)
            if hit is None:
                display = zh_names.get(game.appid) or game.name or f"App {game.appid}"
                hit = GameHit(appid=game.appid, game_name=display)
                grouped[game.appid] = hit
            elif hit.game_name.startswith("App ") or not hit.game_name:
                hit.game_name = zh_names.get(game.appid) or game.name or hit.game_name
            label = enabled[game.account_id]
            bucket = hit.family_accounts if game.is_family_shared else hit.direct_accounts
            if label not in bucket:
                bucket.append(label)

        kw_lower = keyword.lower()
        hits = list(grouped.values())
        for hit in hits:
            for bucket in (hit.direct_accounts, hit.family_accounts):
                bucket.sort()

        def sort_key(hit: GameHit) -> Tuple[int, int, str]:
            name_lower = hit.game_name.lower()
            if str(hit.appid) == keyword:
                rank = 0
            elif name_lower.startswith(kw_lower):
                rank = 1
            elif kw_lower in name_lower:
                rank = 2
            else:
                rank = 3
            return rank, -hit.direct_count, name_lower

        hits.sort(key=sort_key)
        return hits

    # ------------------------------------------------------------------ 归属
    def resolve(self, appid: int) -> Optional[Resolution]:
        """确定某 AppID 的可启动账号候选。

        Returns:
            Resolution；没有任何启用账号拥有/可见该游戏时返回 None。
        """
        accounts = self.repos.accounts.list_all(enabled_only=True)
        labels = {a.id: a.label for a in accounts}
        rows = [g for g in self.repos.library.list_games() if g.appid == appid and g.account_id in labels]
        if not rows:
            return None
        direct_rows = [g for g in rows if not g.is_family_shared]
        family_rows = [g for g in rows if g.is_family_shared]
        chosen = direct_rows if direct_rows else family_rows
        chosen_sorted = sorted(chosen, key=lambda g: g.account_id)
        candidates = [self._to_candidate(g, labels) for g in chosen_sorted]
        all_candidates = [
            self._to_candidate(g, labels)
            for g in sorted(rows, key=lambda g: (g.is_family_shared, g.account_id))
        ]
        name = self.repos.app_names.all_names().get(appid) or self._pick_name(rows, direct_rows)
        return Resolution(
            appid=appid,
            game_name=name,
            candidates=candidates,
            all_candidates=all_candidates,
            has_direct=bool(direct_rows),
        )

    def default_candidate_index(self, resolution: Resolution) -> int:
        """候选列表中的默认下标：优先该游戏最近使用的账号，其次全局最近使用。"""
        if not resolution.candidates:
            return -1
        ids = [c.account_id for c in resolution.candidates]
        last = self.repos.launches.last_account_for_appid(resolution.appid)
        if last is None or last not in ids:
            last = self.repos.launches.last_account_overall()
        return ids.index(last) if last in ids else 0

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _to_candidate(game: OwnedGame, labels: Dict[int, str]) -> LaunchCandidate:
        """OwnedGame → LaunchCandidate。"""
        source_label = labels.get(game.source_account_id) if game.source_account_id else None
        return LaunchCandidate(
            appid=game.appid,
            game_name=game.name or f"App {game.appid}",
            account_id=game.account_id,
            account_label=labels[game.account_id],
            kind=KIND_FAMILY if game.is_family_shared else KIND_DIRECT,
            source=game.source,
            source_account_label=source_label,
        )

    @staticmethod
    def _pick_name(rows: Sequence[OwnedGame], direct_rows: Sequence[OwnedGame]) -> str:
        """从记录中挑选展示名称（优先直接拥有行的非空名称）。"""
        for pool in (direct_rows, rows):
            for game in pool:
                if game.name:
                    return game.name
        return f"App {rows[0].appid}" if rows else "未知游戏"

    def account_label_map(self) -> Dict[int, str]:
        """便捷方法：返回启用账号 id → label。"""
        return {a.id: a.label for a in self.repos.accounts.list_all(enabled_only=True)}
