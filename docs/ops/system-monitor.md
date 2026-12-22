# 独立系统监控 Dashboard 运维说明

## 部署

1. 确认已安装 Python 依赖：`pip install -r monitor/requirements.txt`
2. `cp monitor/.env.example monitor/.env`，从密钥服务注入 `MONITOR_TOKEN`（>=16 字节随机值）；内网访问设置 `MONITOR_HOST=0.0.0.0`、按需修改 `MONITOR_PORT`（默认 8090）
3. 启动：`python monitor/server.py`（不要在 proxy.py 内拉起；建议独立计划任务/服务守护）
4. 验证：`curl http://127.0.0.1:8090/api/healthz` 返回 `{"ok": true}`；浏览器打开面板输入 token

## 页面与功能

- 总览：KPI、资源趋势（指标选择器 + 15m/1h/6h/24h/7d 范围，原生 SVG 折线，显示当前/最小/最大/最新点）、服务健康矩阵（状态/端口/延迟/详情，缺失进程红色高亮）
- 数据库与批任务：连接使用率（connections/max_connections）、active/idle/idle_in_transaction、批任务 needs_review/paused/attempts_running/failed_1h、租约心跳、outbox、表膨胀 Top5
- 告警与异常日志：活动告警（首次/最近时间）、最近告警事件（`/api/alerts`）；最近异常日志可点击跳到「运行日志」对应来源并预填筛选关键字
- 顶部显示采样周期与 `meta.lastErrors` 采集器/采样线程错误摘要
- 运行日志：6 个白名单日志 1.5s 增量跟尾、暂停/继续、筛选、切文件、文件缺失显示“等待文件”

## 数据来源与安全

- 读取 `server/.env`（`MONITOR_STACK_ENV_FILE` 可覆盖，相对路径按 `monitor/` 目录解析以支持 `../server/.env`）发现端口/DB/日志路径；不修改主系统配置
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
- 关键页面 `data-test`：`history-metric`、`history-range`、`history-stats`、`history-chart`、`alert-events`、`recent-error-item`、`table-bloat`、`collector-errors`、`overview-meta`、`service-<key>`、`proc-row-<role>`

## 故障排查

- 启动失败先看 stderr：缺少 `MONITOR_TOKEN`、端口占用、`monitor/requirements.txt` 依赖未安装
- 监控页显示组件不可用：检查 `server/.env` 端口/DB 配置或设置 `MONITOR_*` 覆盖；后端 502 时监控进程本身应仍可打开
- 修改配置后重启监控进程（token/端口/阈值/采样周期均在启动时读取）
