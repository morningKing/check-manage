"""真实链路探针：内置 MCP 工具 → Flask 内部转发 → 真实应用层路由。

覆盖 P0（定时任务/批任务/提示词模板）与 P1/P2（页面配置/菜单/校验脚本/
导出脚本/编排/日志/备份/外部 MCP/写作资产）的端到端可达性：
- 用真实会话 token 调 MCP（Streamable HTTP，:3003）；
- MCP 以会话用户身份转发到 Flask（:3002）的真实路由（权限/日志/状态机同 UI）；
- 不触发真实 LLM：批任务走错误路径验证（不建批行），编排只发布审批节点不跑 run。

Run:
  cd <repo> && mcp-server/.venv/Scripts/python.exe e2e/manual/automation-probe/probe.py
Requires: backend :3002 + mcp :3003 running with current code.
"""
import asyncio
import json
import os
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROBE_DIR = Path(__file__).resolve().parent
ROOT = PROBE_DIR.parents[2]
sys.path.insert(0, str(ROOT / 'mcp-server'))

import app_config  # noqa: F401  — 载入 server/.env（DB_* 等）
from db import get_db
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = 'http://127.0.0.1:3003/mcp'
USER_ID = 'user-admin'
SUFFIX = uuid.uuid4().hex[:8]
SESSION_ID = f'sess-autoprobe-{SUFFIX}'
TOKEN = f'autoprobe-token-{SUFFIX}'
WS = PROBE_DIR / '.ws'
TPL_NAME = f'探针模板-{SUFFIX}'
TASK_NAME = f'探针任务-{SUFFIX}'
PAGE_ID = f'page-autoprobe-{SUFFIX}'
MCP_NAME = f'autoprobe-mcp-{SUFFIX}'
STATE = {'templates': [], 'scan_tasks': [], 'menus': [], 'clean_ids': []}

NEED_TOOLS = {
    'scan_task_list', 'scan_task_save', 'scan_task_delete', 'scan_task_run',
    'batch_list', 'batch_get', 'batch_create', 'batch_control', 'batch_append',
    'prompt_template_list', 'prompt_template_save', 'prompt_template_delete',
    'data_page_get', 'data_page_update', 'menu_list', 'menu_save', 'menu_delete',
    'validation_script_list', 'validation_script_save',
    'validation_script_delete', 'validation_script_test',
    'export_script_save', 'export_script_delete', 'export_script_test',
    'orchestration_def_list', 'orchestration_def_get', 'orchestration_publish',
    'orchestration_run', 'orchestration_run_list', 'orchestration_run_get',
    'run_log_tail', 'operation_log_query', 'backup_list', 'backup_create',
    'mcp_server_list', 'mcp_server_save', 'mcp_server_delete',
    'writing_asset_get', 'writing_asset_set',
}


def _setup():
    shutil.rmtree(WS, ignore_errors=True)
    (WS / 'uploads').mkdir(parents=True, exist_ok=True)
    (WS / 'outputs').mkdir(parents=True, exist_ok=True)
    (WS / 'uploads' / 'probe.txt').write_text('probe input', encoding='utf-8')
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE id = %s", (USER_ID,))
        assert cur.fetchone(), 'user-admin 不存在（dev 库未初始化？）'
        cur.execute(
            "INSERT INTO ai_chat_sessions "
            "  (id, user_id, title, status, workspace_path, session_token, "
            "   token_expires_at) "
            "VALUES (%s,%s,%s,'active',%s,%s,%s)",
            (SESSION_ID, USER_ID, 'automation probe', str(WS), TOKEN,
             datetime.now(timezone.utc) + timedelta(hours=1)))
        cur.execute(
            "INSERT INTO page_configs (id, name, description, api_endpoint, fields, "
            "  created_at, updated_at, row_actions) "
            "VALUES (%s,%s,%s,%s,'[]'::jsonb,NOW(),NOW(),'[]'::jsonb)",
            (PAGE_ID, f'探针页-{SUFFIX}', 'probe original',
             f'/autoprobe-{SUFFIX}'))
    STATE['clean_ids'].append(PAGE_ID)


def _cleanup():
    ids = STATE['clean_ids']
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (SESSION_ID,))
        for tid in STATE['templates']:
            cur.execute("DELETE FROM ai_chat_prompt_templates WHERE id = %s", (tid,))
        for tid in STATE['scan_tasks']:
            cur.execute("DELETE FROM ai_scan_tasks WHERE id = %s", (tid,))
        cur.execute("DELETE FROM page_configs WHERE id = %s", (PAGE_ID,))
        for mid in STATE['menus']:
            cur.execute("DELETE FROM menus WHERE id = %s", (mid,))
        cur.execute("DELETE FROM ai_orchestration_definitions WHERE name = %s",
                    (f'探针编排-{SUFFIX}',))
        cur.execute("DELETE FROM ai_mcp_servers WHERE name = %s", (MCP_NAME,))
        if ids:
            cur.execute("DELETE FROM operation_logs WHERE target_id = ANY(%s)", (ids,))
    shutil.rmtree(WS, ignore_errors=True)
    root = Path(os.getenv('AI_CHAT_WORKSPACE_ROOT')
                or os.getenv('AI_WORKSPACE_ROOT')
                or Path.home() / '.check-manage' / 'ai-workspaces')
    shutil.rmtree(root / 'batch-staging' / USER_ID / SESSION_ID,
                  ignore_errors=True)


def _batch_count() -> int:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM ai_chat_batches WHERE user_id = %s",
                    (USER_ID,))
        return cur.fetchone()[0]


async def _call(session, name, args):
    res = await session.call_tool(name, args)
    text = ''.join(getattr(c, 'text', '') for c in (res.content or []))
    return (None, text) if res.isError else (text, None)


async def _run():
    url = f'{MCP_URL}?token={TOKEN}'
    async with streamablehttp_client(url) as (read, write, _):
        async with ClientSession(read, write) as s:
            await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            missing = NEED_TOOLS - tools
            assert not missing, f'工具未出现在 list_tools: {sorted(missing)}'
            print(f'PASS 工具目录：{len(NEED_TOOLS)} 个自动化/管理工具均对 admin 可见')

            # ---------------- P0：定时任务 / 批任务 / 模板 ----------------
            out, err = await _call(s, 'prompt_template_save',
                                   {'name': TPL_NAME, 'content': '探针模板正文'})
            assert not err, err
            tid = json.loads(out)['template']['id']
            STATE['templates'].append(tid)
            STATE['clean_ids'].append(tid)
            out, err = await _call(s, 'prompt_template_list', {})
            assert not err, err
            assert any(t['id'] == tid for t in json.loads(out)['templates']), out
            print('PASS 提示词模板 create → list')

            out, err = await _call(s, 'scan_task_save', {
                'name': TASK_NAME, 'collection': 'autoprobe-empty',
                'statusField': 'status', 'promptTemplate': '处理这条记录',
                'scheduleIntervalMinutes': 60})
            assert not err, err
            stid = json.loads(out)['task']['id']
            STATE['scan_tasks'].append(stid)
            STATE['clean_ids'].append(stid)
            out, err = await _call(s, 'scan_task_run', {'id': stid})
            assert not err, err
            print('PASS 定时任务 create → run（空集合 0 条，不触发 LLM）')

            out, err = await _call(s, 'batch_list', {'page': 1, 'page_size': 5})
            assert not err, err
            before = _batch_count()
            await _call(s, 'batch_create', {
                'name': '探针批', 'prompt': '处理',
                'files': ['uploads/not-exist.txt']})
            _o, err = await _call(s, 'batch_create', {
                'name': '探针批', 'prompt': '处理',
                'files': ['uploads/probe.txt'],
                'action_checks': [{'name': 'x', 'check_type': 'bogus'}]})
            assert err and 'check_type' in err, err
            assert _batch_count() == before, '错误路径不应创建批任务行'
            print('PASS 批任务 list + 文件暂存/路由校验错误路径（未建批行）')

            # ---------------- P1：页面配置 / 菜单 / 脚本 ----------------
            out, err = await _call(s, 'data_page_get', {'page': PAGE_ID})
            assert not err, err
            assert json.loads(out)['description'] == 'probe original'
            out, err = await _call(s, 'data_page_update', {
                'page': PAGE_ID, 'description': 'probe updated'})
            assert not err, err
            out, err = await _call(s, 'data_page_get', {'page': PAGE_ID})
            assert json.loads(out)['description'] == 'probe updated'
            print('PASS 页面配置 get → update')

            out, err = await _call(s, 'menu_save', {
                'name': f'探针空间-{SUFFIX}',
                'menuType': 'workspace', 'icon': 'Folder', 'order': 99,
                'path': f'/autoprobe-{SUFFIX}'})
            assert not err, err
            mid = json.loads(out)['menu']['id']
            STATE['menus'].append(mid)
            STATE['clean_ids'].append(mid)
            out, err = await _call(s, 'menu_save', {
                'id': mid, 'name': f'探针空间-改名-{SUFFIX}'})
            assert not err, err
            out, err = await _call(s, 'menu_list', {})
            assert not err, err
            assert any(m['id'] == mid for m in json.loads(out)['menus'])
            out, err = await _call(s, 'menu_delete', {'id': mid})
            assert not err, err
            STATE['menus'].remove(mid)
            print('PASS 菜单 create → update(merge) → list → delete')

            out, err = await _call(s, 'validation_script_save', {
                'name': f'探针校验-{SUFFIX}', 'script': 'add_error("探针校验失败")'})
            assert not err, err
            vsid = json.loads(out)['script']['id']
            STATE['clean_ids'].append(vsid)
            out, err = await _call(s, 'validation_script_test', {
                'id': vsid, 'record': {'a': 1}})
            assert not err, err
            assert json.loads(out)['errors'] == ['探针校验失败']
            out, err = await _call(s, 'validation_script_delete', {'id': vsid})
            assert not err, err
            print('PASS 校验脚本 save → test → delete')

            out, err = await _call(s, 'export_script_save', {
                'name': f'探针导出-{SUFFIX}', 'script': 'result = "hello"',
                'outputFormat': 'txt', 'scope': 'page',
                'boundCollection': 'autoprobe-empty'})
            assert not err, err
            esid = json.loads(out)['script']['id']
            STATE['clean_ids'].append(esid)
            out, err = await _call(s, 'export_script_test', {
                'id': esid, 'data': [{'a': 1}], 'fields': [], 'pageName': '探针'})
            assert not err, err
            assert json.loads(out)['preview'] == 'hello'
            out, err = await _call(s, 'export_script_delete', {'id': esid})
            assert not err, err
            print('PASS 导出脚本 save → test → delete')

            # ---------------- P1：编排 ----------------
            nodes = [{'id': 'n1', 'kind': 'approval', 'name': '审批',
                      'approval': {'requested_roles': ['admin']}}]
            out, err = await _call(s, 'orchestration_publish', {
                'name': f'探针编排-{SUFFIX}', 'nodes': nodes, 'edges': []})
            assert not err, err
            published = json.loads(out)
            assert published['version'] == 1
            out, err = await _call(s, 'orchestration_publish', {
                'name': f'探针编排-{SUFFIX}', 'definition_id': published['id'],
                'nodes': nodes, 'edges': []})
            assert not err, err
            assert json.loads(out)['version'] == 2
            out, err = await _call(s, 'orchestration_def_get', {'id': published['id']})
            assert not err, err
            assert len(json.loads(out)['nodes']) == 1
            out, err = await _call(s, 'orchestration_def_list', {})
            assert not err, err
            print('PASS 编排 publish → 同 id 升版 → get → list')

            # ---------------- P2：日志 / 备份 / 外部 MCP / 写作 ----------------
            out, err = await _call(s, 'run_log_tail',
                                   {'file': 'chat', 'offset': -1, 'limit': 5})
            assert not err, err
            assert json.loads(out)['file'] == 'chat'
            out, err = await _call(s, 'operation_log_query',
                                   {'page': 1, 'page_size': 5})
            assert not err, err
            assert 'items' in json.loads(out)
            print('PASS 运行日志 tail + 操作日志查询')

            out, err = await _call(s, 'backup_list', {})
            assert not err, err
            assert 'backups' in json.loads(out)
            print('PASS 备份 list（不触发真实备份）')

            out, err = await _call(s, 'mcp_server_save', {
                'name': MCP_NAME, 'type': 'remote',
                'url': 'http://127.0.0.1:9/mcp', 'enabled': False})
            assert not err, err
            srv = json.loads(out)['server']
            out, err = await _call(s, 'mcp_server_list', {})
            assert not err, err
            assert any(x['id'] == srv['id'] for x in json.loads(out)['servers'])
            out, err = await _call(s, 'mcp_server_delete', {'id': srv['id']})
            assert not err, err
            print('PASS 外部 MCP save → list → delete')

            out, err = await _call(s, 'writing_asset_get', {'asset': 'vocabularies'})
            assert not err, err
            assert 'content' in json.loads(out)
            print('PASS 写作资产 get（词表；不整体替换真实资产）')

            # ---------------- 收尾：删除 P0/P1 残留 ----------------
            out, err = await _call(s, 'prompt_template_delete', {'id': tid})
            assert not err, err
            STATE['templates'].remove(tid)
            out, err = await _call(s, 'scan_task_delete', {'id': stid})
            assert not err, err
            STATE['scan_tasks'].remove(stid)
            print('PASS 提示词模板 / 定时任务 delete')


def main():
    _setup()
    try:
        asyncio.run(_run())
        print('ALL GREEN')
    finally:
        _cleanup()


if __name__ == '__main__':
    main()
