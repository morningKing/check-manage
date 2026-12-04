"""自动化 MCP 工具：参数装配 / 校验 / 权限 / 文件暂存流程（mock 转发）。"""
import json
from unittest.mock import patch

import pytest

from context import ToolContext

ADMIN = ToolContext(session_id='s1', user_id='u1', role='admin')
GUEST = ToolContext(session_id='s1', user_id='u1', role='guest')


# ---------------------------------------------------------------------------
# AI 定时任务
# ---------------------------------------------------------------------------

def test_scan_task_list_summarizes():
    from tools.scan_task_list import handle
    payload = [
        {'id': 'scan-a', 'name': '客服记录处理', 'enabled': True,
         'collection': 'kefu', 'statusField': 'status', 'pendingValue': '',
         'scheduleIntervalMinutes': 15, 'maxRecordsPerScan': 20,
         'lastRunAt': '2026-12-04T10:00:00', 'lastScanCount': 3, 'lastError': None},
    ]
    with patch('tools.scan_task_list.forward_route', return_value=payload) as fw:
        out = json.loads(handle({}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/ai-scan-tasks')
    assert out['total'] == 1
    assert out['tasks'][0]['id'] == 'scan-a'
    assert out['tasks'][0]['enabled'] is True


def test_scan_task_save_create_requires_fields():
    from tools.scan_task_save import handle
    with pytest.raises(ValueError, match='缺少必填项'):
        handle({'name': 'x'}, ADMIN)


def test_scan_task_save_create_and_update():
    from tools.scan_task_save import handle
    created = {'id': 'scan-1', 'name': '任务', 'enabled': True,
               'collection': 'c1', 'statusField': 'status',
               'scheduleIntervalMinutes': 30, 'maxRecordsPerScan': 10}
    with patch('tools.scan_task_save.forward_route', return_value=created) as fw:
        out = json.loads(handle({
            'name': '任务', 'collection': 'c1', 'statusField': 'status',
            'promptTemplate': '处理这条记录', 'scheduleIntervalMinutes': 30,
        }, ADMIN))
    assert fw.call_args.args[1] == 'POST'
    assert fw.call_args.args[2] == '/ai-scan-tasks'
    body = fw.call_args.args[3]
    assert body['promptTemplate'] == '处理这条记录'
    assert out['action'] == 'created'

    with patch('tools.scan_task_save.forward_route', return_value=created) as fw:
        out = json.loads(handle({'id': 'scan-1', 'enabled': False}, ADMIN))
    assert fw.call_args.args[1] == 'PUT'
    assert fw.call_args.args[2] == '/ai-scan-tasks/scan-1'
    assert fw.call_args.args[3] == {'enabled': False}
    assert out['action'] == 'updated'


def test_scan_task_delete_and_run():
    from tools.scan_task_delete import handle as delete
    from tools.scan_task_run import handle as run
    with pytest.raises(ValueError):
        delete({'id': ''}, ADMIN)
    with patch('tools.scan_task_delete.forward_route') as fw:
        out = json.loads(delete({'id': 'scan-1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'DELETE', '/ai-scan-tasks/scan-1')
    assert out['deleted'] is True

    with patch('tools.scan_task_run.forward_route',
               return_value={'message': '已触发一次扫描'}) as fw:
        out = json.loads(run({'id': 'scan-1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'POST', '/ai-scan-tasks/scan-1/run-now')
    assert out['triggered'] is True


# ---------------------------------------------------------------------------
# 批任务
# ---------------------------------------------------------------------------

def test_batch_list_clamps_and_forwards_query():
    from tools.batch_list import handle
    payload = {'items': [{'id': 'b1', 'name': '批', 'status': 'running',
                          'total': 2, 'completed': 1, 'failed': 0}], 'total': 1}
    with patch('tools.batch_list.forward_route', return_value=payload) as fw:
        out = json.loads(handle({'page': 2, 'page_size': 999}, ADMIN))
    assert fw.call_args.kwargs['query_params'] == {'page': 2, 'pageSize': 100}
    assert out['batches'][0]['id'] == 'b1'


def test_batch_get_trims_prompt_and_requires_id():
    from tools.batch_get import handle
    with pytest.raises(ValueError):
        handle({'batch_id': ''}, ADMIN)
    big_prompt = 'x' * 1000
    payload = {'batch': {'id': 'b1', 'name': '批', 'status': 'failed',
                         'prompt': big_prompt},
               'sessions': [{'id': 's1', 'status': 'failed', 'batch_seq': 1,
                             'error_message': 'boom', 'gate_failed': 1,
                             'gate_passed': 0}]}
    with patch('tools.batch_get.forward_route', return_value=payload) as fw:
        out = json.loads(handle({'batch_id': 'b1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/ai/chat/batches/b1')
    assert out['batch']['prompt'].endswith('…')
    assert len(out['batch']['prompt']) < 900
    assert out['sessions'][0]['error'] == 'boom'
    assert out['sessions'][0]['gateFailed'] == 1


def test_batch_create_stages_files_and_forwards():
    from tools.batch_create import handle
    staged = [{'name': 'a.pdf', 'path': 'batch-staging/u1/s1/a.pdf'},
              {'name': 'b.pdf', 'path': 'batch-staging/u1/s1/b.pdf'}]
    resp = {'batch': {'id': 'b-new', 'status': 'pending', 'total': 2}}
    with patch('tools.batch_create.stage_files', return_value=staged) as st, \
         patch('tools.batch_create.forward_route', return_value=resp) as fw:
        out = json.loads(handle({'name': '批', 'prompt': '处理',
                                 'files': ['uploads/a.pdf', 'outputs/b.pdf'],
                                 'max_concurrency': 3}, ADMIN))
    st.assert_called_once_with(ADMIN, ['uploads/a.pdf', 'outputs/b.pdf'])
    body = fw.call_args.args[3]
    assert body['files'] == staged
    assert body['max_concurrency'] == 3
    assert out['batchId'] == 'b-new'
    assert out['total'] == 2


def test_batch_create_rejects_readonly():
    from tools.batch_create import handle
    with pytest.raises(PermissionError):
        handle({'name': '批', 'prompt': 'p', 'files': ['uploads/a.pdf']}, GUEST)


def test_batch_control_maps_actions():
    from tools.batch_control import handle
    with pytest.raises(ValueError, match='action'):
        handle({'batch_id': 'b1', 'action': 'nope'}, ADMIN)
    with patch('tools.batch_control.forward_route',
               return_value={'retried': 2}) as fw:
        out = json.loads(handle({'batch_id': 'b1', 'action': 'retry_failed'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'POST',
                               '/ai/chat/batches/b1/retry-failed')
    assert out['action'] == 'retry_failed'
    with pytest.raises(PermissionError):
        handle({'batch_id': 'b1', 'action': 'cancel'}, GUEST)


def test_batch_append_stages_and_forwards():
    from tools.batch_append import handle
    staged = [{'name': 'c.pdf', 'path': 'batch-staging/u1/s1/c.pdf'}]
    with patch('tools.batch_append.stage_files', return_value=staged) as st, \
         patch('tools.batch_append.forward_route', return_value={'batchId': 'b1'}) as fw:
        out = json.loads(handle({'batch_id': 'b1', 'files': ['uploads/c.pdf']}, ADMIN))
    st.assert_called_once_with(ADMIN, ['uploads/c.pdf'])
    assert fw.call_args.args[2] == '/ai/chat/batches/b1/append'
    assert out['appended'] == 1


# ---------------------------------------------------------------------------
# 提示词模板
# ---------------------------------------------------------------------------

def test_prompt_template_list_and_save():
    from tools.prompt_template_list import handle as lst
    from tools.prompt_template_save import handle as save
    with patch('tools.prompt_template_list.forward_route',
               return_value=[{'id': 't1', 'name': '模板', 'content': '正文',
                              'action_checks': None}]) as fw:
        out = json.loads(lst({}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/ai/chat/prompt-templates')
    assert out['templates'][0]['name'] == '模板'

    with pytest.raises(ValueError):
        save({'name': 'x'}, ADMIN)

    with patch('tools.prompt_template_save.forward_route',
               return_value={'id': 't2', 'name': '新模板'}) as fw:
        out = json.loads(save({'name': '新模板', 'content': '内容'}, ADMIN))
    assert fw.call_args.args[1] == 'POST'
    assert out['action'] == 'created'

    with patch('tools.prompt_template_save.forward_route',
               return_value={'id': 't2', 'name': '新模板'}) as fw:
        out = json.loads(save({'id': 't2', 'name': '新模板', 'content': '改'}, ADMIN))
    assert fw.call_args.args[1] == 'PUT'
    assert out['action'] == 'updated'


def test_prompt_template_delete():
    from tools.prompt_template_delete import handle
    with pytest.raises(ValueError):
        handle({'id': ''}, ADMIN)
    with patch('tools.prompt_template_delete.forward_route') as fw:
        out = json.loads(handle({'id': 't1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'DELETE', '/ai/chat/prompt-templates/t1')
    assert out['deleted'] is True
