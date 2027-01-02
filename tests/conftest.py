"""pytest 公共夹具：确保包可导入，提供内存数据库与快速重试策略。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from steam_manager.steam_api.endpoints import AppMeta, StoreApi  # noqa: E402
from steam_manager.steam_api.ratelimit import RetryPolicy  # noqa: E402
from steam_manager.steampy.service import SteampySyncReport  # noqa: E402
from steam_manager.storage.dao import Repositories  # noqa: E402
from steam_manager.storage.db import Database  # noqa: E402

_REAL_SESSION_IS_OPERABLE = None  # 由 _offline_session_preflight fixture 填充


@pytest.fixture(autouse=True)
def _offline_app_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认离线返回 AppMeta/空元数据，避免愿望单同步测试触发真实 Steam DLC 元数据请求。"""
    monkeypatch.setattr(StoreApi, "get_app_meta", lambda self, appid: AppMeta(int(appid)))
    monkeypatch.setattr(StoreApi, "get_items_meta", lambda self, appids, **kw: {})


@pytest.fixture(autouse=True)
def _offline_steampy(monkeypatch: pytest.MonkeyPatch) -> None:
    """愿望单同步任务里的 SteamPY 价格同步默认替换为离线桩（真实逻辑在 test_steampy.py 单测）。"""
    from steam_manager.gui import data as gui_data
    from steam_manager.gui import jobs as gui_jobs

    def stub(ctx, appids, **kw):
        return SteampySyncReport(enabled=True, total=len(list(appids)))

    monkeypatch.setattr(gui_jobs, "sync_steampy_prices", stub)
    # 商店侧栏 / 单款实时查询也需要离线，避免测试触发真实 steampy.com 请求
    monkeypatch.setattr(
        gui_data,
        "query_steampy_for_app",
        lambda ctx, appid, **kw: ctx.repos.steampy.get(int(appid)),
    )


@pytest.fixture()
def gui_server(tmp_path):
    """带预置三账号数据的 GUI 服务（复用 test_gui.Fixture 的数据，供跨模块测试使用）。"""
    from steam_manager.gui.server import create_gui_server
    from tests.test_gui import Fixture

    fx = Fixture(tmp_path)
    srv = create_gui_server(fx.config_path, host="127.0.0.1", port=0).start_background()
    srv.fixture = fx  # type: ignore[attr-defined]
    yield srv
    srv.close()


@pytest.fixture()
def fast_policy() -> RetryPolicy:
    """测试用重试策略：零延迟、极小退避，避免单测变慢。"""
    return RetryPolicy(min_delay=0.0, max_delay=0.0, max_retries=2, backoff_base=0.001, max_backoff=0.01, jitter=0.0)


@pytest.fixture()
def db() -> Iterator[Database]:
    """内存 SQLite 数据库。"""
    database = Database(":memory:")
    yield database
    database.close()


@pytest.fixture()
def repos(db: Database) -> Repositories:
    """基于内存数据库的 DAO 聚合。"""
    return Repositories(db)


@pytest.fixture()
def sample_loginusers() -> str:
    """两个账号的 loginusers.vdf 样例（账号 2 为最近登录）。"""
    return '''"users"
{
\t"76561198000000001"
\t{
\t\t"AccountName"\t\t"main_login"
\t\t"PersonaName"\t\t"Main"
\t\t"RememberPassword"\t\t"1"
\t\t"MostRecent"\t\t"0"
\t\t"Timestamp"\t\t"1700000000"
\t\t"WantsOfflineMode"\t\t"0"
\t\t"SkipOfflineModeWarning"\t\t"0"
\t}
\t"76561198000000002"
\t{
\t\t"AccountName"\t\t"alt_login"
\t\t"PersonaName"\t\t"Alt"
\t\t"RememberPassword"\t\t"1"
\t\t"MostRecent"\t\t"1"
\t\t"Timestamp"\t\t"1700000100"
\t\t"WantsOfflineMode"\t\t"0"
\t\t"SkipOfflineModeWarning"\t\t"0"
\t}
}
'''


@pytest.fixture(autouse=True)
def _offline_session_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """GUI/流程测试中商店会话预检默认放行（真实 302 判定逻辑在 test_session_and_diagnostics 单测）。"""
    from steam_manager.steam_api.endpoints import StoreSessionApi

    # 把原始实现挂在类属性上，供 is_operable 单元测试还原（避免 GUI 测试触发真实 /account/ 预检）
    monkeypatch.setattr(
        StoreSessionApi, "_real_is_operable", StoreSessionApi.is_operable, raising=False
    )
    monkeypatch.setattr(StoreSessionApi, "is_operable", lambda self: (True, "商店 Cookie 可用"))


@pytest.fixture(autouse=True)
def _offline_browser_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """SteamPY 同步测试默认不读取本机浏览器令牌，避免真实网络请求。"""
    from steam_manager.steampy import browser_token

    monkeypatch.setattr(
        browser_token, "get_access_token", lambda config, **kw: (None, "测试离线（无本地浏览器令牌）")
    )


@pytest.fixture(autouse=True)
def _offline_browser_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """SteamPY 同步测试默认不读取本机浏览器令牌，避免真实网络请求。"""
    from steam_manager.steampy import browser_token

    monkeypatch.setattr(
        browser_token, "get_access_token", lambda config, **kw: (None, "测试离线（无本地浏览器令牌）")
    )
