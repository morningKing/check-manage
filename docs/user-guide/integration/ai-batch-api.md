# AI 批任务对外 API

## 1. 概述

这套接口把「AI 批任务」（详见 `docs/user-guide/ai/`）能力开放给外部系统：提交一批文件 + 一段 prompt，平台为**每个文件**开一个隔离的 AI 会话去处理，你之后轮询批任务状态，处理完成后一次性取回每个文件各自的处理结果。

典型场景：外部系统有一堆文档/表格需要 AI 逐个分析或改写，不想接入 OpenCode，也不想在界面上手工创建批任务。

**Base URL：**

```
http://<host>:<port>/api/v1/ai-batches
```

生产环境经 `proxy.py` 反向代理，端口为 `8080`（即 `http://<host>:8080/api/v1/ai-batches`）。

> 后端蓝图内部注册在 `/v1/ai-batches`（不带 `/api` 前缀），是因为 `proxy.py` / Vite 的公网契约统一是「`/api/X` → 后端 `/X`」，会自动剥掉 `/api`。**外部调用方一律使用带 `/api` 前缀的路径**，即本文档给出的 `/api/v1/ai-batches/...`。

**数据格式：** 除上传接口是 `multipart/form-data` 外，其余接口请求体/响应体均为 `application/json`。

**认证方式：** 通过 `X-API-Key` 请求头传递 API Key，与 [open-api.md](./open-api.md) 的数据集合接口共用同一套密钥体系和请求头。

**与 open-api.md 的关系：** `/api/v1` 这个 Base Path 下同时挂了两类接口——[open-api.md](./open-api.md) 描述的数据集合读写接口，以及本文档描述的 AI 批任务接口（`/api/v1/ai-batches/*`）。两者共用 API Key 鉴权机制，但**权限维度不同**：数据集合接口按「页面是否开放 API 访问」授权；AI 批任务接口按「密钥是否绑定用户」授权（见下一节），且所有批任务严格按创建它的密钥隔离。

**不想按"每个文件拆一个子会话"的模型来？** 批任务的每个文件各自开一个隔离的 AI 会话（也允许 0 文件先建"空批壳"、之后用 append 填充）；如果你的场景是"一句 prompt + 可选几份文档，要一个综合答案"（文档不需要分开处理），见 [ai-session-api.md](./ai-session-api.md)（`/api/v1/ai-sessions/*`）——跟批任务共用同一套执行引擎、`agents`/`models` 发现端点，甚至共用同一个 `/uploads` 上传接口暂存文件，只是所有文件进同一个 AI 会话、不拆分子任务，整体更轻量。

---

## 2. 前提：密钥必须绑定用户（新建密钥）

AI 批任务会以某个用户的身份运行 AI 会话、占用其额度、把任务记录关联到该用户。因此密钥必须**绑定创建者**（`owner_user_id`）才能调用这套接口。

⚠️ **本功能上线前创建的存量密钥没有绑定关系**（`owner_user_id` 为空），拿它们调用任何一个 `/api/v1/ai-batches/*` 接口都会返回：

```json
{ "error": "该密钥未绑定用户，请在密钥管理中重新创建" }
```

HTTP 状态码为 `403`。**解决办法：去密钥管理页重新创建一个新密钥**（新建的密钥会自动绑定当前登录用户），旧密钥无法通过编辑补上绑定关系。

新建路径：管理员登录系统 → **设置中心 → 集成对接 → Open API** → 「创建 API Key」。新建的密钥同时可用于本文档的批任务接口和 `open-api.md` 的数据集合接口。

### 2.1 在 AI 会话里创建批任务、再用 API 管理（2026-12-05）

AI 助手的 MCP 工具 `batch_create` 支持在创建时绑定一把**当前用户名下的启用中密钥**：

- 参数 `api_key_id`：密钥 id（Open API 列表里可见）；
- 或 `api_key_name`：按名称唯一匹配（同名多条会报错，建议用 id）。

绑定后，该批任务即进入这把密钥的 API 作用域，外部系统可以直接用同一把密钥调用本文档的
`GET /api/v1/ai-batches/{batchId}`、`/results`、`/cancel`、`/append`、`DELETE` 等接口；
未绑定时创建的批任务只在平台界面/会话内可见，对外 API 查不到（严格按密钥隔离，换一把密钥也是 404）。

对话示例：

> 「把 uploads 里这两个文件交给 AI 批量分析，批任务名 XXX，并绑定 API 密钥『生产密钥』，我们外部系统要轮询结果。」

AI 会先 `read_upload` 列文件、确认 prompt，再 `batch_create(..., api_key_name="生产密钥")`，
返回里包含 `apiKeyId` 与可直接调用的 `GET /api/v1/ai-batches/{batchId}` 提示。

> 注意：绑定的密钥必须属于发起会话的用户；绑定别人的密钥会被后端拒绝（403）。

---

## 3. 完整流程（可直接复制运行）

```bash
API_KEY="cm_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"   # 换成密钥管理页新建的密钥
BASE_URL="http://localhost:8080/api/v1/ai-batches"

# 1. 上传文件（一次可传多个，字段名固定为 files）
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -F "files=@./report1.pdf" \
  -F "files=@./report2.docx" \
  "$BASE_URL/uploads" | tee /tmp/upload.json | jq

# 响应形如：
# {
#   "files": [
#     { "name": "report1.pdf",  "path": "batch-staging/<userId>/<uploadId>/report1.pdf" },
#     { "name": "report2.docx", "path": "batch-staging/<userId>/<uploadId>/report2.docx" }
#   ]
# }
# path 是不透明字符串，原样透传给下一步即可，不要自行拼接或修改。

# 2. 用上一步返回的 files 数组创建批任务
FILES=$(jq -c '.files' /tmp/upload.json)
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"name\":\"季度报告分析\",\"prompt\":\"请总结每份文档的核心结论，并列出风险点。\",\"files\":$FILES}" \
  "$BASE_URL" | tee /tmp/create.json | jq

# 响应形如：{ "batchId": "b1c2...", "status": "pending", "total": 2 }
BATCH_ID=$(jq -r '.batchId' /tmp/create.json)

# 3. 轮询状态直到进入终态（completed / partial / failed）
while true; do
  STATUS=$(curl -s -H "X-API-Key: $API_KEY" "$BASE_URL/$BATCH_ID" | jq -r '.status')
  echo "当前状态: $STATUS"
  case "$STATUS" in
    completed|partial|failed) break ;;
  esac
  sleep 10
done

# 4. 取回每个文件的处理结果
curl -s -H "X-API-Key: $API_KEY" "$BASE_URL/$BATCH_ID/results" | jq

# 5. （可选）获取某个子会话的完整对话历史
curl -s -H "X-API-Key: $API_KEY" \
  "$BASE_URL/$BATCH_ID/sessions/report1.pdf/messages" | jq

# 6. （可选）列出并下载某个子会话的产出文件
curl -s -H "X-API-Key: $API_KEY" \
  "$BASE_URL/$BATCH_ID/sessions/report1.pdf/files" | jq

curl -s -H "X-API-Key: $API_KEY" \
  "$BASE_URL/$BATCH_ID/sessions/report1.pdf/files/download-all" \
  -o session-report1.zip

# 7. （可选）在已完成的子会话上继续对话
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "请进一步分析风险因素，给出具体的改进建议。"}' \
  "$BASE_URL/$BATCH_ID/sessions/report1.pdf/continue" | jq
```

没有 SSE 推送，默认**只能轮询**；如果创建批任务时提供了 `callbackUrl`（见 4.2b），批任务进入终态时会额外收到一次 HTTP 回调通知，可以不轮询、等回调即可。轮询场景下建议间隔 5~15 秒，进入 `completed`/`partial`/`failed` 任一终态后停止轮询并调用 `/results`。调用频繁时请配合条件请求（`If-None-Match`）并了解缓存带来的时效约定，见 4.4a。

---

## 4. 端点参考

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/v1/ai-batches/agents` | 列出可用的 AI agent（创建批任务时可指定） |
| GET | `/api/v1/ai-batches/models` | 列出可用的 LLM 模型（创建批任务时可指定） |
| GET | `/api/v1/ai-batches/skills` | 列出可用的全局 skill（创建批任务 prompt 可引用） |
| POST | `/api/v1/ai-batches/uploads` | 上传文件到暂存区，拿到创建批任务要用的 `files` 数组 |
| POST | `/api/v1/ai-batches` | 创建批任务（每个文件对应一个子任务/AI 会话） |
| PATCH | `/api/v1/ai-batches/{batchId}` | 修改批任务的 agent/model/回调配置（整体替换，见 4.2a） |
| GET | `/api/v1/ai-batches` | 分页列出本密钥创建的所有批任务 |
| GET | `/api/v1/ai-batches/{batchId}` | 查询单个批任务的状态与进度 |
| GET | `/api/v1/ai-batches/{batchId}/results` | 取回每个文件的处理结果 |
| DELETE | `/api/v1/ai-batches/{batchId}` | 删除批任务（不可逆） |
| POST | `/api/v1/ai-batches/{batchId}/cancel` | 请求取消批任务（尚未开始的子任务直接标记取消，正在运行的会被中止） |
| POST | `/api/v1/ai-batches/{batchId}/retry-failed` | 把批任务中失败的子任务重置为待处理，交由后台重跑 |
| POST | `/api/v1/ai-batches/{batchId}/append` | 向已有批任务追加文件（任何状态都可追加） |
| POST | `/api/v1/ai-batches/{batchId}/sessions/{childId}/reexecute` | 重新执行单个子会话（清掉历史，从头开始） |
| GET | `/api/v1/ai-batches/{batchId}/file-records` | 获取每个子会话被自动记录的新增/修改文件 |
| POST | `/api/v1/ai-batches/{batchId}/import` | 把子会话工作区里被记录过的文件按需导入系统 data_files |
| GET | `/api/v1/ai-batches/{batchId}/sessions/{childId}/messages` | 获取子会话的完整对话历史（含工具调用） |
| GET | `/api/v1/ai-batches/{batchId}/sessions/{childId}/files` | 实时扫描子会话工作区，返回当前文件列表 |
| GET | `/api/v1/ai-batches/{batchId}/sessions/{childId}/files/download?path=...` | 下载子会话工作区中的单个文件 |
| GET | `/api/v1/ai-batches/{batchId}/sessions/{childId}/files/download-all` | 打包下载子会话所有新增/修改文件（ZIP） |
| POST | `/api/v1/ai-batches/{batchId}/sessions/{childId}/continue` | 在已完成/失败的子会话上继续对话（保留历史，可带附件） |
| POST | `/api/v1/ai-batches/{batchId}/sessions/{childId}/takeover-link` | 签发人工接管链接（公开接管页，短时令牌，见 4.17） |
| POST | `/api/v1/ai-batches/{batchId}/sessions/{childId}/takeover-link/revoke` | 吊销接管链接（按签发响应中的 `tokenId`，见 4.18） |
| POST | `/api/v1/ai-batches/{batchId}/pause` | 暂停整批排队/运行中的子任务（**2026-09-23 新增**） |
| POST | `/api/v1/ai-batches/{batchId}/resume` | 继续执行已暂停/已中断的批任务（**2026-09-23 新增**） |
| POST | `/api/v1/ai-batches/{batchId}/sessions/{childId}/cancel` | 取消单个子会话（**2026-09-23 新增**） |
| POST | `/api/v1/ai-batches/{batchId}/commands` | 通用命令入口，要求 `Idempotency-Key`（**2026-09-23 新增**） |
| GET | `/api/v1/ai-batches/{batchId}/commands/{commandId}` | 查询命令状态（**2026-09-23 新增**） |
| GET | `/api/v1/ai-batches/{batchId}/events` | 批任务事件增量读取（`afterSeq`，**2026-09-23 新增**） |

以上全部接口都要求请求头携带 `X-API-Key`，且密钥必须已绑定用户（见第 2 节），否则返回 401/403。

**路径参数说明**

| 参数 | 说明 | 如何获取 |
|------|------|---------|
| `batchId` | 批任务 ID | 创建批任务时（4.2）响应中的 `batchId` 字段，或列出批任务（4.3）响应中每个条目的 `batchId` |
| `childId` | 子会话标识 | 三种寻址等价（**2026-09-23 起新增第三种**）：`/results`（4.5）与 `/file-records`（4.9）响应中的 `childId`（不透明子会话 ID，推荐——同名文件不再有歧义）、`name`（文件名）、`seq`（序号，`childId` 为纯数字时按序号匹配）。例如 `/results` 返回 `"childId": "99e…", "name": "report1.pdf"`，则 `/sessions/99e…/messages`、`/sessions/report1.pdf/messages`、`/sessions/1/messages` 定位同一个子会话 |

---

### 4.0a 列出可用 Agent

```
GET /api/v1/ai-batches/agents
```

列出可用的 AI agent，供创建批任务时 `agent` 参数参考。只返回 `primary` 类型的 agent（可用于批任务），过滤掉内部 agent。

**响应 — 200**

```json
{
  "agents": [
    { "name": "build", "description": "Full tool access, governed by user/session permission config." },
    { "name": "plan", "description": "Read-only design mode." }
  ],
  "default": "build"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `agents[].name` | string | agent 名称，可直接作为创建批任务时的 `agent` 参数 |
| `agents[].description` | string | agent 描述 |
| `default` | string \| null | 推荐的默认 agent（通常为 `build`） |

**示例**

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/agents" | jq
```

**错误响应**：502（OpenCode 不可用）。

---

### 4.0b 列出可用模型

```
GET /api/v1/ai-batches/models
```

列出可用的 LLM 模型，供创建批任务时 `model` 参数参考。只返回已连接的 provider 下的模型。

**响应 — 200**

```json
{
  "models": [
    { "id": "openai/gpt-4", "label": "OpenAI / GPT-4", "providerID": "openai", "modelID": "gpt-4" },
    { "id": "openai/gpt-3.5-turbo", "label": "OpenAI / GPT-3.5 Turbo", "providerID": "openai", "modelID": "gpt-3.5-turbo" }
  ],
  "default": "openai/gpt-4"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `models[].id` | string | 模型 ID（`<providerID>/<modelID>` 格式），可直接作为创建批任务时的 `model` 参数 |
| `models[].label` | string | 显示名称 |
| `models[].providerID` | string | provider ID |
| `models[].modelID` | string | 模型 ID |
| `default` | string | 服务端配置的默认模型 |

**示例**

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/models" | jq
```

**错误响应**：502（OpenCode 不可用）。

---

### 4.0c 列出可用 Skill

```
GET /api/v1/ai-batches/skills
```

列出平台已启用的全局 skill，供批任务 prompt 里引用（如「用 xx skill 处理」）。只返回 `enabled` 的 skill。

**响应 — 200**

```json
{
  "skills": [
    { "name": "scheme-review", "description": "方案审核" }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `skills[].name` | string | skill 名称，可在 prompt 中引用 |
| `skills[].description` | string \| null | skill 描述 |

**示例**

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/skills" | jq
```

---

### 4.1 上传文件

```
POST /api/v1/ai-batches/uploads
X-API-Key: cm_xxx
Content-Type: multipart/form-data

files = <文件1>   # 必填，字段名固定为 files，可重复出现以一次上传多个
```

**响应 — 201**

```json
{
  "files": [
    { "name": "report1.pdf", "path": "batch-staging/u-123/a1b2c3d4e5f6g7h8/report1.pdf" }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `files[].name` | string | 经过安全化处理后的文件名（做过特殊字符清理） |
| `files[].path` | string | 不透明的暂存路径，创建批任务时原样传回，不要自行修改；服务端会校验它确实落在本密钥属主的暂存目录下 |

**限制**：单文件最大 20 MB；单次请求所有文件累计最大 100 MB（按上传顺序累加，一旦超限当次请求整体失败，已写入磁盘的部分文件也不会被返回）。另有一道前置门：整个请求体（含 multipart 编码开销）超过 101 MB 时直接返回 **413**，服务端不会解析请求体——所以请自行按 100 MB 分批上传，不要指望超大请求被逐个文件地检查。

**暂存文件的清理规则**（请完整读完再设计集成流程）：

- 暂存目录保留 **24 小时**，按目录的最后修改时间计算，**不看它是否已经被某个批任务引用**。创建批任务时文件不会被搬走——真正的复制发生在后台开始执行该子任务的那一刻。所以「上传 → 24 小时后才创建批任务」和「创建了批任务但 24 小时内一直没轮到执行」这两种情况，暂存文件都可能已经被清掉。前者会在创建时被拦下（返回 400，见 4.2）；后者会让对应子任务执行失败（`failed`，`error` 说明输入文件已不存在）。**结论：拿到 `path` 后尽快创建批任务，不要把 `path` 存起来隔天再用。**
- 清理由下一次调用 `/uploads` 顺带触发，不需要额外操作，也没有独立的定时任务。
- ⚠️ 清理是**按用户维度扫描整个暂存目录**的。API 密钥的暂存空间和该密钥所属用户在**界面上**创建批任务时用的暂存空间是同一棵目录树，因此一次 API 上传触发的清理，也会删掉该用户在界面上传了超过 24 小时、还没拿去创建批任务的暂存文件（反之亦然）。

---

### 4.2 创建批任务

```
POST /api/v1/ai-batches
X-API-Key: cm_xxx
Content-Type: application/json
```

**请求体**

```json
{
  "name": "季度报告分析",
  "prompt": "请总结每份文档的核心结论，并列出风险点。",
  "files": [
    { "name": "report1.pdf", "path": "batch-staging/u-123/a1b2c3d4e5f6g7h8/report1.pdf" }
  ],
  "agent": "",
  "model": "",
  "callbackUrl": "",
  "callbackSecret": ""
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `name` | string | 是 | 批任务名称 |
| `prompt` | string | 是 | 下发给每个文件对应 AI 会话的处理指令，最长 20000 字符 |
| `files` | array | 否 | 上一步 `/uploads` 返回的 `files` 数组（或其子集），每项需含 `name` 与 `path`；单批累计最多 50 个。**允许留空/不传**——先建一个"空批壳"，之后用 `/append`（4.8）填充文件 |
| `agent` | string | 否 | 指定 OpenCode agent 名称；留空/不传使用系统默认 |
| `model` | string | 否 | 指定模型（`<providerID>/<modelID>` 格式）；留空/不传使用系统默认 |
| `callbackUrl` | string | 否 | 批任务进入终态时接收 HMAC 签名回调通知的 URL（必须 `http://` 或 `https://` 开头）；留空/不传则不发回调，只能轮询。见 4.2b |
| `callbackSecret` | string | 否 | 用于计算回调签名的密钥；留空则回调仍会发送，但签名用空字符串计算（不建议在公网环境这样用） |
| `actionChecks` | array | 否 | 动作门禁期望清单（每项是一个核对要求，子任务终态时逐条核对，不达标该子任务标记 failed 并写明缺失项）。字段见 11.5，编写指南见 [AI 动作门禁与执行前审批](../ai/action-gate.md) |

> **`gateRetry`（门禁不过时自动修正）不在创建接口上**：创建请求体里的 `gateRetry` 会被忽略；需要开启时用 `PATCH /{batchId}`（4.2a）设置。

**响应 — 201**

```json
{ "batchId": "b1c2d3e4-...", "status": "pending", "total": 2 }
```

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `name` 或 `prompt` 缺失；`prompt` 超过 20000 字符；`files` 不是数组或超过 50 个；某个文件项缺 `name`/`path`；`files[].path` 未通过合法性校验（不属于本密钥所属用户、包含 `..`、格式不对等）；`files[].path` 指向的文件**已过期或不存在**（错误信息形如「文件「xxx.pdf」已过期或不存在，请重新调用 /uploads 上传后再创建批任务」）；`callbackUrl` 非空但不是 `http://`/`https://` 开头 |
| 413 | 请求体超过 1 MB（本接口是 JSON，正常调用远小于此） |

> `files[].path` 必须是调用 `/uploads` 拿到的路径，且必须落在**本密钥所属用户**的暂存目录下。别的用户的路径、或手工构造/篡改的路径（含 `..` 穿越），一律按非法路径拒绝（400），不会读到别人的文件。
>
> ⚠️ 注意这条校验的粒度是**用户**，不是密钥：同一个用户名下的多把密钥共享同一个暂存空间，用密钥 B 上传得到的 `path`，可以用密钥 A 来创建批任务。跨用户才会被拒绝。详见第 8 节。
>
> 服务端还会检查该路径对应的文件**当前是否真的存在**（不只是格式合法），因此超过 24 小时被清理掉的暂存路径会在这一步直接 400，而不是留下一个注定跑空的批任务。

---

### 4.2a 修改批任务配置

```
PATCH /api/v1/ai-batches/{batchId}
X-API-Key: cm_xxx
Content-Type: application/json
```

**请求体**（字段：`agent`/`model`/`callbackUrl`/`callbackSecret`，以及 `gateRetry`——布尔，开启后动作门禁核对不过的子任务会带缺失明细在原会话上定向修复续跑一次，修复后仍不过才落 failed；均可选）

```json
{ "agent": "build", "model": "", "callbackUrl": "https://example.com/hook", "callbackSecret": "s3cret" }
```

**响应 — 200**（字段同 4.4 查询批任务详情）

⚠️ **这是整体替换，不是局部 patch**：请求体里省略的字段会被清空为默认值（空字符串同样视为清空），不是「只改你传的那几个字段、其余保持原样」。所以每次调用都要把想保留的配置**一起**带上——只传 `agent` 而不重传 `callbackUrl`，会把已经配置好的回调清掉。修改在下一次 worker 拾取该批任务时生效（`retry-failed`/`reexecute`/`continue`/待执行中的子任务），不会影响已经在跑或已完成的子任务。

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `callbackUrl` 非空但不是 `http://`/`https://` 开头 |
| 404 | `batchId` 不存在，或不是用这把密钥创建的 |

---

### 4.2b 完成回调（Webhook）

创建/修改批任务时设置了 `callbackUrl`，批任务进入终态（`completed`/`partial`/`failed`）时会收到一次 HTTP POST 通知，不必再轮询 `GET /{batchId}`。

**触发时机**：每次批任务的状态**收敛为终态**都会触发一次——包括 `retry-failed`/`append`/`continue` 把已终态的批任务重新拉回 `running` 后，再次跑到终态的情况。也就是说同一个 `batchId` 的完成回调可能收到不止一次，请按 `payload.status` 处理，不要假设只会收到一次。

**请求**

```
POST <callbackUrl>
Content-Type: application/json
X-Webhook-Timestamp: 1755400000
X-Webhook-Signature: <hex>
X-Webhook-Event: ai_batch_completed
```

```json
{
  "event": "ai_batch_completed",
  "batchId": "b1c2d3e4-...",
  "status": "completed",
  "total": 2,
  "done": 2,
  "failed": 0
}
```

**签名校验**：`X-Webhook-Signature` = `HMAC-SHA256(secret, "{X-Webhook-Timestamp}.{原始请求体字节}")`（用创建/修改批任务时提供的 `callbackSecret`）。接收端应以相同算法重新计算并比对，确认请求确实来自本系统、payload 未被篡改：

```python
import hmac, hashlib
expected = hmac.new(secret.encode(), f"{timestamp}.{raw_body}".encode(), hashlib.sha256).hexdigest()
assert hmac.compare_digest(expected, signature_header)
```

**超时与重试**：回调请求 30 秒超时，失败（网络错误或非 2xx 响应）重试 3 次，每次间隔 1 秒；全部失败也**不会**让批任务本身的状态回滚或标记异常——回调是通知，不是批任务生命周期的一部分。若始终没收到回调，请照旧回退到轮询 `GET /{batchId}`。

**不设 `callbackUrl` 的批任务**：完全不受影响，行为与之前一样只能轮询。

---

### 4.3 列出批任务

```
GET /api/v1/ai-batches?page=1&pageSize=20
```

| 查询参数 | 类型 | 默认值 | 说明 |
|----------|------|--------|------|
| page | integer | 1 | 页码，从 1 开始 |
| pageSize | integer | 20 | 每页条数，最大 100（超过按 100 处理） |

**响应 — 200**

```json
{
  "items": [
    {
      "batchId": "b1c2d3e4-...",
      "name": "季度报告分析",
      "status": "running",
      "total": 2,
      "done": 1,
      "failed": 0,
      "agent": null,
      "model": null,
      "callbackUrl": null,
      "createdAt": "2026-08-10T03:20:00.000Z",
      "completedAt": null,
      "usage": null,
      "generation": 1,
      "queueWaitMs": 1200,
      "runningMs": 45000,
      "lastProgressAt": "2026-08-10T03:21:10.000Z",
      "queueAheadCount": null,
      "paused": false,
      "children": []
    }
  ],
  "total": 1
}
```

只会返回**用当前这把密钥创建**的批任务（见第 8 节「隔离说明」）。`usage` 字段说明见 4.4；`generation` 之后为增量扩展字段（说明同 4.4）。

---

### 4.4 查询批任务详情

```
GET /api/v1/ai-batches/{batchId}
```

**响应 — 200**（字段同 4.3 `items` 数组元素）

```json
{
  "batchId": "b1c2d3e4-...",
  "name": "季度报告分析",
  "status": "completed",
  "total": 2,
  "done": 2,
  "failed": 0,
  "agent": null,
  "model": null,
  "callbackUrl": null,
  "createdAt": "2026-08-10T03:20:00.000Z",
  "completedAt": "2026-08-10T03:24:00.000Z",
  "usage": { "durationMs": 45230, "tokensInput": 12800, "tokensOutput": 640, "cost": 0.0312 },
  "generation": 1,
  "queueWaitMs": 1200,
  "runningMs": 240000,
  "lastProgressAt": "2026-08-10T03:23:50.000Z",
  "queueAheadCount": null,
  "paused": false,
  "children": [
    {
      "childId": "99e4…",
      "seq": 0,
      "name": "report1.pdf",
      "status": "completed",
      "attempt": 1,
      "retryCount": 0,
      "retryable": false,
      "lastProgressAt": "2026-08-10T03:22:30.000Z",
      "queueAheadCount": null,
      "error": { "code": null, "message": null, "retryable": false }
    }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `usage` | object \| null | 批任务下全部子任务的用量汇总，任一子任务还没有可用数据时（比如批任务仍是 `pending`）为 `null`。`durationMs`/`tokensOutput`/`cost` 是各子任务对应值的**累加**；`tokensInput` 也是累加（不同子任务是各自独立的 AI 会话上下文，互不共享，因此不做"取最大值"的去重）。数据来源于各子任务底层 AI 会话的执行记录，仅供成本核算参考，不是精确计费依据 |
| `generation` | integer | 该批任务的当前执行代数（子会话执行 generation 的最大值 +1 口径；重跑/恢复会推进代数） |
| `queueWaitMs` | integer \| null | 首个子任务进入 `running` 距创建的等待毫秒数 |
| `runningMs` | integer \| null | 首个子任务进入 `running` 起、至今（未终态）或至终态的毫秒数 |
| `lastProgressAt` | string \| null | 最新一次子任务活动时间（ISO 8601），判断"这批还在不在动"比 `status` 更直接 |
| `queueAheadCount` | integer \| null | **只在批任务 `status='pending'` 时有值**：以批内最早的 pending 子任务计，前面还有多少个当前可被 worker 认领的 pending 任务（0=下一个即被认领）。与 worker 认领顺序同口径：批任务优先级高→低、同优先级创建时间 FIFO、批内按 `batch_seq`；只统计可被认领的 pending 子任务（排除已取消/暂停标记、已达并发上限或预算封锁的批次），不包含正在运行的任务；非 pending 或计算失败时为 `null`。列表与详情同一字段 |
| `paused` | boolean | 批任务是否处于整批暂停（见 4.6a 之后的 pause/resume，11.1） |
| `eventCursor` | integer \| null | 事件流游标提示（配合 11.4 `/events` 的 `afterSeq` 使用） |
| `children` | array | 每个子任务的结构化进度行：`childId`（不透明 id，可作 `/sessions/{childId}` 寻址）、`seq`、`name`、`status`、`attempt`（第几次尝试，从 1 起）、`retryCount`、`retryable`（是否仍可重试）、`lastProgressAt`、`queueAheadCount`（该子任务级排队人数，仅 `status='pending'` 时为整数，见下）、`error`（`code`/`message`/`retryable`，`code=GATE_INCONCLUSIVE` 表示门禁无法确证）。增量字段为 best-effort，任何失败返回空数组，不影响主契约字段 |
| `children[].queueAheadCount` | integer \| null | **子任务级**排队人数：仅该子任务 `status='pending'` 时非 null，表示按 worker 认领顺序排在该子任务前面、当前可被认领的 pending 任务（子会话）数；0=下一个即被认领。同批内后续子任务会把前面的同批 pending 子任务计入（例如批内第一个 pending 为 N，则下一个 pending 通常为 N+1）；非 pending（running/completed/failed/cancelled 等）或该 pending 已被取消/暂停标记/批次被并发或预算封锁时为 `null`。计算口径与顶层 `queueAheadCount` 一致（见 utils/batch_queue.py） |

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 404 | `batchId` 不存在，**或存在但不是用这把密钥创建的**（不区分这两种情况，均返回 404，防止探测他人批任务是否存在） |

---

### 4.4a 条件请求与响应缓存（高频轮询必读）

`GET /api/v1/ai-batches`（4.3）与 `GET /api/v1/ai-batches/{batchId}`（4.4）是给外部系统**高频轮询**用的，服务端对这两个接口做了缓冲，调用方需要了解由此带来的「时效」约定。

**条件请求（ETag / 304）**

两个接口的 200 响应都带 `ETag`（弱标记）、`Cache-Control: private, no-cache`、`Vary: X-API-Key`。把上一次拿到的 `ETag` 放进 `If-None-Match` 再请求，内容没变时服务端回 **304 Not Modified**（无响应体），调用方继续用本地副本：

```bash
# 第一次：保存响应头与响应体
curl -s -D headers.txt -o detail.json -H "X-API-Key: $API_KEY" "$BASE_URL/$BATCH_ID"
ETAG=$(grep -i '^etag:' headers.txt | awk '{print $2}' | tr -d '\r')

# 之后每次：内容没变回 304，变了回 200 + 新响应体
curl -s -o detail.json -w '%{http_code}\n' \
  -H "X-API-Key: $API_KEY" -H "If-None-Match: $ETAG" "$BASE_URL/$BATCH_ID"
```

304 省的是带宽和解析，**本身不会让服务端少查库**。另外 `runningMs` 这类字段每次重算都会变，所以运行中的批次基本拿不到 304，304 主要发生在已终态的批次上。

**响应缓存与时效**

| 变化来源 | 对外接口多久可见 |
|----------|------------------|
| 用**同一把密钥**通过本接口做的任何写操作（创建 / 取消 / 重试 / 追加 / 继续 / 修改配置…） | **立即**（写请求会清掉该密钥名下的缓存） |
| 后台执行推进（子任务开始、完成、自动重试…） | 最多约 3 秒 |
| 在平台界面上对批次做的操作（重试 / 重新执行 / 取消 / 删除子任务…） | 运行中的批次最多约 3 秒；**已终态**的批次立即（续用前会复核批次状态与子任务汇总） |
| 在 AI 会话里创建并绑定本密钥的批次（见 2.1） | 出现在列表里最多约 3 秒 |
| 已终态批次上不改状态的旁路变化（门禁重算、迟到的用量统计） | 最多约 30 秒 |

已终态的批次在 3 秒窗口过期后不会整段重算：服务端用两条小查询复核「批次状态 / 计数 / 完成时间 + 子任务汇总」，没变就继续回上次的响应。上表最后一行是这个复核看不到的变化，由 30 秒上限兜底。批任务进入终态后请用 `/results` 取结果并停止轮询。

响应头 `X-Cache: HIT | MISS` 标出本次是否取自缓存，排查轮询压力时可以直接看这个头。

**相关环境变量**（写在 `server/.env`，改后重启后端生效）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `OPENAPI_CACHE_TTL_SECONDS` | `3` | 列表 / 详情响应的缓存窗口（秒）。`0` = 关闭缓存与 ETag |
| `OPENAPI_CACHE_TERMINAL_TTL_SECONDS` | `30` | 已终态批次「复核后续用」的上限（秒）。`0` = 关闭，窗口过期后一律重算 |
| `API_KEY_CACHE_TTL_SECONDS` | `3` | 鉴权时密钥信息的缓存窗口（秒）。停用 / 删除密钥由管理端即时失效、不受此值影响；它只决定「属主角色被修改」这类旁路变更的可见延迟。`0` = 关闭 |
| `API_KEY_LAST_USED_WRITE_SECONDS` | `300` | 密钥「最近使用时间」的真实写库间隔（秒）。持续使用的密钥，管理页显示的时间最多滞后一个间隔 |

---

### 4.5 取回处理结果

```
GET /api/v1/ai-batches/{batchId}/results
```

**响应 — 200**

```json
{
  "batchId": "b1c2d3e4-...",
  "status": "completed",
  "results": [
    { "name": "report1.pdf",  "status": "completed", "output": "……AI 的完整回复文本……", "error": null,
      "usage": { "durationMs": 22110, "tokensInput": 6400, "tokensOutput": 320, "cost": 0.0156 },
      "queueAheadCount": null },
    { "name": "report2.docx", "status": "failed",     "output": null, "error": "OpenCode 会话超时", "usage": null,
      "queueAheadCount": null }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `status` | string | 批任务整体状态，取值同第 5 节 |
| `results[].name` | string | 文件名，取自创建时传入的 `files[].path` 的最后一段（即 `/uploads` 落盘时用的安全化文件名）。**不是**创建时传入的 `files[].name`——如果你传的 `name` 和 `path` 的文件名部分不一致，这里返回的是后者 |
| `results[].status` | string | 该文件对应子任务的状态：`pending` / `running` / `completed` / `failed` / `cancelled` |
| `results[].output` | string \| null | AI 处理结果的完整文本；**该子任务 `status` 不是 `completed` 时恒为 `null`**（服务端按状态设门：执行中的半截文本、以及跑到一半超时失败的残留文本，都不会被返回） |
| `results[].error` | string \| null | 失败原因；非 `failed`/`cancelled` 状态恒为 `null`（`cancelled` 时是固定的"已被调用方取消"说明） |
| `results[].usage` | object \| null | 该子任务自己的用量，字段同 4.4 的 `usage`（单子任务口径，不做累加）；还没有可用数据时为 `null` |
| `results[].queueAheadCount` | integer \| null | 该子任务级排队人数，口径同 `children[].queueAheadCount`：仅 `results[].status='pending'` 时为整数（前面还有多少个当前可被认领的 pending 任务），其余状态或不可认领时为 `null` |

`results` 数组按创建时 `files` 的顺序返回，可与请求时的顺序一一对应。批任务未到终态时也能调用本接口，只是部分/全部 `output` 仍是 `null`。

**错误响应**：与 4.4 相同（404 不区分不存在/无权限）。

---

### 4.6 删除批任务

```
DELETE /api/v1/ai-batches/{batchId}?stop=true|false
```

**⚠️ 2026-09-23 起为破坏性变更（stop-first 语义）**：非终态批任务不再允许直接删除——此前直接删除会让运行中的 AI 回合继续执行并把结果写向已删除的任务（幽灵执行）。

| 场景 | 行为 |
|------|------|
| 终态批次（`completed`/`partial`/`failed`） | 直接清理工作区并删除，`200 {"deleted": true}` |
| 非终态、未带 `stop=true` | `409`，错误 `code: BATCH_NOT_TERMINAL`，**不产生任何副作用** |
| 非终态、`stop=true` | 先取消整批 → 有界等待（10 秒）运行中子任务收敛 → 收敛后清理删除，`200 {"deleted": true}`；等待超时则 `409`，错误 `code: BATCH_DRAIN_TIMEOUT`（可重试），**任务与工作区保留** |

**响应 — 200**

```json
{ "deleted": true }
```

**⚠️ 不可逆**：删除会清理该批任务下每个子任务的 AI 会话工作区，并删除数据库记录（含全部处理结果）。删除前如果还需要结果，请先调用 4.5 取回。

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 404 | `batchId` 不存在或不属于本密钥 |
| 409（`BATCH_NOT_TERMINAL`） | 非终态批次未带 `stop=true` |
| 409（`BATCH_DRAIN_TIMEOUT`，可重试） | `stop=true` 等待运行中子任务停止超时（任务保留） |

---

### 4.6a 取消批任务

```
POST /api/v1/ai-batches/{batchId}/cancel
```

请求取消该批任务下所有还没结束的子任务（`pending` 或 `running`）。**协作式取消，不是立即生效**：

- 还在排队（`pending`）的子任务，会在后台下一轮调度时直接标记为 `cancelled`，从未真正开始，不消耗任何 AI 调用；
- 正在执行（`running`）的子任务，后台会在下一次轮询时（通常几秒内）中止其底层 AI 会话，随后标记为 `cancelled`——调用本接口后仍需按 4.4/4.5 轮询，才能确认取消已经生效。

被取消的子任务在批任务的 `failed` 计数里体现（与真正失败的子任务合并计数），但其自身 `status` 字段忠实记录为 `cancelled`（而不是 `failed`），便于区分"主动取消"和"真的报错"。已取消的子任务允许后续用 4.15（继续对话）或 4.16（重新执行）重新拉起。

**响应 — 200**（字段同 4.4）

```json
{
  "batchId": "b1c2d3e4-...",
  "name": "季度报告分析",
  "status": "running",
  "total": 2, "done": 0, "failed": 1,
  "agent": null, "model": null, "callbackUrl": null,
  "createdAt": "2026-08-10T03:20:00.000Z", "completedAt": null,
  "usage": null
}
```

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 404 | `batchId` 不存在或不属于本密钥 |
| 409 | 批任务已处于终态（`completed`/`partial`/`failed`），没有可取消的子任务 |

---

### 4.7 重试失败的子任务

```
POST /api/v1/ai-batches/{batchId}/retry-failed
```

把该批任务中状态为 `failed` 的子任务重置为 `pending`，交由后台重新处理（保留原有 prompt/agent/model 配置）。

**语义与「重新执行单个子会话」（4.9）一致——全新一轮**：重置前会清空并重建每个被重置子会话的工作区（用户输入文件保留，上一轮产出/残留文件全部清除），并清空其历史对话、子代理记录、工具调用账本与上一轮的会话状态。重跑后的结果只包含新一轮的产出，不会被上一轮残留污染。任何一个子会话的工作区重置失败时，本次请求整体失败（500），不会出现「一半重置、一半保留」的中间态。

**响应 — 200**

```json
{ "retried": 1 }
```

`retried` 是本次实际重置的子任务数量；如果批任务处于终态但没有任何失败的子任务，返回 `{"retried": 0}`（这不是错误）。

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 404 | `batchId` 不存在或不属于本密钥 |
| 409 | 批任务当前处于 `pending`/`running`（非终态），此时不允许重试 |
| 500 | 某个子会话的工作区重置失败（整批放弃，未做任何重置；可重试调用） |

只有批任务处于终态（`completed` / `partial` / `failed`）才允许调用本接口。

---

### 4.8 向已有批任务追加文件

```
POST /api/v1/ai-batches/{batchId}/append
Content-Type: application/json
```

给一个已经存在的批任务再加几个文件，沿用它原有的 `prompt` / `agent` / `model`。适合「同一批处理任务的输入是陆续到齐的」这种场景 —— 不用为后到的文件另建一个批任务、也就不用在自己这边把多个 `batchId` 拼回一组。

**与 `retry-failed` 不同，本接口不要求批任务处于终态**：`pending` / `running` / `completed` / `partial` / `failed` 任何状态都可以追加。

**请求体**

```json
{
  "files": [
    { "name": "report-03.pdf", "path": "batch-staging/<userId>/<uploadId>/report-03.pdf" }
  ]
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `files` | array | 是 | 先调 `/uploads` 拿到的 `files` 数组（或其子集），每项需含 `name` 与 `path`；单次最多 50 个 |

**响应 — 200**

```json
{ "batchId": "b-1", "status": "running", "total": 6, "appended": 1 }
```

| 字段 | 说明 |
|------|------|
| `total` | 追加**之后**批任务的文件总数 |
| `appended` | 本次追加的文件数 |
| `status` | 追加后的批任务状态，必然回到非终态（见下） |

**追加后发生了什么**

- 新子任务以 `pending` 入队，`batch_seq` 从当前最大值往后续，后台 worker 会自动开始处理，无需再做任何调用；
- 批任务的 `total` 增加，状态**从终态回到 `running`**（或 `pending`，取决于是否已有子任务开始跑）；
- **已完成的子任务不受影响**，不会重跑，它们的结果仍留在 `/results` 里；
- 因此调用 `/results` 时你会同时看到旧的 `completed` 子任务和新的 `pending` 子任务。

> ⚠️ 如果你的集成代码用「批任务进入终态」作为整批处理完成的信号，注意追加会让它**退出终态**。在你自己追加之后，需要重新开始轮询等待新的终态。

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `files` 为空、单次超过 50 个、缺少 `name`/`path`、路径不属于本密钥属主、文件已过期或不存在、或追加后超过单批 50 个文件的上限 |
| 404 | `batchId` 不存在或不属于本密钥 |

**示例**

```bash
# 1) 先把新到的文件传到暂存区
curl -X POST http://localhost:8080/api/v1/ai-batches/uploads \
  -H "X-API-Key: $API_KEY" \
  -F "files=@./report-03.pdf"

# 2) 用返回的 path 追加到已有批任务
curl -X POST http://localhost:8080/api/v1/ai-batches/b-1/append \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"files":[{"name":"report-03.pdf","path":"batch-staging/<userId>/<uploadId>/report-03.pdf"}]}'
```

---

### 4.9 获取子会话文件记录

```
GET /api/v1/ai-batches/{batchId}/file-records
```

获取每个子会话工作区中被自动记录的新增/修改文件。这些记录由系统在扫描会话变更文件时自动维护，即使文件后来被还原或删除，记录仍然保留。

**响应 — 200**

```json
{
  "batchId": "b1c2d3e4-...",
  "status": "completed",
  "results": [
    {
      "name": "report1.pdf",
      "seq": 1,
      "status": "completed",
      "files": [
        {
          "path": "output/analysis.md",
          "status": "added",
          "dataFileId": null,
          "firstSeenAt": "2026-08-10T03:22:00.000Z",
          "lastSeenAt": "2026-08-10T03:24:00.000Z"
        }
      ]
    }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `batchId` | string | 批任务 ID |
| `status` | string | 批任务整体状态 |
| `results[].name` | string | 子会话对应的文件名（取自 `batch_input_file` 的 basename） |
| `results[].seq` | integer | 子会话的稳定序号 |
| `results[].status` | string | 子会话状态：`pending` / `running` / `completed` / `failed` |
| `results[].files[].path` | string | 工作区中的相对路径 |
| `results[].files[].status` | string | 文件状态：`added` / `modified` |
| `results[].files[].dataFileId` | string \| null | 如果已导入到系统 `data_files`，这里返回文件 ID |
| `results[].files[].firstSeenAt` | string \| null | 首次发现时间（ISO 8601） |
| `results[].files[].lastSeenAt` | string \| null | 最近一次扫描时间（ISO 8601） |

**错误响应**：与 4.4 相同（404）。

---

### 4.10 导入子会话文件到系统

```
POST /api/v1/ai-batches/{batchId}/import
Content-Type: application/json
```

把子会话工作区里被自动记录过的文件按需导入系统 `data_files`，返回文件 ID。只有被自动记录过的路径才能导入（白名单机制），防止借导入端点把工作区里任意文件搬进系统。

**请求体**

```json
{
  "name": "report1.pdf",
  "paths": ["output/analysis.md", "data/results.csv"]
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `name` | string | 否 | 通过文件名定位子会话（与 `seq` 二选一） |
| `seq` | integer | 否 | 通过序号定位子会话（与 `name` 二选一） |
| `paths` | array | 是 | 要导入的文件路径列表（工作区相对路径），单次最多 100 个 |

**响应 — 200**

```json
{
  "batchId": "b1c2d3e4-...",
  "name": "report1.pdf",
  "seq": 1,
  "results": [
    {
      "path": "output/analysis.md",
      "status": "imported",
      "file": {
        "id": "df-abc123",
        "name": "analysis.md",
        "size": 1234,
        "mimeType": "text/markdown",
        "url": "/api/data-files/df-abc123/download"
      }
    },
    {
      "path": "data/results.csv",
      "status": "existing",
      "file": {
        "id": "df-def456",
        "name": "results.csv",
        "size": 5678,
        "mimeType": "text/csv",
        "url": "/api/data-files/df-def456/download"
      }
    }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `results[].path` | string | 导入的文件路径 |
| `results[].status` | string | `imported`（新导入）/ `existing`（已存在，返回原 ID） |
| `results[].file` | object | 文件元数据，结构与 `/uploads` 响应一致 |
| `results[].error` | string \| null | 如果导入失败，这里返回错误信息 |
| `results[].code` | string \| null | 错误码：`NOT_RECORDED`（不在记录中）/ `BAD_PATH`（路径无效）/ `FILE_MISSING`（文件已不存在）/ `TOO_LARGE`（文件过大）/ `IMPORT_FAILED`（导入失败） |

**幂等性**：已导入过的文件再次导入会返回 `existing` 状态和原文件 ID，不会重复入库。

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `paths` 缺失或为空数组；单次超过 100 个路径；`name` 和 `seq` 都未提供；子会话没有工作区 |
| 404 | `batchId` 不存在或不属于本密钥；通过 `name` 或 `seq` 找不到对应的子会话 |

**示例**

```bash
# 1) 查看批任务的文件记录
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/file-records" | jq

# 2) 导入第一个子会话的两个文件到系统
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"seq": 1, "paths": ["output/analysis.md", "data/results.csv"]}' \
  "http://localhost:8080/api/v1/ai-batches/b-1/import" | jq
```

---

### 4.11 获取子会话对话历史

```
GET /api/v1/ai-batches/{batchId}/sessions/{childId}/messages
```

获取某个子会话的完整对话历史，包括用户消息、assistant 回复和工具调用。

**子会话定位**：`childId` 用于指定操作哪个子会话。获取方式：先调用 `/results`（4.5），响应中每个条目的 `name` 和 `seq` 就是 `childId`。`childId` 为纯数字时按序号（`seq`）匹配，否则按文件名（`name`）匹配——例如 `report1.pdf` 和 `1` 定位的是同一个子会话。

**响应 — 200**

```json
{
  "batchId": "b1c2d3e4-...",
  "child": { "name": "report1.pdf", "seq": 1, "status": "completed" },
  "messages": [
    {
      "id": "msg-001",
      "role": "user",
      "content": [{ "type": "text", "text": "请总结这份报告..." }],
      "createdAt": "2026-08-10T03:20:00.000Z"
    },
    {
      "id": "msg-002",
      "role": "assistant",
      "content": [
        { "type": "text", "text": "报告核心结论如下..." },
        { "type": "tool_use", "id": "tu-1", "name": "read", "input": { "path": "uploads/report1.pdf" } }
      ],
      "createdAt": "2026-08-10T03:21:00.000Z"
    }
  ],
  "total": 12,
  "truncated": false
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `child.name` | string | 子会话文件名 |
| `child.seq` | integer | 子会话序号 |
| `child.status` | string | 子会话状态 |
| `messages[].id` | string | 消息 ID |
| `messages[].role` | string | `user` / `assistant` |
| `messages[].content` | array | 内容片段数组 |
| `messages[].createdAt` | string | ISO 8601 时间戳 |
| `total` | integer | 消息总数 |
| `truncated` | boolean | 是否被截断（上限 500 条） |

**`content` 数组的 `type` 取值**：

| type | 字段 | 说明 |
|------|------|------|
| `text` | `text` | 文本内容 |
| `tool_use` | `id`, `name`, `input` | 工具调用（`input` 为 JSON 对象） |

**示例**

```bash
# 按文件名定位
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/messages" | jq

# 按序号定位
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/1/messages" | jq
```

**错误响应**：404（批任务不存在/不属于本密钥，或子会话未找到）。

---

### 4.12 获取子会话文件列表

```
GET /api/v1/ai-batches/{batchId}/sessions/{childId}/files
```

实时扫描子会话工作区，返回当前存在的文件列表（非变更记录）。`childId` 的获取和匹配规则见 4.11。

**响应 — 200**

```json
{
  "batchId": "b1c2d3e4-...",
  "child": { "name": "report1.pdf", "seq": 1, "status": "completed" },
  "files": [
    {
      "name": "report1.pdf",
      "path": "uploads/report1.pdf",
      "dir": "uploads",
      "size": 102400,
      "modifiedAt": "2026-08-10T03:20:00.000Z"
    },
    {
      "name": "analysis.md",
      "path": "output/analysis.md",
      "dir": "outputs",
      "size": 5120,
      "modifiedAt": "2026-08-10T03:23:00.000Z"
    }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `files[].name` | string | 文件名 |
| `files[].path` | string | 工作区相对路径（用于 `/files/download` 的 `path` 参数） |
| `files[].dir` | string | 分类：`uploads` / `outputs` / `workspace` |
| `files[].size` | integer | 字节数 |
| `files[].modifiedAt` | string \| null | 最后修改时间 |

**示例**

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/files" | jq
```

**错误响应**：404（同上）。

---

### 4.13 下载子会话单个文件

```
GET /api/v1/ai-batches/{batchId}/sessions/{childId}/files/download?path=output/analysis.md
```

下载子会话工作区中的单个文件。`childId` 的获取和匹配规则见 4.11。`path` 参数来自 4.12 响应的 `files[].path`。

**查询参数**

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `path` | string | 是 | 工作区相对路径 |

**响应 — 200**：文件流（`Content-Disposition: attachment`）。

**示例**

```bash
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/files/download?path=output/analysis.md" \
  -o analysis.md
```

**错误响应**：400（路径非法）、404（批任务/子会话不存在，或文件不存在）。

---

### 4.14 打包下载子会话产出文件

```
GET /api/v1/ai-batches/{batchId}/sessions/{childId}/files/download-all
```

将子会话工作区中所有**新增和修改**的文件打包为 ZIP 下载。`childId` 的获取和匹配规则见 4.11。筛选依据是系统自动记录的文件变更（`/file-records` 同源），只包含 `added` 和 `modified` 状态的文件。

**查询参数**

| 参数 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `include` | string | 否 | `added,modified` | 筛选文件状态，逗号分隔。可选值：`added`、`modified` |

**响应 — 200**：ZIP 文件流。

```
Content-Type: application/zip
Content-Disposition: attachment; filename="report1.zip"
```

ZIP 内部目录结构：
```
report1/
  output/
    analysis.md
  data/
    results.csv
```

- 根目录名为子会话文件名（去掉扩展名，截断至 50 字符）
- 保持文件在工作区中的相对路径结构
- 不存在的文件自动跳过（不报错）
- 单文件超过 50 MB 自动跳过

**示例**

```bash
# 下载所有新增/修改文件
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/files/download-all" \
  -o session-report1.zip

# 只下载新增文件
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/files/download-all?include=added" \
  -o session-report1.zip
```

**错误响应**：404（批任务/子会话不存在）。

---

### 4.15 在子会话上继续对话

```
POST /api/v1/ai-batches/{batchId}/sessions/{childId}/continue
Content-Type: application/json
```

在已完成、失败或已取消的子会话上追加一轮对话，**保留历史上下文**。`childId` 的获取和匹配规则见 4.11。AI 会看到之前的完整对话历史，然后根据新的 prompt 继续工作。

**请求体**

```json
{
  "prompt": "请进一步分析风险因素，给出具体的改进建议。",
  "files": [
    { "name": "增量数据.csv", "path": "batch-staging/u-1/a1b2c3d4e5f6/增量数据.csv" }
  ]
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `prompt` | string | 是 | 追加的提示词，最长 20000 字符 |
| `files` | array | 否 | 本轮附件，`[{"name","path"}]`，`path` 为 4.1 上传接口返回的暂存路径。省略 = 纯文本续跑（行为与旧版一致） |

**关于 `files`（2026-11-20 新增）**：

- 形态与创建批任务的 `files` 完全一致：先调 `POST /uploads` 暂存（4.1），把返回的 `name`/`path` 原样传进来
- 执行前服务端把文件**复制**进该子会话**既有工作区**的 `uploads/` 目录，并在提示词前告知 AI 文件位置（AI 会读到 `uploads/<文件名>`）
- 暂存区保留 24 小时；请求时文件已被清理会返回 400，重新上传后再次调用即可
- 同名文件会覆盖工作区 `uploads/` 里的旧文件（含首轮输入文件），如需保留请换文件名
- **接管页 / 内部继续对话接口不支持附件**——`files` 仅 Open API continue 端点提供

**响应 — 202**

```json
{
  "batchId": "b1c2d3e4-...",
  "child": { "name": "report1.pdf", "seq": 1 },
  "status": "running"
}
```

**与 `retry-failed` / `reexecute` 的区别**：

| 操作 | 历史消息 | AI 会话 | prompt |
|------|---------|---------|--------|
| `retry-failed` | 保留（仅 failed 子任务） | **新建** | 原始 prompt |
| `reexecute` | **删除** | **新建** | 原始 prompt |
| **`continue`** | **保留** | **复用** | **新 prompt（可带附件）** |

**追加后发生了什么**：

- 子会话状态从终态回到 `pending`，由后台 worker 异步执行
- AI 能看到之前的完整对话历史，根据新 prompt 继续工作
- 本轮附件（如传）复制进工作区 `uploads/` 后，新消息追加到已有对话末尾
- 批任务整体状态会从终态回到 `running`，需要重新轮询

**示例**

```bash
# 1) 上传本轮附件（可选）
curl -s -X POST -H "X-API-Key: $API_KEY" \
  -F "files=@./增量数据.csv" \
  "http://localhost:8080/api/v1/ai-batches/uploads" | jq
# → {"files": [{"name": "增量数据.csv", "path": "batch-staging/.../增量数据.csv"}]}

# 2) 在已完成的子会话上继续对话（带附件）
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "请进一步分析风险因素，给出具体的改进建议。", "files": [{"name": "增量数据.csv", "path": "batch-staging/.../增量数据.csv"}]}' \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/continue" | jq

# 3) 轮询等待完成（复用现有 /results 或 /messages 端点）
curl -s -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/messages" | jq
```

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `prompt` 缺失或超过 20000 字符；`files` 不是非空数组、单次超过单批文件数上限、暂存路径不属于本密钥，或文件已过期/不存在（需重新 `/uploads`） |
| 404 | 批任务不存在/不属于本密钥，或子会话未找到 |
| 409 | 子会话不在终态（`pending` / `running`） |

---

### 4.16 重新执行单个子会话

```
POST /api/v1/ai-batches/{batchId}/sessions/{childId}/reexecute
```

重新执行单个子会话：**删除旧对话、新建 AI 会话、用批任务原始 prompt 从头重跑**。`childId` 的获取和匹配规则见 4.11。

**与 `retry-failed` / `continue` 的区别**：

| 操作 | 历史消息 | AI 会话 | prompt | 适用范围 |
|------|---------|---------|--------|---------|
| `retry-failed` | 保留（仅 failed） | **新建** | 原始 | 仅 failed 子任务 |
| `continue` | **保留** | **复用** | **新 prompt** | completed / failed / cancelled |
| **`reexecute`** | **删除** | **新建** | **原始** | completed / failed / cancelled |

**响应 — 200**

```json
{
  "batchId": "b1c2d3e4-...",
  "child": { "name": "report1.pdf", "seq": 0 },
  "status": "running"
}
```

**示例**

```bash
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/reexecute" | jq
```

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 404 | 批任务不存在/不属于本密钥，或子会话未找到 |
| 409 | 子会话不在终态（`pending` / `running`） |

---

### 4.17 签发人工接管链接

```
POST /api/v1/ai-batches/{batchId}/sessions/{childId}/takeover-link
```

为一个子会话签发**人工接管链接**：短时令牌 + 公开接管页路径（`/takeover/session`，免登录），把链接发给外部人员即可让其在浏览器中查看对话历史并人工介入（发消息续跑、中断任务）。令牌只存 SHA-256 哈希，绑定「签发密钥所属用户 + 本批 + 本子会话」三元组，换批换人皆不可用。

**请求体（可选）**

```json
{ "ttlHours": 48, "mode": "readonly" }
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `ttlHours` | integer | 否 | 链接有效期（小时）。不传用部署级默认（`TAKEOVER_TTL_DEFAULT_HOURS`），上限 `TAKEOVER_TTL_MAX_HOURS` |
| `mode` | string | 否 | `full`（默认，可发消息/中断）或 `readonly`（**只读**——访客仅可查看会话与大纲，发送/中断被服务端 403 冻结） |

**响应 — 201**

```json
{
  "token": "tk_3xKq9f2mA7vBwLd0pRtYs8nC1hJe5uGoZiXaMqWbNvE",
  "tokenId": "tkt_pQ7rS2tU4vW6xY8zA0bC1dE",
  "path": "/takeover/session?t=tk_3xKq9f2mA7vBwLd0pRtYs8nC1hJe5uGoZiXaMqWbNvE",
  "mode": "full",
  "expiresAt": "2026-11-24T12:00:00+00:00"
}
```

| 字段 | 说明 |
|------|------|
| `token` | 页面令牌（`tk_` 前缀）——即凭证，只走私密渠道发送 |
| `tokenId` | **吊销句柄**（`tkt_` 前缀）——吊销端点按它定位令牌，请保存（**2026-11-23 起签发响应回传**；此前只能查库获取） |
| `path` | 接管页相对路径，完整 URL = 部署站点根地址 + `path` |
| `mode` | 回显签发模式，供转发时附说明（如"此链接为只读"） |
| `expiresAt` | 过期时间 |

**示例**

```bash
curl -s -X POST \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"ttlHours": 48, "mode": "readonly"}' \
  "http://localhost:8080/api/v1/ai-batches/b-1/sessions/report1.pdf/takeover-link" | jq
# → 拼完整链接发给外部人员：{站点根地址}{path}
```

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `ttlHours` 不是整数；`mode` 不是 `full`/`readonly` |
| 404 | 批任务不存在/不属于本密钥，或子会话未找到 |

接管页本身的功能范围（对话历史/大纲/发送/中断/只读冻结）见[接管模式手册](../ai/batch-takeover.md)。

---

### 4.18 吊销接管链接

```
POST /api/v1/ai-batches/{batchId}/sessions/{childId}/takeover-link/revoke
```

吊销已签发的接管链接，链接立即失效。三元组（签发密钥所属用户 + 本批 + 本子会话）全匹配才生效，拿别人的 `tokenId` 一律 404。

**请求体**

```json
{ "tokenId": "tkt_pQ7rS2tU4vW6xY8zA0bC1dE" }
```

**响应 — 200**

```json
{ "revoked": true }
```

**错误响应**

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400 | `tokenId` 缺失 |
| 404 | 批任务/子会话未找到，或 `tokenId` 与三元组不匹配 |

---

## 5. 状态说明

### 5.1 批任务状态（`status`）

| 状态 | 含义 |
|------|------|
| `pending` | 已创建，子任务尚未开始处理（全部子任务都还是 `pending`） |
| `running` | 至少一个子任务已开始处理，尚未全部结束 |
| `completed` | 全部子任务都成功完成 |
| `partial` | 全部子任务已结束，但有成功也有失败（部分完成） |
| `failed` | 全部子任务都失败 |

`completed` / `partial` / `failed` 均为终态，不会**自行**再变化。但有五个接口会主动把批任务从终态拉回非终态，调用它们之后需要重新轮询：

- `cancel`：把还没结束的子任务标记为取消（该子任务计入 `failed` 计数，见 4.6a）；
- `retry-failed`：把失败的子任务打回 `pending`；
- `append`：追加新文件（新子任务以 `pending` 入队）；
- `continue`：在某个子会话上继续对话（该子任务回到 `pending`）；
- `reexecute`：重新执行某个子会话（该子任务回到 `pending`，历史清空）。

### 5.2 子任务状态（`results[].status`）

| 状态 | 含义 |
|------|------|
| `pending` | 排队中，尚未分配到 AI 会话 |
| `running` | AI 正在处理该文件 |
| `completed` | 处理成功，`output` 已可用 |
| `failed` | 处理失败，`error` 说明原因 |
| `cancelled` | 调用方通过 4.6a 主动取消，`error` 为固定说明文案 |

子任务没有 `partial` 状态——`partial` 只出现在批任务整体状态上。批任务的 `failed` 计数把 `failed` 与 `cancelled` 两种子任务合并统计，但子任务自身的 `status` 字段保留区分。

---

## 6. 限制

| 项目 | 上限 |
|------|------|
| 单批文件数 | 50 个 |
| 单个文件大小 | 20 MB |
| 单次上传（`/uploads`）总大小 | 100 MB |
| `prompt` 长度 | 20000 字符 |
| 列表分页 `pageSize` | 100（超过按 100 处理，不报错） |
| `/uploads` 单次请求体 | 101 MB（含 multipart 编码开销，超出直接 413，不解析请求体） |
| 其余接口（JSON）单次请求体 | 1 MB（超出直接 413） |
| 暂存文件保留时间 | 24 小时（按目录最后修改时间算，与是否已创建批任务无关，详见 4.1） |
| `/import` 单次路径数 | 100 个（超出返回 400） |
| 文件记录保留时间 | 无限期（但依赖会话存在，会话删除时记录级联删除） |
| 完成回调超时/重试 | 30 秒超时，失败重试 3 次，每次间隔 1 秒（见 4.2b） |

---

## 7. 错误码

### 7.1 统一错误格式

```json
{ "error": "错误描述信息", "code": "INVALID_ARGUMENT" }
```

> 与 `open-api.md` 描述的数据集合接口不同，本套接口的 `error` 文案为**中文**。`code` 是机器可判别的错误类型，取值见下表；`error` 字符串本身可能随文案措辞调整，程序化判断请优先使用 `code`。未预期的服务端异常会返回 `code: "INTERNAL_ERROR"`（HTTP 500），恒为 JSON，不会是 HTML 错误页。

### 7.2 错误码汇总

| HTTP 状态码 | `code` | 触发条件 |
|-------------|--------|---------|
| 401 | — | 请求头缺少 `X-API-Key`（`Missing API key`）/ 密钥不存在（`Invalid API key`）/ 密钥已停用（`API key has been revoked`）。这三种由更底层的鉴权网关统一处理，不带 `code` 字段 |
| 403 | `FORBIDDEN` | 密钥未绑定用户（存量密钥），见第 2 节 |
| 400 | `INVALID_ARGUMENT` | 上传：未提供文件 / 单文件超 20 MB / 累计超 100 MB（另有一条「文件名无效」是代码里的防御性兜底判断，正常调用不会触发，见下方说明）。创建/修改配置：`name`/`prompt` 缺失（仅创建）、`prompt` 超长、`files` 超过 50 个/字段缺失、`files[].path` 未通过归属校验、`files[].path` 指向的文件已过期或不存在、`callbackUrl` 非空但不是 `http://`/`https://` 开头。列表：`page`/`pageSize` 不是整数。追加：`files` 为空/单次超过 50 个/字段缺失、`files[].path` 未通过归属校验或指向的文件已过期不存在、追加后总数超过单批 50 个的上限 |
| 404 | `NOT_FOUND` | `batchId` 不存在，或存在但不属于本密钥（不泄漏存在性，一律 404 不用 403） |
| 409 | `CONFLICT` | 对处于非终态（`pending`/`running`）的批任务调用 `retry-failed`；对处于非终态的子会话调用 `continue`；对已处于终态的批任务调用 `cancel`（见 4.6a） |
| 411 | `INVALID_ARGUMENT` | 请求使用了分块传输（`Transfer-Encoding: chunked`）、没有 `Content-Length`；本套接口要求请求体带 `Content-Length` |
| 413 | `PAYLOAD_TOO_LARGE` | 请求体超过上限（`/uploads` 为 101 MB，其余 JSON 接口为 1 MB）。这道门在**读取/解析请求体之前**就生效（反向代理与应用层各有一道），因此超大请求不会等到读完文件才报错；服务端会连同 `Connection: close` 一起返回并关闭连接，客户端若仍在发送请求体，可能会看到连接被关闭——请以收到的 413 响应为准，不要重试整包上传，先分批到 100 MB 以内 |
| 502 | `UPSTREAM_UNAVAILABLE` | `/agents`/`/models` 调用时底层 OpenCode 服务不可达 |
| 500 | `INTERNAL_ERROR` | 未预期的服务端异常 |

> **关于「文件名无效」**：服务端对上传的原始文件名做安全化处理（去除路径、控制字符、非法字符等）后再落盘；该净化逻辑保证总能产出一个非空的文件名（无可用字符时回落为随机名），因此这条 400 在正常调用下不会触发，只是代码里保留的一处防御性兜底判断，这里列出仅为完整对应错误码。

---

## 8. 隔离说明

⚠️ **两件事的隔离粒度不同，别混为一谈：**

| 对象 | 隔离粒度 | 含义 |
|------|---------|------|
| **批任务**（列表/详情/结果/删除/重试） | **密钥** | 每把密钥只能看到、动到它自己创建的批任务 |
| **暂存文件**（`/uploads` 返回的 `path`） | **用户** | 同一用户名下的多把密钥共享同一个暂存空间，可互相使用对方上传的 `path` |

⚠️ 另外，批任务的密钥隔离是「密钥与密钥之间」的，**不是「API 与界面（UI）之间」**。请仔细阅读下面第二点再做安全假设。

- **批任务：密钥与密钥之间严格隔离**：每把 API Key 只能看到、查询、重试、删除**它自己创建的**批任务；用另一把密钥（哪怕同一个用户名下新建的另一把）调用同样接口，看到的列表也不会包含对方的批任务，查/删/重试对方的 `batchId` 一律返回 404。这层隔离由 `api_key_id` 字段实现，只在走本 API 时生效。
- **同一用户的界面会话对该用户名下所有批任务拥有完整读写权限，与批任务的创建来源（API 还是界面手工创建）无关**：API 创建批任务时，记录会落到该密钥绑定的用户名下；界面侧的批任务列表/操作按钮是按登录用户判断权限的，不区分这批任务是不是自己在界面上点出来的。也就是说，只要能登录这个密钥所绑定的账号，就可以在 AI 助手侧边栏里看到这个批任务，并对它做**完整操作**——查看完整对话、编辑 agent/model、追加文件、重试失败、单条子任务重新执行、乃至整批删除，跟界面里手工创建的批任务没有任何区别。
  - 反过来，界面手工创建的批任务（没有关联密钥）对本 API 不可见——这条方向的隔离是成立的，但只有这一个方向。
  - **实践含义**：这套 API **不提供**"防止批任务被账号所有者本人在界面上动到"这种保护；它防的是"别的密钥/别的账号看不到、动不到"。如果业务上要求 API 创建的批任务不能被界面用户随意删除/重试，需要在密钥绑定的账号权限、或调用方自己的流程上做额外约束，本 API 层面没有这个边界。
- **暂存文件：按用户隔离，不按密钥隔离**。上传接口 `/uploads` 返回的 `files[].path` 绑定的是**密钥所属的用户**（路径形如 `batch-staging/<userId>/<uploadId>/<文件名>`），创建批任务时校验的也是「该路径是否落在本密钥所属用户的暂存目录下」。因此：
  - **跨用户会被拒绝**：拿另一个用户名下密钥上传得到的 `path`（或手工构造别人 userId 的路径、用 `..` 往上跳）来创建批任务，一律 400，读不到别人的文件。
  - **同一用户名下的多把密钥共享暂存空间**：用密钥 B 调 `/uploads` 拿到的 `path`，可以用密钥 A 来创建批任务，**不会**被拒绝。如果你打算「给合作方一把密钥、给内部系统另一把密钥，两边上传的文件互不可见」，**这个假设不成立**——只要两把密钥绑的是同一个用户就做不到。需要这种隔离时，请把两把密钥绑定到**不同的用户**（即用不同账号分别创建密钥）。
  - 同理，第 4.1 节提到的 24 小时暂存清理也是按用户维度扫全目录的，会波及同一用户在界面上传的暂存文件。

---

## 9. 注意事项

1. **异步处理，默认仅支持轮询**：创建批任务后立即返回 `pending`，没有 SSE 推送。集成方需要自行定时轮询 `GET /{batchId}`，直到 `status` 进入终态（`completed`/`partial`/`failed`）再调用 `/results` 一次性取回全部结果。如果不想轮询，创建/修改批任务时提供 `callbackUrl` 可以改为等待完成回调（见 4.2b）——但回调本身是 best-effort（超时/网络故障会重试 3 次后放弃，不会反过来影响批任务状态），所以生产环境建议回调 + 兜底轮询两者都留着，不要只依赖回调。
2. **只有 `completed` 的子任务才有 `output`**：`results[].status` 不是 `completed` 时（`pending`/`running`/`failed`），`results[].output` 一律是 `null`——服务端按状态设门，执行中产生的半截文本、以及跑到一半超时失败留下的残留文本都不会返回。所以不要在轮询未结束时把 `null` 当成"处理结果为空"；也不要指望从 `failed` 的子任务里捞出部分输出，失败的子任务请用 `retry-failed` 重跑。
3. **删除不可逆**：`DELETE /{batchId}` 会清理 AI 会话工作区并删库，无法恢复；确需保留结果的场景，删除前先调 `/results`。
4. **暂存文件有效期 24 小时**：`/uploads` 返回的 `path` 请尽快用于创建批任务，不要存起来隔天再用。超过 24 小时的暂存文件会被清理，此时创建批任务会因文件不存在被 400 拒绝；如果批任务已创建但排队超过 24 小时才轮到执行，对应子任务会因输入文件已被清理而 `failed`。清理规则的完整说明见 4.1。
5. **`retry-failed` 只重置失败的子任务**：不会重跑已成功的子任务，也不会修改批任务的 prompt/agent/model；如需更换 prompt 重新处理，需要重新走一遍上传 + 创建流程。
6. **`append` 会让批任务退出终态**：追加的新子任务以 `pending` 入队，批任务状态从 `completed`/`partial`/`failed` 回到 `running`。如果你的集成代码把「进入终态」当作整批完成的信号，追加之后要重新开始轮询。已完成的子任务不会被重跑，追加沿用批任务原有的 prompt/agent/model——**追加不能换 prompt**，需要换就新建一个批任务。
7. **文件记录是自动维护的**：`/file-records` 返回的文件列表由系统在扫描会话变更文件时自动记录，不需要手动创建。记录会持久化保存，即使文件后来被还原或删除，记录仍然保留。但记录依赖于会话存在，会话删除时记录会级联删除。
8. **导入是幂等的**：`/import` 端点支持幂等导入，已导入过的文件再次导入会返回 `existing` 状态和原文件 ID，不会重复入库。只有被自动记录过的路径才能导入（白名单机制），防止借导入端点把工作区里任意文件搬进系统。
9. **导入文件大小限制**：导入的文件大小受系统 `data_files` 的限制（单文件 20 MB），超过限制会返回 `TOO_LARGE` 错误。
10. **`continue` 会让子会话和批任务退出终态**：`continue` 将目标子会话从终态（`completed`/`failed`）拉回 `pending`，批任务整体状态也随之回到 `running`。如果你的集成代码把「进入终态」当作整批完成的信号，`continue` 之后要重新开始轮询。其他已完成的子会话不受影响。
11. **`continue` 保留历史上下文**：与 `retry-failed`（新建会话、用原始 prompt 重跑）不同，`continue` 复用原有的 AI 会话，AI 能看到之前的完整对话历史。适合「结果基本满意但需要补充」的场景，不适合「结果完全错误需要推倒重来」的场景——后者请用 `retry-failed`。
12. **`continue` 的附件同样受暂存 24 小时约束**：`files` 里的 `path` 与创建批任务共用同一暂存区（4.1），请求时文件已被清理会 400；即使请求成功，若排队超过 24 小时才轮到执行，本轮会落 `failed`（error 说明附件已过期），重新 `/uploads` + 再次 `continue` 即可。附件会复制进子会话既有工作区的 `uploads/`，同名覆盖旧文件。
13. **`download-all` 基于变更记录**：`/files/download-all` 打包的文件来源是系统自动记录的变更文件（与 `/file-records` 同源），不是工作区的实时扫描。如果 AI 产出的文件没有被 git 追踪到（极少见），可能不会出现在 ZIP 中。此时可用 `/files`（实时扫描）+ `/files/download`（逐个下载）作为备选。
14. **对话历史有上限**：`/messages` 最多返回 500 条消息（按时间倒序截断后反转为正序）。对于大多数场景足够，超长 agent 运行可能被截断，响应中 `truncated: true` 会告知。
15. **`PATCH` 是整体替换，不是局部 patch**：省略的字段会被清空为默认值，不是「保持原样」。只传 `agent` 而不重传已经配置好的 `callbackUrl`/`callbackSecret`，会把回调配置一并清空——每次 `PATCH` 都要把想保留的字段一起带上。详见 4.2a。
16. **完成回调可能不止一次**：`retry-failed`/`append`/`continue` 都可能让一个已终态的批任务重新变回 `running`，之后再次跑到终态时会再收到一次回调。按 `payload.status` 处理，不要假设 `callbackUrl` 对同一个 `batchId` 只会被调用一次。
17. **列表 / 详情带短暂缓存，但写后读是一致的**：这两个查询接口支持条件请求（`If-None-Match` → 304），并有约 3 秒的响应缓存。用同一把密钥做完任何写操作后立刻查询，读到的一定是新状态；后台执行推进最多滞后约 3 秒，已终态批次上个别不改状态的旁路变化最多滞后约 30 秒。完整的时效约定与开关见 4.4a。

---

## 10. 常见问题

**Q: 用之前创建的旧密钥调用一直返回 403，什么原因？**

本功能上线前创建的密钥没有绑定用户，去密钥管理页新建一个密钥即可，详见第 2 节。

**Q: 能不能像 open-api.md 里的数据集合接口一样按 `collection` 过滤批任务？**

不能。批任务只按创建它的密钥隔离，列表接口（4.3）没有额外的过滤参数。

**Q: 批任务一直卡在 `running` 不结束怎么办？**

先确认没有子任务卡在 `pending`（说明后台worker尚未处理到）；如果长时间无进展，可联系管理员在系统侧核实 AI 会话是否异常。批任务本身没有超时自动失败的机制暴露给外部 API。

**Q: 除了轮询，有没有办法在批任务完成时主动收到通知？**

有。创建批任务（4.2）或事后 `PATCH`（4.2a）时设置 `callbackUrl`，批任务进入终态时会收到一次 HMAC 签名的 HTTP 回调，详见 4.2b。回调是尽力而为（失败重试 3 次后放弃、不影响批任务本身状态），建议同时保留轮询作为兜底。

**Q: `retry-failed` 返回 `{"retried": 0}` 算错误吗？**

不算。这表示批任务已是终态但没有失败的子任务可重试（例如已经 `completed`），HTTP 状态码仍是 200。

**Q: 能不能一次创建批任务时传入还没上传过的文件？**

不能。`files[].path` 必须来自 `/uploads` 的返回值（且必须属于本密钥所属用户），不能自行编造路径；服务端还会检查该文件当前确实存在。

**Q: 我们给合作方和内部系统各发了一把密钥（同一个账号创建的），两边上传的文件互相看得到吗？**

看得到。暂存文件是按**用户**隔离的，同一账号名下的多把密钥共享同一个暂存空间，一把密钥上传的 `path` 另一把可以直接拿去创建批任务。需要真正隔离时请用**不同账号**分别创建密钥。批任务本身仍是按密钥隔离的（互相看不到），详见第 8 节。

**Q: 通过 API 创建的批任务，登录界面的账号本人能不能看到、能不能删？**

能看到，也能删——而且能重试、能改 agent/model、能追加文件、能重新执行单条子任务，权限和界面手工创建的批任务完全一样。批任务的密钥隔离只挡「别的密钥/别的账号」，挡不住「密钥所绑定账号本人在界面上的操作」，详见第 8 节。

**Q: `/file-records` 返回的文件列表是实时的吗？**

不是实时的。文件记录是在系统扫描会话变更文件时自动维护的，记录的是历史出现过的文件，即使文件后来被还原或删除，记录仍然保留。如果需要查看当前工作区的实时文件状态，请使用 `/results` 端点。

**Q: `/import` 端点能导入任意文件吗？**

不能。只有被系统自动记录过的文件才能导入（白名单机制），这是为了防止借导入端点把工作区里任意文件搬进系统。如果尝试导入未记录的文件，会返回 `NOT_RECORDED` 错误。

**Q: 导入的文件存储在哪里？**

导入的文件存储在系统的 `data_files` 中，可以通过 `/api/data-files/{fileId}/download` 端点下载。文件 ID 在导入响应中返回。

**Q: 文件记录会占用额外的存储空间吗？**

文件记录只存储文件路径和元数据，不存储文件内容本身，因此占用的存储空间很小。文件内容仍然存储在会话工作区中，直到会话被删除。

**Q: 如果批任务被删除，文件记录会怎样？**

批任务删除时，会话工作区会被清理，但文件记录本身不会立即删除。文件记录依赖于会话存在，如果会话被删除，文件记录会级联删除。但批任务删除不会直接删除文件记录，除非批任务删除导致会话被删除。

**Q: `childId` 怎么填？**

`childId` 是子会话的标识，有两种等价的填写方式：文件名或序号。先调用 `/results`（4.5），响应中每个条目的 `name` 字段（如 `report1.pdf`）和 `seq` 字段（如 `1`）都可以作为 `childId`。例如 `/sessions/report1.pdf/messages` 和 `/sessions/1/messages` 定位的是同一个子会话。

**Q: `continue` 和 `retry-failed` 有什么区别？**

`retry-failed` 只能重试失败的子任务，会**新建**一个 AI 会话并用**原始 prompt** 重跑，历史对话不保留。`continue` 可以对已完成或失败的子会话追加新 prompt，**复用**原有 AI 会话，历史对话完整保留——AI 能看到之前做了什么，然后根据新指令继续工作。简单说：`retry-failed` 是「重来」，`continue` 是「接着做」。

**Q: `download-all` 和逐个 `/files/download` 有什么区别？**

`download-all` 一次打包所有新增/修改的文件为 ZIP，适合「拿到全部产出」的场景。逐个 `/files/download` 需要先通过 `/files` 拿到文件列表再逐个下载，适合「只需要某一个文件」或「需要查看实时文件列表」的场景。`download-all` 的文件来源是系统自动记录的变更（可能不含未被追踪的文件），`/files` 是实时扫描（含所有文件）。

**Q: `continue` 后原来的 prompt 还在吗？**

在。`continue` 不会修改或删除原始 prompt，新 prompt 作为新的一轮用户消息追加到对话末尾。AI 能看到完整的对话历史（包括原始 prompt 和所有回复），然后根据新 prompt 继续工作。

---

## 11. 控制面与事件流（2026-09-23 新增）

本节为 AI Harness P1 交付的增量能力：暂停/恢复、单子任务取消、统一命令入口与事件流。
全部沿用既有鉴权（`X-API-Key`）与密钥隔离语义。

### 11.1 暂停 / 恢复

```
POST /api/v1/ai-batches/{batchId}/pause
POST /api/v1/ai-batches/{batchId}/resume
```

- `pause`：排队/运行中的子任务协作式暂停（运行中的回合被中止后落在非终态 `paused`，不占 `failed` 计数）；
- `resume`：`paused`/`cancelled` 子任务恢复为待执行——已开跑过的在原 OpenCode 会话/工作区续跑（保留全部历史）；
- 每次调用在服务端登记一条命令记录（幂等键为「命令类型+批次+调用方」），重复提交不会重复执行。

**响应**：字段同 4.4。错误：404（批次不存在/不属于本密钥）、409（终态批次无可暂停/恢复对象）。

### 11.2 取消单个子会话

```
POST /api/v1/ai-batches/{batchId}/sessions/{childId}/cancel
```

- `pending` → 直接取消；`running` → 协作式中断；`paused` → 同步落为 `cancelled`；
- 取消的子任务计入 `failed` 聚合（与整批 cancel 一致），自身 `status` 忠实记录 `cancelled`。

**响应 — 200**

```json
{ "batchId": "…", "childId": "…", "name": "report1.pdf", "seq": 0, "status": "cancelled" }
```

### 11.3 通用命令入口（幂等）

```
POST /api/v1/ai-batches/{batchId}/commands
Idempotency-Key: <调用方生成的唯一键（必填）>
```

```json
{ "type": "pause" }
```

`type` 支持：`pause` / `resume` / `cancel` / `retry`（等价 retry-failed）。

- **幂等**：相同 `Idempotency-Key` 重复提交返回既有命令（HTTP 200，不重复执行）；
  首次提交返回 202。
- **响应**：

```json
{ "commandId": "cmd_…", "duplicate": false, "status": "applied", "result": "paused" }
```

- **命令状态查询**：`GET /api/v1/ai-batches/{batchId}/commands/{commandId}`，
  返回命令全生命周期（`accepted → applied/rejected` + 结果快照/错误码）。

| HTTP 状态码 | 触发条件 |
|-------------|---------|
| 400（`COMMAND_REJECTED`） | 缺 `type` 或缺 `Idempotency-Key` |
| 404 | 批次/命令不存在或不属于本密钥 |
| 409 | 命令前置状态不允许（如终态批次 `pause`） |

### 11.4 事件流

```
GET /api/v1/ai-batches/{batchId}/events?afterSeq=<n>&limit=<n>
```

批次与子任务状态变化都会追加为事件（与状态写入同一事务，不丢事件）：

```json
{
  "batchId": "…",
  "events": [
    { "eventId": "bevt_…", "eventSeq": 12, "type": "child.status",
      "at": "2026-09-23T10:12:00", "data": { "status": "completed" } }
  ],
  "nextAfterSeq": 12,
  "hasMore": false
}
```

- `afterSeq` 语义：返回 `event_seq > afterSeq` 的事件（升序）；客户端按 `eventId` 幂等合并，断线后携带上次最大 `eventSeq` 续读即可无漏回放；
- 事件类型包括 `batch.status` / `child.status` / `child.recovered` / `budget.exceeded` / `command.applied` / `delivery.sent|failed` 等；
- 事件不外泄内部实现字段（OpenCode 会话 id、工作区路径等）。

### 11.5 动作门禁（actionChecks）

创建（4.2）与修改（4.2a）批任务时，`actionChecks` 现在与内部接口同一道校验
（名称/正则可编译性/`apply_to` 形状等），非法直接 `400`，错误码
`ACTION_CHECK_INVALID`——不再"带病入库后门禁形同虚设"。

`actionChecks` 是期望（核对要求）数组，每项按 `check_type` 分四类，子任务终态时逐条核对，任一条不过（或无法证实）该子任务即 `failed` 且 `error` 带缺失明细。

> ⚠️ **命名混排**：顶层字段是驼峰（`actionChecks`/`gateRetry`），但**数组元素内的字段沿用内部 snake_case**（`check_type`/`args_pattern`/`min_count`/`effect_spec`/`apply_to`/`rubric`/`subagents`）——这是历史契约，两种写法不要混用。

| `check_type` | 专有字段 | 核对方式 | 适合表达 |
|---|---|---|---|
| `tool`（默认） | `tool`、`args_pattern`、`min_count` | 工具调用账本正则匹配（要求至少出现 N 次） | 「必须执行过 git clone」「必须调用过 write 写某文件」 |
| `file` | `effect_spec.path` | 会话工作区内相对路径的文件存在性 | 「产出物必须落到某路径」 |
| `db_record` | `effect_spec.collection`、`effect_spec.filter` | 数据集合（Mongo 风格过滤）命中记录数 | 「必须写入一条指定条件的记录」 |
| `verifier` | `rubric`（判定要点，≤2000 字）、`subagents`（可选名单） | 判官核对：平台只读判官 agent 读最终回复、调用轨迹与指定子代理的会话消息，按 rubric 逐条判定 | 语义/过程类要求——「结论必须覆盖三个要点」「子代理必须先调研再汇总」等无法穷举为正则的要求 |

公共字段：`name`（必填，≤100 字，同批次内唯一）；`subagents`（`tool` 与 `verifier` 均可选——填写后只核对指定子代理的动作/会话，留空对任务会话整体生效）；`apply_to`（可选，`{"batch_seq": [int]}` 或 `{"input_file_glob": "..."}`，把期望定向到部分子任务）。

示例（`verifier` 定向到子代理）：

```json
"actionChecks": [
  { "name": "调研子代理产出核对", "check_type": "verifier",
    "rubric": "子代理的会话消息中应有两次委派任务，且第二次引用了第一次的回答",
    "subagents": ["general"] },
  { "name": "必须克隆仓库", "check_type": "tool",
    "tool": "bash", "args_pattern": "git clone", "min_count": 1 }
]
```

`verifier` 注意事项：判官核对是非确定性的 LLM 判定（理由与证据会写进子任务 `error`），对必须精确复现的核对请用前三类确定性原语；判官不可用（平台判官 agent 未部署/超时）时按「无法证实」处理——子任务同样 `failed`，不会静默放行。rubric 写法与粒度选择见 [AI 动作门禁与执行前审批](../ai/action-gate.md)。
