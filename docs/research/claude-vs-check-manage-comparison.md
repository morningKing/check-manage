# Claude 客户端 vs check-manage 功能对比报告

> 对比日期：2026-12-05
>
> 对比对象：
> - **Claude 客户端**：Claude 应用（Web / Desktop / Mobile / Cowork / Office / Chrome）+ Claude Code（CLI / IDE / Desktop / Web / Mobile）及其扩展与治理能力。
> - **本系统（check-manage / BKB 数据智能平台）**：当前 main 分支的 Web 平台，含 AI 会话、批任务、定时扫描、DAG 编排、动作门禁、执行审计、MCP 工具面、Open API、动态数据页、工作流、ETL 等。
>
> 评级口径：**● 原生支持 ｜ ◐ 部分支持 / 需变通 ｜ ○ 不具备**。
>
> 说明：本系统的 Agent 内核来自 OpenCode（Claude Code 类 harness），因此“Agent 内核能力”的对比在相当程度上是 OpenCode 与 Claude Code 的对比；本报告把“内核能力”与“平台/客户端能力”分开看，避免把继承来的能力算成平台自建。

---

## 0. 结论先行

1. **不是同类产品，重叠在“Agent 会话”，分野在“平台层”**。Claude 是“多端通用 AI 工作台 + 工程代理”，本系统是“私有化、多租户、面向数据业务的 AI 执行与治理平台”。
2. **Claude 强在触达与通用生产力**：Web/Desktop/Mobile/IDE/CLI/Office/Chrome/Slack 全端，Projects 知识空间、Artifacts 交互产物、Cowork 知识工作、云端长任务、Remote Control、插件/技能市场、PR/CI 深度集成。
3. **本系统强在治理与业务闭环**：RBAC 与数据页权限、N 文件批任务、定时扫描回写、DAG 编排、动作门禁（pre/checkpoint/post + 判官）、执行审计、SkillOpt、租约/fencing/对账/看门狗、外部接管、Open API + 67 个 MCP 工具。
4. **两者最本质的差异是“执行的可验证性”**：Claude 用权限、Hooks、沙箱保证“别做错”；本系统在此之上还有“做完是否达标”的后置核对、动作账本、失败定向修复与审计链。
5. **补齐优先级**：短期做“分享/移动端/通用定时/预算 UI/轻量 Artifacts”，中期做“项目空间/插件市场/diff 评论/PR 集成”，长期再考虑“多端原生 + 生态”。不建议照搬 Office/Cowork 全家桶与云端托管执行。

---

## 1. 对比框架

| 维度 | Claude 客户端 | 本系统 |
|---|---|---|
| 产品定位 | 通用 AI 助手 + 工程代理 + 知识工作 | 企业 AI 执行与数据业务平台 |
| 用户模型 | 个人 / 团队（单租户组织） | 多用户、多角色、多租户式平台 |
| 部署 | SaaS 为主，企业可走 Bedrock/Vertex/Foundry | 私有化部署（Flask + PostgreSQL + OpenCode + MCP） |
| 模型策略 | Anthropic 模型为主 | 模型中立（任意 provider/endpoint/API Key） |
| Agent 内核 | Claude Code（自研） | OpenCode（外部运行时，平台封装） |
| 客户端形态 | Web/Desktop/Mobile/CLI/IDE/Office/Chrome/Slack | Web SPA + Open API + MCP Server + Python SDK |
| 商业形态 | 订阅制（Free/Pro/Max/Ultra/Team/Enterprise） | 内部平台/项目制，无订阅计费 |
| 核心资产 | 模型能力 + 多端体验 + 生态 | 数据闭环 + 执行治理 + 可靠性 |

**一句话**：Claude 卖“更强的个人生产力与工程代理”，本系统卖“让 AI 在企业数据与流程里可控、可审计、可批量地干活”。

---

## 2. 客户端形态与入口

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| Web 应用 | ● claude.ai | ● Vue 3 SPA | 双方主入口 |
| 桌面客户端 | ● macOS/Windows/Linux beta，含 Chat/Code/Cowork | ○ | 本系统纯 Web；可用浏览器/PWA 变通，但无原生壳 |
| 移动客户端 | ● iOS/Android，含 Code 页签 | ◐ 响应式 Web（首页有移动单列） | 无原生 App、无推送 |
| 终端 CLI | ● Claude Code | ◐ 运维/脚本 CLI（start.sh、init_db.py 等），非 Agent CLI | 本系统无“在终端里跑 agent”的入口 |
| IDE 扩展 | ● VS Code/Cursor、JetBrains | ○ | 无编辑器内联 diff/计划评审 |
| 浏览器扩展 | ● Claude in Chrome | ○ | 无划词/页面上下文入口 |
| Office 集成 | ● Excel/Word/Google Workspace/M365 | ◐ 写作插件与数据页支持 docx/xlsx/pptx/pdf 导入导出 | 不是 Office Add-in，不能在被编辑文档内直接调用 |
| IM/协作入口 | ● Slack Claude Tag、Channels（Telegram/Discord/iMessage） | ○ 仅出站 Webhook | 无入站 IM 会话 |
| 公开分享/免登录页 | ● 聊天/Artifacts 分享、项目共享 | ● 批任务外部接管页、公开客服页 | 语义不同：Claude 分享内容，本系统分享“会话/接管权” |
| API / SDK | ● Claude API、Agent SDK | ● Open API（9 个家族）+ Python SDK | Claude 的 Agent SDK 可嵌入 agent；本系统 SDK 是 API 客户端 |
| MCP Server | ● 可连接外部 MCP；Desktop 扩展 | ● 自带 MCP Server，约 67 个工具 | 本系统 MCP 工具面更偏业务数据操作 |
| 多用户/RBAC | ◐ 组织/角色/项目共享 | ● 39 个管理权限键 + 数据页 CRUD + 菜单可见性 | 本系统是真正的多租户权限模型 |

**小结**：Claude 的“端”覆盖远胜；本系统的“端”只有 Web，但 Web 内的业务深度与权限粒度远胜。

---

## 3. 会话与交互

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 流式输出 | ● | ● SSE + part upsert 状态机 | 本系统有断线重连收敛 |
| 扩展思考展示 | ● | ◐ 取决于 OpenCode/provider | 本系统展示 token 速度与上下文水位 |
| 工具调用可视化 | ● | ● ToolCallBubble，按工具分发渲染器，敏感字段脱敏 | 本系统更偏“人类可读摘要 + 原始输入输出” |
| 子代理轨迹 | ● | ● SubtaskBubble，多层嵌套、单独压缩/中止 | 本系统可下钻完整子会话 |
| 撤销/重做 | ● Checkpoints/Rewind（100 个快照，代码/对话/摘要） | ● 撤销到消息前 + 工作区回滚 + stash 重做 | 两者语义相近；本系统有平台侧消息 stash |
| 消息级分叉 | ◐ `/branch`、`--fork-session` | ● 任意消息分叉 + 工作区复制 + 血缘 | 本系统分叉粒度更细 |
| 运行中插话/排队 | ◐ | ● 回合中消息入队，可撤回/编辑 | 本系统明确做了排队状态 |
| @ 文件 / @ Agent | ● | ● 服务端文件搜索 + 内联内容 + @agent | 本系统文件搜索含工作区 uploads/outputs |
| 附件与图片 | ● 多格式 | ● 任意文件 + 图片内联 + 拖拽 | 覆盖相近 |
| 图表/公式/图 | ● Artifacts 内交互图表 | ● Mermaid/ECharts/KaTeX/PlantUML/SVG | 本系统 PlantUML 是可配置服务端渲染 |
| 交互式 Artifacts | ● HTML/React/单页应用/仪表盘，可发布分享 | ◐ 代码块抬升为制品卡，可预览/运行 Python | 本系统无浏览器沙箱与发布托管 |
| 上下文占用 | ● `/context` | ● ContextStatusBar（<70/70–90/≥90） | 本系统把水位线做成常驻 UI |
| 会话搜索 | ◐ 历史搜索 | ● 标题/输入文件/预览/全量消息，范围限定 | 本系统搜索面更广 |
| 会话分组/置顶 | ◐ 侧栏 + Projects | ● 置顶/自定义分组/折叠态/历史归档 | 本系统分组更细 |
| 会话导出 | ◐ 分享/复制 | ● Markdown 导出 | 本系统导出是平台能力 |
| 语音 | ● | ○ | 差距明显 |
| 联网搜索 | ● 原生 | ◐ 依赖 Agent 工具/MCP | 本系统无原生搜索产品能力 |
| Plan 模式 | ● 强制只读探索 + 计划评审 | ◐ Todo/计划展示，非强制模式 | 本系统 Todo 只作声明，不作执行证据 |
| 侧聊（Side chat） | ● Desktop/Code `/btw` | ○ | 本系统无“不污染主对话”的侧聊 |
| Diff 行内评论 | ● Desktop 可视化 diff + 行评论 | ◐ 有 unified diff，无行内评论 | 本系统 diff 更偏查看 |
| 浏览器预览/自动验证 | ● Browser pane、dev server、autoVerify | ○ | 本系统无内置浏览器 |
| Computer use | ● beta | ○ | 场景差异大，非优先 |

**小结**：会话“读写与调试体验”Claude 更完整（语音、侧聊、浏览器、行评论）；本系统在“会话治理”（撤销/分叉/排队/搜索/分组/导出/水位线）上更细。

---

## 4. Agent 与扩展能力

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 代码库读写/命令/Git | ● 原生强项 | ● 继承 OpenCode | 同一类 harness，能力接近 |
| 子代理 | ● 独立上下文、工具/模型/权限/技能/MCP/hooks/记忆、worktree、嵌套 3 层、并发 ≥20 | ● 独立会话、复用 pins、嵌套上限 5、单独压缩/中止 | 本系统“复用”是特色；Claude 并发/隔离更强 |
| Agent Teams | ● 实验性，lead + teammates + 共享任务列表 | ○ | 本系统有 DAG 编排，但不是自由团队 |
| 动态工作流 | ● 多子代理编排 | ◐ DAG 编排（节点/边/条件/join/补偿） | 本系统是“预定义 DAG”，Claude 是“运行时自组织” |
| Hooks | ● 约 30 个生命周期事件、5 类处理器、多作用域 | ◐ OpenCode 插件钩子：PreToolUse 门禁、checkpoint、工具超时、轨迹采集 | 本系统钩子面窄，但门禁语义更深 |
| Skills | ● Agent Skills 开放标准、渐进披露、fork 子代理 | ● 三层技能（仓库/平台/会话）+ SkillOpt 拟合 | 本系统有“技能调用拟合”这一独有能力 |
| Plugins/Marketplace | ● 打包 skills/agents/hooks/MCP，官方+社区市场 | ◐ 第一方插件注册表（smart-writing）+ 技能 zip | 本系统无市场、无第三方生态 |
| MCP | ● 连接器 + Desktop 扩展 + 工具审批 | ● 内置 67 工具 + 外部 MCP + 角色矩阵 | 本系统 MCP 是业务数据面 |
| 权限模式 | ● 6 种（default/acceptEdits/plan/auto/dontAsk/bypass） | ● Ask/Bypass 两态 + 门禁 | Claude 模式更细；本系统有动作级门禁 |
| OS 沙箱 | ● Seatbelt/bubblewrap，FS+网络代理 | ◐ 工作区隔离 + 路径遏制，无 OS 沙箱 | 本系统隔离是“应用层” |
| 检查点/回滚 | ● 文件快照 + 对话/摘要恢复 | ● 撤销/重做 + 工作区回滚 + checkpoint 对账 | 本系统另有执行级 checkpoint |
| 后台任务 | ● 子代理/后台 shell/动态工作流 | ● 批任务 worker + 租约/心跳 | 本系统是队列化后台任务 |
| Worktree 隔离 | ● `isolation: worktree` | ◐ 每会话独立工作区，非 git worktree | 本系统隔离粒度是目录 |
| Output styles/statusline | ● | ○ | 终端体验差异 |
| Agent SDK | ● Python/TS 嵌入 agent | ◐ Open API + Python 客户端（非 agent 嵌入） | 本系统无“把 agent 嵌进自己应用”的 SDK |
| 模型选择 | ● Anthropic + Bedrock/Vertex/Foundry；CLI 支持第三方 provider | ● 任意 provider/model/variant | 本系统模型中立性更强 |

**小结**：Claude 的扩展“面”更广（30 事件、市场、Agent SDK、Teams）；本系统的扩展“点”更深（门禁、SkillOpt、批任务、角色矩阵）。

---

## 5. 记忆与知识

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 跨会话记忆 | ● Memory + auto memory | ● mem0/Chroma 语义记忆 + 本地 verbatim 记忆 | 双方都有 |
| 指令层级 | ● CLAUDE.md 四级（managed/user/project/local）+ rules + imports | ◐ AGENTS.md/技能/提示词模板，无四级继承 | 本系统指令组织更分散 |
| 项目知识空间 | ● Projects（文件 + 指令 + RAG 10x + 并行云线程） | ◐ 工作区文件 + 数据页 + 提示词模板 + 会话分组 | 本系统无 Projects 一等对象 |
| 记忆管理台 | ◐ 设置项 | ● 配置/条目/测试台三页签 | 本系统管理面更强 |
| 多租户记忆隔离 | ◐ 以账号/项目为主 | ● 按 user_id 分区 | 本系统更适合企业多用户 |
| 记忆备份/迁移 | ◐ | ● 随系统备份（vector_store/PG） | 本系统运维闭环更完整 |
| 知识文件 | ● 多格式 + RAG | ● 数据页/工作区/大文件导入/ETL | 本系统偏结构化业务数据，Claude 偏文档知识 |

**小结**：Claude 的知识组织更像“文档型知识库 + 项目空间”；本系统更像“结构化业务数据 + 会话记忆”。两者不是同一类知识资产。

---

## 6. 自动化、调度与批处理

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 通用定时 Agent | ● `/loop`、Desktop 定时、Cloud 定时 | ◐ AI 定时扫描（限定数据页“待处理”记录） | 本系统缺“通用 cron agent 任务” |
| 云端长任务 | ● Cloud sessions，设备关闭继续 | ○ 仅本机/服务器执行 | 本系统是私有化本地执行 |
| N 文件 × 1 Prompt 批任务 | ◐ 并行会话/后台任务，无队列化批次 | ● N 文件 × 1 Prompt → N 隔离会话 | 本系统核心差异能力 |
| 批次生命周期 | ◐ | ● cancel/pause/resume/retry-failed/force-stop/append/编辑 | 本系统完整 |
| 失败分类与重试 | ◐ 一般重试 | ● 可重试分类、自动重试（默认 2）、gate_retry 定向修复、needs_review | 本系统治理更深 |
| 完成回调 | ◐ Channels/Webhooks | ● 站内信 + HMAC-SHA256 Webhook + outbox 退避/死信/重放 | 本系统回调是批次级 SLA |
| DAG 编排 | ◐ Dynamic workflows | ● 节点/边/条件/并行/join/补偿/审批/版本冻结 | 本系统是“可审计的编排” |
| 人工审批 | ● 权限提示 | ● 结构审批节点 + 策略审批 + 我的待办 | 本系统把审批做成业务对象 |
| 外部接管 | ○（Remote Control 是同一用户） | ● 短时令牌免登录、只读/完整、续跑/中断 | 本系统独有 |
| 命令幂等 | ○ | ● Idempotency-Key + 命令平面 | 本系统独有 |
| 预算控制 | ● 组织花费上限 | ◐ 预算表/用量已接线，UI 入口未开放 | 本系统待补 |
| 多实例调度 | ○（SaaS 内部） | ● 租约 + fencing + CAS + 对账 | 本系统为私有化多实例设计 |

**小结**：Claude 的调度是“个人/团队的时间维度自动化”；本系统是“企业级的批次/流水线/编排”。两者的“自动化”不在一个抽象层。

---

## 7. 治理、安全与审计

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 权限模型 | ◐ 组织角色/项目共享 | ● 数据驱动 RBAC（角色/权限/页面/菜单） | 本系统业务级权限更细 |
| 数据页级权限 | ○ | ● 页面 CRUD、菜单可见性、MCP 角色矩阵 | 本系统独有 |
| 工具权限模式 | ● 6 种 + allow/ask/deny | ● Ask/Bypass + 门禁策略 | 各有侧重 |
| 动作前阻断 | ● PreToolUse hooks / deny | ● deny list + 策略库 + fail-open 三层 | 本系统有策略复用与重发契约 |
| 过程检查 | ◐ hooks 可注入检查 | ● checkpoint 三时机 + assert 预评估 + 预算 | 本系统是产品化能力 |
| 后置验证 | ◐ hooks/脚本可做，无内置闭环 | ● 工具账本/文件 glob/DB 记录/verifier 判官 + fail-closed | 本系统核心差异 |
| 执行审计 | ◐ OTel/日志 | ● 六来源 attempt、prompt 哈希、三方比对、七态步骤结论 | 本系统审计粒度更细 |
| Prompt 隐私 | ◐ 数据保留策略 | ● 默认只存哈希/长度，明文读取需权限+留痕 | 本系统更严 |
| 操作日志 | ◐ 平台日志 | ● 全量操作审计 + 筛选/聚合/导出 | 本系统有管理 UI |
| 备份/恢复 | ○ | ● 全量备份/还原/差异对比/恢复出厂 | 本系统独有 |
| SIEM/OTel | ● OpenTelemetry | ◐ Prometheus /metrics + 文件日志 | Claude 更标准 |
| 合规能力 | ● ZDR/HIPAA/CMEK（有使用限制） | ◐ 私有化天然数据不出域 | 路径不同 |
| 花费/预算治理 | ● 组织 spend limits | ◐ 预算表未开放 UI | 本系统待补 |

**小结**：Claude 的治理是“平台策略 + 审计导出”；本系统是“业务级权限 + 动作级门禁 + 执行审计”三件套。后者更贴近“让 AI 在业务里安全干活”。

---

## 8. 可靠性与长任务

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 服务端会话持久化 | ◐ 本地 transcript / 云会话 | ● 独立守护线程订阅事件流，关浏览器不丢 | 本系统为多用户平台设计 |
| 崩溃恢复 | ◐ 云会话/检查点 | ● checkpoint + 对账 + attempt 链 | 本系统更完整 |
| 租约/fencing | ○ | ● `ai_batch_worker_leases`、fencing_token、CAS | 本系统独有 |
| SSE 断点续传 | ◐ | ● Last-Event-ID 补发 + 轮询降级 | 本系统更细 |
| 幂等/重试 | ◐ | ● 命令平面 + 自动重试 + 死信 | 本系统更细 |
| 看门狗 | ◐ | ● OC serve 不可达重启、工具 900s 超时、stalled 判定 | 本系统更细 |
| 多实例横向扩展 | ○（SaaS 托管） | ● 租约互斥 + 原子认领 | 本系统为私有化部署设计 |
| 长任务接管 | ● Remote Control（同用户） | ● 外部令牌接管（跨人员） | 语义不同 |

**小结**：Claude 的可靠性主要靠“云端托管 + 检查点”；本系统靠“数据库租约 + 对账 + 审计”，更适合自建、多实例、可追责的企业环境。

---

## 9. 协作与共享

| 能力 | Claude | 本系统 | 说明 |
|---|---|---|---|
| 会话/产物分享 | ● 聊天、Artifacts 发布 | ◐ 会话导出；无公开分享链接 | 本系统待补 |
| 项目共享 | ● Team/Enterprise view/edit | ◐ 角色/页面权限，非“项目”对象 | 语义不同 |
| 团队协作 | ● Slack、PR 评论、Agent Teams | ● 审批待办、评论、工作流、批任务接管 | 本系统偏业务流程 |
| 外部协作 | ◐ 分享链接 | ● 免登录接管页/公开客服页 | 本系统可让外部人员参与执行 |
| 通知 | ● 应用内/邮件等 | ● 站内信 + Webhook | 本系统无移动推送 |

---

## 10. 部署与商业模式

| 维度 | Claude | 本系统 |
|---|---|---|
| 交付 | SaaS 订阅；企业可走云市场 | 私有化部署/项目交付 |
| 数据位置 | Anthropic/云厂商 | 客户自有服务器与数据库 |
| 模型 | Anthropic 模型为主 | 任意 provider（含国产模型） |
| 成本 | 订阅/用量 | 自付 API 成本 + 运维 |
| 合规 | ZDR/HIPAA/CMEK 等（有限制） | 数据不出域，合规责任在客户 |
| 扩展 | 市场/插件/SDK | 源码级定制/Open API/MCP |

---

## 11. 关键差异深度分析

### 11.1 单用户生产力套件 vs 多租户执行平台

Claude 的所有设计默认“一个用户、一个项目、一个工作区”：权限围绕个人与组织策略，会话围绕个人历史，记忆围绕个人/项目。即使 Team/Enterprise，也主要是“组织管理个人席位”。

本系统从第一天就是多用户平台：角色、页面权限、菜单可见性、数据归属、批任务跨用户监控、管理员审计。它不是“给每个人一个 Claude”，而是“给组织一个可控的 AI 执行层”。

**影响**：Claude 的体验更顺滑、采用门槛更低；本系统的权限与审计更重，但这是企业场景的刚需。

### 11.2 通用知识工作 vs 数据业务闭环

Claude 的 Cowork/Excel/Chrome/Artifacts 覆盖“文档、表格、演示、调研、网页”的通用知识工作；本系统覆盖“数据页、工作流、ETL、Webhook、定时回写、客服”的业务闭环。

两者都能“让 AI 干活”，但 Claude 交付的是“文件/页面/分析”，本系统交付的是“业务记录的状态变更”。后者的验证与审计要求更高。

### 11.3 开放生态 vs 内置治理

Claude 的扩展是“市场 + 标准”：MCP、Agent Skills、Plugins、Hooks、SDK，第三方可以自由组合；代价是信任与治理成本（插件以用户权限运行、MCP 起进程）。

本系统的扩展是“注册表 + 白名单”：第一方插件、平台技能、MCP 工具角色矩阵、门禁策略库；代价是生态不够繁荣，但边界清晰。

**判断**：面向内部业务平台，本系统的路线更合适；若要做“AI 应用平台”，需要补市场与开发者生态。

### 11.4 执行可靠性：云端托管 vs 数据库租约

Claude 的可靠性模型是“云 VM + 检查点 + 会话恢复”：适合个人长任务，出问题重跑成本可接受。

本系统的可靠性模型是“租约 + fencing + CAS + checkpoint + 对账 + outbox”：适合多实例、多租户、必须追责的企业批次；代价是复杂度高。

**判断**：两者都合理，但不能互相照搬。本系统若上云，可简化部分机制；Claude 若做企业批处理，必须补类似机制。

### 11.5 记忆与知识：Projects/CLAUDE.md vs mem0/本地记忆

Claude 的记忆是“文件式、可读、可版本化”：CLAUDE.md 入库、auto memory 在本地、Projects 管知识文件。优点是透明、可迁移；缺点是多用户/多租户隔离弱。

本系统的记忆是“服务化”：mem0/Chroma 语义召回 + PG verbatim + 管理台 + 备份。优点是租户隔离、可运维；缺点是透明度与可编辑性不如文件。

**判断**：企业平台应保留“服务化记忆”，但可以补“项目级记忆空间/可导出文件”，兼顾透明性。

### 11.6 多端触达 vs Web-only

Claude 的多端不是“多一个壳”，而是“同一会话在不同设备流转”：CLI 写代码 → Desktop 看 diff → 手机接管 → 云端继续。这直接影响使用频率与场景覆盖。

本系统只有 Web，意味着“离开浏览器就不存在”：没有桌面通知、没有移动推送、没有 IDE 内联、没有划词/截图。对内部平台，这是采用率的最大瓶颈之一。

**判断**：短期做 PWA + 移动适配 + 通知；中期做桌面壳（Tauri/Electron）与浏览器扩展；IDE 扩展优先级取决于是否有大量编码场景。

### 11.7 批处理语义：并行会话 vs 队列化批次

Claude 的“并行”是“同时开多个会话”，没有批次对象、没有批次级状态机、没有失败分类重试、没有批次回调。

本系统的批任务是“一等业务对象”：N 文件、子任务、attempt 链、重试预算、门禁、回调、接管。它解决的是“批量、可运营、可追责”的问题。

**判断**：这是本系统最应该对外讲的差异点，不要把它降级成“多开几个会话”。

### 11.8 治理深度：组织策略 vs 动作门禁

Claude 的治理在“平台层”：谁能用、能用哪些工具、花费多少、日志送到 SIEM。

本系统的治理在“动作层”：这个工具能不能调、调用前后要检查什么、做完是否达标、失败怎么修、谁批准的。

**判断**：两者互补。本系统可以补 OTel/SIEM 导出，Claude 类产品很难补“业务后置验证”，因为那需要业务语义。

---

## 12. 本系统优势清单（可对外讲）

1. **私有化与模型中立**：数据不出域，模型任意选，成本可控。
2. **N 文件 × 1 Prompt 批任务**：队列化、可暂停/恢复/重试/追加/接管。
3. **定时扫描回写**：从数据页取待处理记录，AI 处理，JSON 契约原子回写。
4. **DAG 编排**：条件边、并行、join、补偿、审批、版本冻结。
5. **动作门禁**：pre 阻断、checkpoint 过程检查、post 终态核对、verifier 判官、策略库。
6. **执行审计**：六来源 attempt、prompt 哈希、三方比对、七态步骤结论、SkillOpt 拟合。
7. **长任务可靠性**：租约/fencing/CAS/checkpoint/对账/outbox/看门狗/幂等命令。
8. **多租户治理**：RBAC、页面权限、MCP 角色矩阵、操作日志、备份恢复。
9. **外部协作**：批任务免登录接管、公开客服页、Open API + Python SDK。
10. **业务闭环**：动态数据页、工作流、ETL、Webhook、评论、通知。

---

## 13. 差距与补齐建议

### P0（高价值、低成本，建议 1–2 个迭代）

| 差距 | 建议落点 | 参考 Claude |
|---|---|---|
| 无会话/产物分享 | 增加只读分享链接（会话快照 + 产物），支持过期/撤销 | 聊天/Artifacts 分享 |
| 移动端体验弱 | PWA + 响应式会话页 + Web Push/邮件通知 | Mobile App |
| 无通用定时 Agent | 在定时任务中增加“通用 Agent 任务”（prompt/agent/文件输入），复用批引擎 | `/loop`、Desktop/Cloud 定时 |
| 预算配置未开放 | 开放 `ai_execution_budgets` 的 UI 与告警 | 组织 spend limits |
| 无轻量 Artifacts | 代码块/HTML/SVG 预览 + iframe 沙箱 + 只读发布页 | Artifacts |

### P1（中期，3–6 个月）

| 差距 | 建议落点 | 参考 Claude |
|---|---|---|
| 无项目空间 | 在会话分组之上做“项目”：指令 + 文件 + 记忆 + 批任务 + 成员 | Projects |
| 无插件/技能市场 | 复用 zip 契约做目录、版本、评分、一键安装、审核签名 | Plugins/Marketplaces |
| 无桌面/浏览器入口 | Tauri/Electron 壳 + 全局快捷键 + 划词/截图 | Desktop/Chrome |
| 无 diff 行评论/PR 集成 | 在文件变更面板加行评论；接 GitHub/GitLab PR | Desktop diff/PR |
| 无侧聊 | 增加“不污染主对话”的侧聊会话 | `/btw` |
| 无跨端续看 | 会话状态服务端已有，补移动/桌面客户端即可 | Remote Control |

### P2（长期，按战略取舍）

| 差距 | 建议落点 | 参考 Claude |
|---|---|---|
| 无 Agent Teams/动态工作流 | 在 DAG 之上做“自由协作”模式（谨慎，token 成本高） | Agent Teams |
| 无浏览器预览/自动验证 | 内置 Browser pane + dev server + autoVerify | Desktop Browser |
| 无语音/computer use | 语音输入优先；computer use 视场景 | Voice/Computer use |
| 无 OTel/SIEM | 增加 OTel exporter 与审计事件 schema | OpenTelemetry |
| 无云执行 | 可选“云执行节点”，与私有化冲突需产品决策 | Cloud sessions |

---

## 14. 不建议照搬

1. **Office/Cowork 全家桶**：与“数据业务平台”定位不符，投入大、协同收益低。
2. **云端托管执行**：本系统卖点是私有化与数据不出域，云执行会稀释差异化。
3. **订阅制计费**：若无商业化计划，不必引入 plan/seat 模型。
4. **完全开放的插件市场**：在企业环境应先做审核、签名、权限声明，否则治理成本会反噬。
5. **把 Agent 内核重写成 Claude Code**：OpenCode 已够用，平台价值在治理与业务闭环，不在重造 harness。

---

## 15. 结论

- **Claude 是“个人/团队的生产力与工程代理套件”，本系统是“企业的 AI 执行与治理平台”**。两者在“会话 + 工具调用 + 技能/记忆”上重叠，但抽象层不同。
- **Claude 的领先项**：多端触达、Projects/Artifacts/Cowork、插件与技能生态、云端长任务、Remote Control、PR/CI、OS 沙箱、Agent SDK。
- **本系统的领先项**：私有化与模型中立、批任务/定时回写/DAG、动作门禁与执行审计、多租户 RBAC、长任务可靠性、外部接管、业务数据闭环。
- **策略建议**：短期补“触达与分享”（PWA/分享/通用定时/预算 UI/轻量 Artifacts）；中期补“知识空间与生态”（项目空间/市场/diff 评论/PR）；长期按战略决定是否做“多端原生 + 云执行”。
- **护城河**：不要把资源花在“复刻 Claude 的聊天体验”，而应加深“让 AI 在企业数据里可控地干活”的差异化——动作门禁、执行审计、批处理可靠性、业务闭环，这四项是 Claude 短期不会做的。

---

## 附录：功能矩阵汇总

> ● 原生 ｜ ◐ 部分/需变通 ｜ ○ 无

| # | 能力 | Claude | 本系统 |
|---|---|---|---|
| 1 | Web 客户端 | ● | ● |
| 2 | 桌面客户端 | ● | ○ |
| 3 | 移动客户端 | ● | ◐ |
| 4 | CLI Agent | ● | ◐ |
| 5 | IDE 扩展 | ● | ○ |
| 6 | 浏览器扩展 | ● | ○ |
| 7 | Office 集成 | ● | ◐ |
| 8 | IM 入口 | ● | ○ |
| 9 | 分享/发布 | ● | ◐ |
| 10 | API/SDK | ● | ● |
| 11 | MCP Server | ● | ● |
| 12 | 多租户 RBAC | ◐ | ● |
| 13 | 流式输出 | ● | ● |
| 14 | 思考展示 | ● | ◐ |
| 15 | 工具调用可视化 | ● | ● |
| 16 | 子代理轨迹 | ● | ● |
| 17 | 撤销/重做 | ● | ● |
| 18 | 消息级分叉 | ◐ | ● |
| 19 | 排队插话 | ◐ | ● |
| 20 | @ 文件/Agent | ● | ● |
| 21 | 附件/图片 | ● | ● |
| 22 | 图表/公式 | ● | ● |
| 23 | 交互式产物 | ● | ◐ |
| 24 | 上下文水位 | ● | ● |
| 25 | 会话搜索 | ◐ | ● |
| 26 | 分组/置顶 | ◐ | ● |
| 27 | 导出 | ◐ | ● |
| 28 | 语音 | ● | ○ |
| 29 | 联网搜索 | ● | ◐ |
| 30 | Plan 模式 | ● | ◐ |
| 31 | 侧聊 | ● | ○ |
| 32 | Diff 行评论 | ● | ◐ |
| 33 | 浏览器预览 | ● | ○ |
| 34 | Computer use | ● | ○ |
| 35 | 子代理 | ● | ● |
| 36 | Agent Teams | ● | ○ |
| 37 | 动态工作流 | ● | ◐ |
| 38 | Hooks | ● | ◐ |
| 39 | Skills | ● | ● |
| 40 | 插件市场 | ● | ◐ |
| 41 | MCP | ● | ● |
| 42 | 权限模式 | ● | ◐ |
| 43 | OS 沙箱 | ● | ◐ |
| 44 | 检查点/回滚 | ● | ● |
| 45 | 后台任务 | ● | ● |
| 46 | Worktree 隔离 | ● | ◐ |
| 47 | Agent SDK | ● | ◐ |
| 48 | 模型中立 | ○ | ● |
| 49 | 跨会话记忆 | ● | ● |
| 50 | 指令层级 | ● | ◐ |
| 51 | 项目知识空间 | ● | ◐ |
| 52 | 记忆管理台 | ◐ | ● |
| 53 | 记忆租户隔离 | ◐ | ● |
| 54 | 记忆备份 | ◐ | ● |
| 55 | 通用定时 Agent | ● | ◐ |
| 56 | 云端长任务 | ● | ○ |
| 57 | N 文件批任务 | ◐ | ● |
| 58 | 批次生命周期 | ◐ | ● |
| 59 | 失败分类重试 | ◐ | ● |
| 60 | 完成回调 | ◐ | ● |
| 61 | DAG 编排 | ◐ | ● |
| 62 | 人工审批 | ● | ● |
| 63 | 外部接管 | ○ | ● |
| 64 | 命令幂等 | ○ | ● |
| 65 | 预算控制 | ● | ◐ |
| 66 | 多实例调度 | ○ | ● |
| 67 | 数据页权限 | ○ | ● |
| 68 | 动作前阻断 | ● | ● |
| 69 | 过程检查 | ◐ | ● |
| 70 | 后置验证 | ◐ | ● |
| 71 | 执行审计 | ◐ | ● |
| 72 | Prompt 隐私 | ◐ | ● |
| 73 | 操作日志 | ◐ | ● |
| 74 | 备份/恢复 | ○ | ● |
| 75 | SIEM/OTel | ● | ◐ |
| 76 | 会话服务端持久化 | ◐ | ● |
| 77 | 崩溃恢复 | ◐ | ● |
| 78 | 租约/fencing | ○ | ● |
| 79 | SSE 断点续传 | ◐ | ● |
| 80 | 看门狗 | ◐ | ● |
| 81 | 公开分享 | ● | ◐ |
| 82 | 项目共享 | ● | ◐ |
| 83 | 外部协作 | ◐ | ● |
| 84 | 私有化部署 | ◐ | ● |
| 85 | SaaS 订阅 | ● | ○ |
| 86 | 数据不出域 | ◐ | ● |
| 87 | 成本自控 | ● | ● |
| 88 | 插件生态 | ● | ◐ |

**矩阵解读**：

- Claude 的优势集中在 **1–8（端）、23（交互产物）、28–34（富交互）、36–47（扩展与工程）**。
- 本系统的优势集中在 **12（RBAC）、57–66（批次/编排/接管/可靠调度）、67–74（治理/审计/备份）、76–80（可靠性）、84/86（私有化）**。
- 双方都强的是 **会话基础、子代理、技能、MCP、检查点、记忆**；这些是“Agent 平台”的共性，不构成差异化。
- 双方都弱/待补的是 **移动推送、外部 IM、云执行（本系统）、业务后置验证（Claude）**，但后者只有本系统能补。

---

## 资料来源

- Claude Code 总览：https://code.claude.com/docs/en/overview
- Claude Code 子代理：https://code.claude.com/docs/en/sub-agents
- Claude Code 技能：https://code.claude.com/docs/en/skills
- Claude Code 插件：https://code.claude.com/docs/en/plugins
- Claude Code 记忆：https://code.claude.com/docs/en/memory
- Claude Code Hooks：https://code.claude.com/docs/en/hooks
- Claude Code 检查点：https://code.claude.com/docs/en/checkpointing
- Claude Code 权限：https://code.claude.com/docs/en/permissions
- Claude Code 沙箱：https://code.claude.com/docs/en/sandboxing
- Claude Code 定时任务：https://code.claude.com/docs/en/scheduled-tasks
- Claude Code 远程控制：https://code.claude.com/docs/en/remote-control
- Claude Code Web：https://code.claude.com/docs/en/claude-code-on-the-web
- Claude Code Desktop：https://code.claude.com/docs/en/desktop
- Claude Code Agent Teams：https://code.claude.com/docs/en/agent-teams
- Claude Agent SDK：https://code.claude.com/docs/en/agent-sdk/overview
- Claude 产品总览：https://claude.com/product/overview
- Claude Cowork：https://claude.com/product/cowork
- Claude Projects：https://support.claude.com/en/articles/9517075-what-are-projects
- Claude Artifacts：https://support.claude.com/en/articles/9487310-what-are-artifacts-and-how-do-i-use-them
- 本系统功能依据：`README.md`、`docs/design/ai/00-总览与功能清单.md`、`src/router/index.ts`、`server/routes/ai_chat.py`、`server/routes/ai_chat_batches.py`、`mcp-server/tools/__init__.py`、`mcp-server/rbac.py` 等。
