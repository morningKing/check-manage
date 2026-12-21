import types
from pathlib import Path

from monitor.collectors.host import HostCollector
from monitor.collectors.processes import ProcessCollector, classify_role


def test_classify_roles():
    assert classify_role('python.exe', ['python', 'server/proxy.py']) == 'proxy'
    assert classify_role('python.exe', ['python', '-c', 'import app; from waitress import serve']) == 'backend'
    assert classify_role('python.exe', ['python', 'server/openapi_app.py']) == 'openapi'
    assert classify_role('node.exe', ['node', 'mcp-server/main.py']) == 'mcp'
    assert classify_role('opencode.exe', ['opencode.exe', 'serve']) == 'opencode'
    assert classify_role('node.exe', ['node', 'suggest-editor-server/server.js']) == 'suggest-editor'
    assert classify_role('postgres.exe', ['postgres', '-D', 'data']) == 'postgres'
    assert classify_role('python.exe', ['python', 'monitor/server.py']) is None


def test_host_collector_shape(monkeypatch, tmp_path):
    import monitor.collectors.host as hm
    disk = tmp_path / 'data'
    disk.mkdir()
    monkeypatch.setattr(hm.psutil, 'cpu_percent', lambda interval=None: 12.5)
    monkeypatch.setattr(hm.psutil, 'cpu_count', lambda logical=True: 8)
    monkeypatch.setattr(hm.psutil, 'getloadavg', lambda: (0.1, 0.2, 0.3))
    monkeypatch.setattr(hm.psutil, 'virtual_memory', lambda: types.SimpleNamespace(
        total=16 * 1024**3, available=8 * 1024**3, percent=50.0))
    monkeypatch.setattr(hm.psutil, 'swap_memory', lambda: types.SimpleNamespace(percent=1.0))
    monkeypatch.setattr(hm.psutil, 'disk_partitions', lambda all=False: [
        types.SimpleNamespace(device='C:\\', mountpoint='C:\\')])
    monkeypatch.setattr(hm.psutil, 'disk_usage', lambda m: types.SimpleNamespace(
        total=100 * 1024**3, free=25 * 1024**3, used=75 * 1024**3, percent=75.0))
    monkeypatch.setattr(hm.psutil, 'net_io_counters', lambda: types.SimpleNamespace(
        bytes_sent=1000, bytes_recv=2000))
    monkeypatch.setattr(hm.psutil, 'boot_time', lambda: 0.0)
    h = HostCollector(str(tmp_path))
    out = h.collect(now=100.0)
    assert out['cpu_pct'] == 12.5 and out['cpu_count'] == 8
    assert out['mem_available_pct'] == 50.0
    assert out['disks'][0]['free_pct'] == 25.0
    assert out['disks'][0]['is_deploy_disk'] in (True, False)
    assert out['last_error'] is None


def test_host_collector_net_rate_between_samples(monkeypatch, tmp_path):
    import monitor.collectors.host as hm

    net = {'sent': 1000, 'recv': 2000}
    monkeypatch.setattr(hm.psutil, 'cpu_percent', lambda interval=None: 0.0)
    monkeypatch.setattr(hm.psutil, 'cpu_count', lambda logical=True: 4)
    monkeypatch.setattr(hm.psutil, 'getloadavg', lambda: (0.0, 0.0, 0.0))
    monkeypatch.setattr(hm.psutil, 'virtual_memory', lambda: types.SimpleNamespace(
        total=8 * 1024**3, available=4 * 1024**3, percent=50.0))
    monkeypatch.setattr(hm.psutil, 'swap_memory', lambda: types.SimpleNamespace(percent=0.0))
    monkeypatch.setattr(hm.psutil, 'disk_partitions', lambda all=False: [])
    monkeypatch.setattr(hm.psutil, 'net_io_counters', lambda: types.SimpleNamespace(
        bytes_sent=net['sent'], bytes_recv=net['recv']))
    monkeypatch.setattr(hm.psutil, 'boot_time', lambda: 0.0)

    h = HostCollector(str(tmp_path))
    first = h.collect(now=100.0)
    assert first['net_sent_bps'] == 0.0 and first['net_recv_bps'] == 0.0
    net['sent'], net['recv'] = 3000, 5000
    second = h.collect(now=110.0)
    assert second['last_error'] is None
    assert second['net_sent_bps'] == 200.0 and second['net_recv_bps'] == 300.0


def test_process_collector_groups_fake_processes(monkeypatch):
    import monitor.collectors.processes as pm

    class FakeProc:
        def __init__(self, pid, name, cmdline, threads=2, rss=1024):
            self.info = {'pid': pid, 'name': name, 'cmdline': cmdline,
                         'create_time': 100.0, 'num_threads': threads,
                         'num_handles': 10,
                         'memory_info': types.SimpleNamespace(rss=rss),
                         'cpu_times': types.SimpleNamespace(user=1.0, system=0.5)}

    procs = [FakeProc(1, 'python.exe', ['python', 'server/proxy.py'], 3, 100),
             FakeProc(2, 'python.exe', ['python', '-c', 'import app; from waitress import serve'], 5, 200),
             FakeProc(3, 'opencode.exe', ['opencode.exe', 'serve'], 7, 300)]
    monkeypatch.setattr(pm.psutil, 'process_iter', lambda attrs=None: iter(procs))
    out = ProcessCollector().collect(now=110.0)
    roles = out['roles']
    assert roles['proxy']['status'] == 'running' and roles['proxy']['pids'] == [1]
    assert roles['backend']['status'] == 'running' and roles['backend']['threads'] == 5
    assert roles['opencode']['status'] == 'running'
    assert roles['mcp']['status'] == 'missing'
    assert roles['postgres']['status'] == 'missing'
    assert out['last_error'] is None
