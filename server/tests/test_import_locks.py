"""M3：导入锁状态 API 与「独占模式」（全系统只读）集成测试。"""
import os
import sys

import psycopg2
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from config import DB_CONFIG  # noqa: E402
import db as _db_module  # noqa: E402
from auth import create_token  # noqa: E402

A = '_t_lock_a'
B = '_t_lock_b'
FIELDS = [
    {'fieldName': 'name', 'label': '名称', 'controlType': 'text', 'order': 1},
]


@pytest.fixture
def client():
    from app import app as flask_app
    for mod_name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        if getattr(mod, 'get_db', None) is not None and (
            mod_name.startswith('routes.') or mod_name.startswith('utils.') or mod_name == 'auth'
        ):
            try:
                mod.get_db = _db_module.get_db
            except (AttributeError, TypeError):
                pass
    flask_app.config['TESTING'] = True
    return flask_app.test_client()


def _headers():
    token = create_token({'id': 'admin', 'username': 'admin', 'role': 'admin'})
    return {'Authorization': f'Bearer {token}'}


def _conn():
    return psycopg2.connect(**DB_CONFIG)


def _cleanup():
    conn = _conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM import_job_rows WHERE job_id IN "
                "(SELECT id FROM import_jobs WHERE collection = ANY(%s))", ([A, B],))
    cur.execute('DELETE FROM import_jobs WHERE collection = ANY(%s)', ([A, B],))
    for coll in (A, B):
        cur.execute('DELETE FROM dynamic_data WHERE collection = %s', (coll,))
        cur.execute('DELETE FROM import_run_failures WHERE run_id IN '
                    '(SELECT id FROM import_runs WHERE collection = %s)', (coll,))
        cur.execute('DELETE FROM import_runs WHERE collection = %s', (coll,))
        cur.execute('DELETE FROM page_configs WHERE id = %s', (f'page-{coll}',))
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _around_each(tmp_path, monkeypatch):
    _cleanup()
    import ai.sessions.import_engine as ie
    monkeypatch.setattr(ie, 'STAGING_ROOT', str(tmp_path))
    conn = _conn()
    cur = conn.cursor()
    for coll in (A, B):
        cur.execute('INSERT INTO page_configs (id, name, fields) VALUES (%s, %s, %s)',
                    (f'page-{coll}', coll, psycopg2.extras.Json(FIELDS)))
    conn.commit()
    conn.close()
    from ai.sessions.import_lock import refresh_active_from_db
    refresh_active_from_db()
    yield
    _cleanup()
    refresh_active_from_db()


def _insert_active_job(collection, scope='collection', job_id=None):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO import_jobs (id, page_id, collection, branch_id, status, options, "
        "heartbeat_at) VALUES (%s, %s, %s, 'main', 'importing', %s, NOW())",
        (job_id or f'impjob-lock-{collection}-{scope}', f'page-{collection}',
         collection, psycopg2.extras.Json({'lockScope': scope})))
    conn.commit()
    conn.close()
    from ai.sessions.import_lock import refresh_active_from_db
    refresh_active_from_db()


def _create_job(client, collection, scope=None):
    options = {'lockScope': scope} if scope else {}
    return client.post('/importJobs', json={
        'pageId': f'page-{collection}',
        'files': [{'name': 'a.xlsx', 'bytes': 100, 'chunks': 1}],
        'options': options,
    }, headers=_headers())


def test_collection_lock_is_listed_and_blocks_only_that_page(client):
    _insert_active_job(A, 'collection')

    payload = client.get('/importLocks', headers=_headers()).get_json()
    assert payload['systemLocked'] is False
    assert [l['collection'] for l in payload['locks']] == [A]
    assert payload['locks'][0]['scope'] == 'collection'

    blocked = client.post(f'/{A}', json={'id': 'lock-a-1', 'name': 'x'}, headers=_headers())
    assert blocked.status_code == 423
    assert blocked.get_json()['error']['scope'] == 'collection'

    allowed = client.post(f'/{B}', json={'id': 'lock-b-1', 'name': 'y'}, headers=_headers())
    assert allowed.status_code == 201, allowed.get_data(as_text=True)


def test_system_lock_blocks_every_collection_and_new_jobs(client):
    _insert_active_job(A, 'system')

    payload = client.get('/importLocks', headers=_headers()).get_json()
    assert payload['systemLocked'] is True
    assert payload['locks'][0]['scope'] == 'system'

    blocked = client.post(f'/{B}', json={'id': 'lock-b-2', 'name': 'z'}, headers=_headers())
    assert blocked.status_code == 423
    assert blocked.get_json()['error']['scope'] == 'system'

    # 独占期间不允许创建新任务（任意集合）
    resp = _create_job(client, B)
    assert resp.status_code == 409
    assert '独占' in resp.get_json()['error']


def test_system_scope_requires_idle_system(client):
    _insert_active_job(A, 'collection')
    resp = _create_job(client, B, scope='system')
    assert resp.status_code == 409
    assert '独占' in resp.get_json()['error']


def test_invalid_lock_scope_rejected(client):
    resp = _create_job(client, A, scope='everything')
    assert resp.status_code == 400
    assert 'lockScope' in resp.get_json()['error']


def test_import_locks_requires_login(client):
    assert client.get('/importLocks').status_code == 401
