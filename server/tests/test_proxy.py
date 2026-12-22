"""Tests for proxy.py config helpers (_backend_port, _cors_origin)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import proxy


def test_backend_port_parses_url(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3005')
    assert proxy._backend_port() == 3005


def test_backend_port_defaults_when_no_port(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://backend-host')
    assert proxy._backend_port() == 3001


def test_cors_origin_empty_list_falls_back_to_star(monkeypatch):
    monkeypatch.setenv('CORS_ALLOWED_ORIGINS', '')
    assert proxy._cors_origin('http://evil.example') == '*'


def test_cors_origin_allowed_echoes_origin(monkeypatch):
    monkeypatch.setenv('CORS_ALLOWED_ORIGINS', 'http://a.example, http://b.example')
    assert proxy._cors_origin('http://b.example') == 'http://b.example'


def test_cors_origin_disallowed_returns_empty(monkeypatch):
    monkeypatch.setenv('CORS_ALLOWED_ORIGINS', 'http://a.example')
    assert proxy._cors_origin('http://evil.example') == ''


# --- SSE detection + header forwarding (kefu visitor page prod-proxy fixes) ---
import inspect


def _is_sse(path: str) -> bool:
    class _H:
        pass
    h = _H()
    h.path = path
    return proxy.ProxyHandler._is_sse(h)


def test_is_sse_matches_kefu_and_aichat_events():
    # both SSE streams must be relayed chunk-by-chunk, never buffered
    assert _is_sse('/api/kefu/sessions/abc/events?visitor_id=v') is True
    assert _is_sse('/api/ai/chat/sessions/x/events') is True


def test_is_sse_false_for_non_event_paths():
    assert _is_sse('/api/kefu/i/demo') is False
    assert _is_sse('/api/kefu/sessions/abc/messages') is False


def test_proxy_forwards_visitor_id_header():
    # regression guard: X-Visitor-Id must be forwarded, else kefu
    # create-session / send-message return 400 "X-Visitor-Id required".
    src = inspect.getsource(proxy.ProxyHandler._proxy_to_backend)
    assert 'X-Visitor-Id' in src


# --- Raw non-ASCII path/query safety (proxy-backend 500 regression) ---


def test_safe_upstream_path_percent_encodes_raw_non_ascii():
    # BaseHTTPRequestHandler decodes the request line as latin-1, so a client
    # that sends a raw (non-percent-encoded) UTF-8 character survives in
    # self.path as one char per byte. Without encoding, http.client's
    # ascii-only request line raises UnicodeEncodeError.
    raw_bytes = '状'.encode('utf-8')
    latin1_path = '/pageConfigs?keyword=' + raw_bytes.decode('latin-1')
    encoded = proxy._safe_upstream_path(latin1_path)
    assert encoded == '/pageConfigs?keyword=%E7%8A%B6'
    encoded.encode('ascii')  # must not raise


def test_safe_upstream_path_leaves_ascii_and_percent_encoding_untouched():
    path = '/pageConfigs?keyword=%E7%8A%B6&all=true'
    assert proxy._safe_upstream_path(path) == path


def test_serve_log_unified_with_restart_path():
    """2026-10-15：proxy 自启动 serve 的 stdio 与平台重启端点/watchdog 统一
    落 server/oc-serve.log——插件 console 输出只有这一个落点，独立监控页
    的运行日志查看器也只读这个文件（见 docs/ops/system-monitor.md；原
    /admin/logs 已迁移）。此前 proxy 写 proxy-opencode.log，生产查日志要看两个。"""
    from utils.opencode_global import serve_stdio_file
    assert proxy.OPENCODE_LOG.endswith('oc-serve.log')
    # 函数解析出的路径与 proxy 常量指向同一文件（append 打开，不写入即关）
    fh = serve_stdio_file()
    try:
        assert os.path.abspath(fh.name) == os.path.abspath(proxy.OPENCODE_LOG)
        assert 'a' in fh.mode
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# 性能快改批 ③：上游读超时分档 —— /api/ai/chat/* 非 SSE 30s，其余 120s
# ---------------------------------------------------------------------------

def test_upstream_timeout_tiers():
    """/api/ai/chat 的 REST 请求超时 30s（慢请求钉死浏览器连接槽与代理线程
    的上限从 2 分钟降到 30 秒）；其余路径（备份还原等合法长请求）维持 120s；
    SSE 永不超时（chunk 逐段转发）。"""
    assert proxy._upstream_timeout(
        '/api/ai/chat/sessions/s1/messages', stream=False) == 30
    assert proxy._upstream_timeout(
        '/api/ai/chat/sessions/s1/messages?limit=200', stream=False) == 30
    assert proxy._upstream_timeout(
        '/api/ai/chat/batches/events', stream=True) is None
    assert proxy._upstream_timeout('/api/backups/upload', stream=False) == 120
    assert proxy._upstream_timeout('/api/dynamic/query', stream=False) == 120


def test_upstream_timeout_env_override(monkeypatch):
    monkeypatch.setenv('PROXY_CHAT_TIMEOUT_SEC', '45')
    assert proxy._upstream_timeout('/api/ai/chat/anything', stream=False) == 45
    monkeypatch.setenv('PROXY_CHAT_TIMEOUT_SEC', 'not-a-number')
    assert proxy._upstream_timeout('/api/ai/chat/anything', stream=False) == 30


def test_proxy_to_backend_uses_tiered_timeout():
    src = inspect.getsource(proxy.ProxyHandler._proxy_to_backend)
    assert '_upstream_timeout' in src, (
        '_proxy_to_backend 必须经 _upstream_timeout 取超时（分档才能生效）')


# ---------------------------------------------------------------------------
# 2026-12-15 饱和线：SSE 死连接写超时 + 子进程线程数 env 透传
# ---------------------------------------------------------------------------

def test_sse_client_timeout_defaults_and_env(monkeypatch):
    monkeypatch.delenv('PROXY_SSE_CLIENT_TIMEOUT_SEC', raising=False)
    assert proxy._sse_client_timeout_sec() == 30
    monkeypatch.setenv('PROXY_SSE_CLIENT_TIMEOUT_SEC', '45')
    assert proxy._sse_client_timeout_sec() == 45
    monkeypatch.setenv('PROXY_SSE_CLIENT_TIMEOUT_SEC', 'bad')
    assert proxy._sse_client_timeout_sec() == 30
    monkeypatch.setenv('PROXY_SSE_CLIENT_TIMEOUT_SEC', '-1')
    assert proxy._sse_client_timeout_sec() == 30


def test_relay_stream_sets_sse_client_write_timeout():
    src = inspect.getsource(proxy.ProxyHandler._relay_stream)
    assert '_sse_client_timeout_sec' in src and 'settimeout' in src, (
        'SSE 转发必须设客户端写超时，配合后端填充心跳快速释放死连接线程')


def test_start_backend_exports_effective_thread_count_to_child():
    src = inspect.getsource(proxy.start_backend)
    assert "env['BACKEND_THREADS'] = str(threads)" in src, (
        '子进程 sse_guard 需要看见实际 BACKEND_THREADS 才能正确预留 REST 线程')
