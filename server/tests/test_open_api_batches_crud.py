import os
import sys
from contextlib import contextmanager
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

BASE = '/v1/ai-batches'
HDR = {'X-API-Key': 'cm_x'}


@contextmanager
def _fake_auth_db(mock_conn):
    """同 test_open_api_batches_upload.py 的模式：`auth.py` 在模块顶层
    `from db import get_db` 做了一次性绑定，conftest.py 的 `app` fixture 只
    patch 了 `db.get_db`（不含 `auth.get_db`），所以要让真实的 `api_key_required`
    网关在单独跑本文件时可控，必须单独 patch `auth.get_db`。"""
    yield mock_conn


def _auth_passes(mock_cursor, owner='user-42'):
    """让真实的 auth.api_key_required 网关放行（返回一条 is_active=True 的密钥行）。

    这里返回的 owner 只是让网关本身的 SELECT 有个合理的行可用，不代表测试断言的
    ownerUserId ——各测试仍通过 patch('routes.open_api_batches._current_key', ...)
    单独控制 g.api_key_info 在视图逻辑里的取值，两者互不干扰。
    """
    mock_cursor.fetchone.return_value = ('ak-1', '集成密钥', True, owner, None, None)


def _key(owner='user-42'):
    return {'id': 'ak-1', 'name': 'k', 'ownerUserId': owner}


def _ok_file():
    return {'name': 'a.pdf', 'path': 'batch-staging/user-42/abc/a.pdf'}


def _stage(tmp_path, rel='batch-staging/user-42/abc/a.pdf'):
    """在临时工作区根目录下真实落一个暂存文件。

    创建接口会校验 `files[].path` 指向的文件**当前确实存在**（超过 TTL 被
    _sweep_stale_staging 清掉的路径必须在创建时就被拒），所以走到创建成功那条
    路径的测试必须先把文件放上去。"""
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'pdf')
    return p


def test_create_requires_name_and_prompt(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()):
        resp = client.post(BASE, headers=HDR, json={'files': [_ok_file()]})
    assert resp.status_code == 400


def test_create_allows_empty_files_shell(client, mock_conn, mock_cursor):
    """0 文件合法(空批壳,后续 append 填充):不再 400,照常建批并登记审计日志。"""
    _auth_passes(mock_cursor)
    fake = {'batch': {'id': 'b-shell-1', 'status': 'pending', 'total': 0},
            'sessions': []}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.create_batch', return_value=fake) as mk:
        resp = client.post(BASE, headers=HDR, json={'name': 'n', 'prompt': 'p', 'files': []})
    assert resp.status_code == 201, resp.get_data(as_text=True)
    assert resp.get_json() == {'batchId': 'b-shell-1', 'status': 'pending', 'total': 0}
    assert mk.call_args.kwargs['files'] == []
    assert mk.call_args.kwargs['api_key_id'] == 'ak-1'


def test_create_rejects_foreign_path(client, mock_conn, mock_cursor):
    """核心安全断言：不能引用别人暂存目录里的文件。"""
    _auth_passes(mock_cursor)
    bad = {'name': 'a.pdf', 'path': 'batch-staging/user-99/abc/a.pdf'}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'p', 'files': [bad]})
    assert resp.status_code == 400
    assert '文件路径无效' in resp.get_json()['error']


def test_create_rejects_too_many_files(client, mock_conn, mock_cursor):
    from utils.batch_repo import MAX_FILES_PER_BATCH
    _auth_passes(mock_cursor)
    patch('routes.open_api_batches.get_max_files_per_batch',
          return_value=MAX_FILES_PER_BATCH).start()
    files = [_ok_file() for _ in range(MAX_FILES_PER_BATCH + 1)]
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'p', 'files': files})
    assert resp.status_code == 400
    assert str(MAX_FILES_PER_BATCH) in resp.get_json()['error']


def test_create_rejects_overlong_prompt(client, mock_conn, mock_cursor):
    from routes.open_api_batches import MAX_PROMPT_CHARS
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'x' * (MAX_PROMPT_CHARS + 1),
                                 'files': [_ok_file()]})
    assert resp.status_code == 400


def test_create_rejects_missing_staged_file(client, mock_conn, mock_cursor, tmp_path):
    """path 形状合法（属于本密钥属主、无穿越），但文件已被 TTL 清理 / 从未存在。

    不拦住的话：create 返回 201 → _prepare_workspace 建出空 uploads/ → AI 拿着
    「请先读取 uploads/a.pdf」在空工作区里跑完 → 子任务被标 completed、output 是
    「我读不到文件」这类垃圾，集成方毫无察觉。
    """
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches._workspace_root', return_value=str(tmp_path)), \
         patch('routes.open_api_batches.create_batch',
               return_value={'batch': {'id': 'b-x', 'status': 'pending', 'total': 1},
                             'sessions': []}) as cb, \
         patch('routes.open_api_batches.get_worker'):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'p', 'files': [_ok_file()]})
    assert resp.status_code == 400
    assert '已过期或不存在' in resp.get_json()['error']
    cb.assert_not_called()   # 不能留下一个注定空跑的批任务


def test_create_passes_api_key_id_and_owner(client, mock_conn, mock_cursor, tmp_path):
    _auth_passes(mock_cursor)
    _stage(tmp_path)
    created = {'batch': {'id': 'b-1', 'status': 'pending', 'total': 1}, 'sessions': []}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches._workspace_root', return_value=str(tmp_path)), \
         patch('routes.open_api_batches.create_batch', return_value=created) as cb, \
         patch('routes.open_api_batches.get_worker'):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'p', 'files': [_ok_file()],
                                 'agent': 'build', 'model': 'm'})
    assert resp.status_code == 201
    assert resp.get_json() == {'batchId': 'b-1', 'status': 'pending', 'total': 1}
    assert cb.call_args[0][0] == 'user-42'          # 归属用户
    assert cb.call_args[1]['api_key_id'] == 'ak-1'  # 来源密钥
    assert cb.call_args[1]['agent'] == 'build'


def test_create_rejects_invalid_callback_url(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'p', 'files': [_ok_file()],
                                 'callbackUrl': 'not-a-url'})
    assert resp.status_code == 400
    assert 'callbackUrl' in resp.get_json()['error']


def test_create_passes_callback_fields(client, mock_conn, mock_cursor, tmp_path):
    _auth_passes(mock_cursor)
    _stage(tmp_path)
    created = {'batch': {'id': 'b-1', 'status': 'pending', 'total': 1}, 'sessions': []}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches._workspace_root', return_value=str(tmp_path)), \
         patch('routes.open_api_batches.create_batch', return_value=created) as cb, \
         patch('routes.open_api_batches.get_worker'):
        resp = client.post(BASE, headers=HDR,
                           json={'name': 'n', 'prompt': 'p', 'files': [_ok_file()],
                                 'callbackUrl': 'https://example.com/hook',
                                 'callbackSecret': 's3cret'})
    assert resp.status_code == 201
    assert cb.call_args[1]['callback_url'] == 'https://example.com/hook'
    assert cb.call_args[1]['callback_secret'] == 's3cret'


def test_patch_forwards_callback_fields(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    updated = {'batch': {'id': 'b-1', 'status': 'pending', 'total': 1, 'done': 0,
                         'failed': 0, 'name': 'n', 'agent': None, 'model': None,
                         'callback_url': 'https://example.com/hook',
                         'created_at': None, 'completed_at': None}}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('utils.batch_repo.update_batch_config', return_value=updated) as uc, \
         patch('routes.open_api_batches.get_batch_usage', return_value=None):   # 同上：聚合 SQL 需打桩
        resp = client.patch(f'{BASE}/b-1', headers=HDR,
                            json={'callbackUrl': 'https://example.com/hook',
                                  'callbackSecret': 's3cret'})
    assert resp.status_code == 200
    assert uc.call_args[1]['callback_url'] == 'https://example.com/hook'
    assert uc.call_args[1]['callback_secret'] == 's3cret'
    assert resp.get_json()['callbackUrl'] == 'https://example.com/hook'
    assert 's3cret' not in resp.get_data(as_text=True)


def test_patch_rejects_invalid_callback_url(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()):
        resp = client.patch(f'{BASE}/b-1', headers=HDR, json={'callbackUrl': 'ftp://x'})
    assert resp.status_code == 400


def test_list_is_scoped_to_key(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.list_batches',
               return_value={'items': [], 'total': 0}) as lb:
        resp = client.get(BASE, headers=HDR)
    assert resp.status_code == 200
    assert lb.call_args[1]['api_key_id'] == 'ak-1'


def test_list_page_size_capped_at_100(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.list_batches',
               return_value={'items': [], 'total': 0}) as lb:
        client.get(f'{BASE}?pageSize=9999', headers=HDR)
    assert lb.call_args[1]['page_size'] == 100


def test_detail_not_found_is_404(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.get_batch_detail', return_value=None):
        resp = client.get(f'{BASE}/b-nope', headers=HDR)
    assert resp.status_code == 404


def test_detail_returns_contract_fields_only(client, mock_conn, mock_cursor):
    """不能把 opencode_session_id / workspace_path 这类内部字段吐出去。"""
    _auth_passes(mock_cursor)
    detail = {'batch': {'id': 'b-1', 'name': 'n', 'status': 'running',
                        'total': 3, 'done': 1, 'failed': 0,
                        'agent': 'build', 'model': None,
                        'callback_url': 'https://example.com/hook',
                        'callback_secret': 'top-secret',
                        'created_at': None, 'completed_at': None,
                        'user_id': 'user-42', 'api_key_id': 'ak-1',
                        'prompt': '内部 prompt'},
              'sessions': [{'opencode_session_id': 'oc-1'}]}
    # get_batch_usage 自 2026-12-16 起是一条聚合 SQL（fetchone 解包 5 列），
    # MagicMock 连接给不出可解包的行——本用例只关心对外字段白名单，直接打桩成
    # 「没有用量」；聚合口径的真实 DB 测试见 test_open_api_usage_parity.py。
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.get_batch_detail', return_value=detail), \
         patch('routes.open_api_batches.get_batch_usage', return_value=None):
        resp = client.get(f'{BASE}/b-1', headers=HDR)
    body = resp.get_json()
    # P1 §8.3：generation/queueWaitMs/runningMs/lastProgressAt 为增量扩展；
    # P1-A1 再增 paused/eventCursor/children（per-child 结构化数组）。
    # 内部字段仍绝不外泄——batch.secret/prompt/user_id 等照旧被拦
    assert set(body) == {'batchId', 'name', 'status', 'total', 'done', 'failed',
                         'agent', 'model', 'callbackUrl', 'createdAt', 'completedAt',
                         'generation', 'queueWaitMs', 'runningMs', 'lastProgressAt',
                         'queueAheadCount', 'paused', 'eventCursor', 'children',
                         'usage'}
    assert body['paused'] is False
    assert body['eventCursor'] is None
    assert body['children'] == []
    assert body['callbackUrl'] == 'https://example.com/hook'
    assert 'opencode_session_id' not in resp.get_data(as_text=True)
    assert 'user_id' not in resp.get_data(as_text=True)
    # callback_secret 绝不外泄——这是本用例的核心安全断言。
    assert 'top-secret' not in resp.get_data(as_text=True)
    assert 'callback_secret' not in resp.get_data(as_text=True)
    assert body['queueAheadCount'] is None


def test_detail_pending_returns_queue_ahead_count(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    detail = {'batch': {'id': 'b-1', 'status': 'pending', 'total': 2,
                        'done': 0, 'failed': 0, 'created_at': None,
                        'completed_at': None},
              'sessions': []}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.get_batch_detail', return_value=detail), \
         patch('routes.open_api_batches.get_batch_usage', return_value=None), \
         patch('routes.open_api_batches.batch_queue_ahead_count',
               return_value=5) as qa:
        resp = client.get(f'{BASE}/b-1', headers=HDR)
    assert resp.status_code == 200
    assert resp.get_json()['queueAheadCount'] == 5
    qa.assert_called_once_with('b-1')


def test_detail_pending_queue_ahead_failure_is_null(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    detail = {'batch': {'id': 'b-1', 'status': 'pending', 'total': 1,
                        'done': 0, 'failed': 0, 'created_at': None,
                        'completed_at': None},
              'sessions': []}
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.get_batch_detail', return_value=detail), \
         patch('routes.open_api_batches.get_batch_usage', return_value=None), \
         patch('routes.open_api_batches.batch_queue_ahead_count',
               side_effect=RuntimeError('db down')):
        resp = client.get(f'{BASE}/b-1', headers=HDR)
    assert resp.status_code == 200
    assert resp.get_json()['queueAheadCount'] is None


def test_list_pending_returns_queue_ahead_counts(client, mock_conn, mock_cursor):
    _auth_passes(mock_cursor)
    items = [
        {'id': 'b-p1', 'status': 'pending', 'total': 1, 'done': 0, 'failed': 0,
         'created_at': None, 'completed_at': None},
        {'id': 'b-r1', 'status': 'running', 'total': 1, 'done': 0, 'failed': 0,
         'created_at': None, 'completed_at': None},
    ]
    with patch('auth.get_db', lambda: _fake_auth_db(mock_conn)), \
         patch('routes.open_api_batches._current_key', return_value=_key()), \
         patch('routes.open_api_batches.list_batches',
               return_value={'items': items, 'total': 2}), \
         patch('routes.open_api_batches.get_key_batch_summary',
               return_value=(2, None)), \
         patch('routes.open_api_batches.get_batch_usage', return_value=None), \
         patch('routes.open_api_batches.batch_queue_ahead_counts',
               return_value={'b-p1': 7}) as qam:
        resp = client.get(BASE, headers=HDR)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['items'][0]['queueAheadCount'] == 7
    assert body['items'][1]['queueAheadCount'] is None
    qam.assert_called_once_with(['b-p1'])
