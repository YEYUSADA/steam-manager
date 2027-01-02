"""Steam 商店页面同源反向代理 + 页面内 XHR/fetch 中转。

Steam 商店（``https://store.steampowered.com``）返回
``X-Frame-Options: DENY`` 与 ``Content-Security-Policy: ... frame-ancestors 'none'``，
无法用 iframe 直接内嵌。本模块抓取商店页面 HTML，做最小改写后由本机网关
（见 :mod:`steam_manager.gui.store_gateway`，独立端口、路径与 Steam 完全一致）返回，
使浏览器可以内嵌显示**真实的 Steam 商店页面**。

为什么必须“路径与 Steam 一致”：新版 Steam 商店页由 React 路由驱动，评论、截图/视频
轮播、购买选项、成就等区块都挂在 ``/app/<appid>/`` 路由下的组件里；如果页面地址
（``window.location.pathname``）不是真实路径，这些区块不会挂载（表现为媒体区一直
骨架屏、评论区空白）。因此网关按 ``/app/1091500/?l=schinese`` 这样的真实路径提供服务。

改写内容（见 :func:`rewrite_store_html`）：
- 注入 ``<base href="https://store.steampowered.com/">``：页面内相对资源（CSS/JS/图片）
  仍从 Steam 官方 CDN 加载，不经过本后端；
- ``<head>`` 最前面注入一段补丁脚本：
  1. 把页面发往 Steam 商店/接口域名的 XHR / fetch 改写为本地同源中转
     （``/api/store/relay/<token>``），避免跨域 CORS 失败，使商店页动态内容可加载；
  2. 把页面脚本对 ``history.pushState/replaceState`` 与 ``navigation.navigate`` 的调用
     里的真实商店地址改写到本地网关的同路径地址（站外地址则忽略），保持单页路由、
     回退前进与地址栏同步正常；
- ``</body>`` 前注入 ``/static/store-embed.js``（绝对地址，避免受 ``<base>`` 影响）：
  拦截链接点击与表单提交，站内继续走本地网关，外部链接用新标签页打开，并把当前
  真实 URL 通过 ``postMessage`` 通知外层界面（用于同步地址栏与比价侧栏）；
- 去掉页面中的 ``meta CSP``（防御性；Steam 的 CSP 在响应头，本代理不回传该头）；
- 转发浏览器携带的 Cookie 给 Steam，并把 Steam 的 ``Set-Cookie`` 去掉
  ``Domain``/``Secure``/``SameSite`` 后回写给本机地址（匿名会话、年龄验证等）；
- 中转请求回传 ``x-eresult`` / ``x-error_message``（Steam 前端据此判断接口是否成功，
  例如成就、商店数据缓存接口）。

安全限制：只代理 ``store.steampowered.com`` / ``api.steampowered.com``，避免 SSRF。
"""

from __future__ import annotations

import base64
import logging
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse

import httpx

from steam_manager.config import Config
from steam_manager.steam_api.proxy import resolve_proxy

logger = logging.getLogger(__name__)

STORE_HOST = "store.steampowered.com"
RELAY_HOSTS = frozenset({"store.steampowered.com", "api.steampowered.com"})
STORE_HOME = "https://store.steampowered.com/?l=schinese"
STORE_EMBED_DEFAULT = "https://store.steampowered.com/?l=schinese"
STORE_RELAY_PREFIX = "/api/store/relay/"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_BASE_TAG = '<base href="https://store.steampowered.com/">'
_META_CSP_RE = re.compile(r'<meta[^>]+http-equiv=["\']?Content-Security-Policy[^>]*>', re.IGNORECASE)
_HEAD_RE = re.compile(r"<head[^>]*>", re.IGNORECASE)

# 这些 Steam 响应头需要原样回传给页面脚本（前端据此判断接口结果，否则会报 eResult 2）
_RELAY_FORWARD_HEADERS = ("x-eresult", "x-error_message")

# 在 <head> 最前面执行：
# 1) 页面发往 Steam 域名的 fetch/XHR 改走本地同源中转；
# 2) history / navigation 里的 Steam 地址改写到本地网关同路径（保持 React 路由工作）；
# 3) 站外地址的历史/导航调用直接忽略。
# 注意这段脚本在 <base> 生效后运行，所以本地地址必须用 location.origin 拼绝对地址。
_EARLY_PATCH_SCRIPT = """<script>(function(){
function b64u(s){try{var b=new TextEncoder().encode(s),x='';for(var i=0;i<b.length;i++)x+=String.fromCharCode(b[i]);return btoa(x).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');}catch(e){return '';}}
function toUrl(u){try{return new URL(String(u),document.baseURI||location.href);}catch(e){return null;}}
function isSteamApi(u){var a=toUrl(u);return !!a&&(a.hostname==='store.steampowered.com'||a.hostname==='api.steampowered.com');}
function relay(u){try{var a=toUrl(u);return location.origin+'/api/store/relay/'+b64u(a.href);}catch(e){return u;}}
function localTarget(u){var s=String(u);try{if(s.charAt(0)==='#'||s.charAt(0)==='?'){var c=new URL(s,location.href);return location.origin+c.pathname+c.search+c.hash;}var a=toUrl(s);if(!a)return null;if(a.hostname==='store.steampowered.com'||a.hostname===location.hostname){return location.origin+a.pathname+a.search+a.hash;}return null;}catch(e){return null;}}
try{if(window.navigation&&typeof window.navigation.navigate==='function'){var nav=window.navigation.navigate.bind(window.navigation);window.navigation.navigate=function(u,o){var a=toUrl(u);if(!a){return nav(u,o);}if(a.hostname==='store.steampowered.com'||a.hostname===location.hostname){return nav(location.origin+a.pathname+a.search+a.hash,o);}return Promise.resolve();};}}catch(e){}
try{['replaceState','pushState'].forEach(function(k){var f=history[k].bind(history);history[k]=function(s,t,u){if(u===undefined||u===null){return f(s,t);}var l=localTarget(u);if(l===null){return f(s,t);}return f(s,t,l);};});}catch(e){}
try{var XO=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){var args=Array.prototype.slice.call(arguments);if(typeof u==='string'&&isSteamApi(u)){args[1]=relay(u);}return XO.apply(this,args);};}catch(e){}
try{var of=window.fetch;if(of){window.fetch=function(input,init){try{var u=typeof input==='string'?input:(input&&input.url)||'';if(u&&isSteamApi(u)){var r=relay(u);if(typeof input==='string'||input instanceof URL){return of.call(this,r,init);}return of.call(this,new Request(r,input),init);}}catch(e){}return of.apply(this,arguments);};}}catch(e){}
})();</script>"""


class StoreProxyError(RuntimeError):
    """商店页面抓取失败或 URL 不被允许。"""


def sanitize_store_url(url: str) -> str:
    """校验并规范化 Steam 商店 URL（只允许 ``https://store.steampowered.com/...``）。

    Raises:
        StoreProxyError: 协议或域名不被允许。
    """
    raw = (url or "").strip()
    if not raw:
        return STORE_EMBED_DEFAULT
    if raw.startswith("/"):
        raw = "https://" + STORE_HOST + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host != STORE_HOST:
        raise StoreProxyError("仅支持代理 store.steampowered.com 的商店页面")
    return urlunparse(("https", STORE_HOST, parsed.path or "/", parsed.params, parsed.query, ""))


def sanitize_relay_url(url: str) -> str:
    """校验并规范化页面 XHR/fetch 中转的目标 URL（仅商店与公开 API 域名）。"""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in RELAY_HOSTS:
        raise StoreProxyError("仅支持中转 Steam 商店域名的请求")
    return urlunparse(("https", host, parsed.path or "/", parsed.params, parsed.query, ""))


def _encode_token(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_token(token: str) -> str:
    text = str(token or "").strip()
    if not text:
        raise StoreProxyError("缺少目标地址")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise StoreProxyError("地址编码无效")
    padded = text + "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        raise StoreProxyError("地址编码无效") from exc
    if not raw.strip():
        raise StoreProxyError("地址编码无效")
    return raw


def encode_relay_target(url: str) -> str:
    """把 XHR/fetch 目标 URL 编码为路径安全的 base64url token。"""
    return _encode_token(sanitize_relay_url(url))


def decode_relay_target(token: str) -> str:
    """还原中转目标 URL 并做域名白名单校验。"""
    return sanitize_relay_url(_decode_token(token))


def rewrite_store_html(html: str, client_origin: str = "") -> str:
    """改写商店页面 HTML：注入 base、路由/中转补丁脚本与嵌入脚本，去掉 meta CSP。

    Args:
        html: Steam 返回的原始 HTML
        client_origin: 可视化界面（主服务）的地址，如 ``http://127.0.0.1:8765``；用于把
            注入的 ``store-embed.js`` 的 ``src`` 写成绝对地址（页面里有 ``<base>``，
            相对地址会被解析到 Steam 域名）
    """
    text = _META_CSP_RE.sub("", html)
    origin = (client_origin or "").rstrip("/")
    embed_src = f"{origin}/static/store-embed.js" if origin else "/static/store-embed.js"
    embed_script = f'<script src="{embed_src}" defer></script>'
    injected = _BASE_TAG + _EARLY_PATCH_SCRIPT
    if "<base " not in text.lower():
        if _HEAD_RE.search(text):
            text = _HEAD_RE.sub(lambda match: match.group(0) + injected, text, count=1)
        else:
            text = injected + text
    lower = text.lower()
    if "</body>" in lower:
        index = lower.rfind("</body>")
        text = text[:index] + embed_script + text[index:]
    else:
        text = text + embed_script
    return text


def sanitize_set_cookie(header_value: str) -> str:
    """去掉 Cookie 属性里的 Domain/Secure/SameSite，使其可在本机 http 同源页面生效。"""
    parts = [part.strip() for part in header_value.split(";") if part.strip()]
    if not parts:
        return header_value
    kept: List[str] = [parts[0]]
    for attr in parts[1:]:
        low = attr.lower()
        if low.startswith("domain=") or low == "secure" or low.startswith("samesite=") or low == "partitioned":
            continue
        kept.append(attr)
    return "; ".join(kept)


class StoreProxy:
    """抓取并改写 Steam 商店页面、中转页面 XHR（使用配置的代理）。"""

    def __init__(self, config_path: Optional[Path]) -> None:
        self._config_path = config_path
        self._lock = threading.RLock()
        self._client: Optional[httpx.Client] = None
        self._proxy: Optional[str] = None

    def _client_for(self, proxy: Optional[str]) -> httpx.Client:
        with self._lock:
            if self._client is not None and self._proxy == proxy:
                return self._client
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001
                    pass
            self._client = httpx.Client(
                proxy=proxy or None,
                timeout=25.0,
                follow_redirects=True,
                headers={"User-Agent": _USER_AGENT},
            )
            self._proxy = proxy
            return self._client

    def _proxy_of(self) -> Optional[str]:
        config = Config(self._config_path)
        return resolve_proxy(config)

    def close(self) -> None:
        """关闭 HTTP 客户端。"""
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None

    def fetch(
        self,
        url: str,
        cookies: Optional[str] = None,
        client_origin: str = "",
        *,
        method: str = "GET",
        content: Optional[bytes] = None,
        content_type: Optional[str] = None,
    ) -> Tuple[int, bytes, List[str], str]:
        """抓取一个 Steam 商店页面并改写 HTML（也用于转发商店页的表单 POST）。

        Returns:
            ``(status_code, body_bytes, set_cookie_headers, final_url)``

        Raises:
            StoreProxyError: URL 不合法或网络请求失败。
        """
        target = sanitize_store_url(url)
        proxy = self._proxy_of()
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if cookies:
            headers["Cookie"] = cookies
        verb = method.upper()
        try:
            with self._lock:
                client = self._client_for(proxy)
                client.cookies.clear()
                if verb == "GET":
                    resp = client.get(target, headers=headers)
                else:
                    resp = client.request(verb, target, headers=headers, content=content)
                client.cookies.clear()
        except httpx.HTTPError as exc:
            raise StoreProxyError(f"访问 Steam 商店失败（请检查网络/代理设置）：{exc}") from exc

        content_type_header = resp.headers.get("content-type", "")
        body = resp.content
        if "text/html" in content_type_header.lower() or (
            not content_type_header and b"<html" in body[:2000].lower()
        ):
            charset = resp.encoding or "utf-8"
            try:
                html = body.decode(charset, errors="replace")
            except LookupError:
                html = body.decode("utf-8", errors="replace")
            body = rewrite_store_html(html, client_origin).encode("utf-8")
        set_cookies = [sanitize_set_cookie(value) for value in resp.headers.get_list("set-cookie")]
        return resp.status_code, body, set_cookies, str(resp.url)

    def relay(
        self,
        url: str,
        *,
        method: str = "GET",
        content: Optional[bytes] = None,
        content_type: Optional[str] = None,
        cookies: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, bytes, str, List[str], Dict[str, str]]:
        """同源中转页面脚本发往 Steam 商店域名的 XHR/fetch 请求。

        Returns:
            ``(status_code, body_bytes, content_type, set_cookie_headers, forward_headers)``，
            其中 ``forward_headers`` 包含 ``x-eresult`` / ``x-error_message`` 等页面脚本
            判断接口结果所需的响应头。

        Raises:
            StoreProxyError: URL 不允许或网络失败。
        """
        target = sanitize_relay_url(url)
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if cookies:
            headers["Cookie"] = cookies
        for name, value in (extra_headers or {}).items():
            if name and value:
                headers[name] = value
        proxy = self._proxy_of()
        try:
            with self._lock:
                client = self._client_for(proxy)
                client.cookies.clear()
                resp = client.request(
                    method.upper(), target, headers=headers, content=content if content else None
                )
                client.cookies.clear()
        except httpx.HTTPError as exc:
            raise StoreProxyError(f"中转请求失败：{exc}") from exc
        set_cookies = [sanitize_set_cookie(value) for value in resp.headers.get_list("set-cookie")]
        resp_type = resp.headers.get("content-type") or "application/octet-stream"
        forward = {
            name: resp.headers[name]
            for name in _RELAY_FORWARD_HEADERS
            if resp.headers.get(name) is not None
        }
        return resp.status_code, resp.content, resp_type, set_cookies, forward
