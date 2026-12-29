# 独立系统监控 Dashboard 运维说明

## 部署

1. 确认已安装 Python 依赖：`pip install -r monitor/requirements.txt`
2. `cp monitor/.env.example monitor/.env`，从密钥服务注入 `MONITOR_TOKEN`（>=16 字节随机值）；内网访问设置 `MONITOR_HOST=0.0.0.0`、按需修改 `MONITOR_PORT`（默认 8090）
3. 启动：`python monitor/server.py`（不要在 proxy.py 内拉起；建议独立计划任务/服务守护）
4. 验证：`curl http://127.0.0.1:8090/api/healthz` 返回 `{"ok": true}`；浏览器打开面板输入 token

## 页面与功能

- 总览：KPI、资源趋势（指标选择器 + 15m/1h/6h/24h/7d 范围，原生 SVG 折线，显示当前/最小/最大/最新点）、服务健康矩阵（状态/端口/延迟/详情，缺失进程红色高亮）；OpenAPI 独立进程（`OPENAPI_SPLIT=1`）纳入进程/服务/线程监控
- 关键进程自动自愈（`AUTOHEAL_*`，默认开启，同时受 `DEPLOY_ENABLED=1` 约束）：
  - 触发：仅处理「进程缺失」（psutil 角色扫描不到；不做 HTTP 健康检查/卡死检测）；连续 `AUTOHEAL_MISSING_THRESHOLD`（默认 3）次采样缺失才触发，动作在后台线程执行不阻塞采样；失败按 `AUTOHEAL_COOLDOWN_SEC * 2^(n-1)` 退避封顶 `AUTOHEAL_MAX_BACKOFF_SEC`，稳定运行 `AUTOHEAL_STABLE_SEC` 后重置；`AUTOHEAL_ROLES` 可限制参与角色
  - 角色动作：`proxy` 缺失时执行与项目部署相同的 `bash start.sh --skip-build`（整栈拉起，期间其余角色等待不单独恢复）；`backend`/`openapi`/`mcp`/`opencode` 调用部署根下固定脚本 `server/scripts/recover_component.py <role>`（cwd=server）——backend/openapi/mcp 按 proxy 同款命令拉起并等待健康，opencode 走 `opencode_global.restart_serve()`（带所有权保护与健康等待），超时 `AUTOHEAL_ACTION_TIMEOUT_SEC`（默认 120s）
  - 跳过/委派：`backend` 在 proxy 后端看门狗开启（`BACKEND_WATCHDOG_INTERVAL_SEC>0`，默认开）时交给看门狗、不重复拉起；`openapi` 仅 `OPENAPI_SPLIT=1` 时参与；`suggest-editor` 由 proxy reconcile 线程维护、`postgres` 为外部服务，均不接管
  - 状态与可见性：`/api/overview` 返回 `autoheal`（enabled/disabledReason/missingThreshold/cooldownSec/roles 各角色 missingStreak、inProgress、lastResult、lastMessage、lastAttemptAt、lastSuccessAt、note）；页面进程表新增「自动自愈」列与标题摘要；消息脱敏（token/DB 密码）并截断
  - 关闭方式：`monitor/.env` 设 `AUTOHEAL_ENABLED=0`（或只读模式 `DEPLOY_ENABLED=0`），重启监控生效；维护停服务前请先关闭，否则监控会按缺失自动拉起
  - OpenAPI 路由恢复：proxy 侧 `openapi-reconcile` 线程在 `OPENAPI_SPLIT=1` 时每 5s 探活 `/healthz`，独立进程被自愈拉起后自动把路由态切回（此前拒连置 down 后需重启 proxy 才恢复）
- OpenAPI 监控口径：进程表/历史指标 `proc.openapi.threads` 采集其实际 OS 线程数；`runtime.threads_total` 在 `OPENAPI_SPLIT=1` 时为主后端线程数 + OpenAPI 进程线程数（明细见 `runtime.threads.mainBackendTotal` / `runtime.threads.openapiProcessThreads`），拆分关闭时不并入；`runtime.openapi_threads` 可在趋势图查看；告警 `proc.openapi` / `svc.openapi`（仅拆分启用时）与 `runtime.openapi_threads`（阈值 `ALERT_OPENAPI_THREADS_WARN`，默认 `OPENAPI_THREADS + 64`）
- 数据库与批任务：连接使用率（connections/max_connections）、active/idle/idle_in_transaction、批任务 needs_review/paused/attempts_running/failed_1h、租约心跳、outbox、表膨胀 Top5；历史指标新增 `db.lock_waiting` / `db.max_xact_sec` / `db.idle_in_transaction`
- 线程等待现场（`线程现场` 面板，监控线程卡死/等待现场）：
  - 数据源：主后端与 OpenAPI 进程 `GET /metrics/threads`（threading.enumerate + sys._current_frames 只读线程栈快照，仅本机回环来源可访问）、Proxy `GET /__monitor/threads`（同样的回环限制）；按 `(thread ident, stackHash)` 跟踪栈持续不变的时长 `waitedSec`
  - 展示：角色摘要（线程数/卡死候选数/最长停滞/等待分类计数）+ 角色页签线程表（线程名、等待类型：空闲/长连接空闲/流等待/队列/锁条件/网络IO/其他/采集线程、停滞秒数、顶部栈帧、可展开调用栈）；空闲类与采集线程不计卡死候选
  - 自动抓取现场：DB 锁等待/空闲事务>5/最长事务>30s、探针异常或延迟 >= `ALERT_THREAD_CAPTURE_LATENCY_MS`（默认 2000ms）、线程数超阈值、SSE 槽位饱和、出现卡死候选（栈停滞 >= `ALERT_THREAD_STUCK_SEC` 默认 60s）时，自动把各进程完整线程快照写入监控 SQLite `thread_snapshots`（同因冷却 `MONITOR_THREAD_CAPTURE_COOLDOWN_SEC` 默认 60s，最多 200 条并随保留期清理）；页面「抓取快照」可手动抓取，点击历史快照查看当时线程栈
  - 告警：`thread.stuck`（warning，卡死候选数 > 0，消息含各角色数量）；`POST /api/threads/capture` 与 `GET /api/threads` / `GET /api/threads?role=...` / `GET /api/threads/snapshots/<id>` 提供 API
- 告警与异常日志：活动告警（首次/最近时间）、最近告警事件（`/api/alerts`）；最近异常日志可点击跳到「运行日志」对应来源并预填筛选关键字
- 崩溃根因诊断（`崩溃诊断` 面板；`/api/overview` 的 `crashes` 与 `GET /api/crashes?limit=1..100`）：
  - 采集：监控每轮采样检测角色 `running -> missing` 过渡；同时增量消费 `server/crash-events.jsonl`（`CRASH_EVENTS_FILE` 可覆盖）——proxy 的 backend-watchdog 退出、proxy 启动期子进程立即退出、proxy 进程未捕获异常/非零退出都会写结构化事件（pid/exitCode/uptime/日志尾/traceback），可覆盖 watchdog 秒级自动重启导致监控采样看不到缺失的间隙
  - 证据：退出码、运行时长、最后 PID/在册时间、roles 对应日志尾（`proxy.log` / `proxy-backend.log` / `proxy-openapi.log` / `proxy-mcp.log` / `proxy-se.log` / `oc-serve.log`）、异常堆栈、Windows Application 事件日志 1000/1001/1002（按最后 PID 与时间窗匹配，提取异常码/故障模块/应用名；非 Windows 或读取失败时跳过）、崩溃前最多 6 轮采样指标（CPU/可用内存/磁盘/进程 RSS/CPU/线程）
  - 归类（确定性规则，不调用 LLM）：`python_exception` / `dependency_error` / `syntax_error` / `memory_error` / `memory_pressure` / `port_bind_error` / `database_error` / `permission_error` / `file_error` / `native_crash`（含 Windows 异常码映射与故障模块）/ `interrupted` / `clean_exit` / `abnormal_exit` / `log_error` / `unknown`（明确提示可能为外部终止或日志缺失）
  - 合并与存储：同一 role + pid（或未知 pid）120s 内的事件/缺失过渡合并为一条；持久化到监控 SQLite `crash_incidents`（随 `MONITOR_RETENTION_DAYS` 清理），`/api/overview` 返回最近 10 条，页面可展开查看证据并一键跳转到对应日志文件；证据中的 MONITOR_TOKEN/DB 密码脱敏
  - proxy 日志：`proxy.py` 以 `__main__` 启动时轮转并 tee stdout/stderr 到 `server/proxy.log`（>10MB 轮转 `.1`），启用 `faulthandler`，并捕获未处理异常/非零退出写 crash 事件；子进程 backend/openapi 设置 `PYTHONFAULTHANDLER=1`
- 顶部显示采样周期与 `meta.lastErrors` 采集器/采样线程错误摘要
- 运行日志：7 个白名单日志（chat / serve / proxy / proxy-backend / proxy-mcp / proxy-se / proxy-openapi）1.5s 增量跟尾、暂停/继续、筛选、切文件、文件缺失显示“等待文件”
- 项目部署（`项目部署` 页签）：
  - Git 拉取：固定部署根执行 `git status --porcelain --untracked-files=no` 检查已跟踪改动，有改动拒绝；`git pull --ff-only` 非交互（超时 `DEPLOY_GIT_TIMEOUT_SEC`），输出中的 URL 凭据脱敏
  - dist 上传：`POST /api/deploy/dist` 原始 zip 请求体；校验 zip-slip/盘符/冒号/符号链接/加密包/文件数/解压总大小（`DEPLOY_UPLOAD_MAX_MB`、`DEPLOY_DIST_MAX_UNCOMPRESSED_MB`、`DEPLOY_DIST_MAX_FILES`）；识别根目录或顶层 `dist/` 布局（需 `index.html` + `assets/`）；解压到临时目录后备份旧 `dist/` 原子替换，失败回滚并清理
  - 一键启动：固定执行 `bash start.sh --skip-build`（后台分离，日志写 `monitor/data/deploy-start.log`）；要求 `start.sh` 与 `dist/index.html` 存在；监控端口与 start.sh 清理端口（8080/3001/3003/3004/1234 及栈配置端口）冲突时拒绝启动，避免误杀监控自身
- 环境配置修改器（`环境配置` 页签）：Web 管理 `server/.env` 与 `monitor/.env`（`MONITOR_ENV_FILE` 可覆盖后者路径）；行级解析保留注释、空行、顺序与重复生效键；敏感键（键名含 `PASSWORD/SECRET/TOKEN/KEY/CREDENTIAL/AUTH`）只返回 `已配置/未配置`，值永不回显；普通键可改，敏感键留空保持不变、显式删除；`POST /api/config/env` 带 `expected_mtime_ms` 乐观锁，冲突 409；写同目录临时文件后 `os.replace` 原子替换；`server/.env` 保存会自动热刷新监控的栈配置（`OPENAPI_SPLIT`/端口/探针/日志/DB 采集），主项目仍需重启生效，`monitor/.env` 保存提示重启监控（`MONITOR_TOKEN` 额外强度校验且禁止删除）；与部署操作共用一把操作锁（忙时 409 `DEPLOY_BUSY`），日志只记录文件名与键名不记录值

## 数据来源与安全

- 读取 `server/.env`（`MONITOR_STACK_ENV_FILE` 可覆盖，相对路径按 `monitor/` 目录解析以支持 `../server/.env`）发现端口/DB/日志路径
- 部署与配置修改器写操作受 `DEPLOY_ENABLED` 总开关控制（默认 1，0 时所有 `/api/deploy/*` 与 `/api/config/env` 返回 403 `DEPLOY_DISABLED`）；所有接口仍需 `MONITOR_TOKEN` 鉴权，配置读写响应 `Cache-Control: no-store`
- 环境配置修改器写文件固定为 `server/.env` 与 `monitor/.env`（无用户路径参数），拒绝符号链接，原子写保留权限；敏感值不进入 GET/PUT 响应与日志
- 部署根固定为 `MONITOR_DEPLOY_ROOT`（默认 monitor 上一级）；zip 解压禁止路径穿越/符号链接/越界，临时目录与备份均在部署根内清理
- `DEPLOY_*` 限制项：`DEPLOY_UPLOAD_MAX_MB`(200)、`DEPLOY_DIST_MAX_UNCOMPRESSED_MB`(500)、`DEPLOY_DIST_MAX_FILES`(5000)、`DEPLOY_GIT_TIMEOUT_SEC`(120)
- 自动自愈限制项：`AUTOHEAL_ENABLED`(1)、`AUTOHEAL_ROLES`(proxy/backend/openapi/mcp/opencode)、`AUTOHEAL_MISSING_THRESHOLD`(3)、`AUTOHEAL_COOLDOWN_SEC`(30)、`AUTOHEAL_MAX_BACKOFF_SEC`(300)、`AUTOHEAL_STABLE_SEC`(60)、`AUTOHEAL_ACTION_TIMEOUT_SEC`(120)；恢复脚本路径固定为 `<MONITOR_DEPLOY_ROOT>/server/scripts/recover_component.py`（无用户可控路径/角色白名单校验），子进程使用参数列表 `shell=False`；恢复脚本输出中的 token/DB 密码由监控脱敏后展示
- `MONITOR_TOKEN` 长度 >=16 字节、拒绝首尾空白与占位值；比较按 UTF-8 字节执行，非 ASCII 请求头返回 401 JSON
- 所有 `/api/*`（除 `/api/healthz`）需 `Authorization: Bearer <MONITOR_TOKEN>` 或 `X-Monitor-Token`
- `/api/history` 仅接受已知指标白名单（固定标量 + 当前磁盘/服务/进程/配置派生名称），未知指标返回 400
- PostgreSQL 采集使用短连接 + `statement_timeout=2000` + `default_transaction_read_only=on` 与 `set_session(readonly=True)` 双重只读防线
- 线程快照端点只返回 Python 栈帧位置（文件/行/函数名，不含局部变量/源码文本），主后端/OpenAPI 的 `/metrics/threads` 与 Proxy 的 `/__monitor/threads` 均只允许回环地址（127.0.0.1/::1），非回环返回 403；监控历史快照仅存本机 SQLite `thread_snapshots`
- 线程现场配置项：`ALERT_THREAD_STUCK_SEC`(60)、`ALERT_THREAD_CAPTURE_LATENCY_MS`(2000)、`MONITOR_THREAD_CAPTURE_COOLDOWN_SEC`(60)、`MONITOR_THREAD_SNAPSHOT_ENABLED`(1)
- 日志查看白名单 7 个文件（新增 `proxy` → `server/proxy.log`）；旧 `/ai/logs/*` 保留给 MCP `run_log_tail`（主管理端「运行日志」入口已迁移，其白名单仍为 6 个）
- 崩溃诊断证据只读取 `server/` 下白名单日志与 `server/crash-events.jsonl`（`CRASH_EVENTS_FILE` 可覆盖路径）；Windows 事件查询固定执行 `wevtutil.exe qe Application /q '<常数 XPath>' /f:xml`（无用户输入、参数列表）；证据消息在落库/返回前脱敏 MONITOR_TOKEN 与 DB 密码
- 监控自带独立 SQLite：`monitor/data/monitor.db`（可通过 `MONITOR_DB_PATH` 修改）；保留期 `MONITOR_RETENTION_DAYS` 默认 7 天（含 crash_incidents）

## 测试

- 单测：`python -m pytest monitor/tests -q`
- 真实链路 E2E：`npm run test:e2e:monitor`（`playwright.monitor.config.ts`，临时端口/SQLite/日志与 token env 注入，不依赖主后端）
- 主 `playwright.config.ts` 已 `testIgnore` `e2e/monitor/**`；`npm run test:e2e` 不会尝试拉起监控
- 关键页面 `data-test`：`history-metric`、`history-range`、`history-stats`、`history-chart`、`alert-events`、`recent-error-item`、`table-bloat`、`collector-errors`、`overview-meta`、`service-<key>`、`proc-row-<role>`、`proc-heal-<role>`、`autoheal-summary`、`crash-panel`、`crash-summary`、`crash-item`、`crash-item-summary`、`crash-open-log`；线程现场 `threads-meta`、`thread-role-<role>`、`thread-role-tab-<role>`、`thread-row`、`thread-stuck-badge`、`thread-stack-details`、`thread-snapshots`、`thread-snapshot-item`、`threads-capture-btn`、`thread-snapshot-detail`；部署/配置页 `tab-deploy`、`tab-config`、`deploy-git-pull`、`deploy-dist-file`、`deploy-dist-upload`、`deploy-start`、`deploy-log`、`config-file-<id>`、`config-input`、`config-secret-input`、`config-save`、`config-restart-notice`
- 单测覆盖 env_editor（解析/脱敏/校验/原子写/冲突/符号链接）、deploy（zip-slip/符号链接/限制/布局/回滚、真实 git 快进/脏工作区/non-ff/超时脱敏、一键启动与运行中防重）、HTTP ops API（鉴权/禁用/锁/脱敏/上传/启动）、healer（缺失阈值/运行重置/proxy 整栈/角色白名单/看门狗与 split 跳过/失败退避/脱敏/恢复脚本调用）、crash_diag（规则归类/Windows XML 解析/缺失过渡/事件合并/指标与日志证据/脱敏）、`server/scripts/recover_component.py`（角色分派与失败路径）、proxy 取证日志/事件（tee/轮转/事件 append/看门狗与启动失败写事件）；E2E `system-monitor-ops.spec.ts` 覆盖真实配置保存、git pull、zip 上传替换与一键启动，`system-monitor-autoheal.spec.ts` 覆盖真实 monitor 自愈链路（缺失角色→拉起子进程→运行恢复、proxy 缺失→start.sh），`system-monitor-crash.spec.ts` 覆盖真实崩溃诊断链路（角色 running→missing → 归类 python_exception → 证据/日志跳转），`system-monitor-threads.spec.ts` 覆盖真实线程现场链路（stub 后端/Proxy 线程栈 → 卡死候选 → 自动/手动快照落库 → 详情栈帧与历史指标）；后端单测覆盖 `utils/thread_snapshot`、主后端/OpenAPI `/metrics/threads` 与 proxy `/__monitor/threads` 回环端点

## 故障排查

- 启动失败先看 stderr：缺少 `MONITOR_TOKEN`、端口占用、`monitor/requirements.txt` 依赖未安装
- 监控页显示组件不可用：检查 `server/.env` 端口/DB 配置或设置 `MONITOR_*` 覆盖；后端 502 时监控进程本身应仍可打开
- 修改配置后重启监控进程（端口/token/采样周期/`monitor/.env` 告警阈值在启动时读取；`server/.env` 通过「环境配置」保存会热刷新栈配置，直接手改 `server/.env` 文件仍需重启监控才能刷新探测目标）
- 部署/配置页签提示 403：确认 `DEPLOY_ENABLED=1` 且请求携带正确 token；配置保存 409 `ENV_CHANGED` 表示文件被外部修改，请重新加载后再保存；409 `DEPLOY_BUSY` 表示已有部署或配置保存操作进行中
- 一键启动失败先看 `monitor/data/deploy-start.log`；Windows 上要求 PATH 中存在 Git Bash（`bash`），且监控端口不能与 start.sh 清理端口冲突
