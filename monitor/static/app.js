(() => {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = 'monitor:token';
  const LOG_POLL_MS = 1500;
  const LOG_FILES_REFRESH_MS = 10000;
  const BUFFER_MAX = 5000;
  const TRIM_BATCH = 1000;
  const LOG_LABELS = ['chat', 'serve', 'proxy-backend', 'proxy-mcp', 'proxy-se', 'proxy-openapi'];
  let token = localStorage.getItem(TOKEN_KEY) || '';
  let overviewPaused = false;
  let overviewTimer = null;
  let activeTab = 'overview';
  let historyRange = '15m';
  let logPaused = false;
  let logTimer = null;
  let logFilesTimer = null;
  let logActive = 'chat';
  let logOffset = -1;
  let logEntries = [];
  let logTrimmed = false;
  let logEpoch = 0;
  let logAvailable = [{ value: 'chat', label: 'ai-chat.log' }];
  let logFiles = [];

  async function api(path) {
    const res = await fetch(path, { headers: { Authorization: `Bearer ${token}` } });
    if (res.status === 401) {
      token = '';
      localStorage.removeItem(TOKEN_KEY);
      showLogin('令牌无效或已失效');
      throw new Error('unauthorized');
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  function showLogin(msg = '') {
    $('login-view').hidden = false;
    $('app-view').hidden = true;
    $('token-input').value = '';
    $('login-error').textContent = msg;
    stopOverview();
    stopLog();
  }

  function showApp() {
    $('login-view').hidden = true;
    $('app-view').hidden = false;
    if (activeTab === 'logs') {
      stopOverview();
      startLog();
    } else {
      stopLog();
      startOverview();
    }
  }

  $('token-submit').addEventListener('click', async () => {
    token = $('token-input').value.trim();
    if (!token) { $('login-error').textContent = '请输入令牌'; return; }
    try {
      await api('/api/overview');
      localStorage.setItem(TOKEN_KEY, token);
      showApp();
    } catch (e) {
      $('login-error').textContent = '令牌校验失败';
    }
  });
  $('logout-btn').addEventListener('click', () => {
    localStorage.removeItem(TOKEN_KEY);
    token = '';
    showLogin();
  });

  function statusLabel(status) {
    return status === 'critical' ? '严重' : status === 'warning' ? '告警' : '正常';
  }

  function setBadge(status) {
    const el = $('status-badge');
    el.textContent = statusLabel(status);
    el.className = `badge badge-${status}`;
  }

  function fmtNum(v, digits = 1, suffix = '') {
    return typeof v === 'number' && Number.isFinite(v) ? `${v.toFixed(digits)}${suffix}` : '—';
  }

  function renderOverview(data) {
    setBadge(data.status || 'ok');
    $('last-update').textContent = data.ts ? `更新 ${new Date(data.ts).toLocaleTimeString()}` : '';
    const h = data.host || {};
    $('kpi-cpu').textContent = fmtNum(h.cpu_pct, 1, '%');
    $('kpi-mem').textContent = fmtNum(h.mem_available_pct, 1, '%');
    const disks = h.disks || [];
    const deploy = disks.find(d => d.is_deploy_disk) || disks[0];
    $('kpi-disk').textContent = deploy ? `${deploy.device || ''} ${fmtNum(deploy.free_pct, 1, '%')}` : '—';
    const items = (data.services || {}).items || {};
    const ps = items.proxy || {}, bs = items.backend || {};
    $('kpi-services').textContent = `${ps.status || '—'} / ${bs.status || '—'}`;
    const db = data.database || {};
    $('kpi-db').textContent = db.ok ? fmtNum(db.ping_ms, 1, ' ms') : '不可用';
    const batch = data.batch || {};
    $('kpi-batch').textContent = `运行 ${batch.running ?? 0} / 排队 ${batch.pending ?? 0}`;
    const oc = items.opencode || {};
    $('kpi-opencode').textContent = oc.status === 'ok' ? (oc.detail || '正常') : (oc.status || '—');
    const alerts = data.alerts || [];
    $('kpi-alerts').textContent = String(alerts.length);

    const grid = $('service-grid');
    grid.innerHTML = '';
    for (const [key, item] of Object.entries(items)) {
      const div = document.createElement('div');
      div.className = `service-item ${item.status || ''}`;
      const title = document.createElement('strong');
      title.textContent = `${item.label || key} · ${item.status || '—'}`;
      const detail = document.createElement('div');
      detail.textContent = `${item.http_status ? 'HTTP ' + item.http_status + ' · ' : ''}${item.latency_ms != null ? item.latency_ms + ' ms' : ''} ${item.detail || ''}`.trim();
      div.append(title, detail);
      grid.appendChild(div);
    }
    const tbody = $('process-table').querySelector('tbody');
    tbody.innerHTML = '';
    const roles = (data.processes || {}).roles || {};
    for (const [role, p] of Object.entries(roles)) {
      const tr = document.createElement('tr');
      const vals = [p.label || role, p.status || '—', (p.pids || []).join(','), fmtNum(p.cpu_pct, 1), fmtNum(p.rss_mb, 1),
        p.threads ?? '—', p.handles ?? '—', p.uptime_sec != null ? `${p.uptime_sec}s` : '—'];
      for (const v of vals) {
        const td = document.createElement('td');
        td.textContent = String(v);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    const dbPanel = $('db-panel');
    dbPanel.innerHTML = '';
    const kv = [
      ['PG 连接', `${db.connections ?? '—'} / ${db.max_connections ?? '—'}`],
      ['锁等待', `${db.lock_waiting ?? '—'}`],
      ['idle in transaction', `${db.idle_in_transaction ?? '—'}`],
      ['最长事务(s)', fmtNum(db.max_xact_sec, 1)],
      ['批 failed(1h)', `${batch.failed_1h ?? '—'}`],
      ['租约心跳(s)', `${batch.lease_age_sec ?? '—'}`],
      ['outbox', `${(batch.outbox_pending ?? 0) + (batch.outbox_failed ?? 0)}`],
      ['线程/SSE', data.runtime ? `${data.runtime.threads?.total ?? '—'} / ${data.runtime.sse?.active ?? '—'}` : '—'],
    ];
    for (const [k, v] of kv) {
      const s = document.createElement('div');
      s.textContent = `${k}: ${v}`;
      dbPanel.appendChild(s);
    }
    const alertBox = $('alerts-list');
    alertBox.innerHTML = '';
    if (!alerts.length) {
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.textContent = '当前无活动告警';
      alertBox.appendChild(empty);
    } else {
      for (const a of alerts) {
        const d = document.createElement('div');
        d.className = `alert-item ${a.severity}`;
        d.textContent = `[${a.severity}] ${a.message}${a.value != null ? `（当前 ${a.value}）` : ''}`;
        alertBox.appendChild(d);
      }
    }
    const rec = $('recent-errors');
    const errs = (data.logs || {}).recent_errors || [];
    rec.textContent = errs.length ? errs.map(e => `[${e.source}] ${e.line}`).join('\n') : '暂无异常日志摘要';
  }

  function drawHistory(data) {
    const box = $('history-chart');
    box.innerHTML = '';
    const metrics = Object.keys(data.series || {});
    if (!metrics.length) { box.textContent = '暂无历史数据'; return; }
    const width = 1000, height = 180, pad = 24;
    const points = (data.series[metrics[0]] || []).map(p => p.avg);
    if (!points.length) { box.textContent = '暂无历史数据'; return; }
    const min = Math.min(...points), max = Math.max(...points);
    const span = max - min || 1;
    const coords = points.map((v, i) => {
      const x = pad + (points.length === 1 ? 0 : (width - pad * 2) * i / (points.length - 1));
      const y = height - pad - (height - pad * 2) * ((v - min) / span);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('preserveAspectRatio', 'none');
    const poly = document.createElementNS(ns, 'polyline');
    poly.setAttribute('points', coords);
    poly.setAttribute('fill', 'none');
    poly.setAttribute('stroke', '#2563eb');
    poly.setAttribute('stroke-width', '2');
    svg.appendChild(poly);
    const label = document.createElementNS(ns, 'text');
    label.setAttribute('x', String(pad));
    label.setAttribute('y', '16');
    label.setAttribute('font-size', '12');
    label.setAttribute('fill', '#475569');
    label.textContent = `${metrics[0]} · min ${min.toFixed(1)} / max ${max.toFixed(1)}`;
    svg.appendChild(label);
    box.appendChild(svg);
  }

  async function refreshHistory() {
    try {
      const metrics = ['host.cpu_pct', 'host.mem_available_pct', 'batch.running', 'db.ping_ms'];
      const data = await api(`/api/history?metrics=${encodeURIComponent(metrics.join(','))}&range=${historyRange}`);
      // 若多条都无数据则退回单指标
      if (Object.values(data.series || {}).every(arr => !arr.length)) {
        const single = await api(`/api/history?metrics=host.cpu_pct&range=${historyRange}`);
        drawHistory(single);
      } else {
        drawHistory(data);
      }
    } catch { /* 保留旧图 */ }
  }

  async function refreshOverview() {
    if (overviewPaused || document.hidden) return;
    try {
      const data = await api('/api/overview');
      renderOverview(data);
    } catch (e) {
      if (e.message !== 'unauthorized') $('status-badge').textContent = '连接中断';
    }
  }

  function startOverview() {
    stopOverview();
    void refreshOverview();
    void refreshHistory();
    overviewTimer = setInterval(() => { void refreshOverview(); }, 3000);
  }
  function stopOverview() {
    if (overviewTimer) { clearInterval(overviewTimer); overviewTimer = null; }
  }
  $('refresh-btn').addEventListener('click', () => { void refreshOverview(); void refreshHistory(); });
  $('pause-refresh-btn').addEventListener('click', () => {
    overviewPaused = !overviewPaused;
    $('pause-refresh-btn').textContent = overviewPaused ? '继续刷新' : '暂停刷新';
  });
  $('history-range').addEventListener('change', (e) => {
    historyRange = e.target.value;
    void refreshHistory();
  });

  // ---- logs ----
  function logStatusText() {
    const lines = logEntries.filter(e => e.kind === 'line');
    const kw = $('log-filter').value.trim().toLowerCase();
    const matched = kw ? lines.filter(e => e.text.toLowerCase().includes(kw)).length : lines.length;
    const status = $('log-status').dataset.status || 'ok';
    const label = status === 'ok' ? '实时' : status === 'waiting' ? '等待文件' : '连接中断';
    return `${label} · 命中 ${matched} / 共 ${lines.length} 行`;
  }
  function renderLogPane() {
    const pane = $('log-pane');
    const kw = $('log-filter').value.trim().toLowerCase();
    const prevScrollTop = pane.scrollTop;
    const nearBottom = pane.scrollTop + pane.clientHeight >= pane.scrollHeight - 24;
    const pinned = $('log-autoscroll').checked && nearBottom;
    pane.innerHTML = '';
    if (logTrimmed) {
      const m = document.createElement('div');
      m.className = 'log-line marker';
      m.textContent = '— 已裁剪更早日志 —';
      pane.appendChild(m);
    }
    for (const e of logEntries) {
      if (e.kind === 'line' && kw && !e.text.toLowerCase().includes(kw)) continue;
      const div = document.createElement('div');
      div.className = `log-line ${e.kind === 'marker' ? 'marker' : ''}`;
      div.textContent = e.text;
      pane.appendChild(div);
    }
    if (pinned) pane.scrollTop = pane.scrollHeight;
    else pane.scrollTop = prevScrollTop;
    $('log-status').textContent = logStatusText();
  }
  async function refreshLogFiles() {
    if (document.hidden || !token) return;
    try {
      const data = await api('/api/logs/files');
      logFiles = data.files || [];
      const usable = logFiles.filter(f => f.exists && f.size > 0)
        .map(f => ({ value: f.name, label: f.label || f.name }));
      logAvailable = usable.length ? usable : [{ value: 'chat', label: 'ai-chat.log' }];
      if (!logAvailable.some(o => o.value === logActive)) {
        logActive = logAvailable[0].value;
        switchLogFile(logActive);
      }
      renderLogFileButtons();
    } catch { /* keep old */ }
  }
  function renderLogFileButtons() {
    const box = $('log-files');
    box.innerHTML = '';
    for (const opt of logAvailable) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = opt.label;
      btn.dataset.test = `file-${opt.value}`;
      btn.className = opt.value === logActive ? 'active' : '';
      btn.addEventListener('click', () => switchLogFile(opt.value));
      box.appendChild(btn);
    }
  }
  async function pollLog() {
    if (document.hidden || logPaused || !token) return;
    const myEpoch = ++logEpoch;
    try {
      const r = await api(`/api/logs/tail?file=${encodeURIComponent(logActive)}&offset=${logOffset}&limit=300`);
      if (myEpoch !== logEpoch) return;
      if (r.missing) {
        $('log-status').dataset.status = 'waiting';
        renderLogPane();
        return;
      }
      $('log-status').dataset.status = 'ok';
      if (r.rotated && logOffset >= 0) {
        logEntries = [{ kind: 'marker', text: `— 文件已轮转，重新加载（${new Date().toLocaleTimeString()}） —` }];
        logTrimmed = false;
      }
      logOffset = r.offset;
      for (const text of (r.lines || [])) logEntries.push({ kind: 'line', text });
      if (logEntries.length > BUFFER_MAX) {
        logEntries.splice(0, TRIM_BATCH);
        logTrimmed = true;
      }
      renderLogPane();
    } catch (e) {
      if (myEpoch === logEpoch) {
        $('log-status').dataset.status = 'error';
        renderLogPane();
      }
    }
  }
  function stopLog() {
    if (logTimer) { clearInterval(logTimer); logTimer = null; }
    if (logFilesTimer) { clearInterval(logFilesTimer); logFilesTimer = null; }
  }
  function startLog() {
    stopLog();
    renderLogFileButtons();
    void refreshLogFiles();
    void pollLog();
    logTimer = setInterval(() => { void pollLog(); }, LOG_POLL_MS);
    logFilesTimer = setInterval(() => { void refreshLogFiles(); }, LOG_FILES_REFRESH_MS);
  }
  function switchLogFile(name) {
    logActive = name;
    logOffset = -1;
    logEntries = [];
    logTrimmed = false;
    $('log-status').dataset.status = 'ok';
    logEpoch++;
    renderLogFileButtons();
    renderLogPane();
    if (!logPaused) void pollLog();
  }
  $('log-pause-btn').addEventListener('click', () => {
    logPaused = !logPaused;
    $('log-pause-btn').textContent = logPaused ? '继续' : '暂停';
    if (logPaused) { if (logTimer) clearInterval(logTimer); logTimer = null; }
    else { void pollLog(); if (!logTimer) logTimer = setInterval(() => { void pollLog(); }, LOG_POLL_MS); }
  });
  $('log-filter').addEventListener('input', renderLogPane);
  $('log-autoscroll').addEventListener('change', renderLogPane);
  $('log-clear-btn').addEventListener('click', () => { logEntries = []; logTrimmed = false; renderLogPane(); });
  $('log-pane').addEventListener('scroll', () => {
    const el = $('log-pane');
    const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
    $('log-autoscroll').checked = nearBottom;
    $('log-to-bottom').hidden = nearBottom;
  });
  $('log-to-bottom').addEventListener('click', () => {
    $('log-autoscroll').checked = true;
    const el = $('log-pane');
    el.scrollTop = el.scrollHeight;
    $('log-to-bottom').hidden = true;
  });

  function switchTab(tab) {
    activeTab = tab;
    $('overview-view').hidden = tab !== 'overview';
    $('logs-view').hidden = tab !== 'logs';
    $('tab-overview').classList.toggle('active', tab === 'overview');
    $('tab-logs').classList.toggle('active', tab === 'logs');
    if (tab === 'overview') { startOverview(); stopLog(); }
    else { stopOverview(); startLog(); }
  }
  $('tab-overview').addEventListener('click', () => switchTab('overview'));
  $('tab-logs').addEventListener('click', () => switchTab('logs'));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { stopOverview(); stopLog(); }
    else if (token) {
      if (activeTab === 'overview') startOverview(); else startLog();
    }
  });

  async function boot() {
    if (!token) { showLogin(); return; }
    try {
      await api('/api/overview');
      showApp();
    } catch (e) {
      if (e.message !== 'unauthorized') showLogin('无法连接监控服务');
    }
  }
  boot();
})();
