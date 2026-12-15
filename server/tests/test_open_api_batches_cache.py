"""对外批任务列表 / 详情的响应缓存与条件请求（路由级，对外查询减压批 ③④）。

只挂 open_api_batches 蓝图的最小应用 + 打桩的仓储函数，不碰 DB：验证缓存层接到
真实视图之后的行为——命中、304、写后失效、终态续用，以及「指纹先于响应体读取」
这条顺序约定（反了会把已旧的响应判成未变而一直续用）。真实 DB 下的端到端行为见
test_open_api_usage_parity.py 与探针脚本。

可单独跑：`pytest tests/test_open_api_batches_cache.py --noconftest`。
"""
import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

BASE = '/v1/ai-batches'
HDR = {'X-API-Key': 'cm_' + uuid.uuid4().hex}
KEY_ROW = ('ak-1', '集成密钥', True, 'user-42', 'alice', 'developer')
DONE_AT = datetime(2026, 12, 16, 1, 2, 3, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    from utils import api_key_cache, openapi_cache
    monkeypatch.setenv('API_KEY_CACHE_TTL_SECONDS', '0')            # 鉴权每次都走打桩的取行
    monkeypatch.setenv('OPENAPI_CACHE_TTL_SECONDS', '3')
    monkeypatch.setenv('OPENAPI_CACHE_TERMINAL_TTL_SECONDS', '30')
    api_key_cache.reset_for_tests()
    openapi_cache.reset_for_tests()
    yield
    api_key_cache.reset_for_tests()
    openapi_cache.reset_for_tests()


@pytest.fixture
def client():
    import auth as auth_mod
    from flask import Flask
    from routes.open_api_batches import open_api_batches_bp

    app = Flask(__name__)
    app.register_blueprint(open_api_batches_bp)
    app.config['TESTING'] = True
    with patch.object(auth_mod, '_load_api_key_row', return_value=KEY_ROW):
        yield app.test_client()


def _batch(status='running', **overrides):
    b = {'id': 'b-1', 'name': 'n', 'status': status, 'total': 3, 'done': 0, 'failed': 0,
         'agent': None, 'model': None, 'callback_url': None,
         'created_at': None, 'completed_at': None}
    b.update(overrides)
    return b


def _detail(status='running', **overrides):
    return {'batch': _batch(status, **overrides), 'sessions': []}


def _quiet_batch_out(monkeypatch, order=None):
    """把 _batch_out 依赖的三块旁路数据打桩成「空」；给 order 时记录调用先后。"""
    import utils.batch_repo as repo
    import routes.open_api_batches as routes_mod

    def tapped(name, value):
        def fn(batch_id):
            if order is not None:
                order.append(name)
            return value
        return fn

    monkeypatch.setattr(repo, 'get_batch_progress_ext', tapped('ext', {}))
    monkeypatch.setattr(routes_mod, 'get_batch_usage', tapped('usage', None))
    monkeypatch.setattr(routes_mod, 'get_children_progress', tapped('children', []))


def _detail_deps(monkeypatch, status='running', **overrides):
    import routes.open_api_batches as routes_mod
    _quiet_batch_out(monkeypatch)
    monkeypatch.setattr(routes_mod, 'get_batch_detail',
                        lambda *a, **k: _detail(status, **overrides))


def _clock(monkeypatch, start=0.0):
    from utils import openapi_cache
    clock = {'t': start}
    monkeypatch.setattr(openapi_cache, '_now', lambda: clock['t'])
    return clock


# ---------- 详情：短缓存 ----------

def test_detail_within_ttl_does_not_query_again(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _detail_deps(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail', return_value=_detail()) as gd:
        first = client.get(f'{BASE}/b-1', headers=HDR)
        second = client.get(f'{BASE}/b-1', headers=HDR)
    assert first.status_code == 200 and second.status_code == 200
    assert gd.call_count == 1, 'TTL 内第二次请求不应再查库'
    assert (first.headers['X-Cache'], second.headers['X-Cache']) == ('MISS', 'HIT')
    assert second.get_json() == first.get_json()


def test_detail_supports_conditional_get(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _detail_deps(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail', return_value=_detail()) as gd:
        etag = client.get(f'{BASE}/b-1', headers=HDR).headers['ETag']
        resp = client.get(f'{BASE}/b-1', headers={**HDR, 'If-None-Match': etag})
    assert resp.status_code == 304 and resp.get_data() == b''
    assert resp.headers['ETag'] == etag
    assert gd.call_count == 1


def test_detail_404_is_not_cached(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _quiet_batch_out(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail', return_value=None) as gd:
        for _ in range(2):
            resp = client.get(f'{BASE}/b-nope', headers=HDR)
            assert resp.status_code == 404 and 'X-Cache' not in resp.headers
    assert gd.call_count == 2


def test_running_batch_detail_is_recomputed_after_ttl(client, monkeypatch):
    """在跑的批次不走续用：过期就重算，也不取指纹。"""
    import routes.open_api_batches as routes_mod
    _detail_deps(monkeypatch)
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail', return_value=_detail('running')) as gd, \
         patch.object(routes_mod, 'get_batch_children_summary') as summary:
        client.get(f'{BASE}/b-1', headers=HDR)
        clock['t'] = 4.0
        client.get(f'{BASE}/b-1', headers=HDR)
    assert gd.call_count == 2
    summary.assert_not_called()


# ---------- 详情：终态批次续用 ----------

def test_terminal_batch_detail_is_reused_while_stamp_unchanged(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    from utils.batch_repo import batch_stamp
    children = (3, 0, DONE_AT, 2)
    b = _batch('completed', done=3, completed_at=DONE_AT)
    _detail_deps(monkeypatch, 'completed', done=3, completed_at=DONE_AT)
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail', return_value=_detail(**b)) as gd, \
         patch.object(routes_mod, 'get_batch_children_summary', return_value=children) as summ, \
         patch.object(routes_mod, 'get_batch_stamp',
                      return_value=batch_stamp(('completed', DONE_AT, 3, 3, 0), children)) as stamp:
        client.get(f'{BASE}/b-1', headers=HDR)
        clock['t'] = 10.0                      # 过了短窗口，指纹未变 → 续用
        resp = client.get(f'{BASE}/b-1', headers=HDR)
    assert resp.headers['X-Cache'] == 'HIT'
    assert gd.call_count == 1
    assert summ.call_count == 1 and stamp.call_count == 1
    assert stamp.call_args.args == ('user-42', 'b-1', 'ak-1')


def test_terminal_batch_detail_is_recomputed_when_stamp_changed(client, monkeypatch):
    """界面上对已完成的批次点了重试：批行变了，必须重算而不是续用旧的 completed。"""
    import routes.open_api_batches as routes_mod
    from utils.batch_repo import batch_stamp
    children = (3, 0, DONE_AT, 2)
    _detail_deps(monkeypatch, 'completed', done=3, completed_at=DONE_AT)
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail', return_value=_detail('completed', **{'done': 3, 'completed_at': DONE_AT})) as gd, \
         patch.object(routes_mod, 'get_batch_children_summary', return_value=children), \
         patch.object(routes_mod, 'get_batch_stamp',
                      return_value=batch_stamp(('running', None, 3, 0, 0), (3, 3, None, 2))):
        client.get(f'{BASE}/b-1', headers=HDR)
        clock['t'] = 10.0
        resp = client.get(f'{BASE}/b-1', headers=HDR)
    assert resp.headers['X-Cache'] == 'MISS'
    assert gd.call_count == 2


def test_terminal_batch_deleted_after_caching_is_404(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    from utils.batch_repo import batch_stamp
    children = (3, 0, DONE_AT, 2)
    _detail_deps(monkeypatch, 'completed', done=3, completed_at=DONE_AT)
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail',
                      side_effect=[_detail('completed', done=3, completed_at=DONE_AT), None]), \
         patch.object(routes_mod, 'get_batch_children_summary', return_value=children), \
         patch.object(routes_mod, 'get_batch_stamp', return_value=None):
        assert client.get(f'{BASE}/b-1', headers=HDR).status_code == 200
        clock['t'] = 10.0
        assert client.get(f'{BASE}/b-1', headers=HDR).status_code == 404


def test_detail_stamp_is_read_before_the_rest_of_the_body(client, monkeypatch):
    """顺序约定：指纹输入（子任务汇总）必须先于 usage / 扩展字段 / children 读取。"""
    import routes.open_api_batches as routes_mod
    order = []
    _quiet_batch_out(monkeypatch, order)
    b = _batch('completed', done=3, completed_at=DONE_AT)

    def summary(batch_id):
        order.append('summary')
        return (3, 0, DONE_AT, 2)

    monkeypatch.setattr(routes_mod, 'get_batch_children_summary', summary)
    monkeypatch.setattr(routes_mod, 'get_batch_detail', lambda *a, **k: _detail(**b))
    assert client.get(f'{BASE}/b-1', headers=HDR).status_code == 200
    assert order.index('summary') < order.index('usage')
    assert order.index('summary') < order.index('ext')
    assert order.index('summary') < order.index('children')


def test_stamp_failure_does_not_break_detail(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _detail_deps(monkeypatch, 'completed', completed_at=DONE_AT)
    with patch.object(routes_mod, 'get_batch_children_summary', side_effect=RuntimeError('db down')):
        resp = client.get(f'{BASE}/b-1', headers=HDR)
    assert resp.status_code == 200 and resp.get_json()['status'] == 'completed'


# ---------- 写后失效 ----------

def test_cancel_invalidates_cached_detail(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _quiet_batch_out(monkeypatch)
    with patch.object(routes_mod, 'get_batch_detail',
                      side_effect=[_detail('running'), _detail('running', done=1)]) as gd, \
         patch.object(routes_mod, 'cancel_batch', return_value=_detail('running')) as cb, \
         patch.object(routes_mod, 'get_worker'), \
         patch.object(routes_mod, 'log_api_operation'):
        client.get(f'{BASE}/b-1', headers=HDR)
        assert client.post(f'{BASE}/b-1/cancel', headers=HDR).status_code == 200
        after = client.get(f'{BASE}/b-1', headers=HDR)
    assert cb.call_args.kwargs['api_key_id'] == 'ak-1'
    assert gd.call_count == 2, '「改完立刻查」必须重新读库'
    assert after.get_json()['done'] == 1


# ---------- 列表 ----------

def _rows(*statuses):
    return [_batch(s, id=f'b-{i}', completed_at=DONE_AT if s == 'completed' else None)
            for i, s in enumerate(statuses)]


def test_list_within_ttl_does_not_query_again(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _quiet_batch_out(monkeypatch)
    data = {'items': _rows('completed', 'completed'), 'total': 2}
    with patch.object(routes_mod, 'list_batches', return_value=data) as lb, \
         patch.object(routes_mod, 'get_key_batch_summary', return_value=(2, DONE_AT)):
        first = client.get(BASE, headers=HDR)
        second = client.get(BASE, headers=HDR)
    assert first.status_code == 200
    assert lb.call_count == 1
    assert (first.headers['X-Cache'], second.headers['X-Cache']) == ('MISS', 'HIT')
    assert second.get_json() == first.get_json()


def test_list_summary_is_read_before_the_page_rows(client, monkeypatch):
    """批次数/最新创建时间必须先于页内数据读取（顺序约定，见视图注释）。"""
    import routes.open_api_batches as routes_mod
    order = []
    _quiet_batch_out(monkeypatch)

    def summary(user_id, api_key_id):
        order.append('summary')
        return (0, None)

    def list_batches(*a, **k):
        order.append('rows')
        return {'items': [], 'total': 0}

    monkeypatch.setattr(routes_mod, 'get_key_batch_summary', summary)
    monkeypatch.setattr(routes_mod, 'list_batches', list_batches)
    client.get(BASE, headers=HDR)
    assert order == ['summary', 'rows']


def test_all_terminal_list_is_reused_while_unchanged(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    from utils.batch_repo import batch_list_stamp, batch_row_stamp
    _quiet_batch_out(monkeypatch)
    data = {'items': _rows('completed', 'completed'), 'total': 2}
    rows = [batch_row_stamp('b-0', 'completed', DONE_AT, 3, 0, 0),
            batch_row_stamp('b-1', 'completed', DONE_AT, 3, 0, 0)]
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'list_batches', return_value=data) as lb, \
         patch.object(routes_mod, 'get_key_batch_summary', return_value=(2, DONE_AT)), \
         patch.object(routes_mod, 'get_batch_rows_stamp', return_value=rows) as row_stamp:
        client.get(BASE, headers=HDR)
        clock['t'] = 10.0
        resp = client.get(BASE, headers=HDR)
    assert resp.headers['X-Cache'] == 'HIT'
    assert lb.call_count == 1
    assert row_stamp.call_args.args == ('user-42', 'ak-1', ['b-0', 'b-1'])


def test_list_with_running_batch_is_recomputed_after_ttl(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _quiet_batch_out(monkeypatch)
    data = {'items': _rows('completed', 'running'), 'total': 2}
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'list_batches', return_value=data) as lb, \
         patch.object(routes_mod, 'get_key_batch_summary', return_value=(2, DONE_AT)), \
         patch.object(routes_mod, 'get_batch_rows_stamp') as row_stamp:
        client.get(BASE, headers=HDR)
        clock['t'] = 10.0
        client.get(BASE, headers=HDR)
    assert lb.call_count == 2
    row_stamp.assert_not_called()


def test_list_recomputed_when_a_batch_was_added_by_the_ai_session(client, monkeypatch):
    """AI 会话里也能创建绑定密钥的批次，不经过本蓝图的失效钩子——
    只能靠「批次数」的变化发现。"""
    import routes.open_api_batches as routes_mod
    from utils.batch_repo import batch_row_stamp
    _quiet_batch_out(monkeypatch)
    data = {'items': _rows('completed', 'completed'), 'total': 2}
    rows = [batch_row_stamp('b-0', 'completed', DONE_AT, 3, 0, 0),
            batch_row_stamp('b-1', 'completed', DONE_AT, 3, 0, 0)]
    clock = _clock(monkeypatch)
    with patch.object(routes_mod, 'list_batches', return_value=data) as lb, \
         patch.object(routes_mod, 'get_key_batch_summary',
                      side_effect=[(2, DONE_AT), (3, DONE_AT)]), \
         patch.object(routes_mod, 'get_batch_rows_stamp', return_value=rows):
        client.get(BASE, headers=HDR)
        clock['t'] = 10.0
        resp = client.get(BASE, headers=HDR)
    assert resp.headers['X-Cache'] == 'MISS'
    assert lb.call_count == 2


def test_cancel_invalidates_cached_list(client, monkeypatch):
    import routes.open_api_batches as routes_mod
    _quiet_batch_out(monkeypatch)
    data = {'items': _rows('completed', 'completed'), 'total': 2}
    with patch.object(routes_mod, 'list_batches', return_value=data) as lb, \
         patch.object(routes_mod, 'get_key_batch_summary', return_value=(2, DONE_AT)), \
         patch.object(routes_mod, 'cancel_batch', return_value=_detail('running')), \
         patch.object(routes_mod, 'get_worker'), \
         patch.object(routes_mod, 'log_api_operation'):
        client.get(BASE, headers=HDR)
        client.post(f'{BASE}/b-0/cancel', headers=HDR)
        resp = client.get(BASE, headers=HDR)
    assert resp.headers['X-Cache'] == 'MISS'
    assert lb.call_count == 2
