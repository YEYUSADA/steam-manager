/* 注入到经本地商店网关代理后的 Steam 商店页面中：
 * 1. 通知外层界面当前真实商店地址与标题（postMessage），用于同步地址栏、比价侧栏；
 * 2. 站内链接改写为本地同源网关地址（iframe 内正常导航 / 由页面自身路由接管）；
 *    登录、购物车、账户、社区等外部链接用新标签页打开真实 Steam 页面；
 * 3. 表单提交：GET 走本地网关；POST 改为提交到本地同源地址（由网关转发给 Steam）。
 */
(function () {
  'use strict';

  var STORE_ORIGIN = 'https://store.steampowered.com';
  var NEW_TAB_PATHS = /\/(login|logout|join|checkout|cart|account|support|chat|discussions|workshop|curator|about)\b/i;

  function currentRealUrl() {
    return STORE_ORIGIN + location.pathname + location.search + location.hash;
  }

  function parseUrl(href, base) {
    try {
      return new URL(href, base || document.baseURI || location.href);
    } catch (err) {
      return null;
    }
  }

  function isStoreHost(hostname) {
    var host = String(hostname || '').toLowerCase();
    return host === 'store.steampowered.com' || host === location.hostname;
  }

  // 真实路径（去掉本地网关 origin），本地同源地址也视作商店路径
  function realPathOf(abs) {
    return abs.pathname + abs.search + abs.hash;
  }

  // ---------------------------------------------------------------- 通知外层界面
  var lastSent = '';
  function notifyParent() {
    if (window.parent === window) return;
    var real = currentRealUrl();
    var fingerprint = real + '|' + (document.title || '');
    if (fingerprint === lastSent) return;
    lastSent = fingerprint;
    try {
      window.parent.postMessage(
        { type: 'steam-store', url: real, title: document.title || '' },
        '*'
      );
    } catch (err) { /* 忽略 */ }
  }

  notifyParent();
  window.addEventListener('load', notifyParent);
  window.addEventListener('popstate', function () { setTimeout(notifyParent, 0); });
  window.addEventListener('hashchange', function () { setTimeout(notifyParent, 0); });
  // 页面内单页路由（history.pushState / replaceState）不会触发事件：轮询同步
  setInterval(notifyParent, 400);

  // ---------------------------------------------------------------- 链接点击
  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    var node = event.target;
    var anchor = node && node.closest ? node.closest('a[href]') : null;
    if (!anchor || anchor.hasAttribute('download')) return;
    var href = anchor.getAttribute('href');
    if (!href || href.charAt(0) === '#' || /^(javascript|mailto|tel):/i.test(href)) return;
    var abs = parseUrl(href);
    if (!abs || (abs.protocol !== 'http:' && abs.protocol !== 'https:')) return;
    var storeHost = isStoreHost(abs.hostname);

    if (!storeHost) {
      // 站外链接（社区、客服、媒体等）：新标签页打开，当前嵌入页保持商店
      event.preventDefault();
      event.stopPropagation();
      window.open(abs.href, '_blank', 'noopener');
      return;
    }

    var realPath = realPathOf(abs);
    var target = (anchor.getAttribute('target') || '').toLowerCase();
    if ((target && target !== '_self') || NEW_TAB_PATHS.test(abs.pathname)) {
      // 登录/购物车/账户等需要真实 Steam 页面：新标签页打开真实地址
      event.preventDefault();
      event.stopPropagation();
      window.open(STORE_ORIGIN + realPath, '_blank', 'noopener');
      return;
    }
    // 站内链接：把 href 改写为本地同源地址（不阻止默认行为与页面自身的路由处理）。
    // 若页面脚本用 pushState 接管（默认被 preventDefault），则走单页路由；否则浏览器按本地地址导航。
    anchor.setAttribute('href', location.origin + realPath);
  }, false);

  // ---------------------------------------------------------------- 表单提交
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form || !form.tagName || form.tagName.toLowerCase() !== 'form') return;
    var method = (form.getAttribute('method') || 'get').toLowerCase();
    var action = form.getAttribute('action') || '';
    var abs = parseUrl(action || location.href);
    if (!abs || !isStoreHost(abs.hostname)) return;
    if (method === 'get') {
      event.preventDefault();
      event.stopPropagation();
      var url = new URL(abs.href);
      var data = new FormData(form);
      data.forEach(function (value, key) {
        if (typeof value === 'string') url.searchParams.set(key, value);
      });
      lastSent = '';
      window.location.href = location.origin + url.pathname + url.search + url.hash;
      return;
    }
    // POST 表单（如年龄验证）：改为提交到本地同源网关地址，由网关转发给 Steam 并返回改写后的页面
    form.setAttribute('action', location.origin + abs.pathname + abs.search);
  }, true);

  // 暴露标记给调试/测试使用
  window.__steamStoreEmbedded = true;
})();
