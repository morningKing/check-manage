"""端口 + HTTP 健康探针（短超时，含 502 识别）。"""
from __future__ import annotations

import socket
import time
import requests


def _default_port_check(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ServiceCollector:
    def __init__(self, stack, timeout: float = 2.0, http_get=None, port_check=None):
        self.stack = stack
        self.timeout = timeout
        self.http_get = http_get or requests.get
        self.port_check = port_check or _default_port_check

    def _probe_http(self, key, label, url, port, port_host='127.0.0.1',
                    ok_statuses=(200, 401), opener=None):
        t0 = time.perf_counter()
        port_open = bool(self.port_check(port_host, port, 0.5))
        if not port_open:
            return {'label': label, 'status': 'down', 'latency_ms': None,
                    'http_status': None, 'detail': f'端口 {port} 未监听',
                    'port': port, 'port_open': False}
        try:
            resp = self.http_get(url, timeout=self.timeout, allow_redirects=False,
                                  headers={'Accept': 'application/json'})
            latency = round((time.perf_counter() - t0) * 1000, 1)
            status = int(resp.status_code)
            if status in ok_statuses:
                detail = ''
                if opener:
                    detail = opener(resp)
                return {'label': label, 'status': 'ok', 'latency_ms': latency,
                        'http_status': status, 'detail': detail,
                        'port': port, 'port_open': True}
            body = (getattr(resp, 'text', '') or '')[:200].replace('\n', ' ')
            return {'label': label, 'status': 'down', 'latency_ms': latency,
                    'http_status': status,
                    'detail': f'HTTP {status}: {body}', 'port': port, 'port_open': True}
        except Exception as exc:  # noqa: BLE001
            latency = round((time.perf_counter() - t0) * 1000, 1)
            return {'label': label, 'status': 'down', 'latency_ms': latency,
                    'http_status': None, 'detail': f'{type(exc).__name__}: {exc}'[:200],
                    'port': port, 'port_open': True}

    @staticmethod
    def _opencode_version(resp) -> str:
        try:
            data = resp.json() or {}
            return str(data.get('version') or '') if data.get('healthy', True) else 'unhealthy'
        except Exception:
            return ''

    def collect(self) -> dict:
        try:
            st = self.stack
            items = {}
            items['proxy'] = self._probe_http(
                'proxy', 'Proxy', f'http://127.0.0.1:{st.proxy_port}/api/ai/chat/sessions/running-states',
                st.proxy_port)
            items['backend'] = self._probe_http(
                'backend', '主后端', f'{st.backend_url}/ai/chat/sessions/running-states',
                st.backend_port, port_host=st.backend_host)
            if st.openapi_split:
                items['openapi'] = self._probe_http(
                    'openapi', 'OpenAPI 后端', f'http://127.0.0.1:{st.openapi_port}/healthz',
                    st.openapi_port, ok_statuses=(200, 401, 404))
            else:
                items['openapi'] = {'label': 'OpenAPI 后端', 'status': 'disabled',
                                    'latency_ms': None, 'http_status': None,
                                    'detail': 'OPENAPI_SPLIT=0', 'port': st.openapi_port,
                                    'port_open': False}
            mcp_url = st.mcp_health_url
            from urllib.parse import urlsplit
            parts = urlsplit(mcp_url if '//' in mcp_url else f'http://{mcp_url}')
            items['mcp'] = self._probe_http(
                'mcp', 'MCP 服务', mcp_url, parts.port or 3003,
                port_host=parts.hostname or '127.0.0.1')
            oc = urlsplit(st.opencode_base_url)
            items['opencode'] = self._probe_http(
                'opencode', 'OpenCode', f'{st.opencode_base_url}/global/health',
                oc.port or 4096, port_host=oc.hostname or '127.0.0.1',
                opener=self._opencode_version)
            return {'services': {'items': items}, 'last_error': None}
        except Exception as exc:  # noqa: BLE001
            return {'services': {'items': {}}, 'last_error': f'{type(exc).__name__}: {exc}'[:300]}
