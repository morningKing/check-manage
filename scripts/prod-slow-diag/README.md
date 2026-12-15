# 长跑变卡现场诊断包

后端持续运行 3-4 天后接口变慢的排查工具。**核心纪律：卡的时候抓现场，事后重启就什么都没了。**

## 用法（在部署机上）

```powershell
# ① 系统/进程/网络/磁盘/API 五路证据（无需任何凭据）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\prod-slow-diag\prod_slow_diag.ps1

# 带 workspace 根目录参数可多看一路（TTL 累积）：
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\prod-slow-diag\prod_slow_diag.ps1 `
    -WorkspaceRoot "C:\Users\<user>\.check-manage\ai-workspaces"

# ② DB 侧证据
cd server
python ..\scripts\prod-slow-diag\db_diag.py
```

**跑两遍对比**：服务「特别卡」时跑一遍，重启后正常时再跑一遍，diff 两份输出——哪一路指标劣化，根因就在哪一路。

## 判读表

| 证据路 | 病态判据（脚本会自动打 `[!]`） | 指向的根因 |
|---|---|---|
| 内存分页 | 可用物理内存 <15% / 页面文件高占用 | 进程内存泄漏、opencode 孤儿实例累积 → 系统分页，全接口慢 |
| 进程快照 | opencode.exe >1 个；python 进程明显多于 proxy+backend+MCP+worker 正常数 | 孤儿实例/历史重启残留，每个 opencode 800MB+ |
| 线程数 | backend python 线程数远超 64+后台线程 | SSE 死连接钉线程（waitress 64 池被占满 → 全接口排队） |
| CLOSE_WAIT | >20 | 连接/SSE 半关闭泄漏 |
| ESTABLISHED | >120 | 死连接或页签堆积 |
| 磁盘 | 剩余 <10% | workspace TTL=0 累积/日志/DB —— NTFS 近满盘写放大 |
| API 401 探针 | 平均 >500ms（401 不走库！） | 慢在线程/内存/调度层，不是慢查询 |
| DB 连接 | idle in transaction >5 / 等锁 >0 | 事务泄漏、锁链 |
| DB 表 | 死行 >> 活行（尤其 dynamic_data / ai_chat_messages） | 更新膨胀，vacuum 跟不上 |
| 索引覆盖（db_diag.py 末段） | 任一条热点查询带 `[!]`（大表且无索引路径） | 外部查询热路径缺索引；小表顺扫是正常的，不用处理 |

## 已知背景（排查会话已确认的代码事实）

- 后端 waitress 线程池 64（`BACKEND_THREADS`），SSE 每条占 1 线程；DB 池 72（`DB_POOL_MAXCONN`）。
- 会话 SSE：上游空闲 60s 自动收流（`AI_SSE_UPSTREAM_READ_TIMEOUT`）；批事件流 SSE：单连接寿命上限 30 分钟。
- proxy 层是 ThreadingHTTPServer（无界线程），死连接在此表现为线程堆积。
- `dynamic_data` 在 dev 库已实证 787MB/619 行的更新膨胀形态。
