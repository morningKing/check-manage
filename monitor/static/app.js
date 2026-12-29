(() => {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = 'monitor:token';
  const LOG_POLL_MS = 1500;
  const LOG_FILES_REFRESH_MS = 10000;
  const BUFFER_MAX = 5000;
  const TRIM_BATCH = 1000;
  const LOG_LABELS = ['chat', 'serve', 'proxy', 'proxy-backend', 'proxy-mcp', 'proxy-se', 'proxy-openapi'];
  const CRASH_CATEGORY_LABELS = {
    python_exception: 'Python 异常',
    dependency_error: '依赖/导入错误',
    syntax_error: '语法错误',
    memory_error: '内存不足',
    memory_pressure: '内存压力',
    port_bind_error: '端口绑定失败',
    database_error: '数据库异常',
    permission_error: '权限错误',
    file_error: '文件缺失',
    native_crash: '原生崩溃',
    interrupted: '进程被中断',
    clean_exit: '退出码 0',
    abnormal_exit: '异常退出',
    log_error: '日志异常',
    unknown: '证据不足',
  };
  const KNOWN_SVC_KEYS = ['proxy', 'backend', 'openapi', 'mcp', 'opencode'];
  const KNOWN_PROC_ROLES = ['proxy', 'backend', 'openapi', 'mcp', 'opencode', 'suggest-editor', 'postgres'];
  const THREAD_ROLE_LABELS = { backend: '主后端', openapi: 'OpenAPI', proxy: 'Proxy' };
  const THREAD_WAIT_LABELS = {
    idle: '空闲', http_idle: '长连接空闲', stream_wait: '流等待', queue_wait: '队列等待',
    lock_wait: '锁/条件等待', socket_wait: '网络/IO等待', capture: '采集线程', other: '其他',
  };
  const THREAD_IDLE_KINDS = ['idle', 'http_idle', 'stream_wait'];
  let token = localStorage.getItem(TOKEN_KEY) || '';
  let overviewPaused = false;
  let overviewTimer = null;
  let threadsTimer = null;
  let threadsData = null;
  let threadRole = 'backend';
  let threadsLoading = false;
  let threadsCaptureBusy = false;
  let threadsNotice = '';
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
  let deployTimer = null;
  let deployDisabled = false;
  let deployActionBusy = false;
  const DEPLOY_STATUS_LABELS = {
    never: '未启动', running: '运行中', exited: '已退出', failed: '启动失败',
  };
  let configFiles = [];
  let configActive = 'server';
  let configDrafts = {};
  let configNewRows = [];
  let configNotice = '';
  let configErrorText = '';

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}), Authorization: `Bearer ${token}` };
    const res = await fetch(path, { ...options, headers });
    if (res.status === 401) {
      token = '';
      localStorage.removeItem(TOKEN_KEY);
      showLogin('令牌无效或已失效');
      throw new Error('unauthorized');
    }
    if (!res.ok) {
      let data = {};
      try { data = await res.json(); } catch { /* ignore non-json error body */ }
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.code = data.code || '';
      throw err;
    }
    return res.json();
  }

  function showLogin(msg = '') {
    $('login-view').hidden = false;
    $('app-view').hidden = true;
    $('token-input').value = '';
    $('login-error').textContent = msg;
    stopOverview();
    stopLog();
    stopDeploy();
  }

  function showApp() {
    $('login-view').hidden = true;
    $('app-view').hidden = false;
    stopOverview();
    stopLog();
    stopDeploy();
    if (activeTab === 'logs') startLog();
    else if (activeTab === 'deploy') startDeploy();
    else if (activeTab === 'config') void loadConfigEnv();
    else startOverview();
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

  function crashCategoryLabel(category) {
    return CRASH_CATEGORY_LABELS[category] || category || '未知';
  }

  function crashEvidenceSection(title, node) {
    const wrap = document.createElement('div');
    wrap.className = 'crash-evidence';
    const head = document.createElement('div');
    head.className = 'crash-evidence-title';
    head.textContent = title;
    wrap.appendChild(head);
    wrap.appendChild(node);
    return wrap;
  }

  function renderCrashes(crashes) {
    const box = $('crash-panel');
    const summaryEl = $('crash-summary');
    if (!box) return;
    box.innerHTML = '';
    const list = Array.isArray(crashes) ? crashes : [];
    summaryEl.textContent = list.length ? `最近 ${list.length} 次崩溃` : '';
    if (!list.length) {
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.dataset.test = 'crash-empty';
      empty.textContent = '暂无进程崩溃记录';
      box.appendChild(empty);
      return;
    }
    for (const inc of list) {
      const ev = inc.evidence || {};
      const item = document.createElement('details');
      item.className = `crash-item crash-${inc.category || 'unknown'}`;
      item.dataset.test = 'crash-item';
      item.dataset.role = inc.role || '';
      item.dataset.category = inc.category || '';
      const summary = document.createElement('summary');
      const title = document.createElement('span');
      title.dataset.test = 'crash-item-summary';
      title.textContent = `${fmtTime(inc.ts_ms)} · ${ev.roleLabel || inc.role || '?'} · `
        + `[${crashCategoryLabel(inc.category)}] ${inc.summary || ''}`;
      summary.appendChild(title);
      item.appendChild(summary);

      const detail = document.createElement('div');
      detail.className = 'crash-detail';
      const metaParts = [];
      if (ev.pid != null) metaParts.push(`PID ${ev.pid}`);
      if (ev.exitCode != null) metaParts.push(`退出码 ${ev.exitCode}`);
      if (ev.uptimeSec != null) metaParts.push(`运行 ${Math.round(ev.uptimeSec)}s`);
      if (ev.lastSeenAtMs != null) metaParts.push(`最后在册 ${fmtTime(ev.lastSeenAtMs)}`);
      if (ev.sources && ev.sources.length) metaParts.push(`来源 ${ev.sources.join(' / ')}`);
      if (metaParts.length) {
        const meta = document.createElement('div');
        meta.className = 'muted crash-meta';
        meta.textContent = metaParts.join(' · ');
        detail.appendChild(meta);
      }
      if (ev.logSource && (ev.logTail || []).length) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.test = 'crash-open-log';
        btn.textContent = `查看 ${ev.logSource} 日志`;
        btn.addEventListener('click', (e) => {
          e.preventDefault();
          void openLogForError(ev.logSource, '');
        });
        detail.appendChild(btn);
      }
      if (ev.exception && (ev.exception.traceback || []).length) {
        const pre = document.createElement('pre');
        pre.className = 'terminal-snippet crash-traceback';
        pre.textContent = ev.exception.traceback.join('\n');
        detail.appendChild(crashEvidenceSection('异常堆栈', pre));
      }
      if (ev.logTail && ev.logTail.length) {
        const pre = document.createElement('pre');
        pre.className = 'terminal-snippet';
        pre.textContent = ev.logTail.join('\n');
        detail.appendChild(crashEvidenceSection(
          `崩溃前日志尾（${ev.logSource || '未知来源'}）`, pre));
      }
      if (ev.windowsEvents && ev.windowsEvents.length) {
        const listEl = document.createElement('div');
        listEl.className = 'crash-win-events';
        for (const w of ev.windowsEvents) {
          const row = document.createElement('div');
          row.className = 'crash-win-event';
          row.textContent = `#${w.eventId} ${w.time || ''}`
            + `${w.processId != null ? ` PID=${w.processId}` : ''}`
            + `${w.exceptionCode ? ` 异常码=${w.exceptionCode}` : ''}`
            + `${w.faultingModule ? ` 模块=${w.faultingModule}` : ''}`
            + `${w.message ? ` · ${w.message}` : ''}`;
          listEl.appendChild(row);
        }
        detail.appendChild(crashEvidenceSection('Windows 事件日志', listEl));
      }
      if (ev.metricsBefore && ev.metricsBefore.length) {
        const listEl = document.createElement('div');
        listEl.className = 'crash-metrics';
        for (const m of ev.metricsBefore) {
          const row = document.createElement('div');
          const parts = [fmtTime(m.tsMs)];
          if (m.cpuPct != null) parts.push(`CPU ${fmtNum(m.cpuPct, 1, '%')}`);
          if (m.memAvailablePct != null) parts.push(`内存可用 ${fmtNum(m.memAvailablePct, 1, '%')}`);
          if (m.diskFreePct != null) parts.push(`磁盘剩余 ${fmtNum(m.diskFreePct, 1, '%')}`);
          if (m.roleRssMb != null) parts.push(`RSS ${fmtNum(m.roleRssMb, 1, 'MB')}`);
          if (m.roleCpuPct != null) parts.push(`进程CPU ${fmtNum(m.roleCpuPct, 1, '%')}`);
          if (m.roleThreads != null) parts.push(`线程 ${m.roleThreads}`);
          row.textContent = parts.join(' · ');
          listEl.appendChild(row);
        }
        detail.appendChild(crashEvidenceSection('崩溃前指标', listEl));
      }
      item.appendChild(detail);
      box.appendChild(item);
    }
  }

  function autohealSummaryText(ah) {
    if (!ah) return '';
    if (!ah.enabled) {
      return `自动自愈：关闭${ah.disabledReason ? `（${ah.disabledReason}）` : ''}`;
    }
    return `自动自愈：开启 · 连续 ${ah.missingThreshold} 次缺失触发 · 冷却 ${ah.cooldownSec}s`;
  }

  function autohealRoleText(p, info, ah) {
    if (!info) return '—';
    if (info.healable === false) return info.note || '—';
    if (info.inProgress) return '重启中…';
    if (info.lastResult === 'failed') {
      if (p && p.status === 'running') return '—';
      const count = info.consecutiveFailures ? `(${info.consecutiveFailures})` : '';
      return `重启失败${count}：${info.lastMessage || ''}`;
    }
    if (info.lastResult === 'ok' && info.lastSuccessAt != null) {
      const t = new Date(info.lastSuccessAt).toLocaleTimeString();
      return `已恢复 ${t}`;
    }
    if (p && p.status === 'missing') {
      if (info.note) return info.note;
      if (info.missingStreak > 0) {
        return `缺失 ${info.missingStreak}/${ah ? ah.missingThreshold : '?'}`;
      }
    }
    if (info.lastResult === 'skipped' && info.lastMessage) {
      return `跳过：${info.lastMessage}`;
    }
    return info.note || '—';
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
        ['runtime.threads_stuck', '线程卡死候选'],
        ['runtime.sse_active', 'SSE 活跃'],
        ['runtime.hub_count', 'Hub 数量'],
      ],
    });
    groups.push({
      label: '数据库',
      items: [
        ['db.ping_ms', 'DB 延迟 ms'], ['db.connections', 'DB 连接数'],
        ['db.lock_waiting', 'PG 锁等待'], ['db.max_xact_sec', 'PG 最长事务(s)'],
        ['db.idle_in_transaction', 'PG 空闲事务'],
      ],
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
    if (metric === 'runtime.openapi_threads') {
      const rt = data.runtime || {};
      const value = typeof rt.openapiThreads === 'number' ? rt.openapiThreads : rt.openapi_threads;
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
    if (metric === 'runtime.threads_stuck') {
      const value = (data.threads || {}).stuckTotal;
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

  function threadRoleLabel(role) {
    return THREAD_ROLE_LABELS[role] || role || '?';
  }

  function threadWaitLabel(kind) {
    return THREAD_WAIT_LABELS[kind] || kind || '—';
  }

  function threadTopText(top) {
    if (!top) return '—';
    const file = String(top.file || '');
    const shortFile = file.includes('/') ? file.split('/').slice(-2).join('/') : file;
    return `${top.function || '?'} @ ${shortFile}:${top.line || 0}`;
  }

  function threadOpenKeys(tbody) {
    const keys = new Set();
    tbody.querySelectorAll('details[data-thread-key][open]').forEach((d) => keys.add(d.dataset.threadKey));
    return keys;
  }

  function renderThreadTable(tbody, roleData, openKeys) {
    tbody.innerHTML = '';
    const emptyRow = (text) => {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 5;
      td.className = 'muted';
      td.textContent = text;
      tr.appendChild(td);
      tbody.appendChild(tr);
    };
    if (!roleData) { emptyRow('暂无该进程线程快照'); return; }
    if (roleData.ok === false) { emptyRow(`线程快照不可用: ${roleData.error || '进程未响应'}`); return; }
    const threads = roleData.threads || [];
    if (!threads.length) { emptyRow('暂无线程数据'); return; }
    for (const th of threads) {
      const tr = document.createElement('tr');
      tr.dataset.test = 'thread-row';
      tr.dataset.threadName = th.name || '';
      if (th.stuckCandidate) tr.className = 'thread-stuck';
      const nameTd = document.createElement('td');
      nameTd.textContent = th.name || `#${th.ident ?? '?'}`;
      if (th.stuckCandidate) {
        const badge = document.createElement('span');
        badge.className = 'thread-badge stuck';
        badge.dataset.test = 'thread-stuck-badge';
        badge.textContent = '卡死候选';
        nameTd.appendChild(badge);
      } else if (THREAD_IDLE_KINDS.includes(th.waitKind) || th.isCaptureThread) {
        const badge = document.createElement('span');
        badge.className = 'thread-badge idle';
        badge.textContent = th.isCaptureThread ? '采集线程' : '空闲类';
        nameTd.appendChild(badge);
      }
      const waitTd = document.createElement('td');
      waitTd.textContent = threadWaitLabel(th.waitKind);
      const waitedTd = document.createElement('td');
      waitedTd.textContent = fmtNum(th.waitedSec, 1, 's');
      const topTd = document.createElement('td');
      topTd.className = 'thread-top';
      topTd.textContent = threadTopText(th.top);
      if (th.top && th.top.file) topTd.title = `${th.top.file}:${th.top.line || 0}`;
      const stackTd = document.createElement('td');
      const details = document.createElement('details');
      details.dataset.test = 'thread-stack-details';
      const key = `${th.name || ''}|${th.stackHash || ''}`;
      details.dataset.threadKey = key;
      if (openKeys && openKeys.has(key)) details.open = true;
      const summary = document.createElement('summary');
      const frames = th.frames || [];
      summary.textContent = `栈(${frames.length})`;
      const pre = document.createElement('pre');
      pre.textContent = frames.length
        ? frames.map((f) => `${f.file}:${f.line} in ${f.function}`).join('\n')
        : '（无栈帧）';
      details.append(summary, pre);
      stackTd.appendChild(details);
      tr.append(nameTd, waitTd, waitedTd, topTd, stackTd);
      tbody.appendChild(tr);
    }
  }

  function renderThreadSnapshots(snapshots) {
    const box = $('thread-snapshots');
    if (!box) return;
    box.innerHTML = '';
    if (!snapshots.length) {
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.textContent = '暂无现场快照（异常自动抓取或点击「抓取快照」）';
      box.appendChild(empty);
      return;
    }
    for (const snap of snapshots) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'thread-snapshot-item';
      btn.dataset.test = 'thread-snapshot-item';
      btn.dataset.snapshotId = String(snap.id);
      btn.textContent = `#${snap.id} · ${fmtTime(snap.ts_ms)} · ${threadRoleLabel(snap.role)} · `
        + `${snap.trigger || ''} · ${snap.summary || ''}`;
      btn.addEventListener('click', () => { void loadThreadSnapshot(snap.id); });
      box.appendChild(btn);
    }
  }

  async function loadThreadSnapshot(id) {
    const box = $('thread-snapshot-detail');
    if (!box) return;
    try {
      const snap = await api(`/api/threads/snapshots/${encodeURIComponent(id)}`);
      const payload = snap.payload || {};
      box.hidden = false;
      box.innerHTML = '';
      const title = document.createElement('h3');
      title.dataset.test = 'thread-snapshot-title';
      title.textContent = `快照 #${snap.id} · ${fmtTime(snap.ts_ms)} · ${threadRoleLabel(snap.role)} · `
        + `${snap.trigger || ''} · ${snap.summary || ''}`;
      box.appendChild(title);
      const tbody = document.createElement('tbody');
      const table = document.createElement('table');
      table.className = 'data-table thread-table';
      table.dataset.test = 'thread-snapshot-table';
      table.innerHTML = '<thead><tr><th>线程</th><th>等待类型</th><th>停滞/等待(s)</th><th>顶部栈帧</th><th>调用栈</th></tr></thead>';
      table.appendChild(tbody);
      const wrap = document.createElement('div');
      wrap.className = 'thread-table-wrap';
      wrap.appendChild(table);
      box.appendChild(wrap);
      renderThreadTable(tbody, { ok: true, threads: payload.threads || [] }, new Set());
    } catch (e) {
      if (e.message === 'unauthorized') throw e;
      box.hidden = false;
      box.textContent = `读取快照失败: ${e.message}`;
    }
  }

  function renderThreadsPanel() {
    const summaryBox = $('threads-summary');
    const tabsBox = $('threads-role-tabs');
    const tbody = $('thread-table') && $('thread-table').querySelector('tbody');
    const metaEl = $('threads-meta');
    if (!summaryBox || !tabsBox || !tbody) return;
    const data = threadsData || {};
    const roles = data.roles || {};
    const meta = data.meta || {};
    const parts = [];
    if (data.enabled === false) parts.push('线程快照已禁用');
    else if (meta.stuckSec != null) parts.push(`停滞≥${meta.stuckSec}s 判卡死候选`);
    if (meta.captureCooldownSec != null) parts.push(`自动抓取冷却 ${meta.captureCooldownSec}s`);
    if (threadsNotice) parts.push(threadsNotice);
    if (data.lastError) parts.push(`采集异常: ${data.lastError}`);
    if (metaEl) metaEl.textContent = parts.join(' · ');
    summaryBox.innerHTML = '';
    const roleNames = Object.keys(roles);
    if (!roleNames.length) {
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.dataset.test = 'threads-empty';
      empty.textContent = '暂无线程快照（等待首轮采集或进程不可达）';
      summaryBox.appendChild(empty);
    }
    for (const role of roleNames) {
      const item = roles[role] || {};
      const card = document.createElement('div');
      card.className = `thread-role-card ${item.ok === false ? 'down' : ''}`;
      card.dataset.test = `thread-role-${role}`;
      const name = document.createElement('div');
      name.className = 'thread-role-name';
      name.textContent = `${threadRoleLabel(role)}${item.ok === false ? ' · 不可用' : ''}`;
      const metaLine = document.createElement('div');
      metaLine.className = 'thread-role-meta';
      if (item.ok === false) {
        metaLine.textContent = item.error || '不可用';
      } else {
        const kinds = Object.entries(item.waitKinds || {})
          .filter(([, v]) => v).map(([k, v]) => `${threadWaitLabel(k)} ${v}`).join(' / ');
        metaLine.textContent = `线程 ${item.threadsTotal ?? (item.threads || []).length}`
          + ` · 卡死候选 ${item.stuckCount ?? 0}`
          + ` · 最长停滞 ${fmtNum(item.waitedMaxSec, 1, 's')}`
          + `${kinds ? ` · ${kinds}` : ''}`;
      }
      card.append(name, metaLine);
      summaryBox.appendChild(card);
    }
    tabsBox.innerHTML = '';
    const available = roleNames.length ? roleNames : ['backend'];
    if (!available.includes(threadRole)) threadRole = available[0];
    for (const role of available) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = role === threadRole ? 'active' : '';
      btn.dataset.test = `thread-role-tab-${role}`;
      const item = roles[role] || {};
      const count = item.ok === false ? '×'
        : (item.stuckCount ? `候选${item.stuckCount}` : (item.threadsTotal ?? 0));
      btn.textContent = `${threadRoleLabel(role)} (${count})`;
      btn.addEventListener('click', () => { threadRole = role; renderThreadsPanel(); });
      tabsBox.appendChild(btn);
    }
    const openKeys = threadOpenKeys(tbody);
    renderThreadTable(tbody, roles[threadRole], openKeys);
    renderThreadSnapshots(data.snapshots || []);
  }

  async function refreshThreads(force = false) {
    if (!force && (overviewPaused || document.hidden)) return;
    if (threadsLoading) return;
    threadsLoading = true;
    try {
      const data = await api('/api/threads');
      threadsData = data;
      renderThreadsPanel();
      if (data.enabled !== false && Object.keys(data.roles || {}).length === 0) {
        setTimeout(() => { if (token && activeTab === 'overview') void refreshThreads(true); }, 1000);
      }
    } catch (e) {
      if (e.message === 'unauthorized') throw e;
      const metaEl = $('threads-meta');
      if (metaEl) metaEl.textContent = `线程快照加载失败: ${e.message}`;
    } finally {
      threadsLoading = false;
    }
  }

  async function captureThreads() {
    if (threadsCaptureBusy) return;
    threadsCaptureBusy = true;
    const btn = $('threads-capture-btn');
    if (btn) btn.disabled = true;
    try {
      const res = await api('/api/threads/capture', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      const n = (res.snapshots || []).length;
      threadsNotice = n ? `已抓取 ${n} 份快照` : '未抓取到可用快照';
      await refreshThreads(true);
    } catch (e) {
      if (e.message === 'unauthorized') return;
      threadsNotice = `抓取失败: ${e.message}`;
      renderThreadsPanel();
    } finally {
      threadsCaptureBusy = false;
      if (btn) btn.disabled = false;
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
    const ah = data.autoheal || null;
    const ahRoles = (ah && ah.roles) || {};
    $('autoheal-summary').textContent = autohealSummaryText(ah);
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
      const info = ahRoles[role];
      const healTd = document.createElement('td');
      healTd.dataset.test = `proc-heal-${role}`;
      if (info && info.inProgress) healTd.className = 'heal-progress';
      else if (info && info.lastResult === 'failed') healTd.className = 'heal-failed';
      else if (info && info.lastResult === 'ok') healTd.className = 'heal-ok';
      healTd.textContent = autohealRoleText(p, info, ah);
      if (info && info.lastMessage) healTd.title = info.lastMessage;
      tr.appendChild(healTd);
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
    renderCrashes(data.crashes || []);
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
    void refreshThreads();
    overviewTimer = setInterval(() => { void refreshOverview(); }, 3000);
    threadsTimer = setInterval(() => { void refreshThreads(); }, 6000);
  }
  function stopOverview() {
    if (overviewTimer) { clearInterval(overviewTimer); overviewTimer = null; }
    if (threadsTimer) { clearInterval(threadsTimer); threadsTimer = null; }
  }
  $('refresh-btn').addEventListener('click', () => {
    if (activeTab === 'deploy') { void refreshDeployStatus(); void refreshDeployLog(); }
    else if (activeTab === 'config') { void loadConfigEnv(); }
    else if (activeTab === 'overview') { void refreshOverview(); void refreshHistory(); void refreshThreads(); }
  });
  $('threads-capture-btn').addEventListener('click', () => { void captureThreads(); });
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
      'ai-chat.log': 'chat', 'oc-serve.log': 'serve', 'proxy.log': 'proxy',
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

  // ---- deploy ----
  function setDeployButtonsDisabled(disabled) {
    for (const id of ['deploy-git-pull-btn', 'deploy-dist-upload-btn', 'deploy-start-btn', 'deploy-refresh-btn']) {
      const el = $(id);
      if (el) el.disabled = disabled || deployDisabled;
    }
  }

  function renderDeployStatus(data) {
    const box = $('deploy-status');
    box.innerHTML = '';
    const dist = data.dist || {};
    const start = data.start || {};
    const distText = dist.exists
      ? `已存在${dist.index_html ? ' · index.html 就绪' : ' · 缺少 index.html'}` : '不存在';
    const rows = [
      ['部署根目录', data.deploy_root || '—'],
      ['dist', distText],
      ['dist 更新时间', dist.mtime_ms ? fmtTime(dist.mtime_ms) : '—'],
      ['启动状态', DEPLOY_STATUS_LABELS[start.status] || start.status || '—'],
      ['启动 PID', start.pid ?? '—'],
      ['最近启动', start.started_at ? fmtTime(start.started_at) : '—'],
      ['结束时间', start.finished_at ? fmtTime(start.finished_at) : '—'],
      ['退出码', start.exit_code ?? '—'],
    ];
    for (const [k, v] of rows) {
      const div = document.createElement('div');
      div.textContent = `${k}: ${v}`;
      box.appendChild(div);
    }
    $('deploy-start-status').textContent =
      `一键启动状态：${DEPLOY_STATUS_LABELS[start.status] || start.status || '—'}${start.pid ? ` · PID ${start.pid}` : ''}`;
    if (!deployActionBusy) {
      setDeployButtonsDisabled(false);
      $('deploy-start-btn').disabled = deployDisabled || start.status === 'running';
    }
  }

  async function refreshDeployStatus() {
    if (document.hidden || !token) return;
    try {
      const data = await api('/api/deploy/status');
      deployDisabled = false;
      $('deploy-disabled').hidden = true;
      renderDeployStatus(data);
    } catch (e) {
      if (e.message === 'unauthorized') return;
      if (e.code === 'DEPLOY_DISABLED' || e.status === 403) {
        deployDisabled = true;
        $('deploy-disabled').hidden = false;
        $('deploy-disabled').textContent = e.message;
        $('deploy-status').textContent = '部署与配置修改功能已禁用（DEPLOY_ENABLED=0）';
        setDeployButtonsDisabled(true);
      } else {
        $('deploy-operation-error').textContent = e.message || '获取部署状态失败';
      }
    }
  }

  async function refreshDeployLog() {
    if (document.hidden || !token || deployDisabled) return;
    try {
      const r = await api('/api/deploy/start-log?offset=-1&limit=200');
      const pre = $('deploy-start-log');
      const lines = r.lines || [];
      pre.textContent = r.missing || !lines.length ? '暂无启动日志' : lines.join('\n');
      pre.scrollTop = pre.scrollHeight;
    } catch { /* 保留旧日志 */ }
  }

  async function runDeployAction(btn, fn) {
    if (deployActionBusy || deployDisabled) return;
    deployActionBusy = true;
    $('deploy-operation-error').textContent = '';
    setDeployButtonsDisabled(true);
    try {
      await fn();
    } catch (e) {
      if (e.message !== 'unauthorized') $('deploy-operation-error').textContent = e.message || '操作失败';
    } finally {
      deployActionBusy = false;
      setDeployButtonsDisabled(false);
      await refreshDeployStatus();
    }
  }

  $('deploy-refresh-btn').addEventListener('click', () => {
    void refreshDeployStatus();
    void refreshDeployLog();
  });
  $('deploy-git-pull-btn').addEventListener('click', () => {
    void runDeployAction('deploy-git-pull-btn', async () => {
      const r = await api('/api/deploy/git-pull', { method: 'POST' });
      const out = $('deploy-git-output');
      out.hidden = false;
      out.textContent = `当前提交: ${r.commit || '—'}\n${r.output || '(无输出)'}`;
    });
  });
  $('deploy-dist-upload-btn').addEventListener('click', () => {
    void runDeployAction('deploy-dist-upload-btn', async () => {
      const input = $('deploy-dist-file');
      const file = input.files && input.files[0];
      if (!file) throw new Error('请选择 zip 文件');
      const r = await api('/api/deploy/dist', {
        method: 'POST',
        headers: { 'Content-Type': file.type || 'application/octet-stream' },
        body: file,
      });
      $('deploy-dist-output').textContent =
        `已解压 ${r.files} 个文件（${(Number(r.bytes || 0) / 1024 / 1024).toFixed(2)} MB），`
        + `布局 ${r.layout}${r.backup ? '，已替换旧 dist' : ''}`;
      input.value = '';
    });
  });
  $('deploy-start-btn').addEventListener('click', () => {
    void runDeployAction('deploy-start-btn', async () => {
      const r = await api('/api/deploy/start', { method: 'POST' });
      $('deploy-start-status').textContent =
        `一键启动状态：${DEPLOY_STATUS_LABELS[(r.start || {}).status] || 'running'}`
        + `${(r.start || {}).pid ? ` · PID ${r.start.pid}` : ''}`;
      await refreshDeployLog();
    });
  });

  function stopDeploy() {
    if (deployTimer) { clearInterval(deployTimer); deployTimer = null; }
  }

  function startDeploy() {
    stopDeploy();
    $('deploy-operation-error').textContent = '';
    void refreshDeployStatus();
    void refreshDeployLog();
    deployTimer = setInterval(() => {
      void refreshDeployStatus();
      void refreshDeployLog();
    }, 2000);
  }

  // ---- env config ----
  const CONFIG_SECRET_RE = /(PASSWORD|SECRET|TOKEN|KEY|CREDENTIAL|AUTH)/i;

  function activeConfigFile() {
    return configFiles.find(f => f.id === configActive) || configFiles[0] || null;
  }

  function resetConfigDrafts() {
    configDrafts = {};
    const file = activeConfigFile();
    if (file) configActive = file.id;
    for (const entry of (file && file.entries) || []) {
      configDrafts[entry.key] = {
        key: entry.key,
        value: entry.value == null ? '' : String(entry.value),
        original: entry.value == null ? '' : String(entry.value),
        secret: !!entry.secret,
        configured: !!entry.configured,
        pendingSecret: '',
        unset: false,
      };
    }
    configNewRows = [];
  }

  function isConfigDirty() {
    for (const e of Object.values(configDrafts)) {
      if (e.unset) return true;
      if (e.secret) {
        if (e.pendingSecret !== '') return true;
      } else if (e.value !== e.original) {
        return true;
      }
    }
    return configNewRows.some(r => r.key.trim() !== '' || r.value !== '');
  }

  function updateConfigDirty() {
    const badge = $('config-dirty');
    if (badge) badge.textContent = isConfigDirty() ? '● 有未保存修改' : '';
  }

  function renderConfig() {
    const disabledBox = $('config-disabled');
    disabledBox.hidden = !deployDisabled;
    if (deployDisabled) disabledBox.textContent = '部署与配置修改功能已禁用（DEPLOY_ENABLED=0）';
    const tabs = $('config-file-tabs');
    tabs.innerHTML = '';
    for (const file of configFiles) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = file.label || file.id;
      btn.dataset.test = `config-file-${file.id}`;
      btn.className = file.id === configActive ? 'active' : '';
      btn.disabled = deployDisabled;
      btn.addEventListener('click', () => switchConfigFile(file.id));
      tabs.appendChild(btn);
    }
    const file = activeConfigFile();
    const status = $('config-status');
    if (!file || deployDisabled) {
      status.textContent = deployDisabled ? '环境配置修改功能当前已禁用' : '';
    } else {
      status.textContent = `${file.label} · ${file.exists ? `已于 ${fmtTime(file.mtime_ms)} 更新` : '文件不存在（保存时将创建）'}`;
    }
    const notice = $('config-restart-notice');
    notice.hidden = !configNotice;
    notice.textContent = configNotice;
    $('config-error').textContent = configErrorText;
    const saveBtn = $('config-save-btn');
    const reloadBtn = $('config-reload-btn');
    const addBtn = $('config-add-btn');
    saveBtn.disabled = deployDisabled || !file;
    reloadBtn.disabled = deployDisabled;
    addBtn.disabled = deployDisabled || !file;
    const tbody = $('config-tbody');
    tbody.innerHTML = '';
    if (!file) {
      updateConfigDirty();
      return;
    }
    if (!Object.keys(configDrafts).length && !configNewRows.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 3;
      td.className = 'muted';
      td.textContent = '暂无配置项';
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
    for (const e of Object.values(configDrafts)) {
      const tr = document.createElement('tr');
      tr.dataset.test = `config-row-${e.key}`;
      tr.dataset.key = e.key;
      if (e.unset) tr.className = 'config-row-unset';
      const keyTd = document.createElement('td');
      const keyText = document.createElement('span');
      keyText.textContent = e.key;
      keyTd.appendChild(keyText);
      if (e.secret) {
        const badge = document.createElement('span');
        badge.className = `secret-badge${e.unset ? ' unset' : ''}`;
        badge.textContent = e.unset ? '将删除' : (e.configured ? '已配置' : '未配置');
        keyTd.appendChild(badge);
      }
      const valTd = document.createElement('td');
      if (e.unset) {
        const span = document.createElement('span');
        span.className = 'muted';
        span.textContent = '将删除该配置项';
        valTd.appendChild(span);
      } else if (e.secret) {
        const input = document.createElement('input');
        input.type = 'password';
        input.autocomplete = 'new-password';
        input.dataset.test = 'config-secret-input';
        input.dataset.key = e.key;
        input.placeholder = '留空保持不变（输入新值覆盖）';
        input.value = e.pendingSecret;
        input.addEventListener('input', () => {
          e.pendingSecret = input.value;
          updateConfigDirty();
        });
        valTd.appendChild(input);
      } else {
        const input = document.createElement('input');
        input.type = 'text';
        input.dataset.test = 'config-input';
        input.dataset.key = e.key;
        input.value = e.value;
        input.addEventListener('input', () => {
          e.value = input.value;
          updateConfigDirty();
        });
        valTd.appendChild(input);
      }
      const actTd = document.createElement('td');
      const actBtn = document.createElement('button');
      actBtn.type = 'button';
      actBtn.dataset.test = e.unset ? `config-undo-${e.key}` : `config-unset-${e.key}`;
      actBtn.textContent = e.unset ? '撤销' : '删除';
      actBtn.disabled = deployDisabled;
      actBtn.addEventListener('click', () => {
        e.unset = !e.unset;
        if (e.unset) e.pendingSecret = '';
        configErrorText = '';
        renderConfig();
      });
      actTd.appendChild(actBtn);
      tr.append(keyTd, valTd, actTd);
      tbody.appendChild(tr);
    }
    for (let i = 0; i < configNewRows.length; i += 1) {
      const row = configNewRows[i];
      const tr = document.createElement('tr');
      tr.dataset.test = 'config-new-row';
      const keyTd = document.createElement('td');
      const keyInput = document.createElement('input');
      keyInput.type = 'text';
      keyInput.dataset.test = 'config-new-row-key';
      keyInput.placeholder = '配置键';
      keyInput.value = row.key;
      keyInput.addEventListener('input', () => {
        row.key = keyInput.value;
        updateConfigDirty();
      });
      keyTd.appendChild(keyInput);
      const valTd = document.createElement('td');
      const valInput = document.createElement('input');
      valInput.type = CONFIG_SECRET_RE.test(row.key) ? 'password' : 'text';
      valInput.dataset.test = 'config-new-row-value';
      valInput.placeholder = '配置值';
      valInput.value = row.value;
      valInput.addEventListener('input', () => {
        row.value = valInput.value;
        updateConfigDirty();
      });
      valTd.appendChild(valInput);
      const actTd = document.createElement('td');
      const rmBtn = document.createElement('button');
      rmBtn.type = 'button';
      rmBtn.dataset.test = 'config-remove-new';
      rmBtn.textContent = '移除';
      rmBtn.addEventListener('click', () => {
        configNewRows.splice(i, 1);
        renderConfig();
      });
      actTd.appendChild(rmBtn);
      tr.append(keyTd, valTd, actTd);
      tbody.appendChild(tr);
    }
    updateConfigDirty();
  }

  function switchConfigFile(id) {
    if (id === configActive) return;
    if (isConfigDirty() && !window.confirm('当前文件有未保存修改，切换将丢弃，是否继续？')) return;
    configActive = id;
    configNotice = '';
    configErrorText = '';
    resetConfigDrafts();
    renderConfig();
  }

  async function loadConfigEnv() {
    if (!token) return;
    configErrorText = '';
    try {
      const data = await api('/api/config/env');
      deployDisabled = false;
      configFiles = data.files || [];
      if (!configFiles.some(f => f.id === configActive)) {
        configActive = configFiles.length ? configFiles[0].id : 'server';
      }
      resetConfigDrafts();
      configNotice = '';
      renderConfig();
    } catch (e) {
      if (e.message === 'unauthorized') return;
      if (e.code === 'DEPLOY_DISABLED' || e.status === 403) {
        deployDisabled = true;
        configFiles = [];
        resetConfigDrafts();
        renderConfig();
      } else {
        configErrorText = e.message || '加载配置失败';
        renderConfig();
      }
    }
  }

  $('config-reload-btn').addEventListener('click', () => {
    if (isConfigDirty() && !window.confirm('有未保存修改，重新加载将丢弃，是否继续？')) return;
    void loadConfigEnv();
  });
  $('config-add-btn').addEventListener('click', () => {
    if (deployDisabled) return;
    const keyInput = $('config-new-key');
    const valueInput = $('config-new-value');
    const key = keyInput.value.trim();
    const value = valueInput.value;
    if (!key) { configErrorText = '请输入新配置键'; renderConfig(); return; }
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
      configErrorText = `非法配置键: ${key}`;
      renderConfig();
      return;
    }
    if (configDrafts[key] || configNewRows.some(r => r.key.trim() === key)) {
      configErrorText = `配置键重复: ${key}`;
      renderConfig();
      return;
    }
    configErrorText = '';
    configNewRows.push({ key, value });
    keyInput.value = '';
    valueInput.value = '';
    renderConfig();
  });
  $('config-save-btn').addEventListener('click', async () => {
    const file = activeConfigFile();
    if (!file) { configErrorText = '配置未加载'; renderConfig(); return; }
    if (!isConfigDirty()) { configErrorText = '没有需要保存的修改'; renderConfig(); return; }
    const updates = {};
    const unset = [];
    const existingKeys = new Set();
    for (const e of Object.values(configDrafts)) {
      existingKeys.add(e.key);
      if (e.unset) { unset.push(e.key); continue; }
      if (e.secret) {
        if (e.pendingSecret !== '') updates[e.key] = e.pendingSecret;
      } else if (e.value !== e.original) {
        updates[e.key] = e.value;
      }
    }
    for (const row of configNewRows) {
      const key = row.key.trim();
      if (!key && row.value === '') continue;
      if (!key) { configErrorText = '新增配置项缺少键名'; renderConfig(); return; }
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
        configErrorText = `非法配置键: ${key}`;
        renderConfig();
        return;
      }
      if (existingKeys.has(key)) {
        configErrorText = `配置键重复: ${key}`;
        renderConfig();
        return;
      }
      existingKeys.add(key);
      updates[key] = row.value;
    }
    if (!Object.keys(updates).length && !unset.length) {
      configErrorText = '没有需要保存的修改';
      renderConfig();
      return;
    }
    const action = `更新 ${Object.keys(updates).length} 项${unset.length ? `、删除 ${unset.length} 项` : ''}`;
    if (!window.confirm(`确认保存 ${file.label}（${action}）？`)) return;
    configErrorText = '';
    configNotice = '';
    try {
      const r = await api('/api/config/env', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          file: file.id, expected_mtime_ms: file.mtime_ms, updates, unset,
        }),
      });
      const idx = configFiles.findIndex(f => f.id === file.id);
      const updated = {
        id: file.id, label: file.label, exists: r.exists,
        mtime_ms: r.mtime_ms, entries: r.entries || [],
      };
      if (idx >= 0) configFiles[idx] = updated;
      configNotice = r.restartRequired === 'monitor'
        ? '已保存到 monitor/.env，需重启监控进程生效；若修改了 MONITOR_TOKEN，重启后需用新令牌重新登录。'
        : '已保存到 server/.env，需重启主项目生效：可前往「项目部署」执行一键启动（或按现有部署流程重启）。';
      resetConfigDrafts();
      renderConfig();
    } catch (e) {
      if (e.message === 'unauthorized') return;
      configErrorText = e.message || '保存失败';
      renderConfig();
    }
  });

  function switchTab(tab) {
    activeTab = tab;
    $('overview-view').hidden = tab !== 'overview';
    $('logs-view').hidden = tab !== 'logs';
    $('deploy-view').hidden = tab !== 'deploy';
    $('config-view').hidden = tab !== 'config';
    $('tab-overview').classList.toggle('active', tab === 'overview');
    $('tab-logs').classList.toggle('active', tab === 'logs');
    $('tab-deploy').classList.toggle('active', tab === 'deploy');
    $('tab-config').classList.toggle('active', tab === 'config');
    stopOverview();
    stopLog();
    stopDeploy();
    if (tab === 'overview') startOverview();
    else if (tab === 'logs') startLog();
    else if (tab === 'deploy') startDeploy();
    else if (tab === 'config') void loadConfigEnv();
  }
  $('tab-overview').addEventListener('click', () => switchTab('overview'));
  $('tab-logs').addEventListener('click', () => switchTab('logs'));
  $('tab-deploy').addEventListener('click', () => switchTab('deploy'));
  $('tab-config').addEventListener('click', () => switchTab('config'));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { stopOverview(); stopLog(); stopDeploy(); }
    else if (token) {
      if (activeTab === 'overview') startOverview();
      else if (activeTab === 'logs') startLog();
      else if (activeTab === 'deploy') startDeploy();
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
