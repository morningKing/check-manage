"""独立监控 HTTP 服务：token 鉴权 API + 静态页 + 日志跟尾。"""
from __future__ import annotations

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

from monitor.config import (LOG_FILE_NAMES, LOG_FILE_ORDER, known_history_metrics,
                            load_config)
from monitor.log_tail import DEFAULT_LIMIT, MAX_LIMIT, read_tail
from monitor.service import MonitorService
from monitor.store import MonitorStore

logger = logging.getLogger('monitor')
STATIC_DIR = Path(__file__).resolve().parent / 'static'
_STATIC_FILES = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}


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
            return self._error(404, 'not found')
        return self._error(404, 'not found')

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


def create_server(cfg, service) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((cfg.host, cfg.port), MonitorRequestHandler)
    server.daemon_threads = True
    server.monitor_cfg = cfg
    server.monitor_service = service
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s [%(name)s] %(message)s')
    cfg = load_config()
    store = MonitorStore(cfg.db_path)
    service = MonitorService(cfg, store)
    httpd = create_server(cfg, service)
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
