/* steam游戏管家 · Steam Web UI 风格本地控制台（无外部依赖） */
(function () {
  'use strict';

  var PALETTE = ['#66c0f4', '#a4d007', '#e5b567', '#e0625a', '#c084fc', '#4dd4ac', '#f472b6', '#60a5fa', '#fb923c'];
  var BASE_SYMBOLS = {
    CNY: '¥', USD: '$', EUR: '€', GBP: '£', JPY: '¥', KRW: '₩', RUB: '₽', TRY: '₺',
    HKD: 'HK$', TWD: 'NT$', BRL: 'R$', INR: '₹', IDR: 'Rp', MYR: 'RM', PHP: '₱',
    THB: '฿', VND: '₫', MXN: 'MX$', AUD: 'A$', CAD: 'C$', SGD: 'S$'
  };

  var state = {
    page: 'home',
    data: {},
    jobsData: { jobs: [], active: null, summary: {} },
    jobsPoll: null,
    selectedJobId: null,
    modalOnClose: null,
    loginPoll: null,
    loginStatus: null,
    passLoginPoll: null,
    loginTab: 'qr',
    loginPreselected: [],
    store: { gatewayOrigin: '', url: '', appid: null, pageTitle: '', compare: null, compareLoading: false, compareRefreshing: false, compareError: '', pyLoading: false, history: [], histIndex: 0 },
    filters: {
      wishlist: { q: '', sort: 'default', onlyActions: false },
      library: { q: '', account: '', mode: 'all', sort: 'name' }
    }
  };

  var PAGE_TITLES = {
    home: '首页', wishlist: '愿望单汇总', library: '游戏库', store: 'Steam 商店',
    accounts: '账号', jobs: '任务队列', rates: '汇率', settings: '设置'
  };

  function $(sel) { return document.querySelector(sel); }
  function $$(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }

  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }

  var SEARCH_ICON = '<svg class="search-icon" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-3.6-3.6"></path></svg>';

  function accountColor(label) {
    var text = String(label || '');
    var hash = 0;
    for (var i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) >>> 0;
    return PALETTE[hash % PALETTE.length];
  }

  function fmtTime(value) { return value ? String(value) : '-'; }
  function baseCurrency() {
    var d = state.data.home || state.data.wishlist || state.data.rates || state.data.config || {};
    return (d.base || (d.rates && d.rates.base) || (d.exchange && d.exchange.base_currency) || 'CNY').toUpperCase();
  }
  function baseSym() {
    var code = baseCurrency();
    return BASE_SYMBOLS[code] || (code + ' ');
  }
  function fmtBase(value) {
    return value === null || value === undefined ? '—' : baseSym() + Number(value).toFixed(2);
  }

  function statusText(status) {
    return ({ running: '执行中', queued: '排队中', cancelling: '正在终止', success: '已完成', failed: '失败', cancelled: '已终止' })[status] || status;
  }

  function actionLabel(action) {
    if (action === 'add') return '<span class="chip green">添加</span>';
    if (action === 'remove') return '<span class="chip yellow">移除</span>';
    return esc(action);
  }

  function resultLabel(result) {
    if (result === 'success') return '<span class="chip green">成功</span>';
    if (result === 'auth_error') return '<span class="chip red">会话失效</span>';
    if (result === 'failed') return '<span class="chip red">失败</span>';
    return esc(result);
  }

  async function api(path, options) {
    options = options || {};
    var method = options.method || 'GET';
    var timeoutMs = options.timeoutMs || 20000;
    var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    var init = { method: method, headers: {} };
    if (options.body !== undefined && options.body !== null) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body);
    }
    if (controller) init.signal = controller.signal;
    var timer = controller ? setTimeout(function () { controller.abort(); }, timeoutMs) : null;
    var resp;
    try { resp = await fetch(path, init); }
    catch (err) {
      if (timer) clearTimeout(timer);
      if (err && err.name === 'AbortError') {
        var te = new Error('请求本地服务超时（' + Math.round(timeoutMs / 1000) + ' 秒）：服务可能卡住、端口被占用，或浏览器/代理拦截了 127.0.0.1');
        te.code = 'timeout';
        throw te;
      }
      var ne = new Error('无法连接本地服务：' + ((err && err.message) || err) + '（请确认 cmd 窗口仍在运行；若一直“连接中”请把 127.0.0.1、localhost 加入代理绕过列表）');
      ne.code = 'network';
      throw ne;
    }
    if (timer) clearTimeout(timer);
    var text = await resp.text();
    var data = null;
    if (text) {
      try { data = JSON.parse(text); } catch (e) { data = { error: text.slice(0, 400) }; }
    }
    if (!resp.ok) {
      var msg = (data && data.error) || ('请求失败（HTTP ' + resp.status + '）');
      if (resp.status === 502 || resp.status === 504) {
        msg += '（HTTP ' + resp.status + '：请求疑似被系统/浏览器代理拦截，请将 127.0.0.1 与 localhost 加入代理绕过列表）';
      }
      var error = new Error(msg);
      error.status = resp.status;
      error.code = (resp.status === 502 || resp.status === 504) ? 'proxy' : 'http';
      throw error;
    }
    return data || {};
  }

  /* ------------------------------------------------------------ Toast / Modal（弹窗均可随时关闭） */
  function toast(message, kind) {
    kind = kind || 'info';
    var box = document.getElementById('toasts');
    var el = document.createElement('div');
    el.className = 'toast ' + kind;
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () {
      el.style.opacity = '0';
      el.style.transition = 'opacity 0.25s ease';
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 280);
    }, kind === 'error' ? 6500 : 4200);
  }

  function openModal(html, options) {
    options = options || {};
    var root = document.getElementById('modalRoot');
    root.innerHTML = '<div class="modal ' + (options.narrow ? 'narrow ' : '') + (options.wide ? 'wide ' : '') + '">' + html + '</div>';
    root.classList.remove('hidden');
    state.modalOnClose = options.onClose || null;
    $$('#modalRoot [data-close]').forEach(function (btn) {
      btn.addEventListener('click', function () { closeModal(); });
    });
    root.onclick = function (event) { if (event.target === root) closeModal(); };
  }

  function closeModal() {
    var root = document.getElementById('modalRoot');
    root.classList.add('hidden');
    root.innerHTML = '';
    root.onclick = null;
    var cb = state.modalOnClose;
    state.modalOnClose = null;
    if (cb) { try { cb(); } catch (e) { /* ignore */ } }
  }

  function confirmDialog(options) {
    return new Promise(function (resolve) {
      var requireYes = !!options.requireYes;
      var yesHtml = requireYes
        ? '<div class="field" style="margin-top:14px"><label>请输入 YES 确认（防止误操作）</label><input class="input" id="confirmYesInput" placeholder="YES" autocomplete="off"></div>'
        : '';
      openModal(
        '<div class="modal-head"><h3 class="modal-title">' + esc(options.title || '确认') + '</h3><button class="modal-close" data-close>×</button></div>' +
        '<div class="modal-body"><div style="line-height:1.9;color:#c7d5e0">' + (options.message || '') + '</div>' + yesHtml + '</div>' +
        '<div class="modal-foot"><button class="btn ghost" id="confirmCancel">取消</button><button class="btn ' + (options.danger ? 'danger' : 'primary') + '" id="confirmOk">' + esc(options.confirmText || '确认') + '</button></div>',
        { narrow: true }
      );
      var root = document.getElementById('modalRoot');
      var finished = false;
      function finish(value) {
        if (finished) return;
        finished = true;
        state.modalOnClose = null;
        root.classList.add('hidden');
        root.innerHTML = '';
        root.onclick = null;
        resolve(value);
      }
      root.querySelectorAll('[data-close]').forEach(function (b) { b.addEventListener('click', function () { finish(false); }); });
      root.onclick = function (e) { if (e.target === root) finish(false); };
      document.getElementById('confirmCancel').addEventListener('click', function () { finish(false); });
      document.getElementById('confirmOk').addEventListener('click', function () {
        if (requireYes) {
          var input = document.getElementById('confirmYesInput');
          if (!input || input.value.trim().toUpperCase() !== 'YES') { toast('请输入 YES 后再确认', 'warn'); return; }
        }
        finish(true);
      });
    });
  }

  /* ------------------------------------------------------------ 图片（失败自动带 refresh 重试一次） */
  window.__imgError = function (img) {
    var refreshed = img.dataset.refreshTried === '1';
    if (!refreshed && img.src.indexOf('?refresh=1') < 0) {
      img.dataset.refreshTried = '1';
      var base = img.src.split('?')[0];
      img.dataset.fallbacks = base + '?refresh=1|' + (img.dataset.fallbacks || '');
      img.dataset.fallbacks = img.dataset.fallbacks.replace('||', '|');
    }
    var list = (img.dataset.fallbacks || '').split('|').filter(Boolean);
    if (list.length) {
      img.dataset.fallbacks = list.slice(1).join('|');
      img.src = list[0];
      return;
    }
    img.style.display = 'none';
    var wrap = img.closest('.img-wrap');
    if (wrap) {
      var ph = wrap.querySelector('.img-fallback');
      if (ph) ph.classList.add('show');
    }
  };

  var FALLBACK_CHAIN = {
    header: ['capsule_big', 'capsule', 'library_hero', 'library'],
    capsule_big: ['header', 'library_hero', 'library'],
    capsule: ['header', 'capsule_big'],
    library: ['capsule_big', 'header', 'library_hero'],
    library_hero: ['capsule_big', 'header', 'library'],
    logo: []
  };

  function gameImg(appid, type, alt, extraClass) {
    var chain = FALLBACK_CHAIN[type] || [];
    var fallbacks = chain.map(function (t) { return '/api/image/' + appid + '/' + t; }).join('|');
    var initial = esc((alt || '?').slice(0, 1).toUpperCase());
    return '<div class="img-wrap ' + (extraClass || '') + '">' +
      '<img src="/api/image/' + appid + '/' + type + '" data-fallbacks="' + fallbacks + '" alt="' + esc(alt || '') + '" loading="lazy" onerror="window.__imgError(this)">' +
      '<div class="img-fallback"><span>' + initial + '</span></div></div>';
  }

  /* ------------------------------------------------------------ 任务队列（所有任务入队） */
  function isJobActive(job) {
    return job && (job.status === 'running' || job.status === 'queued' || job.status === 'cancelling' || job.needs_confirm);
  }

  function updateJobIndicators() {
    var jobs = (state.jobsData && state.jobsData.jobs) || [];
    var active = jobs.filter(isJobActive);
    var badge = document.getElementById('navJobsCount');
    if (badge) {
      badge.textContent = String(active.length);
      badge.style.display = active.length ? '' : 'none';
    }
    var pulse = document.getElementById('jobsPulse');
    if (pulse) pulse.classList.toggle('busy', active.length > 0);
    var side = document.getElementById('sideJob');
    if (side) {
      if (active.length) {
        side.textContent = active[0].status === 'queued'
          ? '⏳ 排队中：' + active[0].title
          : (active[0].needs_confirm ? '⚠ 待确认：' + active[0].title : '⏳ 正在执行：' + active[0].title);
        side.classList.remove('hidden');
      } else {
        side.textContent = '';
        side.classList.add('hidden');
      }
    }
  }

  function stopJobsPoll() {
    if (state.jobsPoll) { clearInterval(state.jobsPoll); state.jobsPoll = null; }
  }

  function startJobsPoll() {
    stopJobsPoll();
    state.jobsPoll = setInterval(function () {
      api('/api/jobs').then(function (data) {
        state.jobsData = data;
        updateJobIndicators();
        var jobs = data.jobs || [];
        if (state.selectedJobId && !jobs.some(function (j) { return j.id === state.selectedJobId; })) {
          state.selectedJobId = jobs.length ? jobs[0].id : null;
        }
        if (!state.selectedJobId && jobs.length) state.selectedJobId = jobs[0].id;
        if (document.getElementById('queueList')) renderQueueModal();
        if (state.page === 'jobs' && document.getElementById('queueList')) renderJobsPage();
        else if (state.page === 'home' && state.data.home) renderHome();
        if (!jobs.some(isJobActive)) {
          stopJobsPoll();
          if (state.page) loadPage(state.page, { silent: true });
        }
      }).catch(function () { /* 瞬时错误继续轮询 */ });
    }, 700);
  }

  function jobProgressBar(job) {
    var percent = job.status === 'success' ? 100 : (typeof job.progress === 'number' ? job.progress : 0);
    var cls = (job.status === 'cancelling' || job.status === 'cancelled' || job.status === 'failed') ? ' ' + job.status : '';
    return '<div class="progress-track"><div class="progress-fill' + cls + '" style="width:' + percent + '%"></div></div>';
  }

  function jobCancelBtn(job) {
    if (job.status === 'queued' || job.status === 'running' || job.status === 'cancelling') {
      return '<button class="btn ghost xs" data-cancel-job="' + esc(job.id) + '"' + (job.cancel_requested ? ' disabled' : '') + '>' +
        (job.status === 'queued' ? '取消排队' : (job.cancel_requested ? '终止中…' : '终止任务')) + '</button>';
    }
    return '';
  }

  function jobConfirmBox(job) {
    if (!job.needs_confirm) return '';
    return '<div class="queue-confirm"><b>需要你的确认</b><br>' + esc(job.confirm_message || '是否继续？') +
      '<div><button class="btn primary small" data-confirm-job="' + esc(job.id) + '" data-confirm="1">确认下载</button>' +
      '<button class="btn ghost small" data-confirm-job="' + esc(job.id) + '" data-confirm="0">暂不下载</button></div></div>';
  }

  function renderQueueLogs(job) {
    var log = document.getElementById('queueLog');
    if (!log || !job) return;
    var lines = (job.lines || []).map(function (line) {
      return '<div class="ln ' + esc(line.level) + '"><span class="tm">' + esc(line.time) + '</span><span class="tx">' + esc(line.text) + '</span></div>';
    }).join('');
    log.innerHTML = lines || '<div class="muted">等待日志输出…</div>';
    log.scrollTop = log.scrollHeight;
    var badge = document.getElementById('queueDetailStatus');
    if (badge) { badge.className = 'job-status ' + job.status; badge.textContent = statusText(job.status); }
    var title = document.getElementById('queueDetailTitle');
    if (title) title.textContent = job.title;
    var prog = document.getElementById('queueDetailProgress');
    if (prog) {
      prog.innerHTML = '<div style="display:flex;justify-content:space-between;font-size:11.5px;color:#9fb4c6">' +
        '<span>' + esc(job.progress_text || (job.status === 'queued' ? ('排队第 ' + job.queue_position + ' 位') : '执行进度')) + '</span>' +
        '<span>' + (job.status === 'success' ? 100 : (job.progress || 0)) + '%</span></div>' + jobProgressBar(job);
    }
    var result = document.getElementById('queueDetailResult');
    if (result) {
      if (job.status === 'success') result.innerHTML = '<div class="job-result success">✓ ' + esc((job.result && job.result.message) || '任务已完成') + '</div>';
      else if (job.status === 'failed') result.innerHTML = '<div class="job-result failed">✗ ' + esc(job.error || '任务失败') + ' <button class="btn ghost xs" id="jobDiagBtn" style="margin-left:6px">问题排查 / 诊断</button></div>';
      else if (job.status === 'cancelled') result.innerHTML = '<div class="job-result">任务已终止</div>';
      else result.innerHTML = '';
    }
    var confirmBox = document.getElementById('queueDetailConfirm');
    if (confirmBox) confirmBox.innerHTML = jobConfirmBox(job);
    var cancelBox = document.getElementById('queueDetailCancel');
    if (cancelBox) cancelBox.innerHTML = jobCancelBtn(job);
    var jobDiag = document.getElementById('jobDiagBtn');
    if (jobDiag) jobDiag.onclick = function () { openDiagnosticsModal({ title: '任务失败：' + job.title, summary: job.error || '任务执行失败', job: job }); };
  }

  function queueListHtml(jobs) {
    return jobs.map(function (j) {
      var sel = state.selectedJobId === j.id ? ' selected' : '';
      return '<div class="queue-item' + sel + '" data-job="' + esc(j.id) + '">' +
        '<div class="queue-item-top"><span class="job-status ' + j.status + '">' + statusText(j.status) + '</span>' +
        '<span class="queue-item-title" title="' + esc(j.title) + '">' + esc(j.title) + '</span>' + jobCancelBtn(j) + '</div>' +
        jobProgressBar(j) +
        '<div class="queue-item-meta"><span>' + esc((j.created_at || '').slice(5, 19)) + '</span>' +
        '<span>' + esc(j.progress_text || (j.status === 'queued' ? '排队第 ' + j.queue_position + ' 位' : '')) + '</span>' +
        (j.needs_confirm ? '<span style="color:#f0cfa0">待确认</span>' : '') + '</div></div>';
    }).join('');
  }

  function bindQueueEvents() {
    $$('[data-job]').forEach(function (el) {
      el.addEventListener('click', function (event) {
        if (event.target.closest('button')) return;
        state.selectedJobId = el.dataset.job;
        if (document.getElementById('queueList')) renderQueueModal();
        if (state.page === 'jobs' && document.getElementById('queueList')) renderJobsPage();
      });
    });
    $$('[data-cancel-job]').forEach(function (btn) {
      btn.addEventListener('click', function (event) {
        event.stopPropagation();
        api('/api/jobs/' + encodeURIComponent(btn.dataset.cancelJob) + '/cancel', { method: 'POST', body: {} })
          .then(function () { toast('已发送终止指令', 'info'); refreshJobs(); })
          .catch(function (err) { toast(err.message, 'error'); });
      });
    });
    $$('[data-confirm-job]').forEach(function (btn) {
      btn.addEventListener('click', function (event) {
        event.stopPropagation();
        api('/api/jobs/' + encodeURIComponent(btn.dataset.confirmJob) + '/confirm', {
          method: 'POST', body: { confirm: btn.dataset.confirm === '1' }
        }).then(function () { refreshJobs(); }).catch(function (err) { toast(err.message, 'error'); });
      });
    });
  }

  function refreshJobs() {
    return api('/api/jobs').then(function (data) {
      state.jobsData = data;
      var jobs = data.jobs || [];
      if (!state.selectedJobId || !jobs.some(function (j) { return j.id === state.selectedJobId; })) {
        state.selectedJobId = jobs.length ? jobs[0].id : null;
      }
      updateJobIndicators();
      return data;
    });
  }

  function openQueueModal() {
    refreshJobs().then(function () {
      openModal(
        '<div class="modal-head"><h3 class="modal-title">任务队列</h3>' +
        '<span class="muted small">可随时关闭弹窗，任务继续在后台运行；点击左侧查看实时日志与进度</span>' +
        '<button class="modal-close" data-close>×</button></div>' +
        '<div class="modal-body"><div class="queue-grid">' +
        '<div><div class="queue-list" id="queueList"></div></div>' +
        '<div><div class="queue-detail-head"><b id="queueDetailTitle" style="color:#fff;font-size:14px">任务详情</b>' +
        '<span class="job-status" id="queueDetailStatus">-</span><span id="queueDetailCancel"></span></div>' +
        '<div id="queueDetailProgress" style="margin-bottom:10px"></div>' +
        '<div id="queueDetailConfirm"></div>' +
        '<div class="job-log" id="queueLog"></div><div id="queueDetailResult"></div></div>' +
        '</div></div>' +
        '<div class="modal-foot"><button class="btn ghost" id="queueOpenPage">打开完整任务队列页</button><button class="btn primary" data-close>关闭</button></div>',
        { wide: true }
      );
      renderQueueModal();
      document.getElementById('queueOpenPage').onclick = function () { closeModal(); location.hash = 'jobs'; };
      startJobsPoll();
    }).catch(function (err) { toast(err.message, 'error'); });
  }

  function renderQueueModal() {
    var list = document.getElementById('queueList');
    if (!list) return;
    var jobs = (state.jobsData && state.jobsData.jobs) || [];
    list.innerHTML = jobs.length ? queueListHtml(jobs) : '<div class="muted" style="padding:16px">暂无任务记录</div>';
    var job = jobs.find(function (j) { return j.id === state.selectedJobId; }) || jobs[0];
    renderQueueLogs(job);
    bindQueueEvents();
  }

  function renderJobsPage() {
    var jobs = (state.jobsData && state.jobsData.jobs) || [];
    var summary = (state.jobsData && state.jobsData.summary) || {};
    document.getElementById('topActions').innerHTML =
      '<button class="btn ghost" id="jobsRefresh">刷新</button>';
    document.getElementById('jobsRefresh').onclick = function () { refreshJobs().then(function () { renderJobsPage(); }); };
    document.getElementById('pageSub').textContent = '共 ' + (summary.total || jobs.length) + ' 个任务 · 执行中 ' + (summary.running || 0) + ' · 排队 ' + (summary.queued || 0);
    var job = jobs.find(function (j) { return j.id === state.selectedJobId; }) || jobs[0];
    document.getElementById('page').innerHTML =
      '<div class="queue-summary">' +
      '<span class="chip blue">执行中 ' + (summary.running || 0) + '</span>' +
      '<span class="chip yellow">排队中 ' + (summary.queued || 0) + '</span>' +
      '<span class="chip green">已完成 ' + (summary.success || 0) + '</span>' +
      '<span class="chip red">失败 ' + (summary.failed || 0) + '</span>' +
      '<span class="chip dim">已终止 ' + (summary.cancelled || 0) + '</span></div>' +
      '<div class="queue-grid">' +
      '<div class="card"><div class="card-title">全部任务</div><div class="queue-list" id="queueList">' +
      (jobs.length ? queueListHtml(jobs) : '<div class="muted">暂无任务记录</div>') + '</div></div>' +
      '<div class="card"><div class="queue-detail-head"><b id="queueDetailTitle" style="color:#fff;font-size:15px">任务详情</b>' +
      '<span class="job-status" id="queueDetailStatus">-</span><span id="queueDetailCancel"></span></div>' +
      '<div id="queueDetailProgress" style="margin-bottom:10px"></div>' +
      '<div id="queueDetailConfirm"></div>' +
      '<div class="job-log" id="queueLog"></div><div id="queueDetailResult"></div></div>' +
      '</div>';
    renderQueueLogs(job);
    bindQueueEvents();
    if (jobs.some(isJobActive)) startJobsPoll();
  }

  function runJob(url, body, title) {
    return api(url, { method: 'POST', body: body || {} }).then(function (job) {
      toast('已加入任务队列：' + (job.title || title), 'info');
      return refreshJobs().then(function () {
        state.selectedJobId = job.id;
        updateJobIndicators();
        if (state.page === 'jobs') renderJobsPage();
        else openQueueModal();
        startJobsPoll();
      });
    }).catch(function (err) {
      toast(err.message, err.status === 409 ? 'warn' : 'error');
    });
  }

  function confirmApplyWishlist() {
    confirmDialog({
      title: '执行愿望单增删（会修改 Steam 愿望单）',
      message: '若上次执行存在失败项，本次<b>只重试失败部分</b>（不重复执行已成功操作）；否则若 1 小时内刚完成过「扫描并比价」，将<b>直接使用上次预演计划</b>执行；否则会先重新扫描，再<b>真正调用 Steam 接口</b>：把目标低价区账号缺少的游戏加进愿望单，把非目标账号里的移出；已直接拥有的游戏会从所有愿望单中移除，未实际拥有的 DLC 会保留。<br>执行前会先检测各账号的可操作性，Cookie 已过期的账号会被跳过并提示重新登录。任务将加入任务队列，可随时查看进度与终止，弹窗可关闭。',
      confirmText: '确认执行（修改 Steam）', danger: true, requireYes: true
    }).then(function (ok) {
      if (ok) runJob('/api/jobs/wishlist-apply', {}, '执行愿望单增删');
    });
  }

  /* ------------------------------------------------------------ 导航 / 加载 */
  function setActiveNav(page) {
    $$('#nav .nav-item').forEach(function (a) { a.classList.toggle('active', a.dataset.page === page); });
  }
  function setNavCount(id, value) {
    var el = document.getElementById(id);
    if (!el) return;
    if (value > 0) { el.textContent = String(value); el.style.display = ''; }
    else el.style.display = 'none';
  }
  function updateNavCountsFromData() {
    var wl = null, lib = null;
    if (state.data.home) { wl = state.data.home.wishlist.total; lib = state.data.home.library.total; }
    if (state.page === 'wishlist' && state.data.wishlist) wl = state.data.wishlist.stats.total;
    if (state.page === 'library' && state.data.library) lib = state.data.library.stats.total;
    if (wl !== null) setNavCount('navWishlistCount', wl);
    if (lib !== null) setNavCount('navLibraryCount', lib);
    var pill = document.getElementById('basePill');
    if (pill) pill.textContent = '基准 ' + baseCurrency();
  }

  function renderPage() {
    setActiveNav(state.page);
    var pageEl = document.getElementById('page');
    if (pageEl) pageEl.classList.toggle('store-page', state.page === 'store');
    try {
      if (state.page === 'home' && state.data.home) renderHome();
      else if (state.page === 'wishlist' && state.data.wishlist) renderWishlist();
      else if (state.page === 'library' && state.data.library) renderLibrary();
      else if (state.page === 'store') renderStore();
      else if (state.page === 'accounts' && state.data.accounts) renderAccounts();
      else if (state.page === 'jobs') renderJobsPage();
      else if (state.page === 'rates' && state.data.rates) renderRates();
      else if (state.page === 'settings' && state.data.config) renderSettings();
    } catch (err) {
      document.getElementById('page').innerHTML = '<div class="empty"><h3>页面渲染出错</h3><p>' + esc(err.message) + '</p></div>';
    }
  }

  async function loadPage(page, options) {
    options = options || {};
    page = page || state.page;
    if (!PAGE_TITLES[page]) page = 'home';
    state.page = page;
    setActiveNav(page);
    document.getElementById('pageTitle').textContent = PAGE_TITLES[page];
    document.getElementById('pageSub').textContent = '加载中…';
    var pageEl = document.getElementById('page');
    if (pageEl) pageEl.classList.toggle('store-page', page === 'store');
    if (page === 'store' && options.silent && document.getElementById('storeFrame')) {
      document.getElementById('pageSub').textContent = '真实 Steam 商店页（免登录浏览）· 进入游戏页自动检索各区价格';
      refreshStoreSide();
      return;
    }
    if (!options.silent) pageEl.innerHTML = '<div class="loading-box"><span class="spinner"></span>正在加载…</div>';
    try {
      if (page === 'home') {
        state.data.home = await api('/api/home');
        await refreshJobs();
      } else if (page === 'wishlist') state.data.wishlist = await api('/api/wishlist');
      else if (page === 'library') state.data.library = await api('/api/library');
      else if (page === 'accounts') {
        state.data.accounts = await api('/api/accounts');
        var scAuto = state.data.accounts.session_check || {};
        if (!scAuto.running && scAuto.date !== scAuto.today) triggerSessionCheck(false, true);
      }
      else if (page === 'jobs') await refreshJobs();
      else if (page === 'rates') state.data.rates = await api('/api/rates');
      else if (page === 'settings') state.data.config = await api('/api/config');
      else if (page === 'store') {
        if (!state.data.accounts) { try { state.data.accounts = await api('/api/accounts'); } catch (e) { /* ignore */ } }
        if (!state.data.config) { try { state.data.config = await api('/api/config'); } catch (e) { /* ignore */ } }
      }
      renderPage();
      updateNavCountsFromData();
    } catch (err) {
      var isConn = err.code === 'timeout' || err.code === 'network' || err.code === 'proxy' || err.status >= 500;
      document.getElementById('page').innerHTML = '<div class="empty"><h3>' + (isConn ? '无法连接本地服务' : '加载失败') + '</h3><p>' + esc(err.message) + '</p>' +
        '<button class="btn primary" id="retryLoad">重试</button> ' + (isConn ? '<button class="btn ghost" id="loadDiag">查看诊断</button>' : '') + '</div>';
      var btn = document.getElementById('retryLoad');
      if (btn) btn.onclick = function () { loadPage(page); };
      var loadDiagBtn = document.getElementById('loadDiag');
      if (loadDiagBtn) loadDiagBtn.onclick = function () { openDiagnosticsModal({ title: '页面加载失败', summary: err.message }); };
      document.getElementById('pageSub').textContent = '';
      if (isConn && !state.diagAutoShown) {
        state.diagAutoShown = true;
        openDiagnosticsModal({ title: '本地服务连接异常', summary: err.message });
      }
    }
  }

  /* ------------------------------------------------------------ 首页（任务队列模块） */
  function renderHome() {
    var d = state.data.home;
    var jobs = (state.jobsData && state.jobsData.jobs) || [];
    var summary = (state.jobsData && state.jobsData.summary) || {};
    var wl = d.wishlist, lib = d.library, acc = d.accounts, rates = d.rates;
    var rateText = rates.today_ready ? '今日汇率已就绪' : (rates.rows.length ? '部分使用历史缓存' : '尚未获取');
    var rateDetail = rates.rows.filter(function (r) { return !r.is_base; }).map(function (r) {
      return esc(r.currency) + ' ' + Number(r.rate).toFixed(4);
    }).slice(0, 4).join(' · ');

    document.getElementById('topActions').innerHTML = '<button class="btn ghost" id="homeRefresh">刷新</button>';
    document.getElementById('homeRefresh').onclick = function () { loadPage('home'); };

    var auditRows = (d.audit || []).map(function (e) {
      return '<tr><td class="mono">' + esc(e.created_at) + '</td><td>' + esc(e.account_label || '-') + '</td><td>' + actionLabel(e.action) + '</td><td class="mono">' + e.appid + '</td><td>' + resultLabel(e.result) + '</td><td class="muted">' + esc(e.detail) + '</td></tr>';
    }).join('');
    var activeJobs = jobs.filter(isJobActive);
    var jobItems = jobs.slice(0, 6).map(function (j) {
      return '<div class="job-item" data-job="' + esc(j.id) + '"><span class="job-status ' + j.status + '">' + statusText(j.status) + '</span>' +
        '<span class="jt">' + esc(j.title) + '</span><span class="jm">' + esc((j.created_at || '').slice(5, 16)) + '</span></div>';
    }).join('');
    var queueCard =
      '<div class="card"><div class="card-title">任务队列 <span class="muted small">（所有任务统一入队，可随时查看进度与终止）</span>' +
      '<button class="btn ghost xs" id="homeJobsOpen" style="margin-left:auto">打开任务队列 →</button></div>' +
      '<div class="wl-summary">' +
      '<span class="chip blue">执行中 ' + (summary.running || 0) + '</span>' +
      '<span class="chip yellow">排队中 ' + (summary.queued || 0) + '</span>' +
      '<span class="chip green">已完成 ' + (summary.success || 0) + '</span>' +
      '<span class="chip red">失败 ' + (summary.failed || 0) + '</span>' +
      '<span class="chip dim">已终止 ' + (summary.cancelled || 0) + '</span></div>' +
      (activeJobs.length
        ? '<div style="margin-bottom:10px">' + activeJobs.slice(0, 2).map(function (j) {
            return '<div style="margin-bottom:7px"><div class="small" style="display:flex;justify-content:space-between;color:#dbe8f3">' +
              '<span>' + esc(j.title) + '</span><span>' + (j.status === 'queued' ? '排队第 ' + j.queue_position + ' 位' : (j.progress || 0) + '%') + '</span></div>' + jobProgressBar(j) + '</div>';
          }).join('') + '</div>'
        : '') +
      (jobItems ? '<div class="job-list">' + jobItems + '</div>' : '<div class="muted">还没有任务记录，点击上方快捷操作开始。</div>') + '</div>';

    var html = '' +
      '<div class="home-hero">' +
      '<h1>steam游戏管家</h1>' +
      '<p>多地区愿望单比价与自动调度 · 多账号游戏库（含 Steam 家庭共享）与一键启动 · 内嵌真实 Steam 商店并自动检索各区价格。界面只在本机运行，所有账号与凭据加密保存在本机数据目录。</p>' +
      '<div class="hero-actions">' +
      '<button class="btn primary" id="heroScan">扫描愿望单并比价（预览）</button>' +
      '<button class="btn warn" id="heroApply">执行愿望单增删</button>' +
      '<button class="btn" id="heroLibScan">扫描游戏库</button>' +
      '<button class="btn ghost" id="heroRates">刷新汇率</button>' +
      '</div></div>' +
      '<div class="stat-grid">' +
      '<div class="stat-card"><div class="stat-label">启用账号</div><div class="stat-value">' + acc.enabled + '<span class="unit">/ ' + acc.total + ' 个</span></div><div class="stat-foot"><span class="sf-dot ' + (acc.with_cookie === acc.enabled && acc.enabled > 0 ? 'ok' : 'warn') + '"></span>' + acc.with_cookie + ' 个已配置商店 Cookie</div></div>' +
      '<div class="stat-card"><div class="stat-label">愿望单汇总</div><div class="stat-value">' + wl.total + '<span class="unit">款游戏</span></div><div class="stat-foot"><span class="sf-dot ok"></span>待添加 ' + wl.adds + '<span class="sf-sep"></span><span class="sf-dot warn"></span>待移除 ' + wl.removes + '</div></div>' +
      '<div class="stat-card"><div class="stat-label">游戏库</div><div class="stat-value">' + lib.total + '<span class="unit">款游戏</span></div><div class="stat-foot"><span class="sf-dot ok"></span>直接拥有 ' + lib.direct_games + '<span class="sf-sep"></span><span class="sf-dot info"></span>家庭共享 ' + lib.family_only_games + '</div></div>' +
      '<div class="stat-card"><div class="stat-label">汇率（基准 ' + esc(rates.base) + '）</div><div class="stat-value stat-text">' + esc(rateText) + '</div><div class="stat-foot">' + esc(rateDetail || '暂无数据') + '</div></div>' +
      '</div>' +
      '<div class="two-col">' + queueCard +
      '<div class="card"><div class="card-title">最近愿望单操作</div>' + (auditRows ? '<table class="table"><thead><tr><th>时间</th><th>账号</th><th>动作</th><th>游戏</th><th>结果</th><th>详情</th></tr></thead><tbody>' + auditRows + '</tbody></table>' : '<div class="muted">暂无审计记录</div>') + '</div>' +
      '</div>';

    document.getElementById('page').innerHTML = html;
    document.getElementById('pageSub').textContent = '版本 ' + d.version + ' · 数据更新于 ' + fmtTime(d.generated_at);
    document.getElementById('versionLabel').textContent = 'v' + d.version + ' · 本地控制台';
    document.getElementById('heroScan').onclick = function () { runJob('/api/jobs/wishlist-scan', {}, '扫描愿望单并比价'); };
    document.getElementById('heroApply').onclick = confirmApplyWishlist;
    document.getElementById('heroLibScan').onclick = function () { runJob('/api/jobs/library-scan', {}, '扫描游戏库'); };
    document.getElementById('heroRates').onclick = function () { runJob('/api/jobs/rates-refresh', {}, '刷新汇率'); };
    document.getElementById('homeJobsOpen').onclick = function () { location.hash = 'jobs'; };
    $$('.job-item').forEach(function (el) { el.onclick = function () { state.selectedJobId = el.dataset.job; openQueueModal(); }; });
    if (jobs.some(isJobActive)) startJobsPoll();
  }

  /* ------------------------------------------------------------ 愿望单 */
  function priceChipHtml(offer) {
    var cls = ['price-chip'];
    if (offer.is_lowest) cls.push('lowest');
    if (offer.is_target) cls.push('target');
    if (!offer.available || offer.price_missing) cls.push('unavailable');
    var tags = [];
    if (offer.is_lowest) tags.push('<span class="pc-tag lowest">最低</span>');
    if (offer.is_target) tags.push('<span class="pc-tag target">目标</span>');
    if (offer.in_wishlist) tags.push('<span class="pc-tag inwl">已加愿望单</span>');
    var priceLine;
    if (!offer.available) priceLine = '<span class="local" style="color:#ffb1ab">锁区/不可售</span>';
    else if (offer.price_missing) priceLine = '<span class="local" style="color:#ffb1ab">汇率缺失</span>';
    else if (offer.price_minor === 0) priceLine = '<span class="local" style="color:#c8ee62">免费</span><span class="cny">≈ ' + baseSym() + '0.00</span>';
    else priceLine = '<span class="local">' + esc(offer.local_price || '-') + '</span><span class="cny">≈ ' + fmtBase(offer.price_cny) + '</span>';
    return '<div class="' + cls.join(' ') + '">' +
      '<div class="pc-top"><span class="dot" style="background:' + accountColor(offer.account_label) + '"></span><span class="who">' + esc(offer.account_label) + '</span><span class="cc">' + esc((offer.country || '').toUpperCase() || '-') + (offer.currency ? ' · ' + esc(offer.currency) : '') + '</span></div>' +
      '<div class="pc-price">' + priceLine + '</div>' +
      (tags.length ? '<div class="pc-tags">' + tags.join('') + '</div>' : '') + '</div>';
  }

  // SteamPY discount 字段是“折后占比”（0.64 = 6.4 折），不是百分比
  function pyDiscountText(discount) {
    if (discount === null || discount === undefined) return '';
    var n = Number(discount);
    if (!(n > 0) || !isFinite(n)) return '';
    return (Math.round(n * 100) / 10).toFixed(1).replace(/\.0$/, '') + ' 折';
  }

  function pyQuotesHtml(py, compact) {
    if (!py || !py.quotes || !py.quotes.length) return '';
    var rows = py.quotes.slice(0, 5).map(function (q, i) {
      var d = pyDiscountText(q.discount);
      var stock = (q.stock !== null && q.stock !== undefined) ? '<span class="q-stock" title="库存">×' + q.stock + '</span>' : '';
      return '<div class="py-quote' + (i === 0 ? ' lowest' : '') + '" title="' + esc(q.seller + (q.is_lowest ? '（最低价）' : '') + (d ? ' · ' + d : '')) + '">' +
        '<span class="rank">' + (i + 1) + '</span>' +
        '<span class="seller">' + esc(q.seller) + '</span>' +
        (d ? '<span class="q-discount">' + esc(d) + '</span>' : '') +
        stock +
        '<span class="q-price">¥' + Number(q.price_cny).toFixed(2) + '</span></div>';
    }).join('');
    return '<div class="py-quotes' + (compact ? ' compact' : '') + '"><div class="py-quotes-title"><span>在售 CDK 报价</span>' +
      '<span>最低前 ' + py.quotes.length + ' 名</span></div>' + rows + '</div>';
  }

  // SteamPY 区块（商店侧栏 / 愿望单详情 / 弹窗共用）：有在售 CDK、无在售、未登录、查询中都有明确展示
  function steampyBoxHtml(py, opts) {
    opts = opts || {};
    if (opts.loading) {
      return '<div class="py-box py-box-loading"><div class="py-box-head"><span class="py-brand">SteamPY</span>' +
        '<span class="spinner"></span><span class="py-sub">正在实时查询在售 CDK 报价…</span></div></div>';
    }
    if (!py) {
      return '<div class="py-box py-box-none"><div class="py-box-head"><span class="py-brand">SteamPY</span>' +
        '<span class="py-sub">尚未查询</span></div><div class="py-box-note">点「查 SteamPY」实时查询该游戏在售 CDK 报价。</div></div>';
    }
    var cls = 'py-box' + (py.is_low_key ? ' lowkey' : (py.is_cheaper ? ' cheaper' : '')) + (py.has_cdk ? '' : ' py-box-none');
    var head = '<div class="py-box-head"><span class="py-brand">SteamPY</span>';
    var body = '';
    if (py.has_cdk) {
      head += '<span class="py-big">¥' + Number(py.key_price_cny).toFixed(2) + '</span>' +
        '<span class="py-tags">' +
        (py.is_cheaper && py.discount_pct !== null && py.discount_pct !== undefined ? '<span class="py-off">低 ' + py.discount_pct + '%</span>' : '') +
        (py.is_low_key ? '<span class="py-lowkey-tag">⚡ 低价 Key</span>' : '') + '</span>';
      body += '<div class="py-box-note">在售 CDK 最低价 · 参照价 ' + esc(py.reference_note || '国区实际价格') + ' ' + fmtBase(py.reference_price) +
        (py.is_cheaper && py.discount_pct !== null && py.discount_pct !== undefined ? '（低约 ' + py.discount_pct + '%）' : '（不低于参照价）') + '</div>';
      body += pyQuotesHtml(py, true);
    } else {
      var why;
      if (py.status === 'no_token') why = '未检测到本机 SteamPY 登录态：请先在浏览器登录 steampy.com，再到设置页点「重新检测本地登录态」。';
      else if (py.status === 'auth') why = py.quotes_message || 'SteamPY 登录已失效，请先在浏览器重新登录 steampy.com';
      else if (py.status === 'unlisted') why = py.quotes_message || 'SteamPY 暂未收录该游戏';
      else why = 'SteamPY 当前没有卖家在售 CDK（已实时查询）。';
      head += '<span class="py-sub">暂无在售 CDK 报价</span>';
      body += '<div class="py-box-note">' + esc(why) + '</div>';
    }
    var foot = '<div class="py-box-foot">' +
      (py.url ? '<a class="py-link" href="' + esc(py.url) + '" target="_blank" rel="noopener">SteamPY 页面 ↗</a>' : '') +
      '<span class="py-stamp">' + (py.fetched_at ? '更新于 ' + esc(String(py.fetched_at).slice(5, 16)) : '') + '</span></div>';
    return '<div class="' + cls + '">' + head + body + foot + '</div>';
  }

  function steampyBadgeHtml(game, data) {
    var py = game.steampy;
    var enabled = !data.steampy || data.steampy.enabled !== false;
    if (!enabled || !py) return '';
    if (!py.found) {
      var reason = String(py.quotes_message || py.message || '暂无在售 CDK 报价').replace(/^SteamPY[：:]\s*/, '');
      return '<div class="py-line py-none" title="' + esc(py.message || reason) + '"><span class="py-brand">SteamPY</span><span class="py-sub">' + esc(reason) + '</span></div>';
    }
    var cls = 'py-line' + (py.is_cheaper ? ' cheaper' : '') + (py.is_low_key ? ' lowkey' : '');
    var parts = ['<span class="py-brand">SteamPY</span>'];
    if (py.has_cdk && py.key_price !== null && py.key_price !== undefined) {
      parts.push('<span class="py-price">CDK ' + fmtBase(py.key_price) + '</span>');
    } else {
      parts.push('<span class="py-sub">无在售 CDK</span>');
    }
    if (py.is_cheaper && py.discount_pct !== null && py.discount_pct !== undefined) {
      parts.push('<span class="py-off">低于参照价 ' + py.discount_pct + '%</span>');
    }
    if (py.is_low_key) {
      parts.push('<span class="py-lowkey-tag">⚡ 低价 Key（≤ 参照价 ' + py.threshold_pct + '%）</span>');
    }
    var tip = 'SteamPY 在售 CDK Key 报价（不含代购/市场价）：共检查 ' + (py.options_count || 1) + ' 个购买选项';
    if (py.quotes_count) tip += '，当前在售 ' + py.quotes_count + ' 条';
    if (py.key_price_cny !== null && py.key_price_cny !== undefined) tip += '；最低 CDK ¥' + Number(py.key_price_cny).toFixed(2);
    if (py.fetched_at) tip += '；更新于 ' + py.fetched_at;
    return '<div class="' + cls + '" title="' + esc(tip) + '">' + parts.join('') + '</div>';
  }

  // 查到的 SteamPY 结果同步到内存中已加载的愿望单列表与商店侧栏（同一 AppID）
  function syncSteampyEverywhere(appid, pyData) {
    if (!pyData) return;
    var wl = state.data && state.data.wishlist;
    if (wl && wl.games) {
      wl.games.forEach(function (g) { if (g.appid === appid) g.steampy = pyData; });
    }
    if (state.store && state.store.appid === appid && state.store.compare) {
      state.store.compare.steampy = pyData;
    }
  }

  function querySteampySingle(appid, referencePrice, onDone, onError) {
    api('/api/steampy/query', {
      method: 'POST',
      body: { appid: appid, reference_price: referencePrice === undefined || referencePrice === null ? null : referencePrice },
      timeoutMs: 60000
    }).then(function (res) {
      toast('SteamPY 实时查询完成（AppID ' + appid + (res.steampy && res.steampy.has_cdk ? ' · CDK ¥' + Number(res.steampy.key_price_cny).toFixed(2) : ' · 暂无在售 CDK') + '）', res.steampy && res.steampy.has_cdk ? 'success' : 'info');
      syncSteampyEverywhere(appid, res.steampy);
      if (onDone) onDone(res.steampy);
    }).catch(function (err) {
      toast('SteamPY 查询失败：' + err.message, 'error');
      if (onError) onError(err);
    });
  }

  function wlRowHtml(game, data) {
    var offeredIds = {};
    game.offers.forEach(function (o) { offeredIds[o.account_id] = true; });
    var missing = data.accounts.filter(function (a) { return !offeredIds[a.id]; });
    var offerHtml = game.offers.map(priceChipHtml).join('') + missing.map(function (a) {
      return '<div class="price-chip unavailable"><div class="pc-top"><span class="dot" style="background:' + accountColor(a.label) + '"></span><span class="who">' + esc(a.label) + '</span><span class="cc">' + esc((a.country || '').toUpperCase() || '-') + '</span></div><div class="pc-price"><span class="local" style="color:#8f98a0">未获取报价</span></div></div>';
    }).join('');
    var actionsHtml = game.actions.map(function (a) {
      return '<span class="act-badge ' + (a.action === 'add' ? 'add' : 'remove') + '" title="' + esc(a.reason) + '">' + (a.action === 'add' ? '＋ 添加' : '－ 移除') + ' ' + esc(a.account_label) + (a.price_cny !== null && a.price_cny !== undefined ? ' · ' + fmtBase(a.price_cny) : '') + '</span>';
    }).join('');
    var notesHtml = (game.notes && game.notes.length) ? '<div class="wl-notes">' + game.notes.map(function (n) { return '• ' + esc(n); }).join('<br>') + '</div>' : '';
    var inWlText = game.in_wishlist_accounts.length ? ('已在 ' + game.in_wishlist_accounts.length + ' 个愿望单') : '未加愿望单';
    var py = game.steampy;
    var extraChips = (game.is_owned ? '<span class="chip green" title="直接拥有：' + esc((game.owned_by || []).join('、')) + '">已直接拥有</span>' : '') +
      (game.is_unowned_dlc ? '<span class="chip blue">未拥有 DLC · 已保留</span>' : '') +
      (py && py.found && py.is_low_key ? '<span class="chip gold" title="SteamPY CDK 价 ≤ 参照价（' + esc(py.reference_note || '国区实际价格') + '）× ' + py.threshold_pct + '%">⚡ 低价 Key</span>' : '') +
      (py && py.found && py.is_cheaper && !py.is_low_key ? '<span class="chip green" title="SteamPY 价格低于参照价（' + esc(py.reference_note || '国区实际价格') + '）">SteamPY 更低</span>' : '');
    return '<div class="wl-row" data-appid="' + game.appid + '">' +
      '<div>' + gameImg(game.appid, 'header', game.name, 'wl-media') + '</div>' +
      '<div class="wl-main">' +
      '<div class="wl-head"><h3 class="wl-title">' + esc(game.name) + '</h3>' + (game.name_en ? '<span class="wl-title-en">' + esc(game.name_en) + '</span>' : '') + '<span class="wl-appid">AppID ' + game.appid + '</span>' + '<span class="wl-inwl ' + (game.in_wishlist_accounts.length ? 'on' : '') + '">' + esc(inWlText) + '</span>' + extraChips + (game.actions.length ? '<span class="chip blue">待操作 ' + game.actions.length + '</span>' : '') + '</div>' +
      '<div class="wl-prices">' + offerHtml + '</div>' +
      steampyBadgeHtml(game, data) +
      (actionsHtml ? '<div class="wl-actions-line">' + actionsHtml + '</div>' : '') + notesHtml +
      '</div>' +
      '<div class="wl-side">' +
      '<div class="min-price"><div class="num">' + fmtBase(game.min_price_cny) + '</div><div class="lbl">最低价（' + esc(baseCurrency()) + '）</div></div>' +
      '<div class="wl-side-btns">' +
      '<button class="btn ghost xs" data-py="' + game.appid + '">查 SteamPY</button>' +
      '<a class="btn ghost xs" href="https://store.steampowered.com/app/' + game.appid + '/" target="_blank" rel="noopener">Steam 商店页 ↗</a>' +
      '<button class="btn danger xs" data-remove="' + game.appid + '">从愿望单移除</button>' +
      '</div></div></div>';
  }

  function renderWishlistList() {
    var data = state.data.wishlist;
    var f = state.filters.wishlist;
    var games = data.games.slice();
    var keyword = f.q.trim().toLowerCase();
    if (keyword) games = games.filter(function (g) {
      if (g.name.toLowerCase().indexOf(keyword) >= 0) return true;
      if ((g.name_en || '').toLowerCase().indexOf(keyword) >= 0) return true;
      if (String(g.appid) === keyword) return true;
      return g.offers.some(function (o) { return o.account_label.toLowerCase().indexOf(keyword) >= 0; });
    });
    if (f.onlyActions) games = games.filter(function (g) { return g.actions.length > 0; });
    var sorters = {
      default: function (a, b) { return ((b.actions.length > 0) - (a.actions.length > 0)) || a.name.localeCompare(b.name, 'zh-CN'); },
      price_asc: function (a, b) { return (a.min_price_cny === null ? 1e9 : a.min_price_cny) - (b.min_price_cny === null ? 1e9 : b.min_price_cny); },
      price_desc: function (a, b) { return (b.min_price_cny === null ? -1 : b.min_price_cny) - (a.min_price_cny === null ? -1 : a.min_price_cny); },
      name: function (a, b) { return a.name.localeCompare(b.name, 'zh-CN'); },
      actions: function (a, b) { return b.actions.length - a.actions.length; }
    };
    games.sort(sorters[f.sort] || sorters.default);
    var countEl = document.getElementById('wlCount');
    if (countEl) countEl.textContent = '显示 ' + games.length + ' / ' + data.games.length + ' 款';
    var list = document.getElementById('wlList');
    if (!list) return;
    if (!games.length) {
      if (data.games.length) list.innerHTML = '<div class="empty"><h3>没有符合条件的游戏</h3><p>调整搜索词或取消“只看待操作”。</p></div>';
      else {
        list.innerHTML = '<div class="empty"><h3>愿望单汇总还没有数据</h3><p>先点右上角“扫描并比价”抓取各账号的愿望单与各区价格；<br>也可以去 <b>Steam 商店</b> 页搜索游戏并“加入愿望单”，程序会自动把它加入低价区账号。</p><button class="btn primary" id="wlEmptyScan">扫描并比价</button> <button class="btn ghost" id="wlEmptyStore">去 Steam 商店</button></div>';
        document.getElementById('wlEmptyScan').onclick = function () { runJob('/api/jobs/wishlist-scan', {}, '扫描愿望单并比价'); };
        document.getElementById('wlEmptyStore').onclick = function () { location.hash = 'store'; };
      }
      return;
    }
    list.innerHTML = games.map(function (g) { return wlRowHtml(g, data); }).join('');
    $$('#wlList .wl-row').forEach(function (row) {
      row.addEventListener('click', function (event) {
        if (event.target.closest('button, a')) return;
        var appid = Number(row.dataset.appid);
        var game = data.games.find(function (x) { return x.appid === appid; });
        if (game) openWishlistDetail(game);
      });
    });
    $$('#wlList [data-py]').forEach(function (btn) {
      btn.addEventListener('click', function (event) {
        event.stopPropagation();
        var appid = Number(btn.dataset.py);
        var game = data.games.find(function (x) { return x.appid === appid; });
        var refPrice = (game && game.steampy && game.steampy.reference_price !== null && game.steampy.reference_price !== undefined)
          ? game.steampy.reference_price : (game ? game.min_price_cny : null);
        btn.disabled = true;
        btn.textContent = '查询中…';
        querySteampySingle(appid, refPrice, function (pyData) {
          if (game) game.steampy = pyData;
          renderWishlistList();
        }, function () {
          btn.disabled = false;
          btn.textContent = '查 SteamPY';
        });
      });
    });
    $$('#wlList [data-remove]').forEach(function (btn) {
      btn.addEventListener('click', function (event) {
        event.stopPropagation();
        var appid = Number(btn.dataset.remove);
        var game = data.games.find(function (x) { return x.appid === appid; });
        confirmDialog({
          title: '从愿望单移除',
          message: '确定从所有账号的 Steam 愿望单中移除 <b>' + esc(game ? game.name : appid) + '</b>（AppID ' + appid + '）吗？',
          confirmText: '移除', danger: true
        }).then(function (ok) { if (ok) runJob('/api/jobs/wishlist-remove', { appid: appid }, '从愿望单移除'); });
      });
    });
  }

  function renderWishlist() {
    var data = state.data.wishlist;
    var f = state.filters.wishlist;
    document.getElementById('topActions').innerHTML =
      '<button class="btn primary" id="wlScan">扫描并比价</button>' +
      '<button class="btn warn" id="wlApply">执行增删</button>' +
      '<button class="btn ghost" id="wlRates">刷新汇率</button>' +
      '<button class="btn ghost" id="wlRefresh">刷新</button>';
    document.getElementById('wlScan').onclick = function () { runJob('/api/jobs/wishlist-scan', {}, '扫描愿望单并比价'); };
    document.getElementById('wlApply').onclick = confirmApplyWishlist;
    document.getElementById('wlRates').onclick = function () { runJob('/api/jobs/rates-refresh', {}, '刷新汇率'); };
    document.getElementById('wlRefresh').onclick = function () { loadPage('wishlist'); };
    var accountsHtml = data.accounts.map(function (a) {
      return '<span class="account-chip"><span class="dot" style="background:' + accountColor(a.label) + '"></span>' + esc(a.label) + ' <span class="muted">' + esc((a.country || '').toUpperCase() || '-') + '/' + esc(a.currency || '-') + '</span></span>';
    }).join('');
    var options = [
      ['default', '默认（待操作优先）'], ['price_asc', '最低价从低到高'],
      ['price_desc', '最低价从高到低'], ['name', '名称'], ['actions', '待操作数量']
    ].map(function (pair) {
      return '<option value="' + pair[0] + '"' + (f.sort === pair[0] ? ' selected' : '') + '>' + pair[1] + '</option>';
    }).join('');
    document.getElementById('page').innerHTML =
      '<div class="card" style="padding:13px 18px;margin-bottom:14px">' +
      '<div class="wl-summary">' +
      '<span class="chip blue">共 ' + data.stats.total + ' 款游戏</span>' +
      '<span class="chip green">待添加 ' + data.stats.adds + '</span>' +
      '<span class="chip yellow">待移除 ' + data.stats.removes + '</span>' +
      '<span class="chip">容差 ' + fmtBase(data.tolerance_cny) + '</span>' +
      '<span class="chip dim">上次扫描：' + esc(data.last_scanned || '尚未扫描') + '</span>' +
      (data.steampy && data.steampy.enabled
        ? '<span class="chip ' + (data.steampy.low_key ? 'gold' : 'dim') + '" title="SteamPY CDK 价 ≤ 当前最低价 × ' + data.steampy.threshold_pct + '%">⚡ SteamPY 低价 Key ' + (data.steampy.low_key || 0) + '</span>' +
          '<span class="chip ' + (data.steampy.cheaper ? 'green' : 'dim') + '" title="SteamPY CDK 价低于当前 Steam 最低价的游戏数">SteamPY 更低 ' + (data.steampy.cheaper || 0) + '</span>'
        : '<span class="chip dim">SteamPY 已关闭</span>') +
      '<span style="margin-left:auto;display:flex;gap:6px;flex-wrap:wrap">' + accountsHtml + '</span></div>' +
      '<div class="muted small">已直接拥有的游戏会自动从所有愿望单移除；对应游戏未实际拥有的 DLC 会保留。价格均按基准货币 ' + esc(data.base || baseCurrency()) + ' 折算，点卡片看详情。' +
      (data.steampy && data.steampy.enabled
        ? '<br>SteamPY 价格来自第三方 steampy.com（实时数据，遍历商店页全部 subid/bundleid；0.10 为无 CDK 占位值不计）：低于参照价（' + esc(data.steampy.baseline_text || '国区实际价格') + '）时高亮；真实 CDK 价 ≤ 参照价 × ' + data.steampy.threshold_pct + '% 标“低价 Key”（参照价与阈值可在设置中修改）' +
          (data.steampy.last_sync ? '；上次同步 ' + esc(String(data.steampy.last_sync).slice(5, 16)) : '；点“扫描并比价”时同步') + '。'
        : '') +
      '</div>' +
      '</div>' +
      '<div class="toolbar filter-bar">' +
      '<div class="search-field">' + SEARCH_ICON +
      '<input class="input search-input" type="search" id="wlSearch" placeholder="搜索游戏名 / 英文名 / AppID / 账号…" value="' + esc(f.q) + '" autocomplete="off">' +
      '<button class="search-clear hidden" id="wlClear" type="button" title="清空搜索">×</button></div>' +
      '<div class="filter-group"><span class="filter-label">排序</span><select class="select" id="wlSort">' + options + '</select></div>' +
      '<label class="toggle-chip' + (f.onlyActions ? ' on' : '') + '"><input type="checkbox" id="wlOnlyActions"' + (f.onlyActions ? ' checked' : '') + '><span class="switch"></span><span>只看待操作</span></label>' +
      '<span class="result-count" id="wlCount"></span></div>' +
      '<div id="wlList" class="wl-list"></div>';
    var wlSearch = document.getElementById('wlSearch');
    var wlClear = document.getElementById('wlClear');
    function syncWlClear() { wlClear.classList.toggle('hidden', !wlSearch.value); }
    wlSearch.addEventListener('input', function (e) { f.q = e.target.value; syncWlClear(); renderWishlistList(); });
    wlClear.onclick = function () { wlSearch.value = ''; f.q = ''; syncWlClear(); renderWishlistList(); wlSearch.focus(); };
    syncWlClear();
    document.getElementById('wlSort').addEventListener('change', function (e) { f.sort = e.target.value; renderWishlistList(); });
    document.getElementById('wlOnlyActions').addEventListener('change', function (e) {
      f.onlyActions = e.target.checked;
      e.target.closest('label').classList.toggle('on', f.onlyActions);
      renderWishlistList();
    });
    document.getElementById('pageSub').textContent = '共 ' + data.stats.total + ' 款 · 待添加 ' + data.stats.adds + ' · 待移除 ' + data.stats.removes + ' · 容差 ' + fmtBase(data.tolerance_cny);
    renderWishlistList();
  }

  function openWishlistDetail(game) {
    var rows = game.offers.map(function (o) {
      var flags = [];
      if (o.is_lowest) flags.push('<span class="pc-tag lowest">最低</span>');
      if (o.is_target) flags.push('<span class="pc-tag target">目标</span>');
      if (o.in_wishlist) flags.push('<span class="pc-tag inwl">已加愿望单</span>');
      if (!o.available) flags.push('<span class="pc-tag bad">锁区/不可售</span>');
      if (o.price_missing) flags.push('<span class="pc-tag bad">汇率缺失</span>');
      var cny = !o.available ? '-' : (o.price_cny === null || o.price_cny === undefined ? '-' : (o.price_minor === 0 ? '免费' : fmtBase(o.price_cny)));
      return '<tr><td><span class="dot" style="background:' + accountColor(o.account_label) + '"></span> ' + esc(o.account_label) + '</td><td>' + esc((o.country || '').toUpperCase() || '-') + '</td><td>' + esc(o.local_price || '-') + '</td><td>' + cny + '</td><td>' + (flags.join(' ') || '-') + '</td></tr>';
    }).join('');
    var actions = game.actions.map(function (a) {
      return '<div class="act-badge ' + (a.action === 'add' ? 'add' : 'remove') + '" style="display:block;padding:6px 10px;margin-bottom:6px">' + (a.action === 'add' ? '＋ 待添加' : '－ 待移除') + ' <b>' + esc(a.account_label) + '</b> — ' + esc(a.reason) + '</div>';
    }).join('');
    var notes = (game.notes && game.notes.length) ? '<h3 class="section-label">说明</h3><div class="muted small" style="line-height:1.9">' + game.notes.map(function (n) { return '• ' + esc(n); }).join('<br>') + '</div>' : '';
    var py = game.steampy;
    var pyDetail = '';
    var pyOn = !!(state.data.wishlist && state.data.wishlist.steampy && state.data.wishlist.steampy.enabled);
    if (py) {
      pyDetail = '<h3 class="section-label">SteamPY 在售 CDK Key 报价（第三方 · 人民币）</h3>' + steampyBoxHtml(py);
    } else if (pyOn) {
      pyDetail = '<h3 class="section-label">SteamPY 在售 CDK Key 报价（第三方 · 人民币）</h3>' +
        '<div class="py-box py-box-none"><div class="py-box-head"><span class="py-brand">SteamPY</span><span class="py-sub">尚未查询</span></div>' +
        '<div class="py-box-note">点下方「查询 SteamPY 实时价」获取该游戏在售 CDK 报价。</div></div>';
    }
    openModal(
      '<div class="modal-head"><h3 class="modal-title">' + esc(game.name) + ' <span class="muted small">AppID ' + game.appid + '</span></h3><button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body">' + gameImg(game.appid, 'capsule_big', game.name, 'detail-hero') +
      '<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px">' +
      '<span class="chip green">最低价 ' + fmtBase(game.min_price_cny) + '</span>' +
      '<span class="chip blue">目标账号：' + esc((game.target_accounts || []).join('、') || '-') + '</span>' +
      '<span class="chip">已在愿望单：' + esc((game.in_wishlist_accounts || []).join('、') || '-') + '</span>' +
      (game.is_owned ? '<span class="chip yellow">已直接拥有：' + esc((game.owned_by || []).join('、')) + '</span>' : '') +
      (game.is_unowned_dlc ? '<span class="chip blue">未拥有 DLC（已保留）</span>' : '') + '</div>' +
      '<h3 class="section-label">各区价格</h3>' +
      '<table class="table offers-table"><thead><tr><th>账号</th><th>地区</th><th>本地价格</th><th>折合 ' + esc(baseCurrency()) + '</th><th>标记</th></tr></thead><tbody>' + (rows || '<tr><td colspan="5" class="muted">暂无报价</td></tr>') + '</tbody></table>' +
      pyDetail +
      '<h3 class="section-label">调度计划</h3>' + (actions || '<div class="muted">当前无需增删（已满足比价规则）</div>') + notes + '</div>' +
      '<div class="modal-foot"><button class="btn ghost" id="detailPyBtn">查询 SteamPY 实时价</button><a class="btn ghost" href="https://store.steampowered.com/app/' + game.appid + '/" target="_blank" rel="noopener">打开 Steam 商店页 ↗</a><button class="btn" data-close>关闭</button></div>'
    );
    var detailPyBtn = document.getElementById('detailPyBtn');
    if (detailPyBtn) detailPyBtn.onclick = function () {
      var refPrice = (game.steampy && game.steampy.reference_price !== null && game.steampy.reference_price !== undefined)
        ? game.steampy.reference_price : game.min_price_cny;
      detailPyBtn.disabled = true;
      detailPyBtn.textContent = '查询 SteamPY 中…';
      querySteampySingle(game.appid, refPrice, function (pyData) {
        game.steampy = pyData;
        renderWishlistList();
        openWishlistDetail(game);
      }, function () {
        detailPyBtn.disabled = false;
        detailPyBtn.textContent = '查询 SteamPY 实时价';
      });
    };
  }

  /* ------------------------------------------------------------ 游戏库 */
  function libCardHtml(game) {
    var cls, text;
    if (game.has_direct) {
      cls = 'src-direct';
      text = '直接拥有 · ' + game.direct_accounts.map(function (d) { return d.label; }).join('、');
      if (game.family_accounts.length) text += '（另 ' + game.family_accounts.length + ' 人家庭共享）';
    } else {
      cls = 'src-family';
      var owners = game.owner_labels.join('、') || game.external_owners.join('、') || '其他家庭成员';
      text = '家庭共享 · 来源 ' + owners;
    }
    return '<div class="lib-card" data-appid="' + game.appid + '">' +
      '<div class="lib-cover">' + gameImg(game.appid, 'library', game.name) +
      '<div class="cover-title">' + esc(game.name) + '</div>' +
      '<div class="lib-hover"><div class="play-icon">▶</div><div class="hint">查看来源 / 启动</div></div>' +
      '</div><div class="lib-meta"><span class="lib-src-line ' + cls + '"><span class="dot"></span>' + esc(text) + '</span></div></div>';
  }
  function renderLibraryGrid() {
    var data = state.data.library;
    var f = state.filters.library;
    var keyword = f.q.trim().toLowerCase();
    var games = data.games.filter(function (g) {
      if (f.account && g.viewer_labels.indexOf(f.account) < 0) return false;
      if (f.mode === 'direct' && !g.has_direct) return false;
      if (f.mode === 'family' && !g.is_family_only) return false;
      if (!keyword) return true;
      if (g.name.toLowerCase().indexOf(keyword) >= 0) return true;
      if ((g.name_en || '').toLowerCase().indexOf(keyword) >= 0) return true;
      if (String(g.appid) === keyword) return true;
      if (g.owner_labels.some(function (l) { return l.toLowerCase().indexOf(keyword) >= 0; })) return true;
      return g.viewer_labels.some(function (l) { return l.toLowerCase().indexOf(keyword) >= 0; });
    });
    if (f.sort === 'appid') games.sort(function (a, b) { return a.appid - b.appid; });
    else games.sort(function (a, b) { return a.name.localeCompare(b.name, 'zh-CN'); });
    var count = document.getElementById('libCount');
    if (count) count.textContent = '显示 ' + games.length + ' / ' + data.games.length + ' 款';
    var grid = document.getElementById('libGrid');
    if (!grid) return;
    if (!games.length) {
      grid.innerHTML = '<div class="empty" style="grid-column:1/-1"><h3>' + (data.games.length ? '没有符合条件的游戏' : '游戏库还没有数据') + '</h3><p>' + (data.games.length ? '调整搜索或筛选条件。' : '点右上角“扫描游戏库”抓取各账号直接拥有的游戏与 Steam 家庭组共享游戏（并补全中文名）。') + '</p>' + (data.games.length ? '' : '<button class="btn primary" id="libEmptyScan">扫描游戏库</button>') + '</div>';
      var btn = document.getElementById('libEmptyScan');
      if (btn) btn.onclick = function () { runJob('/api/jobs/library-scan', {}, '扫描游戏库'); };
      return;
    }
    grid.innerHTML = games.map(libCardHtml).join('');
    $$('#libGrid .lib-card').forEach(function (card) {
      card.addEventListener('click', function () {
        var appid = Number(card.dataset.appid);
        var game = data.games.find(function (x) { return x.appid === appid; });
        if (game) openLibraryDetail(game);
      });
    });
  }
  function renderLibrary() {
    var data = state.data.library;
    var f = state.filters.library;
    document.getElementById('topActions').innerHTML = '<button class="btn primary" id="libScan">扫描游戏库</button><button class="btn ghost" id="libRefresh">刷新</button>';
    document.getElementById('libScan').onclick = function () { runJob('/api/jobs/library-scan', {}, '扫描游戏库'); };
    document.getElementById('libRefresh').onclick = function () { loadPage('library'); };
    var accountOptions = '<option value="">全部账号</option>' + data.accounts.map(function (a) {
      return '<option value="' + esc(a.label) + '"' + (f.account === a.label ? ' selected' : '') + '>' + esc(a.label) + '（直接 ' + a.direct_count + ' / 家庭 ' + a.family_count + '）</option>';
    }).join('');
    var statChips = data.accounts.map(function (a) {
      return '<span class="chip dim">' + esc(a.label) + '：直接 ' + a.direct_count + ' / 家庭 ' + a.family_count + '</span>';
    }).join('');
    document.getElementById('page').innerHTML =
      '<div class="card" style="padding:13px 18px;margin-bottom:14px">' +
      '<div class="wl-summary"><span class="chip blue">共 ' + data.stats.total + ' 款游戏</span>' +
      '<span class="chip green">直接拥有 ' + data.stats.direct_games + '</span>' +
      '<span class="chip yellow">仅家庭共享 ' + data.stats.family_only_games + '</span>' +
      '<span class="chip dim">更新于 ' + esc(data.generated_at || '') + '</span></div>' +
      '<div class="wl-summary" style="margin-bottom:0">' + (statChips || '<span class="muted small">还没有启用账号</span>') + '</div></div>' +
      '<div class="toolbar filter-bar lib-toolbar">' +
      '<div class="search-field">' + SEARCH_ICON +
      '<input class="input search-input" type="search" id="libSearch" placeholder="搜索游戏名 / 英文名 / AppID / 账号…" value="' + esc(f.q) + '" autocomplete="off">' +
      '<button class="search-clear hidden" id="libClear" type="button" title="清空搜索">×</button></div>' +
      '<div class="filter-group"><span class="filter-label">账号</span><select class="select" id="libAccount">' + accountOptions + '</select></div>' +
      '<div class="seg" id="libMode">' +
      '<button data-mode="all" class="' + (f.mode === 'all' ? 'active' : '') + '">全部</button>' +
      '<button data-mode="direct" class="' + (f.mode === 'direct' ? 'active' : '') + '">直接拥有</button>' +
      '<button data-mode="family" class="' + (f.mode === 'family' ? 'active' : '') + '">仅家庭共享</button></div>' +
      '<div class="filter-group"><span class="filter-label">排序</span><select class="select" id="libSort"><option value="name"' + (f.sort === 'name' ? ' selected' : '') + '>按名称</option><option value="appid"' + (f.sort === 'appid' ? ' selected' : '') + '>按 AppID</option></select></div>' +
      '<span class="result-count" id="libCount"></span></div>' +
      '<div class="lib-grid" id="libGrid"></div>';
    document.getElementById('pageSub').textContent = '共 ' + data.stats.total + ' 款 · 直接拥有 ' + data.stats.direct_games + ' · 仅家庭共享 ' + data.stats.family_only_games;
    var libSearch = document.getElementById('libSearch');
    var libClear = document.getElementById('libClear');
    function syncLibClear() { libClear.classList.toggle('hidden', !libSearch.value); }
    libSearch.addEventListener('input', function (e) { f.q = e.target.value; syncLibClear(); renderLibraryGrid(); });
    libClear.onclick = function () { libSearch.value = ''; f.q = ''; syncLibClear(); renderLibraryGrid(); libSearch.focus(); };
    syncLibClear();
    document.getElementById('libAccount').addEventListener('change', function (e) { f.account = e.target.value; renderLibraryGrid(); });
    document.getElementById('libSort').addEventListener('change', function (e) { f.sort = e.target.value; renderLibraryGrid(); });
    $$('#libMode button').forEach(function (btn) {
      btn.addEventListener('click', function () {
        f.mode = btn.dataset.mode;
        $$('#libMode button').forEach(function (b) { b.classList.toggle('active', b === btn); });
        renderLibraryGrid();
      });
    });
    renderLibraryGrid();
  }
  function openLibraryDetail(game) {
    var direct = game.direct_accounts.map(function (d) {
      return '<span class="chip green">' + esc(d.label) + '（' + esc(d.source_text) + '）</span>';
    }).join('') || '<span class="muted">无（仅家庭库可见）</span>';
    var familyRows = game.family_accounts.map(function (f) {
      return '<div class="launch-row"><span class="dot" style="background:' + accountColor(f.label) + '"></span><span class="who">' + esc(f.label) + '</span><span class="origin">可见此游戏 · 来源：' + esc(f.owner_text || '其他家庭成员') + ' · ' + esc(f.source_text) + '</span></div>';
    }).join('');
    var candidates = game.launch_candidates.map(function (c) {
      return '<div class="launch-row"><span class="dot" style="background:' + accountColor(c.label) + '"></span><span class="who">' + esc(c.label) + '</span><span class="origin">' + esc(c.origin) + '</span>' +
        '<button class="btn primary small" data-launch="' + esc(c.label) + '">' + (c.is_family ? '家庭库启动' : '启动游戏') + '</button></div>';
    }).join('');
    var warning = game.is_family_only
      ? '<div class="launch-warning">该游戏来自家庭库共享（实际拥有者：' + esc(game.owner_labels.join('、') || game.external_owners.join('、') || '其他家庭成员') + '）。启动由 Steam 按实际共享授权校验；同一时间通常只能有一个账号游玩该共享库。</div>'
      : '';
    openModal(
      '<div class="modal-head"><h3 class="modal-title">' + esc(game.name) + ' <span class="muted small">AppID ' + game.appid + '</span></h3><button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body">' + gameImg(game.appid, 'library_hero', game.name, 'detail-hero') +
      '<div style="display:flex;gap:8px;flex-wrap:wrap">' +
      '<span class="chip ' + (game.has_direct ? 'green' : 'yellow') + '">' + (game.has_direct ? '直接拥有' : '仅家庭库共享') + '</span>' +
      '<span class="chip blue">可启动账号：' + esc(game.launch_candidates.map(function (c) { return c.label; }).join('、')) + '</span>' +
      (game.name_en ? '<span class="chip dim">' + esc(game.name_en) + '</span>' : '') + '</div>' +
      '<h3 class="section-label">来源账号</h3>' +
      '<div class="launch-row" style="flex-direction:column;align-items:flex-start;gap:8px"><div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center"><span class="muted small">直接拥有：</span>' + direct + '</div>' + (familyRows || '') + '</div>' +
      '<h3 class="section-label">点击启动（对应账号）</h3>' +
      '<div class="launch-list">' + (candidates || '<div class="muted">没有可用启动账号</div>') + '</div>' + warning +
      '<div class="muted small" style="margin-top:12px;line-height:1.8">启动依赖客户端已保存该账号的登录令牌（首次需手动登录并勾选“记住我”）。如当前 Steam 登录的不是目标账号，程序会先关闭 Steam、改写登录配置并重启客户端；如检测到游戏未下载，登录成功后会在任务队列中询问是否下载。</div>' +
      '</div>' +
      '<div class="modal-foot"><a class="btn ghost" href="https://store.steampowered.com/app/' + game.appid + '/" target="_blank" rel="noopener">Steam 商店页 ↗</a><button class="btn" data-close>关闭</button></div>'
    );
    $$('#modalRoot [data-launch]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var label = btn.dataset.launch;
        var candidate = game.launch_candidates.find(function (c) { return c.label === label; });
        confirmDialog({
          title: '启动游戏',
          message: '使用账号 <b>' + esc(label) + '</b> 启动 <b>' + esc(game.name) + '</b>（AppID ' + game.appid + '）？<br><span class="muted">' + esc(candidate ? candidate.origin : '') + '；如当前 Steam 登录的不是该账号，程序会先关闭 Steam、备份并改写登录配置后重新启动客户端，失败会自动回滚。启动期间请勿操作 Steam。</span>',
          confirmText: '启动游戏'
        }).then(function (ok) {
          if (!ok) return;
          closeModal();
          runJob('/api/jobs/launch', { appid: game.appid, account: label }, '启动游戏');
        });
      });
    });
  }

  /* ------------------------------------------------------------ Steam 商店（自动检索各区价格） */
  var STORE_HOME_URL = 'https://store.steampowered.com/?l=schinese';
  function normalizeStoreTarget(raw) {
    var t = String(raw || '').trim();
    if (!t) return STORE_HOME_URL;
    if (/^\d+$/.test(t)) return 'https://store.steampowered.com/app/' + t + '/?l=schinese';
    if (/^https?:\/\//i.test(t)) return t;
    if (/^store\.steampowered\.com\//i.test(t)) return 'https://' + t;
    var m = t.match(/steam(?:powered)?\.com\/app\/(\d+)/i);
    if (m) return 'https://store.steampowered.com/app/' + m[1] + '/?l=schinese';
    return 'https://store.steampowered.com/search/?term=' + encodeURIComponent(t) + '&l=schinese';
  }
  function extractAppId(url) {
    var m = String(url || '').match(/\/app\/(\d+)/);
    return m ? Number(m[1]) : null;
  }
  function prettyStoreUrl(url) {
    try { return decodeURI(String(url || '')); } catch (err) { return String(url || ''); }
  }
  function updateStoreHistoryButtons() {
    var back = document.getElementById('storeBack'), fwd = document.getElementById('storeForward');
    if (back) back.disabled = state.store.histIndex <= 0;
    if (fwd) fwd.disabled = state.store.histIndex >= state.store.history.length - 1;
  }
  function ensureStoreGateway() {
    if (state.store.gatewayOrigin) return Promise.resolve(state.store.gatewayOrigin);
    return api('/api/store/gateway').then(function (info) {
      if (!info || !info.origin) throw new Error('商店网关地址无效');
      state.store.gatewayOrigin = String(info.origin).replace(/\/+$/, '');
      return state.store.gatewayOrigin;
    });
  }
  function gatewayUrlOf(realUrl) {
    var parsed = new URL(realUrl);
    return state.store.gatewayOrigin + parsed.pathname + parsed.search + parsed.hash;
  }
  function applyStoreUrl(realUrl, title, opts) {
    opts = opts || {};
    if (!realUrl || realUrl.indexOf('https://store.steampowered.com/') !== 0) return;
    var urlChanged = realUrl !== state.store.url;
    state.store.url = realUrl;
    if (title) state.store.pageTitle = title;
    var addr = document.getElementById('storeAddress');
    if (addr && document.activeElement !== addr) addr.value = prettyStoreUrl(realUrl);
    var openTab = document.getElementById('storeOpenTab');
    if (openTab) openTab.href = realUrl;
    if (urlChanged && opts.recordHistory !== false) {
      if (state.store.history[state.store.histIndex] !== realUrl) {
        state.store.history = state.store.history.slice(0, state.store.histIndex + 1);
        state.store.history.push(realUrl);
        state.store.histIndex = state.store.history.length - 1;
      }
    }
    var appid = extractAppId(realUrl);
    if (appid) {
      if (appid !== state.store.appid) { state.store.appid = appid; loadCompare(appid); }
    } else if (state.store.appid !== null) {
      state.store.appid = null; state.store.compare = null; renderComparePanel();
    }
    updateStoreHistoryButtons();
  }
  function onStoreFrameLoad() {
    var loading = document.getElementById('storeLoading');
    if (loading) loading.classList.add('hidden');
  }
  function onStoreMessage(event) {
    if (!state.store.gatewayOrigin || event.origin !== state.store.gatewayOrigin) return;
    var data = event.data;
    if (!data || data.type !== 'steam-store' || typeof data.url !== 'string') return;
    applyStoreUrl(data.url, data.title || '');
  }
  function openStoreUrl(raw, opts) {
    opts = opts || {};
    var url = normalizeStoreTarget(raw);
    var host = '';
    try { host = new URL(url).hostname.toLowerCase(); } catch (err) { host = ''; }
    if (host !== 'store.steampowered.com') { toast('这里只支持打开 store.steampowered.com 的商店页面', 'warn'); return; }
    var gateway = state.store.gatewayOrigin;
    if (!gateway) { toast('商店网关尚未就绪，请稍后重试', 'warn'); return; }
    if (opts.push !== false) {
      state.store.history = state.store.history.slice(0, state.store.histIndex + 1);
      if (state.store.history[state.store.histIndex] !== url) {
        state.store.history.push(url);
        state.store.histIndex = state.store.history.length - 1;
      }
    }
    state.store.url = url;
    state.store.pageTitle = '';
    var addr = document.getElementById('storeAddress');
    if (addr) addr.value = prettyStoreUrl(url);
    var openTab = document.getElementById('storeOpenTab');
    if (openTab) openTab.href = url;
    var loading = document.getElementById('storeLoading');
    if (loading) loading.classList.remove('hidden');
    var frame = document.getElementById('storeFrame');
    if (!frame) return;
    frame.src = gatewayUrlOf(url);
    var appid = extractAppId(url);
    if (appid) {
      if (state.store.appid !== appid) { state.store.appid = appid; loadCompare(appid); }
    } else if (state.store.appid !== null) {
      state.store.appid = null; state.store.compare = null; renderComparePanel();
    }
    updateStoreHistoryButtons();
  }
  async function renderStore() {
    document.getElementById('topActions').innerHTML = '';
    document.getElementById('pageSub').textContent = '真实 Steam 商店页（免登录浏览）· 进入游戏页自动检索各区价格';
    try { await ensureStoreGateway(); }
    catch (err) {
      document.getElementById('page').innerHTML = '<div class="empty"><h3>Steam 商店网关未就绪</h3><p>' + esc(err.message) + '</p></div>';
      return;
    }
    if (!state.store.history || !state.store.history.length) {
      state.store.history = [state.store.url || STORE_HOME_URL];
      state.store.histIndex = 0;
    }
    document.getElementById('page').innerHTML =
      '<div class="store-shell"><section class="store-main">' +
      '<div class="store-browser">' +
      '<button class="sbtn" id="storeBack" title="后退">‹</button>' +
      '<button class="sbtn" id="storeForward" title="前进">›</button>' +
      '<button class="sbtn" id="storeHomeBtn" title="Steam 商店首页">⌂</button>' +
      '<input class="input store-addr" id="storeAddress" spellcheck="false" autocomplete="off" placeholder="输入游戏名 / AppID / Steam 商店链接后回车，例如：星露谷、5660540" value="">' +
      '<button class="btn primary small" id="storeGo">打开</button>' +
      '<a class="btn ghost small" id="storeOpenTab" href="https://store.steampowered.com/" target="_blank" rel="noopener" title="在浏览器新标签页打开当前页面">新标签 ↗</a>' +
      '</div><div class="store-frame-wrap">' +
      '<iframe id="storeFrame" class="store-frame" title="Steam 商店" src="about:blank"></iframe>' +
      '<div class="store-loading" id="storeLoading"><span class="spinner"></span><span>正在载入 Steam 商店页面…</span></div></div></section>' +
      '<aside class="store-side">' +
      '<div class="side-card cmp-card"><div class="side-head"><span>比价 &amp; 愿望单</span><span class="side-sub">进入游戏页自动检索</span></div><div id="cmpBody"></div></div>' +
      '<div class="side-card"><div class="side-head"><span>我的愿望单</span></div><div id="wlSideBody"><div class="side-muted">加载中…</div></div></div>' +
      '</aside></div>';
    var frame = document.getElementById('storeFrame');
    frame.addEventListener('load', onStoreFrameLoad);
    var addr = document.getElementById('storeAddress');
    addr.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); openStoreUrl(addr.value); } });
    document.getElementById('storeGo').onclick = function () { openStoreUrl(addr.value); };
    document.getElementById('storeHomeBtn').onclick = function () { openStoreUrl(STORE_HOME_URL); };
    document.getElementById('storeBack').onclick = function () {
      if (state.store.histIndex > 0) { state.store.histIndex -= 1; openStoreUrl(state.store.history[state.store.histIndex], { push: false }); }
    };
    document.getElementById('storeForward').onclick = function () {
      if (state.store.histIndex < state.store.history.length - 1) { state.store.histIndex += 1; openStoreUrl(state.store.history[state.store.histIndex], { push: false }); }
    };
    var initialTarget = state.store.url || STORE_HOME_URL;
    state.store.appid = null;
    state.store.compare = null;
    openStoreUrl(initialTarget, { push: false });
    if (!extractAppId(initialTarget)) renderComparePanel();
    loadWishlistSide();
  }
  async function loadWishlistSide() {
    var box = document.getElementById('wlSideBody');
    if (!box) return;
    try {
      var home = await api('/api/home');
      state.data.home = home;
      updateNavCountsFromData();
      box = document.getElementById('wlSideBody');
      if (!box) return;
      box.innerHTML =
        '<div class="wl-side-stats"><div><b>' + home.wishlist.total + '</b><span>款游戏</span></div>' +
        '<div class="ok"><b>' + home.wishlist.adds + '</b><span>待添加</span></div>' +
        '<div class="warn"><b>' + home.wishlist.removes + '</b><span>待移除</span></div></div>' +
        '<div class="side-muted">' + (home.wishlist.last_scanned ? '上次扫描：' + esc(home.wishlist.last_scanned) : '尚未扫描愿望单') + '</div>' +
        '<button class="btn ghost small side-btn" id="wlSideGo">打开愿望单汇总 →</button>';
      var go = document.getElementById('wlSideGo');
      if (go) go.onclick = function () { location.hash = 'wishlist'; };
    } catch (err) { box.innerHTML = '<div class="side-muted">加载失败：' + esc(err.message) + '</div>'; }
  }
  function refreshStoreSide() {
    if (state.store.appid) loadCompare(state.store.appid);
    else renderComparePanel();
    loadWishlistSide();
  }
  async function loadCompare(appid) {
    state.store.compareLoading = true;
    state.store.compareRefreshing = false;
    state.store.compareError = '';
    state.store.compare = null;
    state.store.pyLoading = false;
    renderComparePanel();
    try {
      // 进入游戏页即自动检索各区价格（后端带 10 分钟短期缓存避免重复请求）
      var data = await api('/api/store/compare', { method: 'POST', body: { appid: appid, auto: true } });
      if (state.store.appid !== appid) return;
      state.store.compare = data;
      state.store.compareLoading = false;
      renderComparePanel();
    } catch (err) {
      if (state.store.appid !== appid) return;
      state.store.compareLoading = false;
      state.store.compareError = err.message;
      renderComparePanel();
    }
  }
  async function refreshCompare(appid) {
    state.store.compareRefreshing = true;
    state.store.compareLoading = true;
    state.store.compareError = '';
    renderComparePanel();
    try {
      var data = await api('/api/store/compare', { method: 'POST', body: { appid: appid, refresh: true } });
      if (state.store.appid !== appid) return;
      state.store.compare = data;
      state.store.compareRefreshing = false;
      state.store.compareLoading = false;
      renderComparePanel();
      if (data.errors && data.errors.length) toast(data.errors[0], 'warn');
      else toast('已更新各区价格', 'success');
    } catch (err) {
      if (state.store.appid !== appid) return;
      state.store.compareRefreshing = false;
      state.store.compareLoading = false;
      state.store.compareError = err.message;
      renderComparePanel();
      toast(err.message, 'error');
    }
  }
  function renderComparePanel() {
    var box = document.getElementById('cmpBody');
    if (!box) return;
    var st = state.store;
    if (!st.appid) {
      box.innerHTML = '<div class="cmp-empty"><div class="cmp-empty-title">浏览商店时自动比价</div>' +
        '<div class="side-muted">在左侧打开任意 Steam 游戏页面，这里会<b>自动检索</b>该游戏在各账号钱包地区的价格、最低价与目标低价区账号，并可一键把游戏加入这些账号的 Steam 愿望单。</div>' +
        '<div class="side-muted">也可以在上方地址栏输入：中文名 / 英文名 / AppID（如 4327690）/ 商店链接。</div></div>';
      return;
    }
    if (st.compareLoading) {
      box.innerHTML = '<div class="cmp-loading"><span class="spinner"></span><span>' +
        (st.compareRefreshing ? '正在重新检索各账号地区的实时价格…' : '正在自动检索各账号地区的价格…') + '</span></div>';
      return;
    }
    if (st.compareError) {
      box.innerHTML = '<div class="cmp-error">' + esc(st.compareError) + '</div><button class="btn small" id="cmpRetry">重试</button>';
      var retry = document.getElementById('cmpRetry');
      if (retry) retry.onclick = function () { loadCompare(st.appid); };
      return;
    }
    var d = st.compare;
    if (!d) { box.innerHTML = ''; return; }
    var displayName = (d.name && d.name.indexOf('App ') !== 0) ? d.name : (st.pageTitle || d.name);
    var canAdd = !d.is_owned && d.has_quotes && d.lowest_price_cny !== null;
    var displayLowest = d.lowest_price_cny !== null && d.lowest_price_cny !== undefined ? d.lowest_price_cny : d.min_price_cny;
    var html = '<div class="cmp-cover">' + gameImg(d.appid, 'capsule_big', displayName) + '</div>' +
      '<div class="cmp-title">' + esc(displayName) + '</div>' +
      '<div class="cmp-meta">AppID ' + d.appid + ' · 容差 ' + fmtBase(d.tolerance_cny) +
      (d.is_owned ? ' · <span style="color:#c8ee62">已直接拥有</span>' : '') +
      (d.is_unowned_dlc ? ' · <span style="color:#a6dcff">未拥有 DLC（已保留）</span>' : '') +
      (d.quoted_at ? ' · 报价更新 ' + esc(String(d.quoted_at).slice(5, 16)) : '') + '</div>';
    if (d.is_owned) {
      html += '<div class="cmp-note" style="color:#c8ee62;background:rgba(164,208,7,0.08);border:1px solid rgba(164,208,7,0.2)">' +
        '你已直接拥有该游戏' + ((d.owned_by && d.owned_by.length) ? '（账号：' + esc(d.owned_by.join('、')) + '）' : '') +
        '，无需加入愿望单；以下为各区参考价格。</div>';
    } else if (d.is_unowned_dlc) {
      html += '<div class="cmp-note">对应基础游戏已直接拥有，但此 DLC 尚未拥有，可正常加入愿望单。</div>';
    } else if (!d.has_quotes) {
      html += '<div class="cmp-note">正在等待或暂未获取到各区报价，可点下方“刷新各区价格”重新检索。</div>';
    } else if (d.lowest_price_cny === null || d.lowest_price_cny === undefined) {
      html += '<div class="cmp-note warn">所有账号地区均无可用报价（可能尚未发售、全区锁区或暂不可购买），暂时无法加入愿望单比价。</div>';
    }
    if (displayLowest !== null && displayLowest !== undefined) {
      html += '<div class="cmp-lowest"><div><span class="lbl">' + (d.is_owned ? '各区最低参考价' : '各区最低价') + '</span><b>' + fmtBase(displayLowest) + '</b></div>' +
        '<div class="cmp-targets"><span class="lbl">' + (d.is_owned ? '已直接拥有' : '目标低价区账号') + '</span><span>' +
        esc(d.is_owned ? ((d.owned_by || []).join('、') || '-') : ((d.target_accounts || []).join('、') || '-')) + '</span></div></div>';
    }
    if (d.offers && d.offers.length) {
      html += '<div class="cmp-offers">';
      d.offers.forEach(function (o) {
        var cls = 'cmp-offer';
        if (o.is_lowest) cls += ' lowest';
        if (!o.available || o.price_missing) cls += ' off';
        if (o.in_wishlist) cls += ' inwl';
        var price;
        if (!o.available) price = '<span class="cmp-off">锁区/不可售</span>';
        else if (o.price_missing) price = '<span class="cmp-off">汇率缺失</span>';
        else if (o.price_minor === 0) price = '<span class="cmp-local">免费</span>';
        else price = '<span class="cmp-local">' + esc(o.local_price || '-') + '</span><span class="cmp-cny">≈ ' + fmtBase(o.price_cny) + '</span>';
        var marks = '';
        if (o.is_lowest) marks += '<span class="mk low">最低</span>';
        if (o.is_target) marks += '<span class="mk tgt">目标</span>';
        if (o.in_wishlist) marks += '<span class="mk wl">已加</span>';
        html += '<div class="' + cls + '"><span class="dot" style="background:' + accountColor(o.account_label) + '"></span>' +
          '<span class="cmp-acc">' + esc(o.account_label) + '<i>' + esc((o.country || '').toUpperCase() || '-') + '</i></span>' +
          '<span class="cmp-prices">' + price + '</span><span class="cmp-marks">' + marks + '</span></div>';
      });
      html += '</div>';
    }
    if (d.in_wishlist_accounts && d.in_wishlist_accounts.length) html += '<div class="cmp-wl-line">当前在愿望单：<b>' + esc(d.in_wishlist_accounts.join('、')) + '</b></div>';
    if (d.missing_accounts && d.missing_accounts.length && !d.refreshed) html += '<div class="side-muted">尚未查询报价的账号：' + esc(d.missing_accounts.map(function (a) { return a.label; }).join('、')) + '</div>';
    var pyEnabled = !!(d.steampy_config && d.steampy_config.enabled);
    if (pyEnabled && (d.steampy || st.pyLoading)) {
      html += '<div class="cmp-py">' + steampyBoxHtml(d.steampy, { loading: !!st.pyLoading }) + '</div>';
    }
    html += '<div class="cmp-actions">' +
      '<button class="btn primary" id="cmpAddBtn"' + (canAdd ? '' : ' disabled') + '>' +
      (d.is_owned ? '已拥有该游戏' : '加入愿望单（自动低价区）') + '</button>' +
      '<button class="btn ghost small" id="cmpRefreshBtn">刷新各区价格</button>' +
      (pyEnabled ? '<button class="btn ghost small" id="cmpPyBtn"' + (st.pyLoading ? ' disabled' : '') + '>' + (st.pyLoading ? 'SteamPY 查询中…' : '查 SteamPY') + '</button>' : '') + '</div>';
    box.innerHTML = html;
    var addBtn = document.getElementById('cmpAddBtn');
    if (addBtn) addBtn.onclick = function () { addStoreGame(d.appid, displayName); };
    var refBtn = document.getElementById('cmpRefreshBtn');
    if (refBtn) refBtn.onclick = function () { refreshCompare(d.appid); };
    var cmpPyBtn = document.getElementById('cmpPyBtn');
    if (cmpPyBtn) cmpPyBtn.onclick = function () {
      var refPrice = (st.compare.steampy && st.compare.steampy.reference_price !== null && st.compare.steampy.reference_price !== undefined)
        ? st.compare.steampy.reference_price : displayLowest;
      st.pyLoading = true;
      renderComparePanel();
      querySteampySingle(d.appid, refPrice, function (pyData) {
        st.pyLoading = false;
        if (st.compare && st.compare.appid === d.appid) st.compare.steampy = pyData;
        renderComparePanel();
      }, function () {
        st.pyLoading = false;
        renderComparePanel();
      });
    };
  }
  function addStoreGame(appid, name) {
    confirmDialog({
      title: '加入愿望单（自动选择低价区）',
      message: '将查询 <b>' + esc(name) + '</b>（AppID ' + appid + '）在各账号钱包地区的价格，并把游戏加入<b>最低价账号</b>（差价在容差 ' + fmtBase(state.data.wishlist ? state.data.wishlist.tolerance_cny : null) + ' 以内的账号）的 Steam 愿望单。',
      confirmText: '查询价格并加入'
    }).then(function (ok) {
      if (!ok) return;
      runJob('/api/jobs/wishlist-add', { appid: appid, name: state.store.pageTitle || name }, '加入愿望单（AppID ' + appid + '）');
    });
  }

  /* ------------------------------------------------------------ 账号（顶部仅保留 3 按钮 + 统一登录弹窗） */
  function pollSessionCheck(tries) {
    setTimeout(function () {
      api('/api/accounts', { timeoutMs: 8000 }).then(function (data) {
        state.data.accounts = data;
        var running = !!(data.session_check && data.session_check.running);
        if (running && tries < 45) { pollSessionCheck(tries + 1); return; }
        if (state.page === 'accounts') renderAccounts();
        if (!running) toast('账号登录状态校验完成', 'success');
      }).catch(function () { if (tries < 10) pollSessionCheck(tries + 1); });
    }, 1000);
  }

  function triggerSessionCheck(force, silent) {
    return api('/api/accounts/check-sessions', { method: 'POST', body: { force: !!force }, timeoutMs: 8000 }).then(function (res) {
      if (!silent) toast(force ? '正在重新校验账号登录状态…' : '正在校验账号登录状态…', 'info');
      pollSessionCheck(0);
      return res;
    }).catch(function (err) { if (!silent) toast(err.message, 'error'); });
  }

  function renderAccounts() {
    var data = state.data.accounts;
    document.getElementById('topActions').innerHTML =
      '<button class="btn primary" id="accPassLogin">账号密码登录</button>' +
      '<button class="btn" id="accLogin">扫码登录</button>' +
      '<button class="btn ghost" id="accCheck">检查账号状态</button>' +
      '<button class="btn ghost" id="accRefresh">刷新</button>';
    document.getElementById('accPassLogin').onclick = function () { openUnifiedLoginModal(null, 'password'); };
    document.getElementById('accLogin').onclick = function () { openUnifiedLoginModal(null, 'qr'); };
    document.getElementById('accCheck').onclick = function () { triggerSessionCheck(true, false); };
    document.getElementById('accRefresh').onclick = function () { loadPage('accounts'); };
    if (!data.accounts.length) {
      document.getElementById('page').innerHTML =
        '<div class="empty"><h3>还没有 Steam 账号</h3><p>直接用“账号密码登录”登录并自动绑定 SteamID、客户端登录名、钱包地区/货币与 Web API Key；<br>或用“扫码登录”获取商店 Cookie 后再添加账号。</p>' +
        '<button class="btn primary" id="accEmptyLogin">账号密码登录</button> <button class="btn" id="accEmptyQr">扫码登录</button></div>';
      document.getElementById('accEmptyLogin').onclick = function () { openUnifiedLoginModal(null, 'password'); };
      document.getElementById('accEmptyQr').onclick = function () { openUnifiedLoginModal(null, 'qr'); };
      return;
    }
    var sc = data.session_check || {};
    var scSummary = sc.summary
      ? ('登录状态' + (sc.checked_at ? '（' + String(sc.checked_at).slice(5, 16) + ' 校验）' : '') + '：有效 ' + sc.summary.valid + ' / ' + sc.summary.total +
         (sc.summary.needs_relogin ? ' · 需重新登录 ' + sc.summary.needs_relogin : '') + (sc.summary.error ? ' · 异常 ' + sc.summary.error : ''))
      : '';
    var rows = data.accounts.map(function (a) {
      var toggleBtn = '<button class="btn ghost small" data-toggle="' + esc(a.label) + '" data-enabled="' + (a.enabled ? '1' : '0') + '">' + (a.enabled ? '停用' : '启用') + '</button>';
      var delBtn = '<button class="btn danger small" data-del="' + esc(a.label) + '">移除</button>';
      var guardChip = a.guard_enabled
        ? '<span class="chip yellow">Guard ' + (a.has_shared_secret ? '· 已配自动令牌' : '· 需手动验证') + '</span>'
        : '';
      var sess = a.session_status || 'unknown';
      var sessionChip;
      if (sess === 'valid') sessionChip = '<span class="chip green" title="' + esc(a.session_message || '') + '">登录有效</span>';
      else if (sess === 'expired') sessionChip = '<span class="chip red" title="' + esc(a.session_message || '') + '">登录已过期</span>';
      else if (sess === 'missing') sessionChip = '<span class="chip red" title="' + esc(a.session_message || '') + '">未登录</span>';
      else if (sess === 'error') sessionChip = '<span class="chip yellow" title="' + esc(a.session_message || '') + '">校验异常（网络）</span>';
      else sessionChip = a.has_cookie ? '<span class="chip dim" title="今日尚未校验，点右上角“检查账号状态”">待校验</span>' : '<span class="chip red">缺少商店 Cookie</span>';
      var pwdChip = a.has_password ? '<span class="chip blue" title="已加密保存密码：登录态过期时无需扫码，密码留空即可用保存的密码重新登录">已保存密码</span>' : '';
      var errChip = a.secret_error ? '<span class="chip red" title="' + esc(a.secret_error) + '">凭据解密失败</span>' : '';
      var checked = a.session_checked_at ? ' <span class="muted small">校验于 ' + esc(String(a.session_checked_at).slice(5, 16)) + '</span>' : '';
      var loginBtn = a.needs_relogin
        ? '<button class="btn small warn" data-login="' + esc(a.label) + '" data-relogin="1">重新登录</button>'
        : '<button class="btn small" data-login="' + esc(a.label) + '">登录</button>';
      return '<div class="acc-row ' + (a.enabled ? '' : 'disabled') + '">' +
        '<div class="acc-avatar" style="background:' + accountColor(a.label) + '">' + esc(a.label.slice(0, 1).toUpperCase()) + '</div>' +
        '<div><div class="acc-name">' + esc(a.label) + (a.enabled ? '' : ' <span class="chip dim">已停用</span>') + ' ' + sessionChip + ' ' + pwdChip + ' ' + guardChip + ' ' + errChip + checked + '</div>' +
        '<div class="acc-ids">SteamID64 ' + esc(a.steam_id64) + ' · 登录名 ' + esc(a.account_name || '-') + ' · 钱包 ' + esc((a.country || '').toUpperCase() || '未设置地区') + ' / ' + esc(a.currency || '-') + ' · ' + (a.has_api_key ? '已配 Web API Key' : '未配 Web API Key') + (a.has_api_key && a.api_key_status === 'invalid' ? '（<span style="color:#ffada7">Key 校验失败</span>）' : '') + '</div>' +
        '<div class="acc-ids muted" style="margin-top:2px">' + esc(a.session_message || (a.has_cookie ? '尚未校验登录状态；每天首次访问会自动校验一次' : '尚未保存商店 Cookie，请先登录（扫码或账号密码）')) + '</div>' +
        '<div class="acc-stats"><span>愿望单 <b>' + a.wishlist_count + '</b></span><span>直接拥有 <b>' + a.direct_count + '</b></span><span>家庭库可见 <b>' + a.family_count + '</b></span><span class="muted">' + esc(a.created_at || '') + '</span></div></div>' +
        '<div class="acc-actions">' + loginBtn + toggleBtn + delBtn + '</div></div>';
    }).join('');
    document.getElementById('page').innerHTML = '<div class="acc-list">' + rows + '</div>';
    document.getElementById('pageSub').textContent = '共 ' + data.accounts.length + ' 个账号' + (scSummary ? ' · ' + scSummary : '');
    $$('[data-login]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var label = btn.dataset.login;
        var acc = data.accounts.find(function (x) { return x.label === label; }) || {};
        var usePwd = btn.dataset.relogin === '1' && acc.has_password;
        openUnifiedLoginModal(null, usePwd ? 'password' : 'qr');
      });
    });
    $$('[data-toggle]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var enabled = btn.dataset.enabled !== '1';
        api('/api/accounts/' + encodeURIComponent(btn.dataset.toggle) + '/enabled', { method: 'POST', body: { enabled: enabled } })
          .then(function () { toast('已' + (enabled ? '启用' : '停用') + '账号 [' + btn.dataset.toggle + ']', 'success'); loadPage('accounts', { silent: true }); })
          .catch(function (err) { toast(err.message, 'error'); });
      });
    });
    $$('[data-del]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var label = btn.dataset.del;
        confirmDialog({
          title: '移除账号',
          message: '确定移除账号 <b>' + esc(label) + '</b> 吗？<br><span class="muted">会同时删除该账号保存的 Cookie/密钥、愿望单与游戏库缓存（Steam 上的愿望单改动不会被撤销，审计日志保留）。</span>',
          confirmText: '移除账号', danger: true, requireYes: true
        }).then(function (ok) {
          if (!ok) return;
          api('/api/accounts/' + encodeURIComponent(label), { method: 'DELETE' })
            .then(function () { toast('已移除账号 [' + label + ']', 'success'); loadPage('accounts', { silent: true }); })
            .catch(function (err) { toast(err.message, 'error'); });
        });
      });
    });
  }

  function stopLoginPoll() { if (state.loginPoll) { clearInterval(state.loginPoll); state.loginPoll = null; } }
  function stopPassLoginPoll() { if (state.passLoginPoll) { clearInterval(state.passLoginPoll); state.passLoginPoll = null; } }

  function resetLoginState() {
    return api('/api/login/reset', { method: 'POST', body: {} }).then(function (res) {
      state.loginStatus = res.qr;
      return res;
    }).catch(function () { return null; });
  }

  // 切换登录方式时，先静默停止另一种方式里仍在等待的会话，避免“点账号密码却弹出扫码”
  function stopQrSilently() {
    return api('/api/login/stop', { method: 'POST', body: {}, timeoutMs: 15000 }).catch(function () { return null; });
  }
  function stopPassSilently() {
    return api('/api/login/password/stop', { method: 'POST', body: {}, timeoutMs: 15000 }).catch(function () { return null; });
  }

  function openUnifiedLoginModal(preselected, tab) {
    stopLoginPoll();
    stopPassLoginPoll();
    var want = tab === 'password' ? 'password' : 'qr';
    state.loginTab = want;
    if (want === 'password') {
      // 明确点了「账号密码登录」：只看密码登录状态；若之前扫码还在等待，停止它并展示密码登录表单
      api('/api/login/password/status').then(function (pwd) {
        if (pwd.active || pwd.needs_code) { showPasswordLoginStatus(pwd); return; }
        showLoginTab('password');
      }).catch(function (err) { toast(err.message, 'error'); });
      return;
    }
    // 明确点了「扫码登录」：已有等待中的扫码会话就继续展示，否则新开一张二维码
    api('/api/login/status').then(function (qr) {
      if (qr.active) { showLoginQr(qr); return; }
      showLoginTab('qr');
    }).catch(function (err) { toast(err.message, 'error'); });
  }

  function loginTabsHtml(tab) {
    return '<div class="login-tabs">' +
      '<button class="login-tab' + (tab === 'qr' ? ' active' : '') + '" id="unifiedTabQr">扫码登录</button>' +
      '<button class="login-tab' + (tab === 'password' ? ' active' : '') + '" id="unifiedTabPass">账号密码登录</button>' +
      '</div>';
  }

  // 登录成功后的提醒：请牢记该账号的登录名与密码
  function loginReminderHtml(who) {
    return '<div class="login-remind"><b>请牢记该账号的登录名与密码</b>' +
      '<div>Steam 登录态过期后需要重新扫码，或用「账号密码登录」重新登录。' +
      (who ? '请现在记下账号 <b>' + esc(who) + '</b> 的登录名与密码' : '请现在记下该账号的登录名与密码') +
      '；下次登录时勾选「记住密码」可加密保存在本机，过期后直接复用。</div></div>';
  }

  function showQrStartError(err) {
    toast('无法开始扫码登录：' + err.message, 'error');
    openModal(
      '<div class="modal-head"><h3 class="modal-title">Steam 账号登录</h3>' + loginTabsHtml('qr') + '<button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body"><div class="cmp-error">无法开始扫码登录：' + esc(err.message) + '</div>' +
      '<div class="muted small">请检查网络或代理设置后重试；也可以改用「账号密码登录」。</div></div>' +
      '<div class="modal-foot"><button class="btn ghost" data-close>关闭</button><button class="btn primary" id="qrRetryBtn">重新生成二维码</button></div>'
    );
    document.getElementById('unifiedTabPass').onclick = function () { showLoginTab('password'); };
    document.getElementById('qrRetryBtn').onclick = function () { showLoginTab('qr'); };
  }

  function showLoginTab(tab) {
    stopLoginPoll();
    stopPassLoginPoll();
    state.loginTab = tab === 'password' ? 'password' : 'qr';
    if (state.loginTab === 'password') {
      // 切到账号密码登录：先停掉仍在等待的扫码会话，再展示极简密码表单
      stopQrSilently().then(function () { showPasswordLoginForm(); });
      return;
    }
    // 切到扫码登录：先停掉仍在等待的密码登录，再复用已有二维码或新开一张
    stopPassSilently().then(function () {
      return api('/api/login/status').then(function (qr) {
        if (qr.active) { showLoginQr(qr); return; }
        return api('/api/login/start', { method: 'POST', body: {} })
          .then(showLoginQr)
          .catch(function (err) { showQrStartError(err); });
      });
    }).catch(function (err) { toast(err.message, 'error'); });
  }

  function showPasswordLoginForm() {
    stopPassLoginPoll();
    openModal(
      '<div class="modal-head"><h3 class="modal-title">Steam 账号登录</h3>' + loginTabsHtml('password') + '<button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body">' +
      '<div class="muted small" style="line-height:1.85;margin-bottom:12px">只需输入 <b>Steam 登录名</b> 和 <b>密码</b>：提交后按提示输入 5 位 Steam 令牌 / 邮箱验证码，或直接在手机 Steam 令牌上点「确认」即可。登录成功后会自动识别账号，并绑定 SteamID64、登录名、钱包地区/货币、Web API Key 与商店 Cookie。密码只在本机内存中使用，不会写入日志。</div>' +
      '<div class="field"><label>Steam 登录名</label><input class="input" id="passName" placeholder="Steam 客户端登录名（AccountName）" autocomplete="username" spellcheck="false" autocapitalize="off"></div>' +
      '<div class="field"><label>Steam 密码</label><input class="input" id="passPwd" type="password" placeholder="输入 Steam 密码" autocomplete="current-password"></div>' +
      '<label class="login-consent"><input type="checkbox" id="passSavePwd" checked>' +
      '<span><b>记住密码</b>：加密保存到本机凭据仓库，登录过期后可一键重新登录（不勾选则仅本次使用）。</span></label>' +
      '<span class="login-switch" id="switchToQr">改用扫码登录（只需手机扫码，自动识别账号） →</span>' +
      '</div>' +
      '<div class="modal-foot"><button class="btn ghost" data-close>取消</button><button class="btn primary" id="passStartBtn">登录</button></div>'
    );
    document.getElementById('unifiedTabQr').onclick = function () { showLoginTab('qr'); };
    document.getElementById('switchToQr').onclick = function () { showLoginTab('qr'); };
    var nameEl = document.getElementById('passName');
    var pwdEl = document.getElementById('passPwd');
    function submit() {
      var accountName = nameEl.value.trim();
      var pwd = pwdEl.value;
      if (!accountName) { toast('请输入 Steam 登录名', 'warn'); nameEl.focus(); return; }
      if (!pwd) { toast('请输入 Steam 密码', 'warn'); pwdEl.focus(); return; }
      var btn = document.getElementById('passStartBtn');
      btn.disabled = true;
      btn.textContent = '正在登录…';
      api('/api/login/password', {
        method: 'POST',
        body: {
          account_name: accountName,
          password: pwd,
          auto_bind: true,
          save_password: document.getElementById('passSavePwd').checked
        }
      }).then(showPasswordLoginStatus).catch(function (err) {
        toast(err.message, 'error');
        btn.disabled = false;
        btn.textContent = '登录';
      });
    }
    document.getElementById('passStartBtn').onclick = submit;
    pwdEl.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
    nameEl.focus();
  }

  function renderLoginStatus(st) {
    var badge = document.getElementById('loginBadge');
    if (badge) {
      badge.className = 'job-status ' + (st.active ? 'running' : (st.error ? 'failed' : 'success'));
      badge.textContent = st.active ? '等待扫码' : (st.error ? '登录失败' : '已完成');
    }
    var frame = document.getElementById('qrFrame');
    if (frame) {
      if (st.active && st.generation > 0) {
        if (frame.dataset.gen !== String(st.generation)) {
          frame.dataset.gen = String(st.generation);
          frame.innerHTML = '<img src="/api/login/qr.svg?g=' + st.generation + '" alt="Steam 登录二维码">';
        }
      } else if (!st.active) {
        frame.dataset.gen = '';
        frame.innerHTML = '<div class="qr-placeholder">本次二维码已失效</div>';
      }
    }
    var tip = document.getElementById('loginTip');
    if (tip) {
      if (st.active) {
        tip.innerHTML = '打开手机 <b>Steam 令牌 → 扫一扫</b>，扫描二维码并在手机上确认登录。<br>无需选择账号：确认后会自动识别账号名称并保存登录态。';
      } else if (st.error) {
        tip.innerHTML = '登录未完成：' + esc(st.error);
      } else {
        tip.innerHTML = '本次扫码登录已完成，可关闭窗口。';
      }
    }
    var itemBox = document.getElementById('loginList');
    if (itemBox) {
      itemBox.innerHTML = (st.items || []).map(function (it) {
        var cls = it.status === 'done' ? 'success' : (it.status === 'failed' ? 'failed' : 'running');
        var stateText = it.status === 'done' ? '已识别并保存' : (it.status === 'failed' ? '失败' : '等待扫码');
        return '<div class="login-item"><span class="job-status ' + cls + '">' + stateText + '</span>' +
          '<span class="name">' + esc(it.label || '') + '</span><span class="msg">' + esc(it.message || '') + '</span></div>';
      }).join('');
    }
    var result = document.getElementById('loginResult');
    if (result) {
      if (st.result) {
        var r = st.result;
        result.innerHTML = '<div class="login-done">' +
          '<div class="login-done-title">✓ 扫码登录成功，已自动识别账号</div>' +
          '<div class="login-done-grid">' +
          '<div><span>账号别名</span><b>' + esc(r.label || '-') + '</b></div>' +
          '<div><span>Steam 登录名</span><b>' + esc(r.account_name || '-') + '</b></div>' +
          '<div><span>SteamID64</span><b>' + esc(r.steam_id64 || '-') + '</b></div>' +
          '<div><span>钱包地区 / 货币</span><b>' + esc(((r.wallet_country || '').toUpperCase() || '-') + ' / ' + (r.wallet_currency || '-')) + '</b></div>' +
          '</div>' +
          '<div class="muted small">已保存商店 Cookie' + (r.has_web_api_key ? ' · 已绑定 Web API Key' : '') + '，并写入任务队列。</div>' +
          loginReminderHtml(r.account_name || r.label) + '</div>';
      } else if (st.error) {
        result.innerHTML = '<div class="cmp-error">' + esc(st.error) + '</div>';
      } else {
        result.innerHTML = '';
      }
    }
    var retry = document.getElementById('loginRetryBtn');
    if (retry) retry.style.display = st.active ? 'none' : '';
    var stopBtn = document.getElementById('loginStopBtn');
    if (stopBtn) stopBtn.style.display = st.active ? '' : 'none';
  }

  function startLoginPoll() {
    stopLoginPoll();
    state.loginPoll = setInterval(function () {
      api('/api/login/status').then(function (st) {
        state.loginStatus = st;
        if (document.getElementById('loginBadge')) renderLoginStatus(st);
        if (!st.active && st.done) {
          stopLoginPoll();
          if (st.error) {
            toast('扫码登录失败：' + st.error, 'error');
          } else if (st.saved && st.saved.length) {
            toast('扫码登录成功，已识别并绑定账号：' + st.saved.join('、'), 'success');
          }
          if (state.page === 'accounts') loadPage('accounts', { silent: true });
        }
      }).catch(function () { /* 忽略瞬时错误 */ });
    }, 1200);
  }

  function showLoginQr(st) {
    state.loginStatus = st;
    openModal(
      '<div class="modal-head"><h3 class="modal-title">扫码登录 Steam</h3><span class="job-status running" id="loginBadge">等待扫码</span>' +
      '<button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body"><div class="login-layout">' +
      '<div><div class="qr-frame" id="qrFrame"><div class="qr-placeholder">正在生成二维码…</div></div><div class="login-tip" id="loginTip"></div></div>' +
      '<div><div class="field" style="margin-bottom:10px"><label>登录进度（同步显示在任务队列）</label><div class="login-list" id="loginList"></div></div>' +
      '<div id="loginResult"></div>' +
      '<div class="muted small" style="margin-top:10px;line-height:1.8">二维码约 3 分钟有效，过期会自动刷新；扫码确认后自动识别账号名称、绑定钱包地区并保存商店 Cookie，无需再手动选择或填写账号信息。</div></div>' +
      '</div></div>' +
      '<div class="modal-foot"><button class="btn ghost" id="loginRetryBtn" style="display:none">重新生成二维码</button>' +
      '<button class="btn ghost" id="loginStopBtn">停止登录</button><button class="btn primary" data-close>完成 / 关闭</button></div>',
      { wide: true }
    );
    renderLoginStatus(st);
    document.getElementById('loginRetryBtn').onclick = function () {
      resetLoginState().then(function () { showLoginTab('qr'); });
    };
    document.getElementById('loginStopBtn').onclick = function () {
      api('/api/login/stop', { method: 'POST', body: {} }).then(function (r) {
        state.loginStatus = r;
        renderLoginStatus(r);
        toast('已停止扫码登录', 'info');
      }).catch(function (err) { toast(err.message, 'error'); });
    };
    if (st.active) startLoginPoll();
  }

  function renderPasswordLoginStatus(st) {
    var badge = document.getElementById('passBadge');
    if (badge) {
      badge.className = 'job-status ' + (st.active ? 'running' : (st.result ? 'success' : 'failed'));
      badge.textContent = st.active ? (st.needs_code ? '等待令牌' : '登录中') : (st.result ? '已完成' : '未成功');
    }
    var msg = document.getElementById('passState');
    if (msg) msg.textContent = st.state || (st.active ? '正在处理…' : '');
    var codeRow = document.getElementById('passCodeRow');
    if (codeRow) codeRow.style.display = st.active && st.needs_code ? 'flex' : 'none';
    var hint = document.getElementById('passConfirmHint');
    if (hint) {
      hint.style.display = st.active && !st.needs_code ? '' : 'none';
      hint.textContent = '如果手机 Steam 令牌弹出登录确认，请点「确认」；也可以在下方直接输入 5 位令牌 / 邮箱验证码。';
    }
    var result = document.getElementById('passResult');
    if (result) {
      if (st.result) {
        var r = st.result;
        var lines = [
          ['账号别名', r.label], ['Steam 登录名', r.account_name || '-'], ['SteamID64', r.steam_id64],
          ['钱包地区 / 货币', ((r.wallet_country || '').toUpperCase() || '-') + ' / ' + (r.wallet_currency || '-')],
          ['商店 Cookie', r.has_cookie ? '已保存' : '未保存'],
          ['Web API Key', r.has_web_api_key ? ('已绑定' + (r.api_key_created ? '（本次自动创建）' : '')) : '未获取']
        ];
        result.innerHTML = '<div class="login-done"><div class="login-done-title">✓ 登录并绑定成功</div>' +
          '<div class="login-done-grid">' + lines.map(function (pair) {
            return '<div><span>' + esc(pair[0]) + '</span><b>' + esc(pair[1]) + '</b></div>';
          }).join('') + '</div>' +
          (r.warnings || []).map(function (w) {
            return '<div class="muted small" style="margin-top:4px">· ' + esc(w) + '</div>';
          }).join('') +
          loginReminderHtml(r.account_name || r.label) + '</div>';
      } else if (st.error) {
        result.innerHTML = '<div class="cmp-error">登录失败：' + esc(st.error) + '</div>' +
          '<div class="muted small">请检查账号密码/令牌后重试，或改用「扫码登录」。</div>';
      } else {
        result.innerHTML = '';
      }
    }
    var stopBtn = document.getElementById('passStopBtn');
    if (stopBtn) stopBtn.style.display = st.active ? '' : 'none';
    var footClose = document.getElementById('passFootClose');
    if (footClose) footClose.style.display = (!st.active && !st.error) ? '' : 'none';
    var retryBtn = document.getElementById('passRetryBtn');
    if (retryBtn) retryBtn.style.display = (!st.active && st.error) ? '' : 'none';
  }

  function showPasswordLoginStatus(st) {
    stopPassLoginPoll();
    openModal(
      '<div class="modal-head"><h3 class="modal-title">Steam 账号密码登录</h3><span class="job-status running" id="passBadge">登录中</span>' +
      '<button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body">' +
      '<div id="passState" class="login-state-line">' + esc(st.state || '正在处理…') + '</div>' +
      '<div class="login-confirm-hint" id="passConfirmHint" style="display:none"></div>' +
      '<div class="login-code-row" id="passCodeRow" style="display:none">' +
      '<input class="input" id="passGuardCode" placeholder="输入 5 位 Steam 令牌 / 邮箱验证码（未收到可直接在手机令牌上点确认）" maxlength="16">' +
      '<button class="btn primary" id="passSubmitCode">提交令牌</button></div>' +
      '<div class="login-result" id="passResult"></div>' +
      '<span class="login-switch" id="passToQr">改用扫码登录 →</span></div>' +
      '<div class="modal-foot"><button class="btn ghost" id="passStopBtn">停止登录</button>' +
      '<button class="btn ghost" id="passToQr2">扫码登录</button>' +
      '<button class="btn ghost" data-close>关闭</button>' +
      '<button class="btn primary" id="passRetryBtn" style="display:none">重新输入账号密码</button>' +
      '<button class="btn primary" id="passFootClose" data-close style="display:none">完成 / 关闭</button></div>'
    );
    renderPasswordLoginStatus(st);
    document.getElementById('passRetryBtn').onclick = function () {
      resetLoginState().then(function () { showPasswordLoginForm(); });
    };
    document.getElementById('passToQr').onclick = function () {
      stopPassLoginPoll();
      api('/api/login/password/stop', { method: 'POST', body: {} })
        .then(function () { showLoginTab('qr'); });
    };
    document.getElementById('passToQr2').onclick = document.getElementById('passToQr').onclick;
    var codeInput = document.getElementById('passGuardCode');
    document.getElementById('passSubmitCode').onclick = function () {
      var code = codeInput.value.trim();
      if (!code) { toast('请输入 Steam 令牌 / 邮箱验证码', 'warn'); return; }
      api('/api/login/password/code', { method: 'POST', body: { code: code } }).then(function (r) {
        codeInput.value = '';
        renderPasswordLoginStatus(r);
      }).catch(function (err) { toast(err.message, 'error'); });
    };
    codeInput.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); document.getElementById('passSubmitCode').click(); } });
    document.getElementById('passStopBtn').onclick = function () {
      stopPassLoginPoll();
      api('/api/login/password/stop', { method: 'POST', body: {} }).then(function (r) {
        renderPasswordLoginStatus(r);
        toast('已停止登录', 'info');
      }).catch(function (err) { toast(err.message, 'error'); });
    };
    if (st.active) {
      state.passLoginPoll = setInterval(function () {
        api('/api/login/password/status').then(function (cur) {
          renderPasswordLoginStatus(cur);
          if (!cur.active) {
            stopPassLoginPoll();
            if (cur.result) {
              toast('登录并绑定成功：' + cur.result.label + '（请牢记该账号的密码）', 'success');
              resetLoginState();
            } else if (cur.error) {
              toast('登录失败：' + cur.error, 'error');
              resetLoginState();
            }
            if (state.page === 'accounts') loadPage('accounts', { silent: true });
          }
        }).catch(function () { /* 忽略瞬时错误 */ });
      }, 1000);
    }
  }

  /* ------------------------------------------------------------ 汇率 */
  function renderRates() {
    var data = state.data.rates;
    document.getElementById('topActions').innerHTML =
      '<select class="select" id="rateBaseSelect" title="选择汇率基准货币">' +
      (data.supported || ['CNY', 'USD', 'EUR', 'GBP', 'JPY', 'KRW']).map(function (code) {
        return '<option value="' + code + '"' + (code === data.base ? ' selected' : '') + '>' + code + ' ' + (BASE_SYMBOLS[code] || '') + '</option>';
      }).join('') + '</select>' +
      '<button class="btn primary" id="rateRefresh">立即刷新汇率</button><button class="btn ghost" id="rateReload">刷新</button>';
    document.getElementById('rateBaseSelect').onchange = function (e) {
      api('/api/config', { method: 'POST', body: { base_currency: e.target.value } })
        .then(function () { toast('基准货币已切换为 ' + e.target.value + '，报价已按新汇率重算', 'success'); loadPage('rates'); })
        .catch(function (err) { toast(err.message, 'error'); });
    };
    document.getElementById('rateRefresh').onclick = function () { runJob('/api/jobs/rates-refresh', {}, '刷新汇率'); };
    document.getElementById('rateReload').onclick = function () { loadPage('rates'); };
    document.getElementById('pageSub').textContent = '基准 ' + data.base + ' · 今日 ' + data.today;
    var rows = data.rows.map(function (r) {
      return '<tr><td><b>' + esc(r.currency) + '</b>' + (r.is_base ? ' <span class="chip blue">基准</span>' : '') + '</td><td class="mono">' + Number(r.rate).toFixed(6) + '</td><td>' + esc(r.source_text) + '</td><td class="mono">' + esc(r.rate_date) + '</td><td>' + (r.is_base ? '<span class="chip blue">基准货币</span>' : (r.stale ? '<span class="chip yellow">历史缓存</span>' : '<span class="chip green">今日生效</span>')) + '</td></tr>';
    }).join('');
    document.getElementById('page').innerHTML =
      '<div class="card" style="margin-bottom:14px"><div class="muted small" style="line-height:1.9">当前基准货币 <b>' + esc(data.base) + ' ' + esc(data.base_symbol || '') + '</b>（可选 CNY / HKD / TWD / USD / EUR / GBP / JPY / CAD，默认 CNY）。所有比价金额与容差均按基准货币展示；每天首次同步会自动联网获取今日汇率并复用当日缓存。</div>' +
      (data.source_note ? '<div class="muted small" style="line-height:1.9;margin-top:6px">' + esc(data.source_note) + (data.source_url ? ' 接口：<span class="mono">' + esc(data.source_url) + '</span>' : '') + '</div>' : '') +
      '</div>' +
      '<div class="card">' + (data.rows.length
        ? '<table class="table"><thead><tr><th>货币</th><th>1 单位货币 = ? ' + esc(data.base) + '</th><th>来源</th><th>汇率日期</th><th>状态</th></tr></thead><tbody>' + rows + '</tbody></table>'
        : '<div class="empty"><h3>还没有汇率数据</h3><p>点右上角“立即刷新汇率”联网获取，或先扫描愿望单自动获取。</p></div>') + '</div>';
  }

  /* ------------------------------------------------------------ 设置 */
  function renderSettings() {
    var d = state.data.config;
    document.getElementById('topActions').innerHTML = '<button class="btn ghost" id="cfgReload">刷新</button>';
    document.getElementById('cfgReload').onclick = function () { loadPage('settings'); };
    document.getElementById('pageSub').textContent = 'v' + d.version;
    var baseOptions = (d.exchange && d.exchange.supported_currencies ? d.exchange.supported_currencies : ['CNY', 'USD', 'EUR', 'GBP', 'JPY', 'KRW']).map(function (code) {
      return '<option value="' + code + '"' + (code === (d.exchange && d.exchange.base_currency || 'CNY') ? ' selected' : '') + '>' + code + ' ' + (BASE_SYMBOLS[code] || '') + '</option>';
    }).join('');
    document.getElementById('page').innerHTML =
      '<div class="settings-grid">' +
      '<div class="card"><div class="card-title">常用设置</div>' +
      '<div class="field"><label>汇率基准货币（exchange.base_currency，默认 CNY）</label><select class="select" id="cfgBase">' + baseOptions + '</select><div class="hint">选择后会自动联网获取以该货币为基准的汇率，并重算全部历史报价；愿望单最低价、容差与商店比价均随之切换。</div></div>' +
      '<div class="field"><label>HTTP 代理（http.proxy）</label><input class="input" id="cfgProxy" value="' + esc(d.http.proxy || '') + '" placeholder="例如 http://127.0.0.1:7890（留空则自动读取系统代理 / 环境变量）"><div class="hint">Steam 接口、账号登录（api.steampowered.com）、商店搜索与图片下载都会使用代理。<b>留空时会自动读取 Windows 系统代理</b>（Clash / v2rayN 等开启「系统代理」即可生效），再退回环境变量；仍登录失败时请在这里手动填写代理端口。</div>' +
      '<div class="py-token-status ' + (d.http && d.http.effective_proxy ? 'ok' : 'warn') + '" style="margin-top:6px">当前生效代理：' + esc((d.http && d.http.effective_proxy) || '未使用代理（直连）') + (d.http && d.http.proxy_source ? ' · 来源：' + esc(d.http.proxy_source) : '') + '</div></div>' +
      '<div class="field"><label>愿望单比价容差（wishlist.price_tolerance_cny，基准货币单位）</label><input class="input" id="cfgTol" type="number" step="0.01" min="0" value="' + Number(d.wishlist.price_tolerance_cny).toFixed(2) + '"><div class="hint">报价与最低价之差不超过此值的账号视为“目标账号”，会被加入/保留在愿望单；默认 1.00（含等号）。</div></div>' +
      '<div class="field"><label>Steam 安装目录（steam.install_path，可留空自动探测）</label><input class="input" id="cfgSteam" value="' + esc(d.steam.install_path || '') + '" placeholder="例如 E:/Steam"></div>' +
      '<div class="field"><label>SteamPY 第三方价格（steampy.com · 实时数据 · 可关闭）</label>' +
      '<label class="toggle-chip' + (d.steampy && d.steampy.enabled ? ' on' : '') + '"><input type="checkbox" id="cfgSteampyEnabled"' + (d.steampy && d.steampy.enabled ? ' checked' : '') + '><span class="switch"></span><span>开启 SteamPY 实时价格与低价 Key 监控</span></label>' +
      '<div class="hint">开关即时生效。开启后自动启动实时扫描：<b>最多 ' + (d.steampy ? d.steampy.live_rounds : 5) + ' 轮，每轮完成后间隔 ' + (d.steampy ? d.steampy.live_interval_seconds : 60) + ' 秒，之后自动停止</b>；如需继续请手动点「启动实时扫描」。SteamPY 价格不缓存，均为实时数据（仅复用 Steam 购买选项列表）。关闭后不会访问 steampy.com。</div></div>' +
      '<div class="field-row"><div class="field"><label>低价 Key 阈值（%，默认 70）</label><input class="input" id="cfgSteampyRatio" type="number" min="5" max="99" step="1" value="' + (d.steampy ? d.steampy.threshold_pct : 70) + '"><div class="hint">SteamPY 有效 CDK 价 ≤ 参照价 × 该比例时提示“低价 Key”（0.10 占位价不计）。</div></div>' +
      '<div class="field"><label>SteamPY 本地登录态（自动获取，无需手填）</label>' +
      '<div class="py-token-status ' + (d.steampy && d.steampy.token_ok ? 'ok' : 'warn') + '">' +
      (d.steampy && d.steampy.token_ok ? '✓ ' : '! ') + esc((d.steampy && d.steampy.token_source) || '尚未检测到本地 SteamPY 登录态') + '</div>' +
      '<div class="hint">程序会自动从本机 Edge/Chrome 浏览器存储读取并验证 SteamPY accessToken，用于获取<b>在售 CDK 报价前 5 名</b>；只需在浏览器登录过 steampy.com。若登录后仍提示未检测到，点下方「重新检测本地登录态」。</div></div>' +
      '<div class="field"><label>低价 Key 参照价（默认国区实际价格）</label><select class="select" id="cfgSteampyBaseline">' +
      '<option value="cn"' + (d.steampy && d.steampy.baseline === 'cn' ? ' selected' : '') + '>国区实际价格</option>' +
      '<option value="lowest"' + (d.steampy && d.steampy.baseline === 'lowest' ? ' selected' : '') + '>所有地区账户最低价</option></select>' +
      '<div class="hint">决定“低于现价”与“低价 Key”的比较基准；无国区报价时自动回退所有地区账户最低价。</div></div></div>' +
      '<div style="display:flex;gap:8px;flex-wrap:wrap"><button class="btn primary" id="cfgSave">保存设置</button>' +
      '<button class="btn ghost" id="cfgSteampyDetect">重新检测本地登录态</button>' +
      '<button class="btn ghost" id="cfgSteampyLive">启动实时扫描（最多 5 轮 · 每轮间隔 1 分钟）</button></div></div>' +
      '<div class="card"><div class="card-title">程序信息</div><div class="kv">' +
      '<div class="k">版本</div><div class="v">v' + esc(d.version) + '</div>' +
      '<div class="k">配置文件</div><div class="v mono">' + esc(d.config_path) + '</div>' +
      '<div class="k">数据目录</div><div class="v mono">' + esc(d.data_dir) + '</div>' +
      '<div class="k">请求限速</div><div class="v">' + d.http.min_delay_seconds + '–' + d.http.max_delay_seconds + ' 秒/请求，失败重试 ' + d.http.max_retries + ' 次</div>' +
      '<div class="k">登录超时</div><div class="v">等待登录 ' + d.steam.login_timeout_seconds + ' 秒（关闭等待 ' + d.steam.shutdown_timeout_seconds + ' 秒）</div>' +
      '</div></div></div>';
    document.getElementById('cfgSave').onclick = function () {
      var tolerance = parseFloat(document.getElementById('cfgTol').value);
      var payload = {
        base_currency: document.getElementById('cfgBase').value,
        proxy: document.getElementById('cfgProxy').value.trim(),
        install_path: document.getElementById('cfgSteam').value.trim(),
        steampy_enabled: document.getElementById('cfgSteampyEnabled').checked,
        steampy_baseline: document.getElementById('cfgSteampyBaseline').value
      };
      if (!isNaN(tolerance)) payload.tolerance_cny = tolerance;
      var pyRatioEl = document.getElementById('cfgSteampyRatio');
      var pyRatio = pyRatioEl ? parseFloat(pyRatioEl.value) : NaN;
      if (!isNaN(pyRatio)) payload.steampy_low_ratio = pyRatio;
      api('/api/config', { method: 'POST', body: payload }).then(function (res) {
        toast('设置已保存' + (res.saved && res.saved.length ? '：' + res.saved.join('、') : ''), 'success');
        if (res.live_job) toast('已开启 SteamPY 实时扫描（最多 5 轮，每轮间隔 1 分钟后自动停止）', 'info');
        else if (res.live_job_error) toast(res.live_job_error, 'warn');
        state.data.config = res.config;
        renderSettings();
      }).catch(function (err) { toast(err.message, 'error'); });
    };
    var pyEnabledEl = document.getElementById('cfgSteampyEnabled');
    if (pyEnabledEl) pyEnabledEl.onchange = function () {
      pyEnabledEl.closest('label').classList.toggle('on', pyEnabledEl.checked);
      api('/api/config', { method: 'POST', body: { steampy_enabled: pyEnabledEl.checked } }).then(function (res) {
        toast(pyEnabledEl.checked ? 'SteamPY 已开启（实时扫描已启动，最多 5 轮）' : 'SteamPY 已关闭，不再访问 steampy.com', 'success');
        if (res.live_job_error) toast(res.live_job_error, 'warn');
        state.data.config = res.config;
        renderSettings();
      }).catch(function (err) { pyEnabledEl.checked = !pyEnabledEl.checked; toast(err.message, 'error'); });
    };
    var pyBaseEl = document.getElementById('cfgSteampyBaseline');
    if (pyBaseEl) pyBaseEl.onchange = function () {
      api('/api/config', { method: 'POST', body: { steampy_baseline: pyBaseEl.value } }).then(function (res) {
        toast('低价 Key 参照价已切换为：' + (pyBaseEl.value === 'cn' ? '国区实际价格' : '所有地区账户最低价'), 'success');
        state.data.config = res.config;
      }).catch(function (err) { toast(err.message, 'error'); });
    };
    var pyDetectBtn = document.getElementById('cfgSteampyDetect');
    if (pyDetectBtn) pyDetectBtn.onclick = function () {
      pyDetectBtn.disabled = true;
      api('/api/steampy/detect-token', { method: 'POST', body: {}, timeoutMs: 30000 }).then(function (res) {
        toast(res.ok ? '已从本机浏览器自动获取 SteamPY 登录态' : (res.source || '未检测到本地登录态'), res.ok ? 'success' : 'warn');
        state.data.config = res.config;
        renderSettings();
      }).catch(function (err) { toast(err.message, 'error'); pyDetectBtn.disabled = false; });
    };
    var pyLiveBtn = document.getElementById('cfgSteampyLive');
    if (pyLiveBtn) pyLiveBtn.onclick = function () {
      api('/api/jobs/steampy-live', { method: 'POST', body: {} }).then(function () {
        toast('SteamPY 实时扫描已启动（最多 5 轮，每轮间隔 1 分钟后自动停止）', 'success');
        location.hash = 'queue';
      }).catch(function (err) { toast(err.message, 'error'); });
    };
  }

  /* ------------------------------------------------------------ 服务诊断与异常弹窗 */
  function diagProxyText(p) {
    if (!p) return '未检测';
    if (!p.enabled) return '未启用';
    return '启用 ' + (p.server || '(地址未填写)') + (p.bypass_local ? '（已绕过本地）' : '（未绕过本地！）');
  }

  function defaultDiagSuggestions() {
    return [
      '确认启动服务的 cmd 窗口仍然开着；关闭窗口后服务会一起退出，请重新运行 开始使用.cmd。',
      '若页面一直显示“连接中”：直接访问 http://127.0.0.1:8765/api/health ，能返回 {"ok": true} 说明服务正常，是浏览器或代理拦截了本地地址；请把 127.0.0.1、localhost 加入代理软件/扩展的绕过列表，或暂时关闭代理后刷新。',
      '如果端口被占用：程序会自动改用 8766、8767… 并以 cmd 窗口显示的地址为准，也可运行 steam-manager.exe gui --port 8766 指定端口。',
      '仍无法解决：点“复制诊断信息”或“下载诊断报告”反馈日志，也可点“打开日志目录”查看当日 gui 日志。'
    ];
  }

  function formatDiagnosticsClient(report, options) {
    options = options || {};
    var lines = [];
    lines.push('steam游戏管家 诊断信息');
    lines.push('问题：' + (options.summary || '未知'));
    lines.push('时间：' + new Date().toLocaleString());
    lines.push('页面：' + location.href);
    if (report && report.time) {
      var svc = report.service || {};
      lines.push('版本：v' + (report.version || '?') + '  诊断时间：' + report.time);
      lines.push('服务地址：' + (svc.url || '-') + '  端口：' + (svc.port || '-') + '  自检可达：' + svc.reachable);
      lines.push('PID：' + report.pid + '  日志文件：' + (report.log_file || '-'));
      lines.push('Windows 系统代理：' + diagProxyText(report.system_proxy) + '  环境变量代理：' + JSON.stringify(report.env_proxy || {}));
      if (report.warnings && report.warnings.length) {
        lines.push(''); lines.push('【检测到的异常】');
        report.warnings.forEach(function (w) { lines.push('- ' + w); });
      }
      if (report.suggestions && report.suggestions.length) {
        lines.push(''); lines.push('【排查建议】');
        report.suggestions.forEach(function (s, i) { lines.push((i + 1) + '. ' + s); });
      }
      if (report.failed_jobs && report.failed_jobs.length) {
        lines.push(''); lines.push('【最近失败任务】');
        report.failed_jobs.forEach(function (j) { lines.push('- ' + (j.finished_at || '') + ' ' + (j.title || '') + '：' + (j.error || '')); });
      }
      if (report.log_tail && report.log_tail.length) {
        lines.push(''); lines.push('【最近日志】'); lines.push(report.log_tail.slice(-30).join('\n'));
      }
    } else {
      lines.push('未能获取后端诊断：' + (options.error || '本地服务不可达'));
      lines.push('浏览器：' + navigator.userAgent);
      lines.push('在线状态：' + (navigator.onLine ? 'online' : 'offline'));
    }
    if (options.job && options.job.lines && options.job.lines.length) {
      lines.push(''); lines.push('【任务日志：' + (options.job.title || '') + '】');
      lines.push(options.job.lines.slice(-40).map(function (l) { return (l.time || '') + ' [' + (l.level || 'info') + '] ' + (l.text || ''); }).join('\n'));
    }
    return lines.join('\n');
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { return true; }).catch(function () { return false; });
    }
    try {
      var ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.left = '-9999px';
      document.body.appendChild(ta); ta.select();
      var ok = document.execCommand('copy');
      document.body.removeChild(ta);
      return Promise.resolve(!!ok);
    } catch (e) { return Promise.resolve(false); }
  }

  function renderDiagnosticsBody(options, report, fetchError) {
    var body = document.getElementById('diagBody');
    if (!body) return;
    var html = '';
    if (options && options.summary) html += '<div class="diag-problem"><b>问题描述：</b>' + esc(options.summary) + '</div>';
    if (report) {
      var svc = report.service || {};
      var gw = svc.gateway || {};
      html += '<div class="diag-grid">' +
        '<div><span class="k">本地服务</span><span class="v">' + esc(svc.url || '-') + (svc.reachable ? ' · <b style="color:#c9ec67">自检可达</b>' : ' · <b style="color:#ffada7">自检不可达</b>') + '</span></div>' +
        '<div><span class="k">商店网关</span><span class="v">' + esc(gw.origin || '-') + '</span></div>' +
        '<div><span class="k">进程 PID</span><span class="v">' + esc(report.pid || '-') + ' · 启动于 ' + esc(svc.started_at || '-') + '</span></div>' +
        '<div><span class="k">Windows 系统代理</span><span class="v">' + esc(diagProxyText(report.system_proxy)) + '</span></div>' +
        '<div><span class="k">环境变量代理</span><span class="v mono">' + esc(JSON.stringify(report.env_proxy || {})) + '</span></div>' +
        '<div><span class="k">日志文件</span><span class="v mono">' + esc(report.log_file || '-') + '</span></div>' +
        '</div>';
      if (report.warnings && report.warnings.length) {
        html += '<div class="diag-warn"><b>检测到的异常</b>' + report.warnings.map(function (w) { return '<div>• ' + esc(w) + '</div>'; }).join('') + '</div>';
      }
      var suggestions = (report.suggestions && report.suggestions.length) ? report.suggestions : defaultDiagSuggestions();
      html += '<div class="diag-suggest"><b>解决方案 / 排查建议</b><ol>' + suggestions.map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('') + '</ol></div>';
      if (report.failed_jobs && report.failed_jobs.length) {
        html += '<div class="diag-sub">最近失败任务</div><div class="diag-fail">' + report.failed_jobs.slice(0, 5).map(function (j) {
          return '<div><span class="muted">' + esc(j.finished_at || '') + '</span> ' + esc(j.title || '') + '：<span style="color:#ffb1ab">' + esc(j.error || '') + '</span></div>';
        }).join('') + '</div>';
      }
      var tail = (report.log_tail || []).slice(-25);
      html += '<div class="diag-sub">最近日志（' + esc(report.log_file || '') + '）</div><pre class="diag-log" id="diagLog">' + esc(tail.join('\n') || '（暂无日志）') + '</pre>';
    } else {
      html += '<div class="diag-warn"><b>无法获取后端诊断信息</b><div>' + esc((fetchError && fetchError.message) || '本地服务不可达，可能是服务已关闭、端口被占用或请求被代理拦截。') + '</div></div>';
      html += '<div class="diag-suggest"><b>解决方案 / 排查建议</b><ol>' + defaultDiagSuggestions().map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('') + '</ol></div>';
      html += '<div class="diag-sub">浏览器侧信息</div><div class="diag-grid">' +
        '<div><span class="k">页面地址</span><span class="v mono">' + esc(location.href) + '</span></div>' +
        '<div><span class="k">在线状态</span><span class="v">' + (navigator.onLine ? 'online' : 'offline') + '</span></div>' +
        '<div><span class="k">浏览器</span><span class="v">' + esc(navigator.userAgent) + '</span></div></div>';
    }
    if (options && options.job) {
      var job = options.job;
      var lastLines = (job.lines || []).slice(-25).map(function (line) {
        return '<div class="ln ' + esc(line.level) + '"><span class="tm">' + esc(line.time) + '</span><span class="tx">' + esc(line.text) + '</span></div>';
      }).join('');
      html += '<div class="diag-sub">任务日志：' + esc(job.title || '') + '</div><div class="job-log diag-job-log">' + (lastLines || '<div class="muted">暂无任务日志</div>') + '</div>';
    }
    body.innerHTML = html;
  }

  function openDiagnosticsModal(options) {
    options = options || {};
    openModal(
      '<div class="modal-head"><h3 class="modal-title">' + esc(options.title || '服务异常诊断') + '</h3>' +
      '<span class="muted small">问题、日志与解决方案；可随时关闭</span><button class="modal-close" data-close>×</button></div>' +
      '<div class="modal-body" id="diagBody"><div class="loading-box"><span class="spinner"></span>正在收集诊断信息…</div></div>' +
      '<div class="modal-foot">' +
      '<button class="btn ghost" id="diagRetry">重试连接</button>' +
      '<button class="btn ghost" id="diagCopy">复制诊断信息</button>' +
      '<button class="btn ghost" id="diagDownload">下载诊断报告</button>' +
      '<button class="btn ghost" id="diagOpenLog">打开日志目录</button>' +
      '<button class="btn primary" data-close>关闭</button></div>',
      { wide: true }
    );
    var currentReport = null;
    var currentError = null;
    api('/api/diagnostics', { timeoutMs: 5000 }).then(function (report) {
      currentReport = report;
      renderDiagnosticsBody(options, report, null);
    }).catch(function (err) {
      currentError = err;
      renderDiagnosticsBody(options, null, err);
    });
    document.getElementById('diagRetry').onclick = function () {
      toast('正在重新检测本地服务…', 'info');
      closeModal();
      checkHealth(1).then(function () { loadPage(state.page || 'home'); }).catch(function () { /* 诊断弹窗会提示 */ });
    };
    document.getElementById('diagCopy').onclick = function () {
      var text = formatDiagnosticsClient(currentReport, {
        summary: options.summary,
        error: currentError ? currentError.message : '',
        job: options.job
      });
      copyText(text).then(function (ok) { toast(ok ? '诊断信息已复制到剪贴板' : '复制失败，请手动选择日志文本复制', ok ? 'success' : 'warn'); });
    };
    document.getElementById('diagDownload').onclick = function () { window.open('/api/diagnostics/export', '_blank'); };
    document.getElementById('diagOpenLog').onclick = function () {
      api('/api/diagnostics/open-log', { method: 'POST', body: {}, timeoutMs: 5000 }).then(function (res) {
        toast(res.opened ? ('已打开日志目录：' + res.path) : ('无法自动打开：' + (res.error || res.path)), res.opened ? 'success' : 'warn');
      }).catch(function (err) { toast(err.message, 'error'); });
    };
  }

  function checkHealth(retries) {
    return api('/api/health', { timeoutMs: 4000 }).then(function (info) {
      var ver = document.getElementById('versionLabel');
      if (ver) ver.textContent = 'v' + info.version + ' · 本地控制台' + (info.port ? ' · 端口 ' + info.port : '');
      var st = document.getElementById('sideStatus');
      if (st) {
        st.textContent = '服务运行中 · 仅本机可访问';
        st.classList.remove('conn-bad');
        st.onclick = null;
      }
      state.diagAutoShown = false;
      return info;
    }).catch(function (err) {
      if (retries > 0) {
        return new Promise(function (resolve) { setTimeout(resolve, 800); }).then(function () { return checkHealth(retries - 1); });
      }
      var st = document.getElementById('sideStatus');
      if (st) {
        st.textContent = '连接异常 · 点击查看诊断';
        st.classList.add('conn-bad');
        st.onclick = function () { openDiagnosticsModal({ title: '无法连接本地服务', summary: err.message }); };
      }
      if (!state.diagAutoShown) {
        state.diagAutoShown = true;
        openDiagnosticsModal({ title: '无法连接本地服务', summary: err.message });
      }
      throw err;
    });
  }

  /* ------------------------------------------------------------ 启动 */
  function init() {
    $$('#nav .nav-item').forEach(function (item) {
      item.addEventListener('click', function (event) {
        event.preventDefault();
        var page = item.dataset.page;
        if (location.hash === '#' + page) loadPage(page);
        else location.hash = page;
      });
    });
    var railMap = { railScan: ['/api/jobs/wishlist-scan', '扫描愿望单并比价'], railApply: null, railLib: ['/api/jobs/library-scan', '扫描游戏库'], railRates: ['/api/jobs/rates-refresh', '刷新汇率'] };
    Object.keys(railMap).forEach(function (id) {
      var el = document.getElementById(id);
      if (!el) return;
      el.onclick = function () {
        if (id === 'railApply') confirmApplyWishlist();
        else runJob(railMap[id][0], {}, railMap[id][1]);
      };
    });
    ['railJobs', 'headerJobsBtn'].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.onclick = function () { location.hash = 'jobs'; };
    });
    window.addEventListener('message', onStoreMessage);
    window.addEventListener('hashchange', function () {
      var parsed = parseHash();
      var page = PAGE_TITLES[parsed.page] ? parsed.page : 'home';
      var wantedStore = page === 'store' && !!(parsed.params.get('appid') || parsed.params.get('u') || parsed.params.get('url'));
      applyHashTarget(page, parsed.params);
      if (wantedStore) {
        if (document.getElementById('storeFrame') && state.page === 'store') { openStoreUrl(state.store.url); return; }
        loadPage('store');
        return;
      }
      if (page !== state.page || !state.data[page]) loadPage(page);
    });
    checkHealth(1).catch(function () { /* 连接异常时诊断弹窗已给出提示 */ });
    refreshJobs();
    var parsedInit = parseHash();
    var initial = PAGE_TITLES[parsedInit.page] ? parsedInit.page : 'home';
    applyHashTarget(initial, parsedInit.params);
    state.page = initial;
    loadPage(initial);
  }

  function parseHash() {
    var raw = (location.hash || '#home').replace(/^#/, '') || 'home';
    var parts = raw.split('?');
    return { page: parts[0] || 'home', params: new URLSearchParams(parts[1] || '') };
  }
  function applyHashTarget(page, params) {
    if (page !== 'store') return;
    var u = params.get('u') || params.get('url');
    var appid = params.get('appid');
    if (u) state.store.url = u;
    else if (appid) state.store.url = 'https://store.steampowered.com/app/' + String(appid).replace(/\D/g, '') + '/?l=schinese';
    if (state.store.url) state.store.appid = extractAppId(state.store.url);
  }

  document.addEventListener('DOMContentLoaded', init);
})();
