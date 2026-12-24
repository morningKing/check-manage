"""Playwright E2E 专用启动器：真实 monitor HTTP 服务/采样/自愈器。

开发机上所有角色进程通常都在运行，无法靠真实进程扫描稳定复现「角色缺失」；
这里只把目标角色的进程状态改为由测试进程 pidfile 决定（存活=psutil 校验），
其余角色仍走真实 ProcessCollector；HTTP、UI、自愈状态机、恢复脚本子进程都是真实的。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import psutil  # noqa: E402

from monitor.collectors.processes import ProcessCollector, ROLE_META  # noqa: E402
from monitor.config import load_config  # noqa: E402
from monitor.deploy import DeployManager  # noqa: E402
from monitor.server import create_server  # noqa: E402
from monitor.service import MonitorService  # noqa: E402
from monitor.store import MonitorStore  # noqa: E402


class HarnessProcessCollector:
    def __init__(self, real, target_role: str, pid_file: Path):
        self.real = real
        self.target_role = target_role
        self.pid_file = pid_file

    def collect(self, now=None):
        out = self.real.collect(now=now)
        roles = out.setdefault('roles', {})
        status = 'missing'
        pids: list[int] = []
        try:
            raw = self.pid_file.read_text(encoding='utf-8').strip() if self.pid_file.is_file() else ''
            if raw:
                pid = int(raw)
                if psutil.pid_exists(pid):
                    try:
                        proc = psutil.Process(pid)
                        if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                            status = 'running'
                            pids = [pid]
                    except psutil.Error:
                        pass
        except (OSError, ValueError):
            pass
        entry = dict(roles.get(self.target_role) or {
            'label': ROLE_META.get(self.target_role, self.target_role),
            'status': 'missing', 'pids': [], 'count': 0, 'cpu_pct': 0.0,
            'rss_mb': 0.0, 'threads': 0, 'handles': 0,
            'started_at': None, 'uptime_sec': None,
        })
        entry['status'] = status
        entry['pids'] = pids
        entry['count'] = len(pids)
        if status == 'missing':
            entry.update({'cpu_pct': 0.0, 'rss_mb': 0.0, 'threads': 0,
                          'handles': 0, 'started_at': None, 'uptime_sec': None})
        roles[self.target_role] = entry
        return out


def main() -> None:
    cfg = load_config()
    store = MonitorStore(cfg.db_path)
    target = os.environ.get('HARNESS_TARGET_ROLE', 'mcp')
    pid_file = Path(cfg.deploy_root) / 'harness-target.pid'
    procs = HarnessProcessCollector(
        ProcessCollector(getattr(cfg.stack, 'backend_port', None)), target, pid_file)
    deploy = DeployManager(cfg)
    service = MonitorService(cfg, store, processes=procs, deploy=deploy)
    httpd = create_server(cfg, service, deploy=deploy)
    service.start()
    try:
        httpd.serve_forever()
    finally:
        service.stop()
        httpd.server_close()


if __name__ == '__main__':
    main()
