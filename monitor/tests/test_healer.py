import secrets
import sys
import time
from types import SimpleNamespace

from monitor import healer as healer_mod
from monitor.healer import AutoHealer, parse_helper_output


def _cfg(tmp_path, **overrides):
    stack = SimpleNamespace(openapi_split=True, backend_watchdog_enabled=False,
                            db_password=secrets.token_hex(8))
    base = dict(
        deploy_root=str(tmp_path),
        token='T' * 32,
        deploy_enabled=True,
        autoheal_enabled=True,
        autoheal_missing_threshold=3,
        autoheal_cooldown_sec=30.0,
        autoheal_max_backoff_sec=300.0,
        autoheal_stable_sec=60.0,
        autoheal_action_timeout_sec=120.0,
        stack=stack,
    )
    stack_overrides = overrides.pop('stack', None)
    base.update(overrides)
    if stack_overrides:
        stack = SimpleNamespace(**{**vars(stack), **stack_overrides})
        base['stack'] = stack
    return SimpleNamespace(**base)


def _snap(**statuses):
    roles = {
        'proxy': {'status': 'running'},
        'backend': {'status': 'running'},
        'openapi': {'status': 'running'},
        'mcp': {'status': 'running'},
        'opencode': {'status': 'running'},
        'suggest-editor': {'status': 'running'},
        'postgres': {'status': 'running'},
    }
    for role, status in statuses.items():
        roles[role] = {'status': status}
    return {'processes': {'roles': roles}}


class _Deploy:
    def __init__(self, exc=None):
        self.calls = 0
        self.exc = exc

    def start(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return {'ok': True}


class _Runner:
    def __init__(self, result=None, exc=None):
        self.calls = []
        self.result = result if result is not None else {'ok': True, 'message': 'started'}
        self.exc = exc

    def __call__(self, role, timeout):
        self.calls.append((role, timeout))
        if self.exc is not None:
            raise self.exc
        return dict(self.result)


def _wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _wait_done(healer, role):
    assert _wait_until(lambda: not healer.snapshot()['roles'][role]['inProgress'])
    return healer.snapshot()['roles'][role]


def test_missing_threshold_and_running_resets_streak(tmp_path):
    runner = _Runner()
    h = AutoHealer(_cfg(tmp_path), deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    missing = _snap(mcp='missing')
    h.evaluate(missing, now=100.0)
    h.evaluate(missing, now=101.0)
    assert runner.calls == []
    assert h.snapshot()['roles']['mcp']['missingStreak'] == 2
    h.evaluate(_snap(), now=102.0)
    assert h.snapshot()['roles']['mcp']['missingStreak'] == 0
    h.evaluate(missing, now=103.0)
    h.evaluate(missing, now=104.0)
    assert runner.calls == []
    h.evaluate(missing, now=105.0)
    assert runner.calls == [('mcp', 120.0)]
    role = _wait_done(h, 'mcp')
    assert role['lastResult'] == 'ok' and role['lastSuccessAt'] == 100000


def test_proxy_missing_runs_stack_start_and_suppresses_other_roles(tmp_path):
    deploy = _Deploy()
    runner = _Runner()
    h = AutoHealer(_cfg(tmp_path), deploy=deploy, runner=runner, now_fn=lambda: 100.0)
    snap = _snap(proxy='missing', backend='missing', openapi='missing',
                 mcp='missing', opencode='missing')
    for i in range(3):
        h.evaluate(snap, now=100.0 + i)
    assert deploy.calls == 1
    assert runner.calls == []
    role = _wait_done(h, 'proxy')
    assert role['lastResult'] == 'ok'
    assert role['lastMessage'] == '已触发 start.sh 整栈启动'
    view = h.snapshot()
    for other in ('backend', 'openapi', 'mcp', 'opencode'):
        assert view['roles'][other]['missingStreak'] == 0
        assert view['roles'][other]['note'] == 'proxy 缺失，等待整栈恢复'


def test_in_progress_prevents_duplicate_triggers(tmp_path):
    import threading

    gate = threading.Event()
    calls = []

    def slow_runner(role, timeout):
        calls.append(role)
        gate.wait(2.0)
        return {'ok': True, 'message': 'done'}

    cfg = _cfg(tmp_path, autoheal_missing_threshold=1)
    h = AutoHealer(cfg, deploy=_Deploy(), runner=slow_runner, now_fn=lambda: 100.0)
    missing = _snap(mcp='missing')
    h.evaluate(missing, now=100.0)
    h.evaluate(missing, now=101.0)
    h.evaluate(missing, now=102.0)
    assert h.snapshot()['roles']['mcp']['inProgress'] is True
    assert calls == ['mcp']
    gate.set()
    role = _wait_done(h, 'mcp')
    assert role['lastResult'] == 'ok'


def test_backend_skipped_when_proxy_watchdog_enabled(tmp_path):
    runner = _Runner()
    cfg = _cfg(tmp_path, stack={'backend_watchdog_enabled': True})
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    snap = _snap(backend='missing')
    for i in range(4):
        h.evaluate(snap, now=100.0 + i)
    assert runner.calls == []
    assert h.snapshot()['roles']['backend']['note'] == '由 proxy 后端看门狗接管'
    h.update_config(_cfg(tmp_path, stack={'backend_watchdog_enabled': False}))
    for i in range(3):
        h.evaluate(snap, now=200.0 + i)
    assert runner.calls == [('backend', 120.0)]


def test_openapi_only_healed_when_split_enabled(tmp_path):
    runner = _Runner()
    cfg = _cfg(tmp_path, stack={'openapi_split': False})
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    snap = _snap(openapi='missing')
    for i in range(4):
        h.evaluate(snap, now=100.0 + i)
    assert runner.calls == []
    assert h.snapshot()['roles']['openapi']['note'] == 'OPENAPI_SPLIT=0（未启用）'
    h.update_config(_cfg(tmp_path, stack={'openapi_split': True}))
    for i in range(3):
        h.evaluate(snap, now=200.0 + i)
    assert runner.calls == [('openapi', 120.0)]


def test_non_healable_roles_never_trigger_actions(tmp_path):
    deploy = _Deploy()
    runner = _Runner()
    h = AutoHealer(_cfg(tmp_path, autoheal_missing_threshold=1),
                   deploy=deploy, runner=runner, now_fn=lambda: 100.0)
    snap = _snap(**{'suggest-editor': 'missing', 'postgres': 'missing'})
    for i in range(5):
        h.evaluate(snap, now=100.0 + i)
    assert deploy.calls == 0 and runner.calls == []
    view = h.snapshot()['roles']
    assert view['suggest-editor']['healable'] is False
    assert view['suggest-editor']['note'] == '由 proxy reconcile 自动重启'
    assert view['postgres']['healable'] is False
    assert view['postgres']['note'] == '外部服务，不自动重启'


def test_autoheal_roles_restriction(tmp_path):
    runner = _Runner()
    cfg = _cfg(tmp_path, autoheal_missing_threshold=1, autoheal_roles=('mcp',))
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    snap = _snap(mcp='missing', opencode='missing')
    for i in range(3):
        h.evaluate(snap, now=100.0 + i)
    assert runner.calls == [('mcp', 120.0)]
    view = h.snapshot()
    assert view['roles']['opencode']['note'] == '未包含在 AUTOHEAL_ROLES'
    assert view['roles']['mcp']['note'] == ''


def test_proxy_excluded_does_not_suppress_other_active_roles(tmp_path):
    runner = _Runner()
    cfg = _cfg(tmp_path, autoheal_missing_threshold=1, autoheal_roles=('mcp',))
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    snap = _snap(proxy='missing', mcp='missing')
    h.evaluate(snap, now=100.0)
    assert runner.calls == [('mcp', 120.0)]
    assert h.snapshot()['roles']['mcp']['note'] == ''


def test_failure_backoff_and_cooldown_after_success(tmp_path):
    clock = [0.0]
    runner = _Runner(result={'ok': False, 'message': 'boom'})
    cfg = _cfg(tmp_path, autoheal_missing_threshold=1, autoheal_cooldown_sec=10.0,
               autoheal_max_backoff_sec=25.0)
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: clock[0])
    missing = _snap(opencode='missing')

    h.evaluate(missing, now=0.0)
    role = _wait_done(h, 'opencode')
    assert role['lastResult'] == 'failed'
    assert role['consecutiveFailures'] == 1
    assert role['nextAttemptAt'] == 10000  # 10s backoff
    assert role['lastMessage'] == 'boom'

    h.evaluate(missing, now=5.0)
    assert len(runner.calls) == 1
    clock[0] = 10.0
    h.evaluate(missing, now=10.0)
    assert len(runner.calls) == 2
    role = _wait_done(h, 'opencode')
    assert role['consecutiveFailures'] == 2
    assert role['nextAttemptAt'] == 30000  # 20s backoff

    # 第 3 次封顶 25s
    clock[0] = 30.0
    h.evaluate(missing, now=30.0)
    assert len(runner.calls) == 3
    role = _wait_done(h, 'opencode')
    assert role['consecutiveFailures'] == 3
    assert role['nextAttemptAt'] == 55000

    # 成功后再挂：受 cooldown 10s 约束
    clock[0] = 55.0
    runner.result = {'ok': True, 'message': 'kicked'}
    h.evaluate(missing, now=55.0)
    assert len(runner.calls) == 4
    role = _wait_done(h, 'opencode')
    assert role['lastResult'] == 'ok'
    assert role['consecutiveFailures'] == 0
    assert role['nextAttemptAt'] == 65000


def test_stable_running_resets_failures_and_backoff(tmp_path):
    clock = [0.0]
    runner = _Runner(result={'ok': False, 'message': 'boom'})
    cfg = _cfg(tmp_path, autoheal_missing_threshold=1, autoheal_cooldown_sec=10.0,
               autoheal_stable_sec=5.0)
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: clock[0])
    missing = _snap(opencode='missing')
    h.evaluate(missing, now=0.0)
    _wait_done(h, 'opencode')
    assert h.snapshot()['roles']['opencode']['consecutiveFailures'] == 1
    h.evaluate(_snap(), now=1.0)
    h.evaluate(_snap(), now=6.0)
    role = h.snapshot()['roles']['opencode']
    assert role['consecutiveFailures'] == 0
    assert role['nextAttemptAt'] is None


def test_skipped_result_does_not_count_failure(tmp_path):
    runner = _Runner(result={'ok': False, 'skipped': True, 'message': 'busy'})
    cfg = _cfg(tmp_path, autoheal_missing_threshold=1, autoheal_cooldown_sec=30.0)
    h = AutoHealer(cfg, deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    missing = _snap(mcp='missing')
    h.evaluate(missing, now=100.0)
    role = _wait_done(h, 'mcp')
    assert role['lastResult'] == 'skipped'
    assert role['consecutiveFailures'] == 0
    # busy 只短暂延迟重试（min(cooldown,10)=10s）
    assert role['nextAttemptAt'] == 110000


def test_runner_exception_sanitized_and_recorded(tmp_path):
    cfg = _cfg(tmp_path)
    token = cfg.token

    def boom(role, timeout):
        raise RuntimeError(f'failed with {token}')

    h = AutoHealer(cfg, deploy=_Deploy(), runner=boom, now_fn=lambda: 100.0)
    missing = _snap(mcp='missing')
    for i in range(3):
        h.evaluate(missing, now=100.0 + i)
    role = _wait_done(h, 'mcp')
    assert role['lastResult'] == 'failed'
    assert '[redacted]' in role['lastMessage']
    assert token not in role['lastMessage']


def test_disabled_master_switch_and_deploy_disabled(tmp_path):
    runner = _Runner()
    h = AutoHealer(_cfg(tmp_path, autoheal_enabled=False),
                   deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    assert h.snapshot()['enabled'] is False
    assert h.snapshot()['disabledReason'] == 'AUTOHEAL_ENABLED=0'
    missing = _snap(mcp='missing')
    for i in range(3):
        h.evaluate(missing, now=100.0 + i)
    assert runner.calls == []

    h2 = AutoHealer(_cfg(tmp_path, deploy_enabled=False),
                    deploy=_Deploy(), runner=runner, now_fn=lambda: 100.0)
    assert h2.snapshot()['disabledReason'] == 'DEPLOY_ENABLED=0'


def test_parse_helper_output_reads_marker_line():
    out = 'warning line\nRECOVER_RESULT {"ok": true, "pid": 42}\nextra log\n'
    assert parse_helper_output(out) == {'ok': True, 'pid': 42}
    assert parse_helper_output('no marker') is None
    assert parse_helper_output('RECOVER_RESULT not-json') is None


def test_default_runner_invokes_script_and_parses_result(tmp_path, monkeypatch):
    server_dir = tmp_path / 'server'
    script = server_dir / 'scripts' / 'recover_component.py'
    script.parent.mkdir(parents=True)
    script.write_text('# stub\n', encoding='utf-8')
    captured = {}

    def fake_run(argv, **kwargs):
        captured['argv'] = argv
        captured['kwargs'] = kwargs
        return SimpleNamespace(stdout='noise\nRECOVER_RESULT {"ok": true, "pid": 77}\n',
                               stderr='', returncode=0)

    monkeypatch.setattr(healer_mod.subprocess, 'run', fake_run)
    res = healer_mod._default_runner(server_dir, 'mcp', 42.0)
    assert res == {'ok': True, 'pid': 77}
    assert captured['argv'] == [sys.executable, str(script), 'mcp']
    assert captured['kwargs']['shell'] is False
    assert captured['kwargs']['timeout'] == 42.0

    # 非法角色不发命令
    assert healer_mod._default_runner(server_dir, 'proxy;rm', 10.0)['ok'] is False

    # 超时/无 marker 返回失败
    def raise_timeout(*a, **k):
        raise healer_mod.subprocess.TimeoutExpired(a, k.get('timeout'))

    monkeypatch.setattr(healer_mod.subprocess, 'run', raise_timeout)
    timeout_res = healer_mod._default_runner(server_dir, 'backend', 15.0)
    assert timeout_res['ok'] is False and '超时' in timeout_res['message']

    monkeypatch.setattr(healer_mod.subprocess, 'run',
                        lambda *a, **k: SimpleNamespace(stdout='oops', stderr='traceback',
                                                        returncode=1))
    bad_res = healer_mod._default_runner(server_dir, 'opencode', 15.0)
    assert bad_res['ok'] is False and 'traceback' in bad_res['message']


def test_missing_script_reports_error(tmp_path):
    res = healer_mod._default_runner(tmp_path / 'server', 'mcp', 10.0)
    assert res['ok'] is False and '恢复脚本不存在' in res['message']
