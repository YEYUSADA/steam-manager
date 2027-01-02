"""Steam 游戏图片解析与代理缓存。

背景：老游戏在 ``cdn.cloudflare.steamstatic.com/steam/apps/<appid>/header.jpg``
这类旧路径上有图；但新游戏 / 未发售游戏（例如《巫师 4》5660540、13 柱庭 3978320）
旧路径全部 404，真实地址是带哈希目录的
``https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/<appid>/<hash>/header_schinese.jpg``。

部分成人/地区受限游戏（例如 4327690）在 ``country_code=CN`` 下
``IStoreBrowseService/GetItems`` 会返回 ``unvailable_for_country_restriction`` 且不带
``assets``，``appdetails?cc=cn`` 也返回 ``success: false``。因此解析时会依次尝试
CN/schinese 与 US/english 两组上下文，并在下载时附带年龄确认 Cookie。

解析顺序（每种展示图 kind）：
1. 旧版 CDN 固定文件名（多主机候选）——老游戏一次命中，省掉接口请求；
2. ``IStoreBrowseService/GetItems``（``include_assets=True``）返回的 assets 映射；
3. ``appdetails?filters=basic``（CN → US 回退）的 header_image / capsule_image 等字段；
4. 商店页面 HTML 中的 ``store_item_assets`` 图片地址（年龄门 Cookie）。

下载字节缓存在 ``<数据目录>/cache/images/<appid>_<kind>.img``，assets 映射缓存在
``<数据目录>/cache/assets/<appid>.json``（默认 7 天过期），避免每次打开界面都请求接口。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx

from steam_manager.config import Config
from steam_manager.steam_api.proxy import resolve_proxy

logger = logging.getLogger(__name__)

IMAGE_TYPES = ("header", "capsule", "capsule_big", "library", "library_hero", "logo")

LEGACY_HOSTS = (
    "https://cdn.cloudflare.steamstatic.com",
    "https://shared.fastly.steamstatic.com",
    "https://cdn.akamai.steamstatic.com",
)
LEGACY_FILES: Dict[str, Tuple[str, ...]] = {
    "header": ("header.jpg", "header_schinese.jpg"),
    "capsule": ("capsule_231x87.jpg", "capsule_231x87_schinese.jpg"),
    "capsule_big": ("capsule_616x353.jpg", "capsule_616x353_schinese.jpg"),
    "library": ("library_600x900.jpg", "library_600x900_2x.jpg"),
    "library_hero": ("library_hero.jpg", "library_hero_2x.jpg"),
    "logo": ("logo.png",),
}

ASSET_BASE = "https://shared.akamai.steamstatic.com/store_item_assets/"
# 每种展示图优先使用的 assets 字段（按清晰度/比例适配排序）
ASSET_KEYS: Dict[str, Tuple[str, ...]] = {
    "header": ("header", "header_2x", "hero_capsule", "main_capsule", "small_capsule"),
    "capsule": ("small_capsule", "small_capsule_2x", "header", "main_capsule"),
    "capsule_big": ("main_capsule", "main_capsule_2x", "hero_capsule", "hero_capsule_2x", "header"),
    "library": ("library_capsule_2x", "library_capsule", "main_capsule_2x", "main_capsule", "header"),
    "library_hero": ("library_hero_2x", "library_hero", "hero_capsule_2x", "hero_capsule", "main_capsule"),
    "logo": ("logo_2x", "logo"),
}

# 年龄确认 Cookie：Chromium 的 birthtime 为 Unix 时间戳（成人游戏商店页需要）
MATURE_COOKIES = "birthtime=568022401; lastagecheckage=1-January-1990; wants_mature_content=1"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 地区/语言上下文：CN 优先（中文图），受限游戏回退 US/english
CONTEXTS = (
    {"language": "schinese", "country_code": "CN", "steam_realm": 1},
    {"language": "english", "country_code": "US", "steam_realm": 1},
)

DEFAULT_CONTENT_TYPES: Dict[str, str] = {"logo": "image/png"}
_STORE_ASSET_RE = re.compile(
    r"https?://[a-z0-9.-]*steamstatic\.com/store_item_assets/[^\s\"'<>\\)]+", re.IGNORECASE
)


class ImageNotFound(Exception):
    """图片不存在或下载失败。"""


def legacy_urls(appid: int, kind: str) -> List[str]:
    """旧版 CDN 固定路径候选（保持单个主路径，兼容既有测试）。"""
    files = LEGACY_FILES.get(kind, ())
    return [f"{LEGACY_HOSTS[0]}/steam/apps/{int(appid)}/{files[0]}" for _ in files[:1]]


def _legacy_urls_all_hosts(appid: int, kind: str) -> List[str]:
    """旧版固定路径在多个 CDN 主机与语言文件名上的候选，绕过单主机故障。"""
    urls: List[str] = []
    for name in LEGACY_FILES.get(kind, ()):
        for host in LEGACY_HOSTS:
            urls.append(f"{host}/steam/apps/{int(appid)}/{name}")
    return urls


def build_asset_url(asset_url_format: str, filename: str) -> str:
    """把 assets 中的相对文件名/哈希路径拼成完整 CDN URL。

    Examples:
        >>> build_asset_url("steam/apps/1/${FILENAME}?t=2", "ab/header.jpg")
        'https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/1/ab/header.jpg?t=2'
    """
    value = str(filename or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value
    fmt = str(asset_url_format or "").strip()
    if fmt:
        if "${FILENAME}" in fmt:
            url = fmt.replace("${FILENAME}", value)
        else:
            url = fmt.rstrip("/") + "/" + value
        if url.startswith(("http://", "https://")):
            return url
        return ASSET_BASE + url.lstrip("/")
    return ""


def asset_url_map(assets: Mapping[str, Any]) -> Dict[str, List[str]]:
    """把 GetItems 返回的 ``assets`` 字典转换为 ``{kind: [url, ...]}``。"""
    fmt = str(assets.get("asset_url_format") or "")
    result: Dict[str, List[str]] = {}
    for kind, keys in ASSET_KEYS.items():
        urls: List[str] = []
        for key in keys:
            value = assets.get(key)
            if not isinstance(value, str) or not value:
                continue
            url = build_asset_url(fmt, value)
            if url and url not in urls:
                urls.append(url)
        result[kind] = urls
    return result


def sniff_content_type(data: bytes, fallback: str) -> str:
    """按文件头判断图片类型（Steam CDN 偶尔返回 octet-stream）。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    return fallback


def _url_extension_type(url: str) -> str:
    path = url.split("?", 1)[0].lower()
    if path.endswith(".png"):
        return "image/png"
    if path.endswith(".webp"):
        return "image/webp"
    if path.endswith(".gif"):
        return "image/gif"
    return "image/jpeg"


def _alternate_cdn_urls(url: str) -> List[str]:
    """为 shared.akamai.steamstatic.com 生成 shared.fastly / cdn.cloudflare 等价地址。"""
    prefix = ASSET_BASE
    if not url.startswith(prefix):
        return []
    suffix = url[len(prefix) :]
    return [
        "https://shared.fastly.steamstatic.com/store_item_assets/" + suffix,
        "https://cdn.cloudflare.steamstatic.com/store_item_assets/" + suffix,
    ]


class ImageCache:
    """Steam CDN 图片代理 + 动态 assets 解析 + 磁盘缓存。"""

    ASSET_TTL_SECONDS = 7 * 24 * 3600
    MISSING_TTL_SECONDS = 10 * 60
    MIN_IMAGE_BYTES = 128

    def __init__(self, config_path: Optional[Path]) -> None:
        self._config_path = config_path
        self._lock = threading.RLock()
        self._client: Optional[httpx.Client] = None
        self._proxy: Optional[str] = None
        self._missing: Dict[Any, float] = {}
        self._asset_mem: Dict[int, Dict[str, List[str]]] = {}

    # ------------------------------------------------------------------ HTTP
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
                timeout=15.0,
                follow_redirects=True,
                headers=DEFAULT_HEADERS,
            )
            self._proxy = proxy
            return self._client

    def close(self) -> None:
        """关闭 HTTP 客户端。"""
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None

    def _download(self, url: str, proxy: Optional[str]) -> Optional[Tuple[bytes, str]]:
        """下载一张图片；非图片响应 / 404 / 网络错误返回 None。

        附带年龄确认 Cookie 以便成人/地区受限游戏也能正常取图。
        """
        try:
            resp = self._client_for(proxy).get(url, headers={"Cookie": MATURE_COOKIES})
        except Exception as exc:  # noqa: BLE001 - 网络错误按图片不可用处理
            logger.debug("下载图片失败 %s: %s", url, exc)
            return None
        if resp.status_code != 200 or not resp.content:
            return None
        header_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        if header_type.startswith("image/"):
            return resp.content, header_type
        if header_type in ("", "application/octet-stream", "binary/octet-stream"):
            if len(resp.content) >= self.MIN_IMAGE_BYTES:
                return resp.content, _url_extension_type(url)
        return None

    def _download_with_cdn_fallback(self, url: str, proxy: Optional[str]) -> Optional[Tuple[bytes, str]]:
        """先尝试主 URL，失败时换备用 CDN 主机重试。"""
        got = self._download(url, proxy)
        if got is not None:
            return got
        for alt in _alternate_cdn_urls(url):
            got = self._download(alt, proxy)
            if got is not None:
                return got
        return None

    # ------------------------------------------------------------------ assets
    def _assets_cache_file(self, config: Config, appid: int) -> Path:
        return config.data_dir / "cache" / "assets" / f"{int(appid)}.json"

    def _fetch_assets_remote(self, appid: int, proxy: Optional[str]) -> Optional[Dict[str, Any]]:
        """调用 IStoreBrowseService(include_assets=True) 取 assets 字典。

        依次使用 CN/schinese 与 US/english 上下文：成人或地区受限游戏在 CN 下
        会返回 ``unvailable_for_country_restriction`` 且无 assets，US 下则正常。
        """
        client = self._client_for(proxy)
        for context in CONTEXTS:
            payload = {
                "ids": [{"appid": int(appid)}],
                "context": context,
                "data_request": {"include_assets": True, "include_basic_info": True},
            }
            try:
                resp = client.get(
                    "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
                    params={"input_json": json.dumps(payload, separators=(",", ":"))},
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
            except Exception as exc:  # noqa: BLE001
                logger.debug("获取 assets 失败 appid=%s context=%s: %s", appid, context, exc)
                continue
            items = data.get("response", {}).get("store_items") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                continue
            item = items[0]
            assets = item.get("assets")
            if not isinstance(assets, dict) or not assets:
                continue
            if not str(assets.get("asset_url_format") or "") and not any(
                isinstance(assets.get(key), str) and assets[key].startswith("http")
                for keys in ASSET_KEYS.values()
                for key in keys
            ):
                continue
            return assets
        return None

    def _fetch_appdetails_images(self, appid: int, proxy: Optional[str]) -> Dict[str, List[str]]:
        """接口兜底：appdetails?filters=basic 的 header_image / capsule_image（CN → US 回退）。"""
        client = self._client_for(proxy)
        for cc, lang in (("cn", "schinese"), ("us", "english")):
            try:
                resp = client.get(
                    "https://store.steampowered.com/api/appdetails",
                    params={"appids": int(appid), "cc": cc, "l": lang, "filters": "basic"},
                )
                payload = resp.json().get(str(appid)) if resp.status_code == 200 else None
                data = payload.get("data") if isinstance(payload, dict) else None
            except Exception as exc:  # noqa: BLE001
                logger.debug("appdetails 获取图片失败 appid=%s cc=%s: %s", appid, cc, exc)
                continue
            if not isinstance(data, dict):
                continue
            result: Dict[str, List[str]] = {}
            header = data.get("header_image")
            capsule = data.get("capsule_image")
            capsule_v5 = data.get("capsule_imagev5")
            if isinstance(header, str) and header:
                result["header"] = [header]
                result.setdefault("library_hero", []).append(header)
            if isinstance(capsule_v5, str) and capsule_v5:
                result.setdefault("capsule_big", []).append(capsule_v5)
            if isinstance(capsule, str) and capsule:
                result.setdefault("capsule", []).append(capsule)
                result.setdefault("capsule_big", []).append(capsule)
                result.setdefault("library", []).append(capsule)
            if any(result.values()):
                return result
        return {}

    def _fetch_store_html_images(self, appid: int, proxy: Optional[str]) -> Dict[str, List[str]]:
        """最终兜底：从商店页面 HTML 提取 store_item_assets 图片地址（带年龄确认 Cookie）。"""
        try:
            resp = self._client_for(proxy).get(
                f"https://store.steampowered.com/app/{int(appid)}/?l=schinese",
                headers={"Cookie": MATURE_COOKIES},
            )
            html = resp.text if resp.status_code == 200 else ""
        except Exception as exc:  # noqa: BLE001
            logger.debug("商店页提取图片失败 appid=%s: %s", appid, exc)
            return {}
        urls: List[str] = []
        for match in _STORE_ASSET_RE.findall(html):
            url = match.replace("\\/", "/").replace("&amp;", "&")
            if f"/steam/apps/{int(appid)}/" in url and url not in urls:
                urls.append(url)
        if not urls:
            return {}
        result: Dict[str, List[str]] = {}
        for url in urls:
            name = url.split("?", 1)[0].lower()
            if "library_capsule" in name:
                result.setdefault("library", []).append(url)
            elif "library_hero" in name:
                result.setdefault("library_hero", []).append(url)
            elif "capsule_616" in name or "main_capsule" in name:
                result.setdefault("capsule_big", []).append(url)
            elif "capsule_231" in name or "small_capsule" in name:
                result.setdefault("capsule", []).append(url)
            elif "header" in name or "hero_capsule" in name:
                result.setdefault("header", []).append(url)
            elif "logo" in name:
                result.setdefault("logo", []).append(url)
        return result

    def _load_asset_urls(
        self, appid: int, proxy: Optional[str], config: Config, *, refresh: bool = False
    ) -> Dict[str, List[str]]:
        """返回 ``{kind: [动态解析出的图片 URL, ...]}``（带内存 / 磁盘缓存）。"""
        path = self._assets_cache_file(config, appid)
        if not refresh:
            with self._lock:
                cached = self._asset_mem.get(appid)
            if cached is not None:
                return cached
            try:
                if path.is_file() and (time.time() - path.stat().st_mtime) < self.ASSET_TTL_SECONDS:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("urls"), dict):
                        urls = {str(k): [str(u) for u in v] for k, v in data["urls"].items() if isinstance(v, list)}
                        with self._lock:
                            self._asset_mem[appid] = urls
                        return urls
            except (OSError, ValueError):
                pass

        urls: Dict[str, List[str]] = {}
        assets = self._fetch_assets_remote(appid, proxy)
        if assets:
            urls = asset_url_map(assets)
        if not any(urls.values()):
            urls = self._fetch_appdetails_images(appid, proxy)
        if not any(urls.values()):
            urls = self._fetch_store_html_images(appid, proxy)
        with self._lock:
            self._asset_mem[appid] = urls
            if refresh:
                self._missing.pop((appid, "all"), None)
        if any(urls.values()):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps({"urls": urls}, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                pass
        return urls

    # ------------------------------------------------------------------ 取图
    def _store_cache(self, cache_file: Path, data: bytes, content_type: str) -> Tuple[bytes, str]:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_name(cache_file.name + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, cache_file)
        except OSError as exc:  # 缓存失败不影响本次返回
            logger.debug("写入图片缓存失败 %s: %s", cache_file, exc)
        return data, content_type

    def fetch(self, appid: int, kind: str, *, refresh: bool = False) -> Tuple[bytes, str]:
        """返回 (图片字节, Content-Type)。

        Args:
            appid: Steam AppID
            kind: IMAGE_TYPES 之一
            refresh: True 时忽略磁盘/内存缓存与缺失记忆，强制重新解析并下载

        Raises:
            ImageNotFound: 类型不支持 / 图片不存在 / 下载失败。
        """
        if kind not in IMAGE_TYPES:
            raise ImageNotFound(f"unknown image type: {kind}")
        key = (appid, kind)
        now = time.time()
        with self._lock:
            if not refresh and key in self._missing:
                if now - self._missing[key] < self.MISSING_TTL_SECONDS:
                    raise ImageNotFound(f"missing image: {appid}/{kind}")
                self._missing.pop(key, None)
        config = Config(self._config_path)
        cache_file = config.data_dir / "cache" / "images" / f"{appid}_{kind}.img"
        default_type = DEFAULT_CONTENT_TYPES.get(kind, "image/jpeg")
        if not refresh and cache_file.is_file() and cache_file.stat().st_size > 0:
            try:
                data = cache_file.read_bytes()
                return data, sniff_content_type(data, default_type)
            except OSError:
                pass
        proxy = resolve_proxy(config)

        # 1) 旧版 CDN 固定路径优先（老游戏直接命中，避免每张图都调接口）
        for url in (_legacy_urls_all_hosts(appid, kind) if refresh else legacy_urls(appid, kind)):
            got = self._download(url, proxy)
            if got is not None:
                data, ctype = got
                return self._store_cache(cache_file, data, sniff_content_type(data, ctype))

        # 2) 动态 assets（新游戏 / 未发售游戏 / 地区受限游戏 / 旧 CDN 缺图的尺寸）
        asset_urls = self._load_asset_urls(appid, proxy, config, refresh=refresh)
        candidates = list(asset_urls.get(kind, []))
        # 当前 kind 没有地址时，用其他 kind 已解析出的地址兜底
        if not candidates:
            for other_kind, urls in asset_urls.items():
                if other_kind != kind:
                    candidates.extend(urls)
        seen = set()
        for url in candidates:
            if url in seen:
                continue
            seen.add(url)
            got = self._download_with_cdn_fallback(url, proxy)
            if got is not None:
                data, ctype = got
                return self._store_cache(cache_file, data, sniff_content_type(data, ctype))

        with self._lock:
            self._missing[key] = now
        raise ImageNotFound(f"missing image: {appid}/{kind}")
