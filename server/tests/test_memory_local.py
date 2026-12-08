"""轻量本地记忆后端（utils/memory_local.py）+ 双轨分发器（utils/memory_registry.py）。

分两层：memory_local 的 CRUD/检索/启发式走真库（casemanage_test，数据自清理）；
registry 的分发/防呆用 monkeypatch（不打真库、不初始化 mem0）。
"""
import json
import os
import sys
import uuid
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai.sessions import memory_local  # noqa: E402
from ai.sessions.memory_registry import (active_backend, add_memory, add_memory_text,
                                         delete_memory, extract_from_turn,
                                         list_memories, search_memory)  # noqa: E402


@pytest.fixture
def uid(db_conn):
    """独立测试用户（memtest 前缀，自清理）——ai_local_memories.user_id 无外键，
    用户行只为启发式用例的 ai_chat_sessions 外键存在。"""
    id_ = 'memtest-' + uuid.uuid4().hex[:12]
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s, %s, 'x', %s, 'developer')",
            (id_, f'memtest_{id_[-8:]}', 'MemTest'))
    db_conn.commit()
    yield id_
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_messages WHERE session_id LIKE 'sess_memtest-%'")
        cur.execute("DELETE FROM ai_chat_sessions WHERE id LIKE 'sess_memtest-%'")
        cur.execute("DELETE FROM ai_chat_batches WHERE user_id LIKE 'memtest-%'")
        cur.execute("DELETE FROM ai_local_memories WHERE user_id LIKE 'memtest-%'")
        cur.execute("DELETE FROM users WHERE id = %s", (id_,))
    db_conn.commit()


# ---------------------------------------------------------------------------
# memory_local：CRUD / 检索 / 隔离
# ---------------------------------------------------------------------------

def test_add_and_list_roundtrip(uid):
    assert memory_local.add_memory_text(uid, '用户偏好表格输出') is True
    mems = memory_local.list_memories(uid)
    assert len(mems) == 1
    assert mems[0]['memory'] == '用户偏好表格输出'
    assert mems[0]['source'] == 'manual'
    assert mems[0]['id'].startswith('mem_')
    assert mems[0]['created_at']


def test_search_keyword_hit_and_miss(uid):
    memory_local.add_memory_text(uid, '用户偏好表格形式的输出')
    memory_local.add_memory_text(uid, '项目代号是夜莺')
    hits = memory_local.search_memory(uid, '表格', limit=5)
    assert len(hits) == 1
    assert '表格' in hits[0]['memory']
    # 无命中词 → 空列表（fail-open 口径）
    assert memory_local.search_memory(uid, '完全无关的词组xyz', limit=5) == []


def test_search_full_query_beats_word_only(uid):
    """整串命中 > 分词命中：整串得 10 分权重排前。"""
    memory_local.add_memory_text(uid, '用户喜欢深色主题')          # 含'喜欢'也含整串
    memory_local.add_memory_text(uid, '用户讨厌浅色，但声明过喜欢级别')
    hits = memory_local.search_memory(uid, '喜欢深色主题', limit=5)
    assert hits[0]['memory'] == '用户喜欢深色主题'


def test_search_natural_question_matches_memory(uid):
    """自然问句（换措辞/换语序）靠 n-gram 重叠命中——历史教训：
    纯分段子串匹配时「我之前告诉过你一个口令，是什么」对
    「跨会话口令是PURPLE-42」零命中，注入层静默失效。"""
    memory_local.add_memory_text(uid, '跨会话口令是PURPLE-42，请确认。')
    hits = memory_local.search_memory(uid, '我之前告诉过你一个口令，是什么？只回答口令本身。', limit=5)
    assert len(hits) >= 1
    assert 'PURPLE-42' in hits[0]['memory']


def test_search_natural_question_no_false_positive(uid):
    """无关自然问句不应误命中（n-gram 重叠 <2）。"""
    memory_local.add_memory_text(uid, '部署目标是华北集群')
    assert memory_local.search_memory(uid, '今天天气怎么样适合出门吗', limit=5) == []


def test_search_bumps_hit_count(db_conn, uid):
    memory_local.add_memory_text(uid, '部署目标是生产集群')
    hit = memory_local.search_memory(uid, '生产集群', limit=5)[0]
    with db_conn.cursor() as cur:
        cur.execute("SELECT hit_count, last_hit_at FROM ai_local_memories WHERE id = %s",
                    (hit['id'],))
        n, last = cur.fetchone()
    assert n == 1 and last is not None


def test_user_isolation(uid, db_conn):
    memory_local.add_memory_text(uid, 'alpha 的私有记忆')
    other = 'memtest-other-' + uuid.uuid4().hex[:8]
    try:
        memory_local.add_memory_text(other, 'beta 的私有记忆')
        mine = {m['memory'] for m in memory_local.search_memory(uid, '记忆', limit=10)}
        assert 'alpha 的私有记忆' in mine
        assert 'beta 的私有记忆' not in mine
        assert all(m['memory'] != 'beta 的私有记忆' for m in memory_local.list_memories(uid))
    finally:
        memory_local.delete_memory(
            [m['id'] for m in memory_local.list_memories(other)][0])


def test_delete_memory(uid):
    memory_local.add_memory_text(uid, '待删除的记忆')
    mid = memory_local.list_memories(uid)[0]['id']
    memory_local.delete_memory(mid)   # 直调 local（registry 入口见分发用例）
    assert memory_local.list_memories(uid) == []
    memory_local.delete_memory('mem_not_exist')   # 幂等：删不存在的不抛


def test_content_length_cap(uid):
    memory_local.add_memory_text(uid, 'x' * 3000)
    mems = memory_local.list_memories(uid)
    assert len(mems) == 1 and len(mems[0]['memory']) == 2000


def test_messages_add_joins_text(uid):
    # registry 入口：显式钉 local（否则默认 mem0 → 未启用 → 静默 no-op，恰是契约）
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        add_memory(uid, [{'role': 'user', 'content': '问 A'},
                         {'role': 'assistant', 'content': '答 B'}], source='batch')
    mems = memory_local.list_memories(uid)
    assert len(mems) == 1 and mems[0]['source'] == 'batch'
    assert '问 A' in mems[0]['memory'] and '答 B' in mems[0]['memory']


# ---------------------------------------------------------------------------
# 「记住」启发式（extract_from_turn）
# ---------------------------------------------------------------------------

def _seed_turn(db_conn, uid, user_text):
    sid = 'sess_memtest-' + uuid.uuid4().hex[:10]
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ai_chat_sessions (id, user_id, workspace_path, session_token, "
            "token_expires_at) VALUES (%s, %s, '/tmp/wsx', %s, NOW() + INTERVAL '1 day')",
            (sid, uid, 'tok_' + uuid.uuid4().hex[:16]))
        # content 是 JSONB：必须 json.dumps（Python repr 的单引号不是合法 JSON）
        cur.execute(
            "INSERT INTO ai_chat_messages (id, session_id, role, content) VALUES (%s, %s, 'user', %s)",
            ('msg_' + uuid.uuid4().hex[:12], sid,
             json.dumps([{'type': 'text', 'text': user_text}])))
    db_conn.commit()
    return sid


def test_heuristic_captures_remember_sentence(db_conn, uid):
    sid = _seed_turn(db_conn, uid, '帮我看看日志。记住：部署目标是华北集群')
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        extract_from_turn(sid, {}, _sync=True)
    mems = memory_local.list_memories(uid)
    assert len(mems) == 1
    assert mems[0]['memory'] == '部署目标是华北集群'
    assert mems[0]['source'] == 'heuristic'


def test_heuristic_no_match_is_noop(db_conn, uid):
    sid = _seed_turn(db_conn, uid, '这句里没有触发词，随便聊聊')
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        extract_from_turn(sid, {}, _sync=True)
    assert memory_local.list_memories(uid) == []


def test_heuristic_expanded_triggers(db_conn, uid):
    """扩展触发词：记着 / 别忘了 也应捕获。"""
    sid = _seed_turn(db_conn, uid, '别忘了：周五之前提交周报')
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        extract_from_turn(sid, {}, _sync=True)
    mems = memory_local.list_memories(uid)
    assert len(mems) == 1 and '周五之前提交周报' in mems[0]['memory']


def test_heuristic_skips_batch_sessions(db_conn, uid):
    sid = _seed_turn(db_conn, uid, '记住：批任务里的不该被抓取')
    bid = 'b_memtest_' + uuid.uuid4().hex[:10]
    with db_conn.cursor() as cur:
        # batch_id 有 FK：先建真实批次行再挂到会话上
        cur.execute(
            "INSERT INTO ai_chat_batches (id, user_id, name, prompt, status, total) "
            "VALUES (%s, %s, 'mt', 'mt', 'pending', 1)", (bid, uid))
        cur.execute("UPDATE ai_chat_sessions SET batch_id = %s WHERE id = %s", (bid, sid))
    db_conn.commit()
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        extract_from_turn(sid, {}, _sync=True)
    assert memory_local.list_memories(uid) == []


# ---------------------------------------------------------------------------
# registry：分发 / fail-closed
# ---------------------------------------------------------------------------

def test_registry_dispatch_mem0(uid):
    """backend=mem0 → 委托 utils.memory.search_memory（打桩断言，不初始化 mem0）。"""
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'mem0'}), \
         patch('ai.sessions.memory.search_memory',
               return_value=[{'memory': 'from-mem0'}]) as mock_m0:
        assert search_memory(uid, 'q', 5) == [{'memory': 'from-mem0'}]
        assert mock_m0.called


def test_registry_dispatch_local(uid):
    """backend=local → 走本地 PG（真库 functional 断言）。"""
    memory_local.add_memory_text(uid, '本地后端的记忆条目')
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        hits = search_memory(uid, '本地后端', 5)
        assert any('本地后端的记忆条目' in h['memory'] for h in hits)
        # 文本写入也落 local（真库可查）
        assert add_memory_text(uid, 'registry 写入', source='manual') is True
        assert any('registry 写入' in m['memory'] for m in list_memories(uid))


def test_registry_invalid_backend_falls_back_to_mem0(uid):
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'bogus'}), \
         patch('ai.sessions.memory.search_memory',
               return_value=[{'memory': 'mem0-fallback'}]) as mock_m0:
        assert active_backend() == 'mem0'
        assert search_memory(uid, 'q') == [{'memory': 'mem0-fallback'}]
        assert mock_m0.called


def test_registry_db_error_falls_back_to_env(uid):
    with patch('ai.sessions.ai_query.get_ai_settings', side_effect=RuntimeError('db down')):
        import config as _cfg
        with patch('config.MEMORY_BACKEND', _cfg.MEMORY_BACKEND):
            assert active_backend() == (_cfg.MEMORY_BACKEND if _cfg.MEMORY_BACKEND in ('mem0', 'local')
                                        else 'mem0')


def test_registry_add_messages_local_join(uid):
    with patch('ai.sessions.ai_query.get_ai_settings',
               return_value={'memoryBackend': 'local'}):
        add_memory(uid, [{'role': 'user', 'content': '批任务问答'}], source='batch')
        assert any('批任务问答' in m['memory'] for m in list_memories(uid))
