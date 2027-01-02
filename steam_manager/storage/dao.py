"""DAO 集合：对每张表封装参数化 SQL，不暴露 sqlite3.Row 给上层。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from steam_manager.storage.db import Database, now_iso
from steam_manager.storage.models import (
    Account,
    AuditEntry,
    EncryptedSecrets,
    ExchangeRate,
    OwnedGame,
    PriceQuote,
    WishlistItem,
)


def _row_to_account(row: sqlite3.Row) -> Account:
    """把 accounts 行转换为 Account 数据类。"""
    return Account(
        id=row["id"],
        label=row["label"],
        steam_id64=row["steam_id64"],
        account_name=row["account_name"],
        persona_name=row["persona_name"],
        wallet_country=row["wallet_country"],
        wallet_currency=row["wallet_currency"],
        guard_enabled=bool(row["guard_enabled"]),
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class AccountDAO:
    """accounts / account_secrets 表访问。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def add(
        self,
        *,
        label: str,
        steam_id64: str,
        account_name: str = "",
        persona_name: Optional[str] = None,
        wallet_country: Optional[str] = None,
        wallet_currency: Optional[str] = None,
        guard_enabled: bool = False,
        enabled: bool = True,
    ) -> Account:
        """新增账号。

        Args:
            label: 用户自定义唯一别名（CLI 中用于引用账号）
            steam_id64: 17 位 SteamID64
            account_name: Steam 登录名（写入 AutoLoginUser 的值）
            wallet_country: 钱包地区（ISO alpha-2，存小写）
            wallet_currency: 钱包货币（ISO 4217 大写）
            guard_enabled: 该账号是否启用了 Steam Guard 邮箱/令牌验证
            enabled: 是否参与扫描与调度

        Returns:
            新建的 Account。

        Raises:
            sqlite3.IntegrityError: label 或 steam_id64 已存在。
        """
        ts = now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO accounts (label, steam_id64, account_name, persona_name,
                                      wallet_country, wallet_currency, guard_enabled, enabled,
                                      created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    label,
                    steam_id64,
                    account_name,
                    persona_name,
                    wallet_country.lower() if wallet_country else None,
                    wallet_currency.upper() if wallet_currency else None,
                    int(guard_enabled),
                    int(enabled),
                    ts,
                    ts,
                ),
            )
            account_id = int(cur.lastrowid)
        account = self.get_by_id(account_id)
        assert account is not None
        return account

    def update(self, account_id: int, **fields: Any) -> None:
        """更新账号的普通字段（不接受凭据字段）。

        Args:
            account_id: 账号主键
            **fields: 允许 label/steam_id64/account_name/persona_name/wallet_country/
                wallet_currency/guard_enabled/enabled
        """
        allowed = {
            "label",
            "steam_id64",
            "account_name",
            "persona_name",
            "wallet_country",
            "wallet_currency",
            "guard_enabled",
            "enabled",
        }
        updates: List[str] = []
        values: List[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"不允许更新字段: {key}")
            if key == "wallet_country" and value:
                value = str(value).lower()
            if key == "wallet_currency" and value:
                value = str(value).upper()
            if key in {"guard_enabled", "enabled"}:
                value = int(bool(value))
            updates.append(f"{key} = ?")
            values.append(value)
        if not updates:
            return
        updates.append("updated_at = ?")
        values.append(now_iso())
        values.append(account_id)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE accounts SET {', '.join(updates)} WHERE id = ?", values)

    def remove(self, account_id: int) -> bool:
        """删除账号（级联删除凭据/愿望单/报价/游戏库，审计日志保留并置空外键）。"""
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            return cur.rowcount > 0

    def get_by_id(self, account_id: int) -> Optional[Account]:
        """按主键查询。"""
        row = self.db.conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_account(row) if row else None

    def get_by_label(self, label: str) -> Optional[Account]:
        """按别名查询。"""
        row = self.db.conn.execute("SELECT * FROM accounts WHERE label = ?", (label,)).fetchone()
        return _row_to_account(row) if row else None

    def get_by_steam_id(self, steam_id64: str) -> Optional[Account]:
        """按 SteamID64 查询。"""
        row = self.db.conn.execute(
            "SELECT * FROM accounts WHERE steam_id64 = ?", (steam_id64,)
        ).fetchone()
        return _row_to_account(row) if row else None

    def list_all(self, *, enabled_only: bool = False) -> List[Account]:
        """列出全部账号（按创建顺序）。"""
        sql = "SELECT * FROM accounts"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id"
        return [_row_to_account(r) for r in self.db.conn.execute(sql).fetchall()]

    # ------------------------------------------------------------ 密文凭据
    def upsert_encrypted_secrets(self, secrets: EncryptedSecrets) -> None:
        """整行覆盖写入账号密文凭据。"""
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO account_secrets (account_id, password_enc, shared_secret_enc,
                    identity_secret_enc, cookies_enc, web_api_key_enc, access_token_enc, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    password_enc = excluded.password_enc,
                    shared_secret_enc = excluded.shared_secret_enc,
                    identity_secret_enc = excluded.identity_secret_enc,
                    cookies_enc = excluded.cookies_enc,
                    web_api_key_enc = excluded.web_api_key_enc,
                    access_token_enc = excluded.access_token_enc,
                    updated_at = excluded.updated_at
                """,
                (
                    secrets.account_id,
                    secrets.password_enc,
                    secrets.shared_secret_enc,
                    secrets.identity_secret_enc,
                    secrets.cookies_enc,
                    secrets.web_api_key_enc,
                    secrets.access_token_enc,
                    now_iso(),
                ),
            )

    def get_encrypted_secrets(self, account_id: int) -> Optional[EncryptedSecrets]:
        """读取账号密文凭据行。"""
        row = self.db.conn.execute(
            "SELECT * FROM account_secrets WHERE account_id = ?", (account_id,)
        ).fetchone()
        if not row:
            return None
        return EncryptedSecrets(
            account_id=row["account_id"],
            password_enc=row["password_enc"],
            shared_secret_enc=row["shared_secret_enc"],
            identity_secret_enc=row["identity_secret_enc"],
            cookies_enc=row["cookies_enc"],
            web_api_key_enc=row["web_api_key_enc"],
            access_token_enc=row["access_token_enc"],
            updated_at=row["updated_at"],
        )


class ExchangeRateDAO:
    """exchange_rates 表访问：按日期去重存储，1 quote = rate CNY。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert_many(self, base: str, rate_date: str, rates: Dict[str, float], source: str) -> int:
        """写入某日汇率（同 base/quote/date 覆盖更新）。

        Args:
            base: 基准货币（恒为 CNY）
            rate_date: 日期 ``YYYY-MM-DD``
            rates: ``{quote_currency: rate}``，表示 1 单位 quote 折合多少 base
            source: 数据来源标识（steam_store / exchangerate_api / cache）

        Returns:
            写入的条数。
        """
        ts = now_iso()
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO exchange_rates (base, quote, rate, source, rate_date, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(base, quote, rate_date) DO UPDATE SET
                    rate = excluded.rate, source = excluded.source, fetched_at = excluded.fetched_at
                """,
                [(base, q.upper(), float(r), source, rate_date, ts) for q, r in rates.items()],
            )
        return len(rates)

    def rates_for_date(self, base: str, rate_date: str) -> List[ExchangeRate]:
        """读取指定日期已缓存的全部汇率。"""
        rows = self.db.conn.execute(
            "SELECT * FROM exchange_rates WHERE base = ? AND rate_date = ? ORDER BY quote",
            (base, rate_date),
        ).fetchall()
        return [ExchangeRate(**dict(r)) for r in rows]

    def latest_rate_date(self, base: str) -> Optional[str]:
        """返回不晚于今天的最近一个已缓存汇率日期。"""
        row = self.db.conn.execute(
            "SELECT MAX(rate_date) AS d FROM exchange_rates WHERE base = ?", (base,)
        ).fetchone()
        return row["d"] if row and row["d"] else None

    def latest_rates(self, base: str) -> List[ExchangeRate]:
        """返回最近一个缓存日的全部汇率（用于接口失败时降级）。"""
        latest = self.latest_rate_date(base)
        if not latest:
            return []
        return self.rates_for_date(base, latest)

    def latest_for_quote(self, base: str, quote: str) -> Optional[ExchangeRate]:
        """返回某货币不晚于今天的最近一条历史汇率（单币种降级用）。"""
        row = self.db.conn.execute(
            "SELECT * FROM exchange_rates WHERE base = ? AND quote = ? AND rate_date <= ? "
            "ORDER BY rate_date DESC LIMIT 1",
            (base, quote.upper(), now_iso()[:10]),
        ).fetchone()
        return ExchangeRate(**dict(row)) if row else None


class WishlistDAO:
    """wishlist_items（成员关系）与 price_quotes（地区报价）表访问。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------ 成员关系
    def replace_wishlist(self, account_id: int, items: Sequence[WishlistItem]) -> None:
        """用一次完整扫描的结果整体替换某账号的愿望单成员。

        说明：整体替换保证“已从 Steam 愿望单移除”的游戏不会残留在本地成员表中；
        调用方必须确保扫描是完整成功的（不能把分页失败的部分结果写进来）。
        """
        ts = now_iso()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM wishlist_items WHERE account_id = ?", (account_id,))
            conn.executemany(
                """
                INSERT INTO wishlist_items (account_id, appid, name, priority, added_at, scanned_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (account_id, it.appid, it.name, it.priority, it.added_at, it.scanned_at or ts)
                    for it in items
                ],
            )

    def add_membership(self, account_id: int, appid: int, name: Optional[str] = None) -> None:
        """本地记录“已加入愿望单”（执行 add 成功后调用，避免下次报告误判）。"""
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO wishlist_items (account_id, appid, name, priority, added_at, scanned_at)
                VALUES (?, ?, ?, 0, NULL, ?)
                ON CONFLICT(account_id, appid) DO UPDATE SET scanned_at = excluded.scanned_at
                """,
                (account_id, appid, name, now_iso()),
            )
            if name:
                conn.execute(
                    "UPDATE wishlist_items SET name = COALESCE(name, ?) WHERE account_id = ? AND appid = ?",
                    (name, account_id, appid),
                )

    def remove_membership(self, account_id: int, appid: int) -> None:
        """本地记录“已从愿望单移除”（执行 remove 成功后调用）。"""
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM wishlist_items WHERE account_id = ? AND appid = ?", (account_id, appid)
            )

    def list_wishlist(self, account_id: Optional[int] = None) -> List[WishlistItem]:
        """列出愿望单成员（可按账号过滤）。"""
        if account_id is None:
            rows = self.db.conn.execute(
                "SELECT * FROM wishlist_items ORDER BY account_id, appid"
            ).fetchall()
        else:
            rows = self.db.conn.execute(
                "SELECT * FROM wishlist_items WHERE account_id = ? ORDER BY appid", (account_id,)
            ).fetchall()
        return [
            WishlistItem(
                account_id=r["account_id"],
                appid=r["appid"],
                name=r["name"],
                priority=r["priority"],
                added_at=r["added_at"],
                scanned_at=r["scanned_at"],
            )
            for r in rows
        ]

    def wishlist_accounts_by_appid(self) -> Dict[int, List[int]]:
        """返回 ``{appid: [account_id, ...]}`` 映射，供比价器判断当前成员。"""
        result: Dict[int, List[int]] = {}
        for row in self.db.conn.execute("SELECT appid, account_id FROM wishlist_items"):
            result.setdefault(int(row["appid"]), []).append(int(row["account_id"]))
        return result

    # ------------------------------------------------------------ 报价
    def upsert_quotes(self, quotes: Sequence[PriceQuote]) -> None:
        """批量写入/更新账号-游戏报价（唯一键 account_id + appid）。"""
        ts = now_iso()
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO price_quotes (account_id, appid, price_minor, currency, price_cny,
                                          is_available, country, source, quoted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, appid) DO UPDATE SET
                    price_minor = excluded.price_minor,
                    currency = excluded.currency,
                    price_cny = excluded.price_cny,
                    is_available = excluded.is_available,
                    country = excluded.country,
                    source = excluded.source,
                    quoted_at = excluded.quoted_at
                """,
                [
                    (
                        q.account_id,
                        q.appid,
                        q.price_minor,
                        q.currency,
                        q.price_cny,
                        int(q.is_available),
                        q.country,
                        q.source,
                        q.quoted_at or ts,
                    )
                    for q in quotes
                ],
            )

    def update_price_cny(self, updates: Sequence[tuple]) -> int:
        """只更新已有报价的 CNY 折算金额（价格未变、汇率变化后的重算）。

        Args:
            updates: ``[(account_id, appid, price_cny), ...]``

        Returns:
            实际更新的行数。
        """
        if not updates:
            return 0
        with self.db.transaction() as conn:
            cur = conn.executemany(
                "UPDATE price_quotes SET price_cny = ? WHERE account_id = ? AND appid = ?",
                [(cny, account_id, appid) for account_id, appid, cny in updates],
            )
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(updates)

    def list_quotes(
        self, account_id: Optional[int] = None, appid: Optional[int] = None
    ) -> List[PriceQuote]:
        """列出报价，可按账号 / AppID 过滤。"""
        clauses: List[str] = []
        params: List[Any] = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if appid is not None:
            clauses.append("appid = ?")
            params.append(appid)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.conn.execute(
            f"SELECT * FROM price_quotes {where} ORDER BY appid, account_id", params
        ).fetchall()
        return [
            PriceQuote(
                account_id=r["account_id"],
                appid=r["appid"],
                price_minor=r["price_minor"],
                currency=r["currency"],
                price_cny=r["price_cny"],
                is_available=bool(r["is_available"]),
                country=r["country"],
                source=r["source"],
                quoted_at=r["quoted_at"],
            )
            for r in rows
        ]

    def quotes_by_appid(self) -> Dict[int, List[PriceQuote]]:
        """返回 ``{appid: [PriceQuote, ...]}``，一次性载入供比价/报告使用。"""
        grouped: Dict[int, List[PriceQuote]] = {}
        for quote in self.list_quotes():
            grouped.setdefault(quote.appid, []).append(quote)
        return grouped


class LibraryDAO:
    """owned_games 表访问（直接拥有 + 家庭库可见）。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def replace_direct_games(self, account_id: int, games: Sequence[Tuple[int, str]]) -> int:
        """整体替换某账号“直接拥有”的游戏（Web API 全量结果）。

        Args:
            account_id: 账号主键
            games: ``[(appid, name), ...]``

        Returns:
            写入条数。
        """
        ts = now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM owned_games WHERE account_id = ? AND is_family_shared = 0", (account_id,)
            )
            conn.executemany(
                """
                INSERT INTO owned_games (account_id, appid, name, is_family_shared,
                                         source_account_id, source, scanned_at)
                VALUES (?, ?, ?, 0, NULL, 'web_api', ?)
                ON CONFLICT(account_id, appid, is_family_shared) DO UPDATE SET
                    name = excluded.name, scanned_at = excluded.scanned_at
                """,
                [(account_id, appid, name, ts) for appid, name in games],
            )
        return len(games)

    def replace_family_games(self, account_id: int, games: Sequence[OwnedGame], source: str) -> int:
        """替换某账号某一来源（family_inferred / local_cache / manual）的家庭库记录。

        注意：先删除该来源的旧记录再插入，这样来源消失（退出家庭组、缓存过期）时
        不会留下幽灵条目；不同来源（推算 vs 本地缓存）的记录可以并存并互相补充。
        """
        ts = now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM owned_games WHERE account_id = ? AND is_family_shared = 1 AND source = ?",
                (account_id, source),
            )
            # 同一 (账号, AppID) 的家庭库记录在多个来源间去重：优先级 family_api（Steam 家庭组
            # 接口，权威）> local_cache > family_inferred（推算）；低优先级来源只补充名称/拥有者。
            conn.executemany(
                """
                INSERT INTO owned_games (account_id, appid, name, is_family_shared,
                                         source_account_id, source, scanned_at)
                VALUES (?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(account_id, appid, is_family_shared) DO UPDATE SET
                    name = COALESCE(excluded.name, owned_games.name),
                    source_account_id = COALESCE(excluded.source_account_id, owned_games.source_account_id),
                    source = CASE
                        WHEN owned_games.source = 'family_api' OR excluded.source = 'family_api' THEN 'family_api'
                        WHEN owned_games.source = 'local_cache' OR excluded.source = 'local_cache' THEN 'local_cache'
                        ELSE excluded.source
                    END,
                    scanned_at = excluded.scanned_at
                """,
                [
                    (account_id, g.appid, g.name, g.source_account_id, source, ts)
                    for g in games
                ],
            )
        return len(games)

    def list_games(
        self, account_id: Optional[int] = None, *, family_only: Optional[bool] = None
    ) -> List[OwnedGame]:
        """列出游戏库记录。"""
        clauses: List[str] = []
        params: List[Any] = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if family_only is not None:
            clauses.append("is_family_shared = ?")
            params.append(int(family_only))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.conn.execute(
            f"SELECT * FROM owned_games {where} ORDER BY account_id, is_family_shared, name", params
        ).fetchall()
        return [
            OwnedGame(
                account_id=r["account_id"],
                appid=r["appid"],
                name=r["name"],
                is_family_shared=bool(r["is_family_shared"]),
                source_account_id=r["source_account_id"],
                source=r["source"],
                scanned_at=r["scanned_at"],
            )
            for r in rows
        ]

    def find_games(self, keyword: str) -> List[OwnedGame]:
        """按名称模糊匹配或 AppID 精确匹配（同时匹配英文原名与商店中文本地化名）。

        名称匹配为 ASCII 大小写不敏感的 LIKE；中文名称来自 ``app_names`` 缓存表。
        用户输入中的 ``%`` / ``_`` / ``\\`` 会被转义为字面量，避免 ``search "%"``
        意外匹配全部游戏。
        """
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        rows = self.db.conn.execute(
            """
            SELECT g.* FROM owned_games g
            LEFT JOIN app_names n ON n.appid = g.appid
            WHERE g.name LIKE ? ESCAPE '\\'
               OR n.name_zh LIKE ? ESCAPE '\\'
               OR CAST(g.appid AS TEXT) = ?
            ORDER BY g.is_family_shared, g.name, g.account_id
            """,
            (like, like, keyword.strip()),
        ).fetchall()
        return [
            OwnedGame(
                account_id=r["account_id"],
                appid=r["appid"],
                name=r["name"],
                is_family_shared=bool(r["is_family_shared"]),
                source_account_id=r["source_account_id"],
                source=r["source"],
                scanned_at=r["scanned_at"],
            )
            for r in rows
        ]

    def count_by_account(self, account_id: int) -> Tuple[int, int]:
        """返回 ``(直接拥有数, 家庭库可见数)``。"""
        row = self.db.conn.execute(
            """
            SELECT
              SUM(CASE WHEN is_family_shared = 0 THEN 1 ELSE 0 END) AS direct,
              SUM(CASE WHEN is_family_shared = 1 THEN 1 ELSE 0 END) AS family
            FROM owned_games WHERE account_id = ?
            """,
            (account_id,),
        ).fetchone()
        return int(row["direct"] or 0), int(row["family"] or 0)


class AppNameDAO:
    """app_names 表访问：AppID → 商店中文本地化名称缓存。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def all_names(self) -> Dict[int, str]:
        """返回全部缓存的 ``{appid: 中文名}``。"""
        rows = self.db.conn.execute("SELECT appid, name_zh FROM app_names").fetchall()
        return {int(r["appid"]): str(r["name_zh"]) for r in rows}

    def upsert_many(self, names: Dict[int, str]) -> int:
        """批量写入/更新中文名，返回写入条数。"""
        if not names:
            return 0
        ts = now_iso()
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO app_names (appid, name_zh, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(appid) DO UPDATE SET
                    name_zh = excluded.name_zh, updated_at = excluded.updated_at
                """,
                [(int(appid), str(name), ts) for appid, name in names.items()],
            )
        return len(names)


class AppMetaDAO:
    """app_meta 表访问：应用类型与 DLC 归属缓存。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get(self, appid: int) -> Optional[Dict[str, Any]]:
        """读取单个 AppID 的元数据；不存在返回 None。"""
        row = self.db.conn.execute(
            "SELECT appid, app_type, fullgame_appid, dlc_appids, updated_at FROM app_meta WHERE appid = ?",
            (int(appid),),
        ).fetchone()
        if row is None:
            return None
        try:
            dlc = json.loads(row["dlc_appids"] or "[]")
        except (TypeError, ValueError):
            dlc = []
        return {
            "appid": int(row["appid"]),
            "app_type": str(row["app_type"] or ""),
            "fullgame_appid": int(row["fullgame_appid"]) if row["fullgame_appid"] is not None else None,
            "dlc_appids": [int(x) for x in dlc if str(x).isdigit()],
            "updated_at": str(row["updated_at"] or ""),
        }

    def upsert(
        self,
        appid: int,
        *,
        app_type: str = "",
        fullgame_appid: Optional[int] = None,
        dlc_appids: Optional[Iterable[int]] = None,
    ) -> None:
        """写入或更新一条应用元数据。"""
        ts = now_iso()
        dlc_list = sorted({int(x) for x in (dlc_appids or [])})
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_meta (appid, app_type, fullgame_appid, dlc_appids, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(appid) DO UPDATE SET
                    app_type = excluded.app_type,
                    fullgame_appid = COALESCE(excluded.fullgame_appid, app_meta.fullgame_appid),
                    dlc_appids = excluded.dlc_appids,
                    updated_at = excluded.updated_at
                """,
                (int(appid), str(app_type or ""), fullgame_appid, json.dumps(dlc_list), ts),
            )

    def children_of(self, parent_appids: Iterable[int]) -> set:
        """返回父游戏在给定集合内的所有子内容 AppID（DLC / 原声带等）。"""
        parents = {int(x) for x in parent_appids}
        if not parents:
            return set()
        rows = self.db.conn.execute(
            "SELECT appid, fullgame_appid FROM app_meta WHERE fullgame_appid IS NOT NULL"
        ).fetchall()
        result = set()
        for row in rows:
            if int(row["fullgame_appid"]) in parents:
                result.add(int(row["appid"]))
        return result

    def dlc_fullgame_map(self) -> Dict[int, int]:
        """返回 ``{dlc_appid: 基础游戏 appid}``（来自缓存的 DLC 归属）。"""
        result: Dict[int, int] = {}
        rows = self.db.conn.execute(
            "SELECT appid, fullgame_appid FROM app_meta WHERE fullgame_appid IS NOT NULL"
        ).fetchall()
        for row in rows:
            result[int(row["appid"])] = int(row["fullgame_appid"])
        return result

    def stale_appids(self, appids: Iterable[int], *, max_age_days: int = 7) -> List[int]:
        """返回需要联网刷新的 AppID（无记录或缓存已过期）。"""
        cutoff = (datetime.now() - timedelta(days=max_age_days)).isoformat(sep=" ")
        stale: List[int] = []
        for appid in appids:
            row = self.db.conn.execute(
                "SELECT updated_at FROM app_meta WHERE appid = ?", (int(appid),)
            ).fetchone()
            if row is None or str(row["updated_at"] or "") < cutoff:
                stale.append(int(appid))
        return stale


class AuditDAO:
    """audit_log 表访问。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def log(
        self,
        *,
        account_id: Optional[int],
        account_label: str,
        appid: int,
        action: str,
        result: str,
        detail: str = "",
    ) -> None:
        """追加一条审计记录（只增不改）。"""
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (account_id, account_label, appid, action, result, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, account_label, appid, action, result, detail, now_iso()),
            )

    def recent(self, limit: int = 30) -> List[AuditEntry]:
        """最近的审计记录（倒序）。"""
        rows = self.db.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [AuditEntry(**dict(r)) for r in rows]

    def for_appid(self, appid: int, limit: int = 20) -> List[AuditEntry]:
        """某游戏最近的审计记录（倒序）。"""
        rows = self.db.conn.execute(
            "SELECT * FROM audit_log WHERE appid = ? ORDER BY id DESC LIMIT ?", (appid, limit)
        ).fetchall()
        return [AuditEntry(**dict(r)) for r in rows]


class LaunchDAO:
    """launch_history 表访问：记录每次启动，用于“最近使用的账号”默认值。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def record(self, appid: int, game_name: str, account_id: int, account_label: str) -> None:
        """记录一次启动。"""
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO launch_history (appid, game_name, account_id, account_label, launched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (appid, game_name, account_id, account_label, now_iso()),
            )

    def last_account_for_appid(self, appid: int) -> Optional[int]:
        """该游戏最近一次由哪个账号启动。"""
        row = self.db.conn.execute(
            "SELECT account_id FROM launch_history WHERE appid = ? AND account_id IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (appid,),
        ).fetchone()
        return int(row["account_id"]) if row else None

    def last_account_overall(self) -> Optional[int]:
        """全局最近一次启动使用的账号。"""
        row = self.db.conn.execute(
            "SELECT account_id FROM launch_history WHERE account_id IS NOT NULL "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return int(row["account_id"]) if row else None

    def recent(self, limit: int = 20) -> List[sqlite3.Row]:
        """最近启动历史。"""
        return self.db.conn.execute(
            "SELECT * FROM launch_history ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()


class SteamPyDAO:
    """steampy_prices 表：第三方 SteamPY 价格缓存（按 AppID 一条）。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _row(row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        data["found"] = bool(data.get("found"))
        return data

    def get(self, appid: int) -> Optional[Dict[str, Any]]:
        """读取单个 AppID 的 SteamPY 价格缓存。"""
        row = self.db.conn.execute(
            "SELECT * FROM steampy_prices WHERE appid = ?", (int(appid),)
        ).fetchone()
        return self._row(row) if row is not None else None

    def all(self) -> Dict[int, Dict[str, Any]]:
        """返回全部缓存：``{appid: row}``。"""
        rows = self.db.conn.execute("SELECT * FROM steampy_prices").fetchall()
        return {int(r["appid"]): self._row(r) for r in rows}

    def upsert(
        self,
        appid: int,
        *,
        sub_id: Optional[str] = None,
        price_kind: str = "subid",
        key_price: Optional[float] = None,
        market_price: Optional[float] = None,
        dai_price: Optional[float] = None,
        game_id: Optional[str] = None,
        found: bool = False,
        message: str = "",
        options_json: Optional[str] = None,
        quotes_json: Optional[str] = None,
        sub_checked_at: Optional[str] = None,
        fetched_at: Optional[str] = None,
    ) -> None:
        """写入/更新一个 AppID 的 SteamPY 价格缓存。"""
        ts = fetched_at or now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO steampy_prices
                    (appid, sub_id, price_kind, key_price, market_price, dai_price, game_id,
                     found, message, options_json, quotes_json, sub_checked_at, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(appid) DO UPDATE SET
                    sub_id = excluded.sub_id,
                    price_kind = excluded.price_kind,
                    key_price = excluded.key_price,
                    market_price = excluded.market_price,
                    dai_price = excluded.dai_price,
                    game_id = excluded.game_id,
                    found = excluded.found,
                    message = excluded.message,
                    options_json = excluded.options_json,
                    quotes_json = excluded.quotes_json,
                    sub_checked_at = excluded.sub_checked_at,
                    fetched_at = excluded.fetched_at
                """,
                (
                    int(appid),
                    str(sub_id) if sub_id else None,
                    price_kind or "subid",
                    key_price,
                    market_price,
                    dai_price,
                    str(game_id) if game_id else None,
                    1 if found else 0,
                    message or "",
                    options_json if options_json is not None else "",
                    quotes_json if quotes_json is not None else "",
                    sub_checked_at,
                    ts,
                ),
            )


class SettingsDAO:
    """settings 表（键值 JSON）：保存家庭组等可在 CLI 中维护的运行时设置。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """读取原始字符串值。"""
        row = self.db.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        """写入字符串值。"""
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now_iso()),
            )

    def delete(self, key: str) -> None:
        """删除键。"""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def get_json(self, key: str, default: Any = None) -> Any:
        """读取 JSON 值，解析失败返回 default。"""
        raw = self.get(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def set_json(self, key: str, value: Any) -> None:
        """写入 JSON 值（ensure_ascii=False 便于人工查看）。"""
        self.set(key, json.dumps(value, ensure_ascii=False))

    def all(self) -> Dict[str, str]:
        """列出全部键值。"""
        return {r["key"]: r["value"] for r in self.db.conn.execute("SELECT key, value FROM settings")}


class Repositories:
    """把全部 DAO 聚合成一个对象，便于依赖注入（CLI 上下文只传一个 repos）。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.accounts = AccountDAO(db)
        self.rates = ExchangeRateDAO(db)
        self.wishlist = WishlistDAO(db)
        self.library = LibraryDAO(db)
        self.app_names = AppNameDAO(db)
        self.app_meta = AppMetaDAO(db)
        self.steampy = SteamPyDAO(db)
        self.audit = AuditDAO(db)
        self.launches = LaunchDAO(db)
        self.settings = SettingsDAO(db)

    def iter_account_labels(self) -> Iterable[str]:
        """返回全部账号 label（生成器）。"""
        for account in self.accounts.list_all():
            yield account.label
