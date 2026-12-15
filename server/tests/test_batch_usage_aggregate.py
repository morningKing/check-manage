"""批任务用量聚合与详情查询形状（对外查询减压批 ②）。

外部轮询 `GET /v1/ai-batches` 与 `GET /v1/ai-batches/{id}` 时，每个批次都要算一遍
usage。旧实现先查子任务 id、再对**每个子任务**各跑一次 get_session_usage()
（N+1，每次各借一条池连接）；详情接口还把全部子会话行查出来后直接丢弃。

本文件不碰 DB：用能读到执行过的 SQL 与参数的捕获游标，断言查询次数与形状。
真实 DB 下的新旧口径等价性另见 test_open_api_usage_parity.py。
"""
import os
import sys
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def _capture_db():
    """mock get_db；返回 (fake_get_db, cur)，cur 上能读到执行过的 SQL 与参数。"""
    cur = MagicMock()
    ctx = MagicMock()
    ctx.__enter__ = lambda s: cur
    ctx.__exit__ = lambda s, *a: None
    conn = MagicMock()
    conn.cursor.return_value = ctx

    @contextmanager
    def fake_get_db():
        yield conn

    return fake_get_db, cur


def _statements(cur):
    return [c[0][0] for c in cur.execute.call_args_list]


# ---------- get_batch_usage：一条聚合 SQL ----------

def test_get_batch_usage_is_a_single_query():
    import utils.batch_repo as repo
    fake, cur = _capture_db()
    # (有 usage 的会话数, durationMs 合计, tokensInput 合计, tokensOutput 合计, cost 合计)
    cur.fetchone.return_value = (2, Decimal('150'), Decimal('700'),
                                 Decimal('40'), Decimal('0.0123457'))
    with patch.object(repo, 'get_db', fake):
        usage = repo.get_batch_usage('b-1')
    assert len(cur.execute.call_args_list) == 1, (
        '用量聚合必须是 1 条 SQL；旧实现是 1 + 子任务数 条')
    assert usage == {'durationMs': 150, 'tokensInput': 700,
                     'tokensOutput': 40, 'cost': 0.012346}


def test_get_batch_usage_keeps_json_number_types():
    """聚合走 numeric，出口必须还原成 JSON 数字（Decimal 不能直接 jsonify）。"""
    import utils.batch_repo as repo
    fake, cur = _capture_db()
    cur.fetchone.return_value = (1, Decimal('12.5'), Decimal('700'),
                                 Decimal('3'), Decimal('0.000001'))
    with patch.object(repo, 'get_db', fake):
        usage = repo.get_batch_usage('b-1')
    assert isinstance(usage['tokensInput'], int) and usage['tokensInput'] == 700
    assert isinstance(usage['tokensOutput'], int) and usage['tokensOutput'] == 3
    assert isinstance(usage['durationMs'], float) and usage['durationMs'] == 12.5
    assert isinstance(usage['cost'], float)


def test_get_batch_usage_none_when_no_child_has_usage():
    """批还没跑出任何 assistant 消息时 usage 为 null（对外契约不变）。"""
    import utils.batch_repo as repo
    fake, cur = _capture_db()
    cur.fetchone.return_value = (0, None, None, None, None)
    with patch.object(repo, 'get_db', fake):
        assert repo.get_batch_usage('b-1') is None


def test_get_batch_usage_query_shape():
    import utils.batch_repo as repo
    fake, cur = _capture_db()
    cur.fetchone.return_value = (0, None, None, None, None)
    with patch.object(repo, 'get_db', fake):
        repo.get_batch_usage('b-1')
    assert len(cur.execute.call_args_list) == 1
    sql, params = cur.execute.call_args_list[0][0]
    assert params == ('b-1',)
    # 口径与逐个会话累加一致：只看未删除子任务、只看带 meta 的 assistant 消息
    assert 'batch_id = %s' in sql
    assert 'deleted_at IS NULL' in sql
    assert "role = 'assistant'" in sql
    assert 'meta IS NOT NULL' in sql
    # tokensInput 会话内取最大值（同一会话的上下文会重复发送，求和会重复计数）
    assert "MAX(COALESCE((meta->>'tokensInput')::numeric, 0))" in sql
    assert 'GROUP BY session_id' in sql
    # 子任务范围在同一条语句的 IN 子查询里解析，不再单独先查一遍 id
    assert 'IN (SELECT id FROM ai_chat_sessions' in sql


# ---------- get_batch_detail：详情接口不再查子会话列表 ----------

def test_get_batch_detail_skips_children_when_asked():
    import utils.batch_repo as repo
    fake, cur = _capture_db()
    cur.fetchone.return_value = {'id': 'b-1', 'status': 'running'}
    with patch.object(repo, 'get_db', fake):
        d = repo.get_batch_detail('user-1', 'b-1', api_key_id='ak-1',
                                  with_sessions=False)
    assert d == {'batch': {'id': 'b-1', 'status': 'running'}, 'sessions': []}
    assert len(cur.execute.call_args_list) == 1, (
        '详情接口只用批行，不应再查一遍随后就被丢弃的子会话列表')
    cur.fetchall.assert_not_called()
    assert 'api_key_id = %s' in _statements(cur)[0]


def test_get_batch_detail_still_loads_children_by_default():
    """内部路由（批任务页、各变更操作）仍需要子会话列表——默认行为不变。"""
    import utils.batch_repo as repo
    fake, cur = _capture_db()
    cur.fetchone.return_value = {'id': 'b-1'}
    cur.fetchall.return_value = [{'id': 's-1'}]
    with patch.object(repo, 'get_db', fake):
        d = repo.get_batch_detail('user-1', 'b-1')
    assert d == {'batch': {'id': 'b-1'}, 'sessions': [{'id': 's-1'}]}
    assert len(cur.execute.call_args_list) == 2
