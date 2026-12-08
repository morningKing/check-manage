# -*- coding: utf-8 -*-
"""excel_view_states 迁移测试（2026-12-03）。

契约：run() 幂等（两遍不抛）；表与 (user_id, collection_id) 唯一约束存在；
JSONB 往返 + upsert 行为符合前端「覆盖保存」预期。
"""
import importlib.util
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import psycopg2.extras

_MIG = os.path.join(os.path.dirname(__file__), '..', 'migrations',
                    '2026_12_03_excel_view_states.py')


def _run_migration():
    spec = importlib.util.spec_from_file_location('_excel_view_states_test', _MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.run()


def test_migration_is_idempotent_and_creates_unique_key(db_conn):
    _run_migration()
    _run_migration()  # 第二遍不抛 = 幂等

    with db_conn.cursor() as cur:
        cur.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_name = 'excel_view_states'
        """)
        assert cur.fetchone() is not None

        cur.execute("""
            SELECT array_agg(a.attname ORDER BY a.attname)
            FROM pg_constraint c
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = 'excel_view_states'::regclass
              AND c.contype = 'u'
        """)
        unique_cols = {tuple(r[0]) for r in cur.fetchall()}
        assert ('collection_id', 'user_id') in unique_cols


def test_jsonb_state_upsert_roundtrip(db_conn):
    """真实库往返：同一 (user, page) 覆盖保存；不同用户互不覆盖。"""
    _run_migration()
    page_id = 'page-EXCELSTATE-' + uuid.uuid4().hex[:8]
    user_a = 'user-admin'
    user_b = 'user-dev'
    state_a1 = {'version': 1, 'styles': {'s1': {'bl': 1}},
                'cells': {'1': {'1': 's1'}}}
    state_a2 = {'version': 1, 'styles': {}, 'cells': {}, 'freeze': {
        'xSplit': 0, 'ySplit': 0, 'startRow': -1, 'startColumn': -1}}
    state_b = {'version': 1, 'styles': {'s2': {'cl': {'rgb': '#00ff00'}}}}

    with db_conn.cursor() as cur:
        for user_id, state in ((user_a, state_a1), (user_b, state_b)):
            cur.execute(
                'INSERT INTO excel_view_states (user_id, collection_id, state) '
                'VALUES (%s, %s, %s) '
                'ON CONFLICT (user_id, collection_id) DO UPDATE '
                'SET state = EXCLUDED.state',
                (user_id, page_id, psycopg2.extras.Json(state)),
            )
        db_conn.commit()

        # A 覆盖保存，B 不受影响
        cur.execute(
            'UPDATE excel_view_states SET state = %s '
            'WHERE user_id = %s AND collection_id = %s',
            (psycopg2.extras.Json(state_a2), user_a, page_id),
        )
        db_conn.commit()

        cur.execute(
            'SELECT user_id, state FROM excel_view_states '
            'WHERE collection_id = %s ORDER BY user_id',
            (page_id,),
        )
        rows = dict(cur.fetchall())

        assert rows[user_a] == state_a2
        assert rows[user_b] == state_b

        cur.execute(
            'DELETE FROM excel_view_states WHERE collection_id = %s',
            (page_id,),
        )
        db_conn.commit()
