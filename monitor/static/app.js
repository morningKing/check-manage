(() => {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = 'monitor:token';
  const LOG_POLL_MS = 1500;
  const LOG_FILES_REFRESH_MS = 10000;
  const BUFFER_MAX = 5000;
  const TRIM_BATCH = 1000;
  const LOG_LABELS = ['chat', 'serve', 'proxy-backend', 'proxy-mcp', 'proxy-se', 'proxy-openapi'];
  const KNOWN_SVC_KEYS = ['proxy', 'backend', 'openapi', 'mcp', 'opencode'];
  const KNOWN_PROC_ROLES = ['proxy', 'backend', 'openapi', 'mcp', 'opencode', 'suggest-editor', 'postgres'];
  let token = localStorage.getItem(TOKEN_KEY) || '';
  let overviewPaused = false;
  let overviewTimer = null;
  let activeTab = 'overview';
  let historyRange = '15m';
  let historyMetric = ($('history-metric') && $('history-metric').value) || 'host.cpu_pct';
  let plottedMetric = null;
  let historyData = null;
  let lastOverview = null;
  let historySeq = 0;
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

  function sevLabel(severity) {
    return severity === 'critical' ? '严重' : severity === 'warning' ? '警告'
      : severity === 'info' ? '信息' : (severity || '—');
  }

  function setBadge(status) {
    const el = $('status-badge');
    el.textContent = statusLabel(status);
    el.className = `badge badge-${status}`;
  }

  function fmtNum(v, digits = 1, suffix = '') {
    return typeof v === 'number' && Number.isFinite(v) ? `${v.toFixed(digits)}${suffix}` : '—';
  }

  function fmtTime(ts) {
    if (typeof ts !== 'number' || !Number.isFinite(ts)) return '—';
    const d = new Date(ts);
    return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString();
  }

  function serviceShort(item) {
    if (!item || !item.status) return '—';
    const lat = typeof item.latency_ms === 'number' ? ` ${item.latency_ms}ms` : '';
    return `${item.status}${lat}`;
  }

  function metricDisplayName(metric) {
    const select = $('history-metric');
    if (select && select.options) {
      const opt = Array.from(select.options).find(o => o.value === metric);
      if (opt) return opt.textContent;
    }
    return metric;
  }

  function buildHistoryMetricGroups(data) {
    const host = data.host || {};
    const groups = [{
      label: '主机',
      items: [
        ['host.cpu_pct', 'CPU %'],
        ['host.mem_available_pct', '内存可用 %'],
        ['host.swap_pct', 'Swap %'],
        ['host.net_sent_bps', '网络发送 B/s'],
        ['host.net_recv_bps', '网络接收 B/s'],
      ],
    }];
    const disks = host.disks || [];
    const diskItems = [];
    for (const disk of disks) {
      if (!disk || !disk.device) continue;
      diskItems.push([`disk.${disk.device}.free_pct`, `磁盘 ${disk.device} 剩余 %`]);
    }
    if (diskItems.length) groups.push({ label: '磁盘', items: diskItems });
    const svcItems = (data.services || {}).items || {};
    const svcMetrics = [];
    for (const key of KNOWN_SVC_KEYS) {
      const item = svcItems[key];
      if (!item) continue;
      svcMetrics.push([`svc.${key}.latency_ms`, `${item.label || key} 延迟 ms`]);
    }
    if (!svcMetrics.length) {
      svcMetrics.push(['svc.proxy.latency_ms', 'Proxy 延迟 ms'],
        ['svc.backend.latency_ms', '主后端延迟 ms']);
    }
    groups.push({ label: '探针延迟', items: svcMetrics });
    groups.push({
      label: '批任务',
      items: [
        ['batch.running', '运行中'],
        ['batch.pending', '排队'],
        ['batch.failed_1h', '最近 1h 失败'],
        ['batch.needs_review', '待复核'],
        ['batch.attempts_running', '尝试运行'],
        ['batch.outbox_pending', 'outbox 待处理'],
      ],
    });
    groups.push({
      label: '后端运行时',
      items: [
        ['runtime.threads_total', '线程数'],
        ['runtime.sse_active', 'SSE 活跃'],
        ['runtime.hub_count', 'Hub 数量'],
      ],
    });
    groups.push({
      label: '数据库',
      items: [['db.ping_ms', 'DB 延迟 ms'], ['db.connections', 'DB 连接数']],
    });
    const roles = (data.processes || {}).roles || {};
    const procMetrics = [];
    for (const role of KNOWN_PROC_ROLES) {
      const p = roles[role];
      if (!p) continue;
      const name = p.label || role;
      procMetrics.push([`proc.${role}.cpu_pct`, `${name} CPU %`],
        [`proc.${role}.rss_mb`, `${name} RSS MB`],
        [`proc.${role}.threads`, `${name} 线程`]);
    }
    if (procMetrics.length) groups.push({ label: '进程', items: procMetrics });
    return groups;
  }

  function updateHistoryMetricOptions(data) {
    const select = $('history-metric');
    if (!select) return;
    const groups = buildHistoryMetricGroups(data);
    const sig = JSON.stringify(groups);
    if (select.dataset.sig === sig) return;
    select.dataset.sig = sig;
    const current = historyMetric || select.value || 'host.cpu_pct';
    select.innerHTML = '';
    const values = [];
    for (const group of groups) {
      const og = document.createElement('optgroup');
      og.label = group.label;
      for (const [value, label] of group.items) {
        const opt = document.createElement('option');
        opt.value = value;
        opt.textContent = label;
        og.appendChild(opt);
        values.push(value);
      }
      select.appendChild(og);
    }
    if (values.includes(current)) {
      select.value = current;
      historyMetric = current;
    } else {
      historyMetric = values[0] || 'host.cpu_pct';
      select.value = historyMetric;
      if (token && activeTab === 'overview') void refreshHistory();
    }
  }

  function metricCurrentValue(data, metric) {
    if (!data || !metric) return null;
    if (metric.startsWith('host.')) {
      const value = (data.host || {})[metric.slice(5)];
      return typeof value === 'number' ? value : null;
    }
    if (metric.startsWith('disk.') && metric.endsWith('.free_pct')) {
      const dev = metric.slice(5, -9);
      const disk = (data.host && data.host.disks ? data.host.disks : []).find(d => String(d.device) === dev);
      return disk && typeof disk.free_pct === 'number' ? disk.free_pct : null;
    }
    if (metric.startsWith('svc.') && metric.endsWith('.latency_ms')) {
      const key = metric.slice(4, -11);
      const item = ((data.services || {}).items || {})[key];
      return item && typeof item.latency_ms === 'number' ? item.latency_ms : null;
    }
    if (metric.startsWith('db.')) {
      const value = (data.database || {})[metric.slice(3)];
      return typeof value === 'number' ? value : null;
    }
    if (metric.startsWith('batch.')) {
      const value = (data.batch || {})[metric.slice(6)];
      return typeof value === 'number' ? value : null;
    }
    if (metric === 'runtime.threads_total') {
      const rt = data.runtime || {};
      const value = rt.threads && typeof rt.threads.total === 'number' ? rt.threads.total : rt.threads_total;
      return typeof value === 'number' ? value : null;
    }
    if (metric === 'runtime.sse_active') {
      const rt = data.runtime || {};
      const value = rt.sse && typeof rt.sse.active === 'number' ? rt.sse.active : rt.sse_active;
      return typeof value === 'number' ? value : null;
    }
    if (metric === 'runtime.hub_count') {
      const rt = data.runtime || {};
      const value = typeof rt.opencodeHubs === 'number' ? rt.opencodeHubs : rt.hub_count;
      return typeof value === 'number' ? value : null;
    }
    if (metric.startsWith('proc.')) {
      const parts = metric.split('.');
      if (parts.length >= 3) {
        const role = parts[1];
        const field = parts.slice(2).join('.');
        const p = ((data.processes || {}).roles || {})[role] || {};
        return typeof p[field] === 'number' ? p[field] : null;
      }
    }
    return null;
  }

  function updateHistoryStats() {
    const box = $('history-stats');
    if (!historyData || !plottedMetric) { box.textContent = ''; return; }
    const series = (historyData.series || {})[plottedMetric] || [];
    if (!series.length) { box.textContent = ''; return; }
    const mins = series.map(p => (typeof p.min === 'number' ? p.min : p.avg));
    const maxs = series.map(p => (typeof p.max === 'number' ? p.max : p.avg));
    const min = Math.min(...mins);
    const max = Math.max(...maxs);
    const latest = series[series.length - 1];
    const current = metricCurrentValue(lastOverview, plottedMetric);
    box.textContent = `${metricDisplayName(plottedMetric)} (${plottedMetric}) · 当前 ${fmtNum(current, 1)} · 最小 ${fmtNum(min, 1)} · 最大 ${fmtNum(max, 1)} · 最新点 ${fmtNum(latest.avg, 1)} @ ${fmtTime(latest.ts)}`;
  }

  function drawHistory(data) {
    historyData = data;
    const box = $('history-chart');
    box.innerHTML = '';
    const seriesMap = data.series || {};
    const preferred = [historyMetric, 'host.cpu_pct'].filter((v, i, a) => v && a.indexOf(v) === i);
    let metric = preferred.find(m => (seriesMap[m] || []).length > 0)
      || Object.keys(seriesMap).find(m => (seriesMap[m] || []).length > 0);
    if (!metric) {
      plottedMetric = null;
      box.textContent = '暂无历史数据';
      updateHistoryStats();
      return;
    }
    plottedMetric = metric;
    const series = seriesMap[metric] || [];
    const points = series.map(p => p.avg);
    if (!points.length) {
      box.textContent = '暂无历史数据';
      updateHistoryStats();
      return;
    }
    const width = 1000, height = 180, pad = 24;
    const mins = series.map(p => (typeof p.min === 'number' ? p.min : p.avg));
    const maxs = series.map(p => (typeof p.max === 'number' ? p.max : p.avg));
    const min = Math.min(...mins);
    const max = Math.max(...maxs);
    const span = max - min || 1;
    const coords = points.map((v, i) => {
      const x = pad + (points.length === 1 ? (width - pad * 2) / 2
        : (width - pad * 2) * i / (points.length - 1));
      const y = height - pad - (height - pad * 2) * ((v - min) / span);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('data-test', 'history-svg');
    const poly = document.createElementNS(ns, 'polyline');
    poly.setAttribute('points', coords);
    poly.setAttribute('fill', 'none');
    poly.setAttribute('stroke', '#2563eb');
    poly.setAttribute('stroke-width', '2');
    poly.setAttribute('data-test', 'history-line');
    svg.appendChild(poly);
    const label = document.createElementNS(ns, 'text');
    label.setAttribute('x', String(pad));
    label.setAttribute('y', '16');
    label.setAttribute('font-size', '12');
    label.setAttribute('fill', '#475569');
    label.textContent = `${metricDisplayName(metric)} · min ${fmtNum(min, 1)} / max ${fmtNum(max, 1)}`;
    svg.appendChild(label);
    box.appendChild(svg);
    updateHistoryStats();
  }

  async function refreshHistory() {
    const mySeq = ++historySeq;
    const metric = historyMetric;
    const metrics = [metric];
    if (metric !== 'host.cpu_pct') metrics.push('host.cpu_pct');
    try {
      const data = await api(`/api/history?metrics=${encodeURIComponent(metrics.join(','))}&range=${encodeURIComponent(historyRange)}`);
      if (mySeq !== historySeq) return;
      drawHistory(data);
    } catch { /* 保留旧图 */ }
  }

  function renderAlertEvents(events) {
    const box = $('alert-events');
    box.innerHTML = '';
    if (!events.length) {
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.textContent = '暂无告警事件';
      box.appendChild(empty);
      return;
    }
    for (const ev of events) {
      const d = document.createElement('div');
      d.className = `alert-event ${ev.severity || ''} ${ev.event || ''}`;
      d.dataset.test = 'alert-event-item';
      const title = document.createElement('div');
      const evtLabel = ev.event === 'fired' ? '触发' : ev.event === 'resolved' ? '恢复' : (ev.event || '—');
      title.textContent = `[${sevLabel(ev.severity)}] ${evtLabel} · ${ev.message || ''}`;
      const meta = document.createElement('div');
      meta.className = 'alert-meta';
      meta.textContent = `${ev.alert_key || ''} · ${fmtTime(ev.ts_ms)}${ev.value != null ? ` · 值 ${ev.value}` : ''}`;
      d.append(title, meta);
      box.appendChild(d);
    }
  }

  function renderOverview(data) {
    lastOverview = data;
    setBadge(data.status || 'ok');
    $('last-update').textContent = data.ts ? `更新 ${new Date(data.ts).toLocaleTimeString()}` : '';
    const meta = data.meta || {};
    const metaParts = [];
    if (meta.sampleIntervalSec != null) metaParts.push(`采样 ${meta.sampleIntervalSec}s`);
    if (meta.persistIntervalSec != null) metaParts.push(`持久化 ${meta.persistIntervalSec}s`);
    if (meta.retentionDays != null) metaParts.push(`保留 ${meta.retentionDays}天`);
    $('meta-info').textContent = metaParts.join(' · ');
    const errBox = $('collector-errors');
    const lastErrors = meta.lastErrors || meta.collectorErrors || {};
    const errEntries = Object.entries(lastErrors).filter(([, v]) => v);
    errBox.innerHTML = '';
    if (errEntries.length) {
      errBox.hidden = false;
      for (const [name, msg] of errEntries) {
        const line = document.createElement('div');
        line.dataset.test = 'collector-error-item';
        line.textContent = `采集错误 · ${name}: ${msg}`;
        errBox.appendChild(line);
      }
    } else {
      errBox.hidden = true;
    }
    const h = data.host || {};
    $('kpi-cpu').textContent = fmtNum(h.cpu_pct, 1, '%');
    $('kpi-mem').textContent = fmtNum(h.mem_available_pct, 1, '%');
    const disks = h.disks || [];
    const deploy = disks.find(d => d.is_deploy_disk) || disks[0];
    $('kpi-disk').textContent = deploy ? `${deploy.device || ''} ${fmtNum(deploy.free_pct, 1, '%')}` : '—';
    const items = (data.services || {}).items || {};
    const ps = items.proxy || {}, bs = items.backend || {};
    $('kpi-services').textContent = `${serviceShort(ps)} / ${serviceShort(bs)}`;
    const db = data.database || {};
    $('kpi-db').textContent = db.ok ? fmtNum(db.ping_ms, 1, ' ms') : '不可用';
    const batch = data.batch || {};
    $('kpi-batch').textContent = `运行 ${batch.running ?? 0} / 排队 ${batch.pending ?? 0} / 失败1h ${batch.failed_1h ?? 0}`;
    const oc = items.opencode || {};
    $('kpi-opencode').textContent = oc.status === 'ok' ? (oc.detail || '正常') : (oc.status || '—');
    const alerts = data.alerts || [];
    $('kpi-alerts').textContent = String(alerts.length);

    updateHistoryMetricOptions(data);

    const grid = $('service-grid');
    grid.innerHTML = '';
    for (const [key, item] of Object.entries(items)) {
      const div = document.createElement('div');
      div.className = `service-item ${item.status || ''}`;
      div.dataset.test = `service-${key}`;
      const title = document.createElement('strong');
      title.textContent = `${item.label || key} · ${item.status || '—'}`;
      const metaParts2 = [];
      if (item.port != null) metaParts2.push(`端口 ${item.port}`);
      if (item.http_status) metaParts2.push(`HTTP ${item.http_status}`);
      if (item.latency_ms != null) metaParts2.push(`${item.latency_ms} ms`);
      if (metaParts2.length) {
        const metaLine = document.createElement('div');
        metaLine.className = 'svc-meta';
        metaLine.textContent = metaParts2.join(' · ');
        div.appendChild(title);
        div.appendChild(metaLine);
      } else {
        div.appendChild(title);
      }
      if (item.detail) {
        const detail = document.createElement('div');
        detail.className = 'svc-detail';
        detail.textContent = item.detail;
        div.appendChild(detail);
      }
      grid.appendChild(div);
    }
    const tbody = $('process-table').querySelector('tbody');
    tbody.innerHTML = '';
    const roles = (data.processes || {}).roles || {};
    for (const [role, p] of Object.entries(roles)) {
      const tr = document.createElement('tr');
      tr.className = `proc-row ${p.status || ''}`;
      tr.dataset.test = `proc-row-${role}`;
      tr.dataset.role = role;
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
    const connNum = typeof db.connections === 'number' ? db.connections : null;
    const maxNum = typeof db.max_connections === 'number' ? db.max_connections : null;
    const connPct = connNum != null && maxNum && maxNum > 0 ? connNum / maxNum * 100 : null;
    const rt = data.runtime || {};
    const rtThreads = rt.threads && typeof rt.threads.total === 'number' ? rt.threads.total : rt.threads_total;
    const rtSse = rt.sse && typeof rt.sse.active === 'number' ? rt.sse.active : rt.sse_active;
    const rtHub = typeof rt.opencodeHubs === 'number' ? rt.opencodeHubs : rt.hub_count;
    const kv = [
      ['DB 状态', db.ok ? fmtNum(db.ping_ms, 1, ' ms') : (db.error || '不可用')],
      ['PG 连接', `${db.connections ?? '—'} / ${db.max_connections ?? '—'}${connPct != null ? ` (${connPct.toFixed(1)}%)` : ''}`],
      ['activity active/idle/idle_tx', `${db.active ?? '—'} / ${db.idle ?? '—'} / ${db.idle_in_transaction ?? '—'}`],
      ['锁等待', `${db.lock_waiting ?? '—'}`],
      ['最长事务(s)', fmtNum(db.max_xact_sec, 1)],
      ['批任务 pending/running/failed(1h)', `${batch.pending ?? '—'} / ${batch.running ?? '—'} / ${batch.failed_1h ?? '—'}`],
      ['批任务 needs_review/paused/attempts_running', `${batch.needs_review ?? '—'} / ${batch.paused ?? '—'} / ${batch.attempts_running ?? '—'}`],
      ['租约心跳(s)', `${batch.lease_age_sec ?? '—'}`],
      ['outbox pending/failed', `${batch.outbox_pending ?? '—'} / ${batch.outbox_failed ?? '—'}`],
      ['线程/SSE/Hub', data.runtime ? `${rtThreads ?? '—'} / ${rtSse ?? '—'} / ${rtHub ?? '—'}` : '—'],
    ];
    for (const [k, v] of kv) {
      const s = document.createElement('div');
      s.textContent = `${k}: ${v}`;
      dbPanel.appendChild(s);
    }
    const tableBody = $('table-bloat').querySelector('tbody');
    tableBody.innerHTML = '';
    const tables = (data.tables || []).slice(0, 5);
    if (!tables.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 5;
      td.className = 'muted';
      td.textContent = '暂无表数据';
      tr.appendChild(td);
      tableBody.appendChild(tr);
    } else {
      for (const t of tables) {
        const tr = document.createElement('tr');
        const vals = [t.name || '—', t.size || '—', t.live ?? '—', t.dead ?? '—', t.last_autovacuum || '—'];
        for (const v of vals) {
          const td = document.createElement('td');
          td.textContent = String(v);
          tr.appendChild(td);
        }
        tableBody.appendChild(tr);
      }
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
        d.dataset.test = 'active-alert-item';
        d.textContent = `[${sevLabel(a.severity)}] ${a.message}${a.value != null ? `（当前 ${a.value}）` : ''}`;
        const metaEl = document.createElement('span');
        metaEl.className = 'alert-meta';
        const times = [];
        if (a.first_ts != null) times.push(`首次 ${fmtTime(a.first_ts)}`);
        if (a.last_seen != null) times.push(`最近 ${fmtTime(a.last_seen)}`);
        if (a.key) times.push(a.key);
        metaEl.textContent = times.join(' · ');
        d.appendChild(metaEl);
        alertBox.appendChild(d);
      }
    }
    const rec = $('recent-errors');
    rec.innerHTML = '';
    const errs = (data.logs || {}).recent_errors || [];
    if (!errs.length) {
      rec.textContent = '暂无异常日志摘要';
    } else {
      for (const e of errs) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'recent-error-item';
        btn.dataset.test = 'recent-error-item';
        btn.textContent = `[${e.source || '?'}] ${e.ts_ms ? fmtTime(e.ts_ms) + ' ' : ''}${e.line || ''}`;
        btn.addEventListener('click', () => { void openLogForError(e.source, e.line); });
        rec.appendChild(btn);
      }
    }
    updateHistoryStats();
  }

  async function refreshOverview() {
    if (overviewPaused || document.hidden) return;
    try {
      const data = await api('/api/overview');
      renderOverview(data);
      try {
        const alertData = await api('/api/alerts?limit=20');
        renderAlertEvents(alertData.events || []);
      } catch (e) {
        if (e.message === 'unauthorized') throw e;
      }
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
  $('history-metric').addEventListener('change', (e) => {
    historyMetric = e.target.value;
    void refreshHistory();
  });

  // ---- logs ----
  function sourceToLogKey(source) {
    const s = String(source || '').trim();
    if (LOG_LABELS.includes(s)) return s;
    const byFile = logFiles.find(f => f.name === s || f.label === s);
    if (byFile) return byFile.name;
    const aliases = {
      'ai-chat.log': 'chat', 'oc-serve.log': 'serve',
      'proxy-backend.log': 'proxy-backend', 'proxy-mcp.log': 'proxy-mcp',
      'proxy-se.log': 'proxy-se', 'proxy-openapi.log': 'proxy-openapi',
    };
    return aliases[s] || s;
  }

  async function openLogForError(source, line) {
    const key = sourceToLogKey(source);
    const snippet = String(line || '').trim().slice(0, 120);
    switchTab('logs');
    $('log-filter').value = snippet;
    await refreshLogFiles();
    if (logAvailable.some(o => o.value === key)) {
      switchLogFile(key);
    } else {
      if (!logPaused) void pollLog();
      renderLogPane();
    }
  }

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
