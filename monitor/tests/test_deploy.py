import io
import os
import shutil
import stat
import subprocess
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from monitor.deploy import DeployError, DeployManager, _redact


def _cfg(tmp_path, *, port=8090, enabled=True, upload_mb=200, max_uncompressed_mb=500,
         max_files=5000, git_timeout=120):
    root = tmp_path / 'deploy'
    root.mkdir(exist_ok=True)
    return SimpleNamespace(
        deploy_root=root,
        db_path=tmp_path / 'monitor-data' / 'monitor.db',
        deploy_enabled=enabled,
        deploy_upload_max_mb=upload_mb,
        deploy_dist_max_uncompressed_mb=max_uncompressed_mb,
        deploy_dist_max_files=max_files,
        deploy_git_timeout_sec=git_timeout,
        port=port,
        stack=SimpleNamespace(proxy_port=18080, openapi_port=18084, backend_port=18081),
    )


def _zip_bytes(entries: dict[str, bytes], *, dirs=(), symlinks=None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for d in dirs:
            zf.writestr(d.rstrip('/') + '/', b'')
        for name, data in entries.items():
            zf.writestr(name, data)
        for name, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target)
    return buf.getvalue()


def _upload(manager, data: bytes):
    return manager.upload_dist(io.BytesIO(data), len(data))


def test_upload_root_layout_replaces_existing_dist(tmp_path):
    cfg = _cfg(tmp_path)
    old_dist = cfg.deploy_root / 'dist'
    old_dist.mkdir()
    (old_dist / 'index.html').write_text('old', encoding='utf-8')
    (old_dist / 'old.js').write_text('old', encoding='utf-8')
    manager = DeployManager(cfg)
    data = _zip_bytes({'index.html': b'<html>new</html>', 'assets/app.js': b'console.log(1)'})
    res = _upload(manager, data)
    assert res == {'ok': True, 'files': 2, 'bytes': len(b'<html>new</html>') + len(b'console.log(1)'),
                   'layout': 'root', 'backup': True}
    assert (old_dist / 'index.html').read_text(encoding='utf-8') == '<html>new</html>'
    assert (old_dist / 'assets' / 'app.js').is_file()
    assert not (old_dist / 'old.js').exists()
    assert not list(cfg.deploy_root.glob('.monitor-dist-backup-*'))
    assert not list(cfg.deploy_root.glob('.monitor-dist-staging-*'))
    st = manager.status()
    assert st['enabled'] is True
    assert st['dist']['exists'] is True and st['dist']['index_html'] is True
    assert st['start']['status'] == 'never'


def test_upload_nested_dist_layout(tmp_path):
    cfg = _cfg(tmp_path)
    manager = DeployManager(cfg)
    data = _zip_bytes({
        'dist/index.html': b'index',
        'dist/assets/main.css': b'body{}',
        'README.txt': b'ignored extra',
    })
    res = _upload(manager, data)
    assert res['layout'] == 'dist' and res['backup'] is False and res['files'] == 3
    assert (cfg.deploy_root / 'dist' / 'index.html').read_bytes() == b'index'
    assert (cfg.deploy_root / 'dist' / 'assets' / 'main.css').read_bytes() == b'body{}'
    assert not (cfg.deploy_root / 'README.txt').exists()


@pytest.mark.parametrize('bad_name', [
    '../evil.txt', 'assets/../../evil.txt', '/abs.txt', 'C:/evil.txt',
    'C:evil.txt', 'a\\..\\evil.txt', 'a:b.txt',
])
def test_zip_slip_paths_rejected_without_touching_old_dist(tmp_path, bad_name):
    cfg = _cfg(tmp_path)
    old_dist = cfg.deploy_root / 'dist'
    old_dist.mkdir()
    (old_dist / 'index.html').write_text('old', encoding='utf-8')
    manager = DeployManager(cfg)
    data = _zip_bytes({'index.html': b'new', 'assets/app.js': b'x', bad_name: b'evil'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, data)
    assert exc.value.code == 'DIST_INVALID_PATH'
    assert (old_dist / 'index.html').read_text(encoding='utf-8') == 'old'
    assert not (tmp_path / 'evil.txt').exists()
    assert not (cfg.deploy_root / 'evil.txt').exists()
    assert not list(cfg.deploy_root.glob('.monitor-dist-staging-*'))


def test_zip_symlink_rejected(tmp_path):
    cfg = _cfg(tmp_path)
    manager = DeployManager(cfg)
    data = _zip_bytes({'index.html': b'x', 'assets/a.js': b'y'}, symlinks={'assets/link': '/etc/passwd'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, data)
    assert exc.value.code == 'DIST_SYMLINK'
    assert not (cfg.deploy_root / 'dist').exists()


def test_zip_limits_invalid_and_layout(tmp_path):
    cfg = _cfg(tmp_path, upload_mb=0, max_uncompressed_mb=1, max_files=2)
    # upload_mb=0 仅由 manager 直接调用时被 content_length 上限拦截（413）
    manager = DeployManager(cfg)
    good = _zip_bytes({'index.html': b'x', 'assets/a.js': b'y'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, good)
    assert exc.value.code == 'UPLOAD_TOO_LARGE' and exc.value.status == 413

    cfg = _cfg(tmp_path, max_uncompressed_mb=1, max_files=2)
    manager = DeployManager(cfg)
    with pytest.raises(DeployError) as exc:
        _upload(manager, b'not a zip')
    assert exc.value.code == 'DIST_INVALID'
    too_many = _zip_bytes({'index.html': b'x', 'assets/a.js': b'y', 'assets/b.js': b'z'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, too_many)
    assert exc.value.code == 'DIST_TOO_MANY_FILES'
    too_big = _zip_bytes({'index.html': b'x' * 1_200_000, 'assets/a.js': b'y'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, too_big)
    assert exc.value.code == 'DIST_TOO_LARGE'
    no_layout = _zip_bytes({'foo/index.html': b'x', 'foo/assets/a.js': b'y'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, no_layout)
    assert exc.value.code == 'DIST_LAYOUT'
    with pytest.raises(DeployError) as exc:
        manager.upload_dist(io.BytesIO(b''), 0)
    assert exc.value.code == 'UPLOAD_INVALID'
    with pytest.raises(DeployError) as exc:
        manager.upload_dist(io.BytesIO(b'x'), 10)
    assert exc.value.code == 'UPLOAD_INCOMPLETE'


def test_swap_failure_restores_old_dist(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    old_dist = cfg.deploy_root / 'dist'
    old_dist.mkdir()
    (old_dist / 'index.html').write_text('old', encoding='utf-8')
    manager = DeployManager(cfg)
    orig_rename = Path.rename

    def flaky_rename(self, target):
        if Path(target) == old_dist and self.name.startswith('.monitor-dist-staging-'):
            raise OSError('simulated rename failure')
        return orig_rename(self, target)

    monkeypatch.setattr(Path, 'rename', flaky_rename)
    data = _zip_bytes({'index.html': b'new', 'assets/a.js': b'x'})
    with pytest.raises(DeployError) as exc:
        _upload(manager, data)
    assert exc.value.code == 'DIST_SWAP_FAILED'
    assert (old_dist / 'index.html').read_text(encoding='utf-8') == 'old'
    assert not list(cfg.deploy_root.glob('.monitor-dist-backup-*'))
    assert not list(cfg.deploy_root.glob('.monitor-dist-staging-*'))


def test_operation_busy_and_disabled(tmp_path):
    cfg = _cfg(tmp_path)
    manager = DeployManager(cfg)
    data = _zip_bytes({'index.html': b'x', 'assets/a.js': b'y'})
    with manager.operation():
        with pytest.raises(DeployError) as exc:
            _upload(manager, data)
        assert exc.value.code == 'DEPLOY_BUSY' and exc.value.status == 409
        # status 不占操作锁，可在部署/配置执行期间读取
        assert manager.status()['start']['status'] == 'never'

    disabled = DeployManager(_cfg(tmp_path, enabled=False))
    with pytest.raises(DeployError) as exc:
        disabled.status()
    assert exc.value.code == 'DEPLOY_DISABLED' and exc.value.status == 403
    with pytest.raises(DeployError) as exc:
        disabled.git_pull()
    assert exc.value.code == 'DEPLOY_DISABLED'


def _git(cwd: Path, *args: str):
    return subprocess.run(['git', *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True,
                          encoding='utf-8', errors='replace')


def _make_git_pair(tmp_path):
    remote = tmp_path / 'remote.git'
    job = tmp_path / 'job'
    pusher = tmp_path / 'pusher'
    run_kwargs = {'check': True, 'capture_output': True, 'text': True,
                  'encoding': 'utf-8', 'errors': 'replace'}
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(remote)], **run_kwargs)
    subprocess.run(['git', 'clone', str(remote), str(job)], **run_kwargs)
    for repo in (job,):
        _git(repo, 'config', 'user.email', 'test@example.com')
        _git(repo, 'config', 'user.name', 'Test')
    (job / 'version.txt').write_text('v1\n', encoding='utf-8')
    _git(job, 'add', 'version.txt')
    _git(job, 'commit', '-m', 'v1')
    _git(job, 'push', '-u', 'origin', 'main')
    subprocess.run(['git', 'clone', str(remote), str(pusher)], **run_kwargs)
    _git(pusher, 'config', 'user.email', 'test@example.com')
    _git(pusher, 'config', 'user.name', 'Test')
    return remote, job, pusher


git_required = pytest.mark.skipif(shutil.which('git') is None, reason='git unavailable')


@git_required
def test_git_pull_fast_forward_and_dirty_guard(tmp_path):
    _remote, job, pusher = _make_git_pair(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.deploy_root = job
    manager = DeployManager(cfg)
    (pusher / 'version.txt').write_text('v2\n', encoding='utf-8')
    _git(pusher, 'add', 'version.txt')
    _git(pusher, 'commit', '-m', 'v2')
    _git(pusher, 'push')
    res = manager.git_pull()
    assert res['ok'] is True and res['commit']
    assert (job / 'version.txt').read_text(encoding='utf-8') == 'v2\n'

    # 有未提交已跟踪改动 -> GIT_DIRTY 拒绝；未跟踪文件不影响
    (job / 'untracked.txt').write_text('ok', encoding='utf-8')
    (pusher / 'version.txt').write_text('v3\n', encoding='utf-8')
    _git(pusher, 'add', 'version.txt')
    _git(pusher, 'commit', '-m', 'v3')
    _git(pusher, 'push')
    (job / 'version.txt').write_text('local-dirty\n', encoding='utf-8')
    with pytest.raises(DeployError) as exc:
        manager.git_pull()
    assert exc.value.code == 'GIT_DIRTY' and exc.value.status == 409
    assert (job / 'version.txt').read_text(encoding='utf-8') == 'local-dirty\n'


@git_required
def test_git_pull_non_fast_forward_fails(tmp_path):
    _remote, job, pusher = _make_git_pair(tmp_path)
    cfg = _cfg(tmp_path)
    cfg.deploy_root = job
    manager = DeployManager(cfg)
    _git(job, 'config', 'pull.ff', 'true')
    (job / 'local.txt').write_text('local\n', encoding='utf-8')
    _git(job, 'add', 'local.txt')
    _git(job, 'commit', '-m', 'local')
    (pusher / 'version.txt').write_text('remote\n', encoding='utf-8')
    _git(pusher, 'add', 'version.txt')
    _git(pusher, 'commit', '-m', 'remote')
    _git(pusher, 'push')
    with pytest.raises(DeployError) as exc:
        manager.git_pull()
    assert exc.value.code == 'GIT_PULL_FAILED' and exc.value.status == 500


def test_git_errors_and_redaction(tmp_path):
    cfg = _cfg(tmp_path)
    manager = DeployManager(cfg)
    with pytest.raises(DeployError) as exc:
        manager.git_pull()
    assert exc.value.code == 'GIT_FAILED'
    assert 'secret-token' not in _redact('fatal: https://user:secret-token@example.com/repo.git')
    assert '***@example.com' in _redact('https://user:pw@example.com/x')
    long_text = _redact('x' * 20000)
    assert len(long_text) < 20000 and '输出已截断' in long_text

    def timeout_run(argv, cwd, timeout):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    manager._run = timeout_run
    with pytest.raises(DeployError) as exc:
        manager._git(['pull'], 5)
    assert exc.value.code == 'GIT_TIMEOUT' and exc.value.status == 504


bash_ok = shutil.which('bash') is not None


def _bash_works() -> bool:
    return bash_ok


@pytest.mark.skipif(not _bash_works(), reason='bash unavailable')
def test_start_requires_script_dist_and_port_guard(tmp_path):
    cfg = _cfg(tmp_path)
    manager = DeployManager(cfg)
    with pytest.raises(DeployError) as exc:
        manager.start()
    assert exc.value.code == 'START_SCRIPT_MISSING'
    (cfg.deploy_root / 'start.sh').write_text(
        '#!/usr/bin/env bash\necho hi\n', encoding='utf-8', newline='\n')
    with pytest.raises(DeployError) as exc:
        manager.start()
    assert exc.value.code == 'START_DIST_MISSING'
    dist = cfg.deploy_root / 'dist'
    dist.mkdir()
    (dist / 'index.html').write_text('x', encoding='utf-8')
    cfg.port = 8080
    with pytest.raises(DeployError) as exc:
        manager.start()
    assert exc.value.code == 'START_PORT_CONFLICT'
    cfg.port = 18080
    with pytest.raises(DeployError) as exc:
        manager.start()
    assert exc.value.code == 'START_PORT_CONFLICT'


@pytest.mark.skipif(not _bash_works(), reason='bash unavailable')
def test_start_one_click_and_log_tail(tmp_path):
    cfg = _cfg(tmp_path)
    root = cfg.deploy_root
    (root / 'dist').mkdir()
    (root / 'dist' / 'index.html').write_text('x', encoding='utf-8')
    (root / 'start.sh').write_text(
        '#!/usr/bin/env bash\necho "stub-start args:$*"\nexit 0\n',
        encoding='utf-8', newline='\n')
    manager = DeployManager(cfg)
    res = manager.start()
    assert res['ok'] is True and res['start']['status'] == 'running'
    deadline = time.time() + 8
    st = None
    while time.time() < deadline:
        st = manager.status()
        if st['start']['status'] != 'running':
            break
        time.sleep(0.05)
    assert st and st['start']['status'] == 'exited'
    assert st['start']['exit_code'] == 0 and st['start']['pid']
    assert st['start']['finished_at'] is not None
    tail = manager.start_log_tail(offset=-1, limit=50)
    joined = '\n'.join(tail['lines'])
    assert 'deploy start' in joined
    assert 'stub-start args:--skip-build' in joined
    assert st['start']['log_file'] == str(manager.start_log_path)


@pytest.mark.skipif(not _bash_works(), reason='bash unavailable')
def test_start_rejects_running_duplicate(tmp_path):
    cfg = _cfg(tmp_path)
    root = cfg.deploy_root
    (root / 'dist').mkdir()
    (root / 'dist' / 'index.html').write_text('x', encoding='utf-8')
    (root / 'start.sh').write_text(
        '#!/usr/bin/env bash\necho running\nsleep 1\nexit 0\n',
        encoding='utf-8', newline='\n')
    manager = DeployManager(cfg)
    manager.start()
    try:
        with pytest.raises(DeployError) as exc:
            manager.start()
        assert exc.value.code == 'START_RUNNING'
        deadline = time.time() + 6
        while time.time() < deadline:
            if manager.status()['start']['status'] != 'running':
                break
            time.sleep(0.05)
        assert manager.status()['start']['status'] == 'exited'
    finally:
        with manager._state_lock:
            proc = manager._proc
        if proc is not None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
