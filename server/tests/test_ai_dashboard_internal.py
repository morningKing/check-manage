"""/ai/dashboard-internal/execute 内部转发端点测试（真实测试库）。

覆盖：内部令牌/方法/白名单、用户可见性、admin.dashboards 权限透传、
GET/PUT 私有仪表盘归属校验、布局写入。
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def _internal_headers():
    from config import MCP_INTERNAL_TOKEN
    return {'X-Internal-Token': MCP_INTERNAL_TOKEN, 'Content-Type': 'application/json'}


def _execute(client, payload, headers=None):
    return client.post('/ai/dashboard-internal/execute', json=payload,
                       headers=headers or _internal_headers())


@pytest.fixture
def setup_app(db_conn):
    import db as db_module
    db_module.pool = None
    suffix = uuid.uuid4().hex[:8]
    uid_admin = f'u-dashint-a-{suffix}'
    uid_dev = f'u-dashint-d-{suffix}'
    uid_other = f'u-dashint-o-{suffix}'
    ids = {k: f'dash-int-{k}-{suffix}' for k in ('global', 'admin', 'other')}
    with db_conn.cursor() as cur:
        for uid, name, role in ((uid_admin, 'dashint-a-' + suffix, 'admin'),
                                (uid_dev, 'dashint-d-' + suffix, 'developer'),
                                (uid_other, 'dashint-o-' + suffix, 'admin')):
            cur.execute(
                "INSERT INTO users (id, username, password_hash, display_name, role) "
                "VALUES (%s,%s,'x',%s,%s)", (uid, name, name, role))
        rows = [
            (ids['global'], '内部全局盘', uid_admin, True),
            (ids['admin'], '内部私有盘', uid_admin, False),
            (ids['other'], '他人私有盘', uid_other, False),
        ]
        for dash_id, name, owner, is_global in rows:
            cur.execute(
                "INSERT INTO dashboards (id, name, description, layout, owner_id, is_global) "
                "VALUES (%s,%s,'',%s,%s,%s)",
                (dash_id, name, '[]', owner, is_global))
    db_conn.commit()

    from app import app
    app.config['TESTING'] = True
    created = []
    yield {'client': app.test_client(), 'admin': uid_admin, 'dev': uid_dev,
           'other': uid_other, 'ids': ids, 'created': created}

    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM dashboards WHERE id = ANY(%s)",
                    (list(ids.values()) + created,))
        cur.execute("DELETE FROM users WHERE id = ANY(%s)",
                    ([uid_admin, uid_dev, uid_other],))
    db_conn.commit()


def test_requires_internal_token(setup_app):
    f = setup_app
    assert f['client'].post('/ai/dashboard-internal/execute', json={}, headers={}).status_code == 403
    assert _execute(f['client'], {'userId': f['admin'], 'method': 'GET', 'path': '/dashboards'},
                    headers={'X-Internal-Token': 'wrong'}).status_code == 403


def test_whitelist_and_path_validation(setup_app):
    f = setup_app
    bad = [
        ('DELETE', f"/dashboards/{f['ids']['admin']}"),
        ('POST', '/users'),
        ('PUT', '/dashboards'),
        ('POST', '/menus'),
    ]
    for method, path in bad:
        r = _execute(f['client'], {'userId': f['admin'], 'method': method, 'path': path})
        assert r.status_code == 403, (method, path, r.get_data(as_text=True))
    # 查询串/路径穿越是参数非法（400），同样不允许
    for method, path in (('GET', '/dashboards/../users'), ('GET', '/dashboards?x=1')):
        r = _execute(f['client'], {'userId': f['admin'], 'method': method, 'path': path})
        assert r.status_code == 400, (method, path, r.get_data(as_text=True))
    r = _execute(f['client'], {'userId': 'u-not-exist', 'method': 'GET', 'path': '/dashboards'})
    assert r.status_code == 403


def test_get_list_visibility(setup_app):
    f = setup_app
    r = _execute(f['client'], {'userId': f['admin'], 'method': 'GET', 'path': '/dashboards'})
    assert r.status_code == 200
    out = r.get_json()
    assert out['status'] == 200
    names = {d['name'] for d in out['body']}
    assert '内部全局盘' in names and '内部私有盘' in names
    assert '他人私有盘' not in names


def test_get_private_dashboard_ownership(setup_app):
    f = setup_app
    # 自己的私有盘 / 全局盘可读
    for key in ('admin', 'global'):
        r = _execute(f['client'], {'userId': f['admin'], 'method': 'GET',
                                   'path': f"/dashboards/{f['ids'][key]}"})
        assert r.status_code == 200 and r.get_json()['status'] == 200
    # 他人私有盘拒绝
    r = _execute(f['client'], {'userId': f['admin'], 'method': 'GET',
                               'path': f"/dashboards/{f['ids']['other']}"})
    assert r.status_code == 403


def test_create_requires_admin_dashboards(setup_app):
    f = setup_app
    body = {'name': '内部新建盘', 'layout': []}
    r = _execute(f['client'], {'userId': f['dev'], 'method': 'POST',
                               'path': '/dashboards', 'body': body})
    assert r.status_code == 200
    assert r.get_json()['status'] == 403     # 路由权限拒绝，语义透传
    r = _execute(f['client'], {'userId': f['admin'], 'method': 'POST',
                               'path': '/dashboards', 'body': body})
    assert r.status_code == 200 and r.get_json()['status'] == 201
    f['created'].append(r.get_json()['body']['id'])


def test_put_layout_and_other_private_forbidden(setup_app):
    f = setup_app
    widget = {'id': 'w-test1', 'type': 'metric', 'title': '总数',
              'x': 0, 'y': 0, 'w': 6, 'h': 2,
              'config': {'collection': 'x', 'metrics': [{'type': 'count'}]}}
    r = _execute(f['client'], {'userId': f['admin'], 'method': 'PUT',
                               'path': f"/dashboards/{f['ids']['admin']}",
                               'body': {'layout': [widget]}})
    assert r.status_code == 200 and r.get_json()['status'] == 200
    got = _execute(f['client'], {'userId': f['admin'], 'method': 'GET',
                                 'path': f"/dashboards/{f['ids']['admin']}"})
    assert got.get_json()['body']['layout'][0]['id'] == 'w-test1'
    # 他人私有盘不可改
    r = _execute(f['client'], {'userId': f['admin'], 'method': 'PUT',
                               'path': f"/dashboards/{f['ids']['other']}",
                               'body': {'layout': []}})
    assert r.status_code == 403
