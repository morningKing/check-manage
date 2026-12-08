"""后台子代理（OC 1.19.3 实验能力）的批完成门/对账/开关回归。

核心不变量：
- 父回合 finish=stop 不代表 child 完结：background task part 的 job 未收口时
  不得 completed、不得 ABORT_ON_FINISH；
- 终态回注（合成 user 消息）出现且父会话已回应后，才放行；
- 开关关闭时分支不进入，background_state 零调用；
- serve env 只在开关开启时注入 OC 实验变量。

真实回注/任务 part 形状取自 2026-12-05 OC 1.19.3 真链路探针
（C:\\Users\\admin\\tmp\\oc-bg-probe）。
"""
import os
import sys
import time
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import config
import ai.batch.engine as eng
import ai.opencode.opencode_launch as ol

CHILD = 'ses_bgchild01'
JOB = CHILD


def _text(t):
    return [{'type': 'text', 'text': t}]


def _task_bg(status='completed'):
    return {'type': 'tool_use', 'name': 'task', 'status': status,
            'output_len': 10, 'child_sid': CHILD,
            'background': True, 'job_id': JOB}


def _task_plain(status='completed'):
    return {'type': 'tool_use', 'name': 'task', 'status': status,
            'output_len': 10, 'child_sid': CHILD}


def _msg(mid, *, finished=True, finish='stop', content=None, running_tool=False):
    return {'role': 'assistant', 'id': mid, 'finished': finished,
            'finish': finish, 'running_tool': running_tool,
            'content': content or [], 'error': None}


def _injection(state='completed', job=JOB, desc='B prep'):
    label = 'completed' if state == 'completed' else 'failed'
    return (f'<task id="{job}" state="{state}">\n'
            f'<summary>Background task {label}: {desc}</summary>\n'
            f'<task_result>BG_DONE</task_result>\n</task>')


# ---------------------------------------------------------------------------
# _background_job_state：真实回注 fixture
# ---------------------------------------------------------------------------

def _raw_bg_part(job=JOB, child=CHILD, status='completed', desc='B prep'):
    return {'info': {'role': 'assistant'}, 'parts': [
        {'type': 'tool', 'tool': 'task', 'state': {
            'status': status,
            'metadata': {'background': True, 'jobId': job,
                         'sessionId': child},
            'input': {'description': desc}}},
        {'type': 'text', 'text': 'SPAWNED'}]}


def test_background_state_pending_then_terminal_then_replied():
    raw = [
        {'info': {'role': 'user'}, 'parts': [{'type': 'text', 'text': 'go'}]},
        _raw_bg_part(),
    ]
    st = eng._background_job_state(raw)
    assert set(st['pending']) == {JOB}
    assert st['awaiting_reply'] is False

    raw2 = raw + [{'info': {'role': 'user'},
                   'parts': [{'type': 'text', 'text': _injection()}]}]
    st2 = eng._background_job_state(raw2)
    assert st2['pending'] == {}
    assert st2['awaiting_reply'] is True

    raw3 = raw2 + [{'info': {'role': 'assistant'},
                    'parts': [{'type': 'text', 'text': 'FINAL'}]}]
    st3 = eng._background_job_state(raw3)
    assert st3['pending'] == {}
    assert st3['awaiting_reply'] is False


def test_background_state_error_and_multiple_jobs():
    raw = [
        {'info': {'role': 'assistant'}, 'parts': [
            {'type': 'tool', 'tool': 'task', 'state': {
                'status': 'completed',
                'metadata': {'background': True, 'jobId': 'j1',
                             'sessionId': 's1'}}},
            {'type': 'tool', 'tool': 'task', 'state': {
                'status': 'completed',
                'metadata': {'background': True, 'jobId': 'j2',
                             'sessionId': 's2'}}},
        ]},
        {'info': {'role': 'user'},
         'parts': [{'type': 'text', 'text': _injection('error', 'j1')}]},
    ]
    st = eng._background_job_state(raw)
    assert set(st['pending']) == {'j2'}
    assert st['jobs']['j1']['state'] == 'error'


def test_background_state_ignores_plain_task():
    raw = [{'info': {'role': 'assistant'}, 'parts': [
        {'type': 'tool', 'tool': 'task', 'state': {
            'status': 'completed', 'metadata': {'sessionId': CHILD}}}]}]
    assert eng._background_job_state(raw) == {
        'jobs': {}, 'pending': {}, 'awaiting_reply': False}


def test_background_state_reused_job_after_old_terminal_injection():
    """复用 task_id 续跑：旧 prep 的完成回注不能关闭新起的 continue 实例。"""
    raw = [
        {'info': {'role': 'user'}, 'parts': [{'type': 'text', 'text': 'go'}]},
        _raw_bg_part(desc='B prep'),   # B prep 启动
        {'info': {'role': 'user'},
         'parts': [{'type': 'text', 'text': _injection(desc='B prep')}]},
        _raw_bg_part(desc='B continue'),   # B continue 用同一 job id 启动
    ]
    st = eng._background_job_state(raw)
    assert JOB in st['pending']

    raw2 = raw + [{'info': {'role': 'user'},
                   'parts': [{'type': 'text',
                              'text': _injection(desc='B continue')}]}]
    st2 = eng._background_job_state(raw2)
    assert st2['pending'] == {}


def test_background_state_old_injection_arrives_after_new_instance():
    """真实乱序：父会话先起 B continue，B prep 的完成回注随后才到。

    旧回注 id 与新 job 相同，只能用 summary 里的 description 归属；
    否则新 continue 会被误判成已完成（真实案例的根因）。
    """
    raw = [
        {'info': {'role': 'user'}, 'parts': [{'type': 'text', 'text': 'go'}]},
        _raw_bg_part(desc='B prep'),        # idx1
        _raw_bg_part(desc='B continue'),    # idx2：B prep 回注还没到就续跑
        {'info': {'role': 'user'},
         'parts': [{'type': 'text',
                    'text': _injection(desc='B prep')}]},   # idx3 旧回注晚到
    ]
    assert JOB in eng._background_job_state(raw)['pending']

    raw2 = raw + [{'info': {'role': 'user'},
                   'parts': [{'type': 'text',
                              'text': _injection(desc='B continue')}]}]
    assert eng._background_job_state(raw2)['pending'] == {}


def test_background_state_extend_same_job_closed_by_single_injection():
    """extend 追加（同 job 两条 task part）只需一条终态回注即可收口。"""
    raw = [
        {'info': {'role': 'user'}, 'parts': [{'type': 'text', 'text': 'go'}]},
        _raw_bg_part(),
        _raw_bg_part(),
        {'info': {'role': 'user'},
         'parts': [{'type': 'text', 'text': _injection()}]},
    ]
    assert eng._background_job_state(raw)['pending'] == {}


def test_raw_has_open_delegation_background():
    raw = [_raw_bg_part()]
    assert eng._raw_has_open_delegation(raw) is False
    assert eng._raw_has_open_delegation(raw, include_background=True) is True


def test_has_background_marker():
    assert eng._has_background_marker([_msg('m1', content=[_task_bg()])]) is True
    assert eng._has_background_marker([_msg('m1', content=[_task_plain()])]) is False


# ---------------------------------------------------------------------------
# facade：普通 part 形状不变，background part 多两个键
# ---------------------------------------------------------------------------

class _FakeClient:
    def __init__(self, msgs):
        self._msgs = msgs

    def get_messages(self, oc_session_id, directory=''):
        return self._msgs


def _facade(msgs, monkeypatch):
    f = eng._OpenCodeFacade()
    monkeypatch.setattr(f, '_client', lambda *a, **k: _FakeClient(msgs))
    return f


def _raw_tool_part(metadata):
    return [{'info': {'role': 'assistant', 'finish': 'stop',
                      'time': {'created': 1, 'completed': 2}},
             'parts': [{'type': 'tool', 'tool': 'task',
                        'state': {'status': 'completed',
                                  'metadata': metadata}}]}]


def test_facade_background_marker_only_on_background_parts(monkeypatch):
    out = _facade(_raw_tool_part({
        'background': True, 'jobId': JOB, 'sessionId': CHILD}),
        monkeypatch).list_messages('s')
    part = out[-1]['content'][0]
    assert part['background'] is True
    assert part['job_id'] == JOB

    out2 = _facade(_raw_tool_part({'sessionId': CHILD}),
                   monkeypatch).list_messages('s')
    part2 = out2[-1]['content'][0]
    assert set(part2) == {'type', 'name', 'status', 'output_len', 'child_sid'}


# ---------------------------------------------------------------------------
# _await_finished 完成门
# ---------------------------------------------------------------------------

def _mk_worker(monkeypatch, lm_seq, bg_seq, aborted, confirm=1):
    w = eng.BatchWorker()
    w._background_enabled = True
    w.POLL_INTERVAL_SEC = 0.01
    w.PROGRESS_PERSIST_SEC = 999
    w.QUESTION_CHECK_INTERVAL = 999
    w.FINISH_CONFIRM_POLLS = confirm
    calls = {'lm': 0, 'bg': 0}
    fake = MagicMock()

    def lm(oc, directory=''):
        i = min(calls['lm'], len(lm_seq) - 1)
        calls['lm'] += 1
        return list(lm_seq[i])

    def bg(oc, directory=''):
        i = min(calls['bg'], len(bg_seq) - 1)
        calls['bg'] += 1
        return dict(bg_seq[i])

    fake.list_messages.side_effect = lm
    fake.background_state.side_effect = bg
    fake.abort_session.side_effect = lambda oc, directory='': aborted.append(oc)
    monkeypatch.setattr('ai.batch.engine.runner.opencode_client', fake)
    monkeypatch.setattr('ai.batch.engine.subtasks.opencode_client',
                        eng.runner.opencode_client)
    monkeypatch.setattr('ai.batch.engine.worker.opencode_client',
                        eng.runner.opencode_client)
    return w, calls


def test_await_finished_waits_for_background_job(monkeypatch):
    aborted = []
    m1 = _msg('m1', content=[_task_bg()] + _text('SPAWNED'))
    m2 = _msg('m2', content=_text('FINAL:PREP_DONE'))
    lm_seq = [[m1], [m1], [m1], [m1, m2], [m1, m2], [m1, m2]]
    bg_seq = [
        {'jobs': {}, 'pending': {JOB: CHILD}, 'awaiting_reply': False},
        {'jobs': {}, 'pending': {}, 'awaiting_reply': True},
        {'jobs': {}, 'pending': {}, 'awaiting_reply': False},
    ]
    w, calls = _mk_worker(monkeypatch, lm_seq, bg_seq, aborted, confirm=2)
    _, final = w._await_finished(
        'ses_parent', 'child-1', directory='', baseline_ids=None,
        lease_lost=None, batch_id=None)
    assert final['id'] == 'm2'
    assert calls['bg'] >= 3
    assert CHILD not in aborted
    assert 'ses_parent' in aborted


def test_background_wait_timeout_aborts_parent_and_child(monkeypatch):
    aborted = []
    m1 = _msg('m1', content=[_task_bg()])
    w, _ = _mk_worker(monkeypatch, [[m1]], [
        {'jobs': {}, 'pending': {JOB: CHILD}, 'awaiting_reply': False}],
        aborted, confirm=1)
    w.BACKGROUND_WAIT_TIMEOUT_SEC = 0.05
    with pytest.raises(eng._SessionTimeout) as ei:
        w._await_finished('ses_parent', 'child-1', directory='',
                          baseline_ids=None, lease_lost=None, batch_id=None)
    assert ei.value.reason == 'background wait'
    assert set(aborted) == {'ses_parent', CHILD}


def test_background_awaiting_reply_blocks_finish(monkeypatch):
    aborted = []
    m1 = _msg('m1', content=[_task_bg()])
    m2 = _msg('m2', content=_text('FINAL'))
    lm_seq = [[m1], [m1], [m1, m2], [m1, m2]]
    bg_seq = [
        {'jobs': {}, 'pending': {}, 'awaiting_reply': True},
        {'jobs': {}, 'pending': {}, 'awaiting_reply': True},
        {'jobs': {}, 'pending': {}, 'awaiting_reply': False},
    ]
    w, _ = _mk_worker(monkeypatch, lm_seq, bg_seq, aborted, confirm=1)
    _, final = w._await_finished(
        'ses_parent', 'child-1', directory='', baseline_ids=None,
        lease_lost=None, batch_id=None)
    assert final['id'] == 'm2'


def test_flag_off_never_calls_background_state(monkeypatch):
    aborted = []
    m1 = _msg('m1', content=[_task_bg()])
    w, calls = _mk_worker(monkeypatch, [[m1]], [
        {'jobs': {}, 'pending': {JOB: CHILD}, 'awaiting_reply': False}],
        aborted, confirm=1)
    w._background_enabled = False
    _, final = w._await_finished(
        'ses_parent', 'child-1', directory='', baseline_ids=None,
        lease_lost=None, batch_id=None)
    assert final['id'] == 'm1'
    assert calls['bg'] == 0
    assert 'ses_parent' in aborted


def test_finish_guarantee_recheck_raises_background_pending(monkeypatch):
    aborted = []
    m1 = _msg('m1', content=[_task_bg()])
    w, _ = _mk_worker(monkeypatch, [[m1]], [
        {'jobs': {}, 'pending': {JOB: CHILD}, 'awaiting_reply': False}],
        aborted, confirm=1)
    with pytest.raises(eng._BackgroundPending):
        w._finish_with_guarantee(
            'ses_parent', 'child-1', '', [m1], None, None, m1,
            cand_ids=frozenset({'m1'}), lease_lost=None, batch_id=None,
            check_background=True)
    assert aborted == []


def test_abort_background_jobs_targets_parent_and_children(monkeypatch):
    w = eng.BatchWorker()
    aborted = []
    fake = MagicMock()
    fake.abort_session.side_effect = lambda target, directory='': aborted.append(target)
    monkeypatch.setattr('ai.batch.engine.runner.opencode_client', fake)
    monkeypatch.setattr('ai.batch.engine.subtasks.opencode_client',
                        eng.runner.opencode_client)
    monkeypatch.setattr('ai.batch.engine.worker.opencode_client',
                        eng.runner.opencode_client)
    w._abort_background_jobs({'pending': {JOB: CHILD}}, 'ses_parent')
    assert aborted == ['ses_parent', CHILD]


# ---------------------------------------------------------------------------
# 对账探针
# ---------------------------------------------------------------------------

def test_background_probe_alive_uses_child_signature_and_lost_window(monkeypatch):
    w = eng.BatchWorker()
    w.BACKGROUND_LOST_SEC = 0.05
    raw = [{'info': {'role': 'assistant'},
            'parts': [{'type': 'text', 'text': 'x'}]}]
    fake = MagicMock()
    fake.get_messages.return_value = raw
    monkeypatch.setattr('ai.batch.engine.runner.opencode_client', fake)
    monkeypatch.setattr('ai.batch.engine.subtasks.opencode_client',
                        eng.runner.opencode_client)
    monkeypatch.setattr('ai.batch.engine.worker.opencode_client',
                        eng.runner.opencode_client)
    bg = {'pending': {JOB: CHILD}, 'awaiting_reply': False}

    assert w._background_probe_alive('sid', bg, raw) is True
    time.sleep(0.06)
    assert w._background_probe_alive('sid', bg, raw) is False

    fake.get_messages.return_value = raw + [
        {'info': {'role': 'assistant'},
         'parts': [{'type': 'text', 'text': 'yy'}]}]
    assert w._background_probe_alive('sid', bg, raw) is True


# ---------------------------------------------------------------------------
# 开关 / serve env / 复用措辞
# ---------------------------------------------------------------------------

def test_background_subagents_active_combines_flags(monkeypatch):
    monkeypatch.setattr(config, 'AI_BACKGROUND_SUBAGENTS', False)
    monkeypatch.delenv('OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS',
                       raising=False)
    assert config.background_subagents_active() is False
    monkeypatch.setattr(config, 'AI_BACKGROUND_SUBAGENTS', True)
    assert config.background_subagents_active() is True
    monkeypatch.setattr(config, 'AI_BACKGROUND_SUBAGENTS', False)
    monkeypatch.setenv('OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS', '1')
    assert config.background_subagents_active() is True


def test_serve_env_injects_background_flag(monkeypatch):
    monkeypatch.delenv('OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS',
                       raising=False)
    monkeypatch.setenv('AI_BACKGROUND_SUBAGENTS', '1')
    env = ol.serve_env({})
    assert env['OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS'] == 'true'

    monkeypatch.setenv('AI_BACKGROUND_SUBAGENTS', '0')
    env2 = ol.serve_env({})
    assert 'OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS' not in env2

    monkeypatch.setenv('OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS', 'true')
    env3 = ol.serve_env({})
    assert env3['OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS'] == 'true'


def test_reuse_directive_wording_follows_switch(monkeypatch):
    w = eng.BatchWorker()

    class _Cur:
        def execute(self, *a, **k):
            pass

        def fetchall(self):
            return [('agentA', 'ses_1')]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Conn:
        def cursor(self):
            return _Cur()

    class _Ctx:
        def __enter__(self):
            return _Conn()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr('ai.batch.engine.gates.get_db', lambda: _Ctx())

    w._background_enabled = False
    old = w._build_reuse_directive('root', ['agentA'])
    assert '严格串行' in old

    w._background_enabled = True
    new = w._build_reuse_directive('root', ['agentA'])
    assert '同一个 task_id' in new and '排队' in new
