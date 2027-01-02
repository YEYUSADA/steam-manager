"""SQLite 数据库初始化与连接管理。

设计说明：
- 单文件 SQLite（WAL 模式），CLI 单进程串行访问，无需连接池；
- 所有时间统一存本地时间 ISO 字符串（秒精度），方便直接展示与按日比较；
- ``wishlist_items`` 只保存“当前仍在愿望单中”的成员关系，``price_quotes``
  保存每个账号对各 AppID 的地区报价（含未加入愿望单的探测报价），两者分离
  才能同时支持「全账号补探测」与「按愿望单现状决定 add / remove」。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Union

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL UNIQUE,
    steam_id64 TEXT NOT NULL UNIQUE,
    account_name TEXT NOT NULL DEFAULT '',
    persona_name TEXT,
    wallet_country TEXT,
    wallet_currency TEXT,
    guard_enabled INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_secrets (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    password_enc TEXT,
    shared_secret_enc TEXT,
    identity_secret_enc TEXT,
    cookies_enc TEXT,
    web_api_key_enc TEXT,
    access_token_enc TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exchange_rates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    base TEXT NOT NULL,
    quote TEXT NOT NULL,
    rate REAL NOT NULL,
    source TEXT NOT NULL,
    rate_date TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE(base, quote, rate_date)
);

CREATE TABLE IF NOT EXISTS wishlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    appid INTEGER NOT NULL,
    name TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    added_at TEXT,
    scanned_at TEXT NOT NULL,
    UNIQUE(account_id, appid)
);
CREATE INDEX IF NOT EXISTS idx_wishlist_appid ON wishlist_items(appid);

CREATE TABLE IF NOT EXISTS price_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    appid INTEGER NOT NULL,
    price_minor INTEGER,
    currency TEXT,
    price_cny REAL,
    is_available INTEGER NOT NULL DEFAULT 1,
    country TEXT,
    source TEXT NOT NULL DEFAULT 'appdetails',
    quoted_at TEXT NOT NULL,
    UNIQUE(account_id, appid)
);
CREATE INDEX IF NOT EXISTS idx_quotes_appid ON price_quotes(appid);

CREATE TABLE IF NOT EXISTS owned_games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    appid INTEGER NOT NULL,
    name TEXT,
    is_family_shared INTEGER NOT NULL DEFAULT 0,
    source_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    source TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    UNIQUE(account_id, appid, is_family_shared)
);
CREATE INDEX IF NOT EXISTS idx_owned_appid ON owned_games(appid);
CREATE INDEX IF NOT EXISTS idx_owned_name ON owned_games(name);

-- 商店中文本地化名称缓存（按 AppID）：GetOwnedGames 只返回英文名，中文搜索依赖此表
CREATE TABLE IF NOT EXISTS app_names (
    appid INTEGER PRIMARY KEY,
    name_zh TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 应用元数据缓存（类型/DLC 归属），用于“已拥有游戏清理愿望单时保留未拥有 DLC”
CREATE TABLE IF NOT EXISTS app_meta (
    appid INTEGER PRIMARY KEY,
    app_type TEXT NOT NULL DEFAULT '',
    fullgame_appid INTEGER,
    dlc_appids TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

-- SteamPY（steampy.com）第三方价格缓存：CDK 最低价 / 代购价 / 市场价（人民币元）
CREATE TABLE IF NOT EXISTS steampy_prices (
    appid INTEGER PRIMARY KEY,
    sub_id TEXT,
    price_kind TEXT NOT NULL DEFAULT 'subid',
    key_price REAL,
    market_price REAL,
    dai_price REAL,
    game_id TEXT,
    found INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '',
    quotes_json TEXT NOT NULL DEFAULT '',
    sub_checked_at TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    account_label TEXT NOT NULL DEFAULT '',
    appid INTEGER NOT NULL DEFAULT 0,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_appid ON audit_log(appid);

CREATE TABLE IF NOT EXISTS launch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    appid INTEGER NOT NULL,
    game_name TEXT,
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    account_label TEXT NOT NULL DEFAULT '',
    launched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_launch_appid ON launch_history(appid);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    """返回当前本地时间的 ISO 字符串（秒精度），统一用于所有表的时间字段。"""
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


class Database:
    """SQLite 数据库门面：负责连接、建表与事务。"""

    def __init__(self, path: Union[str, Path]) -> None:
        """打开（必要时创建）数据库并确保 schema 就绪。

        Args:
            path: 数据库文件路径；``":memory:"`` 可用于测试。
        """
        self.path = str(path)
        # 扫码授权等后台线程会通过回调写库；SQLite 连接需允许跨线程使用，
        # 并由命令行单进程顺序调用（事务内不加并发写）保证安全。
        self.conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.init_schema()

    def init_schema(self) -> None:
        """执行幂等建表脚本（CREATE TABLE IF NOT EXISTS）并补齐旧库缺失列。"""
        self.conn.executescript(SCHEMA_SQL)
        columns = {
            str(row[1])
            for row in self.conn.execute("PRAGMA table_info(steampy_prices)").fetchall()
        }
        if "options_json" not in columns:
            self.conn.execute(
                "ALTER TABLE steampy_prices ADD COLUMN options_json TEXT NOT NULL DEFAULT ''"
            )
        if "quotes_json" not in columns:
            self.conn.execute(
                "ALTER TABLE steampy_prices ADD COLUMN quotes_json TEXT NOT NULL DEFAULT ''"
            )
        self.conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常退出提交，异常回滚并继续抛出。"""
        try:
            with self._lock:
                yield self.conn
                self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def close(self) -> None:
        """关闭连接。"""
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
