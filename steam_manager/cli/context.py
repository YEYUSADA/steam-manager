"""CLI 运行时上下文：按需组装配置、数据库、加解密、HTTP 客户端与业务服务。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Dict, Optional

from rich.console import Console

from steam_manager.auth.secrets import SecretsRepository
from steam_manager.auth.vault import Vault
from steam_manager.cli import ui
from steam_manager.config import Config
from steam_manager.library.family import FamilyLibraryService
from steam_manager.library.resolver import LibraryResolver
from steam_manager.library.scanner import LibraryScanner
from steam_manager.steam_api.endpoints import StoreApi, StoreSessionApi
from steam_manager.steam_api.errors import SteamAuthError
from steam_manager.steam_api.exchange import ExchangeRateService
from steam_manager.steam_api.family_api import FamilyGroupsApi
from steam_manager.steam_api.http import HttpJsonClient
from steam_manager.steam_api.proxy import resolve_proxy
from steam_manager.steam_api.ratelimit import (
    RetryPolicy,
    configure_default_policy,
    policy_from_config,
)
from steam_manager.storage.dao import Repositories
from steam_manager.storage.db import Database
from steam_manager.switcher.launcher import LaunchService
from steam_manager.wishlist.executor import WishlistExecutor
from steam_manager.wishlist.scanner import WishlistScanner
from steam_manager.wishlist.service import WishlistService

logger = logging.getLogger(__name__)


def _setup_file_logging(config: Config, verbose: bool) -> None:
    """配置 ``steam_manager`` logger 的文件输出（重复调用不会叠加 handler）。"""
    logger_name = "steam_manager"
    target = logging.getLogger(logger_name)
    target.setLevel(logging.DEBUG if verbose else logging.INFO)
    log_path = (config.log_dir / "steam-manager.log").resolve()
    for handler in target.handlers:
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == log_path:
            handler.setLevel(logging.DEBUG if verbose else logging.INFO)
            return
    try:
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
    except OSError:
        return  # 日志文件不可写不应阻断 CLI
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    target.addHandler(file_handler)


class AppContext:
    """命令执行所需的全部依赖（通过 ``typer.Context.obj`` 传递给各子命令）。"""

    def __init__(
        self,
        *,
        config: Config,
        console: Console,
        db: Database,
        repos: Repositories,
        vault: Vault,
        secrets: SecretsRepository,
        retry_policy: RetryPolicy,
        public_http: HttpJsonClient,
        store_api: StoreApi,
        third_party_http: HttpJsonClient,
        rates: ExchangeRateService,
    ) -> None:
        self.config = config
        self.console = console
        self.db = db
        self.repos = repos
        self.vault = vault
        self.secrets = secrets
        self.retry_policy = retry_policy
        self.public_http = public_http
        self.store_api = store_api
        self.third_party_http = third_party_http
        self.rates = rates
        self._sessions: Dict[int, StoreSessionApi] = {}
        self._session_clients: Dict[int, HttpJsonClient] = {}
        self._proxy: Optional[str] = None

    # ------------------------------------------------------------------ 构造
    @classmethod
    def create(
        cls,
        config_path: Optional[Path] = None,
        *,
        verbose: bool = False,
        console: Optional[Console] = None,
    ) -> "AppContext":
        """根据配置文件路径组装完整上下文。

        Args:
            config_path: 显式指定的配置文件；None 使用默认路径
            verbose: 是否输出 DEBUG 级文件日志
            console: 注入控制台（测试用），默认使用 :data:`steam_manager.cli.ui.console`

        Returns:
            AppContext。
        """
        config = Config(config_path)
        config.ensure_dirs()
        _setup_file_logging(config, verbose)
        con = console or ui.console

        db = Database(config.db_path)
        repos = Repositories(db)
        vault = Vault(config.vault_path)
        secrets = SecretsRepository(repos.accounts, vault)

        policy = policy_from_config(config)
        configure_default_policy(policy)
        timeout = float(config.get("http.timeout_seconds", 20.0))
        proxy = resolve_proxy(config)

        public_http = HttpJsonClient(retry_policy=policy, timeout=timeout, proxy=proxy)
        store_api = StoreApi(
            public_http,
            language=str(config.get("steam_api.language", "schinese")),
            max_wishlist_pages=int(config.get("wishlist.max_wishlist_pages", 20)),
            price_batch_size=int(config.get("wishlist.price_batch_size", 40)),
        )
        third_party_http = HttpJsonClient(retry_policy=policy, timeout=timeout, proxy=proxy)
        context = cls(
            config=config,
            console=con,
            db=db,
            repos=repos,
            vault=vault,
            secrets=secrets,
            retry_policy=policy,
            public_http=public_http,
            store_api=store_api,
            third_party_http=third_party_http,
            rates=None,  # type: ignore[arg-type] - 下一步立即注入
        )
        context._proxy = proxy
        context.rates = ExchangeRateService(
            config=config,
            rates_dao=repos.rates,
            store_api=store_api,
            third_party_http=third_party_http,
            warn=context.warn,
        )
        return context

    # ------------------------------------------------------------------ 输出
    def warn(self, message: str) -> None:
        """告警：终端黄色提示 + 文件日志。"""
        ui.warn(message)
        logger.warning(message)

    # ------------------------------------------------------------------ 会话
    def get_store_session(self, account_id: int) -> StoreSessionApi:
        """按账号构造/复用带 Cookie 的商店写操作会话。

        Args:
            account_id: 账号主键

        Returns:
            StoreSessionApi（同一账号在本次命令内复用同一 HTTP 客户端）。

        Raises:
            SteamAuthError: 账号不存在或未配置有效的商店 Cookie。
        """
        if account_id in self._sessions:
            return self._sessions[account_id]
        account = self.repos.accounts.get_by_id(account_id)
        if account is None:
            raise SteamAuthError(f"账号 #{account_id} 不存在")
        try:
            secrets = self.secrets.get(account_id)
        except Exception as exc:  # noqa: BLE001 - 解密失败按会话不可用处理
            raise SteamAuthError(f"无法读取账号 [{account.label}] 的 Cookie：{exc}") from exc
        if not secrets.has_store_session() or not secrets.cookies:
            raise SteamAuthError(
                f"账号 [{account.label}] 未配置商店 Cookie（需要 sessionid + steamLoginSecure）；"
                "请用 `steam-manager account set-cookie` 更新"
            )
        cookies = dict(secrets.cookies)
        client = HttpJsonClient(retry_policy=self.retry_policy, timeout=20.0, cookies=cookies, proxy=self._proxy)
        session = StoreSessionApi(client, str(cookies["sessionid"]), secrets.access_token)
        self._session_clients[account_id] = client
        self._sessions[account_id] = session
        return session

    # ------------------------------------------------------------------ 服务工厂
    def wishlist_service(self) -> WishlistService:
        """组装愿望单业务服务（扫描器 + 执行器）。"""
        scanner = WishlistScanner(
            repos=self.repos,
            store_api=self.store_api,
            rates=self.rates,
            warn=self.warn,
        )
        executor = WishlistExecutor(
            repos=self.repos,
            session_factory=self.get_store_session,
            warn=self.warn,
        )
        return WishlistService(config=self.config, repos=self.repos, scanner=scanner, executor=executor)

    def library_scanner(self) -> LibraryScanner:
        """组装游戏库扫描器。"""
        return LibraryScanner(
            config=self.config,
            repos=self.repos,
            store_api=self.store_api,
            secrets=self.secrets,
            warn=self.warn,
        )

    def family_service(self) -> FamilyLibraryService:
        """组装家庭库扫描服务（Steam 家庭组接口 + 推算 + 旧版本地缓存）。"""
        return FamilyLibraryService(
            config=self.config,
            repos=self.repos,
            warn=self.warn,
            family_api=FamilyGroupsApi(self.public_http),
            secrets=self.secrets,
        )

    def resolver(self) -> LibraryResolver:
        """组装归属判定器。"""
        return LibraryResolver(self.repos)

    def launch_service(
        self,
        *,
        notify: Optional[Callable[[str], None]] = None,
        prompt_guard: Optional[Callable[[str], None]] = None,
    ) -> LaunchService:
        """组装账号切换与启动服务。"""
        return LaunchService(
            config=self.config,
            repos=self.repos,
            secrets=self.secrets,
            notify=notify,
            prompt_guard=prompt_guard,
        )

    # ------------------------------------------------------------------ 释放
    def close(self) -> None:
        """释放 HTTP 客户端与数据库连接。"""
        for client in self._session_clients.values():
            client.close()
        self.public_http.close()
        self.third_party_http.close()
        self.db.close()
