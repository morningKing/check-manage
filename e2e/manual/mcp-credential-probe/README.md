# MCP 请求头凭据热换探针（OpenCode 1.19.3 实测）

> 目的：平台「外部 MCP 请求头凭据自动刷新」动工之前，把对 OpenCode 源码的推断
> 变成实测事实。模型大脑换成脚本（OpenAI 兼容 stub），MCP 是带令牌校验的桩，
> OpenCode serve 是真实二进制（隔离 XDG 目录与端口，不触碰 dev 栈与平台后端）。

## 运行

```bash
python e2e/manual/mcp-credential-probe/probe.py      # 起栈→跑场景→自动判定→拆栈
```

前置：`server/.env` 有 `OPENCODE_BIN`；`:4191/:4192/:4193` 空闲。沙箱在仓外忽略目录
`.dev-ai-workspaces/credprobe/`（依赖复用 gate-probe 沙箱的 node_modules）。
模型请求的决策记录落在沙箱 `llm-requests.jsonl`，是「模型看到了什么」的底层证据。

## 结论（2026-12-15，12 项全部符合预期）

| # | 场景 | 实测 | 对平台设计的约束 |
| --- | --- | --- | --- |
| S1 | 连接正常 | 工具可调，上游收到的 Authorization 就是 opencode.json 里的值 | — |
| S2 | 连接中途凭据失效 | 模型看到的工具错误是 `Streamable HTTP error: Error POSTing to endpoint: {…上游响应体…}`，**不含状态码** | 识别规则不能只匹配 `401`，要同时匹配响应体措辞 |
| S2 | 刷新发生在**工具调用内**，再于下一步重试 | 重试即用新连接，同回合自愈成立 | 刷新工具内做运行时推送即可 |
| S6 | 推送发生在**某步的模型请求期间** | 该步的工具在步首已绑定旧连接 → `Not connected`，请求根本到不了上游；下一步与后续回合正常 | **定时兜底只能更新库，不得向运行中的会话推送**；推送只在回合边界或刷新工具内发生 |
| S3 | 连接期凭据已失效（`oauth:false`） | `failed`；错误文本取自最后一次传输尝试（先 StreamableHTTP 后 SSE），不稳定 | 连接期失效不能靠错误文本识别，只能靠平台预检 |
| S3 | 同上 | 该服务的工具不在模型的工具列表里（`NO-TOOL`） | 模型无从识别，只能靠平台兜底 |
| S3 | 失效后运行时推送 | 状态转 `connected`，下一回合工具可用 | — |
| S3b | 连接期失效、默认挂 OAuth 处理器 | 显示为 `needs_auth`（像是需要 OAuth 登录） | 托管凭据的服务写入 `oauth: false` |
| S4 | 只改工作区 `opencode.json` 再 `POST /mcp/:name/connect` | 仍是旧 headers（配置按目录缓存） | 生效必须走 `POST /mcp`（add）运行时推送 |
| S4 | 之后再 `POST /instance/dispose` | 重建读到新文件，恢复连接 | 改写文件是为了 dispose/重启后的持久性，两步都要做 |
| S5 | 推送过一次之后再 connect | 用的是运行时配置而非文件 | 永远以「文件 + 推送」成对更新，不单独依赖 connect |

## 用到的 OpenCode 端点

- `GET /mcp?directory=<工作区>`：`{<服务名>: {status, error?}}`
- `POST /mcp?directory=<工作区>`，body `{name, config}`：运行时写入配置并**立即连接**，
  替换该服务的客户端（旧客户端被关闭）
- `POST /mcp/:name/connect?directory=`、`POST /instance/dispose?directory=`

## 排障

- OC 起不来：看沙箱 `oc-data/opencode/log/opencode.log`。
- 回合不结束：stub 是否存活；`llm-requests.jsonl` 最后一条的 `action`。
