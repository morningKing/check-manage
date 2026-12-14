# -*- coding: utf-8 -*-
"""真链路探针：proxy 启动残留清理第⑤规则（OC serve 孤儿，ownership 门控）。

真实进程 / 真实端口 / 真实 netstat-taskkill 链路；端口与 registry 全隔离，
绝不碰真 4096 与 ~/.check-manage/opencode-runtime：

  A. 平台自有 serve 孤儿：spawn 脱离进程树的真监听者 + record 进临时
     registry → spawn 进程退出使监听者变孤儿 → 新进程跑
     proxy.prestart_cleanup() → 期望被树杀、日志含「OC serve 孤儿残留」。
  B. external/unknown 孤儿：同样孤儿监听者但不写 registry → 期望不杀、
     日志含「归属非本平台」（Spec §11 禁按端口杀），端口仍监听（可达
     即复用契约）；探针收尾自行清场。

Run:  python e2e/manual/oc-residue-probe/probe.py          # 根目录即跑
内部子阶段（driver 自动调用，勿手工单跑）：spawn / cleanup
"""
import os
import subprocess
import sys
import tempfile
import time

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


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _still_listening(port: int) -> list[int]:
    sys.path.insert(0, SERVER_DIR)
    from utils.opencode_global import serve_listener_pids
    return serve_listener_pids(port)


def _wait_listening(port: int, want: bool, timeout=8.0) -> list[int]:
    """等 netstat 反映目标状态（LISTEN 出现 / 消失），返回最终 pids。"""
    end = time.time() + timeout
    while True:
        pids = _still_listening(port)
        if bool(pids) == want:
            return pids
        if time.time() > end:
            return pids
        time.sleep(0.5)


def phase_spawn(port: int, tmp: str, record: bool) -> int:
    """spawn 脱离进程树的 dummy 监听者，可选 record 归属，然后退出使其孤儿化。"""
    env = {**os.environ, 'OPENCODE_RUNTIME_DIR': tmp}
    dummy = subprocess.Popen(
        [sys.executable, '-I', '-c', DUMMY_CODE.format(port=port)],
        cwd=tempfile.gettempdir(), env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=(subprocess.CREATE_NO_WINDOW
                       | subprocess.CREATE_NEW_PROCESS_GROUP))
    if record:
        code = (f'import sys; sys.path.insert(0, r"{SERVER_DIR}"); '
                f'from utils import opencode_ownership; '
                f'opencode_ownership.record({dummy.pid}, {port})')
        subprocess.run([sys.executable, '-I', '-c', code], env=env,
                       cwd=SERVER_DIR, check=True, timeout=30)
    print(dummy.pid, end='')
    return dummy.pid


def phase_cleanup(oc_port: int, tmp: str, proxy_port: int) -> str:
    """隔离端口 + 隔离 registry 下跑真实 prestart_cleanup，返回其输出。"""
    env = {
        **os.environ,
        'PROXY_PORT': str(proxy_port),
        'BACKEND_URL': f'http://127.0.0.1:{_free_port()}',
        'MCP_HEALTH_URL': f'http://127.0.0.1:{_free_port()}/health',
        'SE_WS_PORT': str(_free_port()),
        'OPENCODE_BASE_URL': f'http://127.0.0.1:{oc_port}',
        'OPENCODE_RUNTIME_DIR': tmp,
        'PROXY_AUTOCLEAN': '1',
        'PYTHONIOENCODING': 'utf-8',
    }
    # -I 隔离模式会忽略 PYTHONIOENCODING，子进程内显式钉 utf-8
    code = ('import sys; sys.path.insert(0, r"%s"); '
            'sys.stdout.reconfigure(encoding="utf-8", errors="replace"); '
            'sys.stderr.reconfigure(encoding="utf-8", errors="replace"); '
            'import proxy; proxy.prestart_cleanup()' % SERVER_DIR)
    r = subprocess.run([sys.executable, '-I', '-c', code], env=env,
                       cwd=SERVER_DIR, capture_output=True, timeout=120,
                       text=True, encoding='utf-8', errors='replace')
    return (r.stdout or '') + (r.stderr or '')


def _kill(pid: int) -> None:
    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                   capture_output=True, timeout=15)


def run() -> int:
    # Git Bash 管道下 Python 默认按 locale（gbk）写 stdout，嵌入子进程输出
    # 里的替换字符会炸打印——统一钉 utf-8
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:  # noqa: BLE001 —— 旧解释器无 reconfigure 就随缘
        pass
    tmp = tempfile.mkdtemp(prefix='oc-residue-probe-')
    port_own, port_ext = _free_port(), _free_port()
    port_proxy = _free_port()
    print(f'== OC serve 孤儿残留真链路探针 ==')
    print(f'   隔离 registry: {tmp}')
    print(f'   场景A(平台自有孤儿) :{port_own}  场景B(unknown孤儿) :{port_ext}'
          f'  隔离 proxy :{port_proxy}')

    # 飞行前盘点：③孤儿 multiprocessing 扫描是机器级的，先把既有存量报出来
    # （它们本就是父已死的垃圾，任何一次真 proxy 重启同样会被清）
    sys.path.insert(0, SERVER_DIR)
    import re as _re
    from scripts import stale_check as _sc
    procs0 = _sc.snapshot_processes()
    legacy = [pid for pid, info in procs0.items()
              if 'spawn_main' in info['cmd']
              and (m := _re.search(r'parent_pid=(\d+)', info['cmd']))
              and int(m.group(1)) not in procs0]
    if legacy:
        print(f'   [提示] 机器上已有孤儿 multiprocessing 子进程 {legacy}'
              f'——cleanup 阶段会按既有③规则一并清掉')

    # 场景 A：platform-owned 孤儿 → 必须被树杀
    pid_a = int(subprocess.run(
        [sys.executable, __file__, 'spawn', str(port_own), tmp, '--record'],
        capture_output=True, text=True, timeout=30).stdout)
    _wait_listening(port_own, want=True)
    out_a = phase_cleanup(port_own, tmp, port_proxy)
    dead_a = not _wait_listening(port_own, want=False)
    ok_a = (dead_a and 'OC serve 孤儿残留' in out_a
            and str(pid_a) in out_a)
    print(f'\n[A] owned 孤儿 pid={pid_a} -> '
          f'{"已树杀" if dead_a else "仍存活!!"}\n    cleanup 输出: '
          + ' | '.join(l.strip() for l in out_a.splitlines() if l.strip()))
    if not dead_a:
        _kill(pid_a)

    # 场景 B：无 registry（unknown）孤儿 → 禁杀，可达即复用（独立隔离
    # registry，避免场景 A 的记录把分类翻成 external）
    tmp_b = tempfile.mkdtemp(prefix='oc-residue-probe-b-')
    pid_b = int(subprocess.run(
        [sys.executable, __file__, 'spawn', str(port_ext), tmp_b],
        capture_output=True, text=True, timeout=30).stdout)
    _wait_listening(port_ext, want=True)
    out_b = phase_cleanup(port_ext, tmp_b, port_proxy)
    alive_b = bool(_wait_listening(port_ext, want=True))
    ok_b = (alive_b and '归属非本平台' in out_b and 'unknown' in out_b)
    print(f'\n[B] unknown 孤儿 pid={pid_b} -> '
          f'{"未碰（复用契约保持）" if alive_b else "被误杀!!"}\n    cleanup 输出: '
          + ' | '.join(l.strip() for l in out_b.splitlines() if l.strip()))
    if alive_b:
        _kill(pid_b)   # 探针收尾清场

    print(f'\n== 结果: A(owned 孤儿清理) {"PASS" if ok_a else "FAIL"}'
          f' / B(unknown 禁杀+复用) {"PASS" if ok_b else "FAIL"} ==')
    return 0 if (ok_a and ok_b) else 1


if __name__ == '__main__':
    if len(sys.argv) >= 4 and sys.argv[1] == 'spawn':
        phase_spawn(int(sys.argv[2]), sys.argv[3],
                    '--record' in sys.argv[4:])
    elif len(sys.argv) >= 4 and sys.argv[1] == 'cleanup':
        phase_cleanup(int(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    else:
        sys.exit(run())
