# 用户使用手册 · 目录

Check-Manage 用户使用文档，按功能域分子目录组织。文件名采用英文 slug，便于后续国际化（按 `en/`、`zh/` 等语言目录平移）。

> 新用户请从 [快速入门总览](./getting-started/overview.md) 开始。需要完整功能参考见 [reference.md](./reference.md)。

## 🚀 快速入门 · getting-started

| 文档 | 说明 |
|------|------|
| [overview.md](./getting-started/overview.md) | 登录、首页、数据页基本操作、各功能快速入门 |

## 📊 数据功能 · data

| 文档 | 说明 |
|------|------|
| [import-export.md](./data/import-export.md) | 数据导入（含多文件顺序导入、失败清单导出/重试）与导出 |
| [views.md](./data/views.md) | 表格 / 看板 / 日历 / 甘特 / Excel 视图、评论与变更历史 |
| [relations.md](./data/relations.md) | 关联（M:N）、引用（1:N）、引用选择三种数据关系 |
| [query-console.md](./data/query-console.md) | 数据查询控制台操作说明 |
| [query-syntax.md](./data/query-syntax.md) | MongoDB / SQL 风格查询语法手册 |
| [ai-query.md](./data/ai-query.md) | AI 自然语言查询配置与使用 |
| [dashboards.md](./data/dashboards.md) | 仪表盘配置与各类图表使用 |
| [workflow.md](./data/workflow.md) | 跨页工作流引擎：图形化 DAG 设计器、条件路由、并行分支、推进/驳回、收件箱 |
| [row-actions.md](./data/row-actions.md) | 行操作：数据页行级自定义按钮，绑定 Webhook / AI 扫描任务，异步执行并回写字段 |

## 🔐 管理功能 · admin

| 文档 | 说明 |
|------|------|
| [system-settings.md](./admin/system-settings.md) | 系统品牌与**登录页文案**定制（标题 / 副标题 / 页脚） |
| [ai-page-designer.md](./admin/ai-page-designer.md) | AI 建表：自然语言描述 → 一次性生成页面配置字段 + API 端点 + 菜单路由 |
| [roles-rbac.md](./admin/roles-rbac.md) | 自定义角色与 RBAC 权限（管理功能开关 / 数据页 CRUD / 菜单可见性） |
| [backups.md](./admin/backups.md) | 系统备份：手动 / 定时全量备份、还原、差异对比 |
| [notifications.md](./admin/notifications.md) | 通知中心：依赖告警、工作流待办等系统通知 |
| [column-views.md](./admin/column-views.md) | 列视图：每页保存列的显隐、顺序、宽度与筛选 |
| [scripts.md](./admin/scripts.md) | 导出 / 校验脚本上传、编辑与断点调试 |
| [bulk-import.md](./admin/bulk-import.md) | 大文件导入：文件上传到服务端后由后台任务解析/写库，可关闭浏览器、支持续跑与失败重试 |

## 🔌 集成与扩展 · integration

| 文档 | 说明 |
|------|------|
| [open-api.md](./integration/open-api.md) | 外部系统经 API Key 按集合读写数据 |
| [ai-architecture.md](./integration/ai-architecture.md) | 外部系统 AI 对接总览：三进程架构、workspace 身份链路、交互流程与端点暴露矩阵 |
| [ai-batch-api.md](./integration/ai-batch-api.md) | 外部系统经 API Key 提交文件批量跑 AI 处理并轮询结果 |
| [ai-session-api.md](./integration/ai-session-api.md) | 外部系统经 API Key 创建单个 AI 会话（无需文件）并轮询结果 |
| [webhooks.md](./integration/webhooks.md) | Webhook 规则：事件触发 + HMAC 签名 + 重试 |
| [etl.md](./integration/etl.md) | ETL 任务：抽取 / 转换 / 字段映射 / 过滤 / 写入 |
| [trigger-rules.md](./integration/trigger-rules.md) | 触发规则：写入事件驱动的数据联动 |
| [cross-project-deps.md](./integration/cross-project-deps.md) | 跨项目依赖：track-main / read-write / read-only |
| [data-migration.md](./integration/data-migration.md) | 数据库幂等迁移指南 |

## 🤖 AI 能力 · ai

| 文档 | 说明 |
|------|------|
| [assistant.md](./ai/assistant.md) | AI 助手对话：@子智能体、模型选择、工具调用 |
| [batch-tasks.md](./ai/batch-tasks.md) | AI 批任务：N 文件 + 1 Prompt 并发处理；管理员跨用户查看产出文件、下载、导入到 data_files |
| [batch-takeover.md](./ai/batch-takeover.md) | 批任务对外人工接管：Open API 签发短时令牌链接、免登录精简对话页（查看/续跑/中断）、吊销与限速 |
| [scan-tasks.md](./ai/scan-tasks.md) | 定时 AI 数据流水线：扫描数据页 → AI 处理 → 结构化回写 |
| [session-groups.md](./ai/session-groups.md) | AI 会话分组与归档：自定义分组、存量自动归档、轨迹分析系统分组 |
| [execution-audit.md](./ai/execution-audit.md) | AI 执行审计：执行尝试/契约判定/工具失败分析与管理员分析闭环（管理员） |
| [export-via-chat.md](./ai/export-via-chat.md) | AI 助手调用导出脚本：对话中执行已绑定脚本并下载结果 |
| [long-term-memory.md](./ai/long-term-memory.md) | AI 长期记忆：普通会话自动提炼 + 手动追加记忆（批任务不自动写入），跨会话检索注入 |
| [smart-customer-service.md](./ai/smart-customer-service.md) | 智能客服：公开匿名访客对话入口，OpenCode Agent 驱动，RBAC 只读钳制 |
| [suggest-editor.md](./ai/suggest-editor.md) | 智能写作：Notion 式编辑器，停笔自动分析、Word 式批注栏、模板与词表联想，文档/建议自动持久化恢复 |
| [trace-analysis.md](./ai/trace-analysis.md) | AI 执行轨迹分析：管理员对任意 AI 会话发起六步诊断（评分 / 根因 / 优化建议） |
| [orchestration.md](./ai/orchestration.md) | AI 编排管理：拖拽式 DAG 定义编辑器、运行可视化（状态着色 DAG）、审批收件箱、step 超时兜底 |
| [subagent-collaboration-prompts.md](./ai/subagent-collaboration-prompts.md) | 子代理协同提示词：依赖图、并行预热、task_id 续跑、轮次协议与失败规则 |
| [action-gate.md](./ai/action-gate.md) | AI 动作门禁与执行前审批：核对清单三入口、pre 阻断 vs 终态核对、判官（verifier）编写要点、自动修正、审批收件箱 |
| [skills.md](./ai/skills.md) | AI 技能与 SkillOpt：技能广场（zip 上传/启停/发布到运行时）、任务拟合与调用聚合治理 |
| [runtime.md](./ai/runtime.md) | OpenCode 运行时管理：全局目录技能/Agent 编辑、生效状态、应用与重启（强制重启分权） |
| [mcp-servers.md](./ai/mcp-servers.md) | MCP 服务管理：内置 MCP 开关与健康探测、外部 MCP 注册（生效边界与已知问题） |
| [budgets.md](./ai/budgets.md) | 执行预算与用量：维度与超限策略（warn/drain/abort）、两判定点、事件流识别 budget.exceeded（配置入口未开放） |

## 📚 参考

| 文档 | 说明 |
|------|------|
| [reference.md](./reference.md) | 全量功能参考文档（综合性，含历史细节） |

---

> 📸 截图存放于 [`_images/`](./_images/)。
> 📌 维护约定：**每次用户可见功能变更都需同步更新对应文档**（见根目录 `CLAUDE.md` 的 Documentation Sync 规范）。
