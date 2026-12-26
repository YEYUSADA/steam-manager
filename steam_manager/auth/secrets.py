"""账号凭据仓库：DAO（密文） + Vault（加解密） → 明文 AccountSecrets。

上层业务永远只接触 :class:`AccountSecrets` 明文对象，密文只在落库/读取瞬间出现。
"""

from __future__ import annotations

from typing import Dict, Optional

from steam_manager.auth.vault import Vault
from steam_manager.storage.dao import AccountDAO
from steam_manager.storage.models import AccountSecrets, EncryptedSecrets


class SecretsRepository:
    """封装账号凭据的加密读写与部分更新。"""

    def __init__(self, accounts_dao: AccountDAO, vault: Vault) -> None:
        """初始化。

        Args:
            accounts_dao: 账号 DAO（读取 account_secrets 行）
            vault: 加解密器
        """
        self.accounts_dao = accounts_dao
        self.vault = vault

    def get(self, account_id: int) -> AccountSecrets:
        """读取账号明文凭据；未配置任何凭据时返回空对象。

        Raises:
            VaultError: 密文无法用当前密钥解密。
        """
        row = self.accounts_dao.get_encrypted_secrets(account_id)
        if row is None:
            return AccountSecrets(account_id=account_id)
        cookies = self.vault.decrypt_json(row.cookies_enc)
        return AccountSecrets(
            account_id=account_id,
            password=self.vault.decrypt(row.password_enc),
            shared_secret=self.vault.decrypt(row.shared_secret_enc),
            identity_secret=self.vault.decrypt(row.identity_secret_enc),
            cookies=cookies if isinstance(cookies, dict) else None,
            web_api_key=self.vault.decrypt(row.web_api_key_enc),
            access_token=self.vault.decrypt(row.access_token_enc),
        )

    def save(self, secrets: AccountSecrets) -> None:
        """整对象加密后写库（None 字段写 NULL）。"""
        encrypted = EncryptedSecrets(
            account_id=secrets.account_id,
            password_enc=self.vault.encrypt(secrets.password),
            shared_secret_enc=self.vault.encrypt(secrets.shared_secret),
            identity_secret_enc=self.vault.encrypt(secrets.identity_secret),
            cookies_enc=self.vault.encrypt_json(secrets.cookies),
            web_api_key_enc=self.vault.encrypt(secrets.web_api_key),
            access_token_enc=self.vault.encrypt(secrets.access_token),
        )
        self.accounts_dao.upsert_encrypted_secrets(encrypted)

    def update(self, account_id: int, **changes: Optional[str]) -> AccountSecrets:
        """局部更新凭据字段。

        Args:
            account_id: 账号主键
            **changes: 允许 password/shared_secret/identity_secret/cookies/
                web_api_key/access_token；值为 None 表示清空该字段，
                未出现的字段保持原值。

        Returns:
            更新后的明文凭据。
        """
        current = self.get(account_id)
        for key, value in changes.items():
            if key not in {
                "password",
                "shared_secret",
                "identity_secret",
                "cookies",
                "web_api_key",
                "access_token",
            }:
                raise ValueError(f"未知凭据字段: {key}")
            setattr(current, key, value)
        self.save(current)
        return current

    def set_cookies(self, account_id: int, cookies: Optional[Dict[str, str]]) -> AccountSecrets:
        """更新商店会话 Cookie（None 表示清除）。"""
        return self.update(account_id, cookies=cookies)

    def clear_all(self, account_id: int) -> None:
        """清空账号全部凭据。"""
        self.save(AccountSecrets(account_id=account_id))
