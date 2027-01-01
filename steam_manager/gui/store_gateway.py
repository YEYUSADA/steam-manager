"""独立端口的 Steam 商店网关：路径与 Steam 完全一致的同源反向代理。

Steam 新版商店页的评论、截图/视频轮播、购买选项、成就等组件由前端路由
（``/app/<appid>/``）挂载。若把商店页放在带 token 的本地路径下，页面地址不是真实
Steam 路径，这些组件不会挂载（媒体区一直骨架屏、评论区空白）。

因此网关单独监听一个本机端口，把 ``/app/1091500/?l=schinese`` 这样的**原样路径**代理到
``https://store.steampowered.com/app/1091500/?l=schinese``，页面脚本看到的路径与真实
Steam 完全一致：

- ``GET /app/...``、``GET /search/...``、``POST /agecheck/...`` 等 → 抓取 / 转发给 Steam，
  HTML 经 :func:`steam_manager.gui.store_proxy.rewrite_store_html` 改写后返回；
- ``/api/store/relay/<token>`` → 页面内 XHR/fetch 的同源中转（保留 ``x-eresult`` 等响应头）；
- ``/static/store-embed.js`` → 由本地提供（注入到商店页的导航/表单/通知脚本）。

网关只监听 127.0.0.1，且只向 ``store.steampowered.com`` 发请求（不含任意 URL 参数）。
"""

from __future__ import annotations

import json
import logging
import mimetypes
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from steam_manager.gui.store_proxy import (
    STORE_RELAY_PREFIX,
    StoreProxy,
    StoreProxyError,
    decode_relay_target,
)

logger = logging.getLogger(__name__)

_EMBED_SCRIPT = "/static/store-embed.js"
_MAX_POST_BYTES = 2 * 1024 * 1024
_FORWARD_REQUEST_HEADERS = ("x-requested-with",)


class StoreGateway(ThreadingHTTPServer):
    """监听本机独立端口的 Steam 商店网关。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        store_proxy: StoreProxy,
        static_dir: Path,
        parent_origin: str,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.store_proxy = store_proxy
        self.static_dir = Path(static_dir)
        self.parent_origin = parent_origin.rstrip("/")
        super().__init__((host, port), StoreGatewayHandler)
        self._thread: Optional[threading.Thread] = None
        self._closed = False

    def handle_error(self, request: Any, client_address: Any) -> None:  # noqa: N802 - 基类接口
        """商店页资源较多，浏览器主动断开属正常现象，不打印异常堆栈。"""
        exc_type, exc_value, _ = sys.exc_info()
        if isinstance(
            exc_value,
            (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError, ConnectionError),
        ):
            logger.debug("商店网关连接已中断（客户端关闭，可忽略）：%s", exc_type.__name__ if exc_type else "ConnectionError")
            return
        logger.exception("商店网关请求异常：%s", client_address)

    @property
    def origin(self) -> str:
        """网关访问地址（端口为 0 时返回系统分配的实际端口）。"""
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def start_background(self) -> "StoreGateway":
        """在后台线程启动网关（幂等）。"""
        if self._thread is None:
            self._thread = threading.Thread(
                target=self.serve_forever, name="steam-manager-store-gateway", daemon=True
            )
            self._thread.start()
        return self

    def close(self) -> None:
        """关闭网关线程与套接字。"""
        if self._closed:
            return
        self._closed = True
        if self._thread is not None:
            try:
                self.shutdown()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.server_close()
        except Exception:  # noqa: BLE001
            pass


class StoreGatewayHandler(BaseHTTPRequestHandler):
    """商店网关请求处理器：页面代理 + 接口中转 + 嵌入脚本。"""

    server_version = "SteamManagerStoreGateway/1.0"
    protocol_version = "HTTP/1.1"
    server: StoreGateway

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - 基类接口
        logger.debug("store-gateway: " + fmt, *args)

    # ------------------------------------------------------------------ 响应输出
    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache_control: str = "no-store",
        extra_headers: Optional[Dict[str, str]] = None,
        set_cookies: Optional[List[str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        for cookie in set_cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_store_error(self, message: str, status: int = 502) -> None:
        """代理失败时返回可在 iframe 中显示的简单错误页。"""
        escaped = _html_escape(message)
        html = (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'><style>"
            "body{margin:0;background:#1b2838;color:#c7d5e0;font-family:'Microsoft YaHei',sans-serif;"
            "display:flex;align-items:center;justify-content:center;min-height:100vh;text-align:center}"
            "div{max-width:520px;padding:24px}h3{margin:0 0 10px;color:#fff}</style></head>"
            f"<body><div><h3>无法打开 Steam 商店页面</h3><p>{escaped}</p>"
            "<p style='color:#8f98a0'>请检查“设置”中的 HTTP 代理是否可用，然后刷新重试。</p></div></body></html>"
        )
        self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8", status)

    # ------------------------------------------------------------------ 嵌入脚本
    def _serve_embed_script(self) -> None:
        target = self.server.static_dir / "store-embed.js"
        if not target.is_file():
            self._send_bytes(b"// store-embed.js not found", "application/javascript; charset=utf-8", 404)
            return
        self._send_bytes(
            target.read_bytes(),
            "application/javascript; charset=utf-8",
            200,
            cache_control="no-cache",
        )

    # ------------------------------------------------------------------ 页面代理
    def _serve_page(self, method: str, raw_body: bytes = b"") -> None:
        target = "https://store.steampowered.com" + self.path
        try:
            status, body, set_cookies, _final = self.server.store_proxy.fetch(
                target,
                cookies=self.headers.get("Cookie") or None,
                client_origin=self.server.parent_origin,
                method=method,
                content=raw_body if method == "POST" else None,
                content_type=self.headers.get("Content-Type") if method == "POST" else None,
            )
        except StoreProxyError as exc:
            self._send_store_error(str(exc))
            return
        content_type = _guess_content_type(self.path, body)
        self._send_bytes(
            body,
            content_type=content_type,
            status=status,
            cache_control="no-store",
            extra_headers={"Referrer-Policy": "no-referrer"},
            set_cookies=set_cookies,
        )

    # ------------------------------------------------------------------ 接口中转
    def _serve_relay(self, method: str, raw_body: bytes = b"") -> None:
        token = urlparse(self.path).path[len(STORE_RELAY_PREFIX):]
        try:
            target = decode_relay_target(token)
        except StoreProxyError as exc:
            self._send_bytes(
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                400,
            )
            return
        extra: Dict[str, str] = {}
        for name in _FORWARD_REQUEST_HEADERS:
            value = self.headers.get(name)
            if value:
                extra[name.title()] = value
        try:
            status, body, resp_type, set_cookies, forward = self.server.store_proxy.relay(
                target,
                method=method,
                content=raw_body if method == "POST" else None,
                content_type=self.headers.get("Content-Type") if method == "POST" else None,
                cookies=self.headers.get("Cookie") or None,
                extra_headers=extra,
            )
        except StoreProxyError as exc:
            self._send_bytes(
                json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                502,
            )
            return
        self._send_bytes(
            body,
            resp_type,
            status=status,
            cache_control="no-store",
            extra_headers=forward,
            set_cookies=set_cookies,
        )

    # ------------------------------------------------------------------ 入口
    def do_GET(self) -> None:  # noqa: N802 - 基类接口
        path = urlparse(self.path).path
        try:
            if path == _EMBED_SCRIPT:
                self._serve_embed_script()
                return
            if path.startswith(STORE_RELAY_PREFIX):
                self._serve_relay("GET")
                return
            self._serve_page("GET")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - 兜底避免连接挂起
            logger.exception("商店网关 GET %s 失败", path)
            self._send_store_error(str(exc) or type(exc).__name__, 500)

    def do_POST(self) -> None:  # noqa: N802 - 基类接口
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > _MAX_POST_BYTES:
                self._send_store_error("请求体过大", 413)
                return
            raw_body = self.rfile.read(length) if length > 0 else b""
            if path.startswith(STORE_RELAY_PREFIX):
                self._serve_relay("POST", raw_body)
                return
            self._serve_page("POST", raw_body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("商店网关 POST %s 失败", path)
            self._send_store_error(str(exc) or type(exc).__name__, 500)


def _guess_content_type(path: str, body: bytes) -> str:
    """根据响应体/路径推断 Content-Type（商店页面为 HTML，其它资源按后缀猜测）。"""
    head = body[:512].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return "text/html; charset=utf-8"
    guessed = mimetypes.guess_type(unquote(path))[0]
    if guessed:
        return guessed
    return "application/octet-stream"


def _html_escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


__all__ = ["StoreGateway", "StoreGatewayHandler"]
