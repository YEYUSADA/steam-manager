"""商店 Cookie 扫码授权的本地网页与状态机。

用途：``steam-manager account login`` 启动本地 HTTP 服务，浏览器打开授权页后会
显示 Steam 手机令牌可扫的二维码；用户在手机上逐个账号确认后，后台线程完成令牌
换取并把 Cookie 交给回调（由 CLI 写入加密凭据仓库）。

状态机保证同一时刻只展示一个二维码：一张二维码超时会自动重新生成并递增
``generation``，页面据此刷新图片；一个账号完成/失败后自动切到下一个账号。
"""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

import httpx

from steam_manager.auth.web_login import AuthTokens, QrChallenge, SteamWebLogin

logger = logging.getLogger(__name__)

_LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Steam 商店 Cookie 扫码授权</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 32px 16px; background: #1b2838; color: #c7d5e0;
         font-family: "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif; }
  .wrap { max-width: 720px; margin: 0 auto; }
  h1 { margin: 0 0 6px; font-size: 24px; color: #ffffff; }
  .sub { margin: 0 0 22px; color: #8f98a0; font-size: 14px; line-height: 1.6; }
  .card { background: #16202d; border: 1px solid #2a3f5a; border-radius: 10px; padding: 20px; margin-bottom: 18px; }
  .qr-box { display: flex; gap: 24px; align-items: center; flex-wrap: wrap; }
  .qr-frame { background: #ffffff; padding: 10px; border-radius: 8px; width: 236px; height: 236px;
              display: flex; align-items: center; justify-content: center; }
  .qr-frame img { width: 216px; height: 216px; image-rendering: pixelated; }
  .qr-meta { flex: 1; min-width: 220px; }
  .qr-meta .who { font-size: 18px; color: #ffffff; margin-bottom: 8px; }
  .qr-meta .tip { font-size: 13px; color: #8f98a0; line-height: 1.8; }
  .badge { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; margin-right: 6px; }
  .badge.wait { background: #2b5c8a; color: #d6e9ff; }
  .badge.done { background: #1f4d2e; color: #a8e6b8; }
  .badge.failed { background: #5b1f24; color: #ffb4b4; }
  .badge.pending { background: #333b45; color: #aab4bf; }
  ul { list-style: none; margin: 0; padding: 0; }
  li { display: flex; align-items: center; justify-content: space-between; gap: 12px;
       padding: 9px 4px; border-bottom: 1px solid #223247; font-size: 14px; }
  li:last-child { border-bottom: none; }
  .name { color: #e5edf5; }
  .sid { color: #6b7885; font-size: 12px; margin-left: 8px; }
  .msg { color: #8f98a0; font-size: 12px; text-align: right; }
  .done-banner { display: none; background: #1f4d2e; border: 1px solid #2f7a48; color: #c9f5d6;
                 padding: 14px 18px; border-radius: 8px; margin-bottom: 18px; font-size: 15px; }
  .qr-hidden { display: none !important; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Steam 商店 Cookie 扫码授权</h1>
  <p class="sub">请用对应账号的 <b>Steam 手机令牌</b> 扫描下方二维码并确认登录。确认后程序会自动保存该账号的商店会话 Cookie，并切换到下一个账号；二维码过期会自动刷新。</p>
  <div id="doneBanner" class="done-banner">全部账号已处理完成，可以关闭此页面。</div>
  <div class="card" id="qrCard">
    <div class="qr-box">
      <div class="qr-frame" id="qrFrame"><img id="qrImg" alt="Steam 登录二维码" src=""></div>
      <div class="qr-meta">
        <div class="who" id="who">正在准备二维码…</div>
        <div class="tip" id="tip">首次加载可能需要几秒钟。</div>
      </div>
    </div>
  </div>
  <div class="card">
    <ul id="list"></ul>
  </div>
</div>
<script>
(function () {
  var lastGen = -1;
  var img = document.getElementById("qrImg");
  var frame = document.getElementById("qrFrame");
  var who = document.getElementById("who");
  var tip = document.getElementById("tip");
  var banner = document.getElementById("doneBanner");
  var qrCard = document.getElementById("qrCard");
  var list = document.getElementById("list");

  function badge(status) {
    var span = document.createElement("span");
    span.className = "badge " + (status === "active" ? "wait" : status);
    span.textContent = ({pending: "排队中", active: "等待扫码", done: "已完成", failed: "失败"})[status] || status;
    return span;
  }

  function render(data) {
    list.textContent = "";
    (data.items || []).forEach(function (item) {
      var li = document.createElement("li");
      var left = document.createElement("span");
      var name = document.createElement("span");
      name.className = "name";
      name.textContent = item.label;
      var sid = document.createElement("span");
      sid.className = "sid";
      sid.textContent = item.steam_id64;
      left.appendChild(name); left.appendChild(sid);
      var right = document.createElement("span");
      right.appendChild(badge(item.status));
      var msg = document.createElement("span");
      msg.className = "msg";
      msg.textContent = item.message || "";
      li.appendChild(left); li.appendChild(right); li.appendChild(msg);
      list.appendChild(li);
    });

    if (data.done) {
      banner.style.display = "block";
      qrCard.classList.add("qr-hidden");
      return;
    }
    banner.style.display = "none";
    qrCard.classList.remove("qr-hidden");
    if (data.active_label) {
      who.textContent = "当前账号：" + data.active_label;
      tip.textContent = "打开 Steam 手机令牌 → 点“扫一扫” → 扫描二维码并确认登录。确认后本页会自动切换。";
    } else {
      who.textContent = "正在准备二维码…";
      tip.textContent = "首次加载可能需要几秒钟。";
    }
    if (data.generation !== lastGen) {
      lastGen = data.generation;
      if (data.generation > 0) {
        img.src = "/api/qr.svg?g=" + encodeURIComponent(data.generation);
        frame.style.display = "flex";
      } else {
        frame.style.display = "none";
      }
    }
  }

  function poll() {
    fetch("/api/status", {cache: "no-store"})
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () { /* 服务暂不可达时安静重试 */ })
      .then(function () { setTimeout(poll, 1500); });
  }
  poll();
})();
</script>
</body>
</html>
"""


@dataclass(frozen=True)
class LoginTarget:
    """待授权账号（只含展示与主键信息，不含密钥）。"""

    account_id: int
    label: str
    steam_id64: str


def make_qr_svg(text: str) -> bytes:
    """把文本编码为 SVG 二维码（segno 延迟导入，便于在缺少依赖时给出明确错误）。

    Raises:
        RuntimeError: 未安装 ``segno``。
    """
    try:
        import segno
    except ImportError as exc:  # pragma: no cover - 依赖缺失只在部署环境出现
        raise RuntimeError("缺少二维码依赖 segno，请先执行 pip install -r requirements.txt") from exc
    qr = segno.make(text, error="m")
    buffer = io.BytesIO()
    qr.save(buffer, kind="svg", scale=4, border=0, xmldecl=False, svgclass=None, lineclass=None, dark="#16202d", light="#ffffff")
    return buffer.getvalue()


class QrLoginOrchestrator:
    """按顺序为多个账号创建扫码会话、轮询确认并落盘 Cookie 的状态机。

    Args:
        targets: 待授权账号列表
        login: 扫码登录协议客户端
        on_success: 成功回调（账号目标, 商店 Cookie 字典）；抛错视为该账号失败
        qr_timeout: 单张二维码最长等待秒数，超时后自动重新生成
        max_poll_errors: 连续轮询失败次数达到上限后放弃当前二维码并重建
    """

    def __init__(
        self,
        targets: List[LoginTarget],
        login: SteamWebLogin,
        on_success: Callable[[LoginTarget, Dict[str, str]], None],
        *,
        qr_timeout: float = 180.0,
        max_poll_errors: int = 3,
        on_tokens: Optional[Callable[[LoginTarget, AuthTokens], None]] = None,
        include_community: bool = False,
    ) -> None:
        self.targets = list(targets)
        self.login = login
        self.on_success = on_success
        self.on_tokens = on_tokens
        self.include_community = bool(include_community)
        self.qr_timeout = max(0.1, float(qr_timeout))
        self.max_poll_errors = max(1, int(max_poll_errors))
        self._lock = threading.Lock()
        self._items: List[Dict[str, Any]] = [
            {
                "account_id": t.account_id,
                "label": t.label,
                "steam_id64": t.steam_id64,
                "status": "pending",
                "message": "",
            }
            for t in self.targets
        ]
        self._active_index = -1
        self._generation = 0
        self._qr_url: Optional[str] = None
        self._done = False
        self._error: Optional[str] = None
        self._stop = threading.Event()
        self._finished = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ 对外状态
    def snapshot(self) -> Dict[str, Any]:
        """返回可安全暴露给页面的状态快照（不含任何令牌或挑战请求号）。"""
        with self._lock:
            active_label = None
            if 0 <= self._active_index < len(self.targets):
                active_label = self.targets[self._active_index].label
            return {
                "done": self._done,
                "active_label": active_label,
                "generation": self._generation,
                "items": [dict(item) for item in self._items],
            }

    def qr_svg(self) -> Optional[bytes]:
        """当前二维码的 SVG 图像；尚无有效二维码时返回 None。"""
        with self._lock:
            url = self._qr_url
            generation = self._generation
        if not url or generation <= 0:
            return None
        return make_qr_svg(url)

    @property
    def generation(self) -> int:
        """二维码代数（每次新挑战递增）。"""
        with self._lock:
            return self._generation

    @property
    def error(self) -> Optional[str]:
        """不可恢复错误（如二维码编码依赖缺失）。"""
        with self._lock:
            return self._error

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        """在后台线程启动状态机（只可调用一次）。"""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self.run, name="steam-qr-login", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """请求停止（等待中的轮询会在下一次检查时退出）。"""
        self._stop.set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """等待全部账号处理结束；返回是否已完成。"""
        return self._finished.wait(timeout)

    # ------------------------------------------------------------------ 状态机
    def _update_item(self, index: int, **changes: Any) -> None:
        """在锁内更新某个账号条目的状态。"""
        with self._lock:
            self._items[index].update(changes)

    def update_item(self, index: int, **changes: Any) -> None:
        """公开的条目更新接口（供上层在识别出真实账号后回写别名/SteamID）。"""
        self._update_item(index, **changes)

    def run(self) -> None:
        """顺序处理每个账号：生成二维码 → 等待确认 → 换取并保存 Cookie。"""
        try:
            for index, target in enumerate(self.targets):
                if self._stop.is_set():
                    return
                with self._lock:
                    self._active_index = index
                self._update_item(index, status="active", message="等待扫码确认")
                tokens = self._authorize_one(index, target)
                if self._stop.is_set():
                    return
                if tokens is None:
                    with self._lock:
                        detail = str(self._items[index].get("message") or "")
                    if not detail.startswith("创建扫码会话失败"):
                        detail = "未能在有效期内完成扫码授权"
                    self._update_item(index, status="failed", message=detail)
                    continue
                try:
                    if self.on_tokens is not None:
                        self.on_tokens(target, tokens)
                    if self.include_community:
                        cookies = self.login.finalize_web_session(tokens, include_community=True)
                    else:
                        cookies = self.login.finalize_web_session(tokens)
                    self.on_success(target, cookies)
                except Exception as exc:  # noqa: BLE001 - 单个账号失败不阻断其它账号
                    logger.warning("账号 [%s] 授权后换取商店 Cookie 失败：%s", target.label, exc)
                    self._update_item(index, status="failed", message=str(exc)[:160] or type(exc).__name__)
                    continue
                logger.info("账号 [%s] 已通过扫码授权并保存商店 Cookie", target.label)
                self._update_item(index, status="done", message="已保存商店 Cookie")
        except Exception as exc:  # noqa: BLE001 - 防御性兜底，避免页面永远停在等待中
            logger.exception("扫码授权流程异常终止")
            with self._lock:
                self._error = str(exc) or type(exc).__name__
        finally:
            with self._lock:
                self._active_index = -1
                self._qr_url = None
                self._done = True
            self._finished.set()

    def _authorize_one(self, index: int, target: LoginTarget) -> Optional[AuthTokens]:
        """为一个账号循环：新建二维码并轮询，直到确认/停止/超时。"""
        while not self._stop.is_set():
            try:
                challenge = self.login.begin_qr()
            except Exception as exc:  # noqa: BLE001 - 网络/接口错误直接判定该账号失败
                logger.warning("账号 [%s] 创建扫码会话失败：%s", target.label, exc)
                self._update_item(index, message=f"创建扫码会话失败：{str(exc)[:120]}")
                return None
            with self._lock:
                self._qr_url = challenge.challenge_url
                self._generation += 1
                generation = self._generation
            self._update_item(index, message="请用手机令牌扫码并确认")
            tokens = self._poll_until_done(challenge)
            if tokens is not None:
                return tokens
            if self._stop.is_set():
                return None
            with self._lock:
                still_current = self._generation == generation
            if still_current:
                self._update_item(index, message="二维码已过期，正在重新生成…")
        return None

    def _poll_until_done(self, challenge: QrChallenge) -> Optional[AuthTokens]:
        """轮询当前挑战直到得到令牌、超时、连续出错或被停止。"""
        deadline = time.monotonic() + self.qr_timeout
        interval = max(1, min(int(challenge.interval), 10))
        errors = 0
        while not self._stop.is_set() and time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            if self._stop.wait(min(interval, remaining)):
                return None
            if time.monotonic() > deadline:
                break
            try:
                tokens = self.login.poll(challenge)
            except Exception as exc:  # noqa: BLE001 - 轮询失败可重试
                errors += 1
                logger.warning("轮询扫码状态失败（第 %d 次）：%s", errors, exc)
                if errors >= self.max_poll_errors:
                    return None
                continue
            errors = 0
            if tokens is not None:
                return tokens
        return None


# ---------------------------------------------------------------------- 本地网页
class _LoginRequestHandler(BaseHTTPRequestHandler):
    """授权页静态页面与状态接口（仅监听 127.0.0.1）。"""

    server_version = "SteamManagerLogin/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - 基类接口
        """屏蔽默认访问日志，避免 URL 进入 stderr。"""
        logger.debug("login-web: " + fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        """发送带 Content-Length 的响应（HTTP/1.1 长连接必需）。"""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError):  # 页面关闭/刷新导致，忽略
            pass

    def do_GET(self) -> None:  # noqa: N802 - 基类接口
        """路由：/、/api/status、/api/qr.svg、/favicon.ico。"""
        path = self.path.split("?", 1)[0]
        orchestrator: QrLoginOrchestrator = self.server.orchestrator  # type: ignore[attr-defined]
        if path == "/" or path == "/index.html":
            self._send(200, _LOGIN_PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/status":
            body = json.dumps(orchestrator.snapshot(), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
        elif path == "/api/qr.svg":
            try:
                svg = orchestrator.qr_svg()
            except RuntimeError as exc:
                self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
                return
            if svg is None:
                self._send(404, b"no active qr", "text/plain; charset=utf-8")
            else:
                self._send(200, svg, "image/svg+xml; charset=utf-8")
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")


class LoginWebServer:
    """本地授权页服务器封装（ThreadingHTTPServer + 后台线程）。"""

    def __init__(self, orchestrator: QrLoginOrchestrator, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.orchestrator = orchestrator
        self._httpd = ThreadingHTTPServer((host, port), _LoginRequestHandler)
        self._httpd.daemon_threads = True
        self._httpd.orchestrator = orchestrator  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="steam-login-http", daemon=True)

    @property
    def url(self) -> str:
        """授权页地址（端口为 0 时返回实际分配的端口）。"""
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}/"

    def start(self) -> "LoginWebServer":
        """启动服务线程并返回自身。"""
        self._thread.start()
        return self

    def close(self) -> None:
        """关闭服务并释放端口。"""
        try:
            self._httpd.shutdown()
        finally:
            self._httpd.server_close()


def create_login_web_server(orchestrator: QrLoginOrchestrator, host: str = "127.0.0.1", port: int = 0) -> LoginWebServer:
    """创建（但不启动）授权页服务器；``port=0`` 表示自动分配端口。"""
    return LoginWebServer(orchestrator, host=host, port=port)


def build_login_http_client(proxy: Optional[str] = None, timeout: float = 20.0) -> httpx.Client:
    """创建用于登录流程的 ``httpx.Client``（复用应用的代理配置，禁止自动跟随重定向）。"""
    return httpx.Client(proxy=proxy or None, timeout=timeout, follow_redirects=False)
