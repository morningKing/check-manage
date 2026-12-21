"""主机资源采集（psutil，跨平台）。"""
from __future__ import annotations

import os
import time
import psutil


class HostCollector:
    def __init__(self, deploy_root: str):
        self.deploy_root = os.path.abspath(deploy_root)
        self._prev_net: tuple[int, int] | None = None
        self._prev_net_ts = None
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

    def _is_deploy_disk(self, mountpoint: str) -> bool:
        try:
            deploy = os.path.normcase(os.path.abspath(self.deploy_root))
            mnt = os.path.normcase(os.path.abspath(mountpoint))
            return deploy.startswith(mnt.rstrip('\\/') + os.sep) or deploy == mnt
        except Exception:
            return False

    def collect(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        out = {'last_error': None}
        try:
            out['cpu_pct'] = float(psutil.cpu_percent(interval=None))
            out['cpu_count'] = int(psutil.cpu_count(logical=True) or 0)
            try:
                out['load1'] = float(psutil.getloadavg()[0])
            except Exception:
                out['load1'] = None
            vm = psutil.virtual_memory()
            out['mem_total_mb'] = round(vm.total / 1024 / 1024, 1)
            out['mem_available_mb'] = round(vm.available / 1024 / 1024, 1)
            out['mem_available_pct'] = round(vm.available / vm.total * 100, 1) if vm.total else 0.0
            try:
                out['swap_pct'] = float(psutil.swap_memory().percent)
            except Exception:
                out['swap_pct'] = None
            disks = []
            for part in psutil.disk_partitions(all=False):
                try:
                    usage = psutil.disk_usage(part.mountpoint)
                except OSError:
                    continue
                device = (os.path.splitdrive(part.mountpoint)[0].rstrip(':\\/')
                          or part.device.rstrip(':\\/') or part.mountpoint)
                disks.append({
                    'device': device or part.mountpoint,
                    'mount': part.mountpoint,
                    'total_gb': round(usage.total / 1024**3, 1),
                    'free_gb': round(usage.free / 1024**3, 1),
                    'free_pct': round(usage.free / usage.total * 100, 1) if usage.total else 0.0,
                    'is_deploy_disk': self._is_deploy_disk(part.mountpoint),
                })
            out['disks'] = disks
            net = psutil.net_io_counters()
            sent = getattr(net, 'bytes_sent', 0)
            recv = getattr(net, 'bytes_recv', 0)
            if self._prev_net is not None and self._prev_net_ts and now > self._prev_net_ts:
                dt = now - self._prev_net_ts
                out['net_sent_bps'] = max(0.0, (sent - self._prev_net[0]) / dt)
                out['net_recv_bps'] = max(0.0, (recv - self._prev_net[1]) / dt)
            else:
                out['net_sent_bps'] = 0.0
                out['net_recv_bps'] = 0.0
            self._prev_net, self._prev_net_ts = (sent, recv), now
            out['uptime_sec'] = round(max(0.0, now - psutil.boot_time()), 0)
        except Exception as exc:  # noqa: BLE001
            out['last_error'] = f'{type(exc).__name__}: {exc}'[:300]
        return out
