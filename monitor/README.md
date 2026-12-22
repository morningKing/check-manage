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

- 主机资源 / 关键进程 / 端口与 HTTP 健康 / PostgreSQL 与批任务 / OpenCode 状态
- 运行日志查看（原主管理端运行日志页迁移）：chat/serve/proxy-backend/proxy-mcp/proxy-se/proxy-openapi 白名单，1.5s 增量跟尾
- SQLite 历史（默认保留 7 天）、页面阈值告警
- API：`/api/overview`、`/api/history`、`/api/alerts`、`/api/logs/files`、`/api/logs/tail`、`/api/healthz`

## 配置

见 `monitor/.env.example` 与 `docs/ops/system-monitor.md`。旧主后端 `/ai/logs/*` 保留供 MCP `run_log_tail` 兼容。
