"""Steam 家庭组接口（阶段 C）、中文本地化与中文搜索测试。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from steam_manager.config import Config
from steam_manager.library.aliases import expand_aliases
from steam_manager.library.family import FamilyLibraryService
from steam_manager.library.localizer import AppNameLocalizer
from steam_manager.library.resolver import LibraryResolver
from steam_manager.steam_api.endpoints import StoreApi
from steam_manager.steam_api.errors import SteamAuthError, SteamParseError
from steam_manager.steam_api.family_api import (
    FamilyGroupInfo,
    FamilyGroupsApi,
    FamilySharedApp,
    extract_store_access_token,
)
from steam_manager.steam_api.http import HttpJsonClient
from steam_manager.steam_api.ratelimit import RetryPolicy

POLICY = RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=1, backoff_base=0.001, max_backoff=0.01, jitter=0.0)
SID_MAIN = "76561198000000001"
SID_ALT = "76561198000000002"
SID_STRANGER = "76561198000000099"
JWT_A = "eyJhbGciOiJFZERTQSJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
JWT_B = "eyJhbGciOiJFZERTQSJ9.eyJzdWIiOiIyIn0.c2lnbmF0dXJl"


def make_client(handler) -> HttpJsonClient:
    return HttpJsonClient(client=httpx.Client(transport=httpx.MockTransport(handler)), retry_policy=POLICY)


# ---------------------------------------------------------------- 令牌与接口解析
def test_extract_store_access_token_from_cookie_formats():
    assert extract_store_access_token({"steamLoginSecure": f"{SID_MAIN}%7C%7C{JWT_A}"}) == JWT_A
    assert extract_store_access_token({"steamLoginSecure": f"{SID_MAIN}||{JWT_A}"}) == JWT_A
    assert extract_store_access_token({"steamLoginSecure": JWT_A}) == JWT_A
    assert extract_store_access_token({"steamLoginSecure": "not-a-jwt"}) is None
    assert extract_store_access_token({"sessionid": "abc"}) is None
    assert extract_store_access_token(None) is None


def test_family_group_and_shared_library_parsing_and_auth_error():
    seen: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"path": request.url.path, "params": dict(request.url.params)})
        if request.url.path.endswith("GetFamilyGroupForUser/v1/"):
            return httpx.Response(200, json={"response": {"family_groupid": "4296881", "role": 1}})
        return httpx.Response(
            200,
            json={
                "response": {
                    "apps": [
                        {"appid": 570, "name": "Dota 2", "owner_steamids": [SID_ALT], "exclude_reason": 0},
                        {"appid": 570, "name": "Dota 2 dup", "owner_steamids": [SID_ALT], "exclude_reason": 0},
                        {"appid": 440, "name": "TF2", "owner_steamids": [SID_MAIN], "exclude_reason": 3},
                        {"appid": 620, "name": "Portal 2", "owner_steamids": [SID_MAIN, SID_ALT], "exclude_reason": 0},
                        {"appid": "bad", "name": "bad"},
                        "garbage",
                    ]
                }
            },
        )

    api = FamilyGroupsApi(make_client(handler))
    group = api.get_family_group(JWT_A, SID_MAIN)
    assert group == FamilyGroupInfo(family_groupid="4296881", role=1)
    assert seen[0]["params"]["access_token"] == JWT_A and seen[0]["params"]["steamid"] == SID_MAIN

    apps = api.get_shared_library_apps(JWT_A, "4296881")
    assert [a.appid for a in apps] == [570, 440, 620]  # 去重 + 跳过非法项
    assert apps[0].shareable is True and apps[1].shareable is False
    assert apps[2].owner_steamids == (SID_MAIN, SID_ALT)
    assert seen[1]["params"]["family_groupid"] == "4296881"
    assert seen[1]["params"]["include_excluded"] == "true"


def test_family_group_not_member_and_bad_payloads():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("GetFamilyGroupForUser/v1/"):
            if request.url.params.get("steamid") == "none":
                return httpx.Response(200, json={"response": {"family_groupid": "0", "is_not_member_of_any_group": True}})
            return httpx.Response(403, text="forbidden")
        return httpx.Response(200, json={"response": {}})

    api = FamilyGroupsApi(make_client(handler))
    assert api.get_family_group(JWT_A, "none") is None
    with pytest.raises(SteamAuthError):
        api.get_family_group("expired", SID_MAIN)
    with pytest.raises(SteamParseError):
        api.get_shared_library_apps(JWT_A, "4296881")


# ---------------------------------------------------------------- 阶段 C
class _StubSecrets:
    def __init__(self, mapping: Dict[int, str]) -> None:
        self.mapping = mapping

    def get(self, account_id: int):
        token = self.mapping.get(account_id)
        return SimpleNamespace(cookies={"steamLoginSecure": f"{SID_MAIN}%7C%7C{token}"} if token else None)


class _StubFamilyApi:
    def __init__(self, groups: Dict[str, FamilyGroupInfo], apps: Dict[str, List[FamilySharedApp]]) -> None:
        self.groups = groups
        self.apps = apps
        self.fail_for: set = set()

    def get_family_group(self, access_token: str, steamid: str):
        if steamid in self.fail_for:
            raise SteamAuthError("HTTP 403")
        return self.groups.get(steamid)

    def get_shared_library_apps(self, access_token: str, family_groupid: str, *, language: str = "english"):
        return self.apps.get(family_groupid, [])


def _seed_two_accounts(repos):
    main = repos.accounts.add(label="main", steam_id64=SID_MAIN, account_name="main_login")
    alt = repos.accounts.add(label="alt", steam_id64=SID_ALT, account_name="alt_login")
    repos.library.replace_direct_games(main.id, [(620, "Portal 2"), (440, "Team Fortress 2")])
    repos.library.replace_direct_games(alt.id, [(570, "Dota 2")])
    return main, alt


def test_stage_c_populates_family_games_filters_and_discovers_group(repos, monkeypatch):
    monkeypatch.setattr("steam_manager.library.family.resolve_steam_dir", lambda _config: None)
    main, alt = _seed_two_accounts(repos)
    shared = [
        FamilySharedApp(620, "Portal 2", (SID_MAIN, SID_ALT), 0),  # 双方都拥有 → 各自跳过
        FamilySharedApp(570, "Dota 2", (SID_ALT,), 0),             # main 可见（alt 拥有）
        FamilySharedApp(999, "Stranger Game", (SID_STRANGER,), 0),  # 未登记成员拥有
        FamilySharedApp(440, "Team Fortress 2", (SID_MAIN,), 3),   # 被排除（免费/不可共享）
        FamilySharedApp(730, "CS2", (SID_ALT,), 1),               # 被排除（地区/账号限制）
    ]
    api = _StubFamilyApi(
        {SID_MAIN: FamilyGroupInfo("G1"), SID_ALT: FamilyGroupInfo("G1")},
        {"G1": shared},
    )
    secrets = _StubSecrets({main.id: JWT_A, alt.id: JWT_B})
    warnings: List[str] = []
    service = FamilyLibraryService(
        config=Config(data={"family": {}}), repos=repos, warn=warnings.append, family_api=api, secrets=secrets
    )
    summary = service.scan_all()

    assert summary.api == {"main": 2, "alt": 1}
    main_family = {g.appid: g for g in repos.library.list_games(main.id, family_only=True) if g.source == "family_api"}
    alt_family = {g.appid: g for g in repos.library.list_games(alt.id, family_only=True) if g.source == "family_api"}
    assert set(main_family) == {570, 999}
    assert main_family[570].source_account_id == alt.id and main_family[570].name == "Dota 2"
    assert main_family[999].source_account_id is None
    # alt 视角：620 自己也是拥有者、570 是自己直接拥有、999 是未登记成员的游戏
    assert set(alt_family) == {999}
    # 阶段 A 复用阶段 C 自动发现的同组关系：alt 通过推算补出 main 直接拥有的 620/440
    # （570 已由阶段 C 写入，来源保持 family_api 优先不被推算覆盖）
    alt_all = {g.appid: g for g in repos.library.list_games(alt.id, family_only=True)}
    assert {620, 440, 999} <= set(alt_all)
    assert alt_all[620].source == "family_inferred" and alt_all[620].source_account_id == main.id
    assert alt_all[440].source == "family_inferred"
    assert alt_all[999].source == "family_api"
    assert set(main_family) == {570, 999}
    assert main_family[570].source == "family_api"  # 阶段 A 也推算出 570，但不得覆盖更高优先级来源
    # 阶段 C 已覆盖的账号不再出现“localconfig 里找不到共享列表键”的刷屏告警
    assert not any("localconfig" in w for w in warnings)

    resolver = LibraryResolver(repos)
    resolution = resolver.resolve(999)
    assert resolution is not None and not resolution.has_direct
    assert {c.account_label for c in resolution.candidates} == {"main", "alt"}
    assert resolution.candidates[0].source == "family_api"
    assert "Steam 家庭组" in resolution.candidates[0].origin_text
    # 有直接拥有者时仍优先直接拥有，家庭组记录只出现在 all_candidates
    direct = resolver.resolve(570)
    assert direct is not None and direct.has_direct
    assert [c.account_label for c in direct.candidates] == ["alt"]


def test_stage_c_warns_without_session_and_keeps_old_rows_on_auth_error(repos):
    main, alt = _seed_two_accounts(repos)
    # main 先有一份旧的 family_api 记录
    service = FamilyLibraryService(
        config=Config(data={"family": {}}),
        repos=repos,
        warn=lambda _m: None,
        family_api=_StubFamilyApi(
            {SID_MAIN: FamilyGroupInfo("G1")}, {"G1": [FamilySharedApp(570, "Dota 2", (SID_ALT,), 0)]}
        ),
        secrets=_StubSecrets({main.id: JWT_A}),
    )
    service.scan_family_api()
    assert {g.appid for g in repos.library.list_games(main.id, family_only=True)} == {570}

    # 令牌过期（401/403）：告警且保留旧记录
    api = _StubFamilyApi({SID_MAIN: FamilyGroupInfo("G1")}, {"G1": []})
    api.fail_for.add(SID_MAIN)
    warnings: List[str] = []
    FamilyLibraryService(
        config=Config(data={"family": {}}), repos=repos, warn=warnings.append, family_api=api,
        secrets=_StubSecrets({main.id: JWT_A, alt.id: JWT_B}),
    ).scan_family_api()
    assert any("重新扫码登录" in w for w in warnings)
    assert {g.appid for g in repos.library.list_games(main.id, family_only=True)} == {570}

    # 没有 Cookie 的账号：明确提示重新扫码登录
    warnings = []
    FamilyLibraryService(
        config=Config(data={"family": {}}), repos=repos, warn=warnings.append,
        family_api=_StubFamilyApi({}, {}), secrets=_StubSecrets({}),
    ).scan_family_api()
    assert sum("重新扫码登录" in w for w in warnings) == 2

    # 账号不在任何家庭组 → 清空该来源记录，不告警
    warnings = []
    FamilyLibraryService(
        config=Config(data={"family": {}}), repos=repos, warn=warnings.append,
        family_api=_StubFamilyApi({SID_MAIN: FamilyGroupInfo("G1"), SID_ALT: FamilyGroupInfo("G1")}, {"G1": []}),
        secrets=_StubSecrets({main.id: JWT_A, alt.id: JWT_B}),
    ).scan_family_api()
    assert repos.library.list_games(main.id, family_only=True) == []


# ---------------------------------------------------------------- 中文本地化 + 搜索
class _StubStore:
    def __init__(self, names: Dict[int, str]) -> None:
        self.names = names
        self.calls: List[List[int]] = []

    def get_localized_names(self, appids, *, language=None, country_code=None, batch_size=120):
        self.calls.append(list(appids))
        return {a: self.names[a] for a in appids if a in self.names}


def test_localizer_and_chinese_alias_search(repos):
    main = repos.accounts.add(label="main", steam_id64=SID_MAIN, account_name="main_login")
    repos.library.replace_direct_games(
        main.id,
        [(413150, "Stardew Valley"), (1091500, "Cyberpunk 2077"), (367520, "Hollow Knight")],
    )
    store = _StubStore({1091500: "赛博朋克 2077"})
    localizer = AppNameLocalizer(store_api=store, repos=repos, batch_size=2)
    first = localizer.localize()
    assert first.requested == 3 and first.fetched == 1 and first.updated == 1
    assert len(store.calls) == 2  # 分批请求
    # 已缓存的不再重复请求（只有两个缺中文名的）
    second = localizer.localize()
    assert second.requested == 2 and second.fetched == 0
    assert repos.app_names.all_names() == {1091500: "赛博朋克 2077"}

    resolver = LibraryResolver(repos)
    # 中文官方名
    hit = resolver.search("赛博朋克")
    assert [h.appid for h in hit] == [1091500]
    assert hit[0].game_name == "赛博朋克 2077"
    # 英文原名仍可搜，展示中文名
    assert [h.appid for h in resolver.search("cyberpunk")] == [1091500]
    assert resolver.search("cyberpunk")[0].game_name == "赛博朋克 2077"
    # 无官方中文名：内置中文俗称映射（星露谷 → Stardew Valley，空洞骑士 → Hollow Knight）
    assert [h.appid for h in resolver.search("星露谷")] == [413150]
    assert [h.appid for h in resolver.search("空洞骑士")] == [367520]
    assert [h.appid for h in resolver.search("星露谷物语")] == [413150]
    # 英文 + AppID + 通配符转义
    assert [h.appid for h in resolver.search("stardew")] == [413150]
    assert [h.appid for h in resolver.search("1091500")] == [1091500]
    assert resolver.search("%") == [] and resolver.search("_") == []
    assert resolver.resolve(1091500).game_name == "赛博朋克 2077"
    assert expand_aliases("星露谷") == ["Stardew Valley"]
    assert expand_aliases("随便一个不存在的词") == []


def test_store_get_localized_names_batches_and_skips_failed_chunk():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 2:
            return httpx.Response(400, text="bad request")
        return httpx.Response(
            200,
            json={"response": {"store_items": [{"appid": 1091500, "name": "赛博朋克 2077"}, {"appid": 70, "name": "Half-Life"}]}},
        )

    api = StoreApi(make_client(handler))
    names = api.get_localized_names([1091500, 70, 413150], batch_size=2)
    assert names == {1091500: "赛博朋克 2077", 70: "Half-Life"}  # 第二批失败被跳过，不影响第一批
    assert calls["n"] == 2


def test_store_get_localized_names_accepts_120_per_batch():
    sizes: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = httpx.QueryParams(request.url.query).get("input_json")
        import json as _json

        sizes.append(len(_json.loads(payload)["ids"]))
        return httpx.Response(200, json={"response": {"store_items": []}})

    api = StoreApi(make_client(handler))
    api.get_localized_names(list(range(1, 121)))
    assert sizes == [120]
