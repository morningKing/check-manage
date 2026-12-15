# -*- coding: utf-8 -*-
"""真链路探针：对外 AI 接口独立进程拆分（OPENAPI_SPLIT）。

真实 ProxyHandler / 真实 start_openapi_backend() / 真实 openapi_app 进程（waitress）/
真实 prestart_cleanup()；端口全部隔离。主后端用一个回显桩代替——探针不启动真的
主后端（那会连带拉起 OC watchdog 与全部调度器）。

  A. 启动与自证：/healthz 200、role=openapi、backgroundThreads 为空。
  B. 路由：拆分前缀 → 独立进程（401 + X-Backend-Role: openapi）；
     范围外的 /api/v1/* 与内部路径 → 主后端桩。
  C. 拒连回退：杀掉独立进程后，拆分前缀由主后端桩应答，代理打出 [ERROR]。
  D. 树杀：拉起独立进程的父进程被 /T 树杀后，独立进程随之消失。
  E. 残留清理：父已死的独立进程占着 OPENAPI_PORT 时，prestart_cleanup() 清掉它。

Run:  python e2e/manual/openapi-split-probe/probe.py          # 根目录即跑
需要 casemanage_test 库可达（独立进程的连接预算自检要连库，只读）。
注意：E 段跑的是真实 prestart_cleanup()，其第③步会顺手清掉本机既有的孤儿
multiprocessing 子进程——任何一次真 proxy 重启同样会清。
"""
import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVER_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', 'server'))
DUMMY_CODE = (
    'import socket, time\n'
    's = socket.socket()\n'
    's.bind(("127.0.0.1", {port}))\n'
    's.listen(5)\n'
    'print("listening", flush=True)\n'
    'time.sleep(600)\n'
)
# 先起 dummy 再立刻退出：dummy 的父进程随之消失 → 成为「父已死的监听者」
SPAWNER_CODE = (
    'import subprocess, sys\n'
    'subprocess.Popen([sys.executable, "-I", "-c", {dummy!r}],\n'
    '                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n'
    '                 stderr=subprocess.DEVNULL)\n'
)


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _listening(port: int) -> list[int]:
    from utils.opencode_global import serve_listener_pids
    return serve_listener_pids(port)


def _get(port: int, path: str, timeout: float = 5.0):
    """GET http://127.0.0.1:<port><path>（http.client 直连字面回环主机）。

    返回 (status, 小写头字典, body)；4xx/5xx 与拒连都不抛（拒连 status=0）。
    """
    conn = http.client.HTTPConnection('127.0.0.1', int(port), timeout=timeout)
    try:
        conn.request('GET', path)
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body
    except (OSError, http.client.HTTPException):
        return 0, {}, b''
    finally:
        conn.close()


def _wait(cond, timeout: float = 20.0, step: float = 0.3) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def _kill_tree(pid: int) -> None:
    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                   capture_output=True, timeout=15)


class _StubMain(BaseHTTPRequestHandler):
    """主后端桩：任何路径回 200 + X-Backend-Role: main。"""

    def log_message(self, *args):
        pass

    def _reply(self):
        body = b'{"role":"main"}'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('X-Backend-Role', 'main')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _reply


def run() -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:  # noqa: BLE001
        pass
    tmp = tempfile.mkdtemp(prefix='openapi-split-probe-')
    port_api, port_proxy, port_stub = _free_port(), _free_port(), _free_port()
    # 子进程经 opencode_launch.child_env() 继承本进程环境：隔离端口 + 测试库
    os.environ.update({'OPENAPI_PORT': str(port_api), 'DB_NAME': 'casemanage_test'})
    sys.path.insert(0, SERVER_DIR)
    import proxy

    proxy.OPENAPI_LOG = os.path.join(tmp, 'proxy-openapi.log')
    proxy.BACKEND_URL = f'http://127.0.0.1:{port_stub}'
    results = []

    def check(name, ok, detail=''):
        results.append((name, bool(ok)))
        print(f"   [{'PASS' if ok else 'FAIL'}] {name}" + (f' —— {detail}' if detail else ''))

    print('== 对外 AI 接口独立进程真链路探针 ==')
    print(f'   独立进程 :{port_api}  代理 :{port_proxy}  主后端桩 :{port_stub}')

    stub = ThreadingHTTPServer(('127.0.0.1', port_stub), _StubMain)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    api_proc, px = None, None
    try:
        print('== A. 启动与自证 ==')
        api_proc = proxy.start_openapi_backend()
        ready = _wait(lambda: _get(port_api, '/healthz')[0] == 200, timeout=30)
        check('独立进程 /healthz 200', ready)
        _, _, body = _get(port_api, '/healthz')
        hz = json.loads(body) if body else {}
        check('role=openapi 且无后台线程',
              hz.get('role') == 'openapi' and hz.get('backgroundThreads') == [], str(hz))

        print('== B. 路由 ==')
        proxy._openapi_state['up'] = True
        px = ThreadingHTTPServer(('127.0.0.1', port_proxy), proxy.ProxyHandler)
        threading.Thread(target=px.serve_forever, daemon=True).start()

        def role_of(path):
            return _get(port_proxy, path)[1].get('x-backend-role')

        st, hdr, _ = _get(port_proxy, '/api/v1/ai-batches')
        check('/api/v1/ai-batches → 独立进程（401 + 角色头）',
              st == 401 and hdr.get('x-backend-role') == 'openapi', f'status={st}')
        check('/api/v1/ai-batches/x/events?afterSeq=0 → 独立进程',
              role_of('/api/v1/ai-batches/x/events?afterSeq=0') == 'openapi')
        check('/api/v1/prompt-templates → 独立进程',
              role_of('/api/v1/prompt-templates') == 'openapi')
        check('/api/v1/memories → 主后端（不拆）', role_of('/api/v1/memories') == 'main')
        check('/api/v1/collections/devices → 主后端（不拆）',
              role_of('/api/v1/collections/devices') == 'main')
        check('/api/v1/ai-approvals → 主后端（内部 JWT 接口）',
              role_of('/api/v1/ai-approvals') == 'main')
        check('/api/ai/chat/sessions → 主后端', role_of('/api/ai/chat/sessions') == 'main')

        print('== C. 拒连回退 ==')
        api_proc.kill()
        api_proc.wait(timeout=10)
        _wait(lambda: not _listening(port_api), timeout=10)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            st, hdr, _ = _get(port_proxy, '/api/v1/ai-batches')
        check('独立进程死后拆分前缀由主后端应答',
              st == 200 and hdr.get('x-backend-role') == 'main', f'status={st}')
        check('代理打出 [ERROR] 并进入降级态',
              '[ERROR]' in buf.getvalue() and proxy._openapi_state['up'] is False)

        print('== D. 父进程树杀带走独立进程 ==')
        port_d = _free_port()
        log_d = os.path.join(tmp, 'proxy-openapi-treekill.log')
        parent_code = (
            'import sys, time; sys.path.insert(0, r"%s"); import proxy; '
            'proxy.OPENAPI_LOG = r"%s"; proxy.start_openapi_backend(); '
            'print("STARTED", flush=True); time.sleep(600)' % (SERVER_DIR, log_d))
        parent = subprocess.Popen(
            [sys.executable, '-c', parent_code], cwd=SERVER_DIR,
            env={**os.environ, 'OPENAPI_PORT': str(port_d)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        ready_d = _wait(lambda: _get(port_d, '/healthz')[0] == 200, timeout=30)
        _kill_tree(parent.pid)
        gone = _wait(lambda: not _listening(port_d), timeout=10)
        check('父进程 /T 树杀后独立进程端口释放', ready_d and gone)

        print('== E. 残留清理 ==')
        port_e = _free_port()
        subprocess.run(
            [sys.executable, '-I', '-c',
             SPAWNER_CODE.format(dummy=DUMMY_CODE.format(port=port_e))],
            cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=30)
        _wait(lambda: _listening(port_e))
        env = {**os.environ, 'PROXY_AUTOCLEAN': '1', 'OPENAPI_SPLIT': '1',
               'OPENAPI_PORT': str(port_e), 'PROXY_PORT': str(_free_port()),
               'BACKEND_URL': f'http://127.0.0.1:{_free_port()}',
               'MCP_HEALTH_URL': f'http://127.0.0.1:{_free_port()}/health',
               'SE_WS_PORT': str(_free_port()),
               'OPENCODE_BASE_URL': f'http://127.0.0.1:{_free_port()}',
               'OPENCODE_RUNTIME_DIR': tmp}
        cleanup_code = (
            'import sys; sys.path.insert(0, r"%s"); '
            'sys.stdout.reconfigure(encoding="utf-8", errors="replace"); '
            'import proxy; proxy.prestart_cleanup()' % SERVER_DIR)
        r = subprocess.run([sys.executable, '-I', '-c', cleanup_code], env=env,
                           cwd=SERVER_DIR, capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=120)
        out = (r.stdout or '') + (r.stderr or '')
        check('父已死的独立进程被 prestart_cleanup 清理',
              '清理孤儿残留' in out and f':{port_e}' in out
              and 'OPENAPI_URL' in out and not _listening(port_e))
    finally:
        for srv in (px, stub):
            if srv is not None:
                srv.shutdown()
                srv.server_close()
        if api_proc is not None and api_proc.poll() is None:
            api_proc.kill()

    failed = [n for n, ok in results if not ok]
    print(f'\n== 结果：{len(results) - len(failed)}/{len(results)} PASS'
          + (f'；失败：{failed}' if failed else ''))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(run())
