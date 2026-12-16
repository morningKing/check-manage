# 对外 AI 接口独立进程：上线与回滚

设计：`docs/superpowers/specs/2026-12-16-openapi-process-split-design.md`。

## 这是什么

`OPENAPI_SPLIT=1` 时，`server/proxy.py` 在主后端就绪后多拉起一个后端进程
（`server/openapi_app.py`，`:3004`，只绑回环），并把下面四个前缀路由到它：

- `/api/v1/ai-batches`
- `/api/v1/ai-sessions`
- `/api/v1/ai-orchestrations`
- `/api/v1/prompt-templates`

外部系统的调用地址、鉴权、请求与响应都不变。变的是：这些接口不再和内部页面、
SSE 长连接、后台 worker 共用一份线程池（64）和 DB 连接池（72）。
批任务的认领与执行仍在主后端；独立进程的 `get_worker().notify()` 经
`pg_notify('batch_claim_ready')` 唤醒主后端的 dispatcher。

## 上线前检查（生产库）

1. `SHOW max_connections;` —— 低于 100 时独立进程会因连接预算自检退出并回退主后端
   （默认池上限 14 = 100 − 预留 3 − 其他占用方 83）。要更大容量需上调它（需重启 PG）。
2. 跑 `scripts/prod-slow-diag/db_diag.py`，看「连接/事务形态」段的高峰连接数；
   末段「Open API 热点查询索引覆盖」应无 `[!]`（2026-12-16 设计稿 §3 已核对，无需新增索引）。
3. `netstat -ano | findstr :3004` 确认端口空闲。

## 启用

1. 部署代码，重启 proxy 栈。此时 `OPENAPI_SPLIT` 未设，行为与之前完全一致。
2. `server/.env` 加 `OPENAPI_SPLIT=1`，重启 proxy 栈。

可选配置（均有默认值）：`OPENAPI_PORT=3004`、`OPENAPI_THREADS=12`、
`OPENAPI_DB_POOL_MAXCONN=14`。线程数必须小于池上限。

## 验证

| 检查 | 期望 |
|---|---|
| proxy 启动输出 | `OpenAPI backend ready: /api/v1/ai-batches, ...` 与 `API proxy: /api/v1/ai-batches/... (isolated)` |
| `curl -i http://<host>:8080/api/v1/ai-batches` | `401` 且响应头含 `X-Backend-Role: openapi` |
| `curl http://127.0.0.1:3004/healthz` | `role=openapi`、`backgroundThreads` 为空数组 |
| `curl -i http://<host>:8080/api/v1/memories` | 响应头**没有** `X-Backend-Role`（留在主后端） |
| `python server/scripts/stale_check.py` | 无「对外 API 独立进程」相关告警，退出码不是 2 |
| 运行日志查看器 | 出现 `proxy-openapi.log` 页签 |

## 回滚

`server/.env` 里删掉 `OPENAPI_SPLIT` 或设为 `0`，重启 proxy 栈。
没有数据迁移，秒级。

## 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动输出 `[ERROR] 对外 API 独立进程启动失败`，`proxy-openapi.log` 含 `连接预算超限` | PG 连接预算放不下独立进程的池 | 按日志里的算式三选一：上调 `max_connections` / 下调 `OPENAPI_DB_POOL_MAXCONN` 与 `OPENAPI_THREADS` / 关闭拆分 |
| 启动输出 `OPENAPI_PORT=... 端口冲突` | 端口与其他角色撞车 | 换 `OPENAPI_PORT` |
| 运行中出现 `[ERROR] 对外 API 独立进程 ... 拒连` | 独立进程已退出，接口已回退主后端 | 看 `proxy-openapi.log` 尾部定位死因，重启 proxy 恢复隔离 |
| `curl -i` 没有角色头 | 隔离未生效（未启用 / 已回退） | 确认 `server/.env` 与启动输出 |
| `stale_check.py` 报「OPENAPI_SPLIT 未启用但独立进程仍在监听」 | 上一轮启用后的残留 | 按脚本给出的 taskkill 命令清理 |

## 边界（详见设计稿 §9）

- 独立进程内的响应缓存（第 1 档 `utils/openapi_cache.py`，短窗 3s / 终态 30s）是进程内的：
  主后端里发生的变化（worker 推进、界面操作）不触发其失效，陈旧上界 = 缓存 TTL。
- 独立进程没有守护与自动重启；降级回主后端后要重启 proxy 才恢复隔离。
- 过载时仍是「排队 → 超时」（快速失败由第 2 档限流负责）。
