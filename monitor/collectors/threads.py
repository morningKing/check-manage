"""线程等待现场采集：后端/OpenAPI/Proxy 的线程栈快照 + 卡死候选追踪。

每个进程暴露只读端点（仅本机回环）：
- 主后端 / OpenAPI: /metrics/threads
- Proxy: /__monitor/threads

监控进程周期拉取快照，按 (线程 ident, stackHash) 跟踪栈多久没变化，得到
waitedSec（等待/停滞时长）与 stuckCandidate（非空闲线程停滞 >= stuck_sec）。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

MAX_THREADS = 512
MAX_FRAMES = 80
IDLE_WAIT_KINDS = frozenset({'idle', 'http_idle', 'stream_wait'})


def targets_for_stack(stack) -> list[tuple[str, str]]:
    targets = [('backend', f'{str(stack.backend_url).rstrip("/")}/metrics/threads')]
    if getattr(stack, 'openapi_split', False):
        host = getattr(stack, 'backend_host', None) or '127.0.0.1'
        targets.append(('openapi', f'http://{host}:{stack.openapi_port}/metrics/threads'))
    targets.append(('proxy', f'http://127.0.0.1:{stack.proxy_port}/__monitor/threads'))
    return targets


def _normalize_threads(raw_threads) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw_threads, list):
        return out
    for item in raw_threads[:MAX_THREADS]:
        if not isinstance(item, dict):
            continue
        frames = []
        raw_frames = item.get('frames')
        if isinstance(raw_frames, list):
            for fr in raw_frames[:MAX_FRAMES]:
                if not isinstance(fr, dict):
                    continue
                frames.append({
                    'file': str(fr.get('file') or ''),
                    'line': int(fr.get('line') or 0),
                    'function': str(fr.get('function') or ''),
                })
        top = item.get('top') if isinstance(item.get('top'), dict) else (frames[0] if frames else None)
        if isinstance(top, dict):
            top = {'file': str(top.get('file') or ''), 'line': int(top.get('line') or 0),
                   'function': str(top.get('function') or '')}
        out.append({
            'ident': item.get('ident'),
            'nativeId': item.get('nativeId'),
            'name': str(item.get('name') or ''),
            'daemon': bool(item.get('daemon')),
            'prefix': str(item.get('prefix') or 'other'),
            'isCaptureThread': bool(item.get('isCaptureThread')),
            'waitKind': str(item.get('waitKind') or 'other'),
            'top': top,
            'frames': frames,
            'frameCount': int(item.get('frameCount') or len(frames)),
            'stackHash': str(item.get('stackHash') or ''),
        })
    return out


def fetch_thread_snapshot(url: str, role: str, timeout: float = 2.0,
                          http_get=None) -> dict:
    """拉取单个进程的线程快照。失败时返回 {'ok': False, 'error': ...}。"""
    get = http_get or requests.get
    t0 = time.perf_counter()
    try:
        resp = get(url, timeout=timeout, headers={'Accept': 'application/json'})
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        status = int(getattr(resp, 'status_code', 0) or 0)
        if status != 200:
            return {'ok': False, 'role': role, 'error': f'HTTP {status}',
                    'latency_ms': latency_ms}
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get('threads'), list):
            return {'ok': False, 'role': role, 'error': '响应缺少 threads 数组',
                    'latency_ms': latency_ms}
        threads = _normalize_threads(data.get('threads'))
        return {
            'ok': True,
            'role': role,
            'process': str(data.get('process') or role),
            'pid': data.get('pid'),
            'ts': data.get('ts'),
            'latency_ms': latency_ms,
            'threadsTotal': int(data.get('threadsTotal') or len(threads)),
            'truncated': bool(data.get('truncated')),
            'byPrefix': data.get('byPrefix') if isinstance(data.get('byPrefix'), dict) else {},
            'waitKinds': data.get('waitKinds') if isinstance(data.get('waitKinds'), dict) else {},
            'capturedMs': data.get('capturedMs'),
            'threads': threads,
        }
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'role': role, 'error': f'{type(exc).__name__}: {exc}'[:200],
                'latency_ms': round((time.perf_counter() - t0) * 1000, 1)}


def _top_brief(top) -> dict | None:
    if not isinstance(top, dict):
        return None
    return {'file': top.get('file') or '', 'line': top.get('line') or 0,
            'function': top.get('function') or ''}


class ThreadSnapshotCollector:
    def __init__(self, stack, *, timeout: float = 2.0, http_get=None,
                 now_fn=time.time, stuck_sec: float = 60.0, enabled: bool = True):
        self.stack = stack
        self.timeout = timeout
        self.http_get = http_get
        self.now_fn = now_fn
        self.stuck_sec = float(stuck_sec)
        self.enabled = bool(enabled)
        self._seen: dict[str, dict] = {}
        self._last: dict | None = None
        self._lock = threading.Lock()

    def targets(self) -> list[tuple[str, str]]:
        return targets_for_stack(self.stack)

    def collect(self, now: float | None = None) -> dict:
        # 采样线程与手动抓取可能并发；串行化 _seen 追踪状态，避免互相覆盖
        with self._lock:
            return self._collect_locked(now)

    def _collect_locked(self, now: float | None = None) -> dict:
        now = float(self.now_fn() if now is None else now)
        if not self.enabled:
            self._last = {'ts': int(now * 1000), 'enabled': False, 'roles': {},
                          'lastError': None}
            return self._last
        targets = self.targets()
        if not targets:
            self._last = {'ts': int(now * 1000), 'enabled': True, 'roles': {},
                          'lastError': None}
            return self._last
        raw_roles: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(targets)),
                                thread_name_prefix='monitor-threads') as pool:
            futs = {role: pool.submit(fetch_thread_snapshot, url, role,
                                      self.timeout, self.http_get)
                    for role, url in targets}
            for role in futs:
                try:
                    raw_roles[role] = futs[role].result()
                except Exception as exc:  # noqa: BLE001
                    raw_roles[role] = {'ok': False, 'role': role,
                                       'error': f'{type(exc).__name__}: {exc}'[:200]}
        out_roles: dict[str, dict] = {}
        errors: list[str] = []
        for role, _ in targets:
            snap = raw_roles.get(role) or {'ok': False, 'role': role, 'error': 'no result'}
            if not snap.get('ok'):
                errors.append(f"{role}: {snap.get('error') or 'unavailable'}")
                self._seen.pop(role, None)
                out_roles[role] = snap
                continue
            prev = self._seen.get(role) or {}
            seen: dict[str, dict] = {}
            threads: list[dict] = []
            stuck_count = 0
            for th in snap.get('threads') or []:
                ident = th.get('ident')
                key = str(ident) if ident is not None else f"anon:{th.get('name')}:{len(seen)}"
                h = th.get('stackHash') or ''
                old = prev.get(key)
                if old and h and old.get('hash') == h:
                    since = float(old.get('since') or now)
                else:
                    since = now
                seen[key] = {'hash': h, 'since': since, 'name': th.get('name')}
                waited = max(0.0, now - since) if h else 0.0
                kind = th.get('waitKind') or 'other'
                idle = bool(th.get('isCaptureThread')) or kind in IDLE_WAIT_KINDS
                stuck = bool(h and not idle and waited >= self.stuck_sec)
                if stuck:
                    stuck_count += 1
                item = dict(th)
                item['waitedSec'] = round(waited, 1)
                item['stuckCandidate'] = stuck
                threads.append(item)
            self._seen[role] = seen
            threads.sort(key=lambda x: (
                0 if x.get('stuckCandidate') else 1,
                0 if x.get('waitKind') not in IDLE_WAIT_KINDS else 1,
                -float(x.get('waitedSec') or 0),
                str(x.get('name') or ''),
            ))
            waited_max = max([float(t.get('waitedSec') or 0) for t in threads] or [0.0])
            out_roles[role] = {
                **snap,
                'threads': threads,
                'stuckCount': stuck_count,
                'waitedMaxSec': round(waited_max, 1),
                'stuckSecThreshold': self.stuck_sec,
            }
        self._last = {
            'ts': int(now * 1000),
            'enabled': True,
            'roles': out_roles,
            'lastError': '; '.join(errors) or None,
        }
        return self._last

    def latest(self) -> dict | None:
        return self._last

    def set_stuck_sec(self, value: float) -> None:
        self.stuck_sec = float(value)


def compact_threads(threads_data: dict | None) -> dict:
    """从完整快照生成可放进 overview/告警的紧凑摘要（不含栈帧）。"""
    data = threads_data if isinstance(threads_data, dict) else {}
    roles_out: dict[str, dict] = {}
    stuck_total = 0
    for role, item in (data.get('roles') or {}).items():
        if not isinstance(item, dict):
            continue
        if not item.get('ok'):
            roles_out[role] = {'ok': False, 'role': role,
                               'error': item.get('error') or 'unavailable'}
            continue
        threads = item.get('threads') or []
        stuck = [t for t in threads if t.get('stuckCandidate')]
        stuck_total += int(item.get('stuckCount') or len(stuck))
        roles_out[role] = {
            'ok': True,
            'role': role,
            'process': item.get('process'),
            'pid': item.get('pid'),
            'threadsTotal': item.get('threadsTotal'),
            'truncated': bool(item.get('truncated')),
            'byPrefix': item.get('byPrefix') or {},
            'waitKinds': item.get('waitKinds') or {},
            'stuckCount': int(item.get('stuckCount') or len(stuck)),
            'stuckSecThreshold': item.get('stuckSecThreshold'),
            'waitedMaxSec': item.get('waitedMaxSec'),
            'latencyMs': item.get('latency_ms'),
            'sampledTs': item.get('ts'),
            'topStuck': [{
                'name': t.get('name') or '',
                'prefix': t.get('prefix') or '',
                'waitKind': t.get('waitKind') or '',
                'waitedSec': t.get('waitedSec') or 0,
                'top': _top_brief(t.get('top')),
            } for t in stuck[:5]],
        }
    return {
        'enabled': bool(data.get('enabled', True)),
        'ts': data.get('ts'),
        'stuckTotal': stuck_total,
        'roles': roles_out,
        'lastError': data.get('lastError'),
    }


def role_detail(threads_data: dict | None, role: str) -> dict | None:
    """取某角色的完整线程快照（含栈帧），供 UI 展开现场。"""
    data = threads_data if isinstance(threads_data, dict) else {}
    item = (data.get('roles') or {}).get(role)
    if not isinstance(item, dict):
        return None
    out = dict(item)
    out['role'] = role
    out['ts'] = data.get('ts')
    return out
