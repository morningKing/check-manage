"""管理员批任务端点的测试。

最重要的一条是权限门的**参数化遍历**：不挑单个端点测，而是遍历 url_map 里该前缀
下的全部规则逐个断言。此前有过教训——某个装饰器只在一个端点上有测试，其余端点漏挂
不会被任何测试发现。这样写之后，新增端点忘挂装饰器会立刻红。

注：`admin_headers` fixture 已由 `conftest.py` 提供（签发 role='admin' 的真实
JWT，经由 autouse 的 `_reset_and_prime_permission_cache` 把 admin 角色直接
预置为 is_superuser=True，绕开数据库），此处不再重复定义。
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

BASE = '/ai/chat/admin/batches'


def _admin_routes(app):
    """url_map 里属于本蓝图的全部规则，展开成 (method, url) 列表。
    路径参数用占位值填上，只关心是否被权限门拦住。"""
    out = []
    for rule in app.url_map.iter_rules():
        if not str(rule).startswith(BASE):
            continue
        url = str(rule).replace('<batch_id>', 'b-x').replace('<sid>', 's-x')
        for m in (rule.methods or set()) & {'GET', 'POST'}:
            out.append((m, url))
    return sorted(out)


def test_blueprint_exposes_the_expected_routes(app):
    """先钉住"有哪些路由"，否则下一条遍历断言可能在零条规则上空转通过。"""
    routes = _admin_routes(app)
    assert len(routes) >= 3
    assert ('GET', BASE) in routes


@pytest.mark.parametrize('method,url', [
    pytest.param(m, u, id=f'{m} {u}')
    for m, u in [('GET', BASE),
                 ('GET', f'{BASE}/b-x'),
                 ('GET', f'{BASE}/b-x/sessions/s-x/messages')]
])
def test_read_routes_require_admin_capability(client, method, url):
    """无 token 一律不放行（401/403），绝不能返回 200。"""
    resp = client.open(url, method=method)
    assert resp.status_code in (401, 403)


def test_every_admin_route_is_permission_gated(app, client):
    """遍历式兜底：任何新增端点漏挂 require_permission 都会在这里红。

    注意：这条和上面那条一样**不带 Authorization 头**，只能证明"匿名请求被拦"，
    走的是 require_permission 的第一层 401 分支——根本没到能力键判定。
    真正的能力键覆盖见下面 test_every_admin_route_rejects_authenticated_non_admin。
    """
    leaked = []
    for method, url in _admin_routes(app):
        resp = client.open(url, method=method)
        if resp.status_code not in (401, 403):
            leaked.append((method, url, resp.status_code))
    assert leaked == []


def test_every_admin_route_rejects_authenticated_non_admin(app, client, dev_headers):
    """本文件真正的安全边界测试。

    上面两条测试都不带 Authorization 头，只能验证"未登录被拦"——它们连
    require_permission 的能力键判定分支都没走到。曾经变异验证过：把全部
    5 处 @require_permission('admin.ai_chat_admin') 换成 @login_required，
    上面两条测试依然全绿（19 passed），developer 角色实测能拿到跨全部用户
    的批任务列表（200）。

    这条用一个**已登录但没有任何 admin 能力**的角色（dev_headers，conftest
    的 autouse fixture 已把 developer 角色预置为 admin_keys=set()）逐个打
    全部端点，断言一律 403。日后有人把装饰器换成 login_required 或其他弱
    装饰器，这条测试会红；上面两条不带 token 的测试不会。
    """
    leaked = []
    for method, url in _admin_routes(app):
        resp = client.open(url, method=method, headers=dev_headers)
        if resp.status_code != 403:
            leaked.append((method, url, resp.status_code))
    assert leaked == []


def test_list_passes_filters_through(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_list_batches',
               return_value={'items': [], 'total': 0}) as lb:
        resp = client.get(f'{BASE}?status=failed&source=api&owner=alice&keyword=报告'
                          f'&page=2&pageSize=50', headers=admin_headers)
    assert resp.status_code == 200
    kw = lb.call_args[1]
    assert kw['status'] == 'failed'
    assert kw['source'] == 'api'
    assert kw['owner_keyword'] == 'alice'
    assert kw['name_keyword'] == '报告'
    assert kw['page'] == 2 and kw['page_size'] == 50


def test_list_caps_page_size_at_100(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_list_batches',
               return_value={'items': [], 'total': 0}) as lb:
        client.get(f'{BASE}?pageSize=9999', headers=admin_headers)
    assert lb.call_args[1]['page_size'] == 100


def test_list_returns_contract_fields_only(client, admin_headers):
    """不能把 prompt / workspace_path 这类内部字段吐给前端。"""
    row = {'id': 'b-1', 'name': 'n', 'status': 'failed', 'total': 2, 'done': 0,
           'failed': 2, 'agent': None, 'model': None, 'created_at': None,
           'completed_at': None, 'owner_username': 'alice', 'source': 'api',
           'user_id': 'u-1', 'api_key_id': 'ak-1', 'prompt': '内部 prompt'}
    with patch('routes.ai_batch_admin.admin_list_batches',
               return_value={'items': [row], 'total': 1}):
        resp = client.get(BASE, headers=admin_headers)
    body = resp.get_json()
    assert set(body['items'][0]) == {
        'batchId', 'name', 'status', 'total', 'done', 'failed', 'agent', 'model',
        'createdAt', 'completedAt', 'ownerUsername', 'source'}
    assert 'prompt' not in resp.get_data(as_text=True)
    assert 'api_key_id' not in resp.get_data(as_text=True)


def test_detail_not_found_is_404(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_get_batch_detail', return_value=None):
        resp = client.get(f'{BASE}/b-nope', headers=admin_headers)
    assert resp.status_code == 404


def _detail_payload(sessions_total=6, sessions=None):
    batch_row = {'id': 'b-1', 'name': '大批', 'status': 'completed', 'total': 6,
                 'done': 6, 'failed': 0, 'agent': None, 'model': None,
                 'created_at': None, 'completed_at': None,
                 'owner_username': 'alice', 'source': 'ui'}
    return {'batch': batch_row, 'sessions': sessions or [],
            'sessions_total': sessions_total}


def test_detail_sessions_pagination_params_passthrough(client, admin_headers):
    """子任务分页参数必须透传仓储层——详情卡的总开关（生产大批一次全吐是
    页面卡顿根因，2026-11-23）。"""
    with patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value=_detail_payload()) as gd:
        resp = client.get(f'{BASE}/b-1?sessionsPage=2&sessionsPageSize=50',
                          headers=admin_headers)
    assert resp.status_code == 200
    kw = gd.call_args[1]
    assert kw['sessions_page'] == 2 and kw['sessions_page_size'] == 50


def test_detail_sessions_pagination_defaults_and_cap(client, admin_headers):
    """默认第 1 页每页 20；上限 100（与列表接口同口径）。"""
    with patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value=_detail_payload()) as gd:
        client.get(f'{BASE}/b-1?sessionsPageSize=9999', headers=admin_headers)
    kw = gd.call_args[1]
    assert kw['sessions_page'] == 1 and kw['sessions_page_size'] == 100


def test_detail_sessions_pagination_bad_params_rejected(client, admin_headers):
    """非整数 → 400；越界整数走钳位（与列表接口同口径，0/负数钳到 1 不报错）。"""
    resp = client.get(f'{BASE}/b-1?sessionsPage=abc', headers=admin_headers)
    assert resp.status_code == 400
    resp = client.get(f'{BASE}/b-1?sessionsPageSize=', headers=admin_headers)
    assert resp.status_code == 400


def test_detail_sessions_pagination_contract_keys(client, admin_headers):
    """响应带分页元数据（前端页码器数据源），子任务行键集合不变。"""
    session_row = {'id': 's-1', 'batch_seq': 1, 'batch_input_file': 'r.pdf',
                   'status': 'completed', 'error_message': None,
                   'last_message_preview': None, 'gate_status': None,
                   'gate_error': None}
    with patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value=_detail_payload(sessions=[session_row])):
        resp = client.get(f'{BASE}/b-1', headers=admin_headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['sessionsTotal'] == 6
    assert body['sessionsPage'] == 1
    assert body['sessionsPageSize'] == 20
    assert set(body['sessions'][0]) == {
        'sessionId', 'seq', 'name', 'status', 'error', 'preview',
        'gateStatus', 'gateError'}


def test_detail_returns_contract_fields_only(client, admin_headers):
    """list 端点有 test_list_returns_contract_fields_only 精确断言键集合，detail 端点
    此前只测了 404 分支，_session_out 的输出形状从未被断言过——这类错完全无声，
    表现为抽屉表格整列空白、不报任何错误（前端按 sessionId/seq/name/status/error/
    preview 这几个 prop 取值，键名或取值逻辑错了只是渲染成空白）。

    这条同时钉住 name 字段的 basename 提取逻辑：
    `(batch_input_file or '').replace('\\\\','/').rsplit('/',1)[-1]`，给一个带路径
    分隔符（含反斜杠，模拟 Windows 存储路径）的输入，断言只剩文件名。
    """
    batch_row = {'id': 'b-1', 'name': '报告批', 'status': 'running', 'total': 2,
                 'done': 1, 'failed': 0, 'agent': None, 'model': None,
                 'created_at': None, 'completed_at': None,
                 'owner_username': 'alice', 'source': 'ui'}
    session_row = {'id': 's-1', 'batch_seq': 1,
                   'batch_input_file': 'uploads\\sub\\report.docx',
                   'status': 'completed', 'error_message': None,
                   'last_message_preview': '处理完成'}
    with patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value={'batch': batch_row, 'sessions': [session_row],
                             'sessions_total': 1}):
        resp = client.get(f'{BASE}/b-1', headers=admin_headers)

    assert resp.status_code == 200
    body = resp.get_json()
    assert set(body['batch']) == {
        'batchId', 'name', 'status', 'total', 'done', 'failed', 'agent', 'model',
        'createdAt', 'completedAt', 'ownerUsername', 'source'}
    assert set(body['sessions'][0]) == {
        'sessionId', 'seq', 'name', 'status', 'error', 'preview',
        'gateStatus', 'gateError'}
    assert body['sessions'][0]['name'] == 'report.docx'
    assert body['sessions'][0]['sessionId'] == 's-1'
    assert body['sessions'][0]['seq'] == 1
    assert body['sessions'][0]['preview'] == '处理完成'


def test_child_gate_exposes_status_and_expectations(client, admin_headers):
    """门禁读端点：终态状态 + 期望清单（模式/触发/命中/核对结果）——
    此前读侧零门禁出口，命中在前端不可见（2026-10-13 用户报告）。"""
    from unittest.mock import MagicMock
    sess = {'id': 's-1', 'status': 'completed', 'opencode_session_id': 'oc-1'}
    cur = MagicMock()
    cur.fetchone.return_value = ('passed', None)
    cur.fetchall.return_value = [
        ('禁止回显探针', 'pre', 'before', 'tool', 'bash', 'forbidden-probe',
         1, 0, 1, 'pending', None, None, 'tree'),
        ('读取输入文件', 'post', 'before', 'tool', 'read', 'stock-list', 1, 0, 1,
         'passed', 1, None, 'tree'),
    ]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    with patch('routes.ai_batch_admin.admin_get_child_session',
               return_value=sess), \
            patch('db.get_db', return_value=conn):
        resp = client.get(f'{BASE}/b-1/sessions/s-1/gate', headers=admin_headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['gateStatus'] == 'passed' and body['gateError'] is None
    assert len(body['expectations']) == 2
    e0 = body['expectations'][0]
    assert set(e0) == {'name', 'mode', 'timing', 'checkType', 'tool',
                       'argsPattern', 'minCount', 'firedCount', 'maxChecks',
                       'lastStatus', 'lastEvidence', 'lastCheckedAt', 'scope'}
    assert e0['mode'] == 'pre' and e0['tool'] == 'bash'
    assert body['expectations'][1]['lastStatus'] == 'passed'
    assert body['expectations'][1]['lastEvidence'] == 1


def test_child_gate_not_found_is_404(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_get_child_session',
               return_value=None):
        resp = client.get(f'{BASE}/b-1/sessions/s-x/gate', headers=admin_headers)
    assert resp.status_code == 404


def test_messages_not_found_is_404(client, admin_headers):
    """子任务不属于该批任务时，仓储返回 None -> 端点必须 404。"""
    with patch('routes.ai_batch_admin.admin_get_child_messages', return_value=None):
        resp = client.get(f'{BASE}/b-1/sessions/s-x/messages', headers=admin_headers)
    assert resp.status_code == 404


def test_messages_pass_through_truncation_info(client, admin_headers):
    payload = {'messages': [], 'truncated': True, 'total': 900}
    with patch('routes.ai_batch_admin.admin_get_child_messages', return_value=payload):
        resp = client.get(f'{BASE}/b-1/sessions/s-1/messages', headers=admin_headers)
    body = resp.get_json()
    assert body['truncated'] is True and body['total'] == 900


# --- 重试端点 ---------------------------------------------------------------

def test_retry_uses_the_batch_real_owner_not_the_admin(client, admin_headers):
    """本文件最要紧的一条。

    管理员重试**别人的**批任务时，底层写函数必须收到该批任务真实归属用户的 id。
    传成管理员自己的 id 会让重试静默失效（按归属过滤查不到行，retried 恒为 0），
    而一个只断言 200 的测试对此完全无感。
    """
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reset_failed_to_pending', return_value=2) as rf, \
         patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value={'batch': {'id': 'b-1', 'name': 'n'}, 'sessions': []}), \
         patch('routes.ai_batch_admin.get_worker'), \
         patch('routes.ai_batch_admin.log_operation'):
        resp = client.post(f'{BASE}/b-1/retry-failed', headers=admin_headers)

    assert resp.status_code == 200
    assert resp.get_json() == {'retried': 2}
    assert rf.call_args[0][0] == 'u-owner'      # 归属用户，不是 user-admin
    assert rf.call_args[0][1] == 'b-1'


def test_retry_missing_batch_is_404(client, admin_headers):
    """不同于内部端点的 200 {"retried": 0}：管理工具里静默返回 0 会让 batchId
    打错看起来像"没有失败的子任务"。"""
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value=None), \
         patch('routes.ai_batch_admin.reset_failed_to_pending') as rf:
        resp = client.post(f'{BASE}/b-nope/retry-failed', headers=admin_headers)
    assert resp.status_code == 404
    rf.assert_not_called()


def test_retry_allowed_on_running_batch(client, admin_headers):
    """刻意不设终态门（与对外 API 的 409 相反）。这条正向测试是为了防止日后有人
    照抄对外实现把 409 加回来，悄悄改掉管理场景的语义。"""
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reset_failed_to_pending', return_value=1), \
         patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value={'batch': {'id': 'b-1', 'name': 'n', 'status': 'running'},
                             'sessions': []}), \
         patch('routes.ai_batch_admin.get_worker'), \
         patch('routes.ai_batch_admin.log_operation'):
        resp = client.post(f'{BASE}/b-1/retry-failed', headers=admin_headers)
    assert resp.status_code == 200


def test_retry_notifies_worker_only_when_something_was_reset(client, admin_headers):
    """没重置任何东西就不必唤醒 worker。"""
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reset_failed_to_pending', return_value=0), \
         patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value={'batch': {'id': 'b-1', 'name': 'n'}, 'sessions': []}), \
         patch('routes.ai_batch_admin.get_worker') as gw, \
         patch('routes.ai_batch_admin.log_operation'):
        client.post(f'{BASE}/b-1/retry-failed', headers=admin_headers)
    gw.return_value.notify.assert_not_called()


def test_retry_writes_operation_log(client, admin_headers):
    """管理员代替他人重跑任务却不留痕，出问题无法追溯是谁动的。"""
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reset_failed_to_pending', return_value=3), \
         patch('routes.ai_batch_admin.admin_get_batch_detail',
               return_value={'batch': {'id': 'b-1', 'name': '报告批'}, 'sessions': []}), \
         patch('routes.ai_batch_admin.get_worker'), \
         patch('routes.ai_batch_admin.log_operation') as lg:
        client.post(f'{BASE}/b-1/retry-failed', headers=admin_headers)
    args = lg.call_args[0]
    assert args[1] == 'ai_chat_batch'      # target_type
    assert args[2] == 'b-1'                # target_id


def test_reexecute_uses_the_batch_real_owner(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reexecute_child',
               return_value={'batch': {}, 'sessions': []}) as rx, \
         patch('routes.ai_batch_admin.get_worker'), \
         patch('routes.ai_batch_admin.log_operation'):
        resp = client.post(f'{BASE}/b-1/sessions/s-1/reexecute', headers=admin_headers)
    assert resp.status_code == 200
    assert rx.call_args[0] == ('u-owner', 'b-1', 's-1')


def test_reexecute_non_terminal_child_is_409_not_500(client, admin_headers):
    """repo 对非终态子任务抛 ValueError；必须落成 409，不能裸 500。"""
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reexecute_child',
               side_effect=ValueError('only completed/failed children can be re-executed')), \
         patch('routes.ai_batch_admin.get_worker'), \
         patch('routes.ai_batch_admin.log_operation'):
        resp = client.post(f'{BASE}/b-1/sessions/s-1/reexecute', headers=admin_headers)
    assert resp.status_code == 409
    assert 're-executed' in resp.get_json()['error']


def test_reexecute_missing_child_is_404(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_get_batch_owner', return_value='u-owner'), \
         patch('routes.ai_batch_admin.reexecute_child', return_value=None), \
         patch('routes.ai_batch_admin.get_worker'), \
         patch('routes.ai_batch_admin.log_operation'):
        resp = client.post(f'{BASE}/b-1/sessions/s-1/reexecute', headers=admin_headers)
    assert resp.status_code == 404


# --- 子代理对话（管理员，只读） -----------------------------------------------

def test_admin_subtask_messages_requires_admin(client, dev_headers):
    resp = client.get(f'{BASE}/b-1/sessions/s-1/subtasks/ses_x/messages',
                      headers=dev_headers)
    assert resp.status_code == 403


def test_admin_subtask_messages_not_found_is_404(client, admin_headers):
    with patch('routes.ai_batch_admin.get_subtask_messages', return_value=None):
        resp = client.get(f'{BASE}/b-1/sessions/s-1/subtasks/ses_x/messages',
                          headers=admin_headers)
    assert resp.status_code == 404


def test_admin_subtask_messages_does_not_scope_by_owner(client, admin_headers):
    """管理员路径不传 owner_user_id——鉴权已经在 require_permission 做过，
    子代理数据不按归属过滤（这正是管理员视角存在的意义）。"""
    payload = {'subtask': {'id': 'ses_x', 'agent': 'build', 'description': 'd',
                           'status': 'running'},
              'messages': [], 'truncated': False, 'total': 0}
    with patch('routes.ai_batch_admin.get_subtask_messages', return_value=payload) as gm:
        resp = client.get(f'{BASE}/b-1/sessions/s-1/subtasks/ses_x/messages',
                          headers=admin_headers)
    assert resp.status_code == 200
    assert 'owner_user_id' not in gm.call_args[1]


# --- 子任务批量软删除（2026-12-15） ------------------------------------------

def test_bulk_soft_delete_children_passes_ids_returns_deleted_and_logs(client, admin_headers):
    deleted = [{'sessionId': 's-1', 'seq': 0, 'status': 'failed'},
               {'sessionId': 's-2', 'seq': 1, 'status': 'cancelled'}]
    with patch('routes.ai_batch_admin.admin_soft_delete_children',
               return_value={'deleted': deleted}) as sd, \
         patch('routes.ai_batch_admin.log_operation') as lg:
        resp = client.post(f'{BASE}/b-1/sessions/delete',
                           json={'sessionIds': ['s-1', 's-2']}, headers=admin_headers)
    assert resp.status_code == 200
    assert resp.get_json() == {'deleted': deleted}
    assert sd.call_args[0] == ('b-1', ['s-1', 's-2'])
    args = lg.call_args[0]
    assert args[1] == 'ai_chat_batch' and args[2] == 'b-1'
    assert '2 个子任务' in args[4] and '数据保留' in args[4]


def test_bulk_soft_delete_children_rejects_bad_payload_without_calling_repo(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_soft_delete_children') as sd:
        for body in ({}, {'sessionIds': []}, {'sessionIds': 's-1'},
                     {'sessionIds': ['', 's-1']}, {'sessionIds': [1]},
                     {'sessionIds': ['s-1'] * 501}):
            resp = client.post(f'{BASE}/b-1/sessions/delete', json=body,
                               headers=admin_headers)
            assert resp.status_code == 400, body
    assert sd.call_count == 0


def test_bulk_soft_delete_children_conflict_is_409_and_not_logged(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_soft_delete_children',
               side_effect=ValueError('仅已完成/失败/已取消的子任务可删除;'
                                      '运行中或待运行的请先取消')), \
         patch('routes.ai_batch_admin.log_operation') as lg:
        resp = client.post(f'{BASE}/b-1/sessions/delete',
                           json={'sessionIds': ['s-1']}, headers=admin_headers)
    assert resp.status_code == 409
    assert '先取消' in resp.get_json()['error']
    lg.assert_not_called()


def test_bulk_soft_delete_children_missing_batch_is_404(client, admin_headers):
    with patch('routes.ai_batch_admin.admin_soft_delete_children', return_value=None), \
         patch('routes.ai_batch_admin.log_operation') as lg:
        resp = client.post(f'{BASE}/b-1/sessions/delete',
                           json={'sessionIds': ['s-1']}, headers=admin_headers)
    assert resp.status_code == 404
    lg.assert_not_called()
