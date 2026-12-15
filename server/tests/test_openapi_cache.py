"""对外查询响应缓存 + 条件请求（ETag/304）的单元测试（对外查询减压批 ③④）。

不碰 DB：最小 Flask 应用 + 会计数的假视图，直接验证 utils/openapi_cache 的
缓存命中、按密钥隔离、写后失效、终态续用与 304 语义。接入对外批任务蓝图后的
路由级行为见 test_open_api_batches_cache.py。

可单独跑：`pytest tests/test_openapi_cache.py --noconftest`。
"""
import os
import sys
from functools import wraps

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import openapi_cache as oc  # noqa: E402

KEY1 = {'X-Key-Id': 'k1'}
KEY2 = {'X-Key-Id': 'k2'}


class Rig:
    """会计数的假视图：body / 终态标记 / 指纹都由 state 控制，便于在请求之间改。"""

    def __init__(self):
        self.calls = 0
        self.revalidate_calls = 0
        self.state = {'body': 'v1', 'status': 200, 'terminal': False, 'stamp': ('s1',)}

    def view(self):
        from flask import g, jsonify
        self.calls += 1
        g.openapi_cache_terminal = self.state['terminal']
        g.openapi_cache_stamp = self.state['stamp']
        payload = jsonify({'body': self.state['body'], 'key': g.api_key_info['id']})
        return payload, self.state['status']

    def revalidate(self, entry):
        self.revalidate_calls += 1
        if self.state.get('revalidate_raises'):
            raise RuntimeError('db down')
        return self.state['stamp']


def _client(monkeypatch, rig, ttl='3', terminal_ttl='30'):
    from flask import Flask, g, jsonify, request

    monkeypatch.setenv('OPENAPI_CACHE_TTL_SECONDS', ttl)
    monkeypatch.setenv('OPENAPI_CACHE_TERMINAL_TTL_SECONDS', terminal_ttl)
    oc.reset_for_tests()
    app = Flask(__name__)

    def mark_key(view):
        """模拟鉴权装饰器：在缓存层之前把密钥信息放进 g（顺序与生产一致）。"""
        @wraps(view)
        def wrapper(*args, **kwargs):
            g.api_key_info = {'id': request.headers.get('X-Key-Id', 'k1')}
            return view(*args, **kwargs)
        return wrapper

    @app.route('/x', methods=['GET', 'HEAD'])
    @mark_key
    @oc.cached(revalidate=rig.revalidate)
    def x():
        return rig.view()

    @app.post('/mutate')
    @mark_key
    def mutate():
        if request.args.get('fail'):
            return jsonify({'code': 'CONFLICT'}), 409
        return jsonify({'ok': True})

    @app.get('/raw')
    @mark_key
    @oc.cached()
    def raw():
        rig.calls += 1
        return {'raw': True}          # 非 Response 返回值：不缓存，原样交回 Flask

    app.after_request(oc.bust_on_mutation)
    return app.test_client()


# ---------- 短缓存 ----------

def test_repeated_request_within_ttl_does_not_call_view_again(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    first = client.get('/x', headers=KEY1)
    second = client.get('/x', headers=KEY1)
    assert rig.calls == 1, 'TTL 内第二次请求不应再进视图'
    assert first.headers['X-Cache'] == 'MISS' and second.headers['X-Cache'] == 'HIT'
    assert second.get_json() == first.get_json()
    assert second.headers['ETag'] == first.headers['ETag']


def test_cache_is_isolated_per_api_key(monkeypatch):
    """对外数据严格按密钥隔离，缓存不能成为跨密钥读到对方数据的旁路。"""
    rig = Rig()
    client = _client(monkeypatch, rig)
    assert client.get('/x', headers=KEY1).get_json()['key'] == 'k1'
    other = client.get('/x', headers=KEY2)
    assert other.get_json()['key'] == 'k2'
    assert rig.calls == 2


def test_query_string_is_part_of_cache_key(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    client.get('/x?a=1', headers=KEY1)
    client.get('/x?a=2', headers=KEY1)
    assert rig.calls == 2, '不同查询串是不同资源'
    third = client.get('/x?a=1&b=2', headers=KEY1)
    assert rig.calls == 3
    # 参数顺序不同、内容相同 → 同一条缓存
    reordered = client.get('/x?b=2&a=1', headers=KEY1)
    assert reordered.headers['X-Cache'] == 'HIT'
    assert rig.calls == 3


def test_ttl_expiry_recomputes(monkeypatch):
    rig = Rig()
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    clock['t'] = 2.9
    client.get('/x', headers=KEY1)
    assert rig.calls == 1
    clock['t'] = 3.1
    client.get('/x', headers=KEY1)
    assert rig.calls == 2


def test_ttl_zero_disables_cache_and_etag(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig, ttl='0')
    for _ in range(2):
        resp = client.get('/x', headers=KEY1)
        assert 'ETag' not in resp.headers and 'X-Cache' not in resp.headers
    assert rig.calls == 2


def test_non_200_responses_are_not_cached(monkeypatch):
    rig = Rig()
    rig.state['status'] = 404
    client = _client(monkeypatch, rig)
    for _ in range(2):
        resp = client.get('/x', headers=KEY1)
        assert resp.status_code == 404 and 'X-Cache' not in resp.headers
    assert rig.calls == 2


def test_non_response_return_values_pass_through(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    for _ in range(2):
        resp = client.get('/raw', headers=KEY1)
        assert resp.status_code == 200 and resp.get_json() == {'raw': True}
        assert 'ETag' not in resp.headers
    assert rig.calls == 2


def test_oversized_body_is_not_cached_but_still_gets_etag(monkeypatch):
    monkeypatch.setattr(oc, '_MAX_BODY_BYTES', 64)
    rig = Rig()
    rig.state['body'] = 'x' * 200
    client = _client(monkeypatch, rig)
    first = client.get('/x', headers=KEY1)
    second = client.get('/x', headers=KEY1)
    assert rig.calls == 2 and second.headers['X-Cache'] == 'MISS'
    assert first.headers['ETag'] == second.headers['ETag']


def test_cache_is_bounded_by_entry_count(monkeypatch):
    monkeypatch.setattr(oc, '_MAX_ENTRIES', 4)
    rig = Rig()
    client = _client(monkeypatch, rig)
    for i in range(20):
        client.get(f'/x?i={i}', headers=KEY1)
    assert len(oc._entries) <= 4
    assert oc._total_bytes == sum(len(e.body) for e in oc._entries.values())


# ---------- 写后失效 ----------

def test_mutation_by_same_key_invalidates_its_cache(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    rig.state['body'] = 'v2'
    assert client.post('/mutate', headers=KEY1).status_code == 200
    after = client.get('/x', headers=KEY1)
    assert rig.calls == 2, '「改完立刻查」必须读到新状态'
    assert after.get_json()['body'] == 'v2'


def test_failed_mutation_still_invalidates(monkeypatch):
    """失败的写请求也可能已经改了一部分（取消已生效、删除收敛超时 409）。"""
    rig = Rig()
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    assert client.post('/mutate?fail=1', headers=KEY1).status_code == 409
    client.get('/x', headers=KEY1)
    assert rig.calls == 2


def test_mutation_by_another_key_keeps_this_cache(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    client.post('/mutate', headers=KEY2)
    assert client.get('/x', headers=KEY1).headers['X-Cache'] == 'HIT'
    assert rig.calls == 1


def test_reads_do_not_invalidate(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    client.get('/x', headers=KEY1)
    assert client.post('/mutate', headers=KEY1).status_code == 200
    client.get('/x', headers=KEY1)
    assert rig.calls == 2


# ---------- ETag / 304 ----------

def test_response_carries_conditional_headers(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    resp = client.get('/x', headers=KEY1)
    assert resp.headers['ETag'].startswith('W/"')
    assert resp.headers['Cache-Control'] == 'private, no-cache'
    assert resp.headers['Vary'] == 'X-API-Key'


def test_if_none_match_on_cache_hit_is_304(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    etag = client.get('/x', headers=KEY1).headers['ETag']
    resp = client.get('/x', headers={**KEY1, 'If-None-Match': etag})
    assert resp.status_code == 304
    assert resp.get_data() == b''
    assert resp.headers['ETag'] == etag and resp.headers['X-Cache'] == 'HIT'


def test_if_none_match_on_recompute_with_same_body_is_304(monkeypatch):
    """缓存已作废但内容没变：视图重算后仍回 304，调用方可继续用本地副本。"""
    rig = Rig()
    client = _client(monkeypatch, rig)
    etag = client.get('/x', headers=KEY1).headers['ETag']
    client.post('/mutate', headers=KEY1)              # 作废缓存，内容不变
    resp = client.get('/x', headers={**KEY1, 'If-None-Match': etag})
    assert rig.calls == 2 and resp.status_code == 304
    assert resp.headers['X-Cache'] == 'MISS'


def test_if_none_match_mismatch_returns_new_body(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    etag = client.get('/x', headers=KEY1).headers['ETag']
    rig.state['body'] = 'v2'
    client.post('/mutate', headers=KEY1)
    resp = client.get('/x', headers={**KEY1, 'If-None-Match': etag})
    assert resp.status_code == 200 and resp.get_json()['body'] == 'v2'


def test_if_none_match_accepts_star_and_strong_form(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    etag = client.get('/x', headers=KEY1).headers['ETag']
    assert client.get('/x', headers={**KEY1, 'If-None-Match': '*'}).status_code == 304
    # 服务端发弱标记，调用方按规范回传去 W/ 的写法也要能匹配
    assert client.get('/x', headers={**KEY1, 'If-None-Match': etag[2:]}).status_code == 304
    assert client.get('/x', headers={**KEY1, 'If-None-Match': '"nope", ' + etag}).status_code == 304


def test_head_shares_the_cache_entry(monkeypatch):
    rig = Rig()
    client = _client(monkeypatch, rig)
    head = client.head('/x', headers=KEY1)
    assert head.status_code == 200 and head.get_data() == b'' and head.headers['ETag']
    resp = client.get('/x', headers={**KEY1, 'If-None-Match': head.headers['ETag']})
    assert resp.status_code == 304 and rig.calls == 1


# ---------- 终态批次续用 ----------

def test_terminal_entry_is_reused_after_ttl_while_stamp_unchanged(monkeypatch):
    rig = Rig()
    rig.state.update(terminal=True, stamp=('s1',))
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    clock['t'] = 10.0                       # 过了 3s 短窗口，仍在 30s 续用期内
    resp = client.get('/x', headers=KEY1)
    assert resp.headers['X-Cache'] == 'HIT'
    assert rig.calls == 1 and rig.revalidate_calls == 1
    clock['t'] = 31.0                       # 超过续用上限
    assert client.get('/x', headers=KEY1).headers['X-Cache'] == 'MISS'
    assert rig.calls == 2


def test_terminal_entry_is_recomputed_when_stamp_changed(monkeypatch):
    rig = Rig()
    rig.state.update(terminal=True, stamp=('s1',))
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    rig.state['stamp'] = ('s2',)             # 批次在界面上被重试等：指纹变了
    clock['t'] = 10.0
    assert client.get('/x', headers=KEY1).headers['X-Cache'] == 'MISS'
    assert rig.calls == 2


def test_non_terminal_entry_is_never_reused_beyond_ttl(monkeypatch):
    rig = Rig()                              # terminal=False，指纹不变也不续用
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    clock['t'] = 10.0
    client.get('/x', headers=KEY1)
    assert rig.calls == 2 and rig.revalidate_calls == 0


def test_terminal_reuse_can_be_disabled(monkeypatch):
    rig = Rig()
    rig.state.update(terminal=True, stamp=('s1',))
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig, terminal_ttl='0')
    client.get('/x', headers=KEY1)
    clock['t'] = 4.0
    client.get('/x', headers=KEY1)
    assert rig.calls == 2


def test_revalidate_failure_falls_back_to_recompute(monkeypatch):
    """指纹查询失败不能连累接口，也不能被当成「未变」。"""
    rig = Rig()
    rig.state.update(terminal=True, stamp=('s1',), revalidate_raises=True)
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    clock['t'] = 10.0
    resp = client.get('/x', headers=KEY1)
    assert resp.status_code == 200 and rig.calls == 2


def test_terminal_entry_without_stamp_is_not_reused(monkeypatch):
    rig = Rig()
    rig.state.update(terminal=True, stamp=None)
    clock = {'t': 0.0}
    monkeypatch.setattr(oc, '_now', lambda: clock['t'])
    client = _client(monkeypatch, rig)
    client.get('/x', headers=KEY1)
    clock['t'] = 10.0
    client.get('/x', headers=KEY1)
    assert rig.calls == 2


# ---------- 默认值 ----------

def test_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv('OPENAPI_CACHE_TTL_SECONDS', raising=False)
    monkeypatch.delenv('OPENAPI_CACHE_TERMINAL_TTL_SECONDS', raising=False)
    assert oc.ttl_seconds() == 3.0
    assert oc.terminal_ttl_seconds() == 30.0
    monkeypatch.setenv('OPENAPI_CACHE_TTL_SECONDS', '10')
    monkeypatch.setenv('OPENAPI_CACHE_TERMINAL_TTL_SECONDS', '0')
    assert oc.ttl_seconds() == 10.0
    assert oc.terminal_ttl_seconds() == 0.0
    # 非法值回落默认，而不是让接口 500
    monkeypatch.setenv('OPENAPI_CACHE_TTL_SECONDS', 'abc')
    monkeypatch.setenv('OPENAPI_CACHE_TERMINAL_TTL_SECONDS', '-1')
    assert oc.ttl_seconds() == 3.0
    assert oc.terminal_ttl_seconds() == 30.0
