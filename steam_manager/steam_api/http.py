"""HTTP JSON 客户端：统一请求头、状态码到领域异常的映射，并叠加限速重试。"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional

import httpx

from steam_manager.steam_api.errors import (
    SteamAuthError,
    SteamError,
    SteamParseError,
    SteamTransientError,
)
from steam_manager.steam_api.ratelimit import RetryPolicy, get_default_policy, with_retry

logger = logging.getLogger(__name__)

DEFAULT_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 SteamManager/0.1"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 这些状态码说明“稍后可能成功”，转为可重试异常
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class HttpJsonClient:
    """轻量 JSON HTTP 客户端（同步）。

    用法::

        client = HttpJsonClient(retry_policy=policy)
        data = client.get_json(url, params={...})

    ``get_json`` / ``post_json`` / ``post_form`` 均被 :func:`with_retry` 装饰：
    每次调用自带随机限速与指数退避重试，调用方无需再关心 sleep / retry。
    """

    def __init__(
        self,
        *,
        retry_policy: Optional[RetryPolicy] = None,
        timeout: float = 20.0,
        cookies: Optional[Mapping[str, str]] = None,
        headers: Optional[Mapping[str, str]] = None,
        proxy: Optional[str] = None,
        client: Optional[httpx.Client] = None,
    ) -> None:
        """初始化客户端。

        Args:
            retry_policy: 重试策略，默认取全局策略
            timeout: 单次请求超时（秒）
            cookies: 初始 Cookie（如商店登录态）
            headers: 追加/覆盖的默认请求头
            proxy: 显式代理 URL（如 ``http://127.0.0.1:7890``）；None/空串则沿用环境变量或直连
            client: 注入自定义 httpx.Client（测试用 MockTransport）
        """
        self.retry_policy: RetryPolicy = retry_policy or get_default_policy()
        self.proxy: Optional[str] = (proxy or "").strip() or None
        merged_headers = dict(DEFAULT_HEADERS)
        if headers:
            merged_headers.update(headers)
        if client is not None:
            self._client = client
            self._owns_client = False
            if cookies:
                self._client.cookies.update(dict(cookies))
            for key, value in merged_headers.items():
                self._client.headers.setdefault(key, value)
        else:
            self._client = httpx.Client(
                timeout=timeout,
                headers=merged_headers,
                cookies=dict(cookies) if cookies else None,
                follow_redirects=True,
                proxy=self.proxy,
            )
            self._owns_client = True

    # ------------------------------------------------------------------ 底层
    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        data: Optional[Mapping[str, Any]] = None,
        json_body: Optional[Any] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> httpx.Response:
        """发送请求并把网络/HTTP 状态映射为领域异常。

        Raises:
            SteamTransientError: 网络异常或可重试状态码（408/429/5xx）。
            SteamAuthError: 401/403。
            SteamError: 其他 4xx/5xx。
        """
        try:
            response = self._client.request(
                method, url, params=params, data=data, json=json_body, headers=headers
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            # 网络层异常属于瞬时错误，交给装饰器重试
            raise SteamTransientError(f"网络请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code in RETRYABLE_STATUS:
            raise SteamTransientError(
                f"HTTP {response.status_code}（可重试）: {url.split('?')[0]}"
            )
        if response.status_code in (401, 403):
            raise SteamAuthError(
                f"HTTP {response.status_code}：未授权/资料私密/凭据失效 ({url.split('?')[0]})"
            )
        if response.status_code >= 400:
            raise SteamError(f"HTTP {response.status_code}: {url.split('?')[0]}")
        return response

    @staticmethod
    def _decode_json(response: httpx.Response) -> Any:
        """解析 JSON。

        - 返回登录/验证 HTML 页面：属于接口改版或被重定向，重试不会变好，
          直接抛不可重试的 :class:`SteamParseError`（避免刷重试告警与等待）；
        - 其它非法 JSON（如被截断）：视为瞬时错误交给装饰器重试。
        """
        try:
            return response.json()
        except ValueError as exc:
            raw = response.text[:400].lstrip().lower()
            if raw.startswith("<!doctype html") or raw.startswith("<html") or "<html" in raw[:200]:
                raise SteamParseError(
                    "接口返回网页而非 JSON（可能被重定向到登录/验证页或接口已改版）"
                ) from exc
            snippet = response.text[:120].replace("\n", " ")
            raise SteamTransientError(f"响应不是合法 JSON: {snippet!r}") from exc

    # ------------------------------------------------------------------ 公开方法
    @with_retry
    def get_json(self, url: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        """GET 并解析 JSON（带限速与重试）。"""
        return self._decode_json(self._request("GET", url, params=params))

    @with_retry
    def post_json(
        self,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        payload: Optional[Any] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        """POST JSON 请求体并解析 JSON 响应（带限速与重试）。"""
        response = self._request("POST", url, params=params, json_body=payload, headers=headers)
        return self._decode_json(response)

    @with_retry
    def post_form(
        self,
        url: str,
        *,
        data: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        """POST ``application/x-www-form-urlencoded`` 并解析 JSON（带限速与重试）。"""
        response = self._request("POST", url, data=data, headers=headers)
        return self._decode_json(response)

    def fetch_status(self, url: str) -> int:
        """发起一次**不限速、不重试**的 GET，仅返回 HTTP 状态码（不跟随跳转）。

        用于批量写操作前的账号可操作性预检：每次预检如果也走 1–2 秒限速会显著拖慢任务，
        且预检失败应快速失败。

        Args:
            url: 目标地址

        Returns:
            HTTP 状态码；网络异常抛出 httpx.HTTPError。
        """
        response = self._client.get(url, follow_redirects=False)
        return response.status_code

    def close(self) -> None:
        """关闭底层 httpx 客户端（仅关闭自己创建的）。"""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "HttpJsonClient":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
