"""多页导入组（M2）的真实 DB 集成测试。

验证：跨页引用拓扑排序生效（被引用页先导入，引用值能解析成内部 id）、
组状态聚合、以及组 API 的创建/启动/列表路径。
"""
import io
import os
import sys

import psycopg2
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from config import DB_CONFIG  # noqa: E402
import db as _db_module  # noqa: E402
from auth import create_token  # noqa: E402

SRC_COLL = '_t_group_src'
SRC_PAGE = f'page-{SRC_COLL}'
TGT_COLL = '_t_group_target'
TGT_PAGE = f'page-{TGT_COLL}'

TGT_FIELDS = [
    {'fieldName': 'name', 'label': '名称', 'controlType': 'text', 'order': 1},
    {'fieldName': 'code', 'label': '编码', 'controlType': 'text', 'order': 2,
     'isPrimaryKey': True},
]
SRC_FIELDS = [
    {'fieldName': 'name', 'label': '名称', 'controlType': 'text', 'order': 1},
    {'fieldName': 'code', 'label': '编码', 'controlType': 'text', 'order': 2,
     'isPrimaryKey': True},
    {'fieldName': 'ref', 'label': '引用', 'controlType': 'reference', 'order': 3,
     'referenceConfig': {'targetCollection': TGT_COLL, 'displayField': 'name'}},
    {'fieldName': 'quotes', 'label': '引用多选', 'controlType': 'quoteSelect', 'order': 4,
     'quoteConfig': {'targetCollection': TGT_COLL, 'displayField': 'name'}},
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
    cur.execute("SELECT id FROM import_jobs WHERE collection = ANY(%s)", ([SRC_COLL, TGT_COLL],))
    job_ids = [r[0] for r in cur.fetchall()]
    if job_ids:
        cur.execute('DELETE FROM import_job_rows WHERE job_id = ANY(%s)', (job_ids,))
    cur.execute("DELETE FROM import_groups WHERE id IN "
                "(SELECT group_id FROM import_jobs WHERE collection = ANY(%s))",
                ([SRC_COLL, TGT_COLL],))
    cur.execute('DELETE FROM import_jobs WHERE collection = ANY(%s)', ([SRC_COLL, TGT_COLL],))
    for coll in (SRC_COLL, TGT_COLL):
        cur.execute('DELETE FROM data_relations WHERE collection = %s OR related_collection = %s',
                    (coll, coll))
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
    cur.execute('INSERT INTO page_configs (id, name, fields) VALUES (%s, %s, %s)',
                (TGT_PAGE, '组目标页', psycopg2.extras.Json(TGT_FIELDS)))
    cur.execute('INSERT INTO page_configs (id, name, fields) VALUES (%s, %s, %s)',
                (SRC_PAGE, '组来源页', psycopg2.extras.Json(SRC_FIELDS)))
    conn.commit()
    conn.close()
    from ai.sessions.import_lock import refresh_active_from_db
    refresh_active_from_db()
    yield
    _cleanup()
    refresh_active_from_db()


def _xlsx(headers, rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(client, job_id, file_id, payload):
    resp = client.put(
        f'/importJobs/{job_id}/files/{file_id}/chunks/0', data=payload,
        headers={**_headers(), 'Content-Type': 'application/octet-stream'})
    assert resp.status_code == 200, resp.get_data(as_text=True)


def test_group_orders_target_before_source_and_resolves_refs(client):
    target_payload = _xlsx(['名称', '编码'], [['目标甲', 'T-1'], ['目标乙', 'T-2']])
    source_payload = _xlsx(['名称', '编码', '引用', '引用多选'],
                           [['来源一', 'S-1', '目标甲', '目标甲、目标乙']])

    # 故意把引用方放在前面提交，验证后端按依赖重排
    resp = client.post('/importGroups', json={
        'branchId': 'main',
        'files': [
            {'name': 'src.xlsx', 'bytes': len(source_payload), 'chunks': 1, 'pageId': SRC_PAGE},
            {'name': 'target.xlsx', 'bytes': len(target_payload), 'chunks': 1, 'pageId': TGT_PAGE},
        ],
    }, headers=_headers())
    assert resp.status_code == 201, resp.get_data(as_text=True)
    data = resp.get_json()
    group_id = data['group']['id']
    assert data['group']['totalJobs'] == 2
    jobs = {j['job']['collection']: j for j in data['jobs']}
    assert set(jobs) == {SRC_COLL, TGT_COLL}

    _upload(client, jobs[TGT_COLL]['job']['id'], jobs[TGT_COLL]['files'][0]['id'], target_payload)
    _upload(client, jobs[SRC_COLL]['job']['id'], jobs[SRC_COLL]['files'][0]['id'], source_payload)

    started = client.post(f'/importGroups/{group_id}/start', headers=_headers())
    assert started.status_code == 200, started.get_data(as_text=True)

    from ai.sessions.import_worker import _run_group
    _run_group(group_id)

    detail = client.get(f'/importGroups/{group_id}', headers=_headers()).get_json()
    assert detail['group']['status'] == 'completed', detail
    assert detail['group']['doneJobs'] == 2
    by_coll = {j['collection']: j for j in detail['jobs']}
    assert by_coll[SRC_COLL]['status'] == 'completed'
    assert by_coll[TGT_COLL]['status'] == 'completed'

    conn = _conn()
    cur = conn.cursor()
    cur.execute('SELECT id, data FROM dynamic_data WHERE collection = %s', (TGT_COLL,))
    targets = {row[1]['name']: row[0] for row in cur.fetchall()}
    assert set(targets) == {'目标甲', '目标乙'}

    cur.execute('SELECT data FROM dynamic_data WHERE collection = %s', (SRC_COLL,))
    src_data = cur.fetchone()[0]
    # 引用/多选都被解析成目标页的内部 id（证明目标页先导入）
    assert src_data['ref'] == targets['目标甲']
    assert src_data['quotes'] == [targets['目标甲'], targets['目标乙']]
    conn.close()

    listed = client.get('/importGroups', headers=_headers()).get_json()
    assert any(g['id'] == group_id for g in listed['groups'])


def test_group_cancel_before_start_marks_children_cancelled(client):
    payload = _xlsx(['名称', '编码'], [['x', 'X-1']])
    resp = client.post('/importGroups', json={
        'branchId': 'main',
        'files': [{'name': 't.xlsx', 'bytes': len(payload), 'chunks': 1, 'pageId': TGT_PAGE}],
    }, headers=_headers())
    group_id = resp.get_json()['group']['id']
    job = resp.get_json()['jobs'][0]
    _upload(client, job['job']['id'], job['files'][0]['id'], payload)

    cancelled = client.post(f'/importGroups/{group_id}/cancel', headers=_headers())
    assert cancelled.status_code == 200
    assert cancelled.get_json()['group']['status'] == 'cancelled'

    detail = client.get(f'/importGroups/{group_id}', headers=_headers()).get_json()
    assert detail['jobs'][0]['status'] == 'cancelled'
