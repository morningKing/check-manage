"""API 密钥鉴权的查询短缓存 + last_used_at 节流写（对外查询减压批 ①）。

外部系统高频轮询 Open API 时，`auth.api_key_required` 原先每个请求都借一条
DB 池连接：SELECT api_keys + 无条件 `UPDATE api_keys SET last_used_at`。后者是
热行写——同一把密钥的并发请求在同一行上串行等待，等待期间各自占着池连接。

本文件不碰 DB：用一个记录每次库访问的最小假库，断言「几次请求、几次查库、
UPDATE 长什么样」。可单独跑：`pytest tests/test_api_key_cache.py --noconftest`。
"""
import os
import sys
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import api_key_cache  # noqa: E402

ACTIVE = ('ak-1', '集成密钥', True, 'user-42', 'alice', 'developer')
# 假库不看密钥值；每次运行随机生成，源码里不出现任何固定密钥。
_RUN_NONCE = uuid.uuid4().hex
HDR = {'X-API-Key': 'cm_' + _RUN_NONCE}


class _Db:
    """记录 api_key_required 对 DB 做过的每一次访问。"""

    def __init__(self, row=ACTIVE):
        self.row = row
        self.selects = 0
        self.updates = []          # [(statement, params), ...]

    def _record(self, statement, params=None):
        if statement.lstrip().startswith('SELECT'):
            self.selects += 1
        else:
            self.updates.append((statement, params))

    @contextmanager
    def get_db(self):
        cur = MagicMock()
        cur.execute.side_effect = self._record
        cur.fetchone.side_effect = lambda: self.row
        conn = MagicMock()
        conn.cursor.return_value = cur
        yield conn


def _app(db):
    import auth as auth_mod
    from flask import Flask, g, jsonify

    app = Flask(__name__)

    @app.get('/probe')
    @auth_mod.api_key_required
    def probe():
        return jsonify(getattr(g, 'api_key_info', None))

    return app, auth_mod


def _serve(monkeypatch, db, ttl='3'):
    """起一个把 auth.get_db 接到假库的测试客户端；返回 (client, stop)。"""
    monkeypatch.setenv('API_KEY_CACHE_TTL_SECONDS', ttl)
    api_key_cache.reset_for_tests()
    app, auth_mod = _app(db)
    patcher = patch.object(auth_mod, 'get_db', db.get_db)
    patcher.start()
    return app.test_client(), patcher.stop


# ---------- 查询缓存 ----------

def test_repeated_requests_within_ttl_read_db_once(monkeypatch):
    """TTL 窗口内的重复请求只查库一次——这是轮询减压的主体。"""
    db = _Db()
    client, stop = _serve(monkeypatch, db)
    try:
        for _ in range(20):
            resp = client.get('/probe', headers=HDR)
            assert resp.status_code == 200
            assert resp.get_json() == {
                'id': 'ak-1', 'name': '集成密钥', 'ownerUserId': 'user-42',
                'ownerUsername': 'alice', 'ownerRole': 'developer'}
    finally:
        stop()
    assert db.selects == 1, f'TTL 内 20 次请求应只查库 1 次，实际 {db.selects} 次'


def test_ttl_zero_reads_db_every_time(monkeypatch):
    """env 设 0 = 关闭缓存，每次请求都回库（排障/回退通路）。"""
    db = _Db()
    client, stop = _serve(monkeypatch, db, ttl='0')
    try:
        for _ in range(3):
            assert client.get('/probe', headers=HDR).status_code == 200
    finally:
        stop()
    assert db.selects == 3


def test_expired_entry_is_reloaded(monkeypatch):
    db = _Db()
    clock = {'t': 1000.0}
    monkeypatch.setattr(api_key_cache, '_now', lambda: clock['t'])
    client, stop = _serve(monkeypatch, db)
    try:
        client.get('/probe', headers=HDR)
        clock['t'] += 2.9
        client.get('/probe', headers=HDR)
        assert db.selects == 1, '未到 TTL 不应回库'
        clock['t'] += 0.2
        client.get('/probe', headers=HDR)
    finally:
        stop()
    assert db.selects == 2, '过了 TTL 必须回库重读'


def test_inactive_key_is_not_cached(monkeypatch):
    """停用的密钥不进缓存：重新启用必须即时生效，而不是等 TTL 过期。"""
    db = _Db(('ak-1', 'k', False, 'user-42', 'alice', 'developer'))
    client, stop = _serve(monkeypatch, db)
    try:
        for _ in range(2):
            resp = client.get('/probe', headers=HDR)
            assert resp.status_code == 401
            assert resp.get_json()['error'] == 'API key has been revoked'
    finally:
        stop()
    assert db.selects == 2


def test_invalid_key_is_not_cached(monkeypatch):
    db = _Db(None)
    client, stop = _serve(monkeypatch, db)
    try:
        for _ in range(2):
            resp = client.get('/probe', headers=HDR)
            assert resp.status_code == 401
            assert resp.get_json()['error'] == 'Invalid API key'
    finally:
        stop()
    assert db.selects == 2


# ---------- 失效 ----------

def test_invalidate_by_key_id_forces_reload(monkeypatch):
    db = _Db()
    client, stop = _serve(monkeypatch, db)
    try:
        client.get('/probe', headers=HDR)
        # 库里的属主角色变了（管理员改了用户角色）
        db.row = ('ak-1', '集成密钥', True, 'user-42', 'alice', 'admin')
        assert client.get('/probe', headers=HDR).get_json()['ownerRole'] == 'developer'
        api_key_cache.invalidate('ak-1')
        assert client.get('/probe', headers=HDR).get_json()['ownerRole'] == 'admin'
    finally:
        stop()
    assert db.selects == 2


def test_revoked_key_is_rejected_right_after_invalidate(monkeypatch):
    """管理端点停用密钥后立即失效：下一个请求就是 401，不必等 TTL。"""
    db = _Db()
    client, stop = _serve(monkeypatch, db, ttl='300')
    try:
        assert client.get('/probe', headers=HDR).status_code == 200
        db.row = ('ak-1', '集成密钥', False, 'user-42', 'alice', 'developer')
        api_key_cache.invalidate('ak-1')          # routes/api_keys.py 停用时调用
        resp = client.get('/probe', headers=HDR)
    finally:
        stop()
    assert resp.status_code == 401


def test_invalidate_other_key_does_not_touch_this_key(monkeypatch):
    db = _Db()
    client, stop = _serve(monkeypatch, db)
    try:
        client.get('/probe', headers=HDR)
        api_key_cache.invalidate('ak-other')
        client.get('/probe', headers=HDR)
    finally:
        stop()
    assert db.selects == 1


def test_cache_is_bounded(monkeypatch):
    """被刷大量不同密钥时缓存不能无限长。"""
    monkeypatch.setattr(api_key_cache, '_MAX_ENTRIES', 4)
    db = _Db()
    client, stop = _serve(monkeypatch, db, ttl='300')
    try:
        for i in range(20):
            resp = client.get('/probe', headers={'X-API-Key': f'cm_{_RUN_NONCE}-{i}'})
            assert resp.status_code == 200
    finally:
        stop()
    assert len(api_key_cache._entries) <= 4


# ---------- last_used_at 节流写 ----------

def test_last_used_at_is_a_conditional_write(monkeypatch):
    """UPDATE 必须带时间窗条件：窗口内重复请求不产生热行写。"""
    monkeypatch.setenv('API_KEY_LAST_USED_WRITE_SECONDS', '300')
    db = _Db()
    client, stop = _serve(monkeypatch, db, ttl='0')     # 关缓存 → 每次都走到 UPDATE
    try:
        for _ in range(3):
            assert client.get('/probe', headers=HDR).status_code == 200
    finally:
        stop()
    assert len(db.updates) == 3
    for statement, params in db.updates:
        assert 'UPDATE api_keys SET last_used_at = NOW()' in statement
        assert 'last_used_at IS NULL OR last_used_at <' in statement, (
            'last_used_at 必须条件写，否则同一密钥的并发请求仍会在热行上串行')
        assert params == ('ak-1', 300)


def test_last_used_window_is_configurable(monkeypatch):
    monkeypatch.setenv('API_KEY_LAST_USED_WRITE_SECONDS', '60')
    db = _Db()
    client, stop = _serve(monkeypatch, db, ttl='0')
    try:
        app_key_header = dict(HDR)
        client.get('/probe', headers=app_key_header)
    finally:
        stop()
    assert db.updates[0][1] == ('ak-1', 60)


def test_missing_key_header_skips_db(monkeypatch):
    db = _Db()
    client, stop = _serve(monkeypatch, db)
    try:
        resp = client.get('/probe')
    finally:
        stop()
    assert resp.status_code == 401
    assert db.selects == 0 and db.updates == []


# ---------- 默认值 ----------

def test_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv('API_KEY_CACHE_TTL_SECONDS', raising=False)
    monkeypatch.delenv('API_KEY_LAST_USED_WRITE_SECONDS', raising=False)
    assert api_key_cache.ttl_seconds() == 3.0
    assert api_key_cache.last_used_write_seconds() == 300
    monkeypatch.setenv('API_KEY_CACHE_TTL_SECONDS', '0.5')
    monkeypatch.setenv('API_KEY_LAST_USED_WRITE_SECONDS', '120')
    assert api_key_cache.ttl_seconds() == 0.5
    assert api_key_cache.last_used_write_seconds() == 120
    # 非法值回落默认，而不是让鉴权整体 500
    monkeypatch.setenv('API_KEY_CACHE_TTL_SECONDS', 'abc')
    monkeypatch.setenv('API_KEY_LAST_USED_WRITE_SECONDS', '-5')
    assert api_key_cache.ttl_seconds() == 3.0
    assert api_key_cache.last_used_write_seconds() == 300
