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
from typing import Iterator, Optional, Union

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


class _LockedCursor:
    """线程安全游标：在持锁期间一次性取完结果，之后按需从内存缓冲返回。

    sqlite3 游标在连接被其他线程 commit/rollback 后会失效
    （``Cursor needed to be reset because of commit/rollback``），
    因此不能在释放锁后再去 fetch——必须在同一个锁区间内把结果物化。
    """

    def __init__(self, rows: list, *, lastrowid: Optional[int] = None, rowcount: int = -1) -> None:
        self._rows = list(rows)
        self._index = 0
        self._lastrowid = lastrowid
        self._rowcount = rowcount

    def fetchone(self) -> object:
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self) -> list:
        out = self._rows[self._index :]
        self._index = len(self._rows)
        return out

    def fetchmany(self, size: Optional[int] = None) -> list:
        count = 1 if size is None else max(0, int(size))
        chunk = self._rows[self._index : self._index + count]
        self._index += len(chunk)
        return chunk

    def __iter__(self) -> Iterator[object]:
        return iter(self.fetchall())

    @property
    def lastrowid(self) -> Optional[int]:
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def close(self) -> None:
        self._rows = []
        self._index = 0


class _LockedConnection:
    """共享 SQLite 连接的线程安全代理（RLock 可重入，事务内可再次调用）。

    ``sqlite3`` 连接并不支持多线程并发使用：预检/执行线程池共享同一连接时，
    会出现 ``InterfaceError: bad parameter or other API misuse``，或 SELECT 偶发返回空结果
    （表现为“账号不存在”“未配置 Cookie”等误报）。DAO 统一通过 ``db.conn.execute(...)``
    访问数据库，这里用代理 + RLock 把每次调用序列化，从根本上消除竞态。
    """

    def __init__(self, conn: sqlite3.Connection, lock: "threading.RLock") -> None:
        self._conn = conn
        self._lock = lock

    @staticmethod
    def _materialize(cursor: sqlite3.Cursor) -> _LockedCursor:
        """在持锁期间把游标结果全部取出（游标不可跨 commit/rollback 存活）。"""
        try:
            rows = cursor.fetchall()
        except sqlite3.Error:
            rows = []
        try:
            lastrowid = cursor.lastrowid
            rowcount = cursor.rowcount
        except sqlite3.Error:
            lastrowid, rowcount = None, -1
        return _LockedCursor(rows, lastrowid=lastrowid, rowcount=rowcount)

    def execute(self, sql: str, parameters: object = ()) -> _LockedCursor:
        with self._lock:
            return self._materialize(self._conn.execute(sql, parameters))

    def executemany(self, sql: str, seq_of_parameters: object) -> _LockedCursor:
        with self._lock:
            return self._materialize(self._conn.executemany(sql, seq_of_parameters))

    def executescript(self, sql_script: str) -> _LockedCursor:
        with self._lock:
            return self._materialize(self._conn.executescript(sql_script))

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def rollback(self) -> None:
        with self._lock:
            self._conn.rollback()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def row_factory(self) -> object:
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, value: object) -> None:
        with self._lock:
            self._conn.row_factory = value

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    @property
    def total_changes(self) -> int:
        return self._conn.total_changes

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


class Database:
    """SQLite 数据库门面：负责连接、建表与事务。"""

    def __init__(self, path: Union[str, Path]) -> None:
        """打开（必要时创建）数据库并确保 schema 就绪。

        Args:
            path: 数据库文件路径；``":memory:"`` 可用于测试。
        """
        self.path = str(path)
        # 扫码授权/任务线程池会并发读写同一连接：连接本身允许跨线程访问，
        # 并发安全由 _LockedConnection 的 RLock 串行化保证（不再是“单线程顺序调用”假设）。
        self._lock = threading.RLock()
        self._raw_conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self._raw_conn.row_factory = sqlite3.Row
        self.conn = _LockedConnection(self._raw_conn, self._lock)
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
    def transaction(self) -> Iterator[_LockedConnection]:
        """事务上下文：整个事务持有数据库锁，正常退出提交，异常回滚并继续抛出。"""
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
