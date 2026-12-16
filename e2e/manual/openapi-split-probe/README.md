# 对外 AI 接口独立进程：真链路探针

验证 `OPENAPI_SPLIT` 的五个环节（启动自证 / 路由 / 拒连回退 / 树杀 / 残留清理），
全部走真实进程与真实端口，仅主后端用回显桩代替（探针不启动真的主后端——那会连带
拉起 OC watchdog 与全部调度器）。

    python e2e/manual/openapi-split-probe/probe.py

- 端口全部临时分配，不碰真实的 3001/3004/8080。
- 独立进程连 `casemanage_test`（只读：启动时的连接预算自检）。
- E 段会跑真实 `prestart_cleanup()`：其第③步会顺手清掉本机既有的孤儿
  multiprocessing 子进程（任何一次真 proxy 重启同样会清）。

设计与实施：`docs/superpowers/specs/2026-12-16-openapi-process-split-design.md`、
`docs/superpowers/plans/2026-12-16-openapi-process-split.md`。
