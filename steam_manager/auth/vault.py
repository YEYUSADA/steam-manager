"""凭据加密存储（Fernet 对称加密）。

密钥来源优先级：
1. 环境变量 ``STEAM_MANAGER_VAULT_KEY``（Fernet key，适合 CI / 密码管理器注入）；
2. ``data_dir/vault.key``，首次使用时自动生成并限制文件权限（0o600）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

ENV_VAULT_KEY = "STEAM_MANAGER_VAULT_KEY"


class VaultError(RuntimeError):
    """凭据加解密失败（密钥不匹配或密文损坏）。"""


class Vault:
    """负责字符串 / JSON 的加解密，落库的密文均为可打印 ASCII 字符串。"""

    def __init__(self, key_path: Path) -> None:
        """初始化 Vault。

        Args:
            key_path: 本地密钥文件路径（不存在时在首次加密前自动生成）。
        """
        self.key_path = Path(key_path)
        self._fernet: Optional[Fernet] = None

    def _load_key(self) -> bytes:
        """读取或生成 Fernet 密钥。

        Raises:
            VaultError: 密钥文件内容不是合法的 Fernet key。
        """
        env_key = os.environ.get(ENV_VAULT_KEY)
        if env_key:
            key = env_key.strip().encode("ascii")
        elif self.key_path.exists():
            key = self.key_path.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            self.key_path.parent.mkdir(parents=True, exist_ok=True)
            # 先写临时文件再替换，避免并发/崩溃留下半个密钥
            tmp = self.key_path.with_suffix(".tmp")
            tmp.write_bytes(key)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass  # Windows 上 chmod 仅影响只读位，忽略
            os.replace(tmp, self.key_path)
        try:
            Fernet(key)
        except Exception as exc:  # noqa: BLE001 - 统一转换为领域异常
            raise VaultError(f"vault 密钥无效（需为 Fernet key）: {self.key_path}") from exc
        return key

    @property
    def fernet(self) -> Fernet:
        """懒加载 Fernet 实例。"""
        if self._fernet is None:
            self._fernet = Fernet(self._load_key())
        return self._fernet

    def encrypt(self, plaintext: Optional[str]) -> Optional[str]:
        """加密字符串；None 原样返回 None（表示未配置）。

        Args:
            plaintext: 明文

        Returns:
            URL-safe base64 密文字符串；输入为 None 时返回 None。
        """
        if plaintext is None or plaintext == "":
            return None
        return self.fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: Optional[str]) -> Optional[str]:
        """解密字符串；None 原样返回 None。

        Raises:
            VaultError: 密钥不匹配或密文损坏（例如更换了 vault.key）。
        """
        if not token:
            return None
        try:
            return self.fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise VaultError(
                "无法解密凭据：vault.key 与数据库不匹配，或密文已损坏。"
                "请恢复原 vault.key，或删除账号后重新添加。"
            ) from exc

    def encrypt_json(self, obj: Any) -> Optional[str]:
        """序列化并加密任意 JSON 对象（如 Cookie 字典）。"""
        if obj is None:
            return None
        return self.encrypt(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def decrypt_json(self, token: Optional[str]) -> Any:
        """解密并反序列化 JSON 对象；空值返回 None。"""
        plain = self.decrypt(token)
        if plain is None:
            return None
        try:
            return json.loads(plain)
        except json.JSONDecodeError as exc:
            raise VaultError("密文解密后不是合法 JSON") from exc
