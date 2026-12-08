"""Agent 动作账本与到位门禁测试(设计:docs/design/AI子任务动作账本与到位门禁设计.md)。

纯函数部分(extract/validate/message)不触库;落账/登记/核对部分跑真实共享
开发库(与 test_ai_batch_admin_repo 同约定):fixture 建数据、收尾全删,
迁移幂等可重复执行。
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from db import get_db                                    # noqa: E402
from ai.batch import ledger as agent_ledger                           # noqa: E402
from ai.gate import action_check_extractor as action_check_extractor                 # noqa: E402

# migrations 目录下文件名以数字开头,不能直接 import;走 app.py boot 同款动态加载。
import importlib.util                                    # noqa: E402


def _load_migration():
    path = os.path.join(os.path.dirname(__file__), '..',
                        'migrations', '2026_09_20_agent_action_gate.py')
    spec = importlib.util.spec_from_file_location('_gate_migration_test', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope='module', autouse=True)
def _migration():
    """幂等迁移。xdist 多 worker 并发收集时用 advisory lock 串行化,
    避免与其他 worker 的事务在 DDL 锁上互相卡死。"""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT pg_advisory_lock(920200)')
        try:
            conn.commit()
            _load_migration().run()
        finally:
            cur.execute('SELECT pg_advisory_unlock(920200)')
            conn.commit()


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------

def _msg(parts):
    return {'info': {'id': 'm1', 'role': 'assistant'}, 'parts': parts}


def test_extract_tool_parts_basic():
    msgs = [_msg([
        {'id': 'p1', 'type': 'tool', 'tool': 'bash',
         'state': {'status': 'completed', 'input': {'command': 'git clone https://x/y.git'}}},
        {'id': 'p2', 'type': 'tool', 'tool': 'read',
         'state': {'status': 'completed', 'input': {'path': 'docs/knowledge/a.md'}}},
        {'id': 'p3', 'type': 'text', 'text': 'not a tool'},
        {'type': 'tool', 'tool': 'no-id'},   # 缺 id,跳过
    ])]
    rows = agent_ledger.extract_tool_parts(msgs)
    by_id = {r[0]: r for r in rows}
    assert set(by_id) == {'p1', 'p2'}
    assert by_id['p1'][1] == 'bash'
    assert 'git clone https://x/y.git' in by_id['p1'][2]
    assert by_id['p1'][3] == 'completed'
    assert 'docs/knowledge/a.md' in by_id['p2'][2]


def test_extract_dedupes_by_part_id_keeping_latest_state():
    msgs = [
        _msg([{'id': 'p1', 'type': 'tool', 'tool': 'bash',
               'state': {'status': 'pending', 'input': {'command': 'run.sh'}}}]),
        _msg([{'id': 'p1', 'type': 'tool', 'tool': 'bash',
               'state': {'status': 'completed', 'input': {'command': 'run.sh'}}}]),
    ]
    rows = agent_ledger.extract_tool_parts(msgs)
    assert len(rows) == 1
    assert rows[0][3] == 'completed'


def test_args_to_text_shapes():
    assert agent_ledger.args_to_text(None) == ''
    assert agent_ledger.args_to_text('plain') == 'plain'
    assert agent_ledger.args_to_text({'path': 'a.md'}) == 'path=a.md'
    assert 'k=1' in agent_ledger.args_to_text({'k': 1})


def test_validate_checks_rejects_bad_regex():
    with pytest.raises(ValueError, match='合法正则'):
        agent_ledger.validate_checks(
            [{'name': 'x', 'tool': 'bash', 'args_pattern': '([bad'}])


def test_validate_checks_rejects_duplicate_names():
    with pytest.raises(ValueError, match='重复'):
        agent_ledger.validate_checks([
            {'name': 'same', 'tool': 'bash', 'args_pattern': 'a'},
            {'name': 'same', 'tool': 'read', 'args_pattern': 'b'},
        ])


def test_validate_checks_normalizes():
    out = agent_ledger.validate_checks([
        {'name': '克隆仓库', 'tool': 'bash', 'args_pattern': 'git clone'},
    ])
    # F2：规范化输出保留 apply_to（未声明为 None）——此前被剥离导致
    # 定向门禁在内部路径整体失效。
    # P3-C3：mode 缺省 'post'（终态核对，既有语义）。
    assert out == [{'name': '克隆仓库', 'tool': 'bash', 'args_pattern': 'git clone',
                    'require_state': 'completed', 'min_count': 1, 'scope': 'tree',
                    'check_type': 'tool', 'mode': 'post', 'effect_spec': None,
                    'prompt': None, 'timing': 'before', 'max_checks': 1,
                    'assert_spec': None,
                    'subagents': None, 'apply_to': None}]


def test_validate_checks_normalizes_subagents():
    out = agent_ledger.validate_checks([
        {'name': '读取知识库', 'tool': 'read', 'args_pattern': 'k\.md',
         'subagents': ['general', 'explore']},
    ])
    assert out[0]['subagents'] == ['general', 'explore']
    with pytest.raises(ValueError, match='subagents'):
        agent_ledger.validate_checks([
            {'name': 'x', 'tool': 'read', 'args_pattern': 'a', 'subagents': 'general'}])


def test_validate_checkpoint_rule_normalized():
    out = agent_ledger.validate_checks([{
        'name': '写报告前读知识库', 'mode': 'checkpoint', 'check_type': 'tool',
        'tool': 'write', 'args_pattern': 'outputs/report',
        'timing': 'after', 'prompt': '检查写入内容是否含结论段。',
        'max_checks': 3,
        'assert_spec': {'tool': 'read', 'args_pattern': 'docs/kb/', 'min_count': 1},
    }])
    c = out[0]
    assert c['mode'] == 'checkpoint' and c['timing'] == 'after'
    assert c['max_checks'] == 3 and c['prompt'].startswith('检查')
    assert c['assert_spec'] == {'tool': 'read', 'args_pattern': 'docs/kb/',
                                'min_count': 1}


def test_validate_checkpoint_defaults_and_errors():
    # 缺省回填：timing=before、max_checks=1
    c = agent_ledger.validate_checks([{
        'name': 'cp1', 'mode': 'checkpoint', 'tool': 'write',
        'args_pattern': 'x', 'prompt': 'p'}])[0]
    assert c['timing'] == 'before' and c['max_checks'] == 1
    assert c['assert_spec'] is None
    with pytest.raises(ValueError, match='prompt'):
        agent_ledger.validate_checks([{
            'name': 'cp2', 'mode': 'checkpoint', 'tool': 'w', 'args_pattern': 'x'}])
    with pytest.raises(ValueError, match='超长'):
        agent_ledger.validate_checks([{
            'name': 'cp3', 'mode': 'checkpoint', 'tool': 'w', 'args_pattern': 'x',
            'prompt': '长' * 2001}])
    with pytest.raises(ValueError, match='timing'):
        agent_ledger.validate_checks([{
            'name': 'cp4', 'mode': 'checkpoint', 'tool': 'w', 'args_pattern': 'x',
            'prompt': 'p', 'timing': 'mid'}])
    with pytest.raises(ValueError, match='max_checks'):
        agent_ledger.validate_checks([{
            'name': 'cp5', 'mode': 'checkpoint', 'tool': 'w', 'args_pattern': 'x',
            'prompt': 'p', 'max_checks': 0}])
    with pytest.raises(ValueError, match='assert_spec.args_pattern'):
        agent_ledger.validate_checks([{
            'name': 'cp6', 'mode': 'checkpoint', 'tool': 'w', 'args_pattern': 'x',
            'prompt': 'p',
            'assert_spec': {'tool': 'read', 'args_pattern': '[bad'}}])
    with pytest.raises(ValueError, match='只支持 tool'):
        agent_ledger.validate_checks([{
            'name': 'cp7', 'mode': 'checkpoint', 'check_type': 'file',
            'tool': 'file', 'prompt': 'p',
            'effect_spec': {'path': 'a.txt'}}])


def test_check_applies_to_child_conditions():
    from ai.batch.ledger import check_applies_to_child as applies
    assert applies({}, 0, 'a.txt') is True                      # 无条件 → 全部生效
    check = {'apply_to': {'batch_seq': [0, 2]}}
    assert applies(check, 0, 'a.txt') is True
    assert applies(check, 1, 'a.txt') is False
    check = {'apply_to': {'input_file_glob': 'report-*.docx'}}
    assert applies(check, 0, 'batch-staging/x/report-3.docx') is True
    assert applies(check, 0, 'batch-staging/x/other.docx') is False


def test_gate_failure_message_lists_missing_items():
    msg = agent_ledger.gate_failure_message({
        'status': 'failed',
        'results': [
            {'name': '克隆仓库', 'tool': 'bash', 'args_pattern': 'git clone',
             'min_count': 1, 'evidence': 0, 'status': 'failed'},
            {'name': '读知识库', 'tool': 'read', 'args_pattern': 'a.md',
             'min_count': 1, 'evidence': 2, 'status': 'passed'},
        ]})
    assert msg.startswith('action_gate: ')
    assert '克隆仓库' in msg and '命中 0/1' in msg
    assert '读知识库' not in msg


# ---------------------------------------------------------------------------
# 真实库集成:落账 / 登记 / 门禁 / dry-run
# ---------------------------------------------------------------------------

@pytest.fixture
def gate_fixture():
    """一个批任务 + 一个子会话(带 oc id)+ 两个子代理;收尾全删。"""
    suffix = uuid.uuid4().hex[:8]
    uid, bid, sid = (f'u-gate-{suffix}', f'b-gate-{suffix}', f's-gate-{suffix}')
    oc_sid = f'oc-gate-{suffix}'
    child1, child2 = f'oc-child1-{suffix}', f'oc-child2-{suffix}'
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, 'gate-' + uid, uid))
            cur.execute("INSERT INTO ai_chat_batches (id,user_id,name,prompt,status,total) "
                        "VALUES (%s,%s,'g','p','running',1)", (bid, uid))
            cur.execute("INSERT INTO ai_chat_sessions "
                        "(id,user_id,status,batch_id,batch_seq,batch_input_file,opencode_session_id) "
                        "VALUES (%s,%s,'running',%s,0,'uploads/a.txt',%s)",
                        (sid, uid, bid, oc_sid))
            for c in (child1, child2):
                cur.execute("INSERT INTO ai_chat_subtasks "
                            "(id, root_session_id, agent, description, status) "
                            "VALUES (%s,%s,'worker','子任务','completed')", (c, sid))
    yield {'uid': uid, 'bid': bid, 'sid': sid, 'oc_sid': oc_sid,
           'child1': child1, 'child2': child2}
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ai_chat_batches WHERE id=%s", (bid,))
            cur.execute("DELETE FROM users WHERE id=%s", (uid,))
        conn.commit()
    # ai_chat_sessions/ai_chat_subtasks 随批任务 FK CASCADE 级联删除;
    # agent_tool_calls.subtask_id 也 CASCADE,期望行按 scope_id 手工清。
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM action_expectations WHERE scope_id=%s", (sid,))
            cur.execute("DELETE FROM agent_tool_calls WHERE root_session_id=%s",
                        (sid,))
        conn.commit()


def _tool_part(pid, tool, command, status='completed'):
    return {'id': pid, 'type': 'tool', 'tool': tool,
            'state': {'status': status, 'input': {'command': command}}}


def test_task_row_duration_backfilled_from_subtask_lifetime(gate_fixture):
    """task（开子代理）行时长兜底（2026-10-12）：OC task part 无 state.time 时
    started_at/duration_ms 落 NULL——record_messages 用子代理生命周期
    （ai_chat_subtasks.created_at→completed_at）回填；非 task 行不受影响。"""
    f = gate_fixture
    created = '2026-10-12T10:00:00+00:00'
    completed = '2026-10-12T10:01:30+00:00'
    with get_db() as conn:
        with conn.cursor() as cur:
            # 子代理行时间窗 90s（gate_fixture 的 child1 已建但无时间，补上）
            cur.execute("UPDATE ai_chat_subtasks SET created_at=%s, completed_at=%s "
                        "WHERE id=%s", (created, completed, f['child1']))
    msgs = [_msg([
        {'id': 'pt-recon', 'type': 'tool', 'tool': 'task',
         'state': {'status': 'completed', 'input': {'description': '委派'},
                   'metadata': {'sessionId': f['child1']}}},          # 无 time
        _tool_part('pb-recon', 'bash', 'echo hi'),                    # 无 time 的普通工具
    ])]
    assert agent_ledger.record_messages(f['oc_sid'], msgs, root_session_id=f['sid'])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT started_at, duration_ms, subtask_id FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='pt-recon'",
                        (f['oc_sid'],))
            started, dur, stid = cur.fetchone()
            print('DBG task row:', started, dur, 'stid=', stid, 'child1=', f['child1'])
            cur.execute("SELECT created_at, completed_at FROM ai_chat_subtasks WHERE id=%s",
                        (f['child1'],))
            print('DBG sub lifetime:', cur.fetchone())
            assert started is not None and dur == 90_000   # 子代理生命周期回填
            cur.execute("SELECT started_at, duration_ms FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='pb-recon'",
                        (f['oc_sid'],))
            assert cur.fetchone() == (None, None)          # 非 task 行不回填


def test_reconcile_task_durations_skips_when_clean(gate_fixture):
    """对账门禁：task 行完备（覆盖全部已登记子代理、无 NULL 字段）→ clean
    短路（不打 OC）；无 OC 会话 → skipped。"""
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET opencode_session_id=%s "
                        "WHERE id=%s", ('oc-recon-x', f['sid']))
            # 完备账本：两个子代理各一行 task（有链接、有时长）
            for pid, child in (('pt-c1', f['child1']), ('pt-c2', f['child2'])):
                cur.execute(
                    "INSERT INTO agent_tool_calls (oc_session_id, root_session_id,"
                    " subtask_id, part_id, tool, args_text, state, occurred_at,"
                    " started_at, duration_ms)"
                    " VALUES (%s,%s,%s,%s,'task','d','completed',NOW(),NOW(),1000)",
                    ('oc-recon-x', f['sid'], child, pid))
    # 完备 → clean，且不触 OC（不 mock client，触发了会炸）
    r = agent_ledger.reconcile_task_durations(f['sid'])
    assert r == {'status': 'clean'}
    # 无会话行 → skipped
    r2 = agent_ledger.reconcile_task_durations('no-such-session')
    assert r2['status'] == 'skipped'


def test_record_messages_backfills_subtask_link_and_duration(gate_fixture):
    """首插时 task part 的 metadata 未到 → subtask_id/duration NULL；后续
    上报带 metadata+time 时 upsert 必须把子会话链接与时长补上——10-12 前
    SET 里没有 subtask_id，行永远挂 NULL，嵌套分解画不出（真批任务复现）。"""
    f = gate_fixture
    pending = {'id': 'p-task-link', 'type': 'tool', 'tool': 'task',
               'state': {'status': 'pending',
                         'input': {'description': '统计行数'}}}
    assert agent_ledger.record_messages(
        f['oc_sid'], [_msg([pending])], root_session_id=f['sid'])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT subtask_id, duration_ms FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='p-task-link'",
                        (f['oc_sid'],))
            assert cur.fetchone() == (None, None)   # 首插确实无链接无时长
    done = {'id': 'p-task-link', 'type': 'tool', 'tool': 'task',
            'state': {'status': 'completed',
                      'input': {'description': '统计行数'},
                      'metadata': {'sessionId': f['child1']},
                      'time': {'start': 1_791_800_000_000,
                               'end': 1_791_800_003_000}}}
    assert agent_ledger.record_messages(
        f['oc_sid'], [_msg([done])], root_session_id=f['sid'])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT subtask_id, duration_ms FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='p-task-link'",
                        (f['oc_sid'],))
            sub, dur = cur.fetchone()
            assert sub == f['child1'] and dur == 3_000


def test_record_messages_drops_unregistered_subtask_link(gate_fixture):
    """metadata.sessionId 指向未登记子会话（发现丢失/历史缺账）：链接降为
    NULL 落行——此前整批 upsert 被 FK 拒绝、时长与参数一起丢
    （存量治愈实测 4 个会话整行写不进）。"""
    f = gate_fixture
    part = {'id': 'p-task-orphan', 'type': 'tool', 'tool': 'task',
            'state': {'status': 'completed', 'input': {'description': 'd'},
                      'metadata': {'sessionId': 'ses-not-registered'},
                      'time': {'start': 1_791_800_000_000,
                               'end': 1_791_800_002_000}}}
    assert agent_ledger.record_messages(
        f['oc_sid'], [_msg([part])], root_session_id=f['sid'])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT subtask_id, duration_ms FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='p-task-orphan'",
                        (f['oc_sid'],))
            sub, dur = cur.fetchone()
            assert sub is None and dur == 2_000


def test_record_state_subtask_use_writes_task_row(gate_fixture):
    """交互路径落账：chat_persist 累积态里的 subtask_use 占位（map_part 对
    tool:'task' 的映射）此前被提取器整类跳过——委派从不落账。现在必须
    落成 task 行：subtask_id=子会话、时长取透传 time。"""
    f = gate_fixture
    state = {
        'parts_by_id': {
            'pt-task-1': {'type': 'subtask_use', 'subtaskId': f['child1'],
                          'agent': 'worker', 'description': '统计行数',
                          'status': 'completed',
                          'time': {'start': 1_791_800_000_000,
                                   'end': 1_791_800_004_000}},
        },
        'subtasks': {},
    }
    assert agent_ledger.record_state(f['sid'], f['oc_sid'], state)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tool, subtask_id, duration_ms FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='pt-task-1'",
                        (f['oc_sid'],))
            tool, sub, dur = cur.fetchone()
            assert tool == 'task' and sub == f['child1'] and dur == 4_000


def test_reconcile_snaps_occurred_at_for_late_recorded_rows(gate_fixture):
    """对账补建/迟到落账的行：occurred_at=落账时刻，落在历史 attempt 窗口
    （occurred_at 夹窗）之外——性能分解整体看不到它们。对账必须把「执行与
    落库偏差 >5 分钟」的行贴回 started_at（10-12 治愈实测：用户会话的
    task 行落在窗口外，性能分解仍看不到委派）。"""
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            # 两天前开始执行、一小时前才落账（老批次完成时才写/对账补建形态）
            cur.execute(
                "INSERT INTO agent_tool_calls (oc_session_id, root_session_id,"
                " subtask_id, part_id, tool, args_text, state, occurred_at,"
                " started_at, duration_ms) VALUES"
                " (%s, %s, %s, 'p-task-old', 'task', 'd',"
                "  'completed', NOW() - interval '1 hour',"
                "  NOW() - interval '2 hours', 60_000)",
                (f['oc_sid'], f['sid'], f['child1']))
    r = agent_ledger.reconcile_task_durations(
        f['sid'], oc_client=_FakeReconcileClient(f['oc_sid'], f['child1']))
    assert r['status'] == 'ok'
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT occurred_at, started_at FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='p-task-old'",
                        (f['oc_sid'],))
            occurred, started = cur.fetchone()
            assert occurred is not None and started is not None
            assert abs((occurred - started).total_seconds()) < 300   # 贴回执行时刻


class _FakeReconcileClient:
    """重放对账的 OC 桩：根会话给一条 task part（metadata+time 齐全），
    子会话给一条带时间的 assistant 消息（meta 回填源）。"""

    def __init__(self, root_sid, child_sid):
        self.root_sid, self.child_sid = root_sid, child_sid

    def get_messages(self, oc_sid, directory=''):
        if oc_sid == self.root_sid:
            return [{'info': {'id': 'm-root', 'role': 'assistant'}, 'parts': [
                {'id': 'p-task-r', 'type': 'tool', 'tool': 'task',
                 'state': {'status': 'completed',
                           'input': {'description': '委派'},
                           'metadata': {'sessionId': self.child_sid},
                           'time': {'start': 1_791_800_000_000,
                                    'end': 1_791_800_005_000}}}]}]
        if oc_sid == self.child_sid:
            return [{'info': {'id': f'{self.child_sid}:m1', 'role': 'assistant',
                              'time': {'created': 1_791_800_001_000,
                                       'completed': 1_791_800_008_500},
                              'tokens': {'input': 10, 'output': 2},
                              'cost': 0.0}, 'parts': []}]
        return []


def test_reconcile_pulls_when_delegation_rows_missing(gate_fixture):
    """会话有子代理却一条 task 行都没有（交互路径曾整类漏账）：门禁不得
    按 clean 短路——必须重放补齐，并回填子代理消息 meta（嵌套分解窗口）。"""
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET opencode_session_id=%s "
                        "WHERE id=%s", ('oc-recon-pull', f['sid']))
            # 交互形状的聚合行（meta 空）——对账后应被回填
            cur.execute(
                "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content) "
                "VALUES (%s, %s, 'assistant', '[]'::jsonb)",
                (f'{f["child1"]}:a', f['child1']))
    r = agent_ledger.reconcile_task_durations(
        f['sid'], oc_client=_FakeReconcileClient('oc-recon-pull', f['child1']))
    assert r['status'] == 'ok' and r['remainingNull'] == 0
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT subtask_id, started_at, duration_ms "
                        "FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='p-task-r'",
                        ('oc-recon-pull',))
            sub, started, dur = cur.fetchone()
            assert sub == f['child1'] and started is not None and dur == 5_000
            cur.execute("SELECT meta FROM ai_chat_subtask_messages "
                        "WHERE id=%s", (f'{f["child1"]}:a',))
            meta = cur.fetchone()[0]
            assert meta and meta.get('durationMs') == 7_500
            assert meta.get('startedAt')


def test_record_messages_idempotent_and_state_transition(gate_fixture):
    f = gate_fixture
    msgs = [_msg([_tool_part('p1', 'bash', 'git clone https://x/y.git',
                             status='pending')])]
    assert agent_ledger.record_messages(f['oc_sid'], msgs,
                                        root_session_id=f['sid'])
    # 同 part 状态跃迁 → 更新而非新增
    msgs2 = [_msg([_tool_part('p1', 'bash', 'git clone https://x/y.git')])]
    assert agent_ledger.record_messages(f['oc_sid'], msgs2,
                                        root_session_id=f['sid'])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM agent_tool_calls "
                        "WHERE oc_session_id=%s", (f['oc_sid'],))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT state FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND part_id='p1'", (f['oc_sid'],))
            assert cur.fetchone()[0] == 'completed'


def test_gate_tree_scope_passes_on_subagent_action(gate_fixture):
    """期望登记在子会话,动作发生在子代理(tree 作用域)→ 门禁放行。"""
    f = gate_fixture
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '克隆仓库', 'tool': 'bash', 'args_pattern': 'git clone\\s+\\S*x/y'},
    ])
    # 动作由 child1(子代理)执行,根会话自己没有任何 bash 调用
    assert agent_ledger.record_messages(
        f['oc_sid'], [_msg([_tool_part('r1', 'read', 'path=docs/a.md')])],
        root_session_id=f['sid'])
    assert agent_ledger.record_messages(
        f['child1'], [_msg([_tool_part('c1', 'bash',
                                       'git clone https://github.com/acme/x/y.git')])],
        root_session_id=f['sid'], subtask_id=f['child1'])
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'passed'
    assert res['results'][0]['evidence'] == 1


def test_gate_fails_when_action_missing(gate_fixture):
    f = gate_fixture
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '克隆仓库', 'tool': 'bash', 'args_pattern': 'git clone\\s+\\S*acme/y'},
        {'name': '执行对账脚本', 'tool': 'bash',
         'args_pattern': 'scripts/reconcile\\.py', 'min_count': 1},
    ])
    # 只有 git clone 且指向别的仓库;state=error 的不算到位
    agent_ledger.record_messages(
        f['oc_sid'], [_msg([
            _tool_part('r1', 'bash', 'git clone https://github.com/other/x.git'),
            _tool_part('r2', 'bash', 'python scripts/reconcile.py', status='error'),
        ])], root_session_id=f['sid'])
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'failed'
    assert [r['name'] for r in res['results'] if r['status'] == 'failed'] == \
        ['克隆仓库', '执行对账脚本']
    msg = agent_ledger.gate_failure_message(res)
    assert msg.startswith('action_gate: ')
    assert '克隆仓库' in msg


def test_gate_passed_when_no_expectations(gate_fixture):
    res = agent_ledger.check_session_gate(gate_fixture['sid'])
    assert res == {'status': 'passed', 'results': []}


def test_batch_gate_ignores_mcp_self_registered(gate_fixture):
    """批子会话忽略 source='mcp' 的期望（2026-11-03）。

    register_action_check 已默认下架且批子会话永久禁用；这条 SQL 过滤兜底
    存量行与尚未重启的旧 MCP 进程写入的行——它们不得再把批任务判失败。
    """
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO action_expectations "
                "(scope_type, scope_id, name, tool, args_pattern, source, last_status) "
                "VALUES ('tree',%s,'模型自加','bash','never-run','mcp','pending')",
                (f['sid'],))
        conn.commit()
    # 只有 mcp 行 → 批任务视为无期望（passed）
    assert agent_ledger.check_session_gate(f['sid']) == {
        'status': 'passed', 'results': []}
    # 普通批侧期望仍正常核对，不是一刀切忽略
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '必须读知识库', 'tool': 'read', 'args_pattern': r'k\.md'},
    ])
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'failed'
    assert [r['name'] for r in res['results']] == ['必须读知识库']


def test_gate_session_scope_ignores_subagent(gate_fixture):
    f = gate_fixture
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '根会话自己克隆', 'tool': 'bash', 'args_pattern': 'git clone',
         'scope': 'session'},
    ])
    agent_ledger.record_messages(
        f['child1'], [_msg([_tool_part('c1', 'bash', 'git clone x')])],
        root_session_id=f['sid'], subtask_id=f['child1'])
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'failed'
    assert res['results'][0]['evidence'] == 0


def test_gate_reregistration_is_idempotent(gate_fixture):
    f = gate_fixture
    checks = [{'name': '克隆仓库', 'tool': 'bash', 'args_pattern': 'git clone'}]
    agent_ledger.register_session_expectations(f['sid'], checks)
    agent_ledger.register_session_expectations(f['sid'], checks)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM action_expectations WHERE scope_id=%s",
                        (f['sid'],))
            assert cur.fetchone()[0] == 1


def test_dry_run_counts_and_samples(gate_fixture):
    f = gate_fixture
    agent_ledger.record_messages(
        f['child1'], [_msg([_tool_part('c1', 'bash', 'git clone https://x/y.git')])],
        root_session_id=f['sid'], subtask_id=f['child1'])
    out = agent_ledger.count_tree_tool_calls(f['sid'], 'bash', 'git clone')
    assert out['evidence'] == 1
    assert 'git clone' in out['samples'][0]['args']


# ---------------------------------------------------------------------------
# M2 交互态采集(record_state)与 M3 效果断言原语
# ---------------------------------------------------------------------------

def test_record_state_walks_root_and_subtasks(gate_fixture):
    """交互态:root 的 parts_by_id + 每个子代理自己的 parts_by_id 各落一账。"""
    f = gate_fixture
    state = {
        'parts_by_id': {'r1': _tool_part('r1', 'read', 'path=docs/k.md')},
        'subtasks': {
            f['child1']: {'parts_by_id': {'c1': _tool_part('c1', 'bash', 'npm test')}},
        },
    }
    assert agent_ledger.record_state(f['sid'], f['oc_sid'], state)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM agent_tool_calls WHERE root_session_id=%s",
                        (f['sid'],))
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT COUNT(*) FROM agent_tool_calls "
                        "WHERE oc_session_id=%s AND subtask_id=%s",
                        (f['child1'], f['child1']))
            assert cur.fetchone()[0] == 1


def test_file_effect_check_counts_workspace_glob(gate_fixture, tmp_path):
    """file 原语:会话工作区内 glob 命中 → passed;缺失 → failed。"""
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET workspace_path=%s WHERE id=%s",
                        (str(tmp_path), f['sid']))
        conn.commit()
    (tmp_path / 'outputs').mkdir()
    (tmp_path / 'outputs' / 'summary.xlsx').write_text('x', encoding='utf-8')
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '产出汇总表', 'check_type': 'file',
         'effect_spec': {'path': 'outputs/*.xlsx'}},
    ])
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'passed'
    assert res['results'][0]['evidence'] == 1
    # 删掉产物 → failed
    (tmp_path / 'outputs' / 'summary.xlsx').unlink()
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'failed'


def test_db_record_effect_check(gate_fixture):
    """db_record 原语:dynamic_data 按集合+Mongo 过滤命中 → passed。"""
    f = gate_fixture
    col = 'gate-test-' + f['sid'][:8]
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO dynamic_data (id, collection, data) "
                        "VALUES (%s, %s, %s)",
                        ('dd-' + f['sid'][:8], col, '{"status": "done"}'))
        conn.commit()
    try:
        agent_ledger.register_session_expectations(f['sid'], [
            {'name': '回写扫描结果', 'check_type': 'db_record',
             'effect_spec': {'collection': col, 'filter': {'status': 'done'}}},
        ])
        res = agent_ledger.check_session_gate(f['sid'])
        assert res['status'] == 'passed'
        assert res['results'][0]['evidence'] == 1
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM dynamic_data WHERE collection=%s", (col,))
            conn.commit()


def test_validate_checks_rejects_bad_effect_path():
    with pytest.raises(ValueError, match='相对路径'):
        agent_ledger.validate_checks([
            {'name': 'x', 'check_type': 'file',
             'effect_spec': {'path': '../../etc/passwd'}}])


def test_finalize_interactive_turn_records_and_checks(gate_fixture):
    f = gate_fixture
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '执行对账脚本', 'tool': 'bash',
         'args_pattern': 'scripts/reconcile\\.py'},
    ])
    state = {'parts_by_id': {
        'r1': _tool_part('r1', 'bash', 'python scripts/reconcile.py'),
    }, 'subtasks': {}}
    gate = agent_ledger.finalize_interactive_turn(f['sid'], f['oc_sid'], state)
    assert gate['status'] == 'passed'
    assert gate['results'][0]['evidence'] == 1


def test_wait_subtasks_drained_polls_until_converged(gate_fixture, monkeypatch):
    """有 running 子代理时轮询等待,收敛后返回 True。"""
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_subtasks SET status='running' "
                        "WHERE id=%s", (f['child1'],))
    conn.commit()
    calls = {'n': 0}

    def flip_when_polled(seconds):
        calls['n'] += 1
        if calls['n'] >= 1:  # 第一次 sleep 后把子代理翻转为已完成
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE ai_chat_subtasks SET status='completed' "
                                "WHERE id=%s", (f['child1'],))
            conn.commit()

    monkeypatch.setattr('ai.batch.ledger.record.time.sleep', flip_when_polled)
    assert agent_ledger.wait_subtasks_drained(f['sid'], timeout_sec=10,
                                              poll_sec=0.01) is True


def test_wait_subtasks_drained_times_out(gate_fixture, monkeypatch):
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_subtasks SET status='running' "
                        "WHERE id=%s", (f['child2'],))
    conn.commit()
    monkeypatch.setattr('ai.batch.ledger.record.time.sleep', lambda s: None)
    assert agent_ledger.wait_subtasks_drained(f['sid'], timeout_sec=0) is False


# ---------------------------------------------------------------------------
# M1.5 提炼器(LLM mock,不发真实请求)
# ---------------------------------------------------------------------------

def _patch_llm(monkeypatch, content):
    from ai.gate import action_check_extractor as ex
    class _Resp:
        status_code = 200
        def json(self):
            return {'choices': [{'message': {'content': content}}]}
    monkeypatch.setattr(ex, 'get_ai_settings', lambda: {
        'enabled': True, 'apiKey': 'k', 'endpoint': 'http://x',
        'model': 'm', 'timeout': 5, 'maxTokens': 1024})
    monkeypatch.setattr(ex, 'get_http_session', lambda: type('S', (), {
        'post': staticmethod(lambda *a, **k: _Resp())})())


def test_extractor_parses_fenced_array(monkeypatch):
    content = '```json\n[{"name": "克隆目标仓库", "tool": "bash", "args_pattern": "git clone\\\\s+\\\\S*y"}]\n```'
    _patch_llm(monkeypatch, content)
    checks = action_check_extractor.extract_action_checks('克隆 acme/y 并跑测试')
    assert checks[0]['name'] == '克隆目标仓库'
    assert checks[0]['min_count'] == 1


def test_extractor_rejects_invalid_regex(monkeypatch):
    _patch_llm(monkeypatch, '[{"name": "x", "tool": "bash", "args_pattern": "([bad"}]')
    with pytest.raises(ValueError):
        action_check_extractor.extract_action_checks('task')


def test_extractor_requires_ai_enabled(monkeypatch):
    monkeypatch.setattr(action_check_extractor, 'get_ai_settings', lambda: {
        'enabled': False, 'apiKey': '', 'endpoint': '', 'model': '',
        'timeout': 5, 'maxTokens': 1024})
    with pytest.raises(RuntimeError, match='未启用'):
        action_check_extractor.extract_action_checks('task')


def test_gate_subagent_filter_only_counts_target_agent(gate_fixture):
    """subagents 定向:只有指定子代理的动作参与核对,不相关子代理不误报。"""
    f = gate_fixture
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_subtasks SET agent='general' WHERE id=%s",
                        (f['child1'],))
            cur.execute("UPDATE ai_chat_subtasks SET agent='explore' WHERE id=%s",
                        (f['child2'],))
    conn.commit()
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': 'general 读取输入文件', 'tool': 'read',
         'args_pattern': 'one\.txt', 'subagents': ['general']},
    ])
    # explore 读同文件 + general 没读 → 不满足(general 未参与)
    assert agent_ledger.record_messages(
        f['child2'], [_msg([_tool_part('c2', 'read', 'path=x/one.txt')])],
        root_session_id=f['sid'], subtask_id=f['child2'], agent_name='explore')
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'failed'
    assert res['results'][0]['evidence'] == 0
    # general 也读了 → 满足
    assert agent_ledger.record_messages(
        f['child1'], [_msg([_tool_part('c1', 'read', 'path=x/one.txt')])],
        root_session_id=f['sid'], subtask_id=f['child1'], agent_name='general')
    res = agent_ledger.check_session_gate(f['sid'])
    assert res['status'] == 'passed'
    assert res['results'][0]['evidence'] == 1


def test_record_messages_stores_agent_name(gate_fixture):
    f = gate_fixture
    agent_ledger.record_messages(
        f['child1'], [_msg([_tool_part('c1', 'bash', 'ls')])],
        root_session_id=f['sid'], subtask_id=f['child1'], agent_name='general')
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT agent FROM agent_tool_calls WHERE oc_session_id=%s",
                        (f['child1'],))
            assert cur.fetchone()[0] == 'general'


def test_sync_batch_expectations_replaces_running_keeps_terminal(gate_fixture):
    """编辑批任务门禁后同步:running 子任务替换为新期望;
    已完成子任务的历史核对结果保持原样(审计不重写)。"""
    f = gate_fixture
    sid2 = f['sid'] + '-done'
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO ai_chat_sessions "
                        "(id,user_id,status,batch_id,batch_seq,batch_input_file) "
                        "VALUES (%s,%s,'completed',%s,1,'x.txt')", (sid2, f['uid'], f['bid']))
            cur.execute("INSERT INTO action_expectations "
                        "(scope_type,scope_id,name,tool,args_pattern,source,last_status) "
                        "VALUES ('session',%s,'老检查','bash','old','batch','failed')", (sid2,))
        conn.commit()
    try:
        agent_ledger.register_session_expectations(f['sid'], [
            {'name': '旧期望', 'tool': 'bash', 'args_pattern': 'old\.sh'}])
        n = agent_ledger.sync_batch_expectations(f['bid'], [
            {'name': '新期望', 'tool': 'read', 'args_pattern': 'new\.md'}])
        assert n == 1  # 仅 running 子任务被同步
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM action_expectations "
                            "WHERE scope_id=%s AND source='batch'", (f['sid'],))
                assert [r[0] for r in cur.fetchall()] == ['新期望']
                cur.execute("SELECT name, last_status FROM action_expectations "
                            "WHERE scope_id=%s", (sid2,))
                old = cur.fetchone()
                assert old[0] == '老检查' and old[1] == 'failed'
    finally:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM action_expectations WHERE scope_id=%s", (sid2,))
            conn.commit()


def test_gate_retry_batch_flag_overrides_env(gate_fixture, monkeypatch):
    """批级 gate_retry 开关优先于全局 env:批开启时即使 env=0 也会修正一次;
    批显式关闭时即使 env 开启也不修正。"""
    import os
    from ai.batch.engine import BatchWorker
    f = gate_fixture
    monkeypatch.setenv('AI_BATCH_GATE_RETRY', '0')
    # 给 running 子任务补 oc 会话与期望
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET opencode_session_id=%s "
                        "WHERE id=%s", (f['oc_sid'], f['sid']))
    conn.commit()
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '读输入文件', 'tool': 'read', 'args_pattern': 'one\.txt'}])
    gate = {'status': 'failed', 'results': [
        {'name': '读输入文件', 'tool': 'read', 'args_pattern': 'one\.txt',
         'evidence': 0, 'min_count': 1, 'status': 'failed'}]}

    w = BatchWorker()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_batches SET gate_retry=TRUE WHERE id=%s", (f['bid'],))
    conn.commit()
    assert w._maybe_gate_retry(f['sid'], gate, batch_id=f['bid']) is True
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, continue_prompt FROM ai_chat_sessions WHERE id=%s",
                        (f['sid'],))
            st, prompt = cur.fetchone()
    assert st == 'pending' and 'action_gate' in prompt

    # 预算(1)已用掉 → 第二次不再修正
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET status='running' WHERE id=%s", (f['sid'],))
    conn.commit()
    assert w._maybe_gate_retry(f['sid'], gate, batch_id=f['bid']) is False


def test_gate_retry_batch_flag_off_blocks_env(gate_fixture, monkeypatch):
    import os
    from ai.batch.engine import BatchWorker
    f = gate_fixture
    monkeypatch.setenv('AI_BATCH_GATE_RETRY', '3')
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_batches SET gate_retry=FALSE "
                        "WHERE id=%s", (f['bid'],))
            cur.execute("UPDATE ai_chat_sessions SET batch_id=%s, status='running' "
                        "WHERE id=%s", (f['sid'], f['bid']))
    conn.commit()
    gate = {'status': 'failed', 'results': [
        {'name': 'x', 'tool': 'read', 'args_pattern': 'a',
         'evidence': 0, 'min_count': 1, 'status': 'failed'}]}
    w = BatchWorker()
    assert w._maybe_gate_retry(f['sid'], gate, batch_id=f['bid']) is False


# ---------------------------------------------------------------------------
# verifier 类型（判官核对，设计 docs/design/ai/AI动作门禁verifier判官核对设计.md §5）
# ---------------------------------------------------------------------------

def test_validate_verifier_check_ok():
    from ai.batch.ledger import validate_checks
    checks = validate_checks([{'name': '结论含标记', 'check_type': 'verifier',
                               'rubric': '最终回复必须包含 DONE-MARK'}])
    c = checks[0]
    assert c['check_type'] == 'verifier'
    assert c['tool'] == 'verifier' and c['args_pattern'] == ''
    assert c['effect_spec'] == {'rubric': '最终回复必须包含 DONE-MARK'}
    assert c['min_count'] == 1 and c['scope'] == 'tree'


def test_validate_verifier_rejects_tool_fields():
    from ai.batch.ledger import validate_checks
    base = {'name': 'x', 'check_type': 'verifier', 'rubric': 'r'}
    with pytest.raises(ValueError, match='tool'):
        validate_checks([dict(base, tool='bash')])
    with pytest.raises(ValueError, match='args_pattern'):
        validate_checks([dict(base, args_pattern='git.*')])
    with pytest.raises(ValueError, match='min_count'):
        validate_checks([dict(base, min_count=2)])


def test_validate_verifier_requires_rubric():
    from ai.batch.ledger import validate_checks
    with pytest.raises(ValueError, match='rubric'):
        validate_checks([{'name': 'x', 'check_type': 'verifier'}])
    with pytest.raises(ValueError, match='rubric'):
        validate_checks([{'name': 'x', 'check_type': 'verifier', 'rubric': 'x' * 2001}])


def test_validate_verifier_roundtrip_idempotent():
    """登记路径幂等：创建时归一化的形状（tool='verifier' 哨兵、rubric 在
    effect_spec 里）再次进 validate_checks 必须原样通过——派发登记会对
    落库形状再校验，不幂等会让所有经 API 创建的 verifier 批任务登记失败。"""
    from ai.batch.ledger import validate_checks
    first = validate_checks([{'name': '结论含标记', 'check_type': 'verifier',
                              'rubric': '回复包含 MARK'}])
    again = validate_checks(first)
    assert again == first


def test_validate_verifier_malformed_effect_spec_is_400():
    """effect_spec 非字典真值必须 ValueError（路由转 400），不能 AttributeError（500）。"""
    from ai.batch.ledger import validate_checks
    with pytest.raises(ValueError, match='rubric'):
        validate_checks([{'name': 'x', 'check_type': 'verifier', 'effect_spec': 'oops'}])


@pytest.fixture
def user_id(db_conn):
    """一次性用户;收尾连带清掉其会话/批任务/期望行。
    本文件的 gate_fixture 自建自清,不用它;verifier 门禁用例复用。"""
    uid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s, %s, 'x', %s, 'developer')",
            (uid, f'gate-u-{uid[:8]}', f'Gate User {uid[:8]}'),
        )
    db_conn.commit()
    yield uid
    with db_conn.cursor() as cur:
        # 期望行无 FK,按本用户会话的 scope_id 先清,再级联删会话/批任务/用户
        cur.execute(
            "DELETE FROM action_expectations WHERE scope_id IN "
            "(SELECT id FROM ai_chat_sessions WHERE user_id = %s)", (uid,))
        cur.execute("DELETE FROM ai_chat_sessions WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM ai_chat_batches WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


def _seed_gate_session(db_conn, user_id, *, oc_sid):
    """最小种子：批 + running 子会话（自清理由本文件的 user fixture 负责的
    用例直接调用；本 helper 供 verifier/gate 相关用例复用）。返回 sid。"""
    import uuid as _uuid
    from db import get_db
    bid, sid = str(_uuid.uuid4()), str(_uuid.uuid4())
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_chat_batches (id, user_id, name, prompt, total) "
                "VALUES (%s, %s, 'gate', 'p', 1)", (bid, user_id))
            cur.execute(
                "INSERT INTO ai_chat_sessions (id, user_id, status, batch_id, "
                "  batch_seq, opencode_session_id, session_token) "
                "VALUES (%s, %s, 'running', %s, 0, %s, %s)",
                (sid, user_id, bid, oc_sid, f'tok-{sid[:12]}'))
    return sid


def test_gate_check_skips_verifier_expectations(db_conn, user_id):
    """verifier 期望不参与证据匹配——否则 args_text ~ '' 恒真、verifier 行
    被误判成 tool 核对。它的核对由引擎钩子（ai/batch/verifier）负责。"""
    from ai.batch.ledger import register_session_expectations, check_session_gate
    from db import get_db
    sid = _seed_gate_session(db_conn, user_id, oc_sid='oc-vskip')
    n = register_session_expectations(
        sid, [{'name': '语义达标', 'check_type': 'verifier', 'rubric': '回复包含 MARK'}],
        get_db=get_db)
    assert n == 1
    gate = check_session_gate(sid, ledger_healthy=True, get_db=get_db)
    assert gate['results'] == []                      # 跳过：不出 result、不报错
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT last_status FROM action_expectations WHERE scope_id=%s", (sid,))
            assert cur.fetchone()[0] == 'pending'          # 核对权在引擎钩子


def test_expectation_desc_and_failure_message_for_verifier():
    from ai.batch.ledger import _expectation_desc, gate_failure_message
    row = {'name': '结论含标记', 'kind': 'verifier', 'check_type': 'verifier',
           'status': 'failed', 'reasons': ['缺少 DONE-MARK', '证据不足'],
           'evidence': '', 'min_count': 1}
    assert '判官核对' in _expectation_desc(row)
    msg = gate_failure_message({'results': [row]})
    assert msg.startswith('action_gate: ')
    assert '结论含标记(判官未通过: 缺少 DONE-MARK; 证据不足)' in msg


def test_interactive_ledger_records_mapped_parts_from_apply_event(gate_fixture):
    """回归（2026-10-05 S0 能力压测发现）：交互累积态 parts_by_id 存的是
    map_part 映射后的 'tool_use' 形状（apply_event 统一映射；映射值无 'id'
    字段，part id 只在 dict key 上）。修复前 extract_from_parts 只认原始
    'tool' 形状 → 交互路径账本恒 0 行、工具型门禁恒 failed。本用例走真实
    累积路径（new_state → apply_event → finalize）锁死生产形状。"""
    f = gate_fixture
    from ai.sessions.chat_persist import new_state, apply_event
    agent_ledger.register_session_expectations(f['sid'], [
        {'name': '执行对账脚本', 'tool': 'bash',
         'args_pattern': 'scripts/reconcile\\.py'},
    ])
    oc = f['oc_sid']
    state = new_state()
    apply_event(state, {'event': 'message.updated',
                        'data': {'type': 'message.updated',
                                 'properties': {'sessionID': oc,
                                                'info': {'id': 'm1',
                                                         'role': 'assistant',
                                                         'time': {'created': 1}}}}}, oc)
    apply_event(state, {'event': 'message.part.updated',
                        'data': {'type': 'message.part.updated',
                                 'properties': {'sessionID': oc,
                                                'part': {'id': 'm1-tool0',
                                                         'messageID': 'm1',
                                                         'type': 'tool',
                                                         'tool': 'bash',
                                                         'state': {'status': 'completed',
                                                                   'input': {'command': 'python scripts/reconcile.py'},
                                                                   'output': 'ok'}}}}}, oc)
    apply_event(state, {'event': 'session.idle',
                        'data': {'type': 'session.idle',
                                 'properties': {'sessionID': oc}}}, oc)
    gate = agent_ledger.finalize_interactive_turn(f['sid'], oc, state)
    assert gate['status'] == 'passed', gate
    assert gate['results'][0]['evidence'] == 1


def test_gate_checkpoint_policy_schema(db_conn):
    """checkpoint 承载列 / gate_policies 表 / 批引用列就绪（迁移双注册护栏）。"""
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'action_expectations' "
            "  AND column_name IN ('prompt','timing','max_checks',"
            "                      'fired_count','assert_spec')")
        assert {r[0] for r in cur.fetchall()} == {
            'prompt', 'timing', 'max_checks', 'fired_count', 'assert_spec'}
        cur.execute("SELECT to_regclass('gate_policies')")
        assert cur.fetchone()[0] is not None
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'ai_chat_batches' "
            "  AND column_name = 'gate_policy_id'")
        assert cur.fetchone() is not None


# ---------------------------------------------------------------------------
# Task 4: pre_check_tool 的 checkpoint 预算注入（deny 优先 + agent 定向）
# ---------------------------------------------------------------------------

@pytest.fixture
def cp_scope(db_conn):
    """登记一条 checkpoint(before) 规则到临时 scope，收尾删除。"""
    scope = f'sess_cp_{uuid.uuid4().hex[:8]}'
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO action_expectations (scope_type, scope_id, name, tool,"
            " args_pattern, require_state, min_count, source, check_type, mode,"
            " timing, max_checks, fired_count, prompt)"
            " VALUES ('tree', %s, '写前读知识库', 'write', 'outputs/report',"
            " 'completed', 1, 'batch', 'tool', 'checkpoint', 'before', 2, 0,"
            " '请先读取知识库 docs/kb/ 再写入')", (scope,))
    db_conn.commit()
    yield scope
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM action_expectations WHERE scope_id = %s", (scope,))
    db_conn.commit()


class TestPreCheckCheckpoint:
    def test_budget_consume_then_exhaust_then_allow(self, db_conn, cp_scope):
        r1 = agent_ledger.pre_check_tool(cp_scope, 'write', 'outputs/report.md')
        # 注入 = 规则提示词 + 重发契约（2026-11-28），原提示词必须保留
        assert r1['allow'] is False
        assert r1['rules'] == 1
        assert '请先读取知识库 docs/kb/ 再写入' in r1['reason']
        r2 = agent_ledger.pre_check_tool(cp_scope, 'write', 'outputs/report.md')
        assert r2['allow'] is False          # 预算 2：第二次仍注入
        r3 = agent_ledger.pre_check_tool(cp_scope, 'write', 'outputs/report.md')
        assert r3 == {'allow': True, 'rules': 1}   # 预算耗尽 → 放行

    def test_non_matching_tool_untouched(self, db_conn, cp_scope):
        # 非命中工具不耗预算；rules 是**全会话**规则总数（pre+checkpoint(before)
        # 不限工具）——插件按 sessionID 缓存 rules=0，按工具计数会让首调的
        # 无规则工具（如先 read 输入）把整个会话缓存成"无规则"，跨工具误短路
        # write 的 checkpoint 注入（Task 13 E2E 实测复现后修正口径）。
        r = agent_ledger.pre_check_tool(cp_scope, 'bash', 'outputs/report')
        assert r == {'allow': True, 'rules': 1}
        with db_conn.cursor() as cur:
            cur.execute("SELECT fired_count FROM action_expectations "
                        "WHERE scope_id=%s", (cp_scope,))
            assert cur.fetchone()[0] == 0     # 未命中不耗预算

    def test_deny_wins_over_checkpoint(self, db_conn, cp_scope):
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO action_expectations (scope_type, scope_id, name,"
                " tool, args_pattern, require_state, min_count, source,"
                " check_type, mode)"
                " VALUES ('tree', %s, '禁删', 'write', 'secrets', 'completed',"
                " 1, 'batch', 'tool', 'pre')", (cp_scope,))
        db_conn.commit()
        r = agent_ledger.pre_check_tool(cp_scope, 'write', 'secrets.txt')
        assert r['allow'] is False and '拦截' in r['reason']

    def test_subagents_directed_injection(self, db_conn):
        """名单内子代理动作注入；名单外子代理/根会话动作放行且不耗预算。"""
        import psycopg2.extras
        scope = f'sess_cp2_{uuid.uuid4().hex[:8]}'
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO action_expectations (scope_type, scope_id, name,"
                " tool, args_pattern, require_state, min_count, source,"
                " check_type, mode, timing, max_checks, fired_count, prompt,"
                " subagents)"
                " VALUES ('tree', %s, '定向检查', 'write', 'r', 'completed', 1,"
                " 'batch', 'tool', 'checkpoint', 'before', 5, 0, '先读知识库',"
                " %s)", (scope, psycopg2.extras.Json(['分析师'])))
        db_conn.commit()
        try:
            assert agent_ledger.pre_check_tool(
                scope, 'write', 'r', agent_name='执行器')['allow'] is True
            assert agent_ledger.pre_check_tool(
                scope, 'write', 'r', agent_name=None)['allow'] is True
            hit = agent_ledger.pre_check_tool(
                scope, 'write', 'r', agent_name='分析师')
            assert hit['allow'] is False and '先读知识库' in hit['reason']
        finally:
            with db_conn.cursor() as cur:
                cur.execute("DELETE FROM action_expectations WHERE scope_id=%s",
                            (scope,))
            db_conn.commit()


# ---------------------------------------------------------------------------
# 2026-11-28: checkpoint(before) 重发契约 + assert_spec 预评估（智能放行）
#   打断后系统不重放原调用（设计如此），此前注入只有规则提示词——模型做完
#   检查直接收尾就把原调用丢了。修复：① 注入附「重新发起原调用」契约；
#   ② assert_spec 预评估，账本前置已达成 → 放行不打断不耗预算（重发必过）。
# ---------------------------------------------------------------------------

@pytest.fixture
def cp_assert_scope(db_conn):
    """带 assert_spec 的 checkpoint(before) 规则 + 真实会话映射（users/
    ai_chat_sessions），返回 (scope, uid, oc_sid)，收尾清理。"""
    suffix = uuid.uuid4().hex[:8]
    scope = f'sess_cpa2_{suffix}'
    uid = f'u-cpa2-{suffix}'
    oc_sid = f'oc-cpa2-{suffix}'
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name,"
            " role) VALUES (%s, %s, 'x', %s, 'developer')",
            (uid, f'gate-cpa2-{suffix}', f'Gate CPA2 {suffix}'))
        cur.execute(
            "INSERT INTO ai_chat_sessions (id, user_id, status,"
            " opencode_session_id, workspace_path)"
            " VALUES (%s, %s, 'completed', %s, '/tmp/cpa2')",
            (scope, uid, oc_sid))
        cur.execute(
            "INSERT INTO action_expectations (scope_type, scope_id, name,"
            " tool, args_pattern, require_state, min_count, source,"
            " check_type, mode, timing, max_checks, fired_count, prompt,"
            " assert_spec)"
            " VALUES ('tree', %s, '写前读知识库', 'write', 'outputs/report',"
            " 'completed', 1, 'batch', 'tool', 'checkpoint', 'before', 2, 0,"
            " '请先读取知识库 docs/kb/ 再写入', %s)",
            (scope, '{"tool":"read","args_pattern":"docs/kb/","min_count":1}'))
    db_conn.commit()
    yield scope, uid, oc_sid
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM agent_tool_calls WHERE root_session_id=%s",
                    (scope,))
        cur.execute("DELETE FROM ai_chat_sessions WHERE id=%s", (scope,))
        cur.execute("DELETE FROM action_expectations WHERE scope_id=%s",
                    (scope,))
        cur.execute("DELETE FROM users WHERE id=%s", (uid,))
    db_conn.commit()


def _seed_read_hit(db_conn, oc_sid, scope):
    """账本播一条已完成的 read（assert_spec 的前置证据）。"""
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_tool_calls (oc_session_id, root_session_id,"
            " part_id, tool, args_text, state, occurred_at)"
            " VALUES (%s, %s, 'p-read', 'read', 'docs/kb/a.md',"
            " 'completed', NOW())", (oc_sid, scope))
    db_conn.commit()


class TestCheckpointResume:
    def test_reason_carries_resume_contract(self, db_conn, cp_scope):
        """注入 = 规则提示词 + 重发契约（工具名 + 参数摘要 + 不得收尾）。"""
        r = agent_ledger.pre_check_tool(cp_scope, 'write', 'outputs/report.md')
        assert r['allow'] is False
        assert '请先读取知识库 docs/kb/ 再写入' in r['reason']   # 原提示词保留
        assert '重新发起' in r['reason'] and 'write' in r['reason']
        assert 'outputs/report.md' in r['reason']               # 参数摘要

    def test_reason_args_clipped(self, db_conn, cp_scope):
        """超长参数摘要截断带 …(+N) 标记，reason 不被 args 撑爆。"""
        big = 'outputs/report.md ' + 'x' * 3000
        r = agent_ledger.pre_check_tool(cp_scope, 'write', big)
        assert r['allow'] is False
        assert f'…(+{len(big) - 600})' in r['reason']
        assert len(r['reason']) < 1500

    def test_assert_satisfied_allows_without_budget(self, db_conn,
                                                    cp_assert_scope):
        """智能放行：assert_spec 前置已在账本 → allow 不耗预算（重发必过）。"""
        scope, _uid, oc_sid = cp_assert_scope
        _seed_read_hit(db_conn, oc_sid, scope)
        r = agent_ledger.pre_check_tool(scope, 'write', 'outputs/report.md')
        assert r == {'allow': True, 'rules': 1}
        with db_conn.cursor() as cur:
            cur.execute("SELECT fired_count FROM action_expectations "
                        "WHERE scope_id=%s", (scope,))
            assert cur.fetchone()[0] == 0          # 未耗预算

    def test_assert_unsatisfied_blocks_and_consumes(self, db_conn,
                                                    cp_assert_scope,
                                                    monkeypatch):
        """未达标照常拦+注入（带契约），预算内第二次仍拦，耗尽后放行。

        活体同步在此打桩掉：单测环境没有 OC 运行时，同步必须无副作用地
        放弃（探针 S1 已实证真实链路的同步路径）。"""
        monkeypatch.setattr(agent_ledger.record, '_sync_ledger_from_oc',
                            lambda *a, **k: None)
        scope, _uid, _oc = cp_assert_scope
        r1 = agent_ledger.pre_check_tool(scope, 'write', 'outputs/report.md')
        assert r1['allow'] is False and '重新发起' in r1['reason']
        r2 = agent_ledger.pre_check_tool(scope, 'write', 'outputs/report.md')
        assert r2['allow'] is False                # 预算 2
        r3 = agent_ledger.pre_check_tool(scope, 'write', 'outputs/report.md')
        assert r3 == {'allow': True, 'rules': 1}   # 预算耗尽
        with db_conn.cursor() as cur:
            cur.execute("SELECT fired_count FROM action_expectations "
                        "WHERE scope_id=%s", (scope,))
            assert cur.fetchone()[0] == 2

    def test_assert_satisfied_via_live_sync(self, db_conn, cp_assert_scope,
                                            monkeypatch):
        """账本滞后竞态修复：账本未达标 → 活体同步（拉 OC 消息过同一提取器
        落账）→ 重数达标 → 放行不耗预算。探针 S1 实锤：模型补做 read 后立刻
        重发，worker 轮询还没落账，只查库会把已达标误判成未达标再拦一次。"""
        scope, _uid, oc_sid = cp_assert_scope

        def fake_sync(_sid, _oc, _ws, _ids):
            # 模拟 _sync_ledger_from_oc 的效果：活体消息经提取器落账
            _seed_read_hit(db_conn, oc_sid, scope)

        monkeypatch.setattr(agent_ledger.record, '_sync_ledger_from_oc', fake_sync)
        r = agent_ledger.pre_check_tool(scope, 'write', 'outputs/report.md')
        assert r == {'allow': True, 'rules': 1}
        with db_conn.cursor() as cur:
            cur.execute("SELECT fired_count FROM action_expectations "
                        "WHERE scope_id=%s", (scope,))
            assert cur.fetchone()[0] == 0          # 放行未耗预算

    def test_assert_satisfied_overrides_exhausted_budget(self, db_conn,
                                                         cp_assert_scope,
                                                         monkeypatch):
        """先拦一次（未达标），模型补做后重发 → 即使预算耗尽也放行。"""
        monkeypatch.setattr(agent_ledger.record, '_sync_ledger_from_oc',
                            lambda *a, **k: None)
        scope, _uid, oc_sid = cp_assert_scope
        assert agent_ledger.pre_check_tool(
            scope, 'write', 'outputs/report.md')['allow'] is False  # fired=1/2
        _seed_read_hit(db_conn, oc_sid, scope)
        r2 = agent_ledger.pre_check_tool(scope, 'write', 'outputs/report.md')
        assert r2['allow'] is True                 # 达标放行（本行未耗预算）
        with db_conn.cursor() as cur:
            cur.execute("SELECT fired_count FROM action_expectations "
                        "WHERE scope_id=%s", (scope,))
            assert cur.fetchone()[0] == 1

    def test_no_oc_mapping_falls_back_to_block(self, db_conn):
        """无会话映射（评估不了）→ 回退必拦注入，不误放行。"""
        scope = f'sess_cpnomap_{uuid.uuid4().hex[:8]}'
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO action_expectations (scope_type, scope_id, name,"
                " tool, args_pattern, require_state, min_count, source,"
                " check_type, mode, timing, max_checks, fired_count, prompt,"
                " assert_spec)"
                " VALUES ('tree', %s, '无映射', 'write', 'r', 'completed', 1,"
                " 'batch', 'tool', 'checkpoint', 'before', 1, 0, '先读', %s)",
                (scope, '{"tool":"read","args_pattern":"kb","min_count":1}'))
        db_conn.commit()
        try:
            r = agent_ledger.pre_check_tool(scope, 'write', 'r')
            assert r['allow'] is False and '重新发起' in r['reason']
        finally:
            with db_conn.cursor() as cur:
                cur.execute("DELETE FROM action_expectations WHERE scope_id=%s",
                            (scope,))
            db_conn.commit()


# ---------------------------------------------------------------------------
# Task 5: post_check_tool 的 checkpoint 预算注入（after 时机，工具调用后）
# ---------------------------------------------------------------------------

@pytest.fixture
def cp_after_scope(db_conn):
    """登记一条 checkpoint(after) 规则到临时 scope，收尾删除。"""
    scope = f'sess_cpa_{uuid.uuid4().hex[:8]}'
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO action_expectations (scope_type, scope_id, name, tool,"
            " args_pattern, require_state, min_count, source, check_type, mode,"
            " timing, max_checks, fired_count, prompt)"
            " VALUES ('tree', %s, '写后查结论', 'write', 'outputs/report',"
            " 'completed', 1, 'batch', 'tool', 'checkpoint', 'after', 1, 0,"
            " '请确认文件包含结论段，缺失请立即补写')", (scope,))
    db_conn.commit()
    yield scope
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM action_expectations WHERE scope_id = %s", (scope,))
    db_conn.commit()


class TestPostCheck:
    def test_after_inject_budget_and_exhaust(self, db_conn, cp_after_scope):
        r = agent_ledger.post_check_tool(cp_after_scope, 'write', 'outputs/report.md')
        assert r == {'inject': True, 'prompt': '请确认文件包含结论段，缺失请立即补写',
                     'rules': 1}
        r2 = agent_ledger.post_check_tool(cp_after_scope, 'write', 'outputs/report.md')
        assert r2 == {'inject': False, 'rules': 1}   # 预算耗尽
        with db_conn.cursor() as cur:
            cur.execute("SELECT fired_count FROM action_expectations "
                        "WHERE scope_id=%s", (cp_after_scope,))
            assert cur.fetchone()[0] == 1

    def test_before_rows_not_matched_by_after(self, db_conn, cp_scope):
        assert agent_ledger.post_check_tool(cp_scope, 'write', 'outputs/report') \
            == {'inject': False, 'rules': 0}

    def test_post_check_endpoint_auth_and_flow(self, db_conn, cp_after_scope,
                                               monkeypatch):
        """端点：token 鉴权 403 / 缺参 inject=false / 正常注入（scope 映射）。"""
        import db as db_module
        db_module.pool = None
        for mod_name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if getattr(mod, 'get_db', None) is not None and (
                    mod_name.startswith('routes.') or mod_name.startswith('utils.') or mod_name.startswith('ai.batch.engine') or mod_name.startswith('ai.batch.repo')
                    or mod_name == 'auth'):
                try:
                    mod.get_db = db_module.get_db
                except (AttributeError, TypeError):
                    pass
        from app import app
        app.config['TESTING'] = True
        client = app.test_client()
        monkeypatch.setattr('routes.ai_gate_internal.MCP_INTERNAL_TOKEN',
                            'test-token')
        tok = 'test-token'
        assert client.post('/ai/gate/internal/post-check',
                           json={'sessionId': cp_after_scope}).status_code == 403
        r = client.post('/ai/gate/internal/post-check',
                        headers={'X-Internal-Token': tok},
                        json={'sessionId': cp_after_scope})
        assert r.status_code == 200
        assert r.get_json()['inject'] is False        # 缺 tool
        r2 = client.post('/ai/gate/internal/post-check',
                         headers={'X-Internal-Token': tok},
                         json={'sessionId': cp_after_scope,
                               'tool': 'write', 'argsText': 'outputs/report.md'})
        body = r2.get_json()
        assert body['inject'] is True and '结论段' in body['prompt']


def test_plugin_js_has_after_hook_and_postcheck():
    """插件含 after 钩子与 post-check 调用（探针结论=append_result 非阻断追加）。

    Task 1 探针（task-1-report.md）：after 里 throw 会把工具结果摧毁成
    status=error/result=null，被否；注入目标是 output.output（工具结果文本）
    非阻断追加。after 的 input 直接含 args（{tool, sessionID, callID, args}），
    无需 before 钩子暂存——断言 _lastArgsByCall 不存在，防止暂存方案回潮。"""
    from ai.skills.skillopt import PLUGIN_JS
    assert 'tool.execute.after' in PLUGIN_JS
    assert 'gate/internal/post-check' in PLUGIN_JS
    assert 'BAIZE_GATE_POSTCHECK_URL' in PLUGIN_JS
    assert 'inject' in PLUGIN_JS and 'prompt' in PLUGIN_JS
    assert '_lastArgsByCall' not in PLUGIN_JS
    # 日志行必须带时间戳（2026-11-03）：serve stdio 原样落 oc-serve.log
    assert 'new Date().toISOString()' in PLUGIN_JS
    assert '${_ts()} gate DENY' in PLUGIN_JS
    # 连接失败必须带目标 URL 与错误码（不能只留一句 Unable to connect）；DENY
    # 行要带触发拦截的入参摘要（截断带 …(+N) 标记）
    assert 'url=${GATE_URL' in PLUGIN_JS and '${_err(e)}' in PLUGIN_JS
    assert 'url=${GATE_POST_URL' in PLUGIN_JS
    assert 'args=[${_argsSummary(output && output.args)}]' in PLUGIN_JS


# ---------------------------------------------------------------------------
# Task 6: 终态兜底——check_session_gate 核对 checkpoint assert_spec
# ---------------------------------------------------------------------------

class TestCheckpointTerminalAssert:
    def test_assert_spec_counts_ledger_hits(self, db_conn):
        """assert_spec：账本命中 ≥ min_count → passed；不满足 → failed。"""
        suffix = uuid.uuid4().hex[:8]
        scope = f'sess_ta_{suffix}'
        uid = f'u-ta-{suffix}'
        oc_sid = f'oc-ta-{suffix}'
        with db_conn.cursor() as cur:
            # users 行兜 FK；id 带 suffix 防并行/重跑冲突（本文件通行做法）
            cur.execute(
                "INSERT INTO users (id, username, password_hash, display_name,"
                " role) VALUES (%s, %s, 'x', %s, 'developer')",
                (uid, f'gate-ta-{suffix}', f'Gate TA {suffix}'))
            cur.execute(
                "INSERT INTO ai_chat_sessions (id, user_id, status,"
                " opencode_session_id, workspace_path)"
                " VALUES (%s, %s, 'completed', %s, '/tmp/ta')",
                (scope, uid, oc_sid))
            cur.execute(
                "INSERT INTO action_expectations (scope_type, scope_id, name,"
                " tool, args_pattern, require_state, min_count, source,"
                " check_type, mode, timing, max_checks, fired_count, prompt,"
                " assert_spec)"
                " VALUES ('tree', %s, '写前读知识库', 'write', 'r', 'completed',"
                " 1, 'batch', 'tool', 'checkpoint', 'before', 3, 1, '先读',"
                " %s)", (scope, '{"tool":"read","args_pattern":"docs/kb/",'
                                '"min_count":1}'))
            cur.execute(
                "INSERT INTO agent_tool_calls (oc_session_id, root_session_id,"
                " part_id, tool, args_text, state, occurred_at)"
                " VALUES (%s, %s, 'p1', 'read', 'docs/kb/a.md',"
                " 'completed', NOW())", (oc_sid, scope))
        db_conn.commit()
        try:
            gate = agent_ledger.check_session_gate(scope)
            assert gate['status'] == 'passed'
            assert gate['results'][0]['mode'] == 'checkpoint'
            # 撤掉证据 → failed；gate_failure_message 渲染过程检查明细
            with db_conn.cursor() as cur:
                cur.execute("DELETE FROM agent_tool_calls"
                            " WHERE oc_session_id=%s AND part_id='p1'", (oc_sid,))
            db_conn.commit()
            gate2 = agent_ledger.check_session_gate(scope)
            assert gate2['status'] == 'failed'
            msg = agent_ledger.gate_failure_message(gate2)
            assert '写前读知识库' in msg and 'read' in msg
            # 无 assert 的纯提醒行不参与终态
            with db_conn.cursor() as cur:
                cur.execute("UPDATE action_expectations SET assert_spec = NULL "
                            "WHERE scope_id=%s", (scope,))
            db_conn.commit()
            assert agent_ledger.check_session_gate(scope)['status'] == 'passed'
        finally:
            with db_conn.cursor() as cur:
                cur.execute("DELETE FROM agent_tool_calls WHERE root_session_id=%s",
                            (scope,))
                cur.execute("DELETE FROM ai_chat_sessions WHERE id=%s", (scope,))
                cur.execute("DELETE FROM action_expectations WHERE scope_id=%s",
                            (scope,))
                cur.execute("DELETE FROM users WHERE id=%s", (uid,))
            db_conn.commit()


# ---------------------------------------------------------------------------
# Task 7: 登记重置——重新登记（重试/修正轮）把 checkpoint 预算归零
# ---------------------------------------------------------------------------

def test_register_resets_fired_count(db_conn, cp_scope):
    """重新登记（重试/修正轮）预算重置：fired_count 归零。"""
    with db_conn.cursor() as cur:
        cur.execute("UPDATE action_expectations SET fired_count = 2 "
                    "WHERE scope_id=%s", (cp_scope,))
    db_conn.commit()
    agent_ledger.register_session_expectations(cp_scope, [{
        'name': '写前读知识库', 'mode': 'checkpoint', 'tool': 'write',
        'args_pattern': 'outputs/report', 'prompt': '请先读取知识库 docs/kb/ 再写入',
        'max_checks': 2, 'timing': 'before', 'scope': 'tree'}])
    with db_conn.cursor() as cur:
        cur.execute("SELECT fired_count FROM action_expectations "
                    "WHERE scope_id=%s", (cp_scope,))
        assert cur.fetchone()[0] == 0
