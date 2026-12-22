# 独立系统监控 Dashboard 运维说明

## 部署

1. 确认已安装 Python 依赖：`pip install -r monitor/requirements.txt`
2. `cp monitor/.env.example monitor/.env`，从密钥服务注入 `MONITOR_TOKEN`（>=16 字节随机值）；内网访问设置 `MONITOR_HOST=0.0.0.0`、按需修改 `MONITOR_PORT`（默认 8090）
3. 启动：`python monitor/server.py`（不要在 proxy.py 内拉起；建议独立计划任务/服务守护）
4. 验证：`curl http://127.0.0.1:8090/api/healthz` 返回 `{"ok": true}`；浏览器打开面板输入 token

## 页面与功能

- 总览：KPI、资源趋势（指标选择器 + 15m/1h/6h/24h/7d 范围，原生 SVG 折线，显示当前/最小/最大/最新点）、服务健康矩阵（状态/端口/延迟/详情，缺失进程红色高亮）；OpenAPI 独立进程（`OPENAPI_SPLIT=1`）纳入进程/服务/线程监控
- OpenAPI 监控口径：进程表/历史指标 `proc.openapi.threads` 采集其实际 OS 线程数；`runtime.threads_total` 在 `OPENAPI_SPLIT=1` 时为主后端线程数 + OpenAPI 进程线程数（明细见 `runtime.threads.mainBackendTotal` / `runtime.threads.openapiProcessThreads`），拆分关闭时不并入；`runtime.openapi_threads` 可在趋势图查看；告警 `proc.openapi` / `svc.openapi`（仅拆分启用时）与 `runtime.openapi_threads`（阈值 `ALERT_OPENAPI_THREADS_WARN`，默认 `OPENAPI_THREADS + 64`）
- 数据库与批任务：连接使用率（connections/max_connections）、active/idle/idle_in_transaction、批任务 needs_review/paused/attempts_running/failed_1h、租约心跳、outbox、表膨胀 Top5
- 告警与异常日志：活动告警（首次/最近时间）、最近告警事件（`/api/alerts`）；最近异常日志可点击跳到「运行日志」对应来源并预填筛选关键字
- 顶部显示采样周期与 `meta.lastErrors` 采集器/采样线程错误摘要
- 运行日志：6 个白名单日志 1.5s 增量跟尾、暂停/继续、筛选、切文件、文件缺失显示“等待文件”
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
- `MONITOR_TOKEN` 长度 >=16 字节、拒绝首尾空白与占位值；比较按 UTF-8 字节执行，非 ASCII 请求头返回 401 JSON
- 所有 `/api/*`（除 `/api/healthz`）需 `Authorization: Bearer <MONITOR_TOKEN>` 或 `X-Monitor-Token`
- `/api/history` 仅接受已知指标白名单（固定标量 + 当前磁盘/服务/进程/配置派生名称），未知指标返回 400
- PostgreSQL 采集使用短连接 + `statement_timeout=2000` + `default_transaction_read_only=on` 与 `set_session(readonly=True)` 双重只读防线
- 日志查看白名单 6 个文件；旧 `/ai/logs/*` 保留给 MCP `run_log_tail`（主管理端「运行日志」入口已迁移）
- 监控自带独立 SQLite：`monitor/data/monitor.db`（可通过 `MONITOR_DB_PATH` 修改）；保留期 `MONITOR_RETENTION_DAYS` 默认 7 天

## 测试

- 单测：`python -m pytest monitor/tests -q`
- 真实链路 E2E：`npm run test:e2e:monitor`（`playwright.monitor.config.ts`，临时端口/SQLite/日志与 token env 注入，不依赖主后端）
- 主 `playwright.config.ts` 已 `testIgnore` `e2e/monitor/**`；`npm run test:e2e` 不会尝试拉起监控
- 关键页面 `data-test`：`history-metric`、`history-range`、`history-stats`、`history-chart`、`alert-events`、`recent-error-item`、`table-bloat`、`collector-errors`、`overview-meta`、`service-<key>`、`proc-row-<role>`；部署/配置页 `tab-deploy`、`tab-config`、`deploy-git-pull`、`deploy-dist-file`、`deploy-dist-upload`、`deploy-start`、`deploy-log`、`config-file-<id>`、`config-input`、`config-secret-input`、`config-save`、`config-restart-notice`
- 单测覆盖 env_editor（解析/脱敏/校验/原子写/冲突/符号链接）、deploy（zip-slip/符号链接/限制/布局/回滚、真实 git 快进/脏工作区/non-ff/超时脱敏、一键启动与运行中防重）、HTTP ops API（鉴权/禁用/锁/脱敏/上传/启动）；E2E `system-monitor-ops.spec.ts` 覆盖真实配置保存、git pull、zip 上传替换与一键启动

## 故障排查

- 启动失败先看 stderr：缺少 `MONITOR_TOKEN`、端口占用、`monitor/requirements.txt` 依赖未安装
- 监控页显示组件不可用：检查 `server/.env` 端口/DB 配置或设置 `MONITOR_*` 覆盖；后端 502 时监控进程本身应仍可打开
- 修改配置后重启监控进程（端口/token/采样周期/`monitor/.env` 告警阈值在启动时读取；`server/.env` 通过「环境配置」保存会热刷新栈配置，直接手改 `server/.env` 文件仍需重启监控才能刷新探测目标）
- 部署/配置页签提示 403：确认 `DEPLOY_ENABLED=1` 且请求携带正确 token；配置保存 409 `ENV_CHANGED` 表示文件被外部修改，请重新加载后再保存；409 `DEPLOY_BUSY` 表示已有部署或配置保存操作进行中
- 一键启动失败先看 `monitor/data/deploy-start.log`；Windows 上要求 PATH 中存在 Git Bash（`bash`），且监控端口不能与 start.sh 清理端口冲突
