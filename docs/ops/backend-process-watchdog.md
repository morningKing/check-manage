# Flask 主后端进程看门狗（proxy.py 自动重启）

## 1. 背景

2026-12-21 生产「后端接口全部 502」定位：Flask 主后端进程（`python -c "import app; ... serve(...)"`，监听 `BACKEND_URL` 默认 `127.0.0.1:3001`）在运行中退出/崩溃。

- `proxy.py` 只在启动时 `start_backend()` + `wait_for_backend()` 一次（启动即死会 fail-fast 退出）；
- 运行中 `serve_forever()` 主线程不监控 `backend_proc.poll()`，代理继续存活；
- 所有 `/api/*` 转发到已断开的 `127.0.0.1:3001`，`urllib.error.URLError` → 全部返回 `502 {"error":"Backend unavailable: ..."}`；
- 已有守护进程不覆盖它：`oc_watchdog` 只探测/重启 OpenCode `serve`（4096），`se-reconcile` 只管理 suggest-editor 进程；主后端没有看门狗。

## 2. 修复内容

在 `server/proxy.py` 中新增 `backend-watchdog` 守护线程：

- 启动：主后端就绪后启动；默认开启，每 `BACKEND_WATCHDOG_INTERVAL_SEC`（默认 3s）检查 `Popen.poll()`。
- 检测到主后端退出（`poll() is not None`）：
  1. 打印退出码、运行时长、连续重启次数；
  2. 打印 `proxy-backend.log` 最后 30 行（崩溃现场）；
  3. 按 `_backend_restart_delay` 退避后调用 `start_backend(append_log=True)` 重新拉起，并 `wait_for_backend()` 探活；
  4. 新进程追加进 `procs`，退出 proxy 时统一树杀；`proxy-backend.log` 用 append 模式保留崩溃栈（写入 `===== backend respawn (...) =====` 分隔行）。
- 退避：第 1 次立即拉起；连续快速崩溃按 `1/2/5/10/30/60s` 退避（封顶 `BACKEND_WATCHDOG_MAX_BACKOFF_SEC`）；进程存活超过 `BACKEND_WATCHDOG_STABLE_SEC`（默认 60s）重置计数。
- 停止：proxy `shutdown()` 先置 `backend_watchdog_stop` 并短暂 join，避免关停期间又拉起新后端；若拉起与关停竞态，刚 spawn 的进程会被树杀。
- fail-open：看门狗循环内异常只打印日志、不退出守护线程。

## 3. 配置（`server/.env`）

| 配置 | 默认 | 说明 |
|---|---:|---|
| `BACKEND_WATCHDOG_INTERVAL_SEC` | `3` | 探测周期（秒）；`0` = 关闭自动重启 |
| `BACKEND_WATCHDOG_MAX_BACKOFF_SEC` | `60` | 连续快速崩溃时最大重启退避（秒） |
| `BACKEND_WATCHDOG_STABLE_SEC` | `60` | 存活超过该时长视为稳定，重置连续崩溃计数 |

改配置后需重启 `proxy.py`（`start.sh`）。

## 4. 边界与注意事项

- **只处理进程退出**（崩溃、被外部 kill、OOM 等）；进程仍活着但内部死锁/线程池打满的「假死」不走本看门狗，仍由 `scripts/prod-slow-diag` 排查。
- 若后端因**配置/DB/代码错误**每次启动即崩溃，看门狗会按退避循环重试并保留日志；需要从 `proxy-backend.log` 修根因，不能靠重启本身解决。
- 自动重启不清空数据库事务/工作区，也不终止原进程遗留的 multiprocessing 孤儿；proxy 启动前的 `prestart_cleanup` 仍负责清理旧残留。
- `OPENAPI_SPLIT=1` 的独立 OpenAPI 进程不在本看门狗内；它连不上时既有逻辑回退主后端（不影响主后端看门狗）。
- 若要与进程管理器的“停止服务”语义一致，应停止 proxy（它会先停看门狗），不要只杀 backend；确需关闭看门狗用 `BACKEND_WATCHDOG_INTERVAL_SEC=0`。

## 5. 验证

- 新增 `server/tests/test_proxy_backend_watchdog.py`：退避序列、退出后自动重启、拉起异常后继续重试、`interval=0` 禁用、存活进程不重启、append 保留日志、main 接线/关停停止。
- 代理相关测试（`test_proxy*.py` + `test_perf_config_defaults.py` + `test_conn_budget.py` + `test_ai_logs_routes.py`）：**128 passed**。
- 日志路径安全：`_open_backend_log` 用 `Path.resolve()` 校验目标必须位于 server 目录内，拒绝 `..` 与根外路径（防日志路径穿越）。
- 真实链路验证（隔离端口 3191，真实 `start_backend()` 拉起 Flask/waitress，杀掉初始 backend pid=11880）：看门狗检测到 `exit=1` → 打印 `proxy-backend.log` 崩溃前尾部 → 自动拉起新 backend pid=22784 → `wait_for_backend` 健康探活成功；日志保留原启动段并追加 `===== backend respawn (...) =====`。

日志中可检索：

```text
[Backend] 检测到后端进程退出 (pid=..., exit=..., uptime=...s, 第 N 次自动重启)
[Backend] 自动重启成功 (pid=...)
proxy-backend.log: ===== backend respawn (YYYY-MM-DD HH:MM:SS) =====
```
