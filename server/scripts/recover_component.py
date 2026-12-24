"""按角色重启单个挂掉的平台进程（供独立监控 Dashboard 自动自愈调用）。

用法（cwd=server/）：
    python scripts/recover_component.py backend
    python scripts/recover_component.py openapi
    python scripts/recover_component.py mcp
    python scripts/recover_component.py opencode

只负责「拉起并等待健康」，不杀进程；proxy 缺失时的整栈启动由 monitor 走
start.sh。结果最后一行输出 `RECOVER_RESULT {json}`，退出码 0/1。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

ROLES = ('backend', 'openapi', 'mcp', 'opencode')
MARKER = 'RECOVER_RESULT '

try:
    import proxy  # noqa: E402
except Exception:  # pragma: no cover - 由 main() 输出可读失败原因
    proxy = None

_READY_TIMEOUT_SEC = 15.0
_PROBE_TIMEOUT_SEC = 1.0


def _emit(role: str, result: dict) -> int:
    payload = {'role': role, **result}
    print(MARKER + json.dumps(payload, ensure_ascii=False), flush=True)
    return 0 if payload.get('ok') else 1


def _pid(proc):
    return getattr(proc, 'pid', None) if proc is not None else None


def _exit_suffix(proc) -> str:
    try:
        code = proc.poll() if proc is not None else None
    except Exception:  # noqa: BLE001
        code = None
    return f'（exit={code}）' if code is not None else ''


def recover_backend(proxy_mod) -> dict:
    if proxy_mod.wait_for_backend(proxy_mod.BACKEND_URL, timeout=_PROBE_TIMEOUT_SEC):
        return {'ok': True, 'alreadyRunning': True}
    proc = proxy_mod.start_backend(append_log=True)
    ok = proxy_mod.wait_for_backend(proxy_mod.BACKEND_URL, timeout=_READY_TIMEOUT_SEC)
    if ok:
        return {'ok': True, 'pid': _pid(proc)}
    return {
        'ok': False,
        'pid': _pid(proc),
        'message': f'backend 拉起后 {int(_READY_TIMEOUT_SEC)}s 内未就绪{_exit_suffix(proc)}',
    }


def recover_openapi(proxy_mod) -> dict:
    if not proxy_mod._openapi_split_enabled():
        return {'ok': False, 'message': 'OPENAPI_SPLIT 未启用，跳过 openapi 恢复'}
    if proxy_mod.wait_for_openapi_backend(timeout=_PROBE_TIMEOUT_SEC):
        return {'ok': True, 'alreadyRunning': True}
    proc = proxy_mod.start_openapi_backend(append_log=True)
    ok = proxy_mod.wait_for_openapi_backend(timeout=_READY_TIMEOUT_SEC)
    if ok:
        return {'ok': True, 'pid': _pid(proc)}
    return {
        'ok': False,
        'pid': _pid(proc),
        'message': f'openapi 拉起后 {int(_READY_TIMEOUT_SEC)}s 内未就绪{_exit_suffix(proc)}',
    }


def recover_mcp(proxy_mod) -> dict:
    if proxy_mod.wait_for_mcp(proxy_mod.MCP_HEALTH_URL, timeout=_PROBE_TIMEOUT_SEC):
        return {'ok': True, 'alreadyRunning': True}
    proc = proxy_mod.start_mcp(append_log=True)
    if proc is None:
        return {'ok': False, 'message': 'MCP 服务无法启动（mcp-server/main.py 不存在）'}
    ok = proxy_mod.wait_for_mcp(proxy_mod.MCP_HEALTH_URL, timeout=_READY_TIMEOUT_SEC)
    if ok:
        return {'ok': True, 'pid': _pid(proc)}
    return {
        'ok': False,
        'pid': _pid(proc),
        'message': f'mcp 拉起后 {int(_READY_TIMEOUT_SEC)}s 内未就绪{_exit_suffix(proc)}',
    }


def recover_opencode(proxy_mod) -> dict:
    from utils import opencode_global

    try:
        health = opencode_global.serve_health()
    except Exception:  # noqa: BLE001
        health = {'healthy': False}
    if health.get('healthy'):
        return {'ok': True, 'alreadyRunning': True, 'version': health.get('version')}
    try:
        result = opencode_global.restart_serve()
    except opencode_global.OpenCodeGlobalError as exc:
        return {'ok': False, 'message': exc.message}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'message': f'{type(exc).__name__}: {exc}'[:240]}
    return {'ok': True, 'pid': result.get('pid'), 'version': result.get('version')}


def recover(role: str, proxy_mod=None) -> dict:
    if role not in ROLES:
        return {'ok': False, 'message': f'未知角色: {role}'}
    mod = proxy_mod if proxy_mod is not None else proxy
    if mod is None:
        return {'ok': False, 'message': '导入 proxy 失败，无法恢复组件'}
    if role == 'backend':
        return recover_backend(mod)
    if role == 'openapi':
        return recover_openapi(mod)
    if role == 'mcp':
        return recover_mcp(mod)
    return recover_opencode(mod)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ROLES:
        print(
            MARKER + json.dumps(
                {'ok': False, 'message': '用法: recover_component.py <backend|openapi|mcp|opencode>'},
                ensure_ascii=False),
            flush=True)
        return 2
    role = args[0]
    try:
        result = recover(role)
    except Exception as exc:  # noqa: BLE001
        result = {'ok': False, 'message': f'{type(exc).__name__}: {exc}'[:240]}
    return _emit(role, result)


if __name__ == '__main__':
    sys.exit(main())
