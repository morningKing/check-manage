"""服务端大文件导入引擎 / API 的真实 DB 集成测试。

不 mock 游标：验证 staging → 依赖解析 → upsert → 关系写入 → 收尾 → 旧历史
表追加，以及「导入期间写入口 423」「重试失败行」两条控制面行为。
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

COLL = '_t_import_engine'
PAGE_ID = f'page-{COLL}'
REF_COLL = '_t_import_ref'
REF_PAGE_ID = f'page-{REF_COLL}'

REF_FIELDS = [
    {'fieldName': 'name', 'label': '名称', 'controlType': 'text', 'order': 1},
    {'fieldName': 'code', 'label': '编码', 'controlType': 'text', 'order': 2,
     'isPrimaryKey': True},
]
COLL_FIELDS = [
    {'fieldName': 'name', 'label': '名称', 'controlType': 'text', 'order': 1},
    {'fieldName': 'code', 'label': '编码', 'controlType': 'text', 'order': 2,
     'isPrimaryKey': True},
    {'fieldName': 'ref_id', 'label': '引用', 'controlType': 'reference', 'order': 3,
     'referenceConfig': {'targetCollection': REF_COLL, 'displayField': 'name'}},
    {'fieldName': 'tags', 'label': '关联', 'controlType': 'relation', 'order': 4,
     'relationConfig': {'targetCollection': REF_COLL, 'targetField': 'refs',
                        'displayField': 'name'}},
    {'fieldName': 'seqNo', 'label': '序号', 'controlType': 'autoSequence', 'order': 5,
     'sequenceConfig': {'prefix': 'SEQ-', 'max': 9999}},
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
    cur.execute('DELETE FROM import_job_rows WHERE job_id IN '
                '(SELECT id FROM import_jobs WHERE collection = %s)', (COLL,))
    cur.execute('DELETE FROM import_jobs WHERE collection = %s', (COLL,))
    cur.execute('DELETE FROM import_run_failures WHERE run_id IN '
                '(SELECT id FROM import_runs WHERE collection = %s)', (COLL,))
    cur.execute('DELETE FROM import_runs WHERE collection = %s', (COLL,))
    for coll in (COLL, REF_COLL):
        cur.execute('DELETE FROM data_relations WHERE collection = %s OR related_collection = %s',
                    (coll, coll))
        cur.execute('DELETE FROM dynamic_data WHERE collection = %s', (coll,))
        cur.execute('DELETE FROM dynamic_sequences WHERE collection = %s', (coll,))
        cur.execute('DELETE FROM page_configs WHERE id = %s', (f'page-{coll}',))
    conn.commit()
    conn.close()


def _seed_refs():
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        'INSERT INTO page_configs (id, name, fields) VALUES (%s, %s, %s)',
        (REF_PAGE_ID, '引用页', psycopg2.extras.Json(REF_FIELDS)))
    for rid, name, code in (('ref-1', '引用A', 'R1'), ('ref-2', '引用B', 'R2')):
        cur.execute(
            'INSERT INTO dynamic_data (id, collection, data, branch_id) VALUES (%s,%s,%s,%s)',
            (rid, REF_COLL, psycopg2.extras.Json({'name': name, 'code': code}), 'main'))
    conn.commit()
    conn.close()


def _seed_page():
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        'INSERT INTO page_configs (id, name, fields) VALUES (%s, %s, %s)',
        (PAGE_ID, '导入目标页', psycopg2.extras.Json(COLL_FIELDS)))
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _around_each(tmp_path, monkeypatch):
    _cleanup()
    import ai.sessions.import_engine as ie
    monkeypatch.setattr(ie, 'STAGING_ROOT', str(tmp_path))
    _seed_refs()
    _seed_page()
    from ai.sessions.import_lock import refresh_active_from_db
    refresh_active_from_db()          # 清掉上一个用例可能残留的进程内锁
    yield
    _cleanup()
    refresh_active_from_db()


def _xlsx_bytes(rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(['名称', '编码', '引用', '关联'])
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _create_upload_start(client, payload, options=None):
    chunks = 1
    resp = client.post('/importJobs', json={
        'pageId': PAGE_ID,
        'branchId': 'main',
        'files': [{'name': 'data.xlsx', 'bytes': len(payload), 'chunks': chunks}],
        'options': options or {},
    }, headers=_headers())
    assert resp.status_code == 201, resp.get_data(as_text=True)
    job = resp.get_json()['job']
    job_id = job['id']

    detail = client.get(f'/importJobs/{job_id}', headers=_headers()).get_json()
    file_id = detail['files'][0]['id']
    up = client.put(f'/importJobs/{job_id}/files/{file_id}/chunks/0', data=payload,
                    headers={**_headers(), 'Content-Type': 'application/octet-stream'})
    assert up.status_code == 200, up.get_data(as_text=True)

    started = client.post(f'/importJobs/{job_id}/start', headers=_headers())
    assert started.status_code == 200, started.get_data(as_text=True)
    return job_id


def _run(job_id):
    from ai.sessions.import_engine import run_job
    run_job(job_id)


def test_end_to_end_import_resolves_refs_and_writes_relations(client):
    payload = _xlsx_bytes([
        ['记录一', 'A-1', '引用A', '引用B'],
        ['记录二', 'A-2', '引用B', '引用A、引用B'],
    ])
    job_id = _create_upload_start(client, payload)

    _run(job_id)

    detail = client.get(f'/importJobs/{job_id}', headers=_headers()).get_json()
    job = detail['job']
    assert job['status'] == 'completed', job
    assert job['importedRows'] == 2
    assert job['createdCount'] == 2
    assert job['failedCount'] == 0

    conn = _conn()
    cur = conn.cursor()
    cur.execute('SELECT id, data FROM dynamic_data WHERE collection = %s ORDER BY data->>%s',
                (COLL, 'code'))
    rows = cur.fetchall()
    assert len(rows) == 2
    first_id, first_data = rows[0]
    assert first_id.startswith(f'{COLL}-pk-')          # 有主键 → 稳定 id
    assert first_data['ref_id'] == 'ref-1'             # 显示值 → 内部 id
    second_data = rows[1][1]
    assert second_data['ref_id'] == 'ref-2'
    assert 'tags' not in second_data                   # relation 不进 JSONB
    # autoSequence 空列由服务端按批取号（同批一次分配，值不重复）
    assert first_data['seqNo'].startswith('SEQ-')
    assert second_data['seqNo'].startswith('SEQ-')
    assert first_data['seqNo'] != second_data['seqNo']

    cur.execute(
        'SELECT related_id FROM data_relations WHERE collection = %s AND record_id = %s '
        'AND field_name = %s ORDER BY related_id', (COLL, rows[1][0], 'tags'))
    assert [r[0] for r in cur.fetchall()] == ['ref-1', 'ref-2']

    cur.execute('SELECT success_count, failed_count, status FROM import_runs '
                'WHERE collection = %s', (COLL,))
    assert cur.fetchone() == (2, 0, 'success')
    conn.close()


def test_duplicate_primary_key_marks_one_row_failed_and_retry_resets(client):
    payload = _xlsx_bytes([
        ['第一条', 'DUP-1', '引用A', ''],
        ['第二条', 'DUP-1', '引用B', ''],
    ])
    job_id = _create_upload_start(client, payload)
    _run(job_id)

    detail = client.get(f'/importJobs/{job_id}', headers=_headers()).get_json()
    assert detail['job']['status'] == 'partial'
    assert detail['job']['importedRows'] == 1
    assert detail['job']['failedCount'] == 1

    failures = client.get(f'/importJobs/{job_id}/failures', headers=_headers()).get_json()
    assert failures['total'] == 1
    # 主键相同 → 稳定 id 相同，先命中「ID 重复」（两条 SQL 都会把后者标记失败）
    assert '重复' in failures['failures'][0]['reason']

    csv_resp = client.get(f'/importJobs/{job_id}/failures/export', headers=_headers())
    assert csv_resp.status_code == 200
    disposition = csv_resp.headers['Content-Disposition']
    # 中文文件名必须走 RFC 5987，否则 waitress 按 latin-1 编码响应头会 500
    assert "filename*=UTF-8''" in disposition
    assert csv_resp.data.startswith(b'\xef\xbb\xbf')

    retried = client.post(f'/importJobs/{job_id}/retry', headers=_headers())
    assert retried.status_code == 200
    assert retried.get_json()['job']['status'] == 'pending'
    assert retried.get_json()['job']['failedCount'] == 0


def test_active_import_blocks_data_writes_with_423(client):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO import_jobs (id, page_id, collection, branch_id, status, heartbeat_at) "
        "VALUES ('impjob-locktest', %s, %s, 'main', 'importing', NOW())", (PAGE_ID, COLL))
    conn.commit()
    conn.close()

    from ai.sessions.import_lock import refresh_active_from_db
    assert refresh_active_from_db() >= 1

    resp = client.post(f'/{COLL}', json={'id': 'locktest-1', 'name': 'x'},
                       headers=_headers())
    assert resp.status_code == 423
    body = resp.get_json()
    assert body['error']['code'] == 'IMPORT_LOCKED'
    assert body['error']['collection'] == COLL

    # 心跳过期（进程崩溃）后不再阻塞写入；重启审计/刷新不把它算作锁
    conn = _conn()
    cur = conn.cursor()
    cur.execute("UPDATE import_jobs SET heartbeat_at = NOW() - INTERVAL '10 minutes' "
                "WHERE id = 'impjob-locktest'")
    conn.commit()
    conn.close()
    refresh_active_from_db()
    resp = client.post(f'/{COLL}', json={'id': 'locktest-2', 'name': 'y', 'code': 'Z-9'},
                       headers=_headers())
    assert resp.status_code == 201, resp.get_data(as_text=True)


def test_chunk_integrity_check_blocks_start(client):
    payload = _xlsx_bytes([['x', 'X-1', '', '']])
    resp = client.post('/importJobs', json={
        'pageId': PAGE_ID,
        'files': [{'name': 'a.xlsx', 'bytes': len(payload) + 10, 'chunks': 1}],
    }, headers=_headers())
    job_id = resp.get_json()['job']['id']
    file_id = client.get(f'/importJobs/{job_id}', headers=_headers()).get_json()['files'][0]['id']
    client.put(f'/importJobs/{job_id}/files/{file_id}/chunks/0', data=payload,
               headers={**_headers(), 'Content-Type': 'application/octet-stream'})

    started = client.post(f'/importJobs/{job_id}/start', headers=_headers())
    assert started.status_code == 400
    assert started.get_json()['files'][0]['expectedBytes'] == len(payload) + 10


def test_existing_pk_conflict_is_marked_before_import(client):
    """库里已有同主键、不同 id 的记录 → 导入前一次性标记失败（不再每批全表扫）。"""
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        'INSERT INTO dynamic_data (id, collection, data, branch_id) VALUES (%s,%s,%s,%s)',
        ('legacy-1', COLL, psycopg2.extras.Json({'name': '旧记录', 'code': 'DUP-1'}), 'main'))
    conn.commit()
    conn.close()

    payload = _xlsx_bytes([['新记录', 'DUP-1', '', '']])
    job_id = _create_upload_start(client, payload)
    _run(job_id)

    detail = client.get(f'/importJobs/{job_id}', headers=_headers()).get_json()
    assert detail['job']['failedCount'] == 1
    assert detail['job']['importedRows'] == 0
    failures = client.get(f'/importJobs/{job_id}/failures', headers=_headers()).get_json()
    assert '主键重复' in failures['failures'][0]['reason']


def test_reimport_same_id_updates_without_pk_false_positive(client):
    payload = _xlsx_bytes([['可更新', 'UPD-1', '', '']])
    first = _create_upload_start(client, payload)
    _run(first)
    second = _create_upload_start(client, payload)
    _run(second)

    detail = client.get(f'/importJobs/{second}', headers=_headers()).get_json()
    assert detail['job']['status'] == 'completed'
    assert detail['job']['updatedCount'] == 1
    assert detail['job']['failedCount'] == 0
