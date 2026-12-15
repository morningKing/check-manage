"""get_batch_usage 聚合 SQL 与旧实现（逐会话累加）的口径等价性（真实 DB）。

对外查询减压批 ②（2026-12-16）把 batch_repo.get_batch_usage 从「1 + 子任务数」
条查询改成一条聚合 SQL。SQL 与 Python 两套算法必须给出同一个数——这里用真实
数据逐字段比对：参照值由**仍在服役的** get_session_usage()（旧实现的积木）按旧
算法现算，期望值手算写死，三者必须一致。

数据用例覆盖：多 assistant 消息（tokensInput 取会话内最大值）、无 meta 的消息、
非 assistant 消息、没有消息的子任务、软删的子任务。测试数据用随机后缀自建自清理。
"""
import json
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from db import get_db                    # noqa: E402
from auth import hash_api_key            # noqa: E402
from utils import batch_repo             # noqa: E402


def _legacy_batch_usage(batch_id):
    """旧实现原样搬来当参照（2026-12-16 之前的 get_batch_usage）。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM ai_chat_sessions "
                        "WHERE batch_id = %s AND deleted_at IS NULL", (batch_id,))
            child_ids = [r[0] for r in cur.fetchall()]
    usable = [u for u in (batch_repo.get_session_usage(cid) for cid in child_ids) if u]
    if not usable:
        return None
    return {
        'durationMs': sum(u['durationMs'] for u in usable),
        'tokensInput': sum(u['tokensInput'] for u in usable),
        'tokensOutput': sum(u['tokensOutput'] for u in usable),
        'cost': round(sum(u['cost'] for u in usable), 6),
    }


# (子任务序号, 状态, 是否软删)
_CHILDREN = [(0, 'completed', False), (1, 'completed', False),
             (2, 'pending', False), (3, 'completed', True)]

# (子任务序号, 消息序号, 角色, meta)
_MESSAGES = [
    (0, 0, 'user', {'durationMs': 999999, 'tokensInput': 999999}),          # 非 assistant：忽略
    (0, 1, 'assistant', {'durationMs': 100, 'tokensInput': 1000,
                         'tokensOutput': 50, 'cost': 0.001}),
    (0, 2, 'assistant', None),                                               # 无 meta：忽略
    (0, 3, 'assistant', {'durationMs': 200, 'tokensInput': 1500,
                         'tokensOutput': 60, 'cost': 0.002}),
    (0, 4, 'assistant', {'durationMs': 50, 'tokensInput': 1200,
                         'tokensOutput': 10, 'cost': 0.0005}),
    (1, 0, 'assistant', {'durationMs': 10, 'tokensInput': 300,
                         'tokensOutput': 5, 'cost': 0.0001}),
    (3, 0, 'assistant', {'durationMs': 99999, 'tokensInput': 999999,
                         'tokensOutput': 9999, 'cost': 9.5}),                # 软删子任务
]

# 手算的期望值：
#   子任务 0：duration 100+200+50=350，tokensInput max(1000,1500,1200)=1500，
#            tokensOutput 50+60+10=120，cost 0.0035
#   子任务 1：duration 10，tokensInput 300，tokensOutput 5，cost 0.0001
EXPECTED = {'durationMs': 360, 'tokensInput': 1800, 'tokensOutput': 125, 'cost': 0.0036}


@pytest.fixture
def seeded():
    """同一属主/密钥下两个批次：一个 4 个子任务，一个还没有任何产出。"""
    tag = uuid.uuid4().hex[:8]
    uid = 'u-par-' + tag
    key_id = 'ak-par-' + tag
    raw_key = 'cm_par_' + uuid.uuid4().hex
    bid = 'b-par-' + tag
    empty_bid = 'b-par-' + tag + 'e'
    now = datetime.now(timezone.utc)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, uid, uid))
            cur.execute("INSERT INTO api_keys (id, name, key_hash, owner_user_id) "
                        "VALUES (%s,'parity-test',%s,%s)",
                        (key_id, hash_api_key(raw_key), uid))
            cur.execute("INSERT INTO ai_chat_batches "
                        "(id,user_id,name,prompt,status,total,done,api_key_id) "
                        "VALUES (%s,%s,'口径等价','p','completed',3,2,%s)", (bid, uid, key_id))
            cur.execute("INSERT INTO ai_chat_batches (id,user_id,name,prompt,status,total,api_key_id) "
                        "VALUES (%s,%s,'没有用量','p','pending',0,%s)", (empty_bid, uid, key_id))
            for seq, status, deleted in _CHILDREN:
                cur.execute("INSERT INTO ai_chat_sessions "
                            "(id,user_id,status,batch_id,batch_seq,batch_input_file,deleted_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            (f's-par-{tag}-{seq}', uid, status, bid, seq,
                             f'uploads/{seq}.txt', now if deleted else None))
            for i, (child, seq, role, meta) in enumerate(_MESSAGES):
                cur.execute("INSERT INTO ai_chat_messages (id, session_id, role, content, meta, seq) "
                            "VALUES (%s,%s,%s,'[]'::jsonb,%s,%s)",
                            (f'm-par-{tag}-{i}', f's-par-{tag}-{child}', role,
                             None if meta is None else json.dumps(meta), seq))
        conn.commit()
    yield {'bid': bid, 'empty_bid': empty_bid, 'headers': {'X-API-Key': raw_key}}
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ai_chat_batches WHERE id IN (%s,%s)", (bid, empty_bid))
            cur.execute("DELETE FROM api_keys WHERE id=%s", (key_id,))
            cur.execute("DELETE FROM users WHERE id=%s", (uid,))
        conn.commit()


@pytest.fixture
def client():
    """只挂对外批任务蓝图的最小应用（真实 DB，不打桩）。"""
    from flask import Flask
    from routes.open_api_batches import open_api_batches_bp

    app = Flask(__name__)
    app.register_blueprint(open_api_batches_bp)
    app.config['TESTING'] = True
    return app.test_client()


def test_aggregate_matches_legacy_sum(seeded):
    assert _legacy_batch_usage(seeded['bid']) == EXPECTED, '参照实现自检'
    assert batch_repo.get_batch_usage(seeded['bid']) == EXPECTED


def test_aggregate_ignores_soft_deleted_child(seeded):
    """软删子任务的 999999 tokens 绝不能漏进来。"""
    usage = batch_repo.get_batch_usage(seeded['bid'])
    assert usage['tokensInput'] == 1800
    assert usage['durationMs'] == 360


def test_batch_without_usage_is_none(seeded):
    assert _legacy_batch_usage(seeded['empty_bid']) is None
    assert batch_repo.get_batch_usage(seeded['empty_bid']) is None


def test_detail_endpoint_serves_aggregated_usage(seeded, client):
    resp = client.get(f"/v1/ai-batches/{seeded['bid']}", headers=seeded['headers'])
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body['usage'] == EXPECTED
    assert [c['seq'] for c in body['children']] == [0, 1, 2], '软删子任务不进 children'


def test_detail_endpoint_usage_null_before_any_output(seeded, client):
    resp = client.get(f"/v1/ai-batches/{seeded['empty_bid']}", headers=seeded['headers'])
    assert resp.status_code == 200
    assert resp.get_json()['usage'] is None
