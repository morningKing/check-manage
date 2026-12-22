# 独立系统监控 Dashboard 设计

**日期**：2026-12-21  
**状态**：设计已与用户确认，待 spec 复核  
**范围**：新增独立监控程序 `monitor/`；迁移主管理端「运行日志」页面；主后端新增只读 `/metrics/runtime` 计数端点

---

## 1. 背景与目标

当前系统运行状态依赖人工执行 `scripts/prod-slow-diag/`、临时查日志与直接查库，缺少持续可视化与历史趋势；主后端整体不可用（全部 502）时，集成式监控页也会同步失联。

本期目标：

1. 提供一个**独立常驻监控程序**：不 `import app.py`、不依赖主后端进程和主后端连接池；主后端崩溃/全部 502 时仍能展示主机、进程、端口、日志现场。
2. 覆盖**完整运行态**：主机资源、关键进程、端口与 HTTP 探针、PostgreSQL 与批任务/租约/outbox、OpenCode 状态、日志错误摘要、可选后端运行线程/SSE/Hub 计数。
3. 提供本地 SQLite 历史与页面阈值告警（不外发）。
4. 将主管理端「系统运维 → 运行日志」页面**迁移**到独立监控程序中；保留主后端 `/ai/logs/*` 接口以兼容内置 MCP `run_log_tail`。

---

## 2. 已确认的决策

| 决策项 | 结论 |
|---|---|
| 部署形态 | 独立监控程序（独立进程、独立端口） |
| 部署位置/访问 | 与主系统同机常驻，独立端口，允许内网浏览器访问；使用 token 鉴权 |
| 监控深度 | 完整运行态（主机 + 进程 + 服务探针 + PG/批任务 + OpenCode + 日志 + 告警） |
| 历史与告警 | SQLite 本地历史 + 页面告警；不做外发通知 |
| 技术方案 | 轻量独立 Python 进程 + 单页静态 HTML/CSS/JS（无 npm 构建、无 CDN 依赖） |
| 日志迁移边界 | 页面迁移到新监控；移除主管理端「运行日志」入口/页面；保留主后端 `/ai/logs/*` 与 `log_tail.py` 兼容 MCP `run_log_tail` |
| 后端小改动 | 新增只读 `GET /metrics/runtime` 返回线程/SSE/Hub 计数；后端不可用时监控自动跳过 |

---

## 3. 总体架构

```text
monitor/server.py（独立进程）
  ├─ config.py            读取 monitor/.env，并只读解析 server/.env 的部署参数
  ├─ 采样线程（1 条）      每 MONITOR_SAMPLE_INTERVAL_SEC 采集：
  │    ├─ host.py           psutil 主机指标
  │    ├─ processes.py      进程角色识别与指标
  │    ├─ services.py       TCP/HTTP 健康探针
  │    ├─ database.py       只读 PG 指标 + 批任务/租约/outbox/表膨胀
  │    ├─ logs.py           增量读取日志错误摘要
  │    └─ runtime.py        可选读取主后端 /metrics/runtime
  ├─ alerts.py             阈值去抖/冷却/恢复
  ├─ store.py              SQLite 历史/告警事件/保留期清理
  ├─ log_tail.py           日志跟尾纯函数（独立实现，与旧契约一致）
  └─ ThreadingHTTPServer   静态页面 + JSON API + 日志跟尾 API（token 鉴权）
        └─ static/         index.html + app.js + style.css
```

- 监控进程**不 import 主后端模块**（除主后端 HTTP 探针外完全独立）；只读解析 `server/.env` 用于发现端口、DB、日志路径、`AI_CHAT_LOG_FILE` 等。
- 采样失败隔离：每个采集器单次异常只记入该模块的 `lastError`，不会终止采样循环；慢 HTTP/PG 使用短超时，不阻塞主机指标采集。
- 监控自身线程模型：1 条采样线程 + 1 条主 HTTP 接受线程 + 每并发 HTTP 请求 1 条处理线程（请求均为短请求；日志 tail 单次最多读 256KB；不建立后台 SSE 连接）。SQLite 写入仅采样线程执行，API 用独立只读连接；开启 WAL + busy_timeout。

---

## 4. 部署与配置

### 4.1 启动方式

- 独立命令：`python monitor/server.py`（后续实现可提供 `monitor/start.sh`/计划任务说明，但**不由 `proxy.py` 拉起**，避免主栈挂掉时被一起杀掉）。
- 依赖声明在 `monitor/requirements.txt`：`psutil`、`psycopg2-binary`、`requests`、`python-dotenv`。
- 配置文件 `monitor/.env`（模板 `monitor/.env.example`）；同时只读解析 `<deploy_root>/server/.env` 获取主系统参数。

### 4.2 配置项

`monitor/.env`：

| 配置 | 默认 | 说明 |
|---|---|---|
| `MONITOR_HOST` | `127.0.0.1` | 内网访问时设 `0.0.0.0`；非回环监听缺 `MONITOR_TOKEN` 必须拒绝启动 |
| `MONITOR_PORT` | `8090` | 独立监听端口 |
| `MONITOR_TOKEN` | 无（必须配置） | 页面/API 访问令牌；从环境或密钥管理注入，禁止写入仓库/日志 |
| `MONITOR_DB_PATH` | `<monitor>/data/monitor.db` | SQLite 历史库路径 |
| `MONITOR_DEPLOY_ROOT` | `monitor/` 的上一级 | 部署根目录，用于定位 `server/` 与日志 |
| `MONITOR_STACK_ENV_FILE` | `<deploy_root>/server/.env` | 主系统参数来源 |
| `MONITOR_SAMPLE_INTERVAL_SEC` | `3` | 实时采样周期 |
| `MONITOR_PERSIST_INTERVAL_SEC` | `15` | SQLite 标量持久化周期 |
| `MONITOR_DB_SAMPLE_INTERVAL_SEC` | `10` | PG/批任务查询周期（独立于主机采样） |
| `MONITOR_RETENTION_DAYS` | `7` | SQLite 采样与告警事件保留天数 |
| `MONITOR_HTTP_TIMEOUT_SEC` | `2` | 健康探针超时 |
| `ALERT_ENABLED` | `1` | 页面告警总开关 |
| `ALERT_CPU_PCT` / `ALERT_CPU_SUSTAIN_SEC` | `85` / `15` | CPU 告警阈值与持续时间 |
| `ALERT_MEM_AVAILABLE_WARN_PCT` / `_CRIT_PCT` | `20` / `10` | 可用内存警告/严重阈值 |
| `ALERT_DISK_FREE_WARN_PCT` / `_CRIT_PCT` | `20` / `10` | 磁盘剩余警告/严重阈值 |
| `ALERT_DB_CONN_WARN_PCT` | `80` | PG 连接使用率警告阈值 |
| `ALERT_LEASE_HEARTBEAT_WARN_SEC` | `60` | 批 worker 租约心跳年龄警告阈值 |
| `ALERT_BATCH_FAILED_WARN` | `5` | 最近 1 小时 failed 子会话数警告阈值 |
| `ALERT_LOG_ERROR_WARN_COUNT` / `_WINDOW_SEC` | `5` / `300` | 日志 ERROR 突增告警 |
| `ALERT_WARMUP_SAMPLES` | `3` | 需要持续 N 次采样确认的普通阈值（如 CPU）去抖窗口 |
| `ALERT_COOLDOWN_SEC` | `60` | 同告警键重复触发冷却 |

主系统参数自动发现（读取 `server/.env`，不修改/不回显敏感值）：
- `PROXY_PORT`（默认 8080）、`BACKEND_URL`（默认 `http://127.0.0.1:3001`，解析 host/port 做直连探针）、`FLASK_PORT`（默认 3002，dev 兜底）、`OPENAPI_SPLIT` / `OPENAPI_PORT`（默认关闭/3004）、`MCP_HEALTH_URL`（默认 `http://127.0.0.1:3003/health`）、`OPENCODE_BASE_URL`（默认 `http://127.0.0.1:4096`）、`DB_HOST/PORT/NAME/USER/PASSWORD`、`AI_CHAT_LOG_FILE`、`SE_WS_PORT`（若存在）。
- 端口/URL/路径支持在 `monitor/.env` 中显式覆盖。

### 4.3 鉴权与安全

- 非 `127.0.0.1/::1` 绑定且未配置 `MONITOR_TOKEN`：启动失败并输出明确错误；token 长度 ≥ 16 字节且拒绝示例占位值。
- 静态资源与 `GET /api/healthz` 公开（不返回任何运行数据）；其余 `/api/*` 必须携带 `Authorization: Bearer <token>` 或 `X-Monitor-Token`，使用 `secrets.compare_digest` 校验，失败返回 401 JSON。
- token 不写入 URL、不落日志；浏览器输入后仅存 `localStorage`（提供“退出/更换令牌”）。
- 日志 tail 仅接受白名单逻辑名（`chat/serve/proxy-backend/proxy-mcp/proxy-se/proxy-openapi`），路径不接受用户输入；参数范围校验 `offset >= -1`、`1 <= limit <= 500`，非法返回 400。
- PG 连接使用独立短连接（`connect_timeout=3`，`statement_timeout=2000ms`，只读查询，只读账号或只读 session），不修改业务数据；API 永不返回 DB 密码、token、完整 `.env`。
- 不启用 CORS（同源静态页面访问）；静态文件路径做规范化校验防目录穿越。

---

## 5. 采集指标与数据源

### 5.1 主机资源（`collectors/host.py`）

- `psutil` 采集：CPU 总使用率、核心数、1/5/15 分钟负载（支持时）、内存 total/available/used/percent、swap/pagefile、各磁盘分区 total/used/free/percent、网络累计字节差算收发速率、系统启动时间/uptime。
- 磁盘按挂载点/盘符输出列表，并标记部署根目录所在盘（`deploy_disk`）；API 返回各盘数据。
- 主机指标每 3s 更新；CPU 百分比使用 `psutil.cpu_percent(interval=None)` 非阻塞方式（首次返回 0 后下一次生效）。

### 5.2 关键进程（`collectors/processes.py`）

角色识别（跨平台 `psutil.process_iter(['pid','name','cmdline','create_time','memory_info','num_threads','num_handles','cpu_times'])`；每角色可匹配多 PID；CPU% 用相邻采样 `cpu_times` 差值计算）：

| 角色 | 识别规则（优先级：命令行特征 + 端口归属辅助） | 期望 |
|---|---|---|
| proxy | 命令行含 `proxy.py`（排除 monitor 自身） | 必须 |
| backend | 命令行含 `waitress` + `import app` / `app.py`，或监听后端端口 | 必须 |
| openapi | 命令行含 `openapi_app` | 仅 `OPENAPI_SPLIT=1` 时期望 |
| mcp | 命令行含 `mcp-server` 且含 `main.py` | 期望（缺失告警，AI 能力受损） |
| opencode | 进程名 `opencode` / `opencode.exe` | 期望（缺失严重，AI 不可用） |
| suggest-editor | 命令行含 `suggest-editor-server` / Node 服务 | 可选（插件禁用时不告警） |
| postgres | 进程名 `postgres`（展示主进程+子进程计数与聚合 RSS） | 必须 |

输出：`role, label, status (running/missing/disabled), pids[], count, cpuPct, rssMb, threads, handles, startedAt, uptimeSec, lastError`。

### 5.3 端口与健康探针（`collectors/services.py`）

- 端口：检查 `PROXY_PORT`、主后端端口、`OPENAPI_PORT`（仅启用时）、MCP 端口、`OPENCODE_BASE_URL` 端口、DB 端口（`psutil.net_connections(kind='tcp')` 或连接探测；跨平台处理权限不足时降级为 TCP connect 探测）。
- HTTP 探针（`requests`，`timeout=MONITOR_HTTP_TIMEOUT_SEC`，不跟随重定向）：
  - `proxy -> /api/ai/chat/sessions/running-states`：401/200 视为可达，记录状态码与延迟；502/连接拒绝/超时标记异常并保存 error 原因（如 `502 Backend unavailable`）。
  - `backend -> /ai/chat/sessions/running-states`（直连后端，剥 `/api`）：401/200 正常。
  - `opencode -> /global/health`：解析 `healthy`/`version`。
  - `mcp -> MCP_HEALTH_URL`。
  - `db -> SELECT 1`（`collectors/database.py` 负责）。
  - `openapi`：启用时探测其进程端口/健康。
- 探针输出：`key,label,status(ok/degraded/down/disabled),latencyMs,httpStatus,detail,checkedAt`。

### 5.4 数据库与批任务（`collectors/database.py`）

每次采样使用短连接（`connect_timeout=3`，设置 `statement_timeout=2000ms`，只读）执行固定只读查询：

- 连接与锁：`pg_stat_activity` 统计 total/active/idle/idle in transaction、最长事务秒数、`wait_event_type='Lock'` 会话数；`SHOW max_connections` 计算连接使用率；DB ping 延迟。
- 批任务队列：`ai_chat_sessions` 统计 pending/running/failed(最近1小时)/needs_review/paused（排除 deleted）；`ai_execution_attempts` 统计 claimed/running/recovering；`ai_chat_batches` 可选 active；`ai_batch_worker_leases` 各 lease 心跳年龄；`ai_delivery_outbox` pending/failed 计数。
- 表健康：`dynamic_data` 与 `ai_chat_messages` 的总大小/活行/死行；按总大小取 Top 5 用户表（relname/大小/活行/死行/上次 autovacuum）。
- 所有查询失败独立记录 `lastError`，不阻断 host/process 采样；数据库不返回任何业务内容行。

### 5.5 日志摘要（`collectors/logs.py`）

- 增量读取 6 个白名单日志（与日志查看器共用路径表）：维护每个文件的 `(inode/size/offset)`；每采样周期读取新增完整行（单次最多 256KB，超长行截断），轮转/截断时重置 offset。
- 识别级别/异常模式：`ERROR`、`CRITICAL`、`Traceback`、`Exception`、`502`、`Backend unavailable`、`timeout`、`EventTarget`/`MaxListeners`、`Sse capacity full` 等；按 5 分钟窗口统计错误数，保存最近 20 条异常摘要（时间、日志名、截断后的单行文本）。
- 不把完整日志写入 SQLite；日志查看器实时 tail 直接读文件，不经过采样存储。

### 5.6 后端运行指标（可选源，`collectors/runtime.py`）

主后端新增只读 `GET /metrics/runtime`（无鉴权，与现有 `/metrics` 同级，只返回计数，不含业务数据）：

```json
{
  "ts": 1760000000,
  "threads": {"total": 72, "byPrefix": {"waitress": 64, "oc-event-hub": 2}},
  "sse": {"active": 2, "max": 48},
  "opencodeHubs": 1,
  "listeners": 1
}
```

- 数据来源：`threading.enumerate()`（名称前缀归组）、`utils.sse_guard.active_sse_count()/max_concurrent_sse()`、`utils.opencode_event_hub.active_hub_count()`、`utils.chat_persist.live_listener_sids()` 数量。
- 监控每 `MONITOR_SAMPLE_INTERVAL_SEC` 调用一次；超时/404（旧版后端）/不可达时 `runtime=null` 且不报严重告警（仅面板标注暂不可用）。

---

## 6. 页面布局与交互

单页静态页面，顶部导航两个视图：**总览** / **运行日志**。

### 6.1 总览

1. **顶栏**：标题、总体状态灯（正常/告警/严重）、最近采样时间、采样周期、[手动刷新]、[暂停自动刷新]。
2. **KPI 卡片**：CPU%、可用内存%、部署盘剩余%、proxy/backend 健康与延迟、DB ping、批任务 `running / pending / failed(1h)`、OpenCode 状态、活动告警数。
3. **趋势图**：可切换指标（CPU、内存可用%、磁盘剩余%、网络收发、探针延迟、批任务队列、后端线程/SSE/Hub）；时间范围 `15m / 1h / 6h / 24h / 7d`；原生 SVG 折线（无外部库），显示当前值/最小/最大/最新点。
4. **服务健康矩阵**：proxy/backend/openapi/mcp/opencode/postgres 每项：状态灯、端口、延迟、版本（OpenCode）、错误原因缩写。
5. **进程表**：角色、状态、PID、CPU%、RSS、线程、句柄、uptime；缺失进程高亮红色。
6. **数据库与批任务面板**：连接使用率、activity 状态计数、锁等待、最长事务、批任务计数、租约心跳年龄、outbox 积压、表膨胀 Top5。
7. **告警与异常日志区**：活动告警列表（严重/警告/信息 + 首次/最近时间 + 当前值/阈值）、最近告警事件、最近异常日志摘要（来源 + 时间 + 截断行），点击可跳到运行日志对应日志并预填关键字。
8. 所有数值缺失/采集失败显示 `—` + 错误原因，不阻塞其它面板。

刷新：页面可见时每 3s 请求 `/api/overview`，页面不可见（`visibilitychange`）暂停；历史图按需请求 `/api/history`；所有失败显示“连接中断”并提供重试，不弹全局遮罩/不丢失已有图表。

### 6.2 运行日志（迁移自 `LogViewer.vue`）

完整保留既有行为：

- 顶部切换栏（仅显示 `exists && size > 0` 的白名单日志；首次默认 `chat`；每 10s 刷新文件清单，若当前文件消失自动切到首个可用项）；
- 1.5s 增量轮询 `/api/logs/tail?file=&offset=&limit=300`；`offset=-1` 首屏尾窗，之后按返回 offset 增量；暂停/继续；切文件重置 offset/缓冲并作废在途响应（epoch 序号）；
- 关键字筛选（本地 grep，显示命中/总行数）；自动滚动开关；用户上滚离开底部时暂停自动滚动并出现“回到底部”按钮；清屏；缓冲区上限 5000 行、超出裁剪最早 1000 行并显示裁剪标记；
- 文件缺失显示“等待文件”，请求失败显示“连接中断”并继续重试；轮转/截断显示分隔线并重读尾窗；
- 页面隐藏时停止计时器，恢复可见时重新拉取；
- 视觉保留深色终端面板、等宽字体、行号/文本换行与移动端最小可用布局。

### 6.3 日志查看 API（独立实现）

- `GET /api/logs/files` → `{files: [{name,label,exists,size}]}`，顺序固定 `chat, serve, proxy-backend, proxy-mcp, proxy-se, proxy-openapi`。
- `GET /api/logs/tail?file=<name>&offset=<int>&limit=<int>` → `{file, offset, size, rotated, truncated, missing, lines}`；校验与读取语义逐条对齐 `server/utils/log_tail.py`：
  - `offset=-1`：从末尾 256KB 窗口回读最后 `limit` 行，返回 `offset=size`；残缺首段丢弃；
  - 增量：从 offset 最多读 256KB，仅返回完整行，offset 只推进到最后一个完整换行；
  - `offset > size`：`rotated=true` 并按首屏尾窗重读；单行 >4000 字符截断加 ` …[已截断]`；无换行超长块返回跳过标记并推进 offset；缺失文件 `missing=true`。
  - 非法 `file`/参数返回 400；读取异常返回 500（不抛栈）。
- monitor 内置独立 `log_tail.py`（复制契约实现，不依赖主后端）；单测覆盖与旧模块同一边界。

### 6.4 主管理端日志页迁移

- 移除 `src/views/admin/hub/settingsCatalog.ts` 中 `sys-ops` 的 `logs`（运行日志）条目；移除 `src/views/admin/LogViewer.vue`、`src/api/adminLogs.ts` 及旧前端单测/E2E。
- 保留主后端 `server/routes/ai_logs.py`、`server/utils/log_tail.py`、`/ai/logs/*` 路由与 `server/tests/test_ai_logs_routes.py`；保留 MCP `run_log_tail` 与 `ai_admin_internal` `/ai/logs/tail` 白名单，不做改动。
- 清理/更新任何引用旧设置项的前端测试（如菜单计数断言），确保 `/admin` 不再展示运行日志入口；新监控页承担唯一 UI 入口。

---

## 7. 历史、降采样与告警

### 7.1 SQLite 表

```sql
-- 标量采样：每 MONITOR_PERSIST_INTERVAL_SEC 写入一轮关键标量
CREATE TABLE metric_samples (
  metric TEXT NOT NULL,
  ts_ms  INTEGER NOT NULL,
  value  REAL NOT NULL,
  PRIMARY KEY (metric, ts_ms)
) WITHOUT ROWID;

-- 告警状态迁移事件（触发 / 恢复）
CREATE TABLE alert_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER NOT NULL,
  alert_key TEXT NOT NULL,
  severity TEXT NOT NULL,
  event TEXT NOT NULL,           -- fired | resolved
  message TEXT NOT NULL,
  value REAL,
  meta_json TEXT
);
CREATE INDEX idx_alert_events_ts ON alert_events(ts_ms DESC);

-- 保留期清理
DELETE FROM metric_samples WHERE ts_ms < cutoff;
DELETE FROM alert_events  WHERE ts_ms < cutoff;
```

- 采样键：核心标量（`host.cpu_pct`、`host.mem_available_pct`、`host.swap_pct`、`host.net_sent_bps`、`host.net_recv_bps`、`disk.<drive>.free_pct`、`svc.proxy.latency_ms`、`svc.backend.latency_ms`、`svc.opencode.latency_ms`、`svc.mcp.latency_ms`、`db.ping_ms`、`db.connections`、`batch.pending`、`batch.running`、`batch.failed_1h`、`batch.needs_review`、`batch.attempts_running`、`batch.outbox_pending`、`batch.lease_age_sec`、`runtime.sse_active`、`runtime.hub_count`、`runtime.threads_total`、`proc.<role>.threads`、`proc.<role>.rss_mb`、`proc.<role>.cpu_pct`）。
- 实时高频点（3s）保存在采样线程内存环形缓冲（最近 10 分钟）供 `/api/overview` 与短时折线；SQLite 默认 15s 持久化，保留 7 天，每小时清理一次。
- 历史查询 `GET /api/history?metrics=a,b&range=15m|1h|6h|24h|7d`：
  - 指标名白名单校验（最多 8 个），未知指标返回 400；
  - 聚合桶：15m→15s，1h→15s，6h→60s，24h→300s，7d→900s；SQL 按 `ts_ms / bucket` 取 avg/min/max；返回 `{range, stepSec, series: {metric: [{ts, avg, min, max}]}}`；
  - 无数据返回空数组，不报错。

### 7.2 告警规则与状态机

- 规则评估在采样线程内执行；每个键维护 `since`（条件首次成立时间）与上次状态：
  - 持续类（CPU 阈值）：连续满足 `ALERT_WARMUP_SAMPLES` 次或持续 `ALERT_CPU_SUSTAIN_SEC` 秒才触发；条件消失立刻产生 `resolved`。
  - 立即类（进程/端口/健康探针/DB 不可用、磁盘/内存临界）：首次采样即触发；连续恢复 `ALERT_WARMUP_SAMPLES` 次后恢复（避免抖动）。
  - 冷却：同一键恢复后 `ALERT_COOLDOWN_SEC` 内再次触发只更新状态不重复写 `fired` 事件（或记录 updated? 实现固定为冷却期内抑制重复 fired）。
- 默认规则：
  - 严重：proxy/backend/PG/OpenCode 进程缺失或探针不可达；proxy 探针 502；DB ping 失败；部署盘/任一分区剩余 < `ALERT_DISK_FREE_CRIT_PCT`；可用内存 < `CRIT_PCT`。
  - 警告：CPU ≥ `ALERT_CPU_PCT` 持续；内存可用 < `WARN_PCT`；磁盘剩余 < `WARN_PCT`；PG 连接使用率 > `ALERT_DB_CONN_WARN_PCT`；锁等待 >0 或 `idle in transaction` >5 或最长事务 >30s；批 worker 租约心跳 > `ALERT_LEASE_HEARTBEAT_WARN_SEC` 或缺失；最近 1h failed ≥ `ALERT_BATCH_FAILED_WARN`（默认 5）；outbox pending+failed >0；5 分钟日志 ERROR 数 ≥ `ALERT_LOG_ERROR_WARN_COUNT`；后端线程数 > 可配置上限（默认取 `BACKEND_THREADS + 64`）或 SSE 槽位使用 >90%。
  - `suggest-editor`/OpenAPI 未启用时标 `disabled`，不告警。
- 告警事件写 SQLite；活动告警状态保存在内存并随每次 `/api/overview` 返回；监控进程重启后从下一次采样重新建立活动告警（历史事件保留）。

---

## 8. HTTP API 契约

所有业务 API（除 `/api/healthz`）要求 token；响应 `Content-Type: application/json; charset=utf-8`；错误统一 `{error: {code, message}}` 或 `{error: "..."}` 简洁格式；禁止缓存（`Cache-Control: no-store`）。

| 方法与路径 | 说明 |
|---|---|
| `GET /`、`/app.js`、`/style.css` | 静态单页（公开；无敏感数据） |
| `GET /api/healthz` | `{ok:true, ts}` 监控进程自身存活检查（公开，不探测依赖） |
| `GET /api/overview` | 最新快照：`{ts, status, host, processes, services, database, batch, runtime, logs, alerts, meta}` |
| `GET /api/history?metrics=&range=` | 历史降采样序列（见 §7.1） |
| `GET /api/alerts?limit=100` | 最近告警事件（从 SQLite 读取，按时间倒序） |
| `GET /api/logs/files` | 日志白名单清单（同旧契约） |
| `GET /api/logs/tail?file=&offset=&limit=` | 日志增量跟尾（同旧契约） |

`/api/overview` 中 `meta` 仅含非敏感运行参数：采样间隔、保留天数、版本、最近采集错误摘要；不返回 token/DB 密码/完整环境变量/绝对日志路径（可返回逻辑名与文件名）。

---

## 9. 错误处理与可靠性

- 采集器单次失败捕获异常写入 `lastError`（截断 300 字符，脱敏）并继续；DB/HTTP 超时不会拖垮采样循环。
- 探针使用短超时与连接关闭；日志 tail 只读打开，不锁写侧；SQLite WAL + busy_timeout 避免读写锁冲突。
- 监控进程退出不影响主平台；主后端全部 502 时，overview 仍返回主机/进程/端口/日志/告警，数据库若仍可达则照常采集 DB。
- 日志查看器 API 错误不会崩溃 HTTP 线程；静态路径穿越/非法文件名返回 400/404。
- 配置错误（无效端口、非回环无 token、DB 参数缺失）启动时明确报错退出并指示修复方式；token 永不打印。

---

## 10. 测试与验收

### 10.1 单元测试（monitor/tests，pytest）

- `test_config.py`：`.env` 解析、server/.env 发现/覆写、非回环无 token 拒绝、占位 token 拒绝、默认值。
- `test_host.py` / `test_processes.py`：注入 fake psutil 进程/指标，验证角色识别、多 PID 聚合、缺失状态、CPU 差值计算。
- `test_services.py`：fake HTTP 响应覆盖 401/200 正常、502 `Backend unavailable`、超时、连接拒绝、OpenCode version 解析、disabled 逻辑。
- `test_database.py`：fake cursor 返回固定行，验证查询形状与错误隔离；SQL 只读/参数化检查。
- `test_log_tail.py`：与旧 `log_tail` 相同边界矩阵——首屏尾窗、增量半行、轮转、截断、超长行跳过、缺失、非法参数。
- `test_store.py`：写入/降采样/保留期清理/告警事件读写；WAL/busy_timeout 可用。
- `test_alerts.py`：持续去抖、临界立即告警、冷却、恢复、阈值配置覆盖。
- `test_http_api.py`：真实启动 ThreadingHTTPServer 于随机端口或进程内 handler；验证匿名 401、错误 token 401、token 访问 200、静态资源无敏感信息、overview/history/alerts/logs/files/logs/tail 契约、`file=../` 400、路径穿越 404、`Cache-Control`。
- `test_main_metrics_runtime.py`（server/tests）：新增 `/metrics/runtime` 契约与无敏感字段断言。

### 10.2 旧功能回归

- `server/tests/test_ai_logs_routes.py`、`test_ai_admin_internal.py`、`test_metrics` 相关测试保持通过。
- 前端：更新 settingsCatalog 相关单测（移除 `logs` 后条目计数/权限快照）；`LogViewer.test.ts` 与旧 `adminLogs.ts` 删除；`npm run build` 通过。
- 搜索全仓无残留 `LogViewer.vue`/`/admin/logs` 入口引用（文档迁移说明除外）。

### 10.3 真实链路 E2E（Playwright）

- 新增 `e2e/monitor/`（或独立 Playwright spec）：启动真实 `monitor/server.py` 独立进程（临时端口、临时 SQLite、临时 `MONITOR_STACK_ENV_FILE` 与临时日志文件，token 通过 env 注入），不依赖主后端运行。
- 场景：
  1. 打开监控页，token 错误被拒，输入正确 token 后进入总览；KPI/主机/服务/进程/告警区正常渲染；
  2. 运行日志 tab：追加标记行被 1.5s 轮询捕获；暂停不再增长、继续补拉；筛选命中计数正确；切换 `serve` 清空缓冲并选中；文件缺失/连接中断状态可用（通过临时配置触发）；
  3. 主后端模拟不可用（配置指向不可达后端端口/删除测试进程）后总览出现严重告警与健康矩阵红色，页面仍正常刷新；DB 不可达同样降级不白屏；
  4. 历史范围切换触发 `/api/history` 并渲染曲线。
- 验收：前端无外部 CDN 请求；页面在 1280×800 与移动窄屏下可用。

---

## 11. 文件改动清单（预计）

**新增**
- `monitor/`：`server.py`、`config.py`、`store.py`、`alerts.py`、`log_tail.py`、`collectors/{__init__,host,processes,services,database,logs,runtime}.py`、`static/{index.html,app.js,style.css}`、`requirements.txt`、`.env.example`、`tests/*`、`README.md`
- `docs/ops/system-monitor.md`（启动/配置/排查/安全说明）
- `e2e/monitor/system-monitor.spec.ts`（或项目既有 E2E 结构下的等价位置）
- `server/tests/test_metrics_runtime.py`

**修改**
- `server/routes/metrics.py`：新增 `GET /metrics/runtime`
- `src/views/admin/hub/settingsCatalog.ts`：移除 `logs` 入口（及对应前端测试）
- 相关文档（旧运行日志页面使用说明指向新监控；`CLAUDE.md` 如需补充启动命令）
- `.gitignore`：忽略 `monitor/data/`、`monitor/*.log` 等运行产物

**删除**
- `src/views/admin/LogViewer.vue`
- `src/api/adminLogs.ts`
- `src/views/admin/__tests__/LogViewer.test.ts`
- `e2e/ai-full/admin-log-viewer.spec.ts`

**保留不动**
- `server/routes/ai_logs.py`、`server/utils/log_tail.py`、`server/tests/test_ai_logs_routes.py`
- `mcp-server/tools/run_log_tail.py`、`server/routes/ai_admin_internal.py` 中 `/ai/logs/tail` 白名单

---

## 12. 明确不做（YAGNI）

- 不做多主机/远程 agent 采集、Docker/K8s 集群监控。
- 不做 SSO/多用户角色；仅单 token，与主系统账号解耦。
- 不做 Webhook/邮件/短信外发告警；仅页面告警。
- 不引入 Prometheus/Grafana、不引入前端构建链/CDN。
- 不持久化完整运行日志全文、不修改主后端业务逻辑/数据库 schema，不改变批任务/SSE/OpenCode 行为。
