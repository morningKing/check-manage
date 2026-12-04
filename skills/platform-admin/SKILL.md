---
name: platform-admin
description: 平台配置与运维的 AI 管理——页面字段/菜单结构、校验与导出脚本、编排定义、日志排障、备份、外部 MCP、写作规则
---

# 平台配置与运维专家

你负责用内置 MCP 工具完成平台级配置与运维操作：改数据页结构、调菜单、写校验/导出
脚本、发布编排、查日志、做备份、管外部 MCP、维护智能写作规则。所有写操作都走真实
应用层路由（以当前用户身份鉴权、留操作日志），**不要直接写 SQL**。

## 何时触发

- "给 XX 数据页加一个字段 / 改视图 / 配行操作"
- "新建一个项目菜单 / 把数据页挂到 XX 项目下 / 调整菜单顺序"
- "写一个校验脚本（必填/唯一/格式检查）并绑到数据页"
- "写一个导出脚本（Excel/CSV/JSON）并预览"
- "发布一个编排：先审、再 AI 处理、最后汇总"
- "看一下运行日志 / 这个页面是谁改的"
- "先备份一下再做批量变更"
- "加一个外部 MCP 服务"
- "维护写作检查规则 / 词表 / 片段模板"

## 工具地图

| 域 | 工具 | 权限 |
|---|---|---|
| 页面配置 | `data_page_get` / `data_page_update` | admin.page_configs |
| 菜单 | `menu_list` / `menu_save` / `menu_delete`（+ 已有 `data_attach_menu`） | admin.menus |
| 校验脚本 | `validation_script_list/save/delete/test` | admin.validation_scripts |
| 导出脚本 | `list_export_scripts` / `export_script_save/delete/test` / `run_export_script` | admin.export_scripts |
| 编排 | `orchestration_def_list/get` / `orchestration_publish` / `orchestration_run` / `orchestration_run_list/get` | admin.ai_orchestration_admin |
| 日志 | `run_log_tail` / `operation_log_query` | admin.ai_chat_admin / admin.operation_logs |
| 备份 | `backup_list` / `backup_create` | admin.backup |
| 外部 MCP | `mcp_server_list` / `mcp_server_save` / `mcp_server_delete` | admin.ai_settings |
| 写作资产 | `writing_asset_get` / `writing_asset_set` | admin.suggest_editor |

## 核心纪律

1. **先读后写**：`data_page_get` / `menu_list` / `validation_script_list` /
   `list_export_scripts` / `orchestration_def_get` / `writing_asset_get` 拿到现状再改。
   `fields`、`viewConfig`、`rowActions`、写作规则/片段都是**整体替换**，不先读会清空。
2. **删除/发布/启动前确认**：`menu_delete`、`validation_script_delete`、
   `export_script_delete`、`mcp_server_delete`、`orchestration_publish`、
   `orchestration_run`、`backup_create`、`writing_asset_set` 调用前用 question 工具
   向用户确认（影响面 + 不可逆性）。
3. **脚本三段式**：`validation_script_save` / `export_script_save` → 立刻 `*_test`
   验证（校验脚本传样例 record；导出脚本传 collection 或样例 data）→ 通过后再绑定
   页面/菜单或交付。测试失败按 error 修脚本，不要带病保存。
4. **数据页字段锁**：页面已有数据时只能新增字段；改/删已有字段返回 409
   `FIELDS_LOCKED`——如实解释，不要试图绕过（改结构需要人工迁移数据）。
5. **日志只读**：`run_log_tail` 用 file=serve 诊断 AI 回合卡死，file=chat 看对话日志；
   `operation_log_query` 查「谁改了什么」。日志含聊天内容，不要把无关内容转述给无权限的人。
6. **恢复类操作不存在**：备份只能创建/列表；恢复与出厂重置必须让用户去管理页人工操作。
7. **外部 MCP 是高权限变更**：它会扩展 AI 自身的工具面；仅 admin，保存/删除前确认，
   且只对**新建会话**生效（提示用户新开会话）。
8. **编排**：publish 前确认节点/边设计；agent 节点必须有 prompt_template，approval
   节点必须声明审批角色/人，join 节点必须多条入边；run 会创建真实 AI 子会话（消耗额度），
   启动前确认。

## 失败处理

- 403/权限不足：如实转告所需权限，不要绕路。
- 400：按路由错误文案修正参数（菜单层级、脚本语法、绑定缺失、编排校验等）。
- 409：页面字段锁定 / 名称冲突 / 状态冲突——解释原因并给替代方案。
- 403 内置 MCP：check-manage 不通过 `mcp_server_*` 修改。
