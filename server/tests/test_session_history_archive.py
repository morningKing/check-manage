"""历史会话自动归档（2026-12-04）：服务端 historical 判定与分组计数口径。

真实测试库 roundtrip：
- 非置顶且 last_active_at 超过 AI_SESSION_HISTORY_IDLE_DAYS 的会话 → historical=true；
- 置顶会话永远 false（即使很旧）；未活跃的自定义分组会话同样进入历史区；
- 分组计数排除历史与置顶（侧栏组头数字与组内可见行一致）；
- 重新打开会话（GET messages 会刷新 last_active_at）后 historical 立即回 false。
"""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def _auth_headers(uid: str):
    from auth import create_token
    return {'Authorization': 'Bearer ' + create_token(
        {'id': uid, 'username': 'history-probe', 'role': 'developer'})}


@pytest.fixture
def seeded(db_conn):
    import db as db_module
    db_module.pool = None
    uid = f'u-hist-{uuid.uuid4().hex[:8]}'
    gid = f'sg-hist-{uuid.uuid4().hex[:8]}'
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=10)
    sids = {
        'recent': f'sess-hr-{uuid.uuid4().hex[:8]}',
        'old': f'sess-ho-{uuid.uuid4().hex[:8]}',
        'old_pinned': f'sess-hp-{uuid.uuid4().hex[:8]}',
        'old_grouped': f'sess-hg-{uuid.uuid4().hex[:8]}',
        'recent_grouped': f'sess-hrg-{uuid.uuid4().hex[:8]}',
    }
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s,%s,'x',%s,'developer')",
            (uid, 'hist-' + uid, uid))
        cur.execute(
            "INSERT INTO ai_chat_session_groups (id, user_id, name) "
            "VALUES (%s,%s,'历史探针组')", (gid, uid))
        rows = [
            (sids['recent'], uid, '近期', 'active', now, None, None),
            (sids['old'], uid, '旧会话', 'active', old, None, None),
            (sids['old_pinned'], uid, '置顶旧会话', 'active', old, now, None),
            (sids['old_grouped'], uid, '分组旧会话', 'active', old, None, gid),
            (sids['recent_grouped'], uid, '分组新会话', 'active', now, None, gid),
        ]
        for sid, owner, title, status, ts, pinned, group_id in rows:
            cur.execute(
                "INSERT INTO ai_chat_sessions "
                "  (id, user_id, title, status, last_active_at, pinned_at, group_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (sid, owner, title, status, ts, pinned, group_id))
    db_conn.commit()

    from app import app
    app.config['TESTING'] = True
    yield {'client': app.test_client(), 'uid': uid, 'gid': gid, 'sids': sids}

    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_sessions WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM ai_chat_session_groups WHERE id = %s", (gid,))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


def _list(client, uid):
    return client.get('/ai/chat/sessions', headers=_auth_headers(uid))


def test_historical_flags_and_group_counts(seeded):
    f = seeded
    resp = _list(f['client'], f['uid'])
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    by_id = {s['id']: s for s in body['sessions']}

    assert by_id[f['sids']['recent']]['historical'] is False
    assert by_id[f['sids']['old']]['historical'] is True
    # 置顶旧会话永远不进历史区
    assert by_id[f['sids']['old_pinned']]['historical'] is False
    # 分组里的旧会话同样进入历史区（范围=所有非置顶）
    assert by_id[f['sids']['old_grouped']]['historical'] is True
    assert by_id[f['sids']['recent_grouped']]['historical'] is False

    # 分组计数只算「非置顶且未历史」的成员：recent_grouped 一条
    group = next(g for g in body['groups'] if g['id'] == f['gid'])
    assert group['count'] == 1

    # /session-groups 同一口径
    resp = f['client'].get('/ai/chat/session-groups', headers=_auth_headers(f['uid']))
    assert resp.status_code == 200
    group2 = next(g for g in resp.get_json()['groups'] if g['id'] == f['gid'])
    assert group2['count'] == 1


def test_reopen_session_leaves_history(seeded):
    f = seeded
    old_sid = f['sids']['old']
    # 打开会话会走 _load_session_for_user → 刷新 last_active_at
    resp = f['client'].get(f'/ai/chat/sessions/{old_sid}/messages',
                           headers=_auth_headers(f['uid']))
    assert resp.status_code == 200, resp.get_data(as_text=True)

    body = _list(f['client'], f['uid']).get_json()
    by_id = {s['id']: s for s in body['sessions']}
    assert by_id[old_sid]['historical'] is False
    # 其余旧会话不受影响
    assert by_id[f['sids']['old_grouped']]['historical'] is True
