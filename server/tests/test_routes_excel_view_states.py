# -*- coding: utf-8 -*-
"""Excel 视图格式状态路由测试（2026-12-03）。

契约：
- GET 按 (当前用户, pageId) 取；没有记录返回 state=None；
- PUT 走 (user_id, collection_id) upsert，last-write-wins；非法 body 400、
  超过 2MB 413、guest 403；
- 任何读写都不跨用户（SQL 参数里必须是 token 的 userId）。
"""
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import psycopg2.extras
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from auth import create_token


def _make_mock_db(mock_conn):
    @contextmanager
    def fake_get_db():
        yield mock_conn
    return fake_get_db


@pytest.fixture
def setup(mock_conn, mock_cursor):
    fake_db = _make_mock_db(mock_conn)
    patches = [
        patch('db.get_db', fake_db),
        patch('routes.excel_view_states.get_db', fake_db),
    ]
    for p in patches:
        p.start()

    from app import app
    app.config['TESTING'] = True
    admin = create_token({'id': 'u1', 'username': 'admin', 'role': 'admin'})
    guest = create_token({'id': 'u3', 'username': 'guest', 'role': 'guest'})

    yield (
        app.test_client(),
        mock_cursor,
        {'Authorization': f'Bearer {admin}'},
        {'Authorization': f'Bearer {guest}'},
    )

    for p in patches:
        p.stop()


now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)


class TestGetExcelViewState:
    def test_empty_returns_null_state(self, setup):
        client, mock_cursor, admin_h, _ = setup
        mock_cursor.fetchone.return_value = None

        resp = client.get('/excel-view-states/page-demo', headers=admin_h)

        assert resp.status_code == 200
        assert resp.get_json() == {'state': None, 'updatedAt': None}
        sql, params = mock_cursor.execute.call_args[0]
        assert 'excel_view_states' in sql
        assert params == ('u1', 'page-demo')

    def test_existing_state_roundtrip(self, setup):
        client, mock_cursor, admin_h, _ = setup
        state = {'version': 1, 'styles': {'s1': {'bg': {'rgb': '#ff0000'}}},
                 'cells': {'1': {'1': 's1'}}}
        mock_cursor.fetchone.return_value = (state, now)

        resp = client.get('/excel-view-states/page-demo', headers=admin_h)

        assert resp.status_code == 200
        body = resp.get_json()
        assert body['state'] == state
        assert body['updatedAt'] == '2026-12-03T10:00:00.000Z'

    def test_no_token_401(self, setup):
        client, _, _, _ = setup
        assert client.get('/excel-view-states/page-demo').status_code == 401


class TestSaveExcelViewState:
    def test_upsert_uses_current_user_and_returns_updated_at(self, setup):
        client, mock_cursor, admin_h, _ = setup
        mock_cursor.fetchone.return_value = (now,)
        state = {'version': 1, 'styles': {}, 'cells': {}}

        resp = client.put('/excel-view-states/page-demo',
                          json={'state': state}, headers=admin_h)

        assert resp.status_code == 200
        assert resp.get_json()['success'] is True
        assert resp.get_json()['updatedAt'] == '2026-12-03T10:00:00.000Z'
        sql, params = mock_cursor.execute.call_args[0]
        assert 'ON CONFLICT (user_id, collection_id)' in sql
        assert params[0] == 'u1'
        assert params[1] == 'page-demo'
        # JSONB 适配器承载 dict（psycopg2.extras.Json.adapted）
        assert isinstance(params[2], psycopg2.extras.Json)
        assert params[2].adapted == state

    def test_rejects_non_object_state(self, setup):
        client, _, admin_h, _ = setup
        resp = client.put('/excel-view-states/page-demo',
                          json={'state': [1, 2, 3]}, headers=admin_h)
        assert resp.status_code == 400

    def test_rejects_missing_state(self, setup):
        client, _, admin_h, _ = setup
        resp = client.put('/excel-view-states/page-demo', json={}, headers=admin_h)
        assert resp.status_code == 400

    def test_rejects_oversized_payload(self, setup):
        client, _, admin_h, _ = setup
        big = {'version': 1, 'blob': 'x' * (2 * 1024 * 1024 + 1)}
        resp = client.put('/excel-view-states/page-demo',
                          json={'state': big}, headers=admin_h)
        assert resp.status_code == 413
        assert resp.get_json()['code'] == 'PAYLOAD_TOO_LARGE'

    def test_guest_cannot_save(self, setup):
        client, _, _, guest_h = setup
        resp = client.put('/excel-view-states/page-demo',
                          json={'state': {'version': 1}}, headers=guest_h)
        assert resp.status_code == 403

    def test_rejects_overlong_page_id(self, setup):
        client, _, admin_h, _ = setup
        resp = client.put('/excel-view-states/' + 'p' * 101,
                          json={'state': {'version': 1}}, headers=admin_h)
        assert resp.status_code == 400
