"""独立监控 HTTP 服务：token 鉴权 API + 静态页 + 日志跟尾。"""
from __future__ import annotations

import dataclasses
import json
import logging
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import env_editor
from monitor.config import (LOG_FILE_NAMES, LOG_FILE_ORDER, known_history_metrics,
                            load_config, validate_monitor_token)
from monitor.deploy import DeployError, DeployManager
from monitor.env_editor import EnvEditorError
from monitor.log_tail import DEFAULT_LIMIT, MAX_LIMIT, read_tail
from monitor.service import MonitorService
from monitor.store import MonitorStore

logger = logging.getLogger('monitor')
STATIC_DIR = Path(__file__).resolve().parent / 'static'
_STATIC_FILES = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}
_MAX_JSON_BODY = 1024 * 1024


class _RequestError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def check_token(header: str | None, x_token: str | None, expected: str) -> bool:
    if not expected:
        return False
    supplied = ''
    if header and header.startswith('Bearer '):
        supplied = header[7:].strip()
    if not supplied and x_token:
        # Authorization 非 Bearer（或 Bearer 为空）时仍回退到 X-Monitor-Token
        supplied = x_token.strip()
    if not supplied:
        return False
    try:
        # HTTP 头按 latin-1 解码，可能含非 ASCII 字符；统一按 UTF-8 字节比较，
        # 避免 secrets.compare_digest(str, str) 对非 ASCII 抛 TypeError。
        return secrets.compare_digest(supplied.encode('utf-8', 'surrogateescape'),
                                      expected.encode('utf-8', 'surrogateescape'))
    except (TypeError, UnicodeError):
        return False


def log_files_payload(cfg) -> dict:
    files = []
    st = cfg.stack
    for key in LOG_FILE_ORDER:
        path = st.log_files.get(key, '')
        p = Path(path)
        try:
            exists = p.is_file()
            size = p.stat().st_size if exists else 0
        except OSError:
            size, exists = 0, False
        files.append({'name': key, 'label': st.log_labels.get(key, LOG_FILE_NAMES.get(key, key)),
                      'exists': exists, 'size': size})
    return {'files': files}


class MonitorRequestHandler(BaseHTTPRequestHandler):
    server_version = 'CheckManageMonitor/1.0'

    def log_message(self, fmt, *args):
        logger.info('%s - %s', self.address_string(), fmt % args)

    def _cfg(self):
        return self.server.monitor_cfg

    def _service(self):
        return self.server.monitor_service

    def _deploy(self):
        return self.server.monitor_deploy

    def _send(self, status: int, body: bytes, content_type: str,
              extra_headers: dict | None = None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict):
        self._send(status, json.dumps(data, ensure_ascii=False).encode('utf-8'),
                   'application/json; charset=utf-8')

    def _error(self, status: int, message: str):
        self._json(status, {'error': message})

    def _deploy_error(self, status: int, code: str, message: str):
        self._json(status, {'error': message, 'code': code})

    def _content_length(self) -> int | None:
        raw = self.headers.get('Content-Length')
        if raw is None or str(raw).strip() == '':
            return None
        try:
            value = int(str(raw).strip())
        except ValueError:
            raise _RequestError(400, 'INVALID_CONTENT_LENGTH', 'Content-Length 非法')
        if value < 0:
            raise _RequestError(400, 'INVALID_CONTENT_LENGTH', 'Content-Length 非法')
        return value

    def _read_json(self, max_bytes: int = _MAX_JSON_BODY) -> dict:
        length = self._content_length()
        if length is None or length <= 0:
            raise _RequestError(400, 'INVALID_BODY', '请求体不能为空')
        if length > max_bytes:
            raise _RequestError(413, 'BODY_TOO_LARGE', '请求体过大')
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise _RequestError(400, 'INVALID_BODY', '请求体不完整')
        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _RequestError(400, 'INVALID_JSON', '请求体不是合法 JSON')
        if not isinstance(data, dict):
            raise _RequestError(400, 'INVALID_JSON', '请求体必须是 JSON 对象')
        return data

    def _authorized(self) -> bool:
        cfg = self._cfg()
        return check_token(self.headers.get('Authorization'),
                           self.headers.get('X-Monitor-Token'), cfg.token)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path in _STATIC_FILES:
            target = STATIC_DIR / _STATIC_FILES[path]
            if not target.is_file():
                return self._error(404, 'not found')
            ctype = {'index.html': 'text/html; charset=utf-8',
                     'app.js': 'application/javascript; charset=utf-8',
                     'style.css': 'text/css; charset=utf-8'}[target.name]
            return self._send(200, target.read_bytes(), ctype)
        if path == '/api/healthz':
            return self._json(200, {'ok': True, 'ts': int(time.time())})
        if path.startswith('/api/'):
            if not self._authorized():
                return self._error(401, 'unauthorized')
            if path == '/api/overview':
                return self._json(200, self._service().latest_overview())
            if path == '/api/alerts':
                try:
                    limit = int((query.get('limit') or ['100'])[0])
                except ValueError:
                    return self._error(400, 'limit 必须是整数')
                if limit < 1 or limit > 1000:
                    return self._error(400, 'limit 1..1000')
                events = self._service().store.recent_alert_events(limit)
                return self._json(200, {'events': events})
            if path == '/api/crashes':
                try:
                    limit = int((query.get('limit') or ['20'])[0])
                except ValueError:
                    return self._error(400, 'limit 必须是整数')
                if limit < 1 or limit > 100:
                    return self._error(400, 'limit 1..100')
                svc = self._service()
                recent_fn = getattr(svc, 'recent_crashes', None)
                incidents = (recent_fn(limit) if callable(recent_fn)
                             else svc.store.recent_crash_incidents(limit))
                return self._json(200, {'incidents': incidents})
            if path == '/api/history':
                metrics = [m.strip() for m in (query.get('metrics') or [''])[0].split(',') if m.strip()]
                if not metrics or len(metrics) > 8:
                    return self._error(400, 'metrics 1..8 个')
                try:
                    snapshot = self._service().latest_overview()
                except Exception:  # noqa: BLE001
                    snapshot = None
                allowed = known_history_metrics(self._cfg(), snapshot)
                for metric in metrics:
                    if len(metric) > 80 or metric not in allowed:
                        return self._error(400, f'非法 metric: {metric}')
                range_key = (query.get('range') or ['15m'])[0]
                try:
                    data = self._service().history(metrics, range_key)
                except ValueError as exc:
                    return self._error(400, str(exc))
                return self._json(200, data)
            if path == '/api/logs/files':
                return self._json(200, log_files_payload(self._cfg()))
            if path == '/api/logs/tail':
                return self._tail(query)
            if path == '/api/threads':
                return self._threads_get(query)
            if path.startswith('/api/threads/snapshots/'):
                return self._thread_snapshot_get(path)
            if path.startswith('/api/deploy/') or path == '/api/config/env':
                return self._ops_get(path, query)
            return self._error(404, 'not found')
        return self._error(404, 'not found')

    def _threads_get(self, query: dict):
        svc = self._service()
        view_fn = getattr(svc, 'threads_view', None)
        if not callable(view_fn):
            return self._error(404, 'not found')
        role = (query.get('role') or [''])[0].strip()
        if role and role not in ('backend', 'openapi', 'proxy'):
            return self._error(400, 'role 只支持 backend / openapi / proxy')
        try:
            data = view_fn(role or None)
        except Exception:  # noqa: BLE001
            logger.exception('threads view failed')
            return self._error(500, '读取线程快照失败')
        if role:
            return self._json(200, data if isinstance(data, dict) else {'role': role})
        out = dict(data if isinstance(data, dict) else {})
        store = getattr(svc, 'store', None)
        if store is not None and hasattr(store, 'recent_thread_snapshots'):
            try:
                out['snapshots'] = store.recent_thread_snapshots(30)
            except Exception:  # noqa: BLE001
                out['snapshots'] = []
        else:
            out['snapshots'] = []
        return self._json(200, out)

    def _thread_snapshot_get(self, path: str):
        raw_id = path.rsplit('/', 1)[-1]
        try:
            snapshot_id = int(raw_id)
        except (TypeError, ValueError):
            return self._error(400, '快照 id 必须是整数')
        svc = self._service()
        store = getattr(svc, 'store', None)
        if store is None or not hasattr(store, 'get_thread_snapshot'):
            return self._error(404, 'not found')
        try:
            snapshot = store.get_thread_snapshot(snapshot_id)
        except Exception:  # noqa: BLE001
            logger.exception('thread snapshot read failed id=%s', snapshot_id)
            return self._error(500, '读取线程快照失败')
        if not snapshot:
            return self._error(404, '快照不存在')
        return self._json(200, snapshot)

    def _thread_capture_post(self):
        length = self._content_length()
        body = {}
        if length:
            if length > _MAX_JSON_BODY:
                raise _RequestError(413, 'BODY_TOO_LARGE', '请求体过大')
            body = self._read_json()
        extra = sorted(set(body) - {'role'})
        if extra:
            raise _RequestError(400, 'INVALID_PARAMS', f'不支持的字段: {", ".join(extra)}')
        role = body.get('role') or None
        if role is not None and role not in ('backend', 'openapi', 'proxy'):
            raise _RequestError(400, 'INVALID_PARAMS', 'role 只支持 backend / openapi / proxy')
        svc = self._service()
        fn = getattr(svc, 'capture_thread_snapshot', None)
        if not callable(fn):
            return self._error(404, 'not found')
        try:
            metas = fn(role=role, trigger='manual') or []
        except Exception:  # noqa: BLE001
            logger.exception('manual thread capture failed role=%s', role)
            return self._error(500, '抓取线程快照失败')
        return self._json(200, {'ok': True, 'snapshots': metas})

    def _ops_get(self, path: str, query: dict):
        try:
            if not self._cfg().deploy_enabled:
                raise DeployError('DEPLOY_DISABLED', '部署与配置修改功能已禁用（DEPLOY_ENABLED=0）', 403)
            if path == '/api/deploy/status':
                return self._json(200, self._deploy().status())
            if path == '/api/deploy/start-log':
                try:
                    offset = int((query.get('offset') or ['-1'])[0])
                    limit = int((query.get('limit') or ['200'])[0])
                except ValueError:
                    return self._deploy_error(400, 'INVALID_PARAMS', 'offset/limit 必须是整数')
                if offset < -1 or limit < 1 or limit > MAX_LIMIT:
                    return self._deploy_error(400, 'INVALID_PARAMS', f'offset≥-1；limit 1..{MAX_LIMIT}')
                result = self._deploy().start_log_tail(offset=offset, limit=limit)
                result['file'] = 'deploy-start'
                return self._json(200, result)
            if path == '/api/config/env':
                return self._json(200, env_editor.list_env_files(self._cfg()))
            return self._error(404, 'not found')
        except (DeployError, EnvEditorError) as exc:
            return self._deploy_error(exc.status, exc.code, exc.message)
        except Exception:  # noqa: BLE001
            logger.exception('ops GET failed path=%s', path)
            return self._deploy_error(500, 'INTERNAL_ERROR', '操作失败，请查看监控日志')

    def do_POST(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if not path.startswith('/api/'):
            return self._error(404, 'not found')
        if not self._authorized():
            return self._error(401, 'unauthorized')
        try:
            if path == '/api/threads/capture':
                return self._thread_capture_post()
            if path == '/api/deploy/git-pull':
                self._ensure_deploy_enabled()
                return self._json(200, self._deploy().git_pull())
            if path == '/api/deploy/start':
                self._ensure_deploy_enabled()
                return self._json(200, self._deploy().start())
            if path == '/api/deploy/dist':
                self._ensure_deploy_enabled()
                length = self._content_length()
                if length is None:
                    raise _RequestError(400, 'UPLOAD_INVALID', '缺少 Content-Length')
                result = self._deploy().upload_dist(self.rfile, length)
                return self._json(200, result)
            if path == '/api/config/env':
                self._ensure_deploy_enabled()
                return self._config_put()
            return self._error(404, 'not found')
        except (DeployError, EnvEditorError) as exc:
            return self._deploy_error(exc.status, exc.code, exc.message)
        except _RequestError as exc:
            return self._deploy_error(exc.status, exc.code, exc.message)
        except Exception:  # noqa: BLE001
            logger.exception('ops POST failed path=%s', path)
            return self._deploy_error(500, 'INTERNAL_ERROR', '操作失败，请查看监控日志')

    def _ensure_deploy_enabled(self) -> None:
        if not self._cfg().deploy_enabled:
            raise DeployError('DEPLOY_DISABLED', '部署与配置修改功能已禁用（DEPLOY_ENABLED=0）', 403)

    def _config_put(self):
        body = self._read_json()
        allowed = {'file', 'expected_mtime_ms', 'updates', 'unset'}
        extra = sorted(set(body) - allowed)
        if extra:
            raise _RequestError(400, 'INVALID_PARAMS', f'不支持的字段: {", ".join(extra)}')
        file_id = body.get('file')
        if file_id not in env_editor.ENV_FILE_IDS:
            raise EnvEditorError('ENV_INVALID_FILE', 'file 只支持 server / monitor')
        expected = body.get('expected_mtime_ms')
        updates = body.get('updates', {})
        unset = body.get('unset', [])
        cfg = self._cfg()
        with self._deploy().operation():
            path, label = env_editor.env_file_target(cfg, file_id)
            if file_id == 'monitor':
                if isinstance(unset, list) and 'MONITOR_TOKEN' in unset:
                    raise EnvEditorError('ENV_PROTECTED_KEY', 'MONITOR_TOKEN 不允许删除', 400)
                if isinstance(updates, dict) and 'MONITOR_TOKEN' in updates:
                    try:
                        validate_monitor_token(updates['MONITOR_TOKEN'])
                    except ValueError as exc:
                        raise EnvEditorError('ENV_WEAK_TOKEN', str(exc), 400)
            view = env_editor.update_env_file(
                path, file_id, updates, unset, expected, label=label)
        reloaded = None
        if file_id == 'server':
            reload_fn = getattr(self._service(), 'reload_stack_config', None)
            if callable(reload_fn):
                try:
                    reloaded = bool(reload_fn())
                except Exception:  # noqa: BLE001
                    logger.exception('stack config reload failed after env save')
                    reloaded = False
                if reloaded:
                    svc_cfg = getattr(self._service(), 'cfg', None)
                    if svc_cfg is not None:
                        # 刷新日志跟尾/页面探针读取的 stack（token/部署开关等
                        # 监控进程自身配置仍由重启生效，不从 server 段覆盖）。
                        self.server.monitor_cfg = dataclasses.replace(
                            cfg, stack=svc_cfg.stack, thresholds=svc_cfg.thresholds)
                        deploy_obj = self._deploy()
                        if hasattr(deploy_obj, 'cfg'):
                            deploy_obj.cfg = self.server.monitor_cfg
        if isinstance(updates, dict):
            logger.info('config env updated file=%s keys=%s unset=%s reloaded=%s',
                        file_id,
                        sorted(str(k) for k in updates.keys()),
                        sorted(str(k) for k in unset) if isinstance(unset, list) else [],
                        reloaded)
        view.pop('label', None)
        view['ok'] = True
        view['file'] = file_id
        view['restartRequired'] = 'project' if file_id == 'server' else 'monitor'
        if reloaded is not None:
            view['stackReloaded'] = reloaded
        return self._json(200, view)

    def _tail(self, query: dict):
        name = (query.get('file') or [''])[0].strip()
        if name not in LOG_FILE_ORDER:
            return self._error(400, f"file 只支持 {' / '.join(LOG_FILE_ORDER)}")
        try:
            offset = int((query.get('offset') or ['-1'])[0])
            limit = int((query.get('limit') or [str(DEFAULT_LIMIT)])[0])
        except ValueError:
            return self._error(400, 'offset/limit 必须是整数')
        if offset < -1 or limit < 1 or limit > MAX_LIMIT:
            return self._error(400, f'offset≥-1；limit 1..{MAX_LIMIT}')
        path = self._cfg().stack.log_files.get(name, '')
        try:
            result = read_tail(path, offset=offset, limit=limit)
        except Exception:
            logger.exception('log tail failed file=%s', name)
            return self._error(500, '读取日志失败')
        result['file'] = name
        return self._json(200, result)


def create_server(cfg, service, deploy=None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((cfg.host, cfg.port), MonitorRequestHandler)
    server.daemon_threads = True
    server.monitor_cfg = cfg
    server.monitor_service = service
    if deploy is None:
        deploy = getattr(service, 'deploy', None) or DeployManager(cfg)
    server.monitor_deploy = deploy
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s [%(name)s] %(message)s')
    cfg = load_config()
    store = MonitorStore(cfg.db_path)
    deploy = DeployManager(cfg)
    service = MonitorService(cfg, store, deploy=deploy)
    httpd = create_server(cfg, service, deploy=deploy)
    service.start()
    logger.info('monitor listening on http://%s:%s (sampling %.1fs)',
                cfg.host, cfg.port, cfg.sample_interval)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
        httpd.server_close()


if __name__ == '__main__':
    main()
