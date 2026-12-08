"""utils/session_fork 核心用例（设计 §2.2/§3）。

纯函数（边界解析 / id 映射）不碰 DB；执行器用例用真实测试库 + FakeClient +
临时工作区，覆盖 native / replay 降级 / 失败补偿三条主路径。
"""
import json
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ai.sessions.session_fork import (  # noqa: E402
    resolve_fork_boundary, build_message_id_map, execute_fork,
)


def _oc(mid, role, created=1000):
    return {'info': {'id': mid, 'role': role, 'time': {'created': created}},
            'parts': []}


def _row(rid, role, seq):
    return {'id': rid, 'role': role, 'seq': seq}


# ---------------------------------------------------------------- 边界解析
def test_assistant_target_keeps_whole_turn():
    """assistant 目标 → 复制到该回合结束（含），边界＝之后第一条 OC user。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_u2', 'user', 3),
            _row('msg_a2', 'assistant', 4), _row('msg_u3', 'user', 5),
            _row('msg_a3', 'assistant', 6)]
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('o_u2', 'user', 200), _oc('msg_a2', 'assistant', 250),
          _oc('o_u3', 'user', 300), _oc('msg_a3', 'assistant', 350)]
    plan = resolve_fork_boundary(rows, 4, oc)
    assert plan['mode'] == 'native'
    assert plan['oc_boundary'] == 'o_u3'
    assert plan['expected_count'] == 4


def test_user_target_excludes_the_message():
    """user 目标 → 只保留该消息之前；边界＝该 user 对应的 OC user 消息。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_u2', 'user', 3),
            _row('msg_a2', 'assistant', 4)]
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('o_u2', 'user', 200), _oc('msg_a2', 'assistant', 250)]
    plan = resolve_fork_boundary(rows, 2, oc)
    assert plan['mode'] == 'native'
    assert plan['oc_boundary'] == 'o_u2'
    assert plan['expected_count'] == 2


def test_last_assistant_whole_session_fork():
    """分叉点覆盖全部可见历史且无挂起撤销 → no-body fork（整会话）。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_a2', 'assistant', 4)]
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('o_u2', 'user', 200), _oc('msg_a2', 'assistant', 250)]
    plan = resolve_fork_boundary(rows, 4, oc)
    assert plan['mode'] == 'native'
    assert plan['oc_boundary'] is None
    assert plan['expected_count'] == 4


def test_last_assistant_with_pending_revert_excludes_reverted_tail():
    """挂起撤销：可见历史到 a2，OC 仍有被撤的 u3/a3 → 边界必须落在 o_u3。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_a2', 'assistant', 4)]
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('o_u2', 'user', 200), _oc('msg_a2', 'assistant', 250),
          _oc('o_u3', 'user', 300), _oc('o_a3', 'assistant', 350)]
    plan = resolve_fork_boundary(rows, 4, oc, has_pending_revert=True)
    assert plan['mode'] == 'native'
    assert plan['oc_boundary'] == 'o_u3'
    assert plan['expected_count'] == 4


def test_empty_range_forks_before_first_message():
    """分叉点在第一行之前 → 空会话；边界＝OC 第一条 user 消息。"""
    rows = [_row('msg_u1', 'user', 1), _row('msg_a1', 'assistant', 2)]
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150)]
    plan = resolve_fork_boundary(rows, 0, oc)
    assert plan['mode'] == 'native'
    assert plan['oc_boundary'] == 'o_u1'
    assert plan['expected_count'] == 0


def test_anchor_missing_falls_back_to_replay():
    """复制范围内有 assistant 行但都不在当前 OC 会话（早期换过会话）→ replay。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_u2', 'user', 3),
            _row('msg_a2', 'assistant', 4)]
    oc = [_oc('o_u1', 'user', 100), _oc('o_a2', 'assistant', 150)]
    plan = resolve_fork_boundary(rows, 2, oc)
    assert plan['mode'] == 'replay'
    assert plan['reason'] == 'anchor-missing'


def test_boundary_missing_before_end_falls_back_to_replay():
    """划到中段但锚之后没有 OC user 消息 → 无法表达边界 → replay。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_u2', 'user', 3),
            _row('msg_a2', 'assistant', 4), _row('msg_u3', 'user', 5)]
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('msg_a2', 'assistant', 250)]
    plan = resolve_fork_boundary(rows, 4, oc)
    assert plan['mode'] == 'replay'
    assert plan['reason'] == 'boundary-missing'


def test_empty_oc_with_assistant_rows_falls_back_to_replay():
    """OC 空但平台有 assistant 行（如种子的 0-LLM 会话）→ replay 才保上下文。"""
    rows = [_row('msg_a1', 'assistant', 2), _row('msg_u2', 'user', 3)]
    plan = resolve_fork_boundary(rows, 2, [])
    assert plan['mode'] == 'replay'
    assert plan['reason'] == 'oc-empty'


def test_copy_upper_beyond_rows_falls_back_to_replay():
    rows = [_row('msg_a1', 'assistant', 2)]
    plan = resolve_fork_boundary(rows, 99, [_oc('o_u1', 'user')])
    assert plan['mode'] == 'replay'
    assert plan['reason'] == 'range-invalid'


# ---------------------------------------------------------------- id 映射
def _msgs(pairs):
    return [_oc(mid, role, created) for mid, role, created in pairs]


def test_build_message_id_map_by_created_order():
    src = _msgs([('s1', 'user', 100), ('s2', 'assistant', 150)])
    forked = _msgs([('f1', 'user', 100), ('f2', 'assistant', 150)])
    assert build_message_id_map(src, forked, 2) == {'s1': 'f1', 's2': 'f2'}


def test_build_message_id_map_rejects_count_mismatch():
    src = _msgs([('s1', 'user', 100), ('s2', 'assistant', 150)])
    forked = _msgs([('f1', 'user', 100)])
    assert build_message_id_map(src, forked, 2) is None


def test_build_message_id_map_rejects_created_drift():
    src = _msgs([('s1', 'user', 100), ('s2', 'assistant', 150)])
    forked = _msgs([('f1', 'user', 100), ('f2', 'assistant', 999)])
    assert build_message_id_map(src, forked, 2) is None


# ---------------------------------------------------------------- 执行器
class FakeClient:
    """最小 OC 客户端替身：fork 复制前缀并重建 id（created 保真）。"""

    def __init__(self, src_msgs, *, fail_fork=False, fail_create=False):
        self.src_msgs = src_msgs
        self.fail_fork = fail_fork
        self.fail_create = fail_create
        self.forked_msgs = []
        self.deleted = []
        self.moved = None
        self.fork_args = None

    def get_messages(self, sid, directory=''):
        if sid == 'oc_src':
            return self.src_msgs
        return self.forked_msgs

    def fork_session(self, sid, message_id=None, directory=''):
        import requests
        if self.fail_fork:
            raise requests.HTTPError('fork failed')
        self.fork_args = (sid, message_id, directory)
        if message_id is None:
            prefix = list(self.src_msgs)
        else:
            idx = next(i for i, m in enumerate(self.src_msgs)
                       if m['info']['id'] == message_id)
            prefix = self.src_msgs[:idx]
        self.forked_msgs = [
            {'info': {**m['info'], 'id': f'f_{i}'}, 'parts': list(m['parts'])}
            for i, m in enumerate(prefix)
        ]
        return {'id': 'oc_fork'}

    def move_session(self, sid, directory):
        self.moved = (sid, directory)

    def create_session(self, *, directory, title=''):
        import requests
        if self.fail_create:
            raise requests.HTTPError('create failed')
        return 'oc_replay'

    def delete_session(self, sid):
        self.deleted.append(sid)


@pytest.fixture
def seeded(tmp_path):
    """真实测试库种一个普通会话（4 条消息）+ 带敏感文件的工作区。"""
    from db import get_db
    sid = 'sess_ftest_' + uuid.uuid4().hex[:8]
    ws = tmp_path / 'src_ws'
    for sub in ('uploads', 'outputs', '.opencode'):
        (ws / sub).mkdir(parents=True, exist_ok=True)
    (ws / 'uploads' / 'a.txt').write_text('attachment', encoding='utf-8')
    (ws / 'outputs' / 'b.txt').write_text('output', encoding='utf-8')
    (ws / 'code.py').write_text('print(1)', encoding='utf-8')
    (ws / 'opencode.json').write_text('{"secret": "SRC_TOKEN"}', encoding='utf-8')
    (ws / '.opencode' / 'state.json').write_text('{}', encoding='utf-8')
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_sessions "
            "(id, user_id, title, workspace_path, session_token, "
            " token_expires_at, status, kind, oc_runtime, "
            " opencode_session_id, permission_mode, branch_id) "
            "VALUES (%s, 'user-admin', %s, %s, %s, "
            "        NOW() + INTERVAL '1 hour', 'active', 'chat', 'v1', "
            "        'oc_src', 'bypass', 'main')",
            (sid, '源会话 ' + sid, str(ws), 'tok_' + sid))
        for mid, role, text in [
                ('msg_u1', 'user', '问1'), ('msg_a1', 'assistant', '答1'),
                ('msg_u2', 'user', '问2'), ('msg_a2', 'assistant', '答2')]:
            cur.execute(
                "INSERT INTO ai_chat_messages (id, session_id, role, content) "
                "VALUES (%s, %s, %s, %s)",
                (mid, sid, role, json.dumps([{'type': 'text', 'text': text}])))
        cur.execute(
            "SELECT id, role, seq FROM ai_chat_messages "
            "WHERE session_id = %s ORDER BY seq", (sid,))
        rows = [{'id': r[0], 'role': r[1], 'seq': r[2]} for r in cur.fetchall()]
    yield {'sid': sid, 'ws': ws, 'rows': rows}
    with get_db() as conn:
        cur = conn.cursor()
        # fork 出的新会话 id 是 sess_<hex>（不带 ftest 前缀），必须先按作业
        # 血缘删掉，否则跨用例残留会让固定 fake id（f_0…）撞主键
        cur.execute(
            "DELETE FROM ai_chat_sessions WHERE id IN ("
            "  SELECT new_session_id FROM ai_chat_session_forks "
            "  WHERE source_session_id LIKE 'sess_ftest%' "
            "    AND new_session_id IS NOT NULL)")
        cur.execute(
            "DELETE FROM ai_chat_sessions WHERE id LIKE 'sess_ftest%'")
        # 源会话删除会级联作业行（血缘链接随作业消失）——按唯一标题兜底
        # 清掉本用例 fork 出的新会话（标题＝'源会话 <sid>（分叉）'）
        cur.execute(
            "DELETE FROM ai_chat_sessions "
            "WHERE title LIKE '源会话 sess_ftest%'")


def _seed_job(src_sid, msg_id='msg_a2'):
    from db import get_db
    job_id = 'fork_' + uuid.uuid4().hex[:10]
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO ai_chat_session_forks "
            "(id, source_session_id, user_id, forked_from_message_id, "
            " copy_workspace) VALUES (%s, %s, 'user-admin', %s, TRUE)",
            (job_id, src_sid, msg_id))
    return job_id


def _patch_worker(monkeypatch, tmp_path, fake, written):
    from ai.sessions import session_fork
    monkeypatch.setattr(session_fork, '_client_for', lambda sid: fake)
    monkeypatch.setattr(session_fork, 'AI_WORKSPACE_ROOT',
                        str(tmp_path / 'root'))
    monkeypatch.setattr(session_fork, 'write_opencode_config',
                        lambda path, **kw: written.append((path, kw)) or
                        os.path.join(path, 'opencode.json'))
    monkeypatch.setattr(session_fork, 'inject_global_skills',
                        lambda *a, **k: [])
    monkeypatch.setattr(session_fork, 'get_default_chat_model', lambda: '')


def _job_row(job_id):
    from db import get_db
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT status, phase, mode, new_session_id, error_code "
            "FROM ai_chat_session_forks WHERE id = %s", (job_id,))
        r = cur.fetchone()
    return {'status': r[0], 'phase': r[1], 'mode': r[2],
            'newSessionId': r[3], 'errorCode': r[4]}


def _session_row(sid):
    from db import get_db
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT title, workspace_path, opencode_session_id, status, kind, "
            "       permission_mode, branch_id, context_replay_pending, "
            "       session_token "
            "FROM ai_chat_sessions WHERE id = %s", (sid,))
        r = cur.fetchone()
    return dict(zip(['title', 'workspacePath', 'ocId', 'status', 'kind',
                     'permissionMode', 'branchId', 'replay', 'token'], r))


def _msgs_of(sid):
    from db import get_db
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, role, content, meta, created_at FROM ai_chat_messages "
            "WHERE session_id = %s ORDER BY seq", (sid,))
        return cur.fetchall()


def test_execute_fork_native_copies_messages_and_workspace(
        seeded, tmp_path, monkeypatch):
    src = seeded['sid']
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('o_u2', 'user', 200), _oc('msg_a2', 'assistant', 250)]
    fake = FakeClient(oc)
    written = []
    _patch_worker(monkeypatch, tmp_path, fake, written)
    job_id = _seed_job(src)

    execute_fork(job_id)

    job = _job_row(job_id)
    assert job['status'] == 'done', job
    assert job['mode'] == 'native'
    new_sid = job['newSessionId']
    assert new_sid and new_sid != src
    row = _session_row(new_sid)
    assert row['title'] == f'源会话 {src}（分叉）'
    assert row['ocId'] == 'oc_fork'
    assert row['status'] == 'active' and row['kind'] == 'chat'
    assert row['permissionMode'] == 'bypass' and row['branchId'] == 'main'
    assert row['replay'] is False
    assert row['token'] != 'tok_' + src          # 独立 token
    # 工作区：复制保留业务文件，排除 token/运行目录
    dst_ws = row['workspacePath']
    assert os.path.isfile(os.path.join(dst_ws, 'uploads', 'a.txt'))
    assert os.path.isfile(os.path.join(dst_ws, 'outputs', 'b.txt'))
    assert os.path.isfile(os.path.join(dst_ws, 'code.py'))
    assert not os.path.exists(os.path.join(dst_ws, 'opencode.json'))
    assert not os.path.exists(os.path.join(dst_ws, '.opencode'))
    # 新会话重签 token（源 token 绝不出现在新配置里）
    assert written
    assert 'tok_' + src not in written[0][1]['mcp_url']
    assert written[0][0] == dst_ws
    # 消息：4 条、assistant 锚到 fork 新 id、user 新平台 id、meta 清空
    rows = _msgs_of(new_sid)
    assert [r[1] for r in rows] == ['user', 'assistant', 'user', 'assistant']
    new_ids = [r[0] for r in rows]
    assert new_ids[1] == 'f_1' and new_ids[3] == 'f_3'
    assert 'msg_u1' not in new_ids and 'msg_u2' not in new_ids
    assert all(r[3] is None for r in rows)
    assert [r[2][0]['text'] for r in rows] == ['问1', '答1', '问2', '答2']
    # 源会话零改动
    assert len(_msgs_of(src)) == 4
    assert _session_row(src)['ocId'] == 'oc_src'
    assert fake.moved == ('oc_fork', dst_ws)


def test_execute_fork_falls_back_to_replay(seeded, tmp_path, monkeypatch):
    src = seeded['sid']
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150),
          _oc('o_u2', 'user', 200), _oc('msg_a2', 'assistant', 250)]
    fake = FakeClient(oc, fail_fork=True)
    written = []
    _patch_worker(monkeypatch, tmp_path, fake, written)
    job_id = _seed_job(src)

    execute_fork(job_id)

    job = _job_row(job_id)
    assert job['status'] == 'done', job
    assert job['mode'] == 'replay'
    row = _session_row(job['newSessionId'])
    assert row['ocId'] == 'oc_replay'
    assert row['replay'] is True
    rows = _msgs_of(job['newSessionId'])
    assert len(rows) == 4
    # 全量新 id（无锚点映射）
    assert all(r[0] not in ('msg_u1', 'msg_a1', 'msg_u2', 'msg_a2')
               for r in rows)


def test_execute_fork_failure_cleans_workspace(seeded, tmp_path, monkeypatch):
    src = seeded['sid']
    oc = [_oc('o_u1', 'user', 100), _oc('msg_a1', 'assistant', 150)]
    fake = FakeClient(oc, fail_fork=True, fail_create=True)
    written = []
    _patch_worker(monkeypatch, tmp_path, fake, written)
    job_id = _seed_job(src, msg_id='msg_a1')

    execute_fork(job_id)

    job = _job_row(job_id)
    assert job['status'] == 'failed'
    assert job['newSessionId'] is None
    assert job['errorCode'] == 'OPENCODE_UNAVAILABLE'
    from db import get_db
    with get_db() as conn:
        cur = conn.cursor()
        # 本作业没有产生新会话行、也没有挂到任何新会话血缘上
        cur.execute(
            "SELECT count(*) FROM ai_chat_sessions s "
            "JOIN ai_chat_session_forks f ON f.new_session_id = s.id "
            "WHERE f.source_session_id = %s", (src,))
        assert cur.fetchone()[0] == 0
    assert not os.path.isdir(os.path.join(str(tmp_path / 'root'),
                                          'user-admin', 'whatever'))
    # 工作区目录已被清理（根目录下不应残留任何 fork 会话目录）
    root = os.path.join(str(tmp_path / 'root'), 'user-admin')
    assert not os.path.isdir(root) or os.listdir(root) == []


def test_plan_fork_rejects_missing_message(seeded):
    from ai.sessions.session_fork import ForkError, plan_fork
    with pytest.raises(ForkError) as ei:
        plan_fork(seeded['sid'], 'msg_nope')
    assert ei.value.code == 'MESSAGE_NOT_FOUND'


# ---------------------------------------------------------------- 继承行撤销
def test_undo_plan_marks_inherited_files_unrestorable(seeded):
    """fork design §2.9：分叉继承消息的撤销预览 fileCapability=none。"""
    from db import get_db
    from ai.sessions import ai_revert
    sid = seeded['sid']
    job_id = 'fork_' + uuid.uuid4().hex[:10]
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO ai_chat_session_forks "
            "(id, source_session_id, user_id, forked_from_message_id, "
            " mode, status, new_session_id, completed_at) "
            "VALUES (%s, %s, 'user-admin', 'msg_a2', 'native', 'done', %s, "
            "        NOW())", (job_id, sid, sid))
    ctx = ai_revert._load_undo_context_or_raise(sid, 'msg_a1')
    assert ctx['inherited'] is True

    class _Client:
        def get_project(self, directory=''):
            return {'vcs': 'git', 'worktree': directory}

    plan = {'mode': 'native', 'oc_user_message_id': 'o_u2',
            'files': ['a.txt']}
    out = ai_revert._finalize_plan(
        _Client(), plan, 'C:/tmp/ws',
        [_oc('o_u2', 'user', 100)], inherited=True)
    assert out['fileCapability'] == 'none'
    assert out['reason'] == 'fork-inherited-no-snapshot'


def test_undo_plan_non_inherited_keeps_file_capability():
    import time as _time
    from ai.sessions import ai_revert

    class _Client:
        def get_project(self, directory=''):
            return {'vcs': 'git', 'worktree': directory}

    now_ms = int(_time.time() * 1000)
    plan = {'mode': 'native', 'oc_user_message_id': 'o_u2',
            'files': ['a.txt']}
    out = ai_revert._finalize_plan(
        _Client(), plan, '/tmp/ws', [_oc('o_u2', 'user', now_ms)],
        inherited=False)
    assert out['fileCapability'] == 'full'
