"""项目部署操作：git pull、dist 压缩包安全解压与一键启动。"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

from monitor.log_tail import read_tail

_UPLOAD_CHUNK = 64 * 1024
_SAFE_ZIP_PREFIX_RE = re.compile(r'^[A-Za-z]:')
_URL_CREDS_RE = re.compile(r'([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@')
_MAX_OUTPUT_CHARS = 16000
_START_CLEAN_PORTS = frozenset({8080, 3001, 3003, 3004, 1234})


class DeployError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _redact(text: str) -> str:
    cleaned = _URL_CREDS_RE.sub(r'\1***@', str(text or ''))
    if len(cleaned) > _MAX_OUTPUT_CHARS:
        return cleaned[:_MAX_OUTPUT_CHARS] + '\n…[输出已截断]'
    return cleaned


def _now_ms() -> int:
    return int(time.time() * 1000)


def _is_within(root: Path, target: Path) -> bool:
    try:
        return os.path.commonpath([str(root.resolve()), str(target.resolve())]) == str(root.resolve())
    except (ValueError, OSError):
        return False


class DeployManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg.deploy_root)
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc = None
        self._state = {
            'status': 'never',
            'pid': None,
            'started_at': None,
            'finished_at': None,
            'exit_code': None,
        }
        self.start_log_path = Path(cfg.db_path).parent / 'deploy-start.log'

    # ---- operation lock / state ----
    def _ensure_enabled(self) -> None:
        if not self.cfg.deploy_enabled:
            raise DeployError('DEPLOY_DISABLED', '部署与配置修改功能已禁用（DEPLOY_ENABLED=0）', 403)

    @contextmanager
    def operation(self):
        self._ensure_enabled()
        if not self._lock.acquire(blocking=False):
            raise DeployError('DEPLOY_BUSY', '已有部署/配置操作正在进行，请稍后重试', 409)
        try:
            yield
        finally:
            self._lock.release()

    def _poll_proc(self) -> None:
        with self._state_lock:
            proc = self._proc
            if proc is None:
                return
            try:
                code = proc.poll()
            except Exception:  # noqa: BLE001
                code = None
            if code is None:
                return
            self._state['exit_code'] = code
            self._state['finished_at'] = _now_ms()
            self._state['status'] = 'exited' if code == 0 else 'failed'
            self._proc = None

    def _start_view(self) -> dict:
        self._poll_proc()
        with self._state_lock:
            view = dict(self._state)
        view['log_file'] = str(self.start_log_path)
        return view

    def _dist_view(self) -> dict:
        dist_dir = self.root / 'dist'
        index = dist_dir / 'index.html'
        try:
            exists = dist_dir.is_dir()
            index_html = index.is_file()
            mtime_ms = int(index.stat().st_mtime * 1000) if index_html else 0
        except OSError:
            exists, index_html, mtime_ms = False, False, 0
        return {'exists': exists, 'index_html': index_html, 'mtime_ms': mtime_ms}

    def status(self) -> dict:
        self._ensure_enabled()
        return {
            'enabled': True,
            'deploy_root': str(self.root),
            'dist': self._dist_view(),
            'start': self._start_view(),
        }

    # ---- git pull ----
    def _run(self, argv: list[str], cwd: Path, timeout: float):
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'
        env['GCM_INTERACTIVE'] = 'never'
        return subprocess.run(
            argv, cwd=str(cwd), capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=timeout, env=env,
            check=False, shell=False,
        )

    def _git(self, args: list[str], timeout: float):
        argv = ['git', '-C', str(self.root), *args]
        try:
            return self._run(argv, self.root, timeout)
        except FileNotFoundError:
            raise DeployError('GIT_NOT_FOUND', '未找到 git 命令', 500)
        except subprocess.TimeoutExpired:
            raise DeployError('GIT_TIMEOUT', f'git 命令超时（{int(timeout)}s）', 504)

    @staticmethod
    def _proc_text(proc) -> str:
        out = proc.stdout
        err = proc.stderr
        if isinstance(out, bytes):
            out = out.decode('utf-8', errors='replace')
        if isinstance(err, bytes):
            err = err.decode('utf-8', errors='replace')
        return _redact((out or '') + (('\n' if out and err else '') + err if err else ''))

    def git_pull(self) -> dict:
        with self.operation():
            if not self.root.is_dir():
                raise DeployError('DEPLOY_ROOT_MISSING', f'部署根目录不存在: {self.root}', 409)
            status_proc = self._git(['status', '--porcelain', '--untracked-files=no'], timeout=30)
            if status_proc.returncode != 0:
                raise DeployError('GIT_FAILED', f'git status 失败: {self._proc_text(status_proc)}', 500)
            dirty = [line for line in (status_proc.stdout or '').splitlines() if line.strip()]
            if dirty:
                raise DeployError(
                    'GIT_DIRTY',
                    f'工作区存在 {len(dirty)} 个未提交的已跟踪改动，请先提交或清理后再拉取',
                    409,
                )
            pull_proc = self._git(['pull', '--ff-only'], timeout=self.cfg.deploy_git_timeout_sec)
            output = self._proc_text(pull_proc)
            if pull_proc.returncode != 0:
                raise DeployError('GIT_PULL_FAILED', f'git pull 失败（仅允许快进）: {output}', 500)
            commit = ''
            try:
                rev = self._git(['rev-parse', '--short', 'HEAD'], timeout=10)
                if rev.returncode == 0:
                    commit = (rev.stdout or '').strip()
            except DeployError:
                commit = ''
            return {'ok': True, 'output': output, 'commit': commit}

    # ---- dist zip upload ----
    def _limits(self) -> tuple[int, int, int]:
        return (
            int(self.cfg.deploy_upload_max_mb) * 1024 * 1024,
            int(self.cfg.deploy_dist_max_uncompressed_mb) * 1024 * 1024,
            int(self.cfg.deploy_dist_max_files),
        )

    def _receive_upload(self, stream, content_length) -> Path:
        max_upload_bytes, _max_uncompressed, _max_files = self._limits()
        if not isinstance(content_length, int) or isinstance(content_length, bool) or content_length <= 0:
            raise DeployError('UPLOAD_INVALID', '缺少有效的压缩包上传内容', 400)
        if content_length > max_upload_bytes:
            raise DeployError(
                'UPLOAD_TOO_LARGE',
                f'压缩包超过上传上限（{self.cfg.deploy_upload_max_mb} MB）',
                413,
            )
        tmp_dir = Path(self.cfg.db_path).parent / 'tmp'
        tmp_dir.mkdir(parents=True, exist_ok=True)
        zip_path = tmp_dir / f'upload-{secrets.token_hex(8)}.zip'
        remaining = content_length
        try:
            with zip_path.open('wb') as out:
                while remaining > 0:
                    chunk = stream.read(min(_UPLOAD_CHUNK, remaining))
                    if not chunk:
                        raise DeployError('UPLOAD_INCOMPLETE', '上传内容不完整', 400)
                    out.write(chunk)
                    remaining -= len(chunk)
        except DeployError:
            zip_path.unlink(missing_ok=True)
            raise
        except OSError as exc:
            zip_path.unlink(missing_ok=True)
            raise DeployError('UPLOAD_FAILED', f'接收上传失败: {exc.strerror or exc}', 500)
        return zip_path

    def _extract_zip(self, zip_path: Path, staging: Path) -> tuple[int, int]:
        _max_upload, max_uncompressed, max_files = self._limits()
        try:
            zf = zipfile.ZipFile(zip_path)
        except (zipfile.BadZipFile, OSError):
            raise DeployError('DIST_INVALID', '上传文件不是合法的 zip 压缩包', 400)
        with zf:
            infos = zf.infolist()
            if len(infos) > max_files:
                raise DeployError(
                    'DIST_TOO_MANY_FILES',
                    f'压缩包文件数超过上限（{max_files}）',
                    400,
                )
            declared = sum(int(info.file_size or 0) for info in infos)
            if declared > max_uncompressed:
                raise DeployError(
                    'DIST_TOO_LARGE',
                    f'压缩包解压后体积超过上限（{self.cfg.deploy_dist_max_uncompressed_mb} MB）',
                    400,
                )
            staging_root = staging.resolve()
            total_actual = 0
            file_count = 0
            for info in infos:
                name = str(info.filename or '').replace('\\', '/')
                if '\0' in name or name.startswith('/') or _SAFE_ZIP_PREFIX_RE.match(name):
                    raise DeployError('DIST_INVALID_PATH', f'压缩包包含非法路径: {name!r}', 400)
                segments = [seg for seg in name.split('/') if seg != '']
                if not segments:
                    continue
                if any(seg == '..' for seg in segments) or any(':' in seg for seg in segments):
                    raise DeployError('DIST_INVALID_PATH', f'压缩包包含非法路径: {name!r}', 400)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise DeployError('DIST_SYMLINK', f'压缩包禁止包含符号链接: {name!r}', 400)
                if info.flag_bits & 0x1:
                    raise DeployError('DIST_INVALID', '不支持加密的 zip 压缩包', 400)
                target = (staging / Path(*segments)).resolve()
                if not _is_within(staging_root, target):
                    raise DeployError('DIST_INVALID_PATH', f'压缩包路径越界: {name!r}', 400)
                if info.is_dir() or name.endswith('/'):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, 'r') as src, target.open('wb') as out:
                        while True:
                            chunk = src.read(_UPLOAD_CHUNK)
                            if not chunk:
                                break
                            total_actual += len(chunk)
                            if total_actual > max_uncompressed:
                                raise DeployError(
                                    'DIST_TOO_LARGE',
                                    f'压缩包解压后体积超过上限（{self.cfg.deploy_dist_max_uncompressed_mb} MB）',
                                    400,
                                )
                            out.write(chunk)
                except DeployError:
                    raise
                except (zipfile.BadZipFile, zlib.error, EOFError, OSError,
                        NotImplementedError, RuntimeError):
                    raise DeployError('DIST_INVALID', f'压缩包解压失败或已损坏: {name!r}', 400)
                file_count += 1
            return file_count, total_actual

    def _find_dist_root(self, staging: Path) -> tuple[Path, str]:
        def valid(candidate: Path) -> bool:
            return (candidate / 'index.html').is_file() and (candidate / 'assets').is_dir()

        if valid(staging):
            return staging, 'root'
        nested = staging / 'dist'
        if valid(nested):
            return nested, 'dist'
        raise DeployError(
            'DIST_LAYOUT',
            '压缩包目录结构不符合要求：需在根目录或顶层 dist/ 下包含 index.html 与 assets/',
            400,
        )

    def _swap_dist(self, staging: Path) -> tuple[str, bool]:
        source, layout = self._find_dist_root(staging)
        dist_dir = self.root / 'dist'
        if dist_dir.is_symlink():
            raise DeployError('DIST_SWAP_FAILED', 'dist 目录是符号链接，拒绝替换', 500)
        backup = self.root / f'.monitor-dist-backup-{_now_ms()}-{secrets.token_hex(4)}'
        had_old = dist_dir.exists()
        if had_old:
            try:
                dist_dir.rename(backup)
            except OSError as exc:
                raise DeployError('DIST_SWAP_FAILED', f'备份旧 dist 失败: {exc.strerror or exc}', 500)
        try:
            source.rename(dist_dir)
        except OSError as exc:
            restored = False
            if had_old and backup.exists():
                try:
                    backup.rename(dist_dir)
                    restored = True
                except OSError:
                    restored = False
            suffix = '，旧 dist 已恢复' if restored else ''
            raise DeployError('DIST_SWAP_FAILED', f'替换 dist 失败: {exc.strerror or exc}{suffix}', 500)
        if had_old:
            shutil.rmtree(backup, ignore_errors=True)
        return layout, had_old

    def upload_dist(self, stream, content_length) -> dict:
        with self.operation():
            if not self.root.is_dir():
                raise DeployError('DEPLOY_ROOT_MISSING', f'部署根目录不存在: {self.root}', 409)
            zip_path = self._receive_upload(stream, content_length)
            staging = self.root / f'.monitor-dist-staging-{secrets.token_hex(6)}'
            try:
                staging.mkdir(parents=True, exist_ok=False)
                files, total_bytes = self._extract_zip(zip_path, staging)
                layout, had_old = self._swap_dist(staging)
                return {
                    'ok': True,
                    'files': files,
                    'bytes': total_bytes,
                    'layout': layout,
                    'backup': had_old,
                }
            finally:
                zip_path.unlink(missing_ok=True)
                shutil.rmtree(staging, ignore_errors=True)

    # ---- one-click start ----
    def start(self) -> dict:
        with self.operation():
            self._ensure_enabled()
            if not self.root.is_dir():
                raise DeployError('DEPLOY_ROOT_MISSING', f'部署根目录不存在: {self.root}', 409)
            self._poll_proc()
            with self._state_lock:
                if self._proc is not None or self._state['status'] == 'running':
                    raise DeployError('START_RUNNING', '项目已在启动/运行中', 409)
            clean_ports = set(_START_CLEAN_PORTS) | {
                int(self.cfg.stack.proxy_port), int(self.cfg.stack.openapi_port),
                int(self.cfg.stack.backend_port),
            }
            if int(self.cfg.port) > 0 and int(self.cfg.port) in clean_ports:
                raise DeployError(
                    'START_PORT_CONFLICT',
                    f'监控端口 {self.cfg.port} 与 start.sh 清理端口冲突，拒绝一键启动（避免杀掉监控自身）',
                    409,
                )
            script = self.root / 'start.sh'
            if not script.is_file():
                raise DeployError('START_SCRIPT_MISSING', '部署根目录缺少 start.sh', 409)
            if not (self.root / 'dist' / 'index.html').is_file():
                raise DeployError('START_DIST_MISSING', 'dist/index.html 不存在，请先上传 dist 包或执行构建', 409)
            self.start_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.start_log_path.touch(exist_ok=True)
            header = f"===== deploy start {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n"
            extra: dict = {}
            if os.name == 'nt':
                extra['creationflags'] = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            else:
                extra['start_new_session'] = True
            # Windows 上 CreateProcess 会优先命中 System32\bash.exe（WSL），必须使用
            # PATH 解析出的 bash（Git Bash）来执行仓库的 start.sh。
            bash_exe = shutil.which('bash')
            if not bash_exe:
                raise DeployError('START_FAILED', '未找到 bash，无法执行 start.sh', 500)
            try:
                # 由 bash 自己以追加重定向打开日志：Windows 下把文件句柄直接传给
                # MSYS bash，子进程会从偏移 0 写入覆盖历史日志与本次头部。
                with self.start_log_path.open('ab') as log_fh:
                    log_fh.write(header.encode('utf-8'))
                proc = subprocess.Popen(
                    [bash_exe, '-c', 'exec >>"$1" 2>&1; exec bash start.sh --skip-build',
                     '_', self.start_log_path.as_posix()],
                    cwd=str(self.root), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False, **extra,
                )
            except (FileNotFoundError, OSError) as exc:
                raise DeployError('START_FAILED', f'启动失败: {exc}', 500)
            with self._state_lock:
                self._proc = proc
                self._state = {
                    'status': 'running',
                    'pid': getattr(proc, 'pid', None),
                    'started_at': _now_ms(),
                    'finished_at': None,
                    'exit_code': None,
                }
            return {'ok': True, 'start': self._start_view()}

    def start_log_tail(self, offset: int = -1, limit: int = 200) -> dict:
        self._ensure_enabled()
        return read_tail(str(self.start_log_path), offset=offset, limit=limit)
