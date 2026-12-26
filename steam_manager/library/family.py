"""家庭库游戏三阶段方案（功能二 2.1）。

Web API ``GetOwnedGames`` 无法获取“家庭库中可见的游戏”，因此按以下优先级补齐
``owned_games(is_family_shared = 1)``：

* **阶段 C（主方案，Steam 家庭组接口）**：用账号已保存的商店登录 Cookie
  （``steamLoginSecure`` 里的 JWT 作为 ``access_token``）调用
  ``IFamilyGroupsService/GetFamilyGroupForUser`` 与 ``GetSharedLibraryApps``，
  得到家庭组共享库中当前账号真正可玩的游戏（``exclude_reason == 0`` 且不是自己拥有）。
  写入 ``source='family_api'``。只要账号之前扫码登录过即可工作，无需配置。
  新版 Steam 客户端已不再把共享列表写进本地文件，这是最可靠的来源。

* **阶段 A（辅助，推算）**：读取家庭组关系（配置 ``family.groups``、settings 表或
  阶段 C 自动发现的同组账号），账号 B 可见的家庭库 = 组内其他账号直接拥有、且不在
  ``excluded_appids`` 黑名单、且 B 自己并未直接拥有的游戏；也支持用
  ``family.manual_shared`` 为某账号手工指定可见 AppID 列表（优先级更高）。
  写入 ``source='family_inferred'``，并尽量记录 ``source_account_id``。

* **阶段 B（旧版客户端本地缓存，兼容保留）**：扫描 ``Steam/userdata/<accountid3>/
  config/localconfig.vdf``，递归寻找旧版家庭库列表键（默认 FamilySharedApps /
  SharedLibraryApps / FamilySharedAppIDs / SharedApps）。2024+ 新版客户端已不再写入
  这些键（改为 ``FamilyGroup`` 成员节点），阶段 C 成功时不重复告警。

各来源分别整体替换自己的记录：来源消失（退组、缓存变化）不会残留幽灵条目。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.config import Config
from steam_manager.steam_api.errors import SteamError
from steam_manager.steam_api.family_api import FamilyGroupsApi, extract_store_access_token
from steam_manager.storage.dao import Repositories
from steam_manager.storage.models import Account, OwnedGame
from steam_manager.switcher.paths import resolve_steam_dir
from steam_manager.utils.vdf import VdfParseError, load_vdf

logger = logging.getLogger(__name__)

# owned_games.source：Steam 家庭组接口来源
FAMILY_API_SOURCE = "family_api"
# AppID 合理上限（用于从字符串中提取数字时过滤掉时间戳等大数）
_MAX_APPID = 10_000_000
_DIGITS_RE = re.compile(r"\d+")


@dataclass
class FamilyScanSummary:
    """家庭库扫描摘要。"""

    api: Dict[str, int] = field(default_factory=dict)       # 阶段 C：label → 记录数
    inferred: Dict[str, int] = field(default_factory=dict)  # 阶段 A：label → 记录数
    local: Dict[str, int] = field(default_factory=dict)     # 阶段 B：label → 记录数
    warnings: List[str] = field(default_factory=list)


def _normalize_appid(value: Any) -> Optional[int]:
    """把任意值尝试转为合法 AppID，失败返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    return number if 1 <= number <= _MAX_APPID else None


def _collect_appids(value: Any) -> Set[int]:
    """从家庭库列表节点中提取 AppID 集合。

    兼容多种可能结构：``["440", "620"]``、``{"440": "1", "620": {...}}``、
    ``"440,620"`` 以及嵌套 dict。
    """
    result: Set[int] = set()
    if isinstance(value, dict):
        for key, nested in value.items():
            appid = _normalize_appid(key)
            if appid is not None:
                result.add(appid)
            else:
                result |= _collect_appids(nested)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, (dict, list, tuple, set)):
                result |= _collect_appids(item)
            else:
                appid = _normalize_appid(item)
                if appid is not None:
                    result.add(appid)
    elif isinstance(value, int):
        appid = _normalize_appid(value)
        if appid is not None:
            result.add(appid)
    elif isinstance(value, str):
        for token in _DIGITS_RE.findall(value):
            appid = _normalize_appid(token)
            if appid is not None:
                result.add(appid)
    return result


def extract_shared_appids(data: Any, keys: Iterable[str]) -> Optional[Set[int]]:
    """在已解析的 VDF/JSON 数据结构中递归查找家庭库列表。

    Args:
        data: 解析后的嵌套字典/列表
        keys: 需要识别的键名集合（不区分大小写）

    Returns:
        找到的家庭库 AppID 集合；**未出现任何目标键时返回 None**（表示缓存结构
        不可识别，调用方不应据此清空已有数据）。目标键存在但值为空则返回空集合。
    """
    lowered = {str(k).lower() for k in keys}
    found_key = False
    collected: Set[int] = set()

    def walk(node: Any) -> None:
        nonlocal found_key
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in lowered:
                    found_key = True
                    collected.update(_collect_appids(value))
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return collected if found_key else None


def extract_shared_appids_from_file(path: Path, keys: Iterable[str]) -> Optional[Set[int]]:
    """读取 VDF 或 JSON 缓存文件并提取家庭库 AppID。

    Returns:
        AppID 集合；文件格式无法识别/未找到目标键时返回 None。

    Raises:
        OSError: 文件无法读取。
    """
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            return None
        return extract_shared_appids(data, keys)
    try:
        data = load_vdf(path)
    except VdfParseError:
        return None
    return extract_shared_appids(data, keys)


class FamilyLibraryService:
    """家庭库两阶段扫描服务。"""

    def __init__(
        self,
        *,
        config: Config,
        repos: Repositories,
        warn: Optional[Callable[[str], None]] = None,
        family_api: Optional[FamilyGroupsApi] = None,
        secrets: Optional[SecretsRepository] = None,
    ) -> None:
        """初始化。

        Args:
            config: 全局配置
            repos: 数据访问聚合
            warn: 告警回调（同时记录进 FamilyScanSummary.warnings 供 CLI 展示）
            family_api: Steam 家庭组接口客户端；缺省时跳过阶段 C（仅测试/离线场景）
            secrets: 账号凭据仓库（读取商店 Cookie 里的 JWT）；缺省时跳过阶段 C
        """
        self.config = config
        self.repos = repos
        self.family_api = family_api
        self.secrets = secrets
        self._external_warn = warn or (lambda msg: logger.warning(msg))
        # 阶段 C 自动发现的家庭组关系（label → 同组其他已登记账号 label），供阶段 A/B 复用
        self._discovered_groups: Dict[str, List[str]] = {}

    # ------------------------------------------------------------------ 配置读取
    def _load_relationships(self) -> Tuple[Dict[str, List[str]], Dict[str, List[int]], Set[int]]:
        """合并 YAML 配置与 settings 表中的家庭组关系 / 手动列表 / 黑名单。

        settings 表中的值优先（可由 ``config set`` 或后续扩展的 CLI 命令热更新），
        YAML 配置作为基础。
        """
        groups: Dict[str, List[str]] = {}

        def merge_groups(source: Any) -> None:
            if not isinstance(source, dict):
                return
            for label, members in source.items():
                if not isinstance(members, (list, tuple, set)):
                    continue
                bucket = groups.setdefault(str(label), [])
                for member in members:
                    name = str(member).strip()
                    if name and name not in bucket:
                        bucket.append(name)

        merge_groups(self.config.get("family.groups", {}) or {})
        merge_groups(self.repos.settings.get_json("family.groups", {}) or {})
        merge_groups(self._discovered_groups)

        manual: Dict[str, List[int]] = {}

        def merge_manual(source: Any) -> None:
            if not isinstance(source, dict):
                return
            for label, appids in source.items():
                if not isinstance(appids, (list, tuple, set)):
                    continue
                parsed: List[int] = []
                for raw in appids:
                    appid = _normalize_appid(raw)
                    if appid is not None and appid not in parsed:
                        parsed.append(appid)
                manual[str(label)] = parsed

        merge_manual(self.config.get("family.manual_shared", {}) or {})
        merge_manual(self.repos.settings.get_json("family.manual_shared", {}) or {})

        raw_excluded = self.config.get("family.excluded_appids", []) or []
        excluded: Set[int] = set()
        for raw in raw_excluded:
            appid = _normalize_appid(raw)
            if appid is not None:
                excluded.add(appid)
        return groups, manual, excluded

    def _warn(self, summary: FamilyScanSummary, message: str) -> None:
        """记录告警：写入摘要并回调。"""
        summary.warnings.append(message)
        self._external_warn(message)

    # ------------------------------------------------------------------ 公共入口
    def scan_all(self) -> FamilyScanSummary:
        """依次执行阶段 C（Steam 家庭组接口）→ 阶段 A（推算）→ 阶段 B（本地缓存），返回合并摘要。"""
        summary = self.scan_family_api()
        covered = set(summary.api)
        groups = self.scan_groups()
        summary.inferred.update(groups.inferred)
        summary.warnings.extend(groups.warnings)
        local = self.scan_local_cache(covered_labels=covered)
        summary.local.update(local.local)
        summary.warnings.extend(local.warnings)
        return summary

    # ------------------------------------------------------------------ 阶段 C
    def scan_family_api(self) -> FamilyScanSummary:
        """阶段 C：调用 Steam 家庭组接口获取每个账号真正可见的家庭共享游戏。

        令牌来自已保存的商店 Cookie（``steamLoginSecure`` 内的 JWT），因此要求账号
        此前扫码登录过。单个账号失败（未登录、令牌过期、接口异常）只告警并保留其
        已有的 ``family_api`` 旧记录，不影响其他账号。
        """
        summary = FamilyScanSummary()
        if self.family_api is None or self.secrets is None:
            return summary
        accounts = self.repos.accounts.list_all(enabled_only=True)
        if not accounts:
            return summary
        direct = self._direct_games_by_account()
        names = self._load_name_hints()
        _, _, excluded = self._load_relationships()
        sid_to_id = {a.steam_id64: a.id for a in accounts}
        group_of: Dict[str, str] = {}

        for account in accounts:
            try:
                sec = self.secrets.get(account.id)
            except Exception as exc:  # noqa: BLE001 - 解密失败按无会话处理
                self._warn(summary, f"[{account.label}] 读取商店登录会话失败，跳过家庭库查询：{exc}")
                continue
            token = extract_store_access_token(sec.cookies)
            if not token:
                self._warn(
                    summary,
                    f"[{account.label}] 未保存有效的商店登录会话（steamLoginSecure），无法查询 Steam 家庭组；"
                    "请对该账号重新扫码登录（菜单 4）后再扫描游戏库",
                )
                continue
            try:
                group = self.family_api.get_family_group(token, account.steam_id64)
            except SteamError as exc:
                self._warn(
                    summary,
                    f"[{account.label}] 查询 Steam 家庭组失败（商店登录可能已过期，请重新扫码登录）：{exc}",
                )
                continue
            if group is None:
                # 未加入任何家庭组：清掉该来源旧记录（确实没有共享库）
                self.repos.library.replace_family_games(account.id, [], source=FAMILY_API_SOURCE)
                summary.api[account.label] = 0
                continue
            try:
                apps = self.family_api.get_shared_library_apps(token, group.family_groupid)
            except SteamError as exc:
                self._warn(summary, f"[{account.label}] 查询 Steam 家庭共享库失败：{exc}")
                continue

            group_of[account.label] = group.family_groupid
            own_direct = direct.get(account.id, {})
            rows: List[OwnedGame] = []
            for app in apps:
                if not app.shareable or app.appid in excluded or app.appid in own_direct:
                    continue
                if account.steam_id64 in app.owner_steamids:
                    continue  # 自己直接拥有的按直接拥有处理
                owner_id = next(
                    (
                        sid_to_id[owner]
                        for owner in app.owner_steamids
                        if owner in sid_to_id and owner != account.steam_id64
                    ),
                    None,
                )
                rows.append(
                    OwnedGame(
                        account_id=account.id,
                        appid=app.appid,
                        name=app.name or names.get(app.appid),
                        is_family_shared=True,
                        source_account_id=owner_id,
                    )
                )
            self.repos.library.replace_family_games(account.id, rows, source=FAMILY_API_SOURCE)
            summary.api[account.label] = len(rows)

        # 同一家庭组 ID 下的已登记账号互为组员 → 自动作为阶段 A 的分组关系
        by_group: Dict[str, List[str]] = {}
        for label, groupid in group_of.items():
            by_group.setdefault(groupid, []).append(label)
        self._discovered_groups = {}
        for peers in by_group.values():
            if len(peers) < 2:
                continue
            for label in peers:
                self._discovered_groups[label] = [other for other in peers if other != label]
        return summary

    # ------------------------------------------------------------------ 阶段 A
    def scan_groups(self) -> FamilyScanSummary:
        """阶段 A：按家庭组 / 手动列表推算每个启用账号可见的家庭库游戏。"""
        summary = FamilyScanSummary()
        accounts = self.repos.accounts.list_all(enabled_only=True)
        if not accounts:
            return summary
        by_label = {a.label: a for a in accounts}
        direct = self._direct_games_by_account()
        names = self._load_name_hints()

        groups, manual, excluded = self._load_relationships()
        for label in groups:
            if label not in by_label:
                self._warn(summary, f"家庭组配置引用了不存在或已停用的账号：{label}")
        for label, members in groups.items():
            for member in members:
                if member not in by_label:
                    self._warn(summary, f"家庭组 [{label}] 引用了不存在或已停用的成员：{member}")

        for account in accounts:
            own_direct = direct.get(account.id, {})
            manual_appids = manual.get(account.label)
            rows: List[OwnedGame] = []
            if manual_appids is not None:
                # 手动列表优先于组推算：完全以手动列表为准
                for appid in manual_appids:
                    if appid in excluded or appid in own_direct:
                        continue
                    owner_id, owner_name = self._lookup_owner(
                        appid, self._member_ids(account, groups, by_label), direct
                    )
                    rows.append(
                        OwnedGame(
                            account_id=account.id,
                            appid=appid,
                            name=owner_name or names.get(appid),
                            is_family_shared=True,
                            source_account_id=owner_id,
                        )
                    )
            else:
                seen: Set[int] = set()
                # 也允许“组配置写在成员一侧但未反向声明”的写法：谁声明了 account 谁算组员
                member_labels = list(groups.get(account.label, []))
                for other_label, members in groups.items():
                    if account.label in members and other_label != account.label:
                        if other_label not in member_labels:
                            member_labels.append(other_label)
                for other_label in member_labels:
                    other = by_label.get(other_label)
                    if other is None or other.id == account.id:
                        continue
                    for appid, name in direct.get(other.id, {}).items():
                        if appid in seen or appid in excluded or appid in own_direct:
                            continue
                        seen.add(appid)
                        rows.append(
                            OwnedGame(
                                account_id=account.id,
                                appid=appid,
                                name=name or names.get(appid),
                                is_family_shared=True,
                                source_account_id=other.id,
                            )
                        )
            self.repos.library.replace_family_games(account.id, rows, source="family_inferred")
            summary.inferred[account.label] = len(rows)
        return summary

    def _member_ids(
        self,
        account: Account,
        groups: Dict[str, List[str]],
        by_label: Dict[str, Account],
    ) -> List[int]:
        """返回与 account 同组的其他账号主键列表（双向声明都算）。"""
        labels = set(groups.get(account.label, []))
        for other_label, members in groups.items():
            if account.label in members:
                labels.add(other_label)
        labels.discard(account.label)
        ids: List[int] = []
        for label in labels:
            other = by_label.get(label)
            if other is not None and other.id != account.id:
                ids.append(other.id)
        return ids

    # ------------------------------------------------------------------ 阶段 B
    def scan_local_cache(self, covered_labels: Optional[Set[str]] = None) -> FamilyScanSummary:
        """阶段 B：解析旧版 Steam 缓存中的家庭库列表（需要该账号已在本机登录过）。

        Args:
            covered_labels: 阶段 C（家庭组接口）已成功覆盖的账号 label；这些账号的
                新版缓存里没有共享列表键属于正常现象，不再逐个告警。
        """
        summary = FamilyScanSummary()
        covered = covered_labels or set()
        accounts = self.repos.accounts.list_all(enabled_only=True)
        if not accounts:
            return summary
        steam_dir = resolve_steam_dir(self.config)
        if steam_dir is None:
            self._warn(summary, "阶段 B 跳过：未找到 Steam 安装目录（可在 config 中设置 steam.install_path）")
            return summary

        candidates = self._candidate_cache_files(steam_dir, summary)
        if not candidates:
            self._warn(
                summary,
                "阶段 B 跳过：未发现本地缓存候选文件（需要至少登录过一次 Steam 客户端，"
                "或在 family.local_cache_candidates 中显式指定文件）",
            )
            return summary

        keys = [str(k) for k in (self.config.get("family.local_cache_keys", []) or [])]
        if not keys:
            keys = ["FamilySharedApps", "SharedLibraryApps", "FamilySharedAppIDs", "SharedApps"]
        groups, _, excluded = self._load_relationships()
        direct = self._direct_games_by_account()
        names = self._load_name_hints()

        for path in candidates:
            target = self._account_for_cache_file(path, accounts, steam_dir)
            if target is None:
                self._warn(
                    summary,
                    f"阶段 B 跳过 {path}：无法把该缓存文件归属到已登记账号"
                    "（userdata 目录名需等于账号 SteamID3，或在 loginusers.vdf 中为最近登录账号）",
                )
                continue
            try:
                shared = extract_shared_appids_from_file(path, keys)
            except OSError as exc:
                self._warn(summary, f"阶段 B 读取 {path} 失败：{exc}")
                continue
            if shared is None:
                if target.label in covered:
                    logger.debug("阶段 B：%s 为旧版缓存结构（无共享列表键），已由家庭组接口覆盖", path)
                    continue
                self._warn(
                    summary,
                    f"阶段 B 未在 {path} 中找到旧版家庭库列表键（{', '.join(keys)}）："
                    "新版 Steam 客户端只在 localconfig.vdf 记录 FamilyGroup 成员、不再保存共享游戏列表；"
                    "请优先保证该账号已扫码登录（使用 Steam 家庭组接口），"
                    "或确认该账号确实加入了家庭组",
                )
                continue
            own_direct = direct.get(target.id, {})
            member_ids = self._member_ids(target, groups, self._label_map(accounts))
            rows: List[OwnedGame] = []
            for appid in sorted(shared):
                if appid in excluded or appid in own_direct:
                    continue  # 自己直接拥有的按直接拥有处理，不进家庭库列表
                owner_id, owner_name = self._lookup_owner(appid, member_ids, direct, exclude_id=target.id)
                rows.append(
                    OwnedGame(
                        account_id=target.id,
                        appid=appid,
                        name=owner_name or names.get(appid),
                        is_family_shared=True,
                        source_account_id=owner_id,
                    )
                )
            self.repos.library.replace_family_games(target.id, rows, source="local_cache")
            summary.local[target.label] = len(rows)
            if not rows:
                self._warn(summary, f"阶段 B 在 {path} 中找到家庭库列表但为空（当前无共享游戏或解析为空）")
        return summary

    def _candidate_cache_files(self, steam_dir: Path, summary: FamilyScanSummary) -> List[Path]:
        """确定阶段 B 要解析的缓存文件列表。"""
        configured = self.config.get("family.local_cache_candidates", []) or []
        if configured:
            result: List[Path] = []
            for raw in configured:
                path = Path(str(raw)).expanduser()
                if path.exists() and path.is_file():
                    result.append(path)
                else:
                    self._warn(summary, f"family.local_cache_candidates 中的文件不存在：{path}")
            return result
        userdata = steam_dir / "userdata"
        if not userdata.is_dir():
            return []
        # 每个已登录过的本地账号各有一份 localconfig.vdf；按修改时间倒序
        files = sorted(
            userdata.glob("*/config/localconfig.vdf"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
        return files

    def _account_for_cache_file(
        self, path: Path, accounts: Sequence[Account], steam_dir: Path
    ) -> Optional[Account]:
        """把缓存文件归属到账号：优先 userdata/<accountid3> 目录名，其次 loginusers 最近登录。"""
        try:
            parts = list(path.parts)
            for index, part in enumerate(parts[:-1]):
                if part.lower() == "userdata":
                    folder = parts[index + 1]
                    if folder.isdigit():
                        account_id3 = int(folder)
                        for account in accounts:
                            if account.account_id3 == account_id3:
                                return account
                    break
        except (ValueError, IndexError):
            pass
        # 显式指定的候选文件：归给 loginusers.vdf 中 MostRecent 的账号
        try:
            from steam_manager.switcher.loginusers import LoginUsersManager

            vdf_path = steam_dir / "config" / "loginusers.vdf"
            if vdf_path.exists():
                manager = LoginUsersManager(vdf_path, self.config.backup_dir)
                recent = manager.get_most_recent()
                if recent:
                    for account in accounts:
                        if account.steam_id64 == recent:
                            return account
        except Exception as exc:  # noqa: BLE001 - 推断失败按无法归属处理
            logger.debug("通过 loginusers 归属缓存文件失败：%s", exc)
        return None

    # ------------------------------------------------------------------ 辅助
    @staticmethod
    def _label_map(accounts: Sequence[Account]) -> Dict[str, Account]:
        return {a.label: a for a in accounts}

    def _direct_games_by_account(self) -> Dict[int, Dict[int, str]]:
        """``{account_id: {appid: name}}``，仅直接拥有的游戏。"""
        result: Dict[int, Dict[int, str]] = {}
        for game in self.repos.library.list_games(family_only=False):
            result.setdefault(game.account_id, {})[game.appid] = game.name or f"App {game.appid}"
        return result

    def _load_name_hints(self) -> Dict[int, str]:
        """AppID → 名称提示：来自已有游戏库记录和愿望单记录。"""
        names: Dict[int, str] = {}
        for game in self.repos.library.list_games():
            if game.name and game.appid not in names:
                names[game.appid] = game.name
        for item in self.repos.wishlist.list_wishlist():
            if item.name and item.appid not in names:
                names[item.appid] = item.name
        return names

    @staticmethod
    def _lookup_owner(
        appid: int,
        preferred_ids: Sequence[int],
        direct: Dict[int, Dict[int, str]],
        *,
        exclude_id: Optional[int] = None,
    ) -> Tuple[Optional[int], Optional[str]]:
        """查找某 AppID 的直接拥有者：优先家庭组成员，其次任意其他账号。"""
        order: List[int] = [i for i in preferred_ids if i != exclude_id]
        order.extend(i for i in direct if i not in order and i != exclude_id)
        for account_id in order:
            games = direct.get(account_id)
            if games and appid in games:
                return account_id, games[appid]
        return None, None
