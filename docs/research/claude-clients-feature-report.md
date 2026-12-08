# Claude 客户端功能研究报告

> 研究日期：2026-12-05
>
> 研究对象：Anthropic Claude 面向用户的客户端产品，包括 Claude 应用（Web / Desktop / Mobile）与 Claude Code（CLI / IDE / Desktop / Web / Mobile），以及两者共享的扩展生态、记忆、权限与企业治理能力。
>
> 资料来源：Anthropic 官方文档与产品页。部分能力处于 beta / research preview，文中随文标注。所有结论以文末所列官方页面为准。

---

## 0. 摘要

Claude 的“客户端”不是单一应用，而是同一账号与模型体系下的多端矩阵，实际分为两条产品线：

1. **通用助手线（Claude 应用）**：Web、Desktop、Mobile。覆盖聊天、Projects、Artifacts、Memory、Connectors、Skills、Cowork、Office / 浏览器集成。定位是“个人与团队的知识工作入口”。
2. **工程代理线（Claude Code）**：Terminal CLI、VS Code / Cursor、JetBrains、Desktop 的 Code 页签、Web（claude.ai/code）、Mobile 的 Code 页签。定位是“能读写代码、执行命令、连接开发工具、长时间自主工作的 agent harness”。

两条线共享底层能力：模型、MCP、Skills、Plugins、Memory（CLAUDE.md / 自动记忆）、权限与沙箱；差异主要在交互形态、任务域与协作方式。

贯穿产品设计的五个取向：

- **单用户生产力优先**：默认围绕“一个人 + 一个项目/工作区”组织；组织级能力以策略、权限和审计导出为主，而不是多租户业务平台。
- **跨端连续**：同一份工作可在 CLI、Desktop、Web、Mobile 之间流转（teleport、Remote Control、Dispatch、cloud sessions）。
- **开放扩展**：MCP、Agent Skills 开放标准、Plugins / Marketplaces、Hooks、Agent SDK。
- **本地与云双执行**：本地文件与工具、Anthropic 托管云会话并存，按任务选择。
- **分层安全**：权限模式 + allow/ask/deny 规则 + OS 级沙箱 + 企业托管策略。

一句话概括：**Claude 客户端 = 多端通用 AI 工作台 + 可扩展的工程代理运行时 + 以订阅和策略为中心的企业治理。**

---

## 1. 产品版图

| 端 | 形态 | 核心能力 | 备注 |
|---|---|---|---|
| Claude Web | claude.ai 浏览器应用 | 聊天、Projects、Artifacts、Memory、Connectors、Skills、Plugins、联网搜索、长任务/并行任务、Cowork 入口 | 通用助手主入口 |
| Claude Desktop | macOS 13+ / Windows 10+ / Linux beta | 聊天、Code 页签、Cowork、桌面扩展、Quick Entry、本地文件夹与应用访问、computer use | 一个应用承载三条产品线 |
| Claude Mobile | iOS / Android | 聊天、Code 页签、Dispatch、远程查看/干预任务、语音 | 移动端是“遥控器 + 轻量执行” |
| Claude in Chrome / 内置浏览器 | 浏览器扩展与内置浏览器 | 页面上下文、浏览器操作、实时 Web 应用调试（Code） | Chrome 集成与 Desktop 内置浏览器是两套形态 |
| Office 集成 | Excel、Word、Google Workspace、Microsoft 365 | 表格/文档内协作、带修订追踪的编辑 | Claude for Excel 等 |
| Slack | Claude Tag（Team/Enterprise beta） | 把 bug 报告转成 PR、群内协作 | 团队场景 |
| Claude Code CLI | 终端 | 读写代码、执行命令、Git/PR、子代理、Hooks、Skills、Plugins、MCP、检查点、定时任务 | 工程代理核心形态 |
| Claude Code IDE | VS Code / Cursor 扩展、JetBrains 插件 | 内联 diff、@ 提及、计划评审、会话历史、上下文共享 | JetBrains 依赖 CLI |
| Claude Code Desktop | Desktop 的 Code 页签 | 可视化 diff、并行会话、多窗格、Browser 预览、后台任务、云会话 | 图形化工程工作台 |
| Claude Code Web | claude.ai/code | 云端会话、长任务、并行任务、非本地仓库、移动端监控 | 需要 Anthropic 账号 |
| API / 平台 | Claude Platform / Console、Bedrock、Vertex、Foundry | 模型 API、Agent SDK、托管 Agent | 开发者与云市场 |
| 其他产品 | Cowork、Duet、Claude Code for Enterprise、Code Review、Managed Agents、Claude Ship/Security/Science | 知识工作代理、研究预览、企业版、代码评审等 | 部分为 beta / waitlist |

> 说明：上表把“客户端”按用户可触达的入口展开。Claude 的产品家族在 2026 年已明显扩张，但本文聚焦与“本系统”可比的部分：通用助手端与 Claude Code。

---

## 2. Claude 应用（通用助手端）

### 2.1 会话与输入

- **流式对话与扩展思考**：回答流式生成；支持展示 extended thinking（不同端展示方式不同）。
- **多模态与多格式输入**：文档、PDF、文本、Markdown、HTML、JSON、CSV/TSV、Excel、PowerPoint、图片、YAML/XML/TOML、Jupyter Notebook，以及大量代码语言。
- **联网搜索与研究**：Web search；面向多步调研的 Research 能力。
- **语音**：移动端与桌面端支持语音交互（Linux 桌面不支持听写）。
- **样式与语气**：Styles 等输出风格定制。
- **可编辑成品**：文档、表格、幻灯片等成品文件可直接编辑与导出。
- **长任务与并行任务**：任务可在设备关闭后继续在云端运行；支持并行任务与定时任务。

### 2.2 Projects（项目空间）

Projects 是 Claude 应用的“知识容器”，把会话、指令与资料放在同一个工作区里。

- **经典 Projects**：上传文档、文本、代码等资料；编写 project instructions 约束回答；接近上下文上限时自动启用 RAG，官方称容量可扩展至约 10 倍。
- **Beta 改版（rolling out）**：一个 project 被组织成“一段对话”，Claude 把工作拆成并行的云端线程，线程在笔记本关闭后继续；每个线程从 project instructions 开始，云端线程还会带上 project 文件、仓库与 memory。
- **可用性**：所有用户可用，免费账户最多 5 个 project；beta 面向 Pro/Max/Ultra 在 chat、Cowork、Claude Code 中滚动开放；Team/Enterprise 为 beta，由 owner 控制访问。
- **共享**：经典项目支持 Team/Enterprise 共享，权限为 Can view / Can edit，可共享给个人、多人或整个组织；管理员可关闭共享与公开项目，已有共享不受影响；有 “Shared with me” 页签与邮件通知。Beta 项目暂不支持共享。

**设计要点**：Projects 解决的是“长期知识 + 固定指令 + 多会话复用”，与本系统用“会话分组 + 长期记忆 + 工作区文件”拼出来的效果相近，但 Claude 把它做成了显式的一等对象。

### 2.3 Artifacts（交互式产物）

Artifacts 是 Claude 应用最具辨识度的能力：把回答中的内容抬升为可编辑、可交互、可分享的独立产物。

- **支持类型**：文档、代码片段、单页网站、图片、图表与流程图、仪表盘、小型交互工具。
- **模板**：Docs、Slides、Design、Data；Sheets、Whiteboards、Motion 为 beta。
- **交互**：可以“让 Claude 改”，也可以在模板画布上直接编辑，实时更新；Artifact 可以调用 Claude 作为小型应用，连接已批准的应用，使用个人或共享存储。
- **发布与分享**：默认私有，可分享；历史 Artifact 仍可发布；发布后的代码可复制为独立版本；实时分享使用分享者的应用连接。
- **版本**：编辑较早的消息会形成“另一段对话版本”，各自拥有 Artifacts；官方未描述独立的 Artifact 版本历史。
- **可用性**：Free/Pro/Max/Ultra/Team/Enterprise 均可用；Docs/Slides/Design 全计划可用，Data 付费计划，Sheets/Whiteboards 付费 beta，Motion 为 Team/Enterprise beta；云端代码执行与文件创建需开启。
- **Claude Code 联动**：Claude Code 可以发布实时交互的 session 页面。

**设计要点**：Artifacts 把“回答”变成“可交付物”，这是纯聊天式客户端与工作平台的分水岭。

### 2.4 Memory 与 Instructions

- **跨会话记忆**：Claude 可以记住用户偏好、工作背景等信息，在新会话中延续。
- **Instructions**：用户级与项目级指令，约束回答风格与工作方式。
- **连续性三件套**：Memory + Projects + Instructions，构成长周期协作的上下文基础。

### 2.5 Connectors / MCP / Plugins / Skills

- **Connectors**：以图形化方式接入 MCP server，有目录与配置流程；支持 interactive MCP apps。
- **Plugins / Skills**：可安装的扩展包与可复用工作流；有市场/目录概念。
- **Desktop extensions**：可安装包，把 Claude 连接到本地应用与数据；有 curated directory、代码签名、敏感数据加密存储、企业策略控制；也支持本地 MCP server。
- **权限控制**：权限提示、批准/重定向/停止、文件夹与工具访问限制、删除确认。

### 2.6 Cowork（知识工作代理）

Cowork 是 Claude 应用里的“agentic 模式”，定位是**非编码知识工作**：

- **工作方式**：用户设定目标，Claude 在选定的文件夹与已连接工具中执行多步任务，交付文档、表格、演示、调研与分析。
- **典型任务**：周期性报告、数据对账、批量审阅、合同初审、通话纪要分析。
- **执行能力**：内置浏览器（侧边栏，与用户自己的浏览器/登录态隔离）；可定时运行，包括离线时；大项目拆成并行块并协调子代理。
- **多端**：Desktop、Web、Mobile 均可发起，任务可在云端继续。
- **本地访问**：只有 Desktop 能访问本地文件夹与应用；Web/Mobile 不能。
- **隔离**：官方安装说明称 Cowork 运行在隔离 VM 中，文件访问限于已连接文件夹，网络访问受 egress 设置约束；删除文件需要用户批准。
- **与 Claude Code 的区别**：Claude Code 面向软件工程；Cowork 面向非编码知识工作，但共享同一套 agentic 方法。

### 2.7 办公与浏览器

- **Claude for Excel**：在 Excel 内工作，支持带修订追踪的编辑；Word 同理。
- **Google Workspace / Microsoft 365**：在办公套件内调用 Claude。
- **Claude in Chrome**：浏览器扩展，理解页面上下文并辅助操作。
- **Computer use（beta）**：macOS/Windows 上可打开应用、控制屏幕、走 GUI 流程；Pro/Max/Ultra 可用，Team/Enterprise 公测需 Owner 开启。应用被分为三档权限：浏览器与交易平台“只看”、终端与 IDE“只点”、多数应用“完全访问”。
- **Linux 限制**：computer use 与听写不可用。

### 2.8 调度、后台与跨端

- **定时任务**：支持周期性任务；任务可在云端继续，即使本地设备关闭。
- **长任务/并行任务**：面向耗时工作与多线并行。
- **Dispatch**：从移动端派发任务，打开对应的 Desktop 会话。
- **Remote Control**：把本地会话变成可在其他设备查看/接管的“远程窗口”。
- **Channels**：把 Telegram、Discord、iMessage 或自定义 webhook 事件接进会话。
- **Slack Claude Tag**：在 Slack 内把 bug 报告转成 PR（Team/Enterprise beta）。

### 2.9 协作与共享

- **会话与产物分享**：聊天与 Artifacts 可分享/发布。
- **Projects 共享**：Team/Enterprise 支持 view/edit 权限、个人/多人/组织级共享、访问管理。
- **团队管理**：访问控制、花费上限、部门级工具权限、通过 OpenTelemetry 把活动流送到 SIEM。
- **Slack 协作**：群内触发、bug → PR。

### 2.10 可用性与限制

- **计划**：Free / Pro / Max / Ultra / Team / Enterprise。
- **桌面平台**：macOS 13+、Windows 10+、Linux beta（Ubuntu 22.04+/Debian 12，x64/arm64）；Microsoft Store 安装与策略管理设备不支持 Release channels。
- **区域/合规限制**：Cloud sessions 需要 Anthropic 账号，Bedrock/Vertex/Foundry 不可用；ZDR、HIPAA 配置不可用，CMEK 组织不能启动；组织可通过策略禁用。
- **Beta 状态**：Cowork、Duet、Projects beta、Artifacts 的 Sheets/Whiteboards/Motion 等均需注意成熟度。

---

## 3. Claude Code（工程代理端）

### 3.1 形态与安装

- **Terminal CLI**：macOS/Linux/WSL 原生脚本、PowerShell、CMD；Homebrew cask（stable/latest）、WinGet；Linux 的 apt/dnf/apk。原生安装自动更新，Homebrew/WinGet 需手动升级。
- **VS Code / Cursor 扩展**：内联 diff、@ 提及、计划评审、会话历史。
- **JetBrains 插件**：IntelliJ IDEA、PyCharm、WebStorm 等；交互式 diff、共享选中上下文；需要单独安装 CLI。
- **Desktop Code 页签**：无需单独安装 CLI，自带 Claude Code；可视化 diff、多会话并排、定时任务、云会话。
- **Web**：浏览器内使用，无本地安装；支持长任务、非本地仓库、并行任务、多会话项目。
- **Mobile**：iOS/Android 的 Claude 应用含 Code 页签，可查看与干预云端会话。
- **跨端一致性**：CLAUDE.md、settings、MCP servers 在各地面共享，因为使用同一引擎。
- **Provider 支持**：多数地面需要 Claude 订阅或 Anthropic Console 账号；Terminal、VS Code、JetBrains 还支持第三方 provider。

### 3.2 核心 Agent 能力

- **代码库理解与修改**：检索、阅读、跨文件编辑、生成新功能、修 bug。
- **命令执行**：运行测试、构建、lint、脚本；可组合成 CLI 工作流、管道、CI 批处理。
- **Git 操作**：暂存、写 commit message、建分支、开 PR。
- **调试**：从报错或症状出发追踪代码、定位原因、实施修复。
- **计划模式（Plan）**：先探索并给出计划，不改源码，供用户评审。
- **上下文管理**：自动压缩、手动 `/compact`、`/context` 查看占用。
- **模型与思考**：模型选择、extended thinking、effort 等。
- **无头/脚本模式**：print/headless 模式用于 CI 与脚本化。
- **输出风格与状态栏**：output styles、statusline 等终端体验定制。
- **后台任务**：子代理、后台 shell、动态工作流；Desktop 有独立 Background tasks 面板。

### 3.3 子代理（Subagents）

子代理是“独立上下文窗口里的专门助手”，执行委派工作后把摘要返回主会话。

**配置**：Markdown + YAML frontmatter，`name` 与 `description` 必填，正文即 system prompt。可配置：

- `tools` / `disallowedTools`
- `model`（别名、完整 ID、`inherit`）
- `permissionMode`
- `maxTurns`
- `skills`（预加载技能）
- `mcpServers`（作用域内 MCP）
- `hooks`
- `memory`（跨会话持久记忆）
- `effort`
- `isolation: worktree`（隔离 git worktree）
- `background`、`omitClaudeMd`、`autoCompactWindow` 等

**作用域优先级**：组织托管设置 > `--agents` CLI JSON > 项目 `.claude/agents/` > 用户 `~/.claude/agents/` > 已启用插件。项目与用户目录递归扫描，同目录内名称需唯一。

**调用方式**：

- Claude 根据 `description` 自动委派；
- 自然语言点名；
- `@"code-reviewer (agent)"` 这种 @ 提及；
- `claude --agent code-reviewer` 以子代理启动整个会话；
- 项目设置里指定默认 agent。

**并行与嵌套**：

- 多个子代理可并发；
- 默认允许子代理再往下嵌套 3 层，可用 `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH` 调整（设为 1 关闭嵌套）；
- 默认并发上限至少 20，可用 `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS` 调整；
- 每次调用默认新实例，除非按 agent ID/name 恢复。

**限制**：

- 自定义子代理描述合计超过 15,000 token 会告警；描述本身占用主会话上下文。
- 子代理没有独立的 extended-thinking 设置。
- 插件子代理会忽略 `hooks`、`mcpServers`、`permissionMode`。
- 部分内置工具对所有子代理移除；后台子代理工具面更窄。
- 子代理结果会做“指令形状”扫描，但不是安全边界。
- 持久记忆依赖 auto memory 开启。

**内置子代理**：Explore、Plan、general-purpose、statusline-setup、claude-code-guide、web-fetch 等。

### 3.4 Agent Teams 与动态工作流

**Agent Teams（实验性）**：多个独立 Claude Code 实例组成团队。

- 一个会话是 lead，负责生成 teammate、分配任务、合并结果；
- 每个 teammate 有独立上下文，加载项目上下文（CLAUDE.md、MCP、skills），但不加载 lead 的对话历史；
- 协作靠共享任务列表（支持依赖、文件锁）与直接消息；teammate 可自行认领任务、互相发消息、空闲时通知 lead；
- 适合独立并行工作（调研、代码评审、不同模块、竞争性调试假设、跨层改动）；
- 限制：需 `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`；一个会话一个团队、不能嵌套、lead 固定、恢复时不恢复进程内 teammate；token 消耗显著更高。

**动态工作流（Dynamic workflows）**：用于编排大量子代理的工作流能力。

### 3.5 Hooks（生命周期钩子）

Hooks 是用户在生命周期点自动执行的 shell 命令、HTTP 端点、MCP 工具调用、LLM prompt 或子代理。

**事件面（约 30 个）**：

- **会话级**：SessionStart、Setup、SessionEnd。
- **提示/回合级**：UserPromptSubmit、UserPromptExpansion、Stop、StopFailure、PreModelSwitch/PostModelSwitch、MessageDisplay、Notification。
- **工具/权限级**：PreToolUse、PermissionRequest、PermissionDenied、PostToolUse、PostToolUseFailure、PostToolBatch、PreSkillShellCommand。
- **代理/任务级**：SubagentStart/SubagentStop、TaskCreated/TaskCompleted、TeammateIdle。
- **上下文/配置/文件级**：InstructionsLoaded、ConfigChange、CwdChanged、DirectoryAdded、FileChanged、PreCompact/PostCompact。
- **工作树/MCP**：WorktreeCreate/WorktreeRemove、Elicitation/ElicitationResult。

**处理器类型**：command、http、mcp_tool、prompt、agent（5 类）。

**作用域**：`~/.claude/settings.json`、`.claude/settings.json`、`.claude/settings.local.json`、托管策略、插件 `hooks/hooks.json`、skill frontmatter、subagent frontmatter；多来源合并，同一 handler 只跑一次（插件/技能副本独立）。

**企业控制**：`allowManagedHooksOnly`、`allowedHttpHookUrls`、`httpHookAllowedEnvVars`、`disableAllHooks`（不能禁用托管 hooks）；`/hooks` 只读查看。

**典型用途**：编辑后格式化、提交前 lint、危险命令阻断、权限扩展、通知、审计。

### 3.6 Skills（Agent Skills）

Skills 是可复用的指令包，遵循 Agent Skills 开放标准，Claude Code 增加了调用控制、子代理执行、动态上下文注入等扩展。

**结构**：

- `SKILL.md` 必需：YAML frontmatter + Markdown 指令；
- 可选支持文件：参考、示例、脚本，按需加载或执行；
- 建议 `SKILL.md` 不超过 500 行，细节拆到支持文件。

**关键 frontmatter**：

- `name`、`description`、`when_to_use`、`argument-hint`、`arguments`
- `disable-model-invocation`（禁止模型自动调用）
- `user-invocable: false`（对用户隐藏，只允许模型调用）
- `allowed-tools` / `disallowed-tools`
- `model`、`effort`、`context: fork`、`agent`、`background`、`hooks`、`paths`、`shell`、`metadata`

**位置与优先级**：

- 企业托管目录、个人 `~/.claude/skills/`、项目 `.claude/skills/`、子目录嵌套、`--add-dir` 添加目录、插件 `<plugin>/skills/`、claude.ai 同步目录；
- 优先级大致为 enterprise > personal > project；同名时 skill 胜 `.claude/commands/` 文件。

**调用**：

- 用户 `/skill-name`；Claude 按 description 自动选择；
- 技能须出现在消息开头才能直接运行；
- 支持 `$ARGUMENTS`、`$0`、命名参数、`${CLAUDE_SKILL_DIR}`、`${CLAUDE_PROJECT_DIR}`；
- 支持 `` !`command` `` 在 Claude 看到技能前注入动态上下文；
- `context: fork` 让技能作为隔离子代理后台执行；
- 权限规则可约束 `Skill(commit)`、`Skill(deploy *)`。

**渐进披露**：

1. 上下文中只列技能名与描述；
2. 调用时才加载完整内容；
3. 需要时才读支持文件；
4. 调用后的内容在后续回合保留；压缩后按 token 预算重挂最近调用。

**与 slash commands / plugins 的关系**：自定义命令已合并进 skills；旧 `.claude/commands/` 仍可用；插件把技能命名空间化为 `/plugin-name:skill-name`。

### 3.7 Plugins 与 Marketplaces

- **打包内容**：skills、subagents、hooks（含 hook mods）、MCP servers，作为一个单元安装与加载。
- **结构**：目录 + `.claude-plugin/plugin.json` manifest；组件文件包括 `SKILL.md`、agent 定义、`hooks/hooks.json`、`.mcp.json`。
- **Marketplace**：`.claude-plugin/marketplace.json` 定义的目录，不是托管商店；Anthropic 官方 marketplace 在交互式终端中默认加入（策略可禁）。
- **安装**：`/plugin` 的 Discover 页签，或从 marketplace 安装；开发时 `--plugin-dir` 直接加载目录。
- **作用域**：user（所有本地项目）、project（仓库协作者共享）、local（仅自己在当前仓库）。
- **管理**：`/plugin` 启停/浏览/检查；`claude plugin disable`；Installed 页签有“Not used recently”分组。
- **成本与安全**：启用插件会影响每个会话——技能/代理描述占上下文、MCP server 起进程、hooks 在生命周期触发；插件代码以用户权限运行，安装前需信任审查。

### 3.8 Memory（CLAUDE.md 与自动记忆）

Claude Code 的记忆分两套机制：

**1. CLAUDE.md（人写的持久指令）**

层级从广到窄：

1. **Managed policy**：组织级，如 Linux/WSL 的 `/etc/claude-code/CLAUDE.md`；
2. **User**：`~/.claude/CLAUDE.md`；
3. **Project**：`./CLAUDE.md` 或 `./.claude/CLAUDE.md`，通常入库共享；
4. **Local**：`./CLAUDE.local.md`，个人、通常 gitignore。

工作目录及所有父目录的 CLAUDE.md 在启动时加载；子目录的在读写对应文件时按需加载。多文件是**拼接**而非覆盖，从文件系统根到工作目录排序；同目录内 `CLAUDE.local.md` 在 `CLAUDE.md` 之后。

其他机制：

- 项目指令可拆成 `.claude/rules/*.md`；无 `paths` 的启动加载，带路径作用域的命中文件时加载；个人规则在 `~/.claude/rules/`；
- CLAUDE.md 支持 `@path/to/file` 导入，最多 4 跳，代码块内不解析；工作目录外的导入视为外部，可能需要一次性批准；
- 仅当工作目录及以上没有 CLAUDE.md / CLAUDE.local.md 时，才默认读 `AGENTS.md`；也可配置为同时加载；CLAUDE.md 可导入 AGENTS.md 实现跨工具共享。

**2. Auto memory（Claude 自己写的笔记）**

- 本地会话默认开启（部分自托管/嵌套会话例外）；
- 位置：`~/.claude/projects/<project>/memory/`，`MEMORY.md` 为索引，另有主题文件；
- 启动只加载索引的前 200 行或 25KB；主题文件按需读取；
- 笔记分类：user、feedback、project、reference；
- 机器本地；同一 git 仓库的 worktree/子目录共享一个目录；不参与 transcript 清理保留期。

**交互命令**：`/memory` 列出各作用域文件（含尚不存在的）、可创建/打开、切换 auto memory、打开目录；`/compact` 重读根 CLAUDE.md；`/context all` 核对加载了哪些记忆；`/doctor prompt-audit` 找过期/冲突指令；`claudeMdExcludes` 跳过指定文件（托管策略除外）。

**官方建议**：每个 CLAUDE.md 控制在 200 行以内；导入不降低上下文成本（导入文件随父文件加载）。

### 3.9 权限与沙箱

Claude Code 的权限是**分层**的：工具规则 + 模式 + 设置作用域 + OS 沙箱 + 托管策略，由 Claude Code 强制执行，不依赖模型自觉。

**权限模式（6 种）**：

| 模式 | 行为 |
|---|---|
| `default` / Manual | 大多数编辑、shell、网络请求前询问 |
| `acceptEdits` | 自动接受文件编辑与允许目录内的常见文件系统命令 |
| `plan` | 只读探索与只读 shell，不改源码 |
| `auto` | 后台分类器替代例行询问 |
| `dontAsk` | 会询问的调用直接拒绝（已预批准/无需批准的除外）；仅 CLI |
| `bypassPermissions` | 跳过提示（少数动作仍不可自动批准）；仅隔离环境 |

**allow / ask / deny 规则**：

- 语法 `Tool` 或 `Tool(specifier)`；可针对工具、命令、路径、域名、MCP 工具、子代理、`/cd` 目标；
- 评估顺序 deny → ask → allow，首个匹配生效；宽泛 deny 不能被更窄 allow 覆盖；
- Bash 规则按命令文本通配，复合命令要求每个子命令都允许；包装器剥离与只读命令识别会影响匹配，但 Bash 模式不是对抗替代调用形式的安全边界；
- 文件工具用 gitignore 风格路径，区分绝对路径、home 相对、设置相对、当前目录锚点；Read 的 deny 还会影响编辑、Grep/Glob、附件及部分 Bash 文件操作；
- 部分规则可匹配输入参数，但 allow 不能用参数匹配形式；
- 裸 deny 可能把工具从上下文中移除；带作用域的 deny 只拦匹配调用。

**设置作用域与信任**：user/project/local/CLI/managed 合并；任一层 deny 都优先；项目 allow 与 additionalDirectories 需先接受 workspace trust；Bash 与 WebFetch 的“永久不再问”存在 `.claude/settings.local.json`；文件编辑批准只在会话内有效。

**沙箱**：

- 包裹 Bash、PowerShell、Monitor 及其子进程；
- 文件系统隔离：默认可写工作目录、用户临时目录、添加目录；读较宽（凭据文件除非限制）；受保护配置路径写拒绝；
- 网络隔离：沙箱命令无直连网络，走本地代理按域名允许列表；允许列表默认为空；
- 平台实现：macOS Seatbelt、Linux/WSL2 bubblewrap；原生 Windows 不沙箱，需 WSL2；
- 不覆盖：Read/Edit/Write/WebFetch/WebSearch 等内置工具、MCP server、hooks、LSP、statusline、apiKeyHelper、mods、`!` 提示命令、excludedCommands；
- 失败命令默认可申请无沙箱重试；`allowUnsandboxedCommands: false` 关闭逃生口；`failIfUnavailable` 启动即失败；
- 限制：UDP/HTTP3/QUIC/ICMP、非代理感知工具（部分数据库驱动、裸 SSH）无法联网；docker、watchman、Chromium 等兼容性问题；TLS 不检查、凭据掩码需 TLS 终止。

**企业控制**：managed settings、`allowManagedPermissionRulesOnly`、`disableBypassPermissionsMode`、`disableAutoMode`、`denyInsteadOfPrompting`。

### 3.10 Checkpoints / Rewind

- **捕获范围**：Claude 通过文件编辑工具改动的文件快照；每个 prompt 开始一个 checkpoint；每会话保留最近 100 个；随会话保存，resume 后仍可用；默认约 30 天后删除（`cleanupPeriodDays` 可延长）。
- **不能捕获**：纯 Bash 改动；一旦 Claude 用工具编辑过某文件，之后 Bash 再改该文件，回滚会一并回退；大多数子代理编辑（前台 fork skill 除外）。
- **操作**：`/rewind`（别名 `/undo`）或空提示时按两次 Esc；可选：
  - Restore code and conversation
  - Restore conversation
  - Restore code
  - Summarize from here
  - Summarize up to here
  - Never mind
- 代码恢复选项只在该 checkpoint 有受跟踪文件变更时出现；摘要不改文件，原消息保留在 transcript；恢复对话后，选中的 prompt 会回填输入框。
- **限制**：不是版本控制；外部编辑可能被覆盖；中途消息可能标记“No code restore”；符号链接/硬链接跳过；快照过期会“未恢复任何文件”；替代方案是 `/branch` 或 `claude --continue --fork-session`。

### 3.11 调度（/loop、桌面任务、云任务）

**三种形态**：

| 形态 | 运行位置 | 是否需会话 | 本地文件 | 最小间隔 | 持久性 |
|---|---|---|---|---|---|
| `/loop` / Cron 工具 | 本机、会话内 | 是 | 可访问 | 1 分钟 | 随会话；resume 恢复部分 |
| Desktop 定时任务 | 本机、无需打开会话 | 否 | 可访问 | Claude 设定 1 分钟 / 表单 1 小时 | 持久 |
| Cloud 定时任务 | Anthropic 托管 | 否 | 否（fresh clone） | 1 小时 | 跨重启 |

**配置**：

- `/loop 5m check the deploy` 固定间隔；不带间隔则 Claude 每次运行后自选 1–60 分钟；
- 支持秒/分/时/天；秒会向上取整到分钟；不适合 cron 的间隔会取整；
- 固定计划变成 5 字段 cron，工具为 `CronCreate`、`CronList`、`CronDelete`；任务 ID 8 字符；单会话最多 50 个；
- 默认 prompt 可放 `.claude/loop.md` 或 `~/.claude/loop.md`（超过 25,000 字节截断）；
- 一次性提醒可用自然语言创建，触发后自删；
- `CLAUDE_CODE_DISABLE_CRON=1` 关闭。

**触发语义**：

- 调度器每秒检查，到期 prompt 低优先级排队，在回合间触发；Claude 忙则等空闲后触发一次；
- 本地时区；重复任务加抖动（最多间隔一半、上限 30 分钟）；`*/5` 特殊：每次在上次运行后 4 分 45 秒启动；`:00`/`:30` 的一次性任务可能提前最多 90 秒；
- 重复任务 30 天后过期（旧版 7 天）；错过的间隔不补跑；
- 本地任务只在 Claude Code “运行且空闲”时触发；关终端即停；后台会话会带走 `/loop`，但自定步调的后台 loop 可能因进程不在而停止。

### 3.12 跨端与远程

- **Remote Control**：让本机上的 Claude Code 会话可从另一台设备继续使用；会话仍在本机，文件系统、MCP、工具、项目配置不变，浏览器/移动端只是远程窗口。会话、子代理、工作流跨设备同步，支持文件/图片附件，断线自动重连。
  - 启动：`claude remote-control`（server mode）/ `claude rc`、`claude --remote-control`、会话内 `/remote-control`、VS Code/Desktop 的 `/rc`；
  - 连接：显示 URL、二维码、claude.ai/code 会话列表；可自动连接；
  - 支持 CLI、Desktop、VS Code、claude.ai/code、iOS/Android；
  - 限制：本机与本地进程必须运行；终端/应用关闭即离线；server mode 断网约 10 分钟退出；`/plugin`、`/resume` 等只能本地；移动/Web 命令支持有限；ZDR/HIPAA 不可用；组织可禁用。
- **Teleport**：`claude --teleport` 把云端会话拉到本地，单向（不能把终端会话推到云）。
- **Dispatch**：移动端派发任务，打开对应 Desktop 会话。
- **Channels**：Telegram、Discord、iMessage、自定义 webhook 事件接进会话。
- **`claude --cloud`**：本地开始，移动端继续。

### 3.13 GitHub / CI / Code Review

- **GitHub Actions / GitLab CI/CD**：自动化评审、issue 分诊、CI 内运行。
- **GitHub Code Review**：PR 上自动评审。
- **Desktop / 云会话**：PR 监控、CI 状态、失败自动修复、review comment 自动修复、Merge when ready（GitHub auto-merge；本地会话默认 squash，除非有 merge queue）。
- **接入方式**：Claude GitHub App，或 `/web-setup` 用本地 `gh` token；云环境把 git 凭据放在沙箱外，通过代理发放短期凭据。

### 3.14 Agent SDK

Claude Agent SDK 把 Claude Code 的 agent 嵌入 Python / TypeScript 应用，作为一个库跑在开发者控制的进程里：

- 提供与 Claude Code 相同的 agent loop、上下文管理、内置工具、权限、会话、hooks；
- 能力包括文件读写、命令执行、Web 搜索、hooks、子代理、MCP、权限、会话持久化、项目加载的 skills/commands/memory、plugins；
- 其他语言可通过 CLI 子进程 + JSON 输出调用；
- 与交互式 CLI、Claude API 客户端 SDK、Anthropic 托管 Managed Agents 是不同产品。

### 3.15 企业版

- **Claude Code for Enterprise**：组织级采购与管理。
- **策略**：managed settings、版本控制的权限配置、`ConfigChange` hooks、托管 MCP 配置、OpenTelemetry 监控。
- **云环境**：Anthropic 托管（隔离 VM、受限网络、GitHub 凭据沙箱外、短期凭据代理、推送限制、操作审计、闲置回收、可删除）或自托管云环境（隔离/egress/凭据责任在客户）。
- **Provider**：除 Anthropic API 外，支持 Bedrock、Google Cloud Agent Platform、Microsoft Foundry；Terminal/IDE 还支持第三方 provider（但 Remote Control 等要求 Anthropic endpoint）。

---

## 4. 能力总结

### 4.1 优势

1. **多端矩阵完整**：Web、Desktop、Mobile、CLI、IDE、Office、浏览器、Slack 全覆盖，同一账号与配置跨端连续。
2. **通用知识工作闭环**：Projects 知识空间 + Artifacts 可交互产物 + Cowork 执行 + Office/浏览器集成，覆盖“问答 → 产出 → 交付”。
3. **工程代理能力强**：代码库理解、跨文件编辑、命令执行、Git/PR、子代理、Agent Teams、后台任务、worktree 隔离。
4. **扩展生态开放**：MCP、Agent Skills 开放标准、Plugins/Marketplaces、Hooks、Agent SDK，第三方可深度定制。
5. **跨端长任务**：云会话、Desktop 定时任务、`/loop`、Remote Control、Dispatch、Channels，任务不绑在一台设备上。
6. **安全分层**：权限模式 + deny-first 规则 + OS 沙箱 + 企业托管策略，边界清晰。
7. **开发者体验**：CLI 可组合、headless、SDK、IDE 内联 diff、Desktop 可视化 diff/预览/PR 卡片。
8. **模型与云市场覆盖**：Anthropic API、Bedrock、Vertex、Foundry，企业可按云采购。

### 4.2 边界与限制

1. **单用户优先，不是多租户业务平台**：组织能力以策略与审计为主，缺少数据页级权限、业务对象、工作流、ETL 等企业数据平台能力。
2. **批处理语义弱**：并行会话/后台任务不等于“N 文件 × 1 Prompt”的队列化批次；缺少批次生命周期、失败分类重试、回调、外部接管。
3. **无后置验证体系**：Hooks 能在动作前后执行脚本，但没有“动作账本 + 后置断言 + 判官 + 失败定向修复”的闭环。
4. **记忆以文件为主**：CLAUDE.md + auto memory 适合单机/单项目；跨用户、跨租户的语义记忆服务化能力弱。
5. **自托管受限**：Claude Code 可走 Bedrock/Vertex/Foundry，但整体仍是 Anthropic 模型与账号体系；不能任意接第三方模型。
6. **云端依赖账号与合规限制**：Cloud sessions/Remote Control 对 ZDR、HIPAA、CMEK、第三方 provider 有明确限制。
7. **扩展治理成本**：插件以用户权限运行、MCP server 起进程、hooks 全生命周期触发，企业需要额外信任与白名单机制。
8. **部分能力实验性**：Agent Teams、Cowork、Projects beta、Artifacts 部分模板仍不稳定，限制较多。

### 4.3 适用场景

- 个人开发者/小团队的日常编码、调试、PR、CI。
- 知识工作者的文档、表格、演示、调研、合同初审、批量审阅。
- 需要多端协作、云端长任务、远程接管的个人/团队。
- 需要以 MCP/Skills/Plugins 快速搭建 agent 工作流的组织。
- **不适合**：需要私有化多租户、数据不出域、模型自选、业务数据闭环、动作级审计与批处理治理的企业平台场景。

---

## 附录 A：能力速查

| 能力域 | Claude 的关键能力 | 主要端 |
|---|---|---|
| 对话 | 流式、扩展思考、多格式附件、联网搜索、Research、语音、Styles | Web/Desktop/Mobile |
| 知识空间 | Projects（指令 + 文件 + RAG，beta 并行云线程） | Web/Desktop/Mobile |
| 产物 | Artifacts（文档/代码/网站/图表/仪表盘/交互工具，发布分享） | Web/Desktop/Mobile/Code |
| 记忆 | Memory、Instructions、CLAUDE.md、auto memory | 全端 |
| 扩展 | MCP/Connectors、Skills、Plugins/Marketplaces、Desktop extensions | 全端 |
| 知识工作代理 | Cowork（本地文件夹、并行子代理、浏览器、定时、隔离 VM） | Desktop/Web/Mobile |
| 办公 | Excel/Word、Google Workspace、Microsoft 365 | Office 套件 |
| 浏览器 | Claude in Chrome、内置浏览器、computer use（beta） | Chrome/Desktop |
| 工程代理 | 读写代码、命令、Git/PR、Plan、后台任务 | CLI/IDE/Desktop/Web/Mobile |
| 子代理 | 独立上下文、工具/模型/权限/技能/MCP/hooks/记忆、worktree、嵌套 3 层、并发 ≥20 | CLI/IDE/Desktop/Web |
| 团队协作 | Agent Teams（实验）、共享任务列表、消息 | CLI |
| 钩子 | 约 30 个生命周期事件、5 类处理器、多作用域合并 | 全端（含云） |
| 技能 | SKILL.md、渐进披露、`/skill`、fork 子代理、权限规则 | 全端 |
| 插件 | skills/agents/hooks/MCP 打包、marketplace、user/project/local 作用域 | CLI/Desktop |
| 权限 | 6 种模式、allow/ask/deny、deny-first、workspace trust | 全端 |
| 沙箱 | Seatbelt/bubblewrap、FS + 网络代理、Windows 需 WSL2 | CLI/Desktop |
| 检查点 | 100 个快照、代码/对话/摘要恢复、30 天保留 | CLI/Desktop |
| 调度 | `/loop`、Cron 工具、Desktop 定时、Cloud 定时 | 全端 |
| 跨端 | Remote Control、Teleport、Dispatch、Channels、`--cloud` | 全端 |
| CI/PR | GitHub Actions、GitLab CI、Code Review、auto-fix、merge when ready | CLI/Desktop/Web |
| SDK | Agent SDK（Python/TS）、CLI 子进程 | 开发者 |
| 企业治理 | managed settings、OTel、云环境隔离、provider 选择 | 企业版 |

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
- Claude Code 安全：https://code.claude.com/docs/en/security
- Claude Agent SDK：https://code.claude.com/docs/en/agent-sdk/overview
- Claude 产品总览：https://claude.com/product/overview
- Claude Cowork：https://claude.com/product/cowork
- Claude Desktop 安装与能力：https://support.claude.com/en/articles/10065433-installing-claude-desktop
- Claude Projects：https://support.claude.com/en/articles/9517075-what-are-projects
- Claude Artifacts：https://support.claude.com/en/articles/9487310-what-are-artifacts-and-how-do-i-use-them
