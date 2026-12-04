"""P1/P2 管理能力 MCP 工具：参数装配 / 校验 / 权限 / 合并语义（mock 转发）。"""
import json
from unittest.mock import patch

import pytest

from context import ToolContext

ADMIN = ToolContext(session_id='s1', user_id='u1', role='admin')
GUEST = ToolContext(session_id='s1', user_id='u1', role='guest')


# ---------------------------------------------------------------------------
# 页面配置
# ---------------------------------------------------------------------------

def test_data_page_get_normalizes_page_id():
    from tools.data_page_get import handle
    payload = {'id': 'page-c1', 'name': '页面', 'fields': [{'fieldName': 'a'}],
               'viewConfig': {'viewType': 'table'}, 'rowActions': []}
    with patch('tools.data_page_get.forward_admin', return_value=payload) as fw:
        out = json.loads(handle({'page': 'c1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/pageConfigs/page-c1')
    assert out['name'] == '页面' and len(out['fields']) == 1

    with patch('tools.data_page_get.forward_admin', return_value=payload) as fw:
        json.loads(handle({'page': 'page-c1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/pageConfigs/page-c1')


def test_data_page_update_partial_and_permission():
    from tools.data_page_update import handle
    with patch('tools.data_page_update.forward_admin',
               return_value={'name': '页面', 'fields': [1, 2], 'rowActions': []}) as fw:
        out = json.loads(handle({'page': 'c1', 'description': '改描述'}, ADMIN))
    body = fw.call_args.args[3]
    assert body == {'description': '改描述'}
    assert out['action'] == 'updated' and out['fields'] == 2
    with pytest.raises(ValueError, match='没有可更新'):
        handle({'page': 'c1'}, ADMIN)
    with pytest.raises(PermissionError):
        handle({'page': 'c1', 'description': 'x'}, GUEST)


# ---------------------------------------------------------------------------
# 菜单
# ---------------------------------------------------------------------------

def test_menu_save_create_validation():
    from tools.menu_save import handle
    with pytest.raises(ValueError, match='name 与 menuType'):
        handle({'name': 'x'}, ADMIN)
    with pytest.raises(ValueError, match='pageId'):
        handle({'name': 'x', 'menuType': 'data'}, ADMIN)
    with patch('tools.menu_save.forward_admin',
               return_value={'id': 'menu-x', 'name': '数据页', 'menuType': 'data',
                             'parentId': 'p1', 'pageId': 'page-c1', 'order': 2}) as fw:
        out = json.loads(handle({'name': '数据页', 'menuType': 'data',
                                 'pageId': 'page-c1', 'parentId': 'p1',
                                 'order': 2}, ADMIN))
    assert fw.call_args.args[1] == 'POST'
    body = fw.call_args.args[3]
    assert body['id'].startswith('menu-') and body['roles'] == ['admin', 'developer', 'guest']
    assert out['action'] == 'created'


def test_menu_save_update_merges_current():
    from tools.menu_save import handle
    current = {'id': 'm1', 'name': '旧名', 'menuType': 'data', 'parentId': 'p1',
               'pageId': 'page-c1', 'icon': 'Folder', 'order': 3, 'path': '/x',
               'roles': ['admin'], 'exportScriptId': None}
    with patch('tools.menu_save.forward_admin', side_effect=[current,
                                                             {'id': 'm1', 'name': '新名'}]) as fw:
        out = json.loads(handle({'id': 'm1', 'name': '新名'}, ADMIN))
    put = fw.call_args_list[1].args
    assert put[1] == 'PUT' and put[2] == '/menus/m1'
    assert put[3]['name'] == '新名' and put[3]['pageId'] == 'page-c1'
    assert put[3]['roles'] == ['admin'] and put[3]['menuType'] == 'data'
    assert out['action'] == 'updated'


def test_menu_delete_requires_id_and_permission():
    from tools.menu_delete import handle
    with pytest.raises(ValueError):
        handle({}, ADMIN)
    with patch('tools.menu_delete.forward_admin') as fw:
        out = json.loads(handle({'id': 'm1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'DELETE', '/menus/m1')
    assert out['deleted'] is True
    with pytest.raises(PermissionError):
        handle({'id': 'm1'}, GUEST)


# ---------------------------------------------------------------------------
# 校验脚本
# ---------------------------------------------------------------------------

def test_validation_script_save_and_test():
    from tools.validation_script_save import handle as save
    from tools.validation_script_test import handle as test
    with pytest.raises(ValueError, match='必填'):
        save({'name': 'x'}, ADMIN)
    with patch('tools.validation_script_save.forward_admin',
               return_value={'id': 'vs-1', 'name': '校验'}) as fw:
        out = json.loads(save({'name': '校验', 'script': 'add_error("x")'}, ADMIN))
    assert fw.call_args.args[1] == 'POST'
    assert out['action'] == 'created'

    with patch('tools.validation_script_test.forward_admin',
               return_value={'success': True, 'errors': [], 'warnings': []}) as fw:
        out = json.loads(test({'id': 'vs-1', 'record': {'a': 1}}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'POST', '/validationScripts/vs-1/test',
                               {'record': {'a': 1}, 'action': 'create',
                                'collection': 'test'})
    assert out['success'] is True
    with pytest.raises(ValueError):
        test({'id': 'vs-1', 'record': 'nope'}, ADMIN)


# ---------------------------------------------------------------------------
# 导出脚本
# ---------------------------------------------------------------------------

def test_export_script_save_requires_binding():
    from tools.export_script_save import handle
    with pytest.raises(ValueError, match='boundCollection'):
        handle({'name': 'x', 'script': 's'}, ADMIN)
    with pytest.raises(ValueError, match='boundMenuId'):
        handle({'name': 'x', 'script': 's', 'scope': 'menu'}, ADMIN)
    with patch('tools.export_script_save.forward_admin',
               return_value={'id': 'script-1', 'name': 'x', 'scope': 'page',
                             'boundCollection': 'c1', 'outputFormat': 'json'}) as fw:
        out = json.loads(handle({'name': 'x', 'script': 's',
                                 'boundCollection': 'c1'}, ADMIN))
    assert fw.call_args.args[2] == '/exportScripts'
    assert out['action'] == 'created'


def test_export_script_test_and_delete():
    from tools.export_script_test import handle as test
    from tools.export_script_delete import handle as delete
    with patch('tools.export_script_test.forward_admin',
               return_value={'success': True, 'preview': 'ok', 'size': 2}) as fw:
        out = json.loads(test({'id': 'script-1', 'collection': 'c1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'POST', '/exportScripts/script-1/test',
                               {'collection': 'c1'})
    assert out['preview'] == 'ok'

    with patch('tools.export_script_delete.forward_admin') as fw:
        json.loads(delete({'id': 'script-1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'DELETE', '/exportScripts/script-1')


# ---------------------------------------------------------------------------
# 编排
# ---------------------------------------------------------------------------

def test_orchestration_publish_validation():
    from tools.orchestration_publish import handle
    with pytest.raises(ValueError, match='nodes'):
        handle({'name': '编排'}, ADMIN)
    nodes = [{'id': 'n1', 'kind': 'approval',
              'approval': {'requested_roles': ['admin']}}]
    with patch('tools.orchestration_publish.forward_admin',
               return_value={'id': 'orch_1', 'version': 1}) as fw:
        out = json.loads(handle({'name': '编排', 'nodes': nodes}, ADMIN))
    body = fw.call_args.args[3]
    assert body['edges'] == [] and body['nodes'] == nodes
    assert out['version'] == 1


def test_orchestration_run_and_get():
    from tools.orchestration_run import handle as run
    from tools.orchestration_run_get import handle as get
    with pytest.raises(ValueError):
        run({}, ADMIN)
    with patch('tools.orchestration_run.forward_admin',
               return_value={'id': 'run_1', 'status': 'pending'}) as fw:
        out = json.loads(run({'definitionId': 'orch_1', 'input': {'a': 1}}, ADMIN))
    body = fw.call_args.args[3]
    assert body['definitionId'] == 'orch_1' and body['input'] == {'a': 1}
    assert out['runId'] == 'run_1'

    with patch('tools.orchestration_run_get.forward_admin',
               return_value={'id': 'run_1', 'status': 'running'}) as fw:
        out = json.loads(get({'run_id': 'run_1'}, ADMIN))
    assert out['status'] == 'running'


# ---------------------------------------------------------------------------
# 日志 / 操作日志
# ---------------------------------------------------------------------------

def test_run_log_tail_query_and_validation():
    from tools.run_log_tail import handle
    with pytest.raises(ValueError, match='file'):
        handle({'file': 'nope'}, ADMIN)
    with patch('tools.run_log_tail.forward_admin',
               return_value={'lines': ['a'], 'nextOffset': 10}) as fw:
        out = json.loads(handle({'file': 'serve', 'offset': -1, 'limit': 50}, ADMIN))
    assert fw.call_args.kwargs['query_params'] == {'file': 'serve', 'offset': -1,
                                                   'limit': 50}
    assert out['nextOffset'] == 10


def test_operation_log_query_maps_filters():
    from tools.operation_log_query import handle
    with patch('tools.operation_log_query.forward_admin',
               return_value={'items': [], 'total': 0}) as fw:
        json.loads(handle({'page': 2, 'page_size': 999, 'action': 'update',
                           'target_type': 'menu', 'operator_name': 'admin'}, ADMIN))
    q = fw.call_args.kwargs['query_params']
    assert q == {'page': 2, 'pageSize': 100, 'action': 'update',
                 'targetType': 'menu', 'operatorName': 'admin'}


# ---------------------------------------------------------------------------
# 备份 / 外部 MCP
# ---------------------------------------------------------------------------

def test_backup_create_timeout_and_list():
    from tools.backup_create import handle as create
    from tools.backup_list import handle as lst
    with patch('tools.backup_create.forward_admin',
               return_value={'id': 'bk1', 'name': '备份', 'fileSize': 10}) as fw:
        out = json.loads(create({'note': '发布前'}, ADMIN))
    assert fw.call_args.kwargs['timeout'] == 600
    assert fw.call_args.args[3] == {'note': '发布前'}
    assert out['id'] == 'bk1'

    with patch('tools.backup_list.forward_admin',
               return_value=[{'id': 'bk1', 'name': '备份', 'status': 'completed'}]) as fw:
        out = json.loads(lst({}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/backups')
    assert out['total'] == 1


def test_mcp_server_save_create_and_update_merge():
    from tools.mcp_server_save import handle
    with pytest.raises(ValueError, match='name 与 type'):
        handle({'name': 'x'}, ADMIN)
    with pytest.raises(ValueError, match='url'):
        handle({'name': 'x', 'type': 'remote'}, ADMIN)
    with patch('tools.mcp_server_save.forward_admin',
               return_value={'id': 'srv1', 'name': 'x', 'type': 'remote',
                             'enabled': True}) as fw:
        out = json.loads(handle({'name': 'x', 'type': 'remote',
                                 'url': 'http://mcp'}, ADMIN))
    assert fw.call_args.args[1] == 'POST'
    assert out['action'] == 'created'

    current = {'id': 'srv1', 'name': 'x', 'type': 'remote', 'url': 'http://mcp',
               'command': [], 'headers': {}, 'environment': {}, 'enabled': True}
    listing = {'servers': [current], 'internal': {}}
    with patch('tools.mcp_server_save.forward_admin',
               side_effect=[listing, {'id': 'srv1', 'name': 'x'}] ) as fw:
        out = json.loads(handle({'id': 'srv1', 'enabled': False}, ADMIN))
    put_body = fw.call_args_list[1].args[3]
    assert put_body['url'] == 'http://mcp' and put_body['enabled'] is False
    assert out['action'] == 'updated'


def test_mcp_server_delete():
    from tools.mcp_server_delete import handle
    with pytest.raises(ValueError):
        handle({}, ADMIN)
    with patch('tools.mcp_server_delete.forward_admin') as fw:
        out = json.loads(handle({'id': 'srv1'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'DELETE', '/ai/mcp-servers/srv1')
    assert out['deleted'] is True


# ---------------------------------------------------------------------------
# 智能写作资产
# ---------------------------------------------------------------------------

def test_writing_asset_get_and_set_shapes():
    from tools.writing_asset_get import handle as get
    from tools.writing_asset_set import handle as set_
    with pytest.raises(ValueError):
        get({'asset': 'nope'}, ADMIN)
    with patch('tools.writing_asset_get.forward_admin',
               return_value={'content': '词表'}) as fw:
        out = json.loads(get({'asset': 'vocabularies'}, ADMIN))
    fw.assert_called_once_with(ADMIN, 'GET', '/suggest-editor/vocabularies/global')
    assert out['content'] == '词表'

    with pytest.raises(ValueError, match='rules'):
        set_({'asset': 'rules'}, ADMIN)
    with pytest.raises(ValueError, match='content'):
        set_({'asset': 'checklists'}, ADMIN)
    with patch('tools.writing_asset_set.forward_admin',
               return_value={'ok': True, 'count': 2}) as fw:
        out = json.loads(set_({'asset': 'snippets',
                               'snippets': [{'id': 's1', 'name': 'n'}]}, ADMIN))
    assert fw.call_args.args[2] == '/suggest-editor/snippets/global'
    assert fw.call_args.args[3] == {'snippets': [{'id': 's1', 'name': 'n'}]}
    assert out['count'] == 2
