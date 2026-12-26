"""家庭库两阶段扫描、缓存解析与游戏归属判定测试。"""

from __future__ import annotations

import json
from pathlib import Path

from steam_manager.config import Config
from steam_manager.library.family import (
    FamilyLibraryService,
    extract_shared_appids,
    extract_shared_appids_from_file,
)
from steam_manager.library.resolver import KIND_DIRECT, KIND_FAMILY, LibraryResolver
from steam_manager.storage.models import OwnedGame

SID_MAIN = "76561198000000001"
SID_ALT1 = "76561198000000002"
SID_ALT2 = "76561198000000003"


def add_account(repos, label: str, sid: str, **kwargs):
    return repos.accounts.add(label=label, steam_id64=sid, account_name=f"{label}_login", **kwargs)


def write_vdf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- 解析工具
def test_extract_shared_appids_handles_nested_formats_and_missing_keys():
    data = {
        "WebStorage": {
            "FamilySharedApps": ["440", "620"],
            "SharedLibraryApps": {"730": "1", "570": {"nested": 1}},
        },
        "other": {"FamilySharedAppIDs": "123, 456 789", "SharedApps": [10]},
    }
    keys = ["FamilySharedApps", "SharedLibraryApps", "FamilySharedAppIDs", "SharedApps"]
    assert extract_shared_appids(data, keys) == {440, 620, 730, 570, 123, 456, 789, 10}
    # 键名大小写不敏感
    assert extract_shared_appids({"familysharedapps": ["5"]}, ["FamilySharedApps"]) == {5}
    # 完全没有目标键 → None（不可识别，不应清空已有数据）
    assert extract_shared_appids({"foo": {"bar": 1}}, keys) is None
    # 目标键存在但为空 → 空集合
    assert extract_shared_appids({"FamilySharedApps": {}}, keys) == set()


def test_extract_from_json_and_malformed_file(tmp_path):
    json_path = tmp_path / "cache.json"
    json_path.write_text(json.dumps({"FamilySharedApps": ["620", "440"]}), encoding="utf-8")
    assert extract_shared_appids_from_file(json_path, ["FamilySharedApps"]) == {620, 440}

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert extract_shared_appids_from_file(broken, ["FamilySharedApps"]) is None

    bad_vdf = tmp_path / "bad.vdf"
    bad_vdf.write_text('"users" { "x" "y"', encoding="utf-8")
    assert extract_shared_appids_from_file(bad_vdf, ["FamilySharedApps"]) is None


# ---------------------------------------------------------------- 阶段 A
def seed_libraries(repos):
    main = add_account(repos, "main", SID_MAIN)
    alt1 = add_account(repos, "alt1", SID_ALT1)
    alt2 = add_account(repos, "alt2", SID_ALT2)
    repos.library.replace_direct_games(main.id, [(620, "Portal 2"), (440, "Team Fortress 2"), (730, "CS2")])
    repos.library.replace_direct_games(alt1.id, [(570, "Dota 2"), (440, "Team Fortress 2")])
    repos.library.replace_direct_games(alt2.id, [(620, "Portal 2"), (100, "Some Game")])
    return main, alt1, alt2


def family_appids(repos, account_id: int):
    rows = repos.library.list_games(account_id=account_id, family_only=True)
    return {r.appid: r for r in rows}


def test_stage_a_group_inference_excludes_blacklist_and_own_games(repos):
    main, alt1, alt2 = seed_libraries(repos)
    config = Config(
        data={
            "family": {
                "groups": {"main": ["alt1", "alt2"]},
                "excluded_appids": [440],
            }
        }
    )
    warnings = []
    summary = FamilyLibraryService(config=config, repos=repos, warn=warnings.append).scan_groups()

    # main 可见：alt1 的 570；alt2 的 100（alt2 的 620 自己已直接拥有 → 不算家庭库）
    main_family = family_appids(repos, main.id)
    assert set(main_family) == {570, 100}
    assert main_family[570].source_account_id == alt1.id
    assert main_family[570].name == "Dota 2"
    assert main_family[100].source_account_id == alt2.id

    # alt1 可见：main 的 620、730（440 在黑名单；自己的 570 不算）
    alt1_family = family_appids(repos, alt1.id)
    assert set(alt1_family) == {620, 730}
    assert alt1_family[620].source_account_id == main.id
    assert alt1_family[620].name == "Portal 2"
    assert all(r.source == "family_inferred" and r.is_family_shared for r in alt1_family.values())

    # alt2 可见：main 的 730（620 自己直接拥有；440 在黑名单）
    alt2_family = family_appids(repos, alt2.id)
    assert set(alt2_family) == {730}
    assert alt2_family[730].source_account_id == main.id

    assert summary.inferred == {"main": 2, "alt1": 2, "alt2": 1}
    assert warnings == []

    # 重新运行：主账号不再拥有 730 后，旧的推算记录必须消失（整体替换而非累积）
    repos.library.replace_direct_games(main.id, [(620, "Portal 2"), (440, "Team Fortress 2")])
    FamilyLibraryService(config=config, repos=repos).scan_groups()
    assert set(family_appids(repos, alt1.id)) == {620}
    assert set(family_appids(repos, alt2.id)) == set()


def test_stage_a_manual_shared_overrides_group_inference(repos):
    main, alt1, alt2 = seed_libraries(repos)
    config = Config(
        data={
            "family": {
                "groups": {"main": ["alt1", "alt2"]},
                "manual_shared": {"alt1": [620, 440, 730, 999999]},
                "excluded_appids": [440],
            }
        }
    )
    summary = FamilyLibraryService(config=config, repos=repos).scan_groups()
    alt1_family = family_appids(repos, alt1.id)
    # 手动列表为准：620 / 730（来自 main），999999 无拥有者 → source None，440 被排除
    assert set(alt1_family) == {620, 730, 999999}
    assert alt1_family[620].source_account_id == main.id
    assert alt1_family[999999].source_account_id is None
    assert alt1_family[999999].name is None
    assert summary.inferred["alt1"] == 3


def test_stage_a_manual_shared_can_come_from_settings_table(repos):
    main, alt1, _ = seed_libraries(repos)
    repos.settings.set_json("family.manual_shared", {"alt2": [570]})
    config = Config(data={"family": {"groups": {}}})
    FamilyLibraryService(config=config, repos=repos).scan_groups()
    alt2_family = family_appids(repos, repos.accounts.get_by_label("alt2").id)
    # 570 不属于家庭组，但 _lookup_owner 会回退到任意其他账号；拥有者为 alt1
    assert set(alt2_family) == {570}
    assert alt2_family[570].source_account_id == alt1.id


def test_stage_a_warns_about_unknown_labels(repos):
    seed_libraries(repos)
    config = Config(data={"family": {"groups": {"ghost": ["main"], "main": ["nobody"]}}})
    warnings = []
    FamilyLibraryService(config=config, repos=repos, warn=warnings.append).scan_groups()
    assert any("ghost" in w for w in warnings)
    assert any("nobody" in w for w in warnings)


# ---------------------------------------------------------------- 阶段 B
def build_fake_steam(tmp_path: Path, repos) -> tuple:
    main = add_account(repos, "main", SID_MAIN, wallet_country="cn")
    alt1 = add_account(repos, "alt1", SID_ALT1, wallet_country="us")
    repos.library.replace_direct_games(main.id, [(620, "Portal 2"), (440, "Team Fortress 2")])
    repos.library.replace_direct_games(alt1.id, [(570, "Dota 2")])
    steam_dir = tmp_path / "Steam"
    cache = steam_dir / "userdata" / str(alt1.account_id3) / "config" / "localconfig.vdf"
    write_vdf(
        cache,
        '''"UserLocalConfigStore"
{
\t"WebStorage"
\t{
\t\t"FamilySharedApps"
\t\t{
\t\t\t"620"\t\t"1"
\t\t\t"440"\t\t"1"
\t\t\t"570"\t\t"1"
\t\t}
\t}
}
''',
    )
    return steam_dir, main, alt1, cache


def test_stage_b_reads_local_cache_attributes_owner_and_skips_own_direct(repos, tmp_path):
    steam_dir, main, alt1, _cache = build_fake_steam(tmp_path, repos)
    config = Config(
        data={
            "steam": {"install_path": str(steam_dir)},
            "family": {"groups": {"main": ["alt1"], "alt1": ["main"]}},
        }
    )
    warnings = []
    summary = FamilyLibraryService(config=config, repos=repos, warn=warnings.append).scan_local_cache()

    assert summary.local == {"alt1": 2}  # 570 是自己直接拥有的，不进家庭库列表
    family = family_appids(repos, alt1.id)
    assert set(family) == {620, 440}
    assert all(r.source == "local_cache" for r in family.values())
    assert family[620].source_account_id == main.id
    assert family[620].name == "Portal 2"
    assert warnings == []

    # 组内另一成员 main 没有任何 localconfig → 不产生记录
    assert family_appids(repos, main.id) == {}


def test_stage_b_excluded_appids_applied(repos, tmp_path):
    steam_dir, _main, alt1, _ = build_fake_steam(tmp_path, repos)
    config = Config(
        data={
            "steam": {"install_path": str(steam_dir)},
            "family": {"groups": {"main": ["alt1"]}, "excluded_appids": [620]},
        }
    )
    FamilyLibraryService(config=config, repos=repos).scan_local_cache()
    assert set(family_appids(repos, alt1.id)) == {440}


def test_stage_b_unrecognized_cache_structure_warns_and_keeps_old_rows(repos, tmp_path):
    steam_dir, _main, alt1, cache = build_fake_steam(tmp_path, repos)
    config = Config(
        data={
            "steam": {"install_path": str(steam_dir)},
            "family": {"groups": {"main": ["alt1"]}},
        }
    )
    service = FamilyLibraryService(config=config, repos=repos)
    service.scan_local_cache()
    assert set(family_appids(repos, alt1.id)) == {620, 440}

    # Steam 缓存结构变化：目标键消失 → 只告警，不能清空已有 local_cache 记录
    write_vdf(cache, '"UserLocalConfigStore" { "WebStorage" { "RenamedKey" { "620" "1" } } }')
    warnings = []
    summary = FamilyLibraryService(config=config, repos=repos, warn=warnings.append).scan_local_cache()
    assert any("未在" in w and "家庭库列表键" in w for w in warnings)
    assert summary.local == {}
    assert set(family_appids(repos, alt1.id)) == {620, 440}


def test_stage_b_explicit_json_candidate_and_loginusers_fallback(repos, tmp_path):
    main = add_account(repos, "main", SID_MAIN)
    alt1 = add_account(repos, "alt1", SID_ALT1)
    repos.library.replace_direct_games(main.id, [(620, "Portal 2")])
    steam_dir = tmp_path / "Steam"
    # 显式候选文件放在 userdata 之外，归属依赖 loginusers.vdf 的 MostRecent
    outside = tmp_path / "exports" / "shared.json"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text(json.dumps({"FamilySharedApps": ["620"]}), encoding="utf-8")
    write_vdf(
        steam_dir / "config" / "loginusers.vdf",
        f'''"users"
{{
\t"{SID_MAIN}" {{ "AccountName" "main_login" "MostRecent" "0" "Timestamp" "100" }}
\t"{SID_ALT1}" {{ "AccountName" "alt1_login" "MostRecent" "1" "Timestamp" "200" }}
}}
''',
    )
    config = Config(
        data={
            "steam": {"install_path": str(steam_dir)},
            "family": {"groups": {"main": ["alt1"]}, "local_cache_candidates": [str(outside)]},
        }
    )
    warnings = []
    summary = FamilyLibraryService(config=config, repos=repos, warn=warnings.append).scan_local_cache()
    assert summary.local == {"alt1": 1}
    family = family_appids(repos, alt1.id)
    assert set(family) == {620}
    assert family[620].source_account_id == main.id
    assert family[620].source == "local_cache"
    assert warnings == []


def test_stage_b_missing_candidate_warns_and_skips(repos, tmp_path):
    add_account(repos, "main", SID_MAIN)
    steam_dir = tmp_path / "Steam"
    steam_dir.mkdir()
    config = Config(
        data={
            "steam": {"install_path": str(steam_dir)},
            "family": {"local_cache_candidates": [str(tmp_path / "nope.vdf")]},
        }
    )
    warnings = []
    summary = FamilyLibraryService(config=config, repos=repos, warn=warnings.append).scan_local_cache()
    assert summary.local == {}
    assert any("不存在" in w for w in warnings)


# ---------------------------------------------------------------- 归属判定
def test_resolver_priority_direct_over_family_and_family_fallback(repos):
    main, alt1, alt2 = seed_libraries(repos)
    # 620 直接拥有：main、alt2；家庭库：alt1 也可通过 main 共享看到
    repos.library.replace_family_games(
        alt1.id,
        [OwnedGame(account_id=alt1.id, appid=620, name="Portal 2", is_family_shared=True, source_account_id=main.id)],
        source="family_inferred",
    )
    # 999 只存在于家庭库（alt1）
    repos.library.replace_family_games(
        alt1.id,
        [OwnedGame(account_id=alt1.id, appid=999, name="Family Only", is_family_shared=True, source_account_id=alt2.id)],
        source="local_cache",
    )
    resolver = LibraryResolver(repos)

    direct_res = resolver.resolve(620)
    assert direct_res is not None and direct_res.has_direct
    assert [c.account_label for c in direct_res.candidates] == ["main", "alt2"]
    assert all(c.kind == KIND_DIRECT and not c.is_family for c in direct_res.candidates)
    # 家庭库候选仍能在 all_candidates 中看到，用于提示
    assert any(c.account_label == "alt1" and c.kind == KIND_FAMILY for c in direct_res.all_candidates)

    family_res = resolver.resolve(999)
    assert family_res is not None and not family_res.has_direct
    assert [c.account_label for c in family_res.candidates] == ["alt1"]
    assert family_res.candidates[0].kind == KIND_FAMILY
    assert family_res.candidates[0].source_account_label == "alt2"
    assert "拥有者：alt2" in family_res.candidates[0].origin_text

    assert resolver.resolve(123456) is None


def test_resolver_ignores_disabled_accounts(repos):
    main, alt1, _alt2 = seed_libraries(repos)
    repos.accounts.update(alt1.id, enabled=False)
    # 禁用 main 的 730 直接拥有记录后，alt1/alt2 仍可见 730；再把 alt2 停用，则 730 无候选
    repos.library.replace_direct_games(main.id, [])
    repos.accounts.update(main.id, enabled=False)
    resolver = LibraryResolver(repos)
    assert resolver.resolve(730) is None


def test_resolver_default_index_uses_launch_history(repos):
    main, alt1, alt2 = seed_libraries(repos)
    # alt2 也直接拥有 730 → 候选 main、alt2
    repos.library.replace_direct_games(alt2.id, [(620, "Portal 2"), (100, "Some Game"), (730, "CS2")])
    resolver = LibraryResolver(repos)
    resolution = resolver.resolve(730)
    assert [c.account_label for c in resolution.candidates] == ["main", "alt2"]
    assert resolver.default_candidate_index(resolution) == 0  # 无历史 → 第一个

    # 730 最近由 alt2 启动 → 默认 alt2
    repos.launches.record(730, "CS2", alt2.id, "alt2")
    assert resolver.default_candidate_index(resolution) == 1

    # 另一款游戏最近由 main 启动 → 730 仍优先自身历史（alt2）
    repos.launches.record(620, "Portal 2", main.id, "main")
    assert resolver.default_candidate_index(resolution) == 1
    # 没有自身历史的游戏回退到全局最近启动账号 main
    resolution_570 = resolver.resolve(570)
    # 570 由 alt1 直接拥有 → 候选只有 alt1，没有历史 → 回退全局时也不在候选 → 0
    assert resolver.default_candidate_index(resolution_570) == 0


def test_search_aggregates_accounts_and_ranks_exact_appid_first(repos):
    main, alt1, alt2 = seed_libraries(repos)
    resolver = LibraryResolver(repos)
    hits = resolver.search("Portal")
    assert len(hits) == 1
    hit = hits[0]
    assert hit.appid == 620 and hit.game_name == "Portal 2"
    assert hit.direct_accounts == ["alt2", "main"]  # 账号别名按字典序排列
    assert hit.family_count == 0

    by_id = resolver.search("620")
    assert [h.appid for h in by_id][0] == 620
    # LIKE 通配符必须按字面量处理：搜索 "%" / "_" 不应匹配全部游戏
    assert resolver.search("%") == []
    assert resolver.search("_") == []
    assert resolver.search("  ") == []
    assert resolver.search("Nonexistent Game XYZ") == []
