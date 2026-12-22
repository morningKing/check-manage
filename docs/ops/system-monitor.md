# 独立系统监控 Dashboard 运维说明

## 部署

1. 确认已安装 Python 依赖：`pip install -r monitor/requirements.txt`
2. `cp monitor/.env.example monitor/.env`，从密钥服务注入 `MONITOR_TOKEN`（>=16 字节随机值）；内网访问设置 `MONITOR_HOST=0.0.0.0`、按需修改 `MONITOR_PORT`（默认 8090）
3. 启动：`python monitor/server.py`（不要在 proxy.py 内拉起；建议独立计划任务/服务守护）
4. 验证：`curl http://127.0.0.1:8090/api/healthz` 返回 `{"ok": true}`；浏览器打开面板输入 token

## 数据来源与安全

- 读取 `server/.env`（`MONITOR_STACK_ENV_FILE` 可覆盖）发现端口/DB/日志路径；不修改主系统配置
- 所有 `/api/*`（除 `/api/healthz`）需 `Authorization: Bearer <MONITOR_TOKEN>` 或 `X-Monitor-Token`
- 日志查看白名单 6 个文件；旧 `/ai/logs/*` 保留给 MCP `run_log_tail`（主管理端「运行日志」入口已迁移）
- 监控自带独立 SQLite：`monitor/data/monitor.db`（可通过 `MONITOR_DB_PATH` 修改）；保留期 `MONITOR_RETENTION_DAYS` 默认 7 天

## 故障排查

- 启动失败先看 stderr：缺少 `MONITOR_TOKEN`、端口占用、`monitor/requirements.txt` 依赖未安装
- 监控页显示组件不可用：检查 `server/.env` 端口/DB 配置或设置 `MONITOR_*` 覆盖；后端 502 时监控进程本身应仍可打开
- 修改配置后重启监控进程（token/端口/阈值/采样周期均在启动时读取）
