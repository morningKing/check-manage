"""管理员作用域读函数的测试（真实 DB）。

这些函数与既有的 list_batches / get_batch_detail 的语义**相反**：它们刻意不按
归属用户过滤。因此测试的重点不是"能查到"，而是"跨用户能查到"与"筛选真的收窄了"。
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from db import get_db                    # noqa: E402
from ai.batch import repo as batch_repo             # noqa: E402


@pytest.fixture
def two_users_two_batches():
    """两个用户各一个批任务：一个来自界面（api_key_id 为 NULL），一个来自 API。

    收尾把造的数据全删掉 —— 这些测试跑在共享开发库上，留下的行会污染后续断言。
    """
    uid_a = 'u-adm-' + uuid.uuid4().hex[:8]
    uid_b = 'u-adm-' + uuid.uuid4().hex[:8]
    key_id = 'ak-adm-' + uuid.uuid4().hex[:8]
    bid_ui = 'b-adm-' + uuid.uuid4().hex[:8]
    bid_api = 'b-adm-' + uuid.uuid4().hex[:8]
    sid = 's-adm-' + uuid.uuid4().hex[:8]
    with get_db() as conn:
        with conn.cursor() as cur:
            for uid, uname in ((uid_a, 'alice-' + uid_a), (uid_b, 'bob-' + uid_b)):
                cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                            "VALUES (%s,%s,'x',%s,'developer')", (uid, uname, uname))
            cur.execute("INSERT INTO api_keys (id, name, key_hash, owner_user_id) "
                        "VALUES (%s,'adm-test',%s,%s)", (key_id, 'h-' + key_id, uid_b))
            cur.execute("INSERT INTO ai_chat_batches (id,user_id,name,prompt,status,total) "
                        "VALUES (%s,%s,'界面批任务','p','completed',1)", (bid_ui, uid_a))
            cur.execute("INSERT INTO ai_chat_batches (id,user_id,name,prompt,status,total,api_key_id) "
                        "VALUES (%s,%s,'接口批任务','p','failed',1,%s)", (bid_api, uid_b, key_id))
            cur.execute("INSERT INTO ai_chat_sessions (id,user_id,status,batch_id,batch_seq,batch_input_file) "
                        "VALUES (%s,%s,'failed',%s,0,'uploads/a.txt')", (sid, uid_b, bid_api))
        conn.commit()
    yield {'uid_a': uid_a, 'uid_b': uid_b, 'bid_ui': bid_ui,
           'bid_api': bid_api, 'sid': sid,
           'uname_a': 'alice-' + uid_a}
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ai_chat_batches WHERE id IN (%s,%s)", (bid_ui, bid_api))
            cur.execute("DELETE FROM api_keys WHERE id=%s", (key_id,))
            cur.execute("DELETE FROM users WHERE id IN (%s,%s)", (uid_a, uid_b))
        conn.commit()


def _ids(res):
    return {b['id'] for b in res['items']}


def test_list_spans_all_users(two_users_two_batches):
    """核心断言：两个不同用户的批任务同时出现在结果里。"""
    f = two_users_two_batches
    res = batch_repo.admin_list_batches(page=1, page_size=100)
    got = _ids(res)
    assert f['bid_ui'] in got and f['bid_api'] in got


def test_list_carries_owner_username_and_source(two_users_two_batches):
    """跨用户列表没有归属列无法使用；来源列直接对应"界面触发还是 API 触发"。"""
    f = two_users_two_batches
    res = batch_repo.admin_list_batches(page=1, page_size=100)
    by_id = {b['id']: b for b in res['items']}
    assert by_id[f['bid_ui']]['owner_username'] == f['uname_a']
    assert by_id[f['bid_ui']]['source'] == 'ui'
    assert by_id[f['bid_api']]['source'] == 'api'


def test_filter_by_source_excludes_the_other(two_users_two_batches):
    """筛选必须真的收窄 —— 只断言"包含"会让一个永远返回全集的实现也通过。"""
    f = two_users_two_batches
    only_api = _ids(batch_repo.admin_list_batches(page=1, page_size=100, source='api'))
    assert f['bid_api'] in only_api
    assert f['bid_ui'] not in only_api


def test_filter_by_status_excludes_the_other(two_users_two_batches):
    f = two_users_two_batches
    only_failed = _ids(batch_repo.admin_list_batches(page=1, page_size=100, status='failed'))
    assert f['bid_api'] in only_failed
    assert f['bid_ui'] not in only_failed


def test_filter_by_owner_keyword_excludes_the_other(two_users_two_batches):
    f = two_users_two_batches
    only_alice = _ids(batch_repo.admin_list_batches(page=1, page_size=100,
                                                    owner_keyword=f['uname_a']))
    assert f['bid_ui'] in only_alice
    assert f['bid_api'] not in only_alice


def test_filter_by_name_keyword_excludes_the_other(two_users_two_batches):
    f = two_users_two_batches
    only_api = _ids(batch_repo.admin_list_batches(page=1, page_size=100,
                                                  name_keyword='接口'))
    assert f['bid_api'] in only_api
    assert f['bid_ui'] not in only_api


def test_detail_spans_users_and_lists_children(two_users_two_batches):
    f = two_users_two_batches
    d = batch_repo.admin_get_batch_detail(f['bid_api'])
    assert d is not None
    assert d['batch']['owner_username'].startswith('bob-')
    assert d['batch']['source'] == 'api'
    assert [s['id'] for s in d['sessions']] == [f['sid']]


@pytest.fixture
def batch_with_many_sessions(two_users_two_batches):
    """一个 7 子任务的批（seq 0..6），其中 seq=6 已软删——分页切片与总数
    都必须排除软删行（与详情 SELECT 的 deleted_at IS NULL 过滤同口径）。
    收尾靠 two_users_two_batches 删批的 FK ON DELETE CASCADE 级联。"""
    f = two_users_two_batches
    with get_db() as conn:
        with conn.cursor() as cur:
            for seq in range(1, 7):
                cur.execute(
                    "INSERT INTO ai_chat_sessions "
                    "(id,user_id,status,batch_id,batch_seq,batch_input_file) "
                    "VALUES (%s,%s,'completed',%s,%s,%s)",
                    ('s-adm-' + uuid.uuid4().hex[:8], f['uid_b'], f['bid_api'],
                     seq, f'uploads/in-{seq}.txt'))
            cur.execute(
                "UPDATE ai_chat_sessions SET deleted_at=now() "
                "WHERE batch_id=%s AND batch_seq=6", (f['bid_api'],))
        conn.commit()
    return f


def test_detail_sessions_pagination_slices_and_counts(batch_with_many_sessions):
    """子任务多的批（生产形态）详情不能一次全吐：分页切片按 batch_seq 稳定
    排序、总数排除软删行、越界页返回空列表但总数仍准确。"""
    f = batch_with_many_sessions
    d = batch_repo.admin_get_batch_detail(f['bid_api'],
                                          sessions_page=1, sessions_page_size=3)
    assert d['sessions_total'] == 6                  # 7 植入 - 1 软删
    assert [s['batch_seq'] for s in d['sessions']] == [0, 1, 2]
    d2 = batch_repo.admin_get_batch_detail(f['bid_api'],
                                           sessions_page=2, sessions_page_size=3)
    assert [s['batch_seq'] for s in d2['sessions']] == [3, 4, 5]
    d3 = batch_repo.admin_get_batch_detail(f['bid_api'],
                                           sessions_page=9, sessions_page_size=3)
    assert d3['sessions'] == []
    assert d3['sessions_total'] == 6


def test_detail_without_pagination_returns_all_sessions(batch_with_many_sessions):
    """不传分页参数的既有调用方（重试流取批名等）行为不变：全量子任务。"""
    f = batch_with_many_sessions
    d = batch_repo.admin_get_batch_detail(f['bid_api'])
    assert len(d['sessions']) == 6
    assert [s['batch_seq'] for s in d['sessions']] == [0, 1, 2, 3, 4, 5]
    assert d['sessions_total'] == 6


def test_detail_missing_returns_none():
    assert batch_repo.admin_get_batch_detail('b-does-not-exist') is None


def test_get_owner_returns_the_real_owner(two_users_two_batches):
    """写路径靠它拿归属用户；返回错的用户会让重试静默失效。"""
    f = two_users_two_batches
    assert batch_repo.admin_get_batch_owner(f['bid_api']) == f['uid_b']
    assert batch_repo.admin_get_batch_owner('b-nope') is None


@pytest.fixture
def batch_with_tied_created_at_messages(two_users_two_batches):
    """线上真实持久化形态：worker 在**同一事务**里批量写入子会话消息，PG 的
    now() 在同一事务内是事务级常量，导致三条消息 created_at 完全相同。

    这条夹具只验证"这种真实形态下查询不出错、结果仍然是按 seq 排出的确定结果"——
    **不承担鉴别力**。已经验证过：在本机默认执行计划下，若把实现误改成按
    created_at 排序，Postgres 对这条查询选的 Index Scan Backward（覆盖
    `(session_id, created_at)` 的 `idx_chat_msg_sess`）对并列值的 tie-break 恰好
    也会重现 seq 顺序——这条用例照样通过，看不出实现被改错了（只有用
    `PGOPTIONS="-c enable_indexscan=off -c enable_bitmapscan=off"` 关掉 index scan
    才能现红，CI/日常开发不会这么跑）。真正有鉴别力、且不依赖执行计划的用例见
    下面的 `batch_with_seq_created_at_reversed` 及其两个测试。
    """
    f = two_users_two_batches
    sid = f['sid']
    import json
    with get_db() as conn:
        with conn.cursor() as cur:
            for mid, role, text in (('m-c', 'assistant', '第三条'),
                                    ('m-a', 'user', '第一条'),
                                    ('m-b', 'assistant', '第二条')):
                cur.execute(
                    "INSERT INTO ai_chat_messages (id, session_id, role, content, created_at) "
                    "VALUES (%s,%s,%s,%s::jsonb, TIMESTAMPTZ '2026-01-01 00:00:00+08')",
                    (mid + '-' + sid, sid, role,
                     json.dumps([{'type': 'text', 'text': text}])))
        conn.commit()
    # seq 由 BIGSERIAL 按插入顺序生成：m-c < m-a < m-b
    yield {**f, 'expected_order': ['第三条', '第一条', '第二条']}


@pytest.fixture
def batch_with_seq_created_at_reversed(two_users_two_batches):
    """**关键夹具**：seq 与 created_at 的顺序故意相反，让排序鉴别力不依赖
    Postgres 执行计划对并列值的 tie-break（对照上面 `batch_with_tied_created_at_messages`
    的说明——那条夹具已被证实无法在默认执行计划下抓出"排序列被改错"这类缺陷）。

    按 seq 递增插入 m1 -> m2 -> m3（m1 seq 最小、最先插入；m3 seq 最大、最后插入），
    但赋予它们**递减**的 created_at（m1 最新、m3 最旧）。于是：
      - 正确实现（ORDER BY seq DESC 取最近的再反转为升序）拿到 m1, m2, m3——
        与插入顺序一致的自然阅读顺序。
      - 若误按 created_at 排序，ORDER BY created_at DESC 取"最近的"会先取到 m1、
        再 m2、再 m3，反转后是 m3, m2, m1——与正确结果**完全颠倒**。
    两个方向都没有并列值，结果不吃 tie-break，与 Postgres 选择哪种执行计划无关，
    误改排序列必然被抓包。
    """
    f = two_users_two_batches
    sid = f['sid']
    import json
    rows = (
        ('m1', 'user', '第一条', '2026-01-01 00:00:03+08'),
        ('m2', 'assistant', '第二条', '2026-01-01 00:00:02+08'),
        ('m3', 'assistant', '第三条', '2026-01-01 00:00:01+08'),
    )
    with get_db() as conn:
        with conn.cursor() as cur:
            for mid, role, text, created_at in rows:
                cur.execute(
                    "INSERT INTO ai_chat_messages (id, session_id, role, content, created_at) "
                    "VALUES (%s,%s,%s,%s::jsonb,%s::timestamptz)",
                    (mid + '-' + sid, sid, role,
                     json.dumps([{'type': 'text', 'text': text}]), created_at))
        conn.commit()
    # seq 由 BIGSERIAL 按插入顺序生成：m1 < m2 < m3；created_at 与之完全相反。
    yield {**f, 'expected_order': ['第一条', '第二条', '第三条']}


def _texts(res):
    out = []
    for m in res['messages']:
        for p in (m['content'] or []):
            if p.get('type') == 'text':
                out.append(p['text'])
    return out


def test_messages_return_seq_order_even_when_created_at_is_tied(batch_with_tied_created_at_messages):
    """真实形态（同事务写入、created_at 全同）下不崩、结果仍按 seq 排出确定顺序。

    不是鉴别力用例——见 fixture docstring；鉴别力由
    `test_messages_ordered_by_seq_not_created_at` 承担。
    """
    f = batch_with_tied_created_at_messages
    res = batch_repo.admin_get_child_messages(f['bid_api'], f['sid'])
    assert _texts(res) == f['expected_order']
    assert res['total'] == 3
    assert res['truncated'] is False


def test_messages_ordered_by_seq_not_created_at(batch_with_seq_created_at_reversed):
    """核心鉴别用例：created_at 与 seq 顺序故意相反，不吃任何 tie-break /
    执行计划——若实现误改成按 created_at 排序，结果会完全颠倒，必然变红。"""
    f = batch_with_seq_created_at_reversed
    res = batch_repo.admin_get_child_messages(f['bid_api'], f['sid'])
    assert _texts(res) == f['expected_order']
    assert res['total'] == 3
    assert res['truncated'] is False


def test_messages_truncate_to_the_most_recent(batch_with_seq_created_at_reversed):
    """截断必须取**按 seq 的最近**若干条，并仍以 seq 升序返回（自然阅读顺序）。

    用 created_at 与 seq 反向的夹具，保证这一点也不依赖执行计划的 tie-break——
    若误按 created_at 截断，取到的会是另外两条消息，而不是 expected_order[-2:]。
    """
    f = batch_with_seq_created_at_reversed
    res = batch_repo.admin_get_child_messages(f['bid_api'], f['sid'], limit=2)
    assert res['truncated'] is True
    assert res['total'] == 3
    assert _texts(res) == f['expected_order'][-2:]     # 按 seq 最近 2 条，升序


def test_messages_reject_session_from_another_batch(two_users_two_batches):
    """sessionId 必须属于该 batchId，否则这个路径就成了"用任意 batchId 读任意会话"。"""
    f = two_users_two_batches
    assert batch_repo.admin_get_child_messages(f['bid_ui'], f['sid']) is None
