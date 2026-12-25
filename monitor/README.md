# 独立系统监控程序（monitor）

## 启动

```bash
pip install -r monitor/requirements.txt
cp monitor/.env.example monitor/.env
# 编辑 monitor/.env：设置 MONITOR_TOKEN（>=16 字节随机串）；内网访问设 MONITOR_HOST=0.0.0.0
python monitor/server.py
# 或
python -m monitor.server
```

默认监听 `http://127.0.0.1:8090`，独立于 `proxy.py`；主后端全部 502 时仍可访问。

## 功能

- 主机资源 / 关键进程 / 端口与 HTTP 健康 / PostgreSQL 与批任务 / OpenCode 状态；OpenAPI 独立进程（`OPENAPI_SPLIT=1`）纳入进程/服务/线程监控与告警，`runtime.threads_total` 并入其线程数
- 运行日志查看（原主管理端运行日志页迁移）：chat/serve/proxy/proxy-backend/proxy-mcp/proxy-se/proxy-openapi 白名单，1.5s 增量跟尾
- 项目部署：固定部署根执行 `git pull --ff-only`（有未提交已跟踪改动时拒绝）、上传 dist zip 自动安全解压并原子替换 `dist/`（旧目录备份/失败回滚）、一键后台启动 `bash start.sh --skip-build` 并展示启动日志与状态
- 环境配置修改器：Web 查看/修改 `server/.env` 与 `monitor/.env`，保留注释/顺序，敏感键（PASSWORD/SECRET/TOKEN/KEY/CREDENTIAL/AUTH）脱敏不回显、留空保持不变，显式删除，乐观锁防覆盖，原子写入；保存 `server/.env` 后自动热刷新监控栈配置（`OPENAPI_SPLIT`/端口/探针/日志/DB），主项目仍需重启
- 总览趋势图：指标选择器（CPU/内存/磁盘剩余/网络/探针延迟/批任务/线程/SSE/Hub/进程）与 15m/1h/6h/24h/7d 范围，显示当前/最小/最大/最新点
- 告警区：活动告警（首次/最近时间）与 `/api/alerts` 最近告警事件；服务矩阵显示端口与详情；缺失进程红色高亮
- 崩溃根因诊断（`崩溃诊断` 面板）：监控进程角色 running→missing，并增量消费 `server/crash-events.jsonl`（proxy 看门狗/启动失败/未捕获异常写入的结构化事件），自动汇总退出码、运行时长、异常堆栈/日志尾（新增 `proxy.log` 持久化 proxy 自身 stdout/stderr + faulthandler）、Windows Application 事件日志 1000/1001/1002（按 PID/时间窗匹配，异常码/故障模块）与崩溃前指标，按规则归类为 Python 异常/依赖错误/内存不足/端口占用/数据库异常/原生崩溃/外部终止等；事件存 SQLite `crash_incidents`，`/api/overview` 的 `crashes` 与 `GET /api/crashes` 返回最近记录；证据中的 token/DB 密码脱敏
- 进程自动自愈（`AUTOHEAL_*`）：连续 `AUTOHEAL_MISSING_THRESHOLD` 次采样发现角色缺失后按角色拉起，状态显示在总览进程表「自动自愈」列（`proc-heal-<role>`）与标题摘要（`autoheal-summary`）。`proxy` 缺失走整栈 `start.sh --skip-build`；`backend/openapi/mcp/opencode` 调 `server/scripts/recover_component.py`（等待健康）；`backend` 在 proxy 看门狗开启时交给看门狗，`openapi` 仅 `OPENAPI_SPLIT=1` 时参与；`suggest-editor` 由 proxy reconcile 维护、`postgres` 外部服务不接管。失败指数退避、稳定运行后重置；`AUTOHEAL_ENABLED=0` 或 `DEPLOY_ENABLED=0` 关闭
- 数据库与批任务面板：连接使用率、activity 计数、批任务/租约/outbox、表膨胀 Top5；最近异常日志可点击跳转日志页并预填筛选
- 采样周期/采集错误摘要展示在总览顶部（`meta.lastErrors`）
- SQLite 历史（默认保留 7 天）、页面阈值告警
- API：`/api/overview`、`/api/history`（指标白名单校验，未知 metric 返回 400）、`/api/alerts`、`/api/crashes`（limit 1..100）、`/api/logs/files`、`/api/logs/tail`、`/api/healthz`
- 部署/配置 API（需 token；`DEPLOY_ENABLED=0` 时统一 403）：`GET /api/deploy/status`、`POST /api/deploy/git-pull`、`POST /api/deploy/dist`（原始 zip 请求体）、`POST /api/deploy/start`、`GET /api/deploy/start-log`、`GET /api/config/env`、`POST /api/config/env`

## 测试

- 单测：`python -m pytest monitor/tests -q`
- 真实链路 E2E（独立拉起 `monitor/server.py`，不依赖 `dev:all`）：`npm run test:e2e:monitor`（即 `npx playwright test -c playwright.monitor.config.ts`）
- 主 E2E 配置已通过 `testIgnore` 排除 `e2e/monitor/**`，`npm run test:e2e` 不会尝试启动监控
- 页面关键 `data-test`：`history-metric`、`history-range`、`history-stats`、`history-chart`、`alert-events`、`recent-error-item`、`table-bloat`、`collector-errors`、`overview-meta`、`service-<key>`、`proc-row-<role>`、`proc-heal-<role>`、`autoheal-summary`、`crash-panel`、`crash-summary`、`crash-item`、`crash-item-summary`、`crash-open-log`；部署/配置页：`tab-deploy`、`tab-config`、`deploy-git-pull`、`deploy-dist-file`、`deploy-dist-upload`、`deploy-start`、`deploy-log`、`config-file-<id>`、`config-input`、`config-secret-input`、`config-save`、`config-restart-notice`

## 配置

见 `monitor/.env.example` 与 `docs/ops/system-monitor.md`。`MONITOR_TOKEN` 须 >=16 字节且无首尾空白；`MONITOR_STACK_ENV_FILE` 相对路径按 `monitor/` 目录解析（兼容 `../server/.env`）。部署与配置修改器使用 `MONITOR_DEPLOY_ROOT`（默认 monitor 上一级）与 `DEPLOY_*` 限制项；`MONITOR_ENV_FILE` 可覆盖配置修改器管理的 monitor env 路径（默认 `monitor/.env`）。旧主后端 `/ai/logs/*` 保留供 MCP `run_log_tail` 兼容。
