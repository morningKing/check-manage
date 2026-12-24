"""关键进程自动自愈：连续采样发现角色缺失后按角色拉起（独立于 proxy 自身看门狗）。"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from monitor.collectors.processes import ROLE_META
from monitor.deploy import DeployError

logger = logging.getLogger('monitor.healer')

HEALABLE_ROLES = ('proxy', 'backend', 'openapi', 'mcp', 'opencode')
HELPER_ROLES = ('backend', 'openapi', 'mcp', 'opencode')
RECOVER_MARKER = 'RECOVER_RESULT '

DELEGATED_NOTES = {
    'suggest-editor': '由 proxy reconcile 自动重启',
    'postgres': '外部服务，不自动重启',
}
SUPPRESSED_NOTES = {
    'proxy_missing': 'proxy 缺失，等待整栈恢复',
    'proxy_watchdog': '由 proxy 后端看门狗接管',
    'openapi_split_off': 'OPENAPI_SPLIT=0（未启用）',
    'role_disabled': '未包含在 AUTOHEAL_ROLES',
}

_REQUIRED_CFG_FIELDS = {
    'autoheal_enabled': True,
    'autoheal_missing_threshold': 3,
    'autoheal_cooldown_sec': 30.0,
    'autoheal_max_backoff_sec': 300.0,
    'autoheal_stable_sec': 60.0,
    'autoheal_action_timeout_sec': 120.0,
}


def _to_ms(value) -> int | None:
    if isinstance(value, (int, float)):
        return int(float(value) * 1000)
    return None


def parse_helper_output(text: str) -> dict | None:
    """从恢复脚本 stdout 中取最后一行 `RECOVER_RESULT {json}`。"""
    for line in reversed(str(text or '').splitlines()):
        if not line.startswith(RECOVER_MARKER):
            continue
        try:
            data = json.loads(line[len(RECOVER_MARKER):])
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None
    return None


def _default_runner(server_dir: Path, role: str, timeout: float) -> dict:
    if role not in HELPER_ROLES:
        return {'ok': False, 'message': f'不支持的恢复角色: {role}'}
    script = server_dir / 'scripts' / 'recover_component.py'
    if not script.is_file():
        return {'ok': False, 'message': f'恢复脚本不存在: {script}'}
    env = dict(os.environ)
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        proc = subprocess.run(
            [sys.executable, str(script), role],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            cwd=str(server_dir),
            env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0,
            start_new_session=(os.name != 'nt'),
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'message': f'恢复脚本超时（{int(timeout)}s）'}
    except OSError as exc:
        return {'ok': False, 'message': f'无法启动恢复脚本: {exc}'}
    result = parse_helper_output(proc.stdout)
    if result is not None:
        if not result.get('ok') and not result.get('message'):
            err = (proc.stderr or proc.stdout or '').strip()
            result['message'] = err[-240:] if err else f'退出码 {proc.returncode}'
        return result
    err = ((proc.stderr or '') + '\n' + (proc.stdout or '')).strip()
    return {
        'ok': False,
        'message': err[-240:] if err else f'恢复脚本退出码 {proc.returncode}',
    }


def _blank_state() -> dict:
    return {
        'missing_streak': 0,
        'running_since': None,
        'in_progress': False,
        'last_attempt_at': None,
        'last_finished_at': None,
        'last_result': None,
        'last_message': '',
        'last_success_at': None,
        'consecutive_failures': 0,
        'next_attempt_at': None,
        'suppressed': '',
    }


class AutoHealer:
    """关键进程自动自愈状态机。

    只处理「进程缺失」（psutil 角色扫描不到），不做 HTTP 健康检查/卡死检测。
    - 连续 missing_threshold 次采样缺失才触发；
    - 每次动作在后台线程执行，不阻塞采样循环；
    - 失败按 cooldown * 2^(n-1) 退避，封顶 max_backoff；稳定运行 stable_sec 后重置；
    - proxy 缺失时只走整栈 start.sh（proxy 拉起其余进程），其余角色等待；
    - backend 在 proxy 看门狗开启时跳过（交给 proxy 自己重启）；
    - openapi 仅在 OPENAPI_SPLIT=1 时参与自愈。
    """

    def __init__(self, cfg, *, deploy=None, runner=None, now_fn=time.time):
        self.cfg = cfg
        self.deploy = deploy
        self.runner = runner
        self.now = now_fn
        self._lock = threading.Lock()
        self._roles = {role: _blank_state() for role in ROLE_META}

    def update_config(self, cfg) -> None:
        with self._lock:
            self.cfg = cfg

    def _cfg_value(self, name):
        value = getattr(self.cfg, name, None)
        if value is None:
            return _REQUIRED_CFG_FIELDS.get(name)
        return value

    def effect_enabled(self) -> tuple[bool, str]:
        if not bool(self._cfg_value('autoheal_enabled')):
            return False, 'AUTOHEAL_ENABLED=0'
        if not bool(getattr(self.cfg, 'deploy_enabled', True)):
            return False, 'DEPLOY_ENABLED=0'
        return True, ''

    def _active_roles(self, cfg) -> set[str]:
        raw = getattr(cfg, 'autoheal_roles', None)
        if raw is None:
            return set(HEALABLE_ROLES)
        return {str(role) for role in raw if str(role) in HEALABLE_ROLES}

    def _sanitize(self, text: str) -> str:
        out = str(text or '')
        stack = getattr(self.cfg, 'stack', None)
        for secret in (getattr(self.cfg, 'token', ''),
                       getattr(stack, 'db_password', '') if stack is not None else ''):
            if secret and len(str(secret)) >= 4:
                out = out.replace(str(secret), '[redacted]')
        return out[:300]

    # ---- decisions ----
    def evaluate(self, snapshot: dict, now: float | None = None) -> dict:
        now = float(self.now() if now is None else now)
        with self._lock:
            enabled, _reason = self.effect_enabled()
            if not enabled:
                return self._snapshot_locked()
            roles = ((snapshot or {}).get('processes') or {}).get('roles') or {}
            proxy_entry = roles.get('proxy')
            proxy_missing = (isinstance(proxy_entry, dict)
                             and proxy_entry.get('status') != 'running')
            cfg = self.cfg
            stack = getattr(cfg, 'stack', None)
            threshold = max(1, int(self._cfg_value('autoheal_missing_threshold') or 1))
            stable_sec = max(0.0, float(self._cfg_value('autoheal_stable_sec') or 0))
            active_roles = self._active_roles(cfg)
            proxy_will_heal = proxy_missing and 'proxy' in active_roles
            triggered: list[str] = []
            for role in HEALABLE_ROLES:
                st = self._roles[role]
                if role not in active_roles:
                    st['missing_streak'] = 0
                    st['running_since'] = None
                    st['suppressed'] = 'role_disabled'
                    continue
                entry = roles.get(role)
                if not isinstance(entry, dict):
                    st['missing_streak'] = 0
                    st['running_since'] = None
                    st['suppressed'] = ''
                    continue
                running = entry.get('status') == 'running'
                if role != 'proxy' and proxy_will_heal:
                    st['missing_streak'] = 0
                    st['running_since'] = None
                    st['suppressed'] = '' if running else 'proxy_missing'
                    continue
                if running:
                    st['missing_streak'] = 0
                    st['suppressed'] = ''
                    if not isinstance(st.get('running_since'), (int, float)):
                        st['running_since'] = now
                    if now - st['running_since'] >= stable_sec:
                        st['consecutive_failures'] = 0
                        st['next_attempt_at'] = None
                    continue
                st['running_since'] = None
                suppressed = ''
                if role == 'backend' and bool(getattr(stack, 'backend_watchdog_enabled', True)):
                    suppressed = 'proxy_watchdog'
                elif role == 'openapi' and not bool(getattr(stack, 'openapi_split', False)):
                    suppressed = 'openapi_split_off'
                if suppressed:
                    st['missing_streak'] = 0
                    st['suppressed'] = suppressed
                    continue
                st['suppressed'] = ''
                st['missing_streak'] = int(st.get('missing_streak') or 0) + 1
                if st.get('in_progress'):
                    continue
                if st['missing_streak'] < threshold:
                    continue
                next_at = st.get('next_attempt_at')
                if isinstance(next_at, (int, float)) and now < next_at:
                    continue
                triggered.append(role)
            for role in triggered:
                st = self._roles[role]
                st['in_progress'] = True
                st['last_attempt_at'] = now
                st['suppressed'] = ''
                thread = threading.Thread(
                    target=self._run_action, args=(role,), daemon=True,
                    name=f'autoheal-{role}')
                thread.start()
            return self._snapshot_locked()

    # ---- actions ----
    def _recover_proxy(self) -> dict:
        if self.deploy is None:
            return {'ok': False, 'message': '部署管理器不可用'}
        try:
            self.deploy.start()
            return {'ok': True, 'message': '已触发 start.sh 整栈启动'}
        except DeployError as exc:
            if exc.code in ('DEPLOY_BUSY', 'START_RUNNING'):
                return {'ok': False, 'skipped': True, 'message': exc.message}
            return {'ok': False, 'message': f'{exc.message} ({exc.code})'}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'message': f'{type(exc).__name__}: {exc}'}

    def _recover_helper(self, role: str) -> dict:
        timeout = float(self._cfg_value('autoheal_action_timeout_sec') or 120)
        if self.runner is not None:
            result = self.runner(role, timeout)
        else:
            server_dir = Path(self.cfg.deploy_root) / 'server'
            result = _default_runner(server_dir, role, timeout)
        if not isinstance(result, dict):
            return {'ok': False, 'message': '恢复脚本返回非法结果'}
        message = self._sanitize(str(result.get('message') or ''))
        if result.get('ok'):
            if not message:
                message = '进程已在线' if result.get('alreadyRunning') else '已拉起'
            return {'ok': True, 'message': message}
        return {
            'ok': False,
            'skipped': bool(result.get('skipped')),
            'message': message or '恢复失败',
        }

    def _run_action(self, role: str) -> None:
        try:
            if role == 'proxy':
                result = self._recover_proxy()
            else:
                result = self._recover_helper(role)
        except Exception as exc:  # noqa: BLE001 —— 自愈动作失败不能影响采样/后续重试
            result = {'ok': False, 'message': f'{type(exc).__name__}: {exc}'}
        finished = float(self.now())
        ok = bool(result.get('ok'))
        skipped = bool(result.get('skipped'))
        message = self._sanitize(str(result.get('message') or ''))[:300]
        with self._lock:
            st = self._roles[role]
            st['in_progress'] = False
            st['last_finished_at'] = finished
            st['last_message'] = message
            cooldown = max(0.0, float(self._cfg_value('autoheal_cooldown_sec') or 0))
            max_backoff = max(
                cooldown, float(self._cfg_value('autoheal_max_backoff_sec') or 0))
            if skipped:
                st['last_result'] = 'skipped'
                delay = max(1.0, min(cooldown if cooldown > 0 else 5.0, 10.0))
                st['next_attempt_at'] = finished + delay
            elif ok:
                st['last_result'] = 'ok'
                st['consecutive_failures'] = 0
                st['missing_streak'] = 0
                st['last_success_at'] = finished
                st['next_attempt_at'] = finished + cooldown
                logger.info('autoheal ok role=%s message=%s', role, message)
            else:
                st['last_result'] = 'failed'
                st['consecutive_failures'] = int(st.get('consecutive_failures') or 0) + 1
                failures = st['consecutive_failures']
                base = cooldown if cooldown > 0 else 5.0
                delay = min(max_backoff or base, base * (2 ** (failures - 1)))
                st['next_attempt_at'] = finished + delay
                logger.warning('autoheal failed role=%s failures=%s message=%s',
                               role, failures, message)

    # ---- views ----
    def _snapshot_locked(self) -> dict:
        enabled, reason = self.effect_enabled()
        active_roles = self._active_roles(self.cfg)
        roles_view = {}
        for role, label in ROLE_META.items():
            healable = role in HEALABLE_ROLES
            st = self._roles.get(role) or _blank_state()
            suppressed = st.get('suppressed') or ''
            if not healable:
                note = DELEGATED_NOTES.get(role, '')
            elif role not in active_roles:
                note = SUPPRESSED_NOTES['role_disabled']
            elif suppressed:
                note = SUPPRESSED_NOTES.get(suppressed, suppressed)
            else:
                note = ''
            roles_view[role] = {
                'label': label,
                'healable': healable,
                'missingStreak': int(st.get('missing_streak') or 0),
                'inProgress': bool(st.get('in_progress')),
                'lastAttemptAt': _to_ms(st.get('last_attempt_at')),
                'lastFinishedAt': _to_ms(st.get('last_finished_at')),
                'lastSuccessAt': _to_ms(st.get('last_success_at')),
                'nextAttemptAt': _to_ms(st.get('next_attempt_at')),
                'lastResult': st.get('last_result'),
                'lastMessage': st.get('last_message') or '',
                'consecutiveFailures': int(st.get('consecutive_failures') or 0),
                'note': note,
            }
        return {
            'enabled': enabled,
            'disabledReason': reason,
            'missingThreshold': int(self._cfg_value('autoheal_missing_threshold') or 3),
            'cooldownSec': float(self._cfg_value('autoheal_cooldown_sec') or 0),
            'maxBackoffSec': float(self._cfg_value('autoheal_max_backoff_sec') or 0),
            'stableSec': float(self._cfg_value('autoheal_stable_sec') or 0),
            'roles': roles_view,
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()
