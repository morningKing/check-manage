"""Tests for the in-process BatchWorker. OpenCode is mocked."""
import os
import sys
import uuid
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import agent_ledger, verifier  # noqa: E402 —— 动作门禁/判官接线用例


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def user_id(db_conn):
    """Insert a throwaway user, yield its UUID, clean up after."""
    uid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s, %s, %s, %s, 'developer')",
            (uid, f'be_user_{uid[:8]}', 'x', f'BE User {uid[:8]}'),
        )
    db_conn.commit()
    yield uid
    # Clean up in dependency order
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_sessions WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM ai_chat_batches WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _seed_batch(db_conn, user_id, n_sessions=3):
    """Insert a batch + n_sessions pending sessions, return (batch_id, [session_ids])."""
    bid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ai_chat_batches (id, user_id, name, prompt, total) "
            "VALUES (%s, %s, 'engine-test', 'p', %s)",
            (bid, user_id, n_sessions),
        )
        sids = []
        for seq in range(n_sessions):
            sid = str(uuid.uuid4())
            cur.execute(
                "INSERT INTO ai_chat_sessions "
                "  (id, user_id, status, batch_id, batch_seq, batch_input_file) "
                "VALUES (%s, %s, 'pending', %s, %s, %s)",
                (sid, user_id, bid, seq, f'batch-staging/x/{seq}.txt'),
            )
            sids.append(sid)
    db_conn.commit()
    return bid, sids


# ---------------------------------------------------------------------------
# Test 1: claim respects limit
# ---------------------------------------------------------------------------

def test_claim_marks_batch_running(user_id, db_conn):
    """The batch flips pending -> running the moment its first child is claimed,
    so the sidebar shows 运行中 while children run (not 待运行 until one finishes)."""
    from utils.batch_engine import BatchWorker
    bid, sids = _seed_batch(db_conn, user_id, n_sessions=2)   # batch defaults to 'pending'
    # 认领是全局的(共享开发库):清掉其他用例遗留的 pending 行,保证本用例
    # 种子被确定性地认领,不与残留互相抢。
    # M8 治理：仅清理「测试命名」批次（AITEST-*/e2e*/*-test 等），
    # 不再无差别删除共享库里真实用户的 pending 数据。
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_sessions s USING ai_chat_batches b "
                    "WHERE s.batch_id = b.id AND s.status='pending' "
                    "  AND b.id <> %s "
                    "  AND (b.name LIKE 'AITEST-%%' OR b.name IN ('p0-test', "
                    "       'p1-test', 'engine-test', 'pause-test', 'gap-test'))", (bid,))
    db_conn.commit()
    BatchWorker()._claim_pending_sessions(limit=1)
    db_conn.rollback()   # drop our snapshot so we see the worker's committed update
    with db_conn.cursor() as cur:
        cur.execute("SELECT status FROM ai_chat_batches WHERE id = %s", (bid,))
        assert cur.fetchone()[0] == 'running'


def test_claim_pending_respects_limit(user_id, db_conn):
    from utils.batch_engine import BatchWorker
    bid, sids = _seed_batch(db_conn, user_id, n_sessions=5)
    w = BatchWorker()
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_sessions s USING ai_chat_batches b "
                    "WHERE s.batch_id = b.id AND s.status='pending' "
                    "  AND b.id <> %s "
                    "  AND (b.name LIKE 'AITEST-%%' OR b.name IN ('p0-test', "
                    "       'p1-test', 'engine-test', 'pause-test', 'gap-test'))", (bid,))
    db_conn.commit()
    claimed = w._claim_pending_sessions(limit=2)
    assert len(claimed) == 2
    # Claimed rows are now status='running' in DB
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM ai_chat_sessions "
            "WHERE batch_id = %s AND status = 'running'",
            (bid,),
        )
        assert cur.fetchone()[0] == 2


def test_claim_orders_by_batch_priority_then_created_at(user_id, db_conn):
    """批任务优先级：priority 大的先认领；同优先级按子会话 created_at、batch_seq FIFO。"""
    from datetime import datetime, timezone, timedelta
    from utils.batch_engine import BatchWorker

    def seed(priority, offset_min):
        bid = str(uuid.uuid4())
        sid = str(uuid.uuid4())
        ts = datetime.now(timezone.utc) - timedelta(minutes=offset_min)
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_chat_batches "
                "  (id, user_id, name, prompt, total, priority, created_at) "
                "VALUES (%s, %s, 'engine-test', 'p', 1, %s, %s)",
                (bid, user_id, priority, ts),
            )
            cur.execute(
                "INSERT INTO ai_chat_sessions "
                "  (id, user_id, status, batch_id, batch_seq, batch_input_file, created_at) "
                "VALUES (%s, %s, 'pending', %s, 0, 'x', %s)",
                (sid, user_id, bid, ts),
            )
        db_conn.commit()
        return bid, sid

    # 清掉其它 engine 测试遗留 pending，防止抢占 limit=4 的名额
    with db_conn.cursor() as cur:
        cur.execute(
            "DELETE FROM ai_chat_sessions s USING ai_chat_batches b "
            "WHERE s.batch_id = b.id AND s.status='pending' "
            "  AND (b.name LIKE 'AITEST-%%' OR b.name IN ('p0-test', "
            "       'p1-test', 'engine-test', 'pause-test', 'gap-test'))")
    db_conn.commit()
    a = seed(53, 20)   # 最高优先级，较晚创建仍优先
    b = seed(37, 30)   # 同优先级较早创建
    c = seed(37, 10)   # 同优先级较晚创建
    d = seed(21, 40)   # 低优先级虽最早创建也排最后
    claimed = BatchWorker()._claim_pending_sessions(limit=4)
    assert [r['id'] for r in claimed] == [a[1], b[1], c[1], d[1]]


# ---------------------------------------------------------------------------
# Standalone /v1/ai-sessions children (open_api_ai_sessions.py): a session
# with batch_id=NULL, api_key_id set, prompt stashed in continue_prompt.
# ---------------------------------------------------------------------------

def _seed_standalone_session(db_conn, user_id, *, prompt='hello', agent=None, model=None,
                             files=None):
    """Insert a throwaway api_keys row + a pending, batch-less session.
    Returns (session_id, api_key_id); caller's `user_id` fixture cleans up the
    session (WHERE user_id=...), but the api_keys row needs its own cleanup.

    `files` (optional list of {"name","path"}) seeds input_files exactly like
    open_api_ai_sessions.py::create() does after validation."""
    import psycopg2.extras
    key_id = f'ak-test-{uuid.uuid4().hex[:8]}'
    sid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO api_keys (id, name, key_hash) VALUES (%s, %s, %s)",
            (key_id, 'engine-test-key', f'fake-hash-{key_id}'),
        )
        cur.execute(
            "INSERT INTO ai_chat_sessions "
            "  (id, user_id, status, batch_id, continue_prompt, agent, model, "
            "   api_key_id, input_files) "
            "VALUES (%s, %s, 'pending', NULL, %s, %s, %s, %s, %s)",
            (sid, user_id, prompt, agent, model, key_id,
             psycopg2.extras.Json(files) if files else None),
        )
    db_conn.commit()
    return sid, key_id


def _cleanup_api_key(db_conn, key_id):
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM api_keys WHERE id = %s", (key_id,))
    db_conn.commit()


def test_prepare_workspace_empty_staged_path_does_not_copy_workspace_root(tmp_path, monkeypatch):
    """回归测试：staged_file_path='' 曾经会把整个 workspace 根目录（含其它
    session 的文件）递归拷进这个 session 自己的 uploads/。"""
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    other_session = root / 'someone-else' / 'other-sid'
    other_session.mkdir(parents=True)
    (other_session / 'secret.txt').write_text('should not leak')
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    ws = eng._prepare_workspace('u1', 'sid-standalone', '')

    uploads = list(Path(ws, 'uploads').iterdir()) if Path(ws, 'uploads').exists() else []
    assert uploads == []


def test_prepare_workspace_accepts_list_of_paths(tmp_path, monkeypatch):
    """staged_file_path as a list copies every entry into uploads/ — used by
    standalone /v1/ai-sessions children with 2+ files (input_files), which
    need not share a common parent staging directory."""
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    staging_a = root / 'batch-staging' / 'u1' / 'upload-a'
    staging_a.mkdir(parents=True)
    (staging_a / 'report1.pdf').write_text('report one')
    staging_b = root / 'batch-staging' / 'u1' / 'upload-b'
    staging_b.mkdir(parents=True)
    (staging_b / 'report2.pdf').write_text('report two')
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    ws = eng._prepare_workspace('u1', 'sid-multi', [
        'batch-staging/u1/upload-a/report1.pdf',
        'batch-staging/u1/upload-b/report2.pdf',
    ])

    uploaded = sorted(p.name for p in Path(ws, 'uploads').iterdir())
    assert uploaded == ['report1.pdf', 'report2.pdf']
    assert Path(ws, 'uploads', 'report1.pdf').read_text() == 'report one'
    assert Path(ws, 'uploads', 'report2.pdf').read_text() == 'report two'


def test_prepare_workspace_single_element_list_matches_string_behavior(tmp_path, monkeypatch):
    """A one-item list and the equivalent plain string produce the same
    uploads/ contents — the list form is a pure generalization, not a
    separate code path for existing single-file callers."""
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    staging = root / 'batch-staging' / 'u1' / 'upload-a'
    staging.mkdir(parents=True)
    (staging / 'report1.pdf').write_text('report one')
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    ws = eng._prepare_workspace('u1', 'sid-single', ['batch-staging/u1/upload-a/report1.pdf'])

    assert [p.name for p in Path(ws, 'uploads').iterdir()] == ['report1.pdf']


def test_prepare_workspace_list_raises_on_missing_entry(tmp_path, monkeypatch):
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    root.mkdir(parents=True)
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    with pytest.raises(FileNotFoundError):
        eng._prepare_workspace('u1', 'sid-missing', ['batch-staging/u1/gone/x.pdf'])


def test_with_input_hint_single_file_names_it(user_id):
    from utils.batch_engine import BatchWorker
    row = {'input_files': [{'name': 'report1.pdf', 'path': 'batch-staging/u1/a/report1.pdf'}]}
    hint = BatchWorker._with_input_hint('总结一下。', row)
    assert 'uploads/report1.pdf' in hint
    assert hint.endswith('总结一下。')


def test_with_input_hint_multi_file_does_not_name_any_single_file(user_id):
    from utils.batch_engine import BatchWorker
    row = {'input_files': [
        {'name': 'report1.pdf', 'path': 'batch-staging/u1/a/report1.pdf'},
        {'name': 'report2.pdf', 'path': 'batch-staging/u1/b/report2.pdf'},
    ]}
    hint = BatchWorker._with_input_hint('总结一下。', row)
    assert 'uploads/ 目录下（共 2 个）' in hint
    assert 'report1.pdf' not in hint
    assert 'report2.pdf' not in hint


def test_with_input_hint_falls_back_to_batch_input_file_when_no_input_files(user_id):
    """input_files 恒为空的既有路径（批任务子会话）行为不变。"""
    from utils.batch_engine import BatchWorker
    row = {'input_files': None, 'batch_input_file': 'batch-staging/u1/a/report1.pdf'}
    hint = BatchWorker._with_input_hint('总结一下。', row)
    assert 'uploads/report1.pdf' in hint


def test_run_one_standalone_session_with_multiple_files(user_id, db_conn, monkeypatch, tmp_path):
    """两个文件都真的被拷进这个会话自己的 uploads/，且 prompt 提示语没有点名
    某一个具体文件（措辞见 _with_input_hint 的多文件分支）。"""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    staging = root / 'batch-staging' / user_id / 'upload-x'
    staging.mkdir(parents=True)
    (staging / 'report1.pdf').write_text('report one')
    (staging / 'report2.pdf').write_text('report two')
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    files = [
        {'name': 'report1.pdf', 'path': f'batch-staging/{user_id}/upload-x/report1.pdf'},
        {'name': 'report2.pdf', 'path': f'batch-staging/{user_id}/upload-x/report2.pdf'},
    ]
    sid, key_id = _seed_standalone_session(
        db_conn, user_id, prompt='请总结这两份报告。', files=files)
    try:
        fake_oc = MagicMock()
        fake_oc.create_session.return_value = 'oc-multi-1'
        fake_oc.list_agents.return_value = [{'name': 'build', 'mode': 'primary'}]
        fake_oc.send_message.return_value = {'id': 'msg-1'}
        fake_oc.list_messages.return_value = [
            {'role': 'assistant', 'finished': True,
             'content': [{'type': 'text', 'text': '两份报告都已读取。'}]}
        ]
        fake_oc.get_messages.return_value = []
        monkeypatch.setattr(eng, 'opencode_client', fake_oc)

        w = BatchWorker()
        claimed = w._claim_pending_sessions(limit=1)
        assert claimed[0]['input_files'] == files
        w._run_one(claimed[0])

        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT status, workspace_path FROM ai_chat_sessions WHERE id = %s", (sid,))
            status, ws_path = cur.fetchone()
            assert status == 'completed'
            uploaded = sorted(p.name for p in Path(ws_path, 'uploads').iterdir())
            assert uploaded == ['report1.pdf', 'report2.pdf']

        sent_prompt = fake_oc.send_message.call_args[0][1]
        assert 'uploads/ 目录下（共 2 个）' in sent_prompt
    finally:
        _cleanup_api_key(db_conn, key_id)


def test_claim_picks_up_standalone_session(user_id, db_conn):
    """batch_id IS NULL 但 api_key_id 非空的行也要被 dispatcher 捞到——不是只有
    批任务子会话才能进 pending/running 状态机。"""
    from utils.batch_engine import BatchWorker
    sid, key_id = _seed_standalone_session(db_conn, user_id)
    try:
        w = BatchWorker()
        claimed = w._claim_pending_sessions(limit=1)
        assert len(claimed) == 1
        assert claimed[0]['id'] == sid
        assert claimed[0]['batch_id'] is None
        with db_conn.cursor() as cur:
            cur.execute("SELECT status FROM ai_chat_sessions WHERE id = %s", (sid,))
            assert cur.fetchone()[0] == 'running'
    finally:
        _cleanup_api_key(db_conn, key_id)


def test_run_one_standalone_session_happy_path(user_id, db_conn, monkeypatch, tmp_path):
    """无父批任务的独立会话：prompt 从 continue_prompt 取、agent/model 从会话
    行取、_mark_done 不会因为 batch_id=None 报错。

    D4 修复后契约：continue_prompt 在认领时**保留**——重试/重执行需要取回
    原始请求（standalone 行没有父批任务行可回读）；终态行不会再被 dispatcher
    认领，残留无副作用。"""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    sid, key_id = _seed_standalone_session(
        db_conn, user_id, prompt='帮我写一句问候语', agent='build', model='m1')
    try:
        fake_oc = MagicMock()
        fake_oc.create_session.return_value = 'oc-standalone-1'
        fake_oc.list_agents.return_value = [{'name': 'build', 'mode': 'primary'}]
        fake_oc.send_message.return_value = {'id': 'msg-1'}
        fake_oc.list_messages.return_value = [
            {'role': 'assistant', 'finished': True,
             'content': [{'type': 'text', 'text': '你好！'}]}
        ]
        fake_oc.get_messages.return_value = []
        monkeypatch.setattr(eng, 'opencode_client', fake_oc)
        ws = str(tmp_path)
        monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

        w = BatchWorker()
        claimed = w._claim_pending_sessions(limit=1)
        w._run_one(claimed[0])

        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT status, opencode_session_id, last_message_preview, continue_prompt "
                "FROM ai_chat_sessions WHERE id = %s",
                (sid,),
            )
            status, oc_id, preview, remaining_prompt = cur.fetchone()
            assert status == 'completed'
            assert oc_id == 'oc-standalone-1'
            assert preview is not None
            assert remaining_prompt == '帮我写一句问候语'  # 保留原始 prompt（D4：重试可复用）

        # send_message got the sourced agent/model (not None from a missing batch row)
        assert fake_oc.send_message.call_args.kwargs['agent'] == 'build'
        assert fake_oc.send_message.call_args.kwargs['model'] == 'm1'
    finally:
        _cleanup_api_key(db_conn, key_id)


def test_run_one_batch_child_prefers_assigned_session_model(
        user_id, db_conn, monkeypatch, tmp_path):
    """多模型批（2026-10-27）派发契约：批子会话的 model 快照（创建/编辑时
    轮询分配进 ai_chat_sessions.model）优先于批级 model——这是「子会话真的
    用各自模型跑」的最后一环。seq0 无快照 → 回退批级；seq1 有快照 → 快照
    生效；send_message 与执行审计 attempt 的 effective_model 都要拿到。"""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, 2)
    try:
        with db_conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_batches SET model = 'batch/default' "
                        "WHERE id = %s", (bid,))
            # 仅 seq1 有轮询分配快照（seq0 = 单模型/未分配场景，NULL 回退）
            cur.execute("UPDATE ai_chat_sessions SET model = 'child/assigned' "
                        "WHERE id = %s", (sids[1],))
        db_conn.commit()

        fake_oc = MagicMock()
        fake_oc.create_session.return_value = 'oc-mm'
        fake_oc.list_agents.return_value = [{'name': 'build', 'mode': 'primary'}]
        fake_oc.send_message.return_value = {'id': 'msg-1'}
        fake_oc.list_messages.return_value = [
            {'role': 'assistant', 'finished': True,
             'content': [{'type': 'text', 'text': '好'}]}
        ]
        fake_oc.get_messages.return_value = []
        monkeypatch.setattr(eng, 'opencode_client', fake_oc)
        ws = str(tmp_path)
        monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

        w = BatchWorker()
        claimed = w._claim_pending_sessions(limit=2)
        claimed.sort(key=lambda r: r['batch_seq'])
        for row in claimed:
            w._run_one(row)

        models_by_seq = {}
        for call in fake_oc.send_message.call_args_list:
            models_by_seq[call.kwargs['model']] = call.kwargs.get('model')
        sent = [c.kwargs['model'] for c in fake_oc.send_message.call_args_list]
        assert sorted(sent, key=lambda m: {'batch/default': 0, 'child/assigned': 1}[m]) \
            == ['batch/default', 'child/assigned']

        # 执行审计：effective_model 逐子会话与派发一致（真跑时的可查证据）
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT s.batch_seq, a.effective_model FROM ai_execution_attempts a "
                "JOIN ai_chat_sessions s ON s.id = a.session_id "
                "WHERE s.batch_id = %s AND a.effective_model IS NOT NULL "
                "ORDER BY s.batch_seq", (bid,))
            audit = cur.fetchall()
        assert audit == [(0, 'batch/default'), (1, 'child/assigned')]
    finally:
        with db_conn.cursor() as cur:
            cur.execute("DELETE FROM ai_chat_sessions WHERE batch_id = %s", (bid,))
            cur.execute("DELETE FROM ai_chat_batches WHERE id = %s", (bid,))
        db_conn.commit()


def test_run_one_standalone_session_failure_does_not_touch_batches_table(
        user_id, db_conn, monkeypatch, tmp_path):
    """batch_id=None 时 _mark_failed 不该再去碰 ai_chat_batches（之前是安全的
    空操作，现在直接跳过）——这里断言失败路径本身照常工作。"""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    sid, key_id = _seed_standalone_session(db_conn, user_id, prompt='p')
    try:
        fake_oc = MagicMock()
        fake_oc.create_session.side_effect = RuntimeError('opencode unreachable')
        monkeypatch.setattr(eng, 'opencode_client', fake_oc)
        monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: str(tmp_path))

        w = BatchWorker()
        claimed = w._claim_pending_sessions(limit=1)
        w._run_one(claimed[0])  # must not raise

        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT status, error_message FROM ai_chat_sessions WHERE id = %s", (sid,))
            status, error = cur.fetchone()
            assert status == 'failed'
            assert 'opencode unreachable' in (error or '')
    finally:
        _cleanup_api_key(db_conn, key_id)


# ---------------------------------------------------------------------------
# Test 2: happy path → completed
# ---------------------------------------------------------------------------

def test_run_one_happy_path_marks_completed(user_id, db_conn, monkeypatch, tmp_path):
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)

    # Stub OpenCode interactions
    fake_oc = MagicMock()
    fake_oc.create_session.return_value = 'oc-session-1'
    fake_oc.send_message.return_value = {'id': 'msg-1'}
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'done!'}]}
    ]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, opencode_session_id, last_message_preview "
            "FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, oc_id, preview = cur.fetchone()
        assert status == 'completed'
        assert oc_id == 'oc-session-1'
        assert preview is not None

        cur.execute(
            "SELECT status, done, failed FROM ai_chat_batches WHERE id = %s",
            (bid,),
        )
        bstatus, done, failed = cur.fetchone()
        assert done == 1 and failed == 0
        assert bstatus == 'completed'


# ---------------------------------------------------------------------------
# Test 2b: mem0 injection into the prompt + extraction after completion
# ---------------------------------------------------------------------------

def test_run_one_boot_timing_log_segments(user_id, db_conn, monkeypatch, tmp_path,
                                          caplog):
    """启动耗时观测（batch boot 系列）：claim 打排队时长，_run_one 逐段计时
    （ctx/prompt_build/prepare_workspace/…/user_persist/send），send 后打
    summary 汇总——「批创建→系统提示词上屏」的每一步耗时可从日志直接对齐
    （生产慢启动取证入口：grep "batch boot" ai_chat.log）。"""
    import logging
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    fake_oc = MagicMock()
    fake_oc.create_session.return_value = 'oc-boot-1'
    fake_oc.send_message.return_value = {'id': 'msg-1'}
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'done!'}]}]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: str(tmp_path))

    with caplog.at_level(logging.INFO, logger='utils.batch_engine'):
        w = BatchWorker()
        claimed = w._claim_pending_sessions(limit=1)
        w._run_one(claimed[0])
    lines = [r.message for r in caplog.records
             if 'batch boot' in (r.message or '')]
    joined = '\n'.join(lines)
    assert 'step=queue waited=' in joined          # claim：排队时长
    for step in ('step=ctx', 'step=prompt_build', 'step=prepare_workspace',
                 'step=skills', 'step=agent_check', 'step=create_session',
                 'step=audit', 'step=user_persist', 'step=send'):
        assert step in joined, f'missing boot segment log: {step}'
    assert 'summary total=' in joined               # 汇总行
    assert 'prepare_workspace=' in joined           # 分解字段
    assert 'oc=oc-boot-1' in joined


def test_run_one_injects_memory_but_does_not_record(user_id, db_conn, monkeypatch, tmp_path):
    """记忆注入：发给 OpenCode 的 prompt 应包含 render_memory_block 的输出；
    批任务成功完成后不再自动归档写入长期记忆（2026-12-16：记忆只能由人主动追加）。"""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng
    import utils.memory as mem
    import utils.memory_local as mem_local
    import utils.memory_registry as memreg

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)

    fake_oc = MagicMock()
    fake_oc.create_session.return_value = 'oc-session-1'
    sent_prompts = []

    def _capture_send_message(oc_sid, prompt, **kw):
        sent_prompts.append(prompt)
        return {'id': 'msg-1'}
    fake_oc.send_message.side_effect = _capture_send_message
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'done!'}]}
    ]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

    monkeypatch.setattr(
        mem, 'search_memory',
        lambda user_id, query, limit=5: [{'memory': '偏好用中文回复'}])

    writes = []
    monkeypatch.setattr(mem, 'add_memory_text',
                        lambda *a, **k: writes.append(('mem0', a, k)) or True)
    monkeypatch.setattr(mem_local, 'add_memory_text',
                        lambda *a, **k: writes.append(('local', a, k)) or True)
    monkeypatch.setattr(memreg, 'add_memory_text',
                        lambda *a, **k: writes.append(('registry', a, k)) or True)
    # 旧实现的自动归档走 add_memory（已移除）；保留条件补丁让本用例在旧代码上失败。
    if hasattr(mem, 'add_memory'):
        monkeypatch.setattr(mem, 'add_memory',
                            lambda *a, **k: writes.append(('mem0_add', a, k)))
    if hasattr(memreg, 'add_memory'):
        monkeypatch.setattr(memreg, 'add_memory',
                            lambda *a, **k: writes.append(('registry_add', a, k)))

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])
    import time as _t
    _t.sleep(0.2)   # 旧实现是 daemon 线程写入，给线程落地窗口

    assert sent_prompts, 'send_message was never called'
    assert '偏好用中文回复' in sent_prompts[0]
    assert '关于当前用户的长期记忆' in sent_prompts[0]
    assert writes == [], f'批任务不应自动写记忆: {writes}'


# ---------------------------------------------------------------------------
# Test 3: HTTP error → failed
# ---------------------------------------------------------------------------

def test_run_one_http_error_marks_failed(user_id, db_conn, monkeypatch, tmp_path):
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)

    fake_oc = MagicMock()
    fake_oc.create_session.side_effect = RuntimeError("opencode 500")
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, error_message FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, err = cur.fetchone()
        assert status == 'failed'
        assert 'opencode 500' in (err or '')

        cur.execute(
            "SELECT status, done, failed FROM ai_chat_batches WHERE id = %s",
            (bid,),
        )
        bstatus, done, failed = cur.fetchone()
        assert done == 0 and failed == 1
        assert bstatus == 'failed'


# ---------------------------------------------------------------------------
# Test 4: timeout → failed
# ---------------------------------------------------------------------------

def test_run_one_timeout_marks_failed(user_id, db_conn, monkeypatch, tmp_path):
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)

    fake_oc = MagicMock()
    fake_oc.create_session.return_value = 'oc-session-T'
    fake_oc.send_message.return_value = {'id': 'msg-1'}
    # Never finishes — finished=False always
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': False, 'content': []}
    ]
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

    w = BatchWorker()
    w.SESSION_TIMEOUT_SEC = 1   # speed up the test
    w.POLL_INTERVAL_SEC = 0.2
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, error_message FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, err = cur.fetchone()
        assert status == 'failed'
        assert '最长执行时间上限' in (err or '')


# ---------------------------------------------------------------------------
# Test 4b: OpenCode session recovery on dispatch failure (mirrors
# routes/ai_chat.py's M3 _recover_session_and_resend for the batch/scan path)
# ---------------------------------------------------------------------------

def test_run_one_recovers_stale_session_on_dispatch_failure(user_id, db_conn, monkeypatch, tmp_path):
    """send_message 第一次派发失败（RequestException）：应新建 OpenCode
    session、把 DB 的 opencode_session_id 更新为新 id、第二次 send_message
    收到「历史摘要 + 原始 prompt」，最终仍正常完成。"""
    import requests
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)

    fake_oc = MagicMock()
    fake_oc.create_session.side_effect = ['oc-stale', 'oc-recovered']
    send_calls = []

    def _send(oc_sid, content, **kw):
        send_calls.append((oc_sid, content))
        if oc_sid == 'oc-stale':
            raise requests.exceptions.ConnectionError('session gone')
        return {'id': 'msg-1'}
    fake_oc.send_message.side_effect = _send
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'recovered reply'}]}
    ]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)
    # No prior history for this brand-new session — render_history_block should
    # return '' (nothing to inject), so the resent content is just the prompt.
    monkeypatch.setattr(eng, 'render_history_block', lambda *a, **kw: '')

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])

    assert [c[0] for c in send_calls] == ['oc-stale', 'oc-recovered'], \
        'expected exactly one retry against the recovered session, no more'

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, opencode_session_id FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, oc_id = cur.fetchone()
        assert status == 'completed'
        assert oc_id == 'oc-recovered', 'DB binding must follow the recovered session'


def test_run_one_continue_mode_recovers_stale_session(user_id, db_conn, monkeypatch, tmp_path):
    """continue 模式（复用存量 opencode_session_id）遇到派发失败时，同样要
    触发恢复，而不是直接落 failed——这是本次要补的那个不对称。"""
    import requests
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    ws = str(tmp_path)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE ai_chat_sessions SET status='pending', "
            "  opencode_session_id='oc-stale', workspace_path=%s, "
            "  continue_prompt='继续：再深入一点' WHERE id=%s",
            (ws, sids[0]),
        )
    db_conn.commit()

    fake_oc = MagicMock()
    fake_oc.create_session.return_value = 'oc-recovered'
    send_calls = []

    def _send(oc_sid, content, **kw):
        send_calls.append((oc_sid, content))
        if oc_sid == 'oc-stale':
            raise requests.exceptions.ConnectionError('session gone')
        return {'id': 'msg-1'}
    fake_oc.send_message.side_effect = _send
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'recovered reply'}]}
    ]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    monkeypatch.setattr(eng, 'render_history_block',
                        lambda *a, **kw: '[此前对话摘要]\n用户: 你好\n\n')

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    assert claimed[0]['opencode_session_id'] == 'oc-stale'   # sanity: is_continue path
    w._run_one(claimed[0])

    assert [c[0] for c in send_calls] == ['oc-stale', 'oc-recovered']
    # The resent content must carry the injected history, not just the bare prompt.
    assert '此前对话摘要' in send_calls[1][1]
    assert '继续：再深入一点' in send_calls[1][1]

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, opencode_session_id FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, oc_id = cur.fetchone()
        assert status == 'completed'
        assert oc_id == 'oc-recovered'


def _seed_continue_child_with_files(db_conn, user_id, ws, files):
    """把批子会话摆进 continue 轮起点：终态后 continue_child 语义的手工种子
    （oc 会话已存在、工作区已存在、continue_prompt/continue_files 已置）。"""
    from psycopg2.extras import Json
    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE ai_chat_sessions SET status='pending', "
            "  opencode_session_id='oc-cont', workspace_path=%s, "
            "  continue_prompt='结合附件继续', continue_files=%s WHERE id=%s",
            (ws, Json(files) if files else None, sids[0]),
        )
    db_conn.commit()
    return bid, sids[0]


def test_run_one_continue_mode_imports_attachments(user_id, db_conn,
                                                    monkeypatch, tmp_path):
    """continue 轮带附件：暂存文件复制进既有工作区 uploads/，prompt 前置
    指位提示（区分于首轮的「本任务的输入文件」措辞），消费后 continue_files
    与 continue_prompt 一同清空。"""
    from psycopg2.extras import Json
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    staging = root / 'batch-staging' / user_id / 'upload-c'
    staging.mkdir(parents=True)
    (staging / '增量.csv').write_text('42,增量', encoding='utf-8')
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    ws = tmp_path / 'ws-cont'
    ws.mkdir()
    files = [{'name': '增量.csv',
              'path': f'batch-staging/{user_id}/upload-c/增量.csv'}]
    bid, sid = _seed_continue_child_with_files(db_conn, user_id, str(ws), files)

    fake_oc = MagicMock()
    send_calls = []

    def _send(oc_sid, content, **kw):
        send_calls.append((oc_sid, content))
        return {'id': 'msg-1'}
    fake_oc.send_message.side_effect = _send
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'done'}]}
    ]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    monkeypatch.setattr(eng, 'render_history_block', lambda *a, **kw: '')

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    assert claimed[0].get('continue_files') == files  # sanity: 列随 RETURNING s.* 可见
    w._run_one(claimed[0])

    # 附件真的进了既有工作区（不是新建工作区）
    imported = ws / 'uploads' / '增量.csv'
    assert imported.exists()
    assert imported.read_text(encoding='utf-8') == '42,增量'
    # prompt 带指位提示且保留原文
    sent = send_calls[0][1]
    assert 'uploads/增量.csv' in sent
    assert '本轮' in sent
    assert sent.rstrip().endswith('结合附件继续')
    # 消费后清空（防重发语义与 continue_prompt 对齐）
    with db_conn.cursor() as cur:
        cur.execute("SELECT status, continue_prompt, continue_files "
                    "FROM ai_chat_sessions WHERE id = %s", (sid,))
        status, cp, cf = cur.fetchone()
    assert status == 'completed'
    assert cp is None
    assert cf is None


def test_run_one_continue_mode_missing_attachment_marks_failed(user_id,
                                                               db_conn,
                                                               monkeypatch,
                                                               tmp_path):
    """暂存附件在 24h TTL 清扫后消失：continue 轮落 failed 且错误信息指明
    附件过期需重新上传——绝不静默发出无附件的 prompt（与首跑 _prepare_workspace
    的 FileNotFoundError 语义对齐）。"""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    root = tmp_path / 'ai-workspaces'
    root.mkdir(parents=True)
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(root))

    ws = tmp_path / 'ws-cont2'
    ws.mkdir()
    files = [{'name': 'gone.csv',
              'path': f'batch-staging/{user_id}/swept/gone.csv'}]
    bid, sid = _seed_continue_child_with_files(db_conn, user_id, str(ws), files)

    fake_oc = MagicMock()
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    monkeypatch.setattr(eng, 'render_history_block', lambda *a, **kw: '')

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])

    fake_oc.send_message.assert_not_called()
    with db_conn.cursor() as cur:
        cur.execute("SELECT status, error_message FROM ai_chat_sessions "
                    "WHERE id = %s", (sid,))
        status, err_msg = cur.fetchone()
    assert status == 'failed'
    assert '附件' in (err_msg or '')
    assert '重新上传' in (err_msg or '')


def test_run_one_recovery_failure_marks_failed_with_recovery_error(user_id, db_conn, monkeypatch, tmp_path):
    """恢复本身也失败（新 session 建出来了，但重发也炸了）：网络类失败先自动
    重新排队（retry_count+1）；预算用尽后再跑，恢复失败落 failed，错误信息
    反映恢复失败的原因，且只重试一次（不会死循环）。"""
    import requests
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)

    fake_oc = MagicMock()
    fake_oc.create_session.side_effect = ['oc-stale', 'oc-recovered',
                                          'oc-retry', 'oc-retry-2']

    def _send(oc_sid, content, **kw):
        raise requests.exceptions.ConnectionError(f'still broken for {oc_sid}')
    fake_oc.send_message.side_effect = _send
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)
    monkeypatch.setattr(eng, 'render_history_block', lambda *a, **kw: '')

    w = BatchWorker()
    claimed = w._claim_pending_sessions(limit=1)
    w._run_one(claimed[0])

    assert fake_oc.create_session.call_count == 2, 'exactly one recovery attempt, no retry loop'

    # 网络类失败 → 自动重排队（pending + retry_count=1），不占批次计数
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, continue_prompt FROM ai_chat_sessions WHERE id = %s",
            (sids[0],))
        status, retry_count, cp = cur.fetchone()
    assert status == 'pending'
    assert retry_count == 1
    assert cp and '继续' in cp
    with db_conn.cursor() as cur:
        cur.execute("SELECT done, failed FROM ai_chat_batches WHERE id = %s", (bid,))
        assert cur.fetchone() == (0, 0)

    # 预算用尽：同样恢复失败 → failed，错误反映恢复失败原因
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_sessions SET status='running', retry_count=2 "
                    "WHERE id = %s", (sids[0],))
    db_conn.commit()
    # P0 generation：重排队已换代，第二次 run 必须带当前代数（旧代数写回会被
    # CAS 拒绝——这正是 stale-write 防线的语义）。
    with db_conn.cursor() as cur:
        cur.execute("SELECT execution_generation FROM ai_chat_sessions WHERE id = %s",
                    (sids[0],))
        _gen = cur.fetchone()[0]
    w._run_one(dict(claimed[0], status='running', retry_count=2,
                    execution_generation=_gen))

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, error_message, opencode_session_id FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, err, oc_id = cur.fetchone()
        assert status == 'failed'
        assert 'oc-retry-2' in (err or ''), \
            'error should reflect the recovery attempt failing, not the original dispatch failure'
        # _set_opencode_id already ran before the resend failed, so the DB
        # binding is left pointing at the (also-broken) recovered session —
        # a subsequent manual retry will try that one next, not loop back to
        # the original stale id.
        assert oc_id == 'oc-retry-2'


# ---------------------------------------------------------------------------
# Test 5: partial status when mix of done + failed
# ---------------------------------------------------------------------------

def test_batch_status_partial_when_mix(user_id, db_conn):
    """When _recompute_batch_status sees done>0 and failed>0 and all terminal,
    parent batch.status = 'partial'."""
    from utils.batch_engine import _recompute_batch_status

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=3)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE ai_chat_sessions SET status = 'completed' WHERE id = %s",
            (sids[0],),
        )
        cur.execute(
            "UPDATE ai_chat_sessions SET status = 'failed' WHERE id = %s",
            (sids[1],),
        )
        cur.execute(
            "UPDATE ai_chat_sessions SET status = 'completed' WHERE id = %s",
            (sids[2],),
        )
        cur.execute(
            "UPDATE ai_chat_batches SET done = 2, failed = 1 WHERE id = %s",
            (bid,),
        )
    db_conn.commit()

    _recompute_batch_status(bid)

    with db_conn.cursor() as cur:
        cur.execute("SELECT status FROM ai_chat_batches WHERE id = %s", (bid,))
        assert cur.fetchone()[0] == 'partial'


# ---------------------------------------------------------------------------
# Test 5b: terminal status fires the open-API completion callback
# ---------------------------------------------------------------------------

def test_recompute_batch_status_fires_callback_on_terminal(user_id, db_conn, monkeypatch):
    """批任务收敛为终态且配置了 callback_url 时，应通过 webhook_engine 异步通知。

    M4 之后默认走 outbox 投递；本测试用 AI_DELIVERY_OUTBOX_ENABLED=0 锁定
    旧直发路径（该路径仍需保持可用，作为 outbox 的降级通道）。"""
    import threading
    import utils.webhook_engine as wh
    from utils.batch_engine import _recompute_batch_status

    monkeypatch.setenv('AI_DELIVERY_OUTBOX_ENABLED', '0')

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE ai_chat_batches SET done = 1, callback_url = %s, callback_secret = %s "
            "WHERE id = %s",
            ('https://example.com/hook', 'sec', bid),
        )
    db_conn.commit()

    called = threading.Event()
    captured = {}

    def _fake_fire(**kwargs):
        captured.update(kwargs)
        called.set()
        return {'success': True}

    monkeypatch.setattr(wh, '_fire_single_webhook', _fake_fire)

    _recompute_batch_status(bid)

    assert called.wait(timeout=5), 'callback webhook was not fired'
    assert captured['webhook_url'] == 'https://example.com/hook'
    assert captured['secret'] == 'sec'
    assert captured['event_type'] == 'ai_batch_completed'
    assert captured['payload']['batchId'] == bid
    assert captured['payload']['status'] == 'completed'


def test_recompute_batch_status_no_callback_when_url_unset(user_id, db_conn, monkeypatch):
    """没配置 callback_url 的批任务收敛为终态时，不应触发任何 webhook 调用。"""
    import utils.webhook_engine as wh
    from utils.batch_engine import _recompute_batch_status

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_batches SET done = 1 WHERE id = %s", (bid,))
    db_conn.commit()

    fire = MagicMock()
    monkeypatch.setattr(wh, '_fire_single_webhook', fire)

    _recompute_batch_status(bid)
    time.sleep(0.2)  # give any (unexpected) background thread a chance to run

    fire.assert_not_called()


# ---------------------------------------------------------------------------
# Test 6: concurrency cap ≤ 3
# ---------------------------------------------------------------------------

def test_concurrency_cap_3(user_id, db_conn, monkeypatch, tmp_path):
    """5 pending sessions → only 3 ever in _running_session_ids simultaneously."""
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=5)
    in_flight_peak = [0]

    fake_oc = MagicMock()

    def slow_create(*a, **kw):
        time.sleep(0.05)   # spread out work so ≤3 truly overlap
        return 'oc'

    fake_oc.create_session.side_effect = slow_create
    fake_oc.send_message.return_value = {'id': 'm'}
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'ok'}]}
    ]
    fake_oc.get_messages.return_value = []
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)
    ws = str(tmp_path)
    monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: ws)

    w = BatchWorker()
    original_run_one = w._run_one

    def watching_run_one(s):
        # Measure BEFORE running so in-flight count includes this session
        with w._lock:
            in_flight_peak[0] = max(in_flight_peak[0], len(w._running_session_ids))
        original_run_one(s)

    w._run_one = watching_run_one
    w.start()

    # Wake the dispatcher immediately after seeding (10s default wait is too long)
    w.notify()

    # Wait for all 5 to drain (done + failed == 5), max 12 seconds
    for _ in range(60):
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT done + failed FROM ai_chat_batches WHERE id = %s",
                (bid,),
            )
            row = cur.fetchone()
            if row and row[0] == 5:
                break
        time.sleep(0.2)

    w.stop()

    assert in_flight_peak[0] <= 3


# ---------------------------------------------------------------------------
# Test 7: restart audit resets orphaned 'running' batch sessions
# ---------------------------------------------------------------------------

def test_restart_audit_resets_orphaned_running(user_id, db_conn, monkeypatch):
    """H8 后遗留 running 行不再无条件重放，由恢复决策表接管：
    OpenCode 会话丢失（404）→ 带准确原因失败。"""
    from unittest.mock import MagicMock
    import requests as _requests
    from utils.batch_engine import BatchWorker
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE ai_chat_sessions SET status = 'running', lease_owner='dead', "
            "  lease_until = NOW() - interval '10 minutes', "
            "  opencode_session_id = 'ses_dead404' WHERE id = %s",
            (sids[0],),
        )
    db_conn.commit()

    def _raise_404(oc, directory=''):
        resp = MagicMock()
        resp.status_code = 404
        raise _requests.HTTPError('404', response=resp)

    fake = MagicMock()
    fake.get_messages.side_effect = _raise_404
    monkeypatch.setattr(eng, 'opencode_client', fake)

    w = BatchWorker()
    w._reconcile_stale_running()

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status, error_message FROM ai_chat_sessions WHERE id = %s",
            (sids[0],),
        )
        status, err = cur.fetchone()
    assert status == 'failed'
    assert 'OpenCode 会话已失效' in err


def test_create_batch_stores_provision_and_context_returns_it(user_id, db_conn):
    """create_batch persists provision_repo/ref and the worker reads them via
    _fetch_batch_context (so the provisioning step gets them per run)."""
    from utils.batch_repo import create_batch
    from utils.batch_engine import BatchWorker
    data = create_batch(
        user_id, name='prov-test', prompt='do', template_id=None,
        files=[{'name': 'r.txt', 'path': 'batch-staging/x/r.txt'}],
        agent='my-agent', provision_repo='https://example.com/agents.git',
        provision_ref='main')
    bid = data['batch']['id']
    assert data['batch']['provision_repo'] == 'https://example.com/agents.git'
    assert data['batch']['provision_ref'] == 'main'
    ctx = BatchWorker()._fetch_batch_context(bid)
    prompt, agent, model, repo, ref = ctx
    assert (agent, repo, ref) == ('my-agent', 'https://example.com/agents.git', 'main')


def test_await_finished_no_session_cap_but_stall_still_guards(monkeypatch):
    """With SESSION_TIMEOUT_SEC=0 (no hard cap, the requested 'no timeout'), a
    working turn isn't clock-killed, but a genuinely idle/frozen turn is still
    caught by the stall watchdog."""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    from utils.batch_engine import _SessionTimeout
    import pytest as _pytest
    w = eng.BatchWorker()
    w.SESSION_TIMEOUT_SEC = 0      # no hard cap
    w.STALL_TIMEOUT_SEC = 0.3
    w.THINKING_STALL_TIMEOUT_SEC = 0.3   # content=[] 是盲区形态，两层一起压小
    w.POLL_INTERVAL_SEC = 0.02
    idle = {'role': 'assistant', 'finished': False, 'finish': None,
            'running_tool': False, 'content': []}
    fake = MagicMock(); fake.list_messages.return_value = [idle]
    monkeypatch.setattr(eng, 'opencode_client', fake)
    with _pytest.raises(_SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    assert ei.value.reason == 'stalled (no progress)'
    assert '没有任何新进展' in str(ei.value)


def test_await_finished_calls_on_progress_for_live_persist(monkeypatch):
    """The worker persists the conversation off its own REST poll (so the live
    view works without SSE): on_progress is invoked while the turn runs."""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    w = eng.BatchWorker()
    w.POLL_INTERVAL_SEC = 0.02
    w.PROGRESS_PERSIST_SEC = 0
    running = {'role': 'assistant', 'finished': False, 'finish': 'tool-calls',
               'running_tool': True, 'content': []}
    done = {'role': 'assistant', 'finished': True, 'finish': 'stop',
            'running_tool': False, 'content': [{'type': 'text', 'text': 'ok'}]}
    seq = [[running]] * 3 + [[done]]
    calls = {'i': 0}
    fake = MagicMock()
    def lm(oc, directory=''):
        i = min(calls['i'], len(seq) - 1); calls['i'] += 1; return seq[i]
    fake.list_messages.side_effect = lm
    monkeypatch.setattr(eng, 'opencode_client', fake)
    progress = {'n': 0}
    w._await_finished('oc', 'sid-test', on_progress=lambda: progress.__setitem__('n', progress['n'] + 1))
    assert progress['n'] >= 2   # persisted live during the run, not just at the end


def test_progress_signature_counts_tool_activity():
    """A delegating subagent shows as a long-running `task` tool with no new
    text — the signature must still change as the tool advances, else the stall
    watchdog falsely fires."""
    from utils.batch_engine import BatchWorker
    sig = BatchWorker._progress_signature
    pending = [{'role': 'assistant', 'content': [
        {'type': 'tool_use', 'name': 'task', 'status': 'pending', 'output_len': 0}]}]
    running = [{'role': 'assistant', 'content': [
        {'type': 'tool_use', 'name': 'task', 'status': 'running', 'output_len': 0}]}]
    grew = [{'role': 'assistant', 'content': [
        {'type': 'tool_use', 'name': 'task', 'status': 'running', 'output_len': 120}]}]
    # status change and output growth both register as progress
    assert sig(pending) != sig(running)
    assert sig(running) != sig(grew)


def test_progress_signature_counts_reasoning_growth():
    """Extended-thinking models stream reasoning tokens for a while before any
    text/tool part appears — that must register as progress too, else a
    genuinely active turn is indistinguishable from a dead one."""
    from utils.batch_engine import BatchWorker
    sig = BatchWorker._progress_signature
    short = [{'role': 'assistant', 'content': [{'type': 'reasoning', 'text': 'thinking'}]}]
    longer = [{'role': 'assistant', 'content': [{'type': 'reasoning', 'text': 'thinking about it more'}]}]
    assert sig(short) != sig(longer)


def test_await_finished_no_stall_while_reasoning_growing(monkeypatch):
    """A turn that's streaming reasoning tokens (no text/tool part yet) must NOT
    be killed by the stall watchdog — regression guard for a real incident where
    a long-thinking turn got marked 'failed' by the stall watchdog while OpenCode
    (never aborted) kept running and finished moments later, leaving a session
    that actually completed marked as failed."""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.5
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 5
    # Each poll returns a slightly longer reasoning text -> real progress.
    seq = [[{'role': 'assistant', 'finished': False, 'finish': None,
             'running_tool': False,
             'content': [{'type': 'reasoning', 'text': 'x' * i}]}]
           for i in range(1, 61)]
    seq.append([{'role': 'assistant', 'finished': True, 'finish': 'stop',
                 'running_tool': False, 'content': [{'type': 'text', 'text': 'done'}]}])
    calls = {'i': 0}
    fake = MagicMock()
    def lm(oc, directory=''):
        i = min(calls['i'], len(seq) - 1)
        calls['i'] += 1
        return seq[i]
    fake.list_messages.side_effect = lm
    monkeypatch.setattr(eng, 'opencode_client', fake)
    preview, msg = w._await_finished('oc', 'sid-test')
    assert msg['finished'] is True          # completed, NOT stalled


def test_list_messages_maps_reasoning_parts(monkeypatch):
    """The facade must surface `reasoning` parts (not just text/tool) so the
    poll loop's progress signature can see them."""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    client = MagicMock()
    client.get_messages.return_value = [{
        'info': {'id': 'm1', 'role': 'assistant', 'time': {}},
        'parts': [{'type': 'reasoning', 'text': 'pondering...'}],
    }]
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)
    out = eng._OpenCodeFacade().list_messages('oc')
    assert out[0]['content'] == [{'type': 'reasoning', 'text': 'pondering...'}]


def test_await_finished_no_stall_while_tool_running(monkeypatch):
    """A turn that's mid tool-call (subagent) with frozen TEXT must NOT be killed
    by the stall watchdog — only the 30-min SESSION_TIMEOUT bounds it."""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.5
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 5
    running = {'role': 'assistant', 'finished': False, 'finish': 'tool-calls',
               'running_tool': True,
               'content': [{'type': 'tool_use', 'name': 'task', 'status': 'running', 'output_len': 0}]}
    done = {'role': 'assistant', 'finished': True, 'finish': 'stop',
            'running_tool': False, 'content': [{'type': 'text', 'text': 'done'}]}
    seq = [[running]] * 60 + [[done]]   # ~1.2s of frozen-text running > STALL 0.5s
    calls = {'i': 0}
    fake = MagicMock()
    def lm(oc, directory=''):
        i = min(calls['i'], len(seq) - 1)
        calls['i'] += 1
        return seq[i]
    fake.list_messages.side_effect = lm
    monkeypatch.setattr(eng, 'opencode_client', fake)
    preview, msg = w._await_finished('oc', 'sid-test')
    assert msg['finished'] is True          # completed, NOT stalled


def test_await_finished_still_stalls_when_truly_idle(monkeypatch):
    """A genuinely frozen turn (no text, no tool in flight) still trips the stall.

    纯冻结（REST 看不到任何 part）与「思考盲区」在轮询视角不可区分，走的是
    更长的 THINKING_STALL_TIMEOUT_SEC 阈值——这里把它设为仅略大于 STALL，
    验证彻底冻结最终仍会被判死（语义保留，只是阈值分层）。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    from utils.batch_engine import _SessionTimeout
    import pytest as _pytest
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.3
    w.THINKING_STALL_TIMEOUT_SEC = 0.6
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 5
    idle = {'role': 'assistant', 'finished': False, 'finish': None,
            'running_tool': False, 'content': []}
    fake = MagicMock()
    fake.list_messages.return_value = [idle]
    monkeypatch.setattr(eng, 'opencode_client', fake)
    with _pytest.raises(_SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    assert ei.value.reason == 'stalled (no progress)'
    assert '没有任何新进展' in str(ei.value)


def test_await_finished_pardons_pure_thinking_freeze(monkeypatch):
    """思考盲区赦免（2026-11-04 生产误报）：OpenCode 对 reasoning 不做流式
    落盘（实测 11429 字符思考 67.9s 期间 REST 零增量），单次思考超过
    STALL_TIMEOUT_SEC 的活回合会被误判 stalled 并 abort。纯思考形态（无任何
    落盘 part、无 finish）的冻结必须走 THINKING_STALL_TIMEOUT_SEC 而不是
    STALL_TIMEOUT_SEC——思考 1.6s（> STALL 0.5s、< THINKING 3s）后落盘完成，
    应判完成而不是误杀。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.5
    w.THINKING_STALL_TIMEOUT_SEC = 3
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    thinking = {'role': 'assistant', 'finished': False, 'finish': None,
                'running_tool': False, 'content': []}   # 思考中：REST 全空
    landed = {'role': 'assistant', 'finished': True, 'finish': 'stop',
              'running_tool': False,
              'content': [{'type': 'reasoning', 'text': 'x' * 200},
                          {'type': 'text', 'text': 'done'}]}
    seq = [[thinking]] * 80 + [[landed]]   # ~1.6s 盲区冻结 > STALL 0.5s
    calls = {'i': 0}
    fake = MagicMock()
    def lm(oc, directory=''):
        i = min(calls['i'], len(seq) - 1)
        calls['i'] += 1
        return seq[i]
    fake.list_messages.side_effect = lm
    monkeypatch.setattr(eng, 'opencode_client', fake)
    preview, msg = w._await_finished('oc', 'sid-test')
    assert msg['finished'] is True          # completed, NOT stalled


def test_await_finished_stalls_blindspot_at_thinking_threshold(monkeypatch):
    """思考盲区也有上限：纯冻结超过 THINKING_STALL_TIMEOUT_SEC 仍判死（provider
    真死与思考盲区不可区分，只能拉长不能免除），且诊断快照带 emptyParts=True
    供事后归因「思考盲区误杀 vs 真死」。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    from utils.batch_engine import _SessionTimeout
    import pytest as _pytest
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.3
    w.THINKING_STALL_TIMEOUT_SEC = 0.8
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    idle = {'role': 'assistant', 'finished': False, 'finish': None,
            'running_tool': False, 'content': []}
    fake = MagicMock()
    fake.list_messages.return_value = [idle]
    monkeypatch.setattr(eng, 'opencode_client', fake)
    with _pytest.raises(_SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    assert ei.value.reason == 'stalled (no progress)'
    assert ei.value.seconds >= 0.8 or int(ei.value.seconds) == 0
    assert ei.value.diagnosis.get('emptyParts') is True


def test_await_finished_text_freeze_uses_plain_stall(monkeypatch):
    """分流保护：已有非空 text part 且 step 不在进行中的冻结（真实卡死形态）
    仍按 STALL_TIMEOUT_SEC 判死，不被思考盲区阈值拖长。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    from utils.batch_engine import _SessionTimeout
    import pytest as _pytest
    import time as _time
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.4
    w.THINKING_STALL_TIMEOUT_SEC = 30
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    frozen = {'role': 'assistant', 'finished': False, 'finish': None,
              'running_tool': False,
              'content': [{'type': 'text', 'text': 'partial output'}]}
    fake = MagicMock()
    fake.list_messages.return_value = [frozen]
    monkeypatch.setattr(eng, 'opencode_client', fake)
    t0 = _time.monotonic()
    with _pytest.raises(_SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    elapsed = _time.monotonic() - t0
    assert ei.value.reason == 'stalled (no progress)'
    assert elapsed < 5      # 远小于 THINKING 30s——用的是 STALL 阈值
    assert ei.value.diagnosis.get('emptyParts') is False


def test_await_finished_step_active_pardons_midstep_thinking(monkeypatch):
    """step 进行中（step-start 已落盘、step-finish 未落）：消息里已有旧 step 的
    text part，但当前 step 的思考在盲区里——step_active 信号（新版 OC 落盘
    step-start/step-finish 标记）必须让这种冻结也走 THINKING 阈值。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.5
    w.THINKING_STALL_TIMEOUT_SEC = 3
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    midstep = {'role': 'assistant', 'finished': False, 'finish': None,
               'running_tool': False, 'step_active': True,
               'content': [{'type': 'text', 'text': 'step1 said something'},
                           {'type': 'tool_use', 'name': 'read', 'status': 'completed',
                            'output_len': 10}]}
    done = {'role': 'assistant', 'finished': True, 'finish': 'stop',
            'running_tool': False, 'step_active': False,
            'content': [{'type': 'text', 'text': 'done'}]}
    seq = [[midstep]] * 80 + [[done]]   # ~1.6s 冻结 > STALL 0.5s
    calls = {'i': 0}
    fake = MagicMock()
    def lm(oc, directory=''):
        i = min(calls['i'], len(seq) - 1)
        calls['i'] += 1
        return seq[i]
    fake.list_messages.side_effect = lm
    monkeypatch.setattr(eng, 'opencode_client', fake)
    preview, msg = w._await_finished('oc', 'sid-test')
    assert msg['finished'] is True


def test_list_messages_counts_open_steps(monkeypatch):
    """facade 必须透出 step_active：OpenCode 在 step 开始瞬间落盘 step-start
    part（实测与 reasoning 同毫秒创建、而 reasoning 文本在思考结束时才可见），
    「未配对的 step-start」是 step 进行中的唯一 REST 可见信号。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    client = MagicMock()

    def raw(parts):
        return [{'info': {'id': 'm1', 'role': 'assistant', 'time': {}},
                 'parts': parts}]

    # step 开始：step-start 落盘、step-finish 没有 → step_active=True
    client.get_messages.return_value = raw([
        {'type': 'step-start'},
        {'type': 'reasoning', 'text': ''},       # 思考中文本尚未可见
    ])
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)
    out = eng._OpenCodeFacade().list_messages('oc')
    assert out[0]['step_active'] is True

    # step 结束：step-finish 落盘 → step_active=False
    client.get_messages.return_value = raw([
        {'type': 'step-start'},
        {'type': 'reasoning', 'text': 'thought through'},
        {'type': 'text', 'text': 'answer'},
        {'type': 'step-finish'},
    ])
    out = eng._OpenCodeFacade().list_messages('oc')
    assert out[0]['step_active'] is False

    # 旧版 OpenCode：没有 step 标记 → step_active=False（回退 content 判定）
    client.get_messages.return_value = raw([
        {'type': 'reasoning', 'text': 'old behavior'},
    ])
    out = eng._OpenCodeFacade().list_messages('oc')
    assert out[0]['step_active'] is False


def test_progress_signature_counts_step_markers():
    """step-start 落盘 / step-finish 落盘都必须算进展（重置冻结计时）——
    思考多回合（思考→工具→再思考）时每个 step 边界都刷新看门狗时钟。"""
    from utils.batch_engine import BatchWorker
    sig = BatchWorker._progress_signature
    idle = [{'role': 'assistant', 'content': [], 'step_active': False}]
    started = [{'role': 'assistant', 'content': [], 'step_active': True}]
    finished_step = [{'role': 'assistant',
                      'content': [{'type': 'text', 'text': 'hi'}],
                      'step_active': False}]
    assert sig(idle) != sig(started)           # step-start 落盘 = 进展
    assert sig(started) != sig(finished_step)  # step-finish 落盘 = 进展


# ---------------------------------------------------------------------------
# 轮询通道故障（遗留形状②③）：REST 读不到 ≠ 会话无进展
# ---------------------------------------------------------------------------

def test_list_messages_flags_rest_failure(monkeypatch):
    """facade 必须区分「读不到」（REST 异常 / 空列表）与「读到了但没内容」：
    前者带 poll_error 标志（供轮询循环走通道故障分支），后者是等待首条
    assistant 的正常形态。此前两者都降级成同一种合成消息 → 签名恒等冻结
    → 网络故障被伪装成「会话无进展」误判 stalled。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    client = MagicMock()
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)

    import requests as _requests
    client.get_messages.side_effect = _requests.ConnectionError('proxy down')
    out = eng._OpenCodeFacade().list_messages('oc')
    assert out[0].get('poll_error') == 'rest'

    client.get_messages.side_effect = None
    client.get_messages.return_value = []      # 目录错位 / 会话不存在
    out = eng._OpenCodeFacade().list_messages('oc')
    assert out[0].get('poll_error') == 'empty'

    # 有 user 无 assistant（回合刚派发、模型还没回）：正常等待，不是通道故障
    client.get_messages.return_value = [
        {'info': {'id': 'u1', 'role': 'user', 'time': {}},
         'parts': [{'type': 'text', 'text': 'go'}]}]
    out = eng._OpenCodeFacade().list_messages('oc')
    assert not out[0].get('poll_error')


def test_await_finished_rest_outage_reports_unreachable_not_stalled(monkeypatch):
    """REST 持续断连（代理抖动/OC 重启）：此前被降级成固定合成消息 → 签名
    冻结 180s → 误报「会话无进展」并 abort。新语义：报「无法读取 AI 会话
    状态」（poll unreachable），不是 stalled；且该失败可自动重试。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    from utils.batch_engine import _SessionTimeout
    import pytest as _pytest
    import requests as _requests

    client = MagicMock()
    client.get_messages.side_effect = _requests.ConnectionError('proxy down')
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)

    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.3
    w.THINKING_STALL_TIMEOUT_SEC = 0.3
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    with _pytest.raises(_SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    assert ei.value.reason == 'poll unreachable'
    assert '无法读取' in str(ei.value)
    assert '没有任何新进展' not in str(ei.value)   # 不是 stalled 误报
    # 通道故障是平台侧问题，值得重试（对齐网络异常白名单）
    assert w._is_retryable(ei.value) is True


def test_await_finished_empty_message_list_reports_unreachable(monkeypatch):
    """目录错位/会话不存在：send 之后消息列表恒空（连 user 消息都没有）——
    同样是「读不到有效数据」，报 poll unreachable 而非等 600s 盲区超时。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    from utils.batch_engine import _SessionTimeout
    import pytest as _pytest

    client = MagicMock()
    client.get_messages.return_value = []
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)

    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.3
    w.THINKING_STALL_TIMEOUT_SEC = 0.3
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    with _pytest.raises(_SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    assert ei.value.reason == 'poll unreachable'


def test_await_finished_transient_rest_blip_does_not_kill(monkeypatch):
    """REST 瞬时抖动（一两次失败后恢复）：轮询循环重试，回合照常收口——
    通道故障只在持续超过阈值时才报错，瞬时错误不误杀。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    import requests as _requests

    ok = [{'info': {'id': 'm1', 'role': 'assistant', 'finish': 'stop',
                    'time': {'completed': {'seconds': 1}}},
           'parts': [{'type': 'text', 'text': 'done'}]}]
    client = MagicMock()
    # 头两次失败、之后恒恢复成功（函数式 side_effect 防列表耗尽）
    attempts = {'n': 0}

    def flaky(*a, **k):
        attempts['n'] += 1
        if attempts['n'] <= 2:
            raise _requests.ConnectionError('blip')
        return ok
    client.get_messages.side_effect = flaky
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)

    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.3
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 10
    w.FINISH_CONFIRM_POLLS = 2
    preview, msg = w._await_finished('oc', 'sid-test')
    assert msg['finished'] is True


# ---------------------------------------------------------------------------
# 遗留形状④：stall 判死前的子代理作保（全消息范围）
# ---------------------------------------------------------------------------

def test_await_finished_stall_pardons_alive_subagent_in_older_message(monkeypatch):
    """新消息插队后，旧消息里仍在跑的 task 委派会漏出 _running_task_children
    （它只看最后一条）——父签名冻结走 STALL 分支，但子代理自己的消息还在
    推进：判死前必须查子代理作保（对齐 tool-stuck 分支语义），顺延不杀。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock

    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.4
    w.THINKING_STALL_TIMEOUT_SEC = 0.4
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 3

    delegating = {'role': 'assistant', 'finished': False, 'finish': 'tool-calls',
                  'running_tool': True, 'id': 'm-old', 'step_active': False,
                  'content': [{'type': 'tool_use', 'name': 'task',
                               'status': 'running', 'output_len': 0,
                               'child_sid': 'child-x'}]}
    # 插队的新消息：有旧文本 part（非盲区形态）、自身冻结 → 会走 STALL 分支
    interleaved = {'role': 'assistant', 'finished': False, 'finish': None,
                   'running_tool': False, 'id': 'm-new', 'step_active': False,
                   'content': [{'type': 'text', 'text': 'interim note'}]}
    parent_frozen = [delegating, interleaved]

    child_grow = [{'i': 0}]
    calls = {'n': 0}
    fake = MagicMock()

    def lm(oc, directory=''):
        return parent_frozen

    def gm(oc, directory=''):
        # 子代理消息持续增长 → 活着
        if oc == 'child-x':
            calls['n'] += 1
            return [{'info': {'id': f'c{calls["n"]}', 'role': 'assistant',
                              'time': {}},
                     'parts': [{'type': 'text', 'text': 'x' * calls['n']}]}]
        return []
    fake.list_messages.side_effect = lm
    fake.get_messages.side_effect = gm
    monkeypatch.setattr(eng, 'opencode_client', fake)

    import time as _time
    t0 = _time.monotonic()
    raised = None
    try:
        w._await_finished('oc', 'sid-test')
    except eng._SessionTimeout as e:
        raised = e
    elapsed = _time.monotonic() - t0
    # 子代理活着（签名持续变化）→ STALL 0.4s 不该杀；跑满 SESSION 上限 10s
    # 前截断会太慢，这里只验证「远超 STALL 阈值仍存活/或以其他方式结束」
    assert raised is None or raised.reason != 'stalled (no progress)'


def test_await_finished_stall_kills_when_subagent_also_frozen(monkeypatch):
    """作保反例：子代理自己的签名也冻结（真死）→ 不顺延，照常判死。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    import pytest as _pytest

    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 0.3
    w.THINKING_STALL_TIMEOUT_SEC = 0.3
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 5

    delegating = {'role': 'assistant', 'finished': False, 'finish': 'tool-calls',
                  'running_tool': True, 'id': 'm-old', 'step_active': False,
                  'content': [{'type': 'tool_use', 'name': 'task',
                               'status': 'running', 'output_len': 0,
                               'child_sid': 'child-x'}]}
    interleaved = {'role': 'assistant', 'finished': False, 'finish': None,
                   'running_tool': False, 'id': 'm-new', 'step_active': False,
                   'content': [{'type': 'text', 'text': 'interim note'}]}
    fake = MagicMock()
    fake.list_messages.side_effect = lambda oc, directory='': [delegating,
                                                               interleaved]
    # 子代理消息恒定不变 → 冻结真死
    child_frozen = [{'info': {'id': 'c1', 'role': 'assistant', 'time': {}},
                     'parts': [{'type': 'text', 'text': 'stuck'}]}]
    fake.get_messages.side_effect = (
        lambda oc, directory='': child_frozen if oc == 'child-x' else [])
    monkeypatch.setattr(eng, 'opencode_client', fake)

    with _pytest.raises(eng._SessionTimeout) as ei:
        w._await_finished('oc', 'sid-test')
    assert ei.value.reason == 'stalled (no progress)'


def test_dispatch_tick_survives_claim_error():
    """A transient error while claiming must NOT propagate out of the dispatcher.

    Regression guard for "批任务一直待运行": before this, an exception in
    _claim_pending_sessions propagated out of _dispatcher_loop and killed the
    worker thread permanently, so every future batch hung in 'pending' with no
    error and no recovery until Flask restarted."""
    from utils.batch_engine import BatchWorker
    w = BatchWorker()
    calls = {'n': 0}

    def boom(limit):
        calls['n'] += 1
        raise RuntimeError('db hiccup')

    w._claim_pending_sessions = boom
    # Must NOT raise; reports failure so the loop backs off and keeps going.
    assert w._dispatch_tick() is False
    assert calls['n'] == 1


def test_dispatch_tick_submits_claimed_sessions():
    """A healthy tick claims pending sessions and submits each to the executor,
    reserving its slot in _running_session_ids."""
    from utils.batch_engine import BatchWorker
    w = BatchWorker()
    w._claim_pending_sessions = lambda limit: [{'id': 'sid-1'}]
    submitted = []

    class FakeExec:
        def submit(self, fn, arg):
            submitted.append(arg)

    w._executor = FakeExec()
    assert w._dispatch_tick() is True
    assert submitted == [{'id': 'sid-1'}]
    assert 'sid-1' in w._running_session_ids


def test_dispatch_tick_noop_when_no_free_slots():
    """When all concurrency slots are busy, the tick claims nothing."""
    from utils.batch_engine import BatchWorker
    w = BatchWorker()
    w._running_session_ids = {'a', 'b', 'c'}  # == MAX_CONCURRENT
    claimed = {'called': False}
    w._claim_pending_sessions = lambda limit: claimed.__setitem__('called', True) or []
    assert w._dispatch_tick() is True
    assert claimed['called'] is False


def test_run_one_passes_agent_to_opencode(user_id, db_conn, monkeypatch, tmp_path):
    """When batch has agent set, send_message receives that agent."""
    import utils.batch_engine as eng
    from utils.batch_repo import create_batch
    from unittest.mock import MagicMock

    staging = tmp_path / 'batch-staging' / 'x'
    staging.mkdir(parents=True)
    (staging / 'r.txt').write_text('hello')

    batch_data = create_batch(
        user_id,
        name='agent-engine-test',
        prompt='do stuff',
        template_id=None,
        files=[{'name': 'r.txt', 'path': 'batch-staging/x/r.txt'}],
        agent='my-agent',
    )
    session_row = batch_data['sessions'][0]

    sent_agents = []
    fake_oc = MagicMock()
    fake_oc.create_session.return_value = 'oc-sess-1'
    fake_oc.list_agents.return_value = [{'name': 'my-agent', 'mode': 'primary'}]
    fake_oc.list_messages.return_value = [
        {'role': 'assistant', 'finished': True,
         'content': [{'type': 'text', 'text': 'ok'}]}
    ]
    fake_oc.get_messages.return_value = []
    def capture_send(oc_sid, prompt, directory='', agent='', model=''):
        sent_agents.append(agent)
    fake_oc.send_message.side_effect = capture_send

    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    monkeypatch.setattr(eng, 'opencode_client', fake_oc)

    worker = eng.BatchWorker()
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_sessions SET status='pending' WHERE id=%s", (session_row['id'],))
    db_conn.commit()

    claimed = worker._claim_pending_sessions(limit=1)
    assert claimed
    worker._run_one(claimed[0])

    assert sent_agents == ['my-agent']


# --- OpenCode 报错必须被透出，而不是被静默成 180 秒后的「无进展」 -------------
# 背景：OpenCode 的 AssistantMessage 有一个 `error` 字段（其 OpenAPI 里定义为
# ProviderAuthError / ContextOverflowError / APIError 等七选一）。出错的那条消息
# 通常没有文本片段、没有运行中的工具，而 `finish` 与 `time.completed` 在规格里都
# 不是必填、出错时一般也不带。若不读 error，这条消息在我们的映射里就是「什么都没
# 发生」——进度签名恒定 → 180 秒后抛 stalled (no progress)，把一个精确且可立即
# 行动的原因，换成了一个通用且误导的超时。

def _raw_errored_msg(name='ProviderAuthError', provider='anthropic',
                     message='API key not found'):
    """OpenCode /session/<id>/message 返回的原始形状（出错的一轮）。"""
    return {'info': {'id': 'm1', 'role': 'assistant', 'time': {'created': 1},
                     'error': {'name': name,
                               'data': {'providerID': provider, 'message': message}}},
            'parts': []}


def test_facade_surfaces_opencode_error(monkeypatch):
    """list_messages 必须把 info.error 带出来，否则上层无从判断。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    client = MagicMock()
    client.get_messages.return_value = [_raw_errored_msg()]
    # OC2 双栈：facade._client 现按 (oc_session_id, kind) 路由——桩容参
    monkeypatch.setattr(eng._OpenCodeFacade, '_client',
                        lambda self, *a, **k: client)

    out = eng._OpenCodeFacade().list_messages('oc')

    assert len(out) == 1
    assert out[0]['error'] is not None
    assert out[0]['error']['name'] == 'ProviderAuthError'


def test_await_finished_fails_fast_on_opencode_error(monkeypatch):
    """出错的一轮必须**立刻**失败，且错误信息里带上 OpenCode 给的原因。

    鉴别力所在：如果错误检查被去掉，这里会退化成等满 STALL_TIMEOUT 再抛
    _SessionTimeout('stalled')，断言的类型、内容、耗时三项会同时红。
    """
    import time as _time
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    import pytest as _pytest
    w = eng.BatchWorker()
    w.STALL_TIMEOUT_SEC = 5          # 远大于本用例应有的耗时
    w.POLL_INTERVAL_SEC = 0.02
    w.SESSION_TIMEOUT_SEC = 30
    errored = {'role': 'assistant', 'finished': False, 'finish': None,
               'running_tool': False, 'content': [],
               'error': {'name': 'ProviderAuthError',
                         'data': {'providerID': 'anthropic',
                                  'message': 'API key not found'}}}
    fake = MagicMock()
    fake.list_messages.return_value = [errored]
    monkeypatch.setattr(eng, 'opencode_client', fake)

    t0 = _time.time()
    with _pytest.raises(eng._TurnFailed) as ei:
        w._await_finished('oc', 'sid-test')
    elapsed = _time.time() - t0

    msg = str(ei.value)
    assert 'ProviderAuthError' in msg          # 错误种类
    assert 'anthropic' in msg                  # 是哪个 provider
    assert 'API key not found' in msg          # OpenCode 的原始说明
    assert elapsed < 2                         # 立刻失败，不是等满 stall


def test_await_finished_ignores_error_none(monkeypatch):
    """error 为 None 的正常消息不受影响 —— 不能把没出错的轮次误判成失败。"""
    import utils.batch_engine as eng
    from unittest.mock import MagicMock
    w = eng.BatchWorker()
    w.POLL_INTERVAL_SEC = 0.02
    done = {'role': 'assistant', 'finished': True, 'finish': 'stop',
            'running_tool': False, 'error': None,
            'content': [{'type': 'text', 'text': '正常输出'}]}
    fake = MagicMock()
    fake.list_messages.return_value = [done]
    monkeypatch.setattr(eng, 'opencode_client', fake)

    preview, msg = w._await_finished('oc', 'sid-test')

    assert msg['finished'] is True


# ---------------------------------------------------------------------------
# Subtask discovery / status / two-phase persistence (Task 5)
# ---------------------------------------------------------------------------

def test_discover_subtasks_from_messages_finds_new_child():
    """扫描一批消息，发现其中的 subtask part，返回新发现的 sessionID 集合。
    子代理的真实 sessionID 在配套的 tool:'task' part 的 state.metadata.sessionId
    里，不在 subtask part 的 sessionID（那是父会话）。"""
    import utils.batch_engine as eng
    msgs = [
        {'info': {'role': 'assistant', 'id': 'm1'},
         'parts': [{'type': 'text', 'text': 'hi'},
                  {'type': 'tool', 'tool': 'task',
                   'state': {'status': 'completed',
                             'metadata': {'sessionId': 'ses_child1'}}},
                  {'type': 'subtask', 'sessionID': 'ses_parent',
                   'id': 'prt_subtask1',
                   'agent': 'build', 'description': 'x'}]},
    ]
    found = eng.discover_subtasks(msgs, known={}, parent_depth=0, parent_sid=None)
    assert found['ses_child1']['depth'] == 1
    assert found['ses_child1']['parent_id'] is None
    assert found['ses_child1']['agent'] == 'build'
    assert found['ses_child1']['description'] == 'x'
    assert found['ses_child1']['_part_id'] == 'prt_subtask1'


def test_discover_subtasks_unpaired_task_tool_discovers_child():
    """自然语言委托只有 tool:'task' part、没有配套 subtask part——也要能发现
    子会话，agent/description 从工具输入取，_part_id 用 tool part 的 id。"""
    import utils.batch_engine as eng
    msgs = [
        {'info': {'role': 'assistant', 'id': 'm1', 'sessionID': 'ses_parent'},
         'parts': [{'type': 'text', 'text': 'delegating'},
                  {'type': 'tool', 'tool': 'task', 'id': 'prt_task_nl',
                   'state': {'status': 'completed',
                             'input': {'subagent_type': 'general',
                                       'description': 'count lines'},
                             'metadata': {'sessionId': 'ses_child_nl'}}}]},
    ]
    found = eng.discover_subtasks(msgs, known={}, parent_depth=0, parent_sid=None)
    assert found['ses_child_nl']['depth'] == 1
    assert found['ses_child_nl']['agent'] == 'general'
    assert found['ses_child_nl']['description'] == 'count lines'
    assert found['ses_child_nl']['_part_id'] == 'prt_task_nl'
    assert found['ses_child_nl']['_parent_session_id'] == 'ses_parent'


def test_discover_subtasks_sets_parent_sid_for_nested_scan():
    """递归扫描某个子代理自己的消息时，parent_sid 传该子代理自己的 id，
    发现的孙代的 parent_id 要是它，不是 None。"""
    import utils.batch_engine as eng
    msgs = [{'info': {'role': 'assistant', 'id': 'cm1'},
            'parts': [{'type': 'tool', 'tool': 'task',
                       'state': {'status': 'completed',
                                 'metadata': {'sessionId': 'ses_grandchild'}}},
                      {'type': 'subtask', 'sessionID': 'ses_child1',
                       'id': 'prt_gc',
                       'agent': 'review', 'description': 'y'}]}]
    found = eng.discover_subtasks(msgs, known={}, parent_depth=1, parent_sid='ses_child1')
    assert found['ses_grandchild']['depth'] == 2
    assert found['ses_grandchild']['parent_id'] == 'ses_child1'


def test_discover_subtasks_skips_already_known():
    import utils.batch_engine as eng
    msgs = [{'info': {'role': 'assistant', 'id': 'm1'},
            'parts': [{'type': 'tool', 'tool': 'task',
                       'state': {'status': 'completed',
                                 'metadata': {'sessionId': 'ses_child1'}}},
                      {'type': 'subtask', 'sessionID': 'ses_parent',
                       'id': 'prt_st1',
                       'agent': 'build', 'description': 'x'}]}]
    already = {'ses_child1': {'depth': 1, 'parent_id': None}}
    found = eng.discover_subtasks(msgs, known=already, parent_depth=0, parent_sid=None)
    assert found == {}


def test_discover_subtasks_respects_depth_cap():
    import utils.batch_engine as eng
    msgs = [{'info': {'role': 'assistant', 'id': 'm1'},
            'parts': [{'type': 'tool', 'tool': 'task',
                       'state': {'status': 'completed',
                                 'metadata': {'sessionId': 'ses_too_deep'}}},
                      {'type': 'subtask', 'sessionID': 'ses_parent',
                       'id': 'prt_deep',
                       'agent': 'x', 'description': 'y'}]}]
    found = eng.discover_subtasks(msgs, known={}, parent_depth=eng.MAX_SUBTASK_DEPTH,
                                  parent_sid='whatever')
    assert found == {}


def test_subtask_status_from_messages_detects_error():
    """子代理自己的消息列表里出现 error -> failed；出现 finished 的 assistant
    消息且无 error -> completed；否则 running。跟批任务顶层复用同一套
    finish/error 判定，不是重新发明。"""
    import utils.batch_engine as eng
    errored = [{'info': {'role': 'assistant', 'id': 'm1',
                        'error': {'name': 'ProviderAuthError',
                                 'data': {'providerID': 'a', 'message': 'no key'}}}}]
    status, err = eng.subtask_status_from_messages(errored)
    assert status == 'failed'
    assert 'ProviderAuthError' in err

    running = [{'info': {'role': 'assistant', 'id': 'm1'},
               'parts': [{'type': 'text', 'text': 'wip'}]}]
    status, err = eng.subtask_status_from_messages(running)
    assert status == 'running'
    assert err is None

    finished = [{'info': {'role': 'assistant', 'id': 'm1', 'finish': 'stop',
                         'time': {'created': 1, 'completed': 2}}}]
    status, err = eng.subtask_status_from_messages(finished)
    assert status == 'completed'


def test_persist_conversation_no_short_circuit_while_delegation_running(monkeypatch):
    """委派执行期不得被快照短路：sig 只哈希根会话消息，委派运行时根静止
    （task part 停在 running）→ sig 恒等 → 周期持久化全部短路，子代理消息
    直到委派完成才一次性落库（生产报告：子代理气泡无实时内容）。根快照
    存在非终态 task part 时必须照常全量拉取子代理树；委派结束后（快照不
    变且无未终态 task part）短路优化恢复——稳定期零成本不回退。"""
    import uuid
    import utils.batch_engine as eng
    from db import get_db
    from unittest.mock import MagicMock

    uid = 'u-be-sc-' + uuid.uuid4().hex[:6]
    sid = 's-be-sc-' + uuid.uuid4().hex[:6]
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, uid, uid))
            cur.execute("INSERT INTO ai_chat_sessions (id, user_id, workspace_path, "
                        "session_token, token_expires_at) VALUES "
                        "(%s,%s,'/tmp/x',%s, now() + interval '1 day')",
                        (sid, uid, 'tok-' + uuid.uuid4().hex))
        conn.commit()
    try:
        raw_running = [
            {'info': {'role': 'assistant', 'id': 'm1'},
             'parts': [{'type': 'tool', 'tool': 'task',
                        'state': {'status': 'running',
                                  'metadata': {'sessionId': 'ses_child_sc'}}}]},
        ]
        raw_done = [
            {'info': {'role': 'assistant', 'id': 'm1'},
             'parts': [{'type': 'tool', 'tool': 'task',
                        'state': {'status': 'completed',
                                  'metadata': {'sessionId': 'ses_child_sc'}}}]},
        ]
        holder = {
            'raw': raw_running,
            'child': [{'info': {'role': 'assistant', 'id': 'cm1', 'finish': 'stop',
                                'time': {'created': 1, 'completed': 2}},
                       'parts': [{'type': 'text', 'text': 'child v1'}]}],
        }
        fetch_log = []
        fake = MagicMock()

        def _fake_get(oc_id, directory=''):
            # 根会话拉取是 sig 的数据来源，每次轮询都会发生（廉价）；子会话
            # 拉取是贵的那部分——短路省的就是它。分开计数才能断言「恢复短路」。
            fetch_log.append(oc_id)
            return holder['raw'] if oc_id == 'oc-top' else list(holder['child'])

        fake.get_messages.side_effect = _fake_get
        monkeypatch.setattr(eng, 'opencode_client', fake)

        w = eng.BatchWorker()
        # ① 委派执行期：根快照不变（task running），子代理新增一条消息
        w._persist_conversation(sid, 'prompt', 'oc-top', None, directory='/tmp/x')
        holder['child'].append(
            {'info': {'role': 'assistant', 'id': 'cm2', 'finish': 'tool-calls',
                      'time': {'created': 3, 'completed': 4}},
             'parts': [{'type': 'text', 'text': 'child v2 (mid-run)'}]})
        w._persist_conversation(sid, 'prompt', 'oc-top', None, directory='/tmp/x')
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM ai_chat_subtask_messages "
                            "WHERE subtask_id = %s", ('ses_child_sc',))
                # 委派期第二次持久化必须把新增的子代理消息拉下来（修复前
                # 被 sig 短路 → 恒为 1，直到委派完成才一次性出现）
                assert cur.fetchone()[0] == 2

        # ② 委派结束：快照变化（task completed）→ 全量；随后快照不再变 →
        #    短路恢复——子会话重拉停止（根会话拉取是 sig 来源，照常发生）
        holder['raw'] = raw_done
        w._persist_conversation(sid, 'prompt', 'oc-top', None, directory='/tmp/x')
        child_pulls_after_done = sum(1 for c in fetch_log if c == 'ses_child_sc')
        w._persist_conversation(sid, 'prompt', 'oc-top', None, directory='/tmp/x')
        assert sum(1 for c in fetch_log if c == 'ses_child_sc') \
            == child_pulls_after_done          # 稳定期短路：子会话不再重拉
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (sid,))
                cur.execute("DELETE FROM users WHERE id = %s", (uid,))
            conn.commit()


def test_persist_conversation_persists_discovered_subtask_and_refreshes_parent_stub(monkeypatch):
    """_persist_conversation 拉到的顶层消息里含 subtask part 时，要：
    (1) 递归拉取该子代理自己的消息并落库到 ai_chat_subtasks/ai_chat_subtask_messages；
    (2) 顶层自己持久化的 ai_chat_messages 内容里，也要有一条 subtask_use 占位，
        且它的 status 反映子代理**当前**的真实状态（这条子代理已经 finish 了，
        占位不能还停在 'running'）——这是本任务的核心断言，不是只落子代理
        自己的数据就算完事。"""
    import uuid
    import json
    import utils.batch_engine as eng
    from db import get_db
    from unittest.mock import MagicMock

    uid = 'u-be-sub-' + uuid.uuid4().hex[:6]
    sid = 's-be-sub-' + uuid.uuid4().hex[:6]
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, uid, uid))
            cur.execute("INSERT INTO ai_chat_sessions (id, user_id, workspace_path, "
                        "session_token, token_expires_at) VALUES "
                        "(%s,%s,'/tmp/x',%s, now() + interval '1 day')",
                        (sid, uid, 'tok-' + uuid.uuid4().hex))
        conn.commit()
    try:
        top_msgs = [
            {'info': {'role': 'assistant', 'id': 'm1'},
             'parts': [{'type': 'tool', 'tool': 'task',
                        'state': {'status': 'completed',
                                  'metadata': {'sessionId': 'ses_child_be'}}},
                       {'type': 'subtask', 'sessionID': 'ses_parent',
                        'id': 'prt_sub_be',
                        'agent': 'build', 'description': 'do y'}]},
        ]
        # 子代理自己已经跑完了（finish='stop' + time.completed）
        child_msgs = [
            {'info': {'role': 'assistant', 'id': 'cm1', 'finish': 'stop',
                      'time': {'created': 1, 'completed': 2}},
             'parts': [{'type': 'text', 'text': 'child hi'}]},
        ]
        fake = MagicMock()
        fake.get_messages.side_effect = lambda oc_id, directory='': (
            top_msgs if oc_id == 'oc-top' else child_msgs)
        monkeypatch.setattr(eng, 'opencode_client', fake)

        w = eng.BatchWorker()
        w._persist_conversation(sid, 'prompt', 'oc-top', None, directory='/tmp/x')

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM ai_chat_subtasks WHERE id = %s",
                           ('ses_child_be',))
                assert cur.fetchone() == ('completed',)
                cur.execute("SELECT content FROM ai_chat_subtask_messages "
                           "WHERE subtask_id = %s", ('ses_child_be',))
                content = cur.fetchone()[0]
                assert content == [{'type': 'text', 'text': 'child hi'}]
                # 顶层自己的消息里必须有一条状态已刷新的占位
                cur.execute("SELECT content FROM ai_chat_messages WHERE session_id = %s "
                           "AND role = 'assistant'", (sid,))
                top_content = cur.fetchone()[0]
                stubs = [p for p in top_content if p['type'] == 'subtask_use']
                assert stubs == [{'type': 'subtask_use', 'subtaskId': 'ses_child_be',
                                  'agent': 'build', 'description': 'do y',
                                  'status': 'completed', 'segmentCount': 0}]
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (sid,))
                cur.execute("DELETE FROM users WHERE id = %s", (uid,))
            conn.commit()


def test_content_from_parts_merges_adjacent_reasoning_parts():
    """OpenCode 有时把一段连续推理拆成很多个短小的 reasoning part（各自独立
    id，每个只有一两个 token），不是复用同一个 id 增量续写——相邻的应该合并
    成一条，否则前端会渲成一长串「思考完成」气泡（同一处理见
    chat_persist.py::_flatten_scope，两条持久化路径共用 map_part 但各自
    flatten，这条覆盖批任务路径）。"""
    import utils.batch_engine as eng
    parts = [
        {'type': 'reasoning', 'id': 'r1', 'text': '我'},
        {'type': 'reasoning', 'id': 'r2', 'text': '在'},
        {'type': 'reasoning', 'id': 'r3', 'text': '想'},
        {'type': 'text', 'id': 't1', 'text': 'answer'},
    ]
    out = eng.BatchWorker._content_from_parts(parts)
    assert out == [
        {'type': 'reasoning', 'text': '我在想'},
        {'type': 'text', 'text': 'answer'},
    ]


def test_content_from_parts_reasoning_separated_by_tool_stays_separate():
    """中间隔了别的 part 类型才算另一段独立的思考，不跨类型合并。"""
    import utils.batch_engine as eng
    parts = [
        {'type': 'reasoning', 'id': 'r1', 'text': '第一段'},
        {'type': 'tool', 'id': 'pt1', 'tool': 'bash',
         'state': {'status': 'completed', 'title': 'run', 'input': {}}},
        {'type': 'reasoning', 'id': 'r2', 'text': '第二段'},
    ]
    out = eng.BatchWorker._content_from_parts(parts)
    types = [p['type'] for p in out]
    assert types == ['reasoning', 'tool_use', 'reasoning']
    assert out[0]['text'] == '第一段'
    assert out[2]['text'] == '第二段'


def test_persist_conversation_child_trace_includes_user_reasoning_and_tools(monkeypatch):
    """批任务路径落子代理消息时，要保留完整执行轨迹：user（委托输入）、
    reasoning（思考过程）、tool_use（工具调用）、text（输出），不能只剩 text。"""
    import uuid
    import utils.batch_engine as eng
    from db import get_db
    from unittest.mock import MagicMock

    uid = 'u-be-trace-' + uuid.uuid4().hex[:6]
    sid = 's-be-trace-' + uuid.uuid4().hex[:6]
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, uid, uid))
            cur.execute("INSERT INTO ai_chat_sessions (id, user_id, workspace_path, "
                        "session_token, token_expires_at) VALUES "
                        "(%s,%s,'/tmp/x',%s, now() + interval '1 day')",
                        (sid, uid, 'tok-' + uuid.uuid4().hex))
        conn.commit()
    try:
        top_msgs = [
            {'info': {'role': 'assistant', 'id': 'm1'},
             'parts': [{'type': 'tool', 'tool': 'task', 'id': 'prt_task_t',
                        'state': {'status': 'completed',
                                  'input': {'subagent_type': 'general',
                                            'description': 'trace'},
                                  'metadata': {'sessionId': 'ses_child_t'}}}]},
        ]
        child_msgs = [
            {'info': {'role': 'user', 'id': 'cu1'},
             'parts': [{'type': 'text', 'text': 'delegation input'}]},
            {'info': {'role': 'assistant', 'id': 'cm1', 'finish': 'stop',
                      'time': {'created': 1, 'completed': 2}},
             'parts': [{'type': 'reasoning', 'text': 'thinking about it'},
                      {'type': 'tool', 'tool': 'bash',
                       'state': {'status': 'completed', 'title': 'run',
                                 'input': {'command': 'ls'}}},
                      {'type': 'text', 'text': 'final answer'}]},
        ]
        fake = MagicMock()
        fake.get_messages.side_effect = lambda oc_id, directory='': (
            top_msgs if oc_id == 'oc-top' else child_msgs)
        monkeypatch.setattr(eng, 'opencode_client', fake)

        w = eng.BatchWorker()
        w._persist_conversation(sid, 'prompt', 'oc-top', None, directory='/tmp/x')

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT role, content FROM ai_chat_subtask_messages "
                           "WHERE subtask_id = %s ORDER BY seq", ('ses_child_t',))
                rows = cur.fetchall()
                assert rows[0][0] == 'user'
                assert rows[0][1] == [{'type': 'text', 'text': 'delegation input'}]
                assert rows[1][0] == 'assistant'
                types = [p['type'] for p in rows[1][1]]
                assert types == ['reasoning', 'tool_use', 'text']
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (sid,))
                cur.execute("DELETE FROM users WHERE id = %s", (uid,))
            conn.commit()


def test_persist_conversation_strips_nul_before_jsonb(monkeypatch):
    """OpenCode 回包里的 NUL（工具输出/二进制片段常见）不能原样写 jsonb：
    PostgreSQL 对 \\u0000 报 unsupported Unicode escape sequence，整条事务
    回滚。根会话消息、user prompt、子代理消息都要清洗后正常落库。"""
    import uuid
    import utils.batch_engine as eng
    from db import get_db
    from unittest.mock import MagicMock

    uid = 'u-be-nul-' + uuid.uuid4().hex[:6]
    sid = 's-be-nul-' + uuid.uuid4().hex[:6]
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, uid, uid))
            cur.execute("INSERT INTO ai_chat_sessions (id, user_id, workspace_path, "
                        "session_token, token_expires_at) VALUES "
                        "(%s,%s,'/tmp/x',%s, now() + interval '1 day')",
                        (sid, uid, 'tok-' + uuid.uuid4().hex))
        conn.commit()
    try:
        top_msgs = [
            {'info': {'role': 'assistant', 'id': 'm1'},
             'parts': [{'type': 'tool', 'tool': 'task',
                        'state': {'status': 'completed',
                                  'metadata': {'sessionId': 'ses_child_nul'}}},
                       {'type': 'subtask', 'sessionID': 'ses_parent',
                        'id': 'prt_sub_nul',
                        'agent': 'build', 'description': 'do y'},
                       {'type': 'text', 'text': 'root\x00answer'}]},
        ]
        child_msgs = [
            {'info': {'role': 'user', 'id': 'cu1'},
             'parts': [{'type': 'text', 'text': 'child\x00input'}]},
            {'info': {'role': 'assistant', 'id': 'cm1', 'finish': 'stop',
                      'time': {'created': 1, 'completed': 2}},
             'parts': [{'type': 'text', 'text': 'child\x00answer'}]},
        ]
        fake = MagicMock()
        fake.get_messages.side_effect = lambda oc_id, directory='': (
            top_msgs if oc_id == 'oc-top' else child_msgs)
        monkeypatch.setattr(eng, 'opencode_client', fake)

        w = eng.BatchWorker()
        w._persist_conversation(sid, 'prompt\x00nul', 'oc-top', None,
                                directory='/tmp/x')

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT content FROM ai_chat_messages "
                           "WHERE session_id = %s AND role = 'user'", (sid,))
                user_row = cur.fetchone()
                assert user_row is not None
                assert user_row[0] == [{'type': 'text', 'text': 'promptnul'}]
                cur.execute("SELECT content FROM ai_chat_messages "
                            "WHERE session_id = %s AND role = 'assistant'", (sid,))
                top_row = cur.fetchone()
                assert top_row is not None
                assert any(p.get('text') == 'rootanswer'
                           for p in top_row[0] if p.get('type') == 'text')
                cur.execute("SELECT role, content FROM ai_chat_subtask_messages "
                            "WHERE subtask_id = %s ORDER BY seq", ('ses_child_nul',))
                rows = cur.fetchall()
                assert rows[0] == ('user', [{'type': 'text', 'text': 'childinput'}])
                assert rows[1] == ('assistant', [{'type': 'text', 'text': 'childanswer'}])
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (sid,))
                cur.execute("DELETE FROM users WHERE id = %s", (uid,))
            conn.commit()


# ---------------------------------------------------------------------------
# F9: 批任务子会话完成通知（默认开启的站内铃铛通知）
# ---------------------------------------------------------------------------

def _child_row(**over):
    base = {'id': 'sess_child_1', 'user_id': 'u1', 'batch_id': 'batch_1',
            'title': '分析报告 X'}
    base.update(over)
    return base


def test_notify_child_done_success(monkeypatch):
    """成功完成：写一条 aiBatchChildDone 通知，指向该会话，含耗时。"""
    import utils.batch_engine as eng
    calls = []
    monkeypatch.setattr(eng, 'create_notification',
                        lambda *a, **k: calls.append((a, k)))
    eng.BatchWorker()._notify_child_done(_child_row(), True, elapsed=125)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == 'u1'                  # user_id
    assert args[1] == 'aiBatchChildDone'    # type
    assert '分析报告 X' in args[2]           # 标题含会话名
    assert kwargs.get('source_collection') == 'ai-chat'
    assert kwargs.get('source_record_id') == 'sess_child_1'
    assert '分' in args[3]                   # 125s -> "2 分 5 秒"


def test_notify_child_done_failure_includes_reason(monkeypatch):
    """失败：写 aiBatchChildFailed，正文带错误原因。"""
    import utils.batch_engine as eng
    calls = []
    monkeypatch.setattr(eng, 'create_notification',
                        lambda *a, **k: calls.append((a, k)))
    eng.BatchWorker()._notify_child_done(
        _child_row(), False, elapsed=30, error='模型超时')

    assert len(calls) == 1
    args, _ = calls[0]
    assert args[1] == 'aiBatchChildFailed'
    assert '失败' in args[2]
    assert '模型超时' in args[3]


def test_notify_child_skipped_for_openapi_standalone(monkeypatch):
    """open-api 独立子会话（batch_id 为空）不发界面通知。"""
    import utils.batch_engine as eng
    calls = []
    monkeypatch.setattr(eng, 'create_notification',
                        lambda *a, **k: calls.append(a))
    eng.BatchWorker()._notify_child_done(
        _child_row(batch_id=None), True, elapsed=10)
    assert calls == []


def test_notify_child_skipped_without_owner(monkeypatch):
    """无主会话不发（也不报错）。"""
    import utils.batch_engine as eng
    calls = []
    monkeypatch.setattr(eng, 'create_notification',
                        lambda *a, **k: calls.append(a))
    eng.BatchWorker()._notify_child_done(_child_row(user_id=None), True)
    assert calls == []


def test_notify_child_skipped_for_scan_task(monkeypatch):
    """定时扫描（轨迹分析）子会话不发逐个铃铛通知——一次调度几十上百个、且按计划
    反复运行，会刷爆通知中心；结果另有数据表状态回写界面。"""
    import utils.batch_engine as eng
    calls = []
    monkeypatch.setattr(eng, 'create_notification',
                        lambda *a, **k: calls.append(a))
    eng.BatchWorker()._notify_child_done(
        _child_row(scan_task_id='scan_1'), True, elapsed=10)
    assert calls == []


def test_notify_child_swallows_notifier_error(monkeypatch):
    """通知发送失败不影响主流程（不抛异常）。"""
    import utils.batch_engine as eng

    def _boom(*a, **k):
        raise RuntimeError('db down')

    monkeypatch.setattr(eng, 'create_notification', _boom)
    eng.BatchWorker()._notify_child_done(_child_row(), True, elapsed=10)

# ---------------------------------------------------------------------------
# continue 模式基线快照：续跑回合不能拿派发前的旧 assistant 消息判完成/失败
# ---------------------------------------------------------------------------

class _BaselineFakeOC:
    """send_message 派发前旧消息就在（上一轮 terminal/error），派发后新回合
    才产生新消息 —— 模拟 continue/resume 的真实时序。"""

    def __init__(self):
        self.dispatched = False
        self.calls = 0

    def _messages(self):
        msgs = [{'info': {'role': 'assistant', 'id': 'old_1', 'sessionID': 'oc',
                          'finish': 'stop',
                          'time': {'created': 1, 'completed': 2},
                          'error': {'name': 'MessageAbortedError'}},
                 'parts': [{'id': 'op1', 'type': 'text', 'text': 'old turn'}]}]
        if self.dispatched and self.calls >= 1:
            # 新回合的首条 assistant 消息（派发 + 至少一次轮询之后出现）
            msgs.append({'info': {'role': 'assistant', 'id': 'new_1',
                                  'sessionID': 'oc', 'finish': 'stop',
                                  'time': {'created': 10, 'completed': 20}},
                         'parts': [{'id': 'np1', 'type': 'text',
                                    'text': 'resumed answer'}]})
        return msgs

    def get_messages(self, oc_session_id, directory=''):
        return self._messages()

    def list_messages(self, oc_session_id, directory=''):
        from utils.batch_engine import opencode_client as _facade
        # 复用真实 façade 的映射逻辑（含 id 字段）——不走 MagicMock 简化
        raw = self._messages()
        out = []
        for m in raw:
            info = m['info']
            content = [{'type': 'text', 'text': p['text']}
                       for p in m['parts'] if p.get('type') == 'text']
            finished = bool((info.get('time') or {}).get('completed')) \
                and info.get('finish') not in (None, '', 'tool-calls', 'tool_use')
            out.append({'role': 'assistant', 'finished': finished,
                        'content': content, 'finish': info.get('finish'),
                        'running_tool': False, 'error': info.get('error'),
                        'id': info.get('id')})
        self.calls += 1
        return out


def test_run_one_continue_skips_stale_terminal_messages(user_id, db_conn,
                                                         monkeypatch, tmp_path):
    """resume/continue 后旧回合的 terminal+error 消息必须被基线跳过：
    旧的写法在第一轮轮询就 _TurnFailed（旧消息带 MessageAbortedError）。"""
    import utils.batch_engine as eng

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    sid = sids[0]
    with db_conn.cursor() as cur:
        # 已开跑过（stopped mid-run）：有 oc 会话 + 工作区，resume 置 continue_prompt
        # P0 CAS：终态写回要求 status='running'（claim 后的真实状态）——
        # 旧写法种 cancelled 会让 _mark_done 被 CAS 拒绝而留在原状态。
        cur.execute(
            "UPDATE ai_chat_sessions SET status='running', "
            "  opencode_session_id='oc', workspace_path=%s, "
            "  continue_prompt='请继续完成原任务' WHERE id = %s",
            (str(tmp_path), sid),
        )
    db_conn.commit()

    fake = _BaselineFakeOC()

    def _send(oc, prompt, directory='', agent='', model=''):
        fake.dispatched = True

    monkeypatch.setattr(eng, 'opencode_client',
                        type('F', (), {
                            'get_messages': staticmethod(fake.get_messages),
                            'list_messages': staticmethod(fake.list_messages),
                            'send_message': staticmethod(_send),
                        })())
    worker = eng.BatchWorker()
    worker.POLL_INTERVAL_SEC = 0
    worker._run_one({'id': sid, 'user_id': user_id, 'batch_id': bid,
                     'batch_input_file': 'x.csv', 'input_files': None,
                     'scan_task_id': None, 'opencode_session_id': 'oc',
                     'workspace_path': str(tmp_path),
                     'continue_prompt': '请继续完成原任务',
                     'agent': '', 'model': '',
                     'fencing_token': 0})  # M6：终态写必须携带 claim 时的 token
    with db_conn.cursor() as cur:
        cur.execute("SELECT status, last_message_preview, error_message "
                    "FROM ai_chat_sessions WHERE id = %s", (sid,))
        status, preview, error = cur.fetchone()
    assert status == 'completed'
    assert preview == 'resumed answer'
    assert error is None


def test_recompute_batch_status_enqueues_outbox_when_enabled(user_id, db_conn):
    """M4：outbox 启用（默认）时终态回调入队 ai_delivery_outbox 且不直发。"""
    import utils.webhook_engine as wh
    from utils.batch_engine import _recompute_batch_status

    bid, sids = _seed_batch(db_conn, user_id, n_sessions=1)
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE ai_chat_batches SET done = 1, callback_url = %s, callback_secret = %s "
            "WHERE id = %s",
            ('https://example.com/hook', 'sec', bid),
        )
    db_conn.commit()

    fired = []
    monkey_wh = lambda **kw: fired.append(kw) or {'success': True}
    import utils.webhook_engine as wh_mod
    orig = wh_mod._fire_single_webhook
    wh_mod._fire_single_webhook = monkey_wh
    try:
        _recompute_batch_status(bid)
    finally:
        wh_mod._fire_single_webhook = orig

    assert not fired, 'outbox 启用时不得直发'
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM ai_delivery_outbox WHERE batch_id = %s", (bid,))
        assert cur.fetchone()[0] == 1
        cur.execute("DELETE FROM ai_delivery_outbox WHERE batch_id = %s", (bid,))


# ---------------------------------------------------------------------------
# 动作门禁 × verifier 判官接线（_check_action_gate 扩展）
# ---------------------------------------------------------------------------

def _seed_gate_child(db_conn, user_id, *, oc_sid, with_reply=False):
    """最小种子：批 + running 子会话（+可选 assistant 回复）。返回 sid。"""
    import uuid as _uuid
    import json as _json
    from db import get_db
    bid, sid = str(_uuid.uuid4()), str(_uuid.uuid4())
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_chat_batches (id, user_id, name, prompt, total) "
                "VALUES (%s, %s, 'vgt', 'p', 1)", (bid, user_id))
            cur.execute(
                "INSERT INTO ai_chat_sessions (id, user_id, status, batch_id, "
                "  batch_seq, opencode_session_id, workspace_path, session_token) "
                "VALUES (%s, %s, 'running', %s, 0, %s, %s, %s)",
                (sid, user_id, bid, oc_sid, f'C:\\vgt\\{sid}', f'tok-{sid[:12]}'))
            if with_reply:
                cur.execute(
                    "INSERT INTO ai_chat_messages (id, session_id, role, content) "
                    "VALUES (%s, %s, 'assistant', %s::jsonb)",
                    (f'm-{sid[:8]}', sid, _json.dumps([{'type': 'text', 'text': 'r'}])))
    db_conn.commit()
    return sid


def test_check_action_gate_merges_verifier(db_conn, user_id, monkeypatch):
    from utils.batch_engine import BatchWorker
    import utils.verifier as verifier_mod
    from utils.agent_ledger import register_session_expectations, gate_failure_message
    from db import get_db
    w = BatchWorker()
    # 零开销路径：无 verifier 期望 → run_verifier 不被调用
    called = []
    monkeypatch.setattr(verifier_mod, 'run_verifier',
                        lambda *a, **kw: called.append(a) or None)
    sid0 = _seed_gate_child(db_conn, user_id, oc_sid='oc-vg0', with_reply=True)
    w._check_action_gate(sid0, workspace_path='C:\\vgt', model='p/m')
    assert called == []
    # 有 verifier 期望且判官判 failed → gate failed，理由进失败文案
    sid = _seed_gate_child(db_conn, user_id, oc_sid='oc-vg1', with_reply=True)
    register_session_expectations(
        sid, [{'name': '结论含标记', 'check_type': 'verifier', 'rubric': '回复包含 MARK'}],
        get_db=get_db)
    run = {'status': 'completed', 'error': None, 'results': [
        {'name': '结论含标记', 'kind': 'verifier', 'status': 'failed',
         'reasons': ['缺少 DONE-MARK'], 'evidence': '-', 'min_count': 1,
         'check_type': 'verifier', 'effect_spec': {'rubric': '回复包含 MARK'}}]}
    monkeypatch.setattr(verifier_mod, 'run_verifier', lambda *a, **kw: run)
    gate = w._check_action_gate(sid, workspace_path='C:\\vgt', model='p/m')
    assert gate['status'] == 'failed'
    assert any(r.get('kind') == 'verifier' for r in gate['results'])
    assert '判官未通过' in gate_failure_message(gate)


def test_check_action_gate_verifier_error_fail_closed(db_conn, user_id, monkeypatch):
    """verifier 基础设施故障 → gate inconclusive → 引擎既有分支落 failed。"""
    from utils.batch_engine import BatchWorker
    import utils.verifier as verifier_mod
    from utils.agent_ledger import register_session_expectations
    from db import get_db
    w = BatchWorker()
    sid = _seed_gate_child(db_conn, user_id, oc_sid='oc-vg2', with_reply=True)
    register_session_expectations(
        sid, [{'name': '结论含标记', 'check_type': 'verifier', 'rubric': '回复包含 MARK'}],
        get_db=get_db)
    monkeypatch.setattr(verifier_mod, 'run_verifier', lambda *a, **kw: {
        'status': 'error', 'error': 'verifier 轮询超时(180s)',
        'results': [{'name': '结论含标记', 'kind': 'verifier', 'status': 'inconclusive',
                     'reasons': ['verifier 轮询超时(180s)'], 'evidence': '',
                     'min_count': 1, 'check_type': 'verifier', 'effect_spec': None}]})
    gate = w._check_action_gate(sid, workspace_path='C:\\vgt', model='p/m')
    assert gate['status'] == 'inconclusive' and gate.get('error')



def test_delegation_gate_fills_materials_from_db(db_conn, user_id, monkeypatch):
    """委派级判官材料组装（2026-10-02 复审修复）：_maybe_check_delegation_gate
    构建 group 后必须从真库填充 subagent_segments/trace——此前两键恒为空，
    判官拿空材料（「该名单下没有发现任何子代理会话…无工具调用记录」），
    负向用例必然误判 failed → 误停达标任务。

    种子：委派级期望（subagents=['dev']）+ ai_chat_subtasks/messages +
    账本轨迹；打桩 _v._run_group 捕获传入的 group（返回 passed，不触即停/
    fit 落库分支）。断言 group['subagent_segments'] 含种子消息文本、
    group['trace'] 非空。"""
    import json as _json
    from utils.batch_engine import BatchWorker
    import utils.verifier as _v
    from utils.agent_ledger import register_session_expectations
    from db import get_db
    w = BatchWorker()
    sid = _seed_gate_child(db_conn, user_id, oc_sid=f'oc-dg-{uuid.uuid4().hex[:8]}',
                           with_reply=True)
    register_session_expectations(
        sid, [{'name': '子代理出报告', 'check_type': 'verifier',
               'rubric': '子代理报告包含一号', 'subagents': ['dev']}],
        get_db=get_db)
    st_id = f'ses_{uuid.uuid4().hex[:8]}'
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_chat_subtasks (id, root_session_id, agent, status) "
                "VALUES (%s, %s, 'dev', 'completed')", (st_id, sid))
            cur.execute(
                "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content) "
                "VALUES (%s, %s, 'user', %s::jsonb)",
                (f'sm-{st_id[4:12]}-u', st_id,
                 _json.dumps([{'type': 'text', 'text': '报告一号'}])))
            cur.execute(
                "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content) "
                "VALUES (%s, %s, 'assistant', %s::jsonb)",
                (f'sm-{st_id[4:12]}-a', st_id,
                 _json.dumps([{'type': 'text', 'text': '一号OK'}])))
            cur.execute(
                "INSERT INTO agent_tool_calls (oc_session_id, root_session_id, "
                "  subtask_id, agent, part_id, tool, args_text, state) "
                "VALUES (%s, %s, %s, 'dev', %s, 'read', 'filePath=src/a.py', 'completed')",
                (f'oc-dg-{uuid.uuid4().hex[:8]}', sid, st_id,
                 f'sp-{st_id[4:12]}'))
    db_conn.commit()
    captured = []

    def _fake_run_group(oc, group, workspace_path, model, session_id, *a, **kw):
        captured.append(dict(group))
        return {'status': 'completed', 'error': None, 'results': [
            {'name': '子代理出报告', 'kind': 'verifier', 'status': 'passed',
             'reasons': ['一号在'], 'evidence': '-', 'min_count': 1,
             'check_type': 'verifier', 'effect_spec': None}]}

    monkeypatch.setattr(_v, '_run_group', _fake_run_group)
    try:
        w._maybe_check_delegation_gate(
            sid, 'C:\\dgt', {st_id: {'status': 'completed', 'agent': 'dev'}},
            raw=None)
        assert len(captured) == 1
        group = captured[0]
        assert group['agents'] == ('dev',)
        segs = group['subagent_segments']
        assert len(segs) == 1 and segs[0]['subtask_id'] == st_id
        texts = ' | '.join(m['text'] for m in segs[0]['messages'])
        assert '报告一号' in texts and '一号OK' in texts
        assert group['trace'], 'trace 不得为空——判官需要工具调用证据'
        assert any(t['tool'] == 'read' for t in group['trace'])
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM action_expectations WHERE scope_id = %s",
                            (sid,))
                cur.execute("DELETE FROM agent_tool_calls WHERE root_session_id = %s",
                            (sid,))
                cur.execute(
                    "DELETE FROM ai_chat_subtask_messages WHERE subtask_id IN "
                    "(SELECT id FROM ai_chat_subtasks WHERE root_session_id = %s)",
                    (sid,))
                cur.execute("DELETE FROM ai_chat_subtasks WHERE root_session_id = %s",
                            (sid,))
        db_conn.commit()



def test_prepare_workspace_writes_batch_permissions(tmp_path, monkeypatch):
    """派发准备工作区时写项目级 permission allow（绑定批任务的外部目录读取）：
    无人值守会话读工作区外文件不再触发 external_directory=ask 授权询问挂死；
    幂等合并——已有配置（如 mcp）保留、permission 补充、已 allow 不重写。"""
    import json as _json
    import utils.batch_engine as eng
    from utils.workspace import ensure_batch_permissions
    monkeypatch.setattr(eng, '_workspace_root', lambda: str(tmp_path))
    staged = tmp_path / 'batch-staging' / 'u-t1' / 'u1'
    staged.mkdir(parents=True)
    (staged / 'a.txt').write_text('x', encoding='utf-8')
    ws = eng._prepare_workspace('u-t1', str(uuid.uuid4()),
                                f'batch-staging/u-t1/u1/a.txt')
    cfg = _json.loads((Path(ws) / 'opencode.json').read_text(encoding='utf-8'))
    assert cfg['permission']['external_directory'] == 'allow'
    # 幂等合并：已有 mcp 配置保留，permission 只补键
    (Path(ws) / 'opencode.json').write_text(
        _json.dumps({'mcp': {'x': {'type': 'remote'}}}), encoding='utf-8')
    ensure_batch_permissions(ws)
    cfg2 = _json.loads((Path(ws) / 'opencode.json').read_text(encoding='utf-8'))
    assert cfg2['mcp'] == {'x': {'type': 'remote'}}
    assert cfg2['permission']['external_directory'] == 'allow'


def test_batch_terminal_cleans_oc_sessions(db_conn, monkeypatch):
    """批收敛终态后清理子会话的 OC 会话（LRU 防淘汰）：删除全部带 oc id 的
    子会话；env AI_BATCH_KEEP_OC_SESSIONS=1 时保留。"""
    import os as _os
    import uuid as _uuid
    from db import get_db
    import utils.batch_engine as eng
    import utils.opencode_client as oc_mod

    uid = str(_uuid.uuid4())
    bid = str(_uuid.uuid4())
    oc_ids = [f'ses_cl{_os.urandom(3).hex()}', f'ses_cl{_os.urandom(3).hex()}']
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (id, username, password_hash, display_name, role) "
                "VALUES (%s, %s, 'x', 'CL', 'developer')", (uid, f'cl_{uid[:8]}'))
            cur.execute(
                "INSERT INTO ai_chat_batches (id, user_id, name, prompt, total) "
                "VALUES (%s, %s, 'clean', 'p', 2)", (bid, uid))
            for i, oc in enumerate(oc_ids):
                sid = str(_uuid.uuid4())
                cur.execute(
                    "INSERT INTO ai_chat_sessions (id, user_id, status, batch_id, "
                    "  batch_seq, opencode_session_id, session_token) "
                    "VALUES (%s, %s, 'completed', %s, %s, %s, %s)",
                    (sid, uid, bid, i, oc, f'tok-cl-{sid[:12]}'))
    db_conn.commit()
    removed = []

    class _FakeDelClient:
        def delete_session(self, oc, directory=''):
            removed.append(oc)

    real_cls = oc_mod.OpenCodeClient
    monkeypatch.setattr(oc_mod, 'OpenCodeClient', lambda base_url: _FakeDelClient())
    try:
        monkeypatch.delenv('AI_BATCH_KEEP_OC_SESSIONS', raising=False)
        eng._cleanup_batch_oc_sessions(bid)
        assert sorted(removed) == sorted(oc_ids), removed
        # env=1 → 保留（依赖 continue 完整上下文的部署可关闭清理）
        removed.clear()
        monkeypatch.setenv('AI_BATCH_KEEP_OC_SESSIONS', '1')
        eng._cleanup_batch_oc_sessions(bid)
        assert removed == []
    finally:
        monkeypatch.setattr(oc_mod, 'OpenCodeClient', real_cls)
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_sessions WHERE batch_id = %s", (bid,))
                cur.execute("DELETE FROM ai_chat_batches WHERE id = %s", (bid,))
                cur.execute("DELETE FROM users WHERE id = %s", (uid,))
        db_conn.commit()


# ---------------------------------------------------------------------------
# 批子会话 MCP 接线（2026-10-07 缺口修复）
# ---------------------------------------------------------------------------

def test_prepare_workspace_writes_mcp_config(db_conn, user_id, tmp_path,
                                             monkeypatch):
    """批子会话配给必须写 per-session opencode.json（平台 MCP url+token+
    model），否则平台 MCP 工具（query_collection/run_python/save_artifact…）
    在批子会话整体不可用——2026-09-29 工作区配置重构后的回归，当日 R4 实测
    模型调 check-manage_save_artifact 被 OC 记 invalid。ensure_batch_permissions
    的幂等合并在此基础上补 permission.allow，两者共存。"""
    import json as _json
    from pathlib import Path as _Path
    from db import get_db
    from utils.batch_engine import _prepare_workspace
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    bid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_chat_batches (id, user_id, name, prompt, total) "
                "VALUES (%s, %s, 'mcp', 'p', 1)", (bid, user_id))
            cur.execute(
                "INSERT INTO ai_chat_sessions (id, user_id, status, batch_id, "
                "  batch_seq, session_token) VALUES (%s, %s, 'pending', %s, 0, NULL)",
                (sid, user_id, bid))
    db_conn.commit()
    try:
        ws = _prepare_workspace(user_id, sid, None)
        cfg = _json.loads((_Path(ws) / 'opencode.json').read_text(encoding='utf-8'))
        mcp = cfg.get('mcp') or {}
        assert 'check-manage' in mcp, f'平台 MCP 段缺失: {sorted(mcp)}'
        assert 'token=' in (mcp['check-manage'] or {}).get('url', '')
        assert cfg['permission']['external_directory'] == 'allow'
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT session_token FROM ai_chat_sessions WHERE id=%s",
                            (sid,))
                tok = cur.fetchone()[0]
        assert tok, '会话 token 未落库（MCP 鉴权无据）'
        assert tok in mcp['check-manage']['url'], '配置里的 token 与落库不一致'
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (sid,))
                cur.execute("DELETE FROM ai_chat_batches WHERE id = %s", (bid,))
        db_conn.commit()
