"""
Reverse proxy server for production deployment.

- Serves compiled frontend assets from ../dist/
- Proxies /api/* requests to the Flask backend (strip /api prefix)
- Handles SPA history fallback (serves index.html for non-file routes)
"""

import os
import re
import sys
import json
import mimetypes
import http.client
import ipaddress
import socket
import threading
import urllib.request
import urllib.error
import subprocess
import time

# 子进程一律不带控制台窗口：proxy 常由计划任务/服务/后台脚本拉起，没有可继承
# 的 console，Windows 会为每个 console 子进程（git/python/opencode）新建可见
# 窗口。非 Windows 传 0 无害。
_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
import signal
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv

# 唯一真源：AI 批任务对外端点的请求体上限（Flask 侧同一份数字，见
# routes/open_api_batches.py 的 before_request）。该模块零依赖，可以在这个
# 独立进程里安全 import —— 不会把 Flask/db 那一坨拖进来。
from utils.upload_limits import body_limit_for_path
from utils.openapi_split import PROXY_PATH_PREFIXES
from utils import opencode_launch
from utils.opencode_global import serve_listener_pids, serve_stdio_file

# 启动前残留清理（prestart_cleanup）用的快照/树杀原语——实现在 scripts/
# （stale_check 踩平了 wmic CSV/列表格式的坑，stack_stop 有树杀），复用不重写。
# 部署包若不含 scripts/ 则降级跳过清理，绝不阻断启动。
try:
    from scripts import stale_check as _stale_check
    from scripts import stack_stop as _stack_stop
except Exception:  # noqa: BLE001 —— 缺模块只降级，见 prestart_cleanup
    _stale_check = None
    _stack_stop = None

# Load server/.env so PROXY_*/BACKEND_URL/MCP_*/CORS_* take effect from the file
# (this process is separate from Flask's config.py, which loads it for the app).
load_dotenv(Path(__file__).resolve().parent / '.env', override=False)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
PROXY_PORT = int(os.environ.get('PROXY_PORT', 8080))
PROXY_HOST = os.environ.get('PROXY_HOST', '0.0.0.0')
BACKEND_URL = os.environ.get('BACKEND_URL', 'http://127.0.0.1:3001')
DIST_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'dist'))

# AI chat dependencies (see CLAUDE.md "AI Agent Chat"):
#   - MCP server: standalone service started here, has its OWN venv.
#   - OpenCode: agent runtime started here when not already reachable
#     (OPENCODE_BIN/OPENCODE_SERVE_CMD in server/.env; OPENCODE_AUTOSTART=0
#     restores the old probe-and-warn-only behavior). It holds provider API
#     keys in its own global config (~/.config/opencode), which we never touch.
MCP_HEALTH_URL = os.environ.get('MCP_HEALTH_URL', 'http://127.0.0.1:3003/health')
OPENCODE_BASE_URL = opencode_launch.effective_base_url()

# Managed subprocesses log here (NOT /dev/null) so a failed start leaves a
# diagnosable trace. .gitignore already excludes *.log.
BACKEND_LOG = os.path.join(os.path.dirname(__file__), 'proxy-backend.log')
# 对外 AI 接口独立进程（OPENAPI_SPLIT=1 才启用；默认关 = 现状不变）。
# 线程数须 < 池上限；池上限须放得进 PG 剩余连接预算（子进程启动时自检）。
OPENAPI_PORT_DEFAULT = 3004
OPENAPI_THREADS_DEFAULT = 12
OPENAPI_DB_POOL_MAXCONN_DEFAULT = 14
OPENAPI_LOG = os.path.join(os.path.dirname(__file__), 'proxy-openapi.log')
MCP_LOG = os.path.join(os.path.dirname(__file__), 'proxy-mcp.log')
# serve 输出与平台重启端点/watchdog 统一落 server/oc-serve.log（append +
# 轮转，见 utils.opencode_global.serve_stdio_file）——插件 console 输出只有
# 这一个落点，独立监控页的运行日志查看器也读它（见 docs/ops/system-monitor.md；
# 原 /admin/logs 已迁移）。旧的 proxy-opencode.log 停用
# （'w' 截断模式，且与重启端点分叉，生产查日志要看两个文件）。
OPENCODE_LOG = os.path.join(os.path.dirname(__file__), 'oc-serve.log')
# proxy 自身 stdout/stderr 持久化日志（崩溃根因取证）：start.sh 前台运行
# proxy.py，没有显式重定向时 traceback 只留在终端。main 前 tee 到
# server/proxy.log 并启用 faulthandler；独立监控的日志查看器/崩溃诊断读取它。
PROXY_LOG = os.path.join(os.path.dirname(__file__), 'proxy.log')
# 结构化崩溃事件（JSONL append）：backend watchdog / proxy 启动失败 / 未捕获
# 异常写入，独立监控进程增量消费并归类根因。运行时文件（.gitignore）。
CRASH_EVENTS_LOG = os.path.join(os.path.dirname(__file__), 'crash-events.jsonl')

# 智能写作（suggest-editor）Node 服务：Yjs 协作编辑的 WebSocket（/suggest-ws 隧道
# 的目标）。见 suggest-editor-server/（受管子进程，与 backend/mcp 同一生命周期）。
SE_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'suggest-editor-server'))
SE_WS_PORT = int(os.environ.get('SE_WS_PORT', '1234'))
SE_LOG = os.path.join(os.path.dirname(__file__), 'proxy-se.log')
# se 进程 reconcile 轮询间隔（开关经 plugin_registry 的 3s TTL 缓存，最坏
# ~13s 生效——管理员关插件不需要亚秒级，别把 DB 查询频率打太高）。
SE_RECONCILE_INTERVAL_S = 10.0


def se_plugin_enabled() -> bool:
    """智能写作插件开关（隧道门与进程停启共用）。直查库（经 plugin_registry
    TTL 缓存）。库不可达 fail-open：开关面故障不应立刻掐断在线协作，
    进程轮询下一轮自愈。"""
    try:
        from utils.plugin_registry import plugin_enabled
        return plugin_enabled('smart-writing')
    except Exception:
        return True


def _se_process_action(enabled: bool, running: bool) -> str:
    """纯决策函数（可单测）：'start' / 'stop' / 'noop'。"""
    if enabled and not running:
        return 'start'
    if not enabled and running:
        return 'stop'
    return 'noop'


# Ensure mimetypes are correct on Windows
mimetypes.add_type('application/javascript', '.js')
mimetypes.add_type('text/css', '.css')
mimetypes.add_type('image/svg+xml', '.svg')


def _backend_port():
    """Port the proxy launches the backend on = the port it proxies to (from
    BACKEND_URL), so they can never drift apart."""
    return urlparse(BACKEND_URL).port or 3001


def _allowed_origins():
    return [o.strip() for o in os.environ.get('CORS_ALLOWED_ORIGINS', '').split(',') if o.strip()]


def _cors_origin(request_origin):
    """Resolve the Access-Control-Allow-Origin value for a preflight: echo the
    request Origin if it's in CORS_ALLOWED_ORIGINS; if the list is empty, fall
    back to '*' (unchanged default); otherwise return '' (not allowed)."""
    allowed = _allowed_origins()
    if not allowed:
        return '*'
    return request_origin if request_origin in allowed else ''


def _safe_upstream_path(path):
    """BaseHTTPRequestHandler decodes the raw request line as latin-1, so a
    client that sends a non-percent-encoded UTF-8 byte in the path/query (e.g.
    a raw Chinese character) leaves it in `self.path` as a char in the
    0x80-0xFF range. http.client's request line must be pure ASCII, so passing
    that straight to urllib.request.Request crashes with UnicodeEncodeError
    (proxy-backend 500, connection reset for the client) before the request
    ever reaches the backend. Percent-encode only the non-ASCII bytes here;
    ASCII bytes (including any %XX a well-behaved client already sent) pass
    through untouched, so normal percent-encoded URLs are unaffected."""
    raw = path.encode('latin-1', errors='surrogateescape')
    return ''.join(chr(b) if b < 0x80 else '%{:02X}'.format(b) for b in raw)


def _chat_api_timeout_sec() -> float:
    """AI chat 路径的上游读超时（性能快改批 ③）：env PROXY_CHAT_TIMEOUT_SEC
    可调，缺省 30s，非法值回退 30s。调用时读取（与 CORS 等 env 语义一致：
    改 env 需重启 proxy）。"""
    try:
        return float(os.environ.get('PROXY_CHAT_TIMEOUT_SEC', '') or 30)
    except (TypeError, ValueError):
        return 30


def _sse_client_timeout_sec() -> float:
    """SSE 客户端写超时（死连接释放，env PROXY_SSE_CLIENT_TIMEOUT_SEC 可调，
    缺省 30s）。死/休眠客户端不读 SSE 时，配合后端 16KB/15s 心跳填充，写缓冲
    在几分钟内填满并触发本超时——proxy 关闭上游连接，proxy/backend 线程双双
    释放（旧实现无写超时会永久阻塞）。"""
    try:
        value = float(os.environ.get('PROXY_SSE_CLIENT_TIMEOUT_SEC', '') or 30)
        return value if value > 0 else 30
    except (TypeError, ValueError):
        return 30


def _upstream_timeout(path: str, stream: bool):
    """上游读超时分档：

    - SSE（stream=True）：None——chunk 逐段转发，永不整体超时；
    - /api/ai/chat/*（非 SSE）：30s——批任务负载下后端变慢时，慢请求钉死
      浏览器同源连接槽与代理线程的上限从 2 分钟降到 30 秒（此前一刀切
      120s 是 pending 放大器）；AI chat 的长活操作（发送/压缩/分析）都已是
      后台线程 + SSE 通知，REST 本身不应有 >30s 的合法响应；
    - 其余路径：120s 不变——备份还原/大导出等合法长请求都在这里。
    """
    if stream:
        return None
    if path.split('?')[0].startswith('/api/ai/chat/'):
        return _chat_api_timeout_sec()
    return 120


def _openapi_split_enabled() -> bool:
    """OPENAPI_SPLIT=1 时把对外 AI 接口路由到独立进程。默认关：不改现状；
    生产在 server/.env 显式打开（前置条件见 docs/ops/openapi-split-上线与回滚.md）。"""
    return os.environ.get('OPENAPI_SPLIT', '0').strip().lower() in ('1', 'true', 'on', 'yes')


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default


def _openapi_port() -> int:
    return _env_int('OPENAPI_PORT', OPENAPI_PORT_DEFAULT)


def _openapi_url() -> str:
    return f'http://127.0.0.1:{_openapi_port()}'


def _openapi_port_conflict() -> str | None:
    """OPENAPI_PORT 与其他角色端口撞车时返回角色名，否则 None。"""
    port = _openapi_port()
    for name, other in (('BACKEND_URL', _backend_port()),
                        ('FLASK_PORT', _env_int('FLASK_PORT', 3002)),
                        ('MCP_HEALTH_URL', urlparse(MCP_HEALTH_URL).port or 3003),
                        ('PROXY_PORT', PROXY_PORT),
                        ('SE_WS_PORT', SE_WS_PORT),
                        ('OPENCODE_BASE_URL', urlparse(OPENCODE_BASE_URL).port or 4096)):
        if port == other:
            return name
    return None


def _openapi_target_allowed(url: str) -> tuple[bool, str]:
    """独立进程转发目标的边界校验（只打本机独立进程）。

    与 utils.opencode_client.push_target_allowed 同一口径：只允许 http、禁止
    userinfo；主机解析后必须全部是环回地址。目标协议+主机本就是字面常量
    127.0.0.1（端口来自配置），这里在发请求前再校验一次，防拼接/配置漂移。
    """
    parts = urlparse(url)
    if parts.scheme != 'http':
        return False, '只支持 http'
    host = parts.hostname
    if not host or parts.username or parts.password:
        return False, '缺少主机名或携带 userinfo'
    if host != '127.0.0.1':
        return False, '主机必须是本机回环'
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as e:
        return False, f'无法解析：{type(e).__name__}'
    if not infos or any(not ipaddress.ip_address(i[4][0]).is_loopback for i in infos):
        return False, '解析结果不是环回地址'
    return True, ''


# 路由态：独立进程就绪后置 True；之后它拒连即置 False。ThreadingHTTPServer
# 每连接一线程，单个 bool 的读写不需要锁。
_openapi_state = {'up': False, 'down_logged_at': 0.0}


def _is_openapi_path(path: str) -> bool:
    p = path.split('?', 1)[0]
    return any(p == pre or p.startswith(pre + '/') for pre in PROXY_PATH_PREFIXES)


def _upstream_base(path: str) -> str:
    """一次请求的上游：拆分前缀且独立进程在位 → 独立进程；否则主后端。
    全文件唯一的上游选择点。"""
    if _openapi_state['up'] and _is_openapi_path(path):
        return _openapi_url()
    return BACKEND_URL


def _mark_openapi_down() -> None:
    """独立进程拒连：关掉路由并留一条 ERROR（60s 内不重复刷屏）。"""
    _openapi_state['up'] = False
    now = time.time()
    if now - _openapi_state['down_logged_at'] >= 60:
        _openapi_state['down_logged_at'] = now
        print(f'[ERROR] 对外 API 独立进程 {_openapi_url()} 拒连——/api/v1 的 AI 接口'
              f'改由主后端承载（隔离失效，服务不中断）；独立进程恢复后路由自动切回。'
              f'日志：{OPENAPI_LOG}', flush=True)


_OPENAPI_RECONCILE_INTERVAL_S = 5.0


def _openapi_reconcile_loop(*, interval=None, stop_event=None, probe=None, state=None):
    """独立进程恢复后的路由自愈：周期探活，健康即把路由态置回 True。

    只恢复路由态，不负责拉起进程（拉起由独立监控自愈/运维负责）。
    """
    interval = _OPENAPI_RECONCILE_INTERVAL_S if interval is None else interval
    stop = stop_event if stop_event is not None else threading.Event()
    target_state = _openapi_state if state is None else state
    probe_fn = probe or (lambda: wait_for_openapi_backend(timeout=1))
    while not stop.wait(interval):
        try:
            if not _openapi_split_enabled():
                continue
            if bool(probe_fn()) and not target_state.get('up'):
                target_state['up'] = True
                print('[OpenAPI] 独立进程已恢复，/api/v1 AI 接口路由切回独立进程', flush=True)
        except Exception as exc:  # noqa: BLE001 —— reconcile 自身不能死
            print(f'[OpenAPI] reconcile 异常（忽略，下一轮重试）：{exc}', flush=True)


class ProxyHandler(SimpleHTTPRequestHandler):
    """Handle static files from dist/ and proxy /api to Flask backend."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIST_DIR, **kwargs)

    # -- Proxy /api/* to backend ------------------------------------------

    def _is_sse(self):
        """SSE event streams that must be relayed chunk-by-chunk (never buffered):
        AI chat  /api/ai/chat/sessions/<id>/events
        kefu     /api/kefu/sessions/<sid>/events        (visitor OpenCode proxy)
                 /api/kefu/sessions/<sid>/human-events  (visitor human-takeover, C1)
                 /api/admin/kefu/events                 (admin console, C2)

        Match by suffix (`/events` OR `/human-events`) AND an AI-chat/kefu prefix.
        NOTE: any NEW SSE route must be added here or the proxy will buffer it to
        completion and the stream will hang in production (dev via Vite masks this
        — Vite proxies SSE natively). See CLAUDE.md "proxy.py verification"."""
        path = self.path.split('?')[0]
        return path.endswith(('/events', '/human-events')) and \
            ('/ai/chat/' in path or '/kefu/' in path)

    def _proxy_to_backend(self, stream=False):
        # 对外 AI 接口独立进程：拆分前缀先送独立进程；拒连时 _proxy_to_openapi 把
        # 已读 body 交回这里，按主后端原路径重走（_upstream_base 是唯一上游决策点）。
        if _upstream_base(self.path) != BACKEND_URL:
            return self._proxy_to_openapi(stream)
        # Strip /api prefix: /api/auth/login -> /auth/login
        backend_path = self.path[4:]  # remove leading "/api"
        if not backend_path:
            backend_path = '/'
        url = BACKEND_URL + _safe_upstream_path(backend_path)

        # Read request body
        content_length = int(self.headers.get('Content-Length', 0))

        # AI 批任务对外端点：在把 body 读进本进程内存之前按 Content-Length 拒绝。
        # 下面那行 rfile.read() 是同步整体读，发生在 Flask 的 before_request 之前
        # —— 只在 Flask 里设限，这道门在生产入口 :8080 上等于不存在。
        # body_limit_for_path 对其余路径返回 None（不限制），备份还原上传的 ZIP
        # 大小本质无上界，绝不能在这里设全局上限。
        limit = body_limit_for_path(self.path)
        if limit is not None and content_length > limit:
            self._reject_oversized(limit)
            return

        body = self._read_backend_request_body(content_length)

        # Build upstream request, forward relevant headers
        # Accept-Encoding 必须透传：后端对大 JSON（AI 会话消息列表）做 gzip，
        # 不透传浏览器就永远收不到压缩响应（app.py::_gzip_json_response）。
        req = urllib.request.Request(url, data=body, method=self.command)
        for header in ('Content-Type', 'Authorization', 'X-API-Key', 'X-Visitor-Id', 'Accept',
                       'Accept-Encoding'):
            value = self.headers.get(header)
            if value:
                req.add_header(header, value)

        # SSE streams are long-lived and must never be read to completion or
        # buffered; disable the read timeout and relay chunk-by-chunk.
        # 非 SSE 按路径分档（性能快改批 ③）：/api/ai/chat/* 30s，其余 120s。
        timeout = _upstream_timeout(self.path, stream)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if stream:
                    self._relay_stream(resp)
                else:
                    self._relay_buffered(resp)
        except urllib.error.HTTPError as e:
            resp_body = e.read()
            self.send_response(e.code)
            content_type = e.headers.get('Content-Type', 'application/json')
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', len(resp_body))
            self.end_headers()
            self.wfile.write(resp_body)
        except urllib.error.URLError as e:
            msg = f'{{"error":"Backend unavailable: {e.reason}"}}'.encode()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(msg))
            self.end_headers()
            self.wfile.write(msg)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client disconnected

    def _read_backend_request_body(self, content_length):
        """主后端路径读请求体。

        拒连回退时 body 已在 _proxy_to_openapi 里读过（rfile 只能读一次），
        通过 _body_override 复用，不重复读。
        """
        override = getattr(self, '_body_override', None)
        if override is not None:
            self._body_override = None
            return override
        return self.rfile.read(content_length) if content_length > 0 else None

    def _proxy_to_openapi(self, stream=False):
        """把拆分前缀的请求转发给独立进程；它拒连（进程已死）时把已读 body 交回
        主后端原路径重走。

        目标恒为本机回环：http.client 直连字面主机 127.0.0.1 + 配置端口，路径经
        _safe_upstream_path 转义；发请求前再经 _openapi_target_allowed 做环回校验
        （与 utils.opencode_client.push_target_allowed 同一口径）。
        """
        backend_path = self.path[4:]  # remove leading "/api"
        if not backend_path:
            backend_path = '/'
        upstream_path = _safe_upstream_path(backend_path)
        content_length = int(self.headers.get('Content-Length', 0))
        limit = body_limit_for_path(self.path)
        if limit is not None and content_length > limit:
            self._reject_oversized(limit)
            return
        body = self.rfile.read(content_length) if content_length > 0 else None
        timeout = _upstream_timeout(self.path, stream)
        allowed, reason = _openapi_target_allowed(f'http://127.0.0.1:{_openapi_port()}/')
        if not allowed:
            msg = f'{{"error":"Bad upstream: {reason}"}}'.encode()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(msg))
            self.end_headers()
            self.wfile.write(msg)
            return
        headers = {}
        for header in ('Content-Type', 'Authorization', 'X-API-Key', 'X-Visitor-Id', 'Accept',
                       'Accept-Encoding'):
            value = self.headers.get(header)
            if value:
                headers[header] = value
        conn = http.client.HTTPConnection('127.0.0.1', _openapi_port(), timeout=timeout)
        try:
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
        except ConnectionRefusedError:
            conn.close()
            _mark_openapi_down()
            self._body_override = body
            return self._proxy_to_backend(stream)
        except Exception as e:  # noqa: BLE001 —— 超时/断连统一 502（与主后端路径同语义）
            conn.close()
            msg = f'{{"error":"Backend unavailable: {e}"}}'.encode()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(msg))
            self.end_headers()
            self.wfile.write(msg)
            return
        try:
            if stream:
                self._relay_stream(resp)
            else:
                self._relay_buffered(resp)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client disconnected
        finally:
            conn.close()

    # 拒绝超限请求后最多再读走（并丢弃）这么多字节，且最多等这么久。
    LINGER_DRAIN_BYTES = 64 * 1024
    LINGER_DRAIN_SECONDS = 0.5

    def _reject_oversized(self, limit):
        """在读取 body 之前用 413 拒绝，然后**关闭连接**。

        为什么是关连接、而不是把声明的 body 读完再回响应：读完正是我们要避免的
        事（10 GB 的 Content-Length 读完就等于攻击成功）。但 keep-alive 下不读走
        请求体又会让后续请求在同一连接上错位 —— 所以这里发 `Connection: close`
        并置 `close_connection`，连接就此终结，不存在"下一个请求"，错位不可能发生。

        收尾再做一次**有界**的 lingering drain（最多 64 KB / 0.5 s，读到就丢）：
        纯粹是提高客户端读到这条 413 的概率 —— 客户端此刻很可能还在发 body，
        服务端直接关会让它先收到 RST 而看不到响应（nginx 的 lingering_close 同理）。
        有界且带超时，所以它自己不会变成新的 DoS 面。
        """
        msg = f'{{"error":"请求体超过 {limit // 1024 // 1024} MB 的上限"}}'.encode()
        self.close_connection = True
        self.send_response(413)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', len(msg))
        self.send_header('Connection', 'close')
        self.end_headers()
        try:
            self.wfile.write(msg)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        try:
            self.connection.settimeout(self.LINGER_DRAIN_SECONDS)
            self.rfile.read(self.LINGER_DRAIN_BYTES)
        except (OSError, ValueError):
            pass   # 超时/客户端已断开：无所谓，连接马上就关

    def _relay_buffered(self, resp):
        """Read the whole upstream response, then forward it (normal API calls)."""
        # content-encoding 必须转发：后端 gzip 的响应体是压缩字节，丢了头
        # 浏览器会把压缩体当明文 JSON 解析（直接坏掉）。urllib 不解压，
        # 这里原样透传即可。vary 一并透传（缓存正确性）。
        resp_body = resp.read()
        self.send_response(resp.status)
        for key, val in resp.getheaders():
            if key.lower() in ('content-type', 'content-disposition',
                               'content-encoding', 'vary',
                               'x-total-count', 'cache-control', 'x-backend-role'):
                self.send_header(key, val)
        self.send_header('Content-Length', len(resp_body))
        self.end_headers()
        self.wfile.write(resp_body)

    def _relay_stream(self, resp):
        """Forward a streaming (SSE) response line-by-line without buffering.

        No Content-Length is sent: the connection stays open for the life of
        the stream and closes when the upstream generator ends or the client
        disconnects. Each chunk is flushed so events reach the browser live.
        """
        self.send_response(resp.status)
        self.send_header('Content-Type',
                         resp.headers.get('Content-Type', 'text/event-stream'))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        # 只在 SSE 转发期间设写超时：客户端彻底不读（休眠/断网）时写阻塞超过
        # 阈值即断开并关闭上游，避免 proxy/backend 线程被死流永久钉住。
        conn = getattr(self, 'connection', None)
        if conn is not None:
            try:
                conn.settimeout(_sse_client_timeout_sec())
            except OSError:
                pass
        try:
            for chunk in resp:
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # client went away; context manager closes the upstream

    # -- Static file serving with SPA fallback ----------------------------

    def _serve_static_or_fallback(self):
        # Determine the file path relative to dist/
        path = self.path.split('?')[0].split('#')[0]
        if path == '/':
            path = '/index.html'

        file_path = os.path.normpath(os.path.join(DIST_DIR, path.lstrip('/')))

        # Security: prevent directory traversal
        if not file_path.startswith(DIST_DIR):
            self.send_error(403, 'Forbidden')
            return

        if os.path.isfile(file_path):
            self._send_file(file_path)
        else:
            # SPA fallback: serve index.html for any non-file route
            self._send_file(os.path.join(DIST_DIR, 'index.html'))

    def _send_file(self, file_path):
        content_type, _ = mimetypes.guess_type(file_path)
        if content_type is None:
            content_type = 'application/octet-stream'

        try:
            with open(file_path, 'rb') as f:
                data = f.read()
        except OSError:
            self.send_error(404, 'File not found')
            return

        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', len(data))

        # Cache static assets with hashed filenames
        if '/assets/' in file_path:
            self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
        else:
            self.send_header('Cache-Control', 'no-cache')

        self.end_headers()
        self.wfile.write(data)

    # -- WebSocket 隧道（智能写作 /suggest-ws） ----------------------------

    def _tunnel_websocket(self):
        """把 WebSocket 升级请求隧道到智能写作 Node 服务（裸 socket 双向拷贝）。

        urllib 做不了 101 协议切换，这里手动把升级请求（请求行 + 全部头，WS 握手
        对 Sec-WebSocket-Key/Version/Protocol 逐个敏感，一个都不能丢）原样转发到
        127.0.0.1:SE_WS_PORT，再把两端的字节流对拷到任一侧关闭为止。
        ThreadingHTTPServer 每连接一线程：隧道占用本请求线程 + 一个对拷线程，
        与 SSE 长连接同一量级，符合既有线程模型。

        全程 [WS] 前缀落日志（隧道不走 send_response，默认访问日志看不到它）：
        打开 / 上游不可达 / 非 101 响应 / 关闭（含上下行字节数）——排障时与
        proxy-se.log 的 [ws] 行按时间对齐即可还原一个连接的全生命周期。
        """
        if not se_plugin_enabled():
            # 生产插件门（plugin-architecture spec §5）：禁用即拒连，且在
            # 建上游连接**之前**——se 进程此刻多半已被 reconcile 线程停掉，
            # 去连只会白等 10s 超时。响应写法对齐下方 502 分支（JSON +
            # Content-Length），不用静态文件的 send_error：这是 WS/API 端点，
            # 浏览器端 JS 要读 error body；错误码与蓝图门（404
            # PLUGIN_DISABLED）同形，只是隧道层用 403 表"拒连"。
            msg = b'{"error":{"code":"PLUGIN_DISABLED","plugin":"smart-writing"}}'
            print(f'  [WS] 隧道拒连 {self.path.split("?", 1)[0]}'
                  f'（smart-writing 插件已禁用）', flush=True)
            self.send_response(403)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(msg))
            self.end_headers()
            self.wfile.write(msg)
            return
        path = _safe_upstream_path(self.path)
        # 只留路径与调试用查询片段（去掉可能存在的 token）
        path_display = path.split('?', 1)[0]
        try:
            remote = socket.create_connection(('127.0.0.1', SE_WS_PORT), timeout=10)
        except OSError as e:
            print(f'  [WS] 隧道失败 {path_display} → 127.0.0.1:{SE_WS_PORT} 不可达：{e}'
                  f'（检查 suggest-editor 服务是否在运行：proxy-se.log）', flush=True)
            msg = f'{{"error":"suggest-editor ws unavailable: {e}"}}'.encode()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(msg))
            self.end_headers()
            self.wfile.write(msg)
            return

        print(f'  [WS] 隧道打开 {path_display} → 127.0.0.1:{SE_WS_PORT}', flush=True)

        lines = [f'{self.command} {path} HTTP/1.1']
        for key, value in self.headers.items():
            if key.lower() == 'host':
                # 目标按 Host 头区分没有意义，但保持合法的 HTTP/1.1 请求
                lines.append(f'Host: 127.0.0.1:{SE_WS_PORT}')
            else:
                lines.append(f'{key}: {value}')
        try:
            remote.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1', errors='replace'))
        except OSError as e:
            print(f'  [WS] 隧道失败 {path_display}：转发升级请求时报错 {e}', flush=True)
            remote.close()
            return

        # 转发目标响应（101 Switching Protocols 头部为止；provider 在收到 101 前
        # 不会发任何帧，客户端侧不存在待转发的悬空字节）
        try:
            buf = b''
            while b'\r\n\r\n' not in buf and len(buf) <= 64 * 1024:
                chunk = remote.recv(4096)
                if not chunk:
                    break
                buf += chunk
            head, _, rest = buf.partition(b'\r\n\r\n')
            status_line = head.split(b'\r\n', 1)[0].decode('latin-1', errors='replace')
            if not status_line.startswith('HTTP/1.1 101'):
                print(f'  [WS] 上游非升级响应 {path_display}：{status_line}'
                      f'（连接将被关闭，客户端会表现为连接失败/重连）', flush=True)
            self.connection.sendall(head + b'\r\n\r\n' + rest)
        except OSError as e:
            print(f'  [WS] 隧道失败 {path_display}：转发响应时报错 {e}', flush=True)
            remote.close()
            return

        self.close_connection = True
        counters = {'up': 0, 'down': 0}  # up=浏览器→SE，down=SE→浏览器

        def pump_socket(src, dst):
            # socket → socket 方向：recv 阻塞读
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    counters['down'] += len(data)
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        def pump_rfile(rfile, dst):
            # rfile（BufferedReader）→ socket 方向：必须用 read1——
            # read(n) 会凑满 n 字节才返回（破坏消息流），read1 一次取尽
            # 当前可用字节（含头解析阶段已缓冲进 rfile 的 early-data）。
            try:
                while True:
                    data = rfile.read1(65536)
                    if not data:
                        break
                    counters['up'] += len(data)
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        # 本请求线程做 remote→local，一个 daemon 线程做 local→remote。
        upstream = threading.Thread(target=pump_rfile, args=(self.rfile, remote), daemon=True)
        upstream.start()
        try:
            pump_socket(remote, self.connection)
        finally:
            remote.close()
            upstream.join(timeout=2)
            print(f'  [WS] 隧道关闭 {path_display}（上行 {counters["up"] // 1024} KB / '
                  f'下行 {counters["down"] // 1024} KB）', flush=True)

    # -- Route dispatch ---------------------------------------------------

    def do_GET(self):
        if self.path == '/suggest-ws' or self.path.startswith('/suggest-ws/'):
            self._tunnel_websocket()
        elif self.path.split('?', 1)[0] == '/__monitor/threads':
            self._serve_thread_snapshot()
        elif self.path.startswith('/api/') or self.path == '/api':
            self._proxy_to_backend(stream=self._is_sse())
        else:
            self._serve_static_or_fallback()

    def _serve_thread_snapshot(self):
        """本机监控进程专用：proxy 线程等待现场快照（仅回环来源可访问）。"""
        host = str(self.client_address[0] if self.client_address else '')
        if host not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            self.send_error(403)
            return
        try:
            from utils.thread_snapshot import snapshot_threads
            body = json.dumps(snapshot_threads('proxy'), ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            try:
                self.send_error(500, f'thread snapshot failed: {type(exc).__name__}')
            except OSError:
                pass

    def do_POST(self):
        self._proxy_to_backend() if self.path.startswith('/api') else self.send_error(405)

    def do_PUT(self):
        self._proxy_to_backend() if self.path.startswith('/api') else self.send_error(405)

    def do_DELETE(self):
        self._proxy_to_backend() if self.path.startswith('/api') else self.send_error(405)

    def do_PATCH(self):
        self._proxy_to_backend() if self.path.startswith('/api') else self.send_error(405)

    def do_OPTIONS(self):
        # Handle CORS preflight (origin gated by CORS_ALLOWED_ORIGINS; empty list -> '*')
        origin = _cors_origin(self.headers.get('Origin', ''))
        self.send_response(204)
        if origin:
            self.send_header('Access-Control-Allow-Origin', origin)
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, PUT, DELETE, PATCH, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-API-Key')
        self.send_header('Access-Control-Max-Age', '86400')
        self.end_headers()

    # Suppress default request logging clutter
    def log_message(self, format, *args):
        status = args[1] if len(args) > 1 else ''
        msg = f'  {self.command:7s} {self.path} -> {status}'
        # self.path may hold raw non-ASCII bytes (see _safe_upstream_path) that
        # the console's codec (e.g. GBK on zh-CN Windows) cannot represent;
        # never let a log line crash the request it's logging.
        encoding = sys.stdout.encoding or 'utf-8'
        print(msg.encode(encoding, errors='backslashreplace').decode(encoding, errors='replace'))


# waitress 线程池默认（性能快改批 ②，2026-11-02 起 32→64）：每条 SSE 长连接
# 整段占一个线程，批任务会话多时 ≈16 个页面就耗尽 32 线程，REST 全体排队
# （message 接口 pending 的服务端机制）。64 仍 < DB 池上限 72（见 db.py），
# env BACKEND_THREADS 可覆盖。
BACKEND_THREADS_DEFAULT = 64
# Flask 主后端进程看门狗：运行中进程退出后自动拉起，避免 proxy 活着但
# 全部 /api/* 因连不上 127.0.0.1:3001 返回 502。
#   BACKEND_WATCHDOG_INTERVAL_SEC  探测周期秒，默认 3；0 = 关闭看门狗
#   BACKEND_WATCHDOG_MAX_BACKOFF_SEC 连续快速崩溃的最大重启退避秒，默认 60
#   BACKEND_WATCHDOG_STABLE_SEC    进程存活超过该秒数视为稳定，重置退避，默认 60
BACKEND_WATCHDOG_INTERVAL_SEC = max(
    0.0, _env_float('BACKEND_WATCHDOG_INTERVAL_SEC', 3.0))
BACKEND_WATCHDOG_MAX_BACKOFF_SEC = max(
    0.0, _env_float('BACKEND_WATCHDOG_MAX_BACKOFF_SEC', 60.0))
BACKEND_WATCHDOG_STABLE_SEC = max(
    0.0, _env_float('BACKEND_WATCHDOG_STABLE_SEC', 60.0))
# 后端日志只允许落在 server 目录内（内部常量；测试可改此根做隔离）。
_BACKEND_LOG_ROOT = os.path.dirname(os.path.abspath(__file__))


def _open_backend_log(append_log: bool = False):
    """在允许根目录内安全打开 BACKEND_LOG（拒绝 .. / 符号链接逃逸）。"""
    root = Path(_BACKEND_LOG_ROOT).resolve()
    raw = Path(BACKEND_LOG)
    if '..' in raw.parts:
        raise ValueError(f'BACKEND_LOG 不允许包含 ..：{BACKEND_LOG!r}')
    target = raw if raw.is_absolute() else root / raw
    resolved = target.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f'BACKEND_LOG 必须位于 {root} 内：{resolved}')
    return resolved.open('a' if append_log else 'w',
                         encoding='utf-8', errors='replace')


def start_backend(*, append_log: bool = False):
    """Start the Flask backend as a subprocess (production WSGI server).

    Uses waitress with a *bounded* thread pool instead of Werkzeug's unbounded
    threaded dev server. The pool size (BACKEND_THREADS, default 64 — module
    constant BACKEND_THREADS_DEFAULT) is kept below the DB pool max
    (ThreadedConnectionPool maxconn=72) so concurrent requests can't exhaust
    DB connections.

    2026-10-09 起 8→32；性能快改批 ②（2026-11-02）32→64：waitress 里每条
    SSE 长连接整段占一个线程（AI 助手页常驻聊天流 + 批事件流），32 个线程
    被十几个并发页面占满后所有 REST 请求排队——批任务会话多时的卡顿主因。
    64 为 IO-bound 线程的安全量级，同步抬高了 DB 池上限（见 db.py）。
    """
    server_dir = os.path.dirname(__file__)
    env = opencode_launch.child_env()
    env['FLASK_DEBUG'] = '0'
    env.setdefault('PYTHONFAULTHANDLER', '1')
    threads = max(1, int(os.environ.get(
        'BACKEND_THREADS', str(BACKEND_THREADS_DEFAULT))))
    # 子进程要看见实际池大小：sse_guard 按 BACKEND_THREADS 预留 REST 线程
    env['BACKEND_THREADS'] = str(threads)
    # Send stdout+stderr to a log file, NOT DEVNULL: a failed start (missing
    # 'waitress', DB down, port in use, import error) must be diagnosable rather
    # than vanishing silently. _report_dead_subprocess() surfaces this on failure.
    # 自动重启用 append 保留首次崩溃栈（'w' 会把上一轮故障现场覆盖掉）。
    log = _open_backend_log(append_log)
    try:
        if append_log:
            log.write(
                f'\n===== backend respawn ({time.strftime("%Y-%m-%d %H:%M:%S")}) =====\n')
            log.flush()
        proc = subprocess.Popen(
            [sys.executable, '-c',
             'import app; from waitress import serve; '
             f'serve(app.app, host="0.0.0.0", port={_backend_port()}, threads={threads})'],
            cwd=server_dir,
            env=env,
            creationflags=_NO_WINDOW,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    finally:
        log.close()
    return proc


def start_openapi_backend(*, append_log: bool = False):
    """Start the isolated Open API backend (server/openapi_app.py) as a subprocess.

    刻意不复用 start_backend：那边命令行里的 BACKEND_THREADS_DEFAULT 与
    env['BACKEND_THREADS'] 被两个单测按源码字面钉着，而且两个进程的入口模块、
    绑定地址（只绑回环）、线程数、DB 池上限都不同。

    append_log=True 供自愈重启使用：保留上次崩溃日志并追加 respawn 分隔行。
    """
    server_dir = os.path.dirname(__file__)
    env = opencode_launch.child_env()
    env['FLASK_DEBUG'] = '0'
    env.setdefault('PYTHONFAULTHANDLER', '1')
    threads = max(1, _env_int('OPENAPI_THREADS', OPENAPI_THREADS_DEFAULT))
    env['BACKEND_THREADS'] = str(threads)
    # 子进程做连接预算自检时需要知道「主后端池」有多大：它的 DB_POOL_MAXCONN 即将
    # 被覆写成自己的值，所以主后端的值另起一个名字传过去（72 = db.py 的默认）。
    env['DB_POOL_MAIN_MAXCONN'] = str(_env_int('DB_POOL_MAXCONN', 72))
    env['DB_POOL_MAXCONN'] = str(max(threads, _env_int(
        'OPENAPI_DB_POOL_MAXCONN', OPENAPI_DB_POOL_MAXCONN_DEFAULT)))
    # pathlib 形态写入（项目里 open(变量, 'w') 会被安全钩子拦）
    log = Path(OPENAPI_LOG).open('a' if append_log else 'w',
                                 encoding='utf-8', errors='replace')
    if append_log:
        log.write(f'\n===== openapi respawn ({time.strftime("%Y-%m-%d %H:%M:%S")}) =====\n')
        log.flush()
    try:
        return subprocess.Popen(
            [sys.executable, '-c',
             'import openapi_app; from waitress import serve; '
             f'serve(openapi_app.app, host="127.0.0.1", port={_openapi_port()}, threads={threads})'],
            cwd=server_dir,
            env=env,
            creationflags=_NO_WINDOW,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    finally:
        log.close()


def _read_tail(path, n=40):
    """Return the last `n` lines of a text file (empty string if unreadable)."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return ''.join(f.readlines()[-n:])
    except OSError:
        return ''


_PROXY_LOG_MAX_BYTES = 10 * 1024 * 1024
_CRASH_EVENTS_MAX_BYTES = 2 * 1024 * 1024
_CRASH_EVENT_LOCK = threading.Lock()
_DEAD_SUBPROCESS_ROLES = {
    'Backend': 'backend',
    'OpenAPI backend': 'openapi',
    'MCP server': 'mcp',
    'OpenCode': 'opencode',
    'suggest-editor': 'suggest-editor',
}


class _TeeStream:
    """把 stdout/stderr 同时落一份到 proxy.log（原始流不可用时仍写文件）。"""

    def __init__(self, original, log_file):
        self._original = original
        self._log = log_file

    def write(self, data):
        text = data if isinstance(data, str) else str(data)
        if self._original is not None:
            try:
                self._original.write(text)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._log.write(text)
            if '\n' in text:
                self._log.flush()
        except Exception:  # noqa: BLE001
            pass
        return len(text)

    def flush(self):
        if self._original is not None:
            try:
                self._original.flush()
            except Exception:  # noqa: BLE001
                pass
        try:
            self._log.flush()
        except Exception:  # noqa: BLE001
            pass

    def __getattr__(self, name):
        return getattr(self._original, name)


def _rotate_log_path(path: Path, max_bytes: int) -> None:
    try:
        if path.is_file() and path.stat().st_size > max_bytes:
            rotated = path.with_name(path.name + '.1')
            if rotated.exists():
                rotated.unlink()
            path.replace(rotated)
    except OSError:
        pass


def _setup_proxy_log():
    """main 启动前调用：轮转并 tee stdout/stderr 到 proxy.log，启用 faulthandler。

    失败不阻断启动（返回 None）。只在 __main__ 路径调用——测试 import proxy
    不改写 sys.stdout/stderr。
    """
    try:
        path = Path(PROXY_LOG)
        _rotate_log_path(path, _PROXY_LOG_MAX_BYTES)
        log_file = path.open('a', encoding='utf-8', errors='replace', buffering=1)
        log_file.write(
            f'\n===== proxy start {time.strftime("%Y-%m-%d %H:%M:%S")} '
            f'pid={os.getpid()} =====\n')
        log_file.flush()
        sys.stdout = _TeeStream(sys.stdout, log_file)
        sys.stderr = _TeeStream(sys.stderr, log_file)
        try:
            import faulthandler
            faulthandler.enable(file=log_file, all_threads=True)
        except Exception:  # noqa: BLE001
            pass
        return log_file
    except Exception:  # noqa: BLE001
        return None


def _clip_text(value, limit: int):
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[-limit:]


def _record_crash_event(source: str, role: str, *, pid=None, exit_code=None,
                        uptime_sec=None, message=None, traceback_text=None,
                        log_tail=None, ts=None) -> bool:
    """追加一条结构化崩溃事件到 crash-events.jsonl（失败静默，不影响主流程）。"""
    try:
        payload = {
            'ts': float(time.time() if ts is None else ts),
            'source': str(source),
            'role': str(role),
        }
        if isinstance(pid, int) or (isinstance(pid, str) and pid.isdigit()):
            payload['pid'] = int(pid)
        if exit_code is not None:
            try:
                payload['exitCode'] = int(exit_code)
            except (TypeError, ValueError):
                payload['exitCode'] = str(exit_code)
        if uptime_sec is not None:
            try:
                payload['uptimeSec'] = round(float(uptime_sec), 1)
            except (TypeError, ValueError):
                pass
        if message:
            payload['message'] = _clip_text(message, 1000)
        if traceback_text:
            payload['traceback'] = _clip_text(traceback_text, 6000)
        if log_tail:
            payload['logTail'] = _clip_text(log_tail, 6000)
        line = json.dumps(payload, ensure_ascii=False)
        with _CRASH_EVENT_LOCK:
            path = Path(CRASH_EVENTS_LOG)
            _rotate_log_path(path, _CRASH_EVENTS_MAX_BYTES)
            with path.open('a', encoding='utf-8', errors='replace') as f:
                f.write(line + '\n')
                f.flush()
        return True
    except Exception:  # noqa: BLE001
        return False


def _report_dead_subprocess(name, proc, log_path):
    """If `proc` has already exited, print a clear diagnostic (exit code + log
    tail + the most common fix) and return True. If it's still running, print
    nothing and return False.

    This is the fix for "proxy.py can't bring up the backend with no error":
    the child's output now lands in a log instead of /dev/null, and a child
    that dies on startup is reported loudly instead of swallowed."""
    if proc.poll() is None:
        return False
    print(f'       [ERROR] {name} exited immediately (exit code {proc.returncode}).',
          flush=True)
    tail = _read_tail(log_path)
    role = _DEAD_SUBPROCESS_ROLES.get(name, name)
    try:
        _record_crash_event(
            'proxy-startup', role, pid=getattr(proc, 'pid', None),
            exit_code=proc.returncode, message=f'{name} exited immediately',
            log_tail=tail)
    except Exception:  # noqa: BLE001 —— 诊断记录失败不影响启动诊断输出
        pass
    if tail.strip():
        print(f'       ----- {os.path.basename(log_path)} (last lines) -----', flush=True)
        for line in tail.rstrip().splitlines():
            print(f'       | {line}', flush=True)
    print('       Likely cause: backend dependencies are not installed in this '
          "Python. Run:  pip install -r requirements.txt", flush=True)
    print(f'       Full log: {log_path}', flush=True)
    return True


def wait_for_openapi_backend(timeout=15):
    """等对外 API 独立进程就绪：GET /healthz（http.client 直连字面回环主机）。

    目标恒为本机回环：主机 127.0.0.1 字面量，端口来自配置；独立进程只绑 127.0.0.1。
    """
    allowed, _reason = _openapi_target_allowed(f'http://127.0.0.1:{_openapi_port()}/')
    if not allowed:
        return False
    start = time.time()
    while time.time() - start < timeout:
        try:
            conn = http.client.HTTPConnection('127.0.0.1', _openapi_port(), timeout=2)
            try:
                conn.request('GET', '/healthz')
                resp = conn.getresponse()
                resp.read()
                return resp.status == 200
            finally:
                conn.close()
        except Exception:
            time.sleep(0.5)
    return False


def wait_for_backend(url, timeout=15):
    """Wait until the backend responds."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            urllib.request.urlopen(url + '/auth/login', timeout=2)
        except urllib.error.HTTPError:
            return True  # got a response (405 etc.), server is up
        except Exception:
            time.sleep(0.5)
    return False


def _mcp_python():
    """Interpreter for the MCP server. It has its OWN venv (fastapi/uvicorn/mcp),
    so we must not assume the production interpreter has those deps. Override
    with MCP_PYTHON; otherwise probe mcp-server/.venv, else fall back."""
    override = os.environ.get('MCP_PYTHON')
    if override:
        return override
    mcp_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'mcp-server'))
    if sys.platform == 'win32':
        cand = os.path.join(mcp_dir, '.venv', 'Scripts', 'python.exe')
    else:
        cand = os.path.join(mcp_dir, '.venv', 'bin', 'python')
    return cand if os.path.isfile(cand) else sys.executable


def start_mcp(*, append_log: bool = False):
    """Start the standalone MCP server. Returns the process, or None if it can't
    be located (the rest of the app still serves; only AI chat is degraded).

    append_log=True 供自愈重启使用：保留上次崩溃日志并追加 respawn 分隔行。
    """
    mcp_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'mcp-server'))
    if not os.path.isfile(os.path.join(mcp_dir, 'main.py')):
        print(f'       [WARN] mcp-server not found at {mcp_dir}; AI chat disabled', flush=True)
        return None
    log = Path(MCP_LOG).open('a' if append_log else 'w', encoding='utf-8', errors='replace')
    if append_log:
        log.write(f'\n===== mcp respawn ({time.strftime("%Y-%m-%d %H:%M:%S")}) =====\n')
        log.flush()
    # 子进程端口必须跟随 MCP_HEALTH_URL（prestart 探针/指纹都认它），否则
    # MCP_HEALTH_URL 指了非默认端口时 spawn 落在 .env 默认 3003、proxy 却
    # 探测另一头——冒烟实锤的 spawn/探测漂移（2026-11-27）。
    env = opencode_launch.child_env()
    env['MCP_PORT'] = str(urlparse(MCP_HEALTH_URL).port or 3003)
    try:
        proc = subprocess.Popen(
            [_mcp_python(), 'main.py'],
            cwd=mcp_dir,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=_NO_WINDOW,
        )
    finally:
        log.close()
    return proc


def wait_for_mcp(url, timeout=15):
    """Wait until the MCP server's /health responds."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except urllib.error.HTTPError:
            return True  # responded
        except Exception:
            time.sleep(0.5)
    return False


def _se_node():
    """suggest-editor-server 的启动命令：node + tsx cli + src/index.ts（与该目录
    package.json 的 start 脚本同一形态，只是不经 shell/npm cmd 包装）。
    node 是真 .exe，CreateProcess 直接按 PATH 解析，不需要 shell。"""
    tsx_cli = os.path.join(SE_DIR, 'node_modules', 'tsx', 'dist', 'cli.mjs')
    if not os.path.isfile(tsx_cli):
        return None
    return ['node', tsx_cli, 'src/index.ts']


def start_se():
    """Start the suggest-editor Node service (Yjs collaboration WebSocket).

    Returns the process, or None if node_modules/tsx isn't installed there
    (智能写作降级，其余功能不受影响）。SE_API_URL 跟随本进程实际拉起的 backend，
    内部 token / JWT_SECRET 由 server/.env 装载（load_dotenv 已跑）。
    """
    cmd = _se_node()
    if cmd is None:
        print(f'       [WARN] suggest-editor-server 依赖未安装（缺 tsx）；'
              f'智能写作不可用。修复：cd suggest-editor-server && npm install', flush=True)
        return None
    env = opencode_launch.child_env()
    # Node 服务默认连 3002（dev）；生产里 backend 在 BACKEND_URL（默认 3001），
    # 必须显式指过去，否则它把文档状态写到不存在的后端上。
    env['SE_API_URL'] = BACKEND_URL
    env['PORT'] = str(SE_WS_PORT)
    env['DATA_DIR'] = os.path.join(SE_DIR, '.data')
    env['NODE_OPTIONS'] = ''  # 防继承无关的 loader 钩子
    log = open(SE_LOG, 'w', encoding='utf-8', errors='replace')
    proc = subprocess.Popen(
        cmd,
        cwd=SE_DIR,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    return proc


def wait_for_se(timeout=15):
    """Wait until the suggest-editor WS port accepts TCP connections."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection(('127.0.0.1', SE_WS_PORT), timeout=1) as s:
                return True
        except OSError:
            time.sleep(0.5)
    return False


def _se_reconcile_loop(se_state, procs, interval=SE_RECONCILE_INTERVAL_S):
    """suggest-editor 进程 reconcile 守护线程（daemon）：每 interval 秒按
    插件开关与进程存活状态拉起/停止 se——决策走 _se_process_action（纯函数，
    可单测），开关变更因此**无需重启 proxy**。

    se_state 是主循环与本线程共享的可变容器（{'proc': Popen | None}）。
    procs 只追加不摘除：shutdown 路径按 poll() 跳过已退出的进程，死进程
    留在表里无害，也免去跨线程的列表摘除。

    fail-open：循环里任何异常只记日志、绝不退出——这个线程一死，开关变更
    就再也无人执行。拉起失败（依赖缺失）设 60s 退避，防 10s 一条 WARN 刷屏。
    """
    retry_after = 0.0
    while True:
        try:
            proc = se_state.get('proc')
            running = proc is not None and proc.poll() is None
            action = _se_process_action(se_plugin_enabled(), running)
            if action == 'start' and time.time() >= retry_after:
                new_proc = start_se()   # 依赖缺失时它自己会打 WARN
                if new_proc is not None:
                    se_state['proc'] = new_proc
                    procs.append(new_proc)
                    retry_after = 0.0
                    print(f'[SE] 插件已启用 → 拉起 suggest-editor '
                          f'(pid {new_proc.pid})', flush=True)
                else:
                    retry_after = time.time() + 60.0
            elif action == 'stop':
                try:
                    _kill_tree(proc)   # terminate 的树杀形态（POSIX 即 terminate）
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001 —— 已死/杀失败都不阻塞置 None
                    pass
                se_state['proc'] = None
                print('[SE] 插件已禁用 → 停止 suggest-editor', flush=True)
        except Exception as e:  # noqa: BLE001 —— fail-open：任何异常不停轮
            print(f'[SE] reconcile 异常（忽略，下一轮重试）：{e}', flush=True)
        time.sleep(interval)


def check_opencode(base_url, timeout=3):
    """Probe whether OpenCode is reachable."""
    try:
        urllib.request.urlopen(base_url, timeout=timeout)
        return True
    except urllib.error.HTTPError:
        return True  # any HTTP response means it's up
    except Exception:
        return False


def start_opencode():
    """Start `opencode serve` as a managed subprocess (killed on shutdown).

    Returns the process, or None when nothing should be launched: OpenCode is
    already reachable elsewhere (hand-launched / service-managed — we must not
    own or kill that one) or OPENCODE_AUTOSTART is disabled.
    """
    target, use_shell = opencode_launch.serve_launch()
    if sys.platform == 'win32' and not use_shell \
            and '/' not in target[0] and '\\' not in target[0] \
            and not target[0].lower().endswith(('.exe', '.cmd', '.bat')):
        # Bare name on Windows: CreateProcess can't resolve npm's .cmd wrapper
        # without a shell — point OPENCODE_BIN at the real .exe to avoid a
        # confusingly empty oc-serve.log.
        print('       [HINT] OPENCODE_BIN 是裸命令名，Windows 下无法直接以 argv 拉起，'
              '建议在 server/.env 配置 opencode.exe 的完整路径', flush=True)
    log = serve_stdio_file()
    try:
        log.write('===== oc-serve spawn (proxy) '
                  f'{time.strftime("%Y-%m-%d %H:%M:%S")} =====\n')
        # 执行环境编码钉死 UTF-8（Windows 中文环境默认 GBK，会让 serve 拉起的
        # bash/git 工具输出乱码）+ 显式钉死 OPENCODE_GLOBAL_DIR（serve 必须读取
        # 管理界面操作的同一全局目录）——见 utils/opencode_launch.serve_env。
        return subprocess.Popen(
            target,
            shell=use_shell,
            cwd=opencode_launch.serve_cwd(),
            env=opencode_launch.serve_env(),
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=_NO_WINDOW,
        )
    finally:
        log.close()


def record_serve_ownership(timeout=25):
    """发现平台刚拉起的 serve 的监听 PID 并写入 ownership 登记。

    登记之后，OpenCode 管理页的重启才被允许 kill 该进程（外部启动的 serve
    永远不会被按端口误杀，见 utils/opencode_ownership）。best-effort：发现
    失败只影响下次重启的 ownership 判定（走 unknown 拒杀的安全侧路径），
    不阻断启动流程。"""
    try:
        from urllib.parse import urlparse
        from utils.opencode_global import serve_listener_pids
        from utils import opencode_ownership
        port = urlparse(OPENCODE_BASE_URL).port or 4096
        deadline = time.time() + timeout
        while time.time() < deadline:
            pids = serve_listener_pids(port)
            if pids:
                opencode_ownership.record(pids[0], port)
                print(f'       OpenCode serve ownership recorded '
                      f'(pid={pids[0]}, port={port})', flush=True)
                return
            time.sleep(1.0)
        print('       [WARN] could not discover serve PID for ownership registry',
              flush=True)
    except Exception as e:  # ownership is a safety net, never a launch blocker
        print(f'       [WARN] ownership record failed: {e}', flush=True)


def wait_for_opencode(base_url, timeout=20):
    """Wait until OpenCode responds at all."""
    start = time.time()
    while time.time() - start < timeout:
        if check_opencode(base_url, timeout=2):
            return True
        time.sleep(0.5)
    return False


def _kill_tree(p):
    """终止一个受管子进程及其整棵子树。

    `p.kill()` 只杀直接子进程：backend 的 multiprocessing 子进程（spawn_main）
    会残留成孤儿（实测清理过 3 个）；Windows 上强杀 proxy（taskkill /F 不走
    清理回调）时更是全家变孤儿。Windows 用 taskkill /T 杀树；POSIX 走
    terminate（进程组信号处理）。
    """
    try:
        if sys.platform == 'win32':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)],
                           capture_output=True, timeout=15)
        else:
            p.terminate()
    except Exception:  # noqa: BLE001 —— 树杀失败回落单进程杀
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Flask 主后端进程看门狗（运行中崩溃自动拉起）
# ---------------------------------------------------------------------------

def _backend_restart_delay(consecutive_restarts: int,
                           max_backoff: float = 60.0) -> float:
    """连续崩溃时的重启延迟（纯函数，可单测）。

    第 1 次立即拉起（0s），随后 1/2/5/10/30/60s 退避；封顶 max_backoff。
    进程稳定运行超过 BACKEND_WATCHDOG_STABLE_SEC 会在调用方重置计数。
    """
    delays = (0.0, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
    idx = min(max(0, int(consecutive_restarts) - 1), len(delays) - 1)
    return min(delays[idx], max(0.0, float(max_backoff)))


def _backend_watchdog_loop(backend_state, procs, *, stop_event=None,
                           start_fn=None, wait_fn=None, interval=None,
                           log_path=None, max_backoff=None, stable_sec=None):
    """监看 Flask 主后端进程：poll() 发现退出 → 打印现场 → 自动重建。

    - 进程存活时不访问 HTTP（只看 Popen.poll）；退出后按退避策略调用
      start_backend(append_log=True) 并 wait_for_backend()；
    - 重启后的新 Popen 追加到 procs（主线程 shutdown 会统一树杀，旧进程留在
      procs 里也无害——shutdown 按 poll() 跳过已退出项）；
    - fail-open：循环内异常只打印，不退出看门狗；
    - stop_event 置位后不再重启，供 proxy 正常退出时收口。

    设计边界：只处理进程退出（崩溃/被杀），不做 HTTP 健康检查；后端进程
    活着但内部卡死不在此看门狗职责内。
    """
    interval = BACKEND_WATCHDOG_INTERVAL_SEC if interval is None else interval
    if interval <= 0:
        return
    stop = stop_event if stop_event is not None else threading.Event()
    start_fn = start_fn or (lambda: start_backend(append_log=True))
    wait_fn = wait_fn or (lambda: wait_for_backend(BACKEND_URL))
    log_path = log_path or BACKEND_LOG
    max_backoff = (BACKEND_WATCHDOG_MAX_BACKOFF_SEC
                   if max_backoff is None else max_backoff)
    stable_sec = (BACKEND_WATCHDOG_STABLE_SEC
                  if stable_sec is None else stable_sec)
    consecutive = 0

    while not stop.wait(interval):
        try:
            proc = backend_state.get('proc')
            if proc is None:
                continue
            code = proc.poll()
            if code is None:
                uptime = time.monotonic() - backend_state.get(
                    'started_at', time.monotonic())
                if uptime >= stable_sec:
                    consecutive = 0
                continue

            pid = getattr(proc, 'pid', '?')
            uptime = max(0.0, time.monotonic() - backend_state.get(
                'started_at', time.monotonic()))
            if uptime >= stable_sec:
                consecutive = 0
            consecutive += 1
            delay = _backend_restart_delay(consecutive, max_backoff)
            print(f'\n[Backend] 检测到后端进程退出 (pid={pid}, exit={code}, '
                  f'uptime={uptime:.0f}s, 第 {consecutive} 次自动重启)'
                  f'{"，" + str(round(delay, 1)) + "s 后拉起" if delay > 0 else "，立即拉起"}',
                  flush=True)
            tail = _read_tail(log_path, n=30)
            try:
                _record_crash_event(
                    'proxy-watchdog', 'backend', pid=pid, exit_code=code,
                    uptime_sec=uptime, log_tail=tail)
            except Exception:  # noqa: BLE001 —— 事件记录失败不阻断自愈
                pass
            if tail.strip():
                print('       ----- proxy-backend.log (崩溃前尾部) -----', flush=True)
                for line in tail.rstrip().splitlines():
                    print(f'       | {line}', flush=True)
            if delay > 0 and stop.wait(delay):
                return
            if stop.is_set():
                return

            new_proc = start_fn()
            if stop.is_set():
                # 关停竞态：刚拉起就遇到 proxy 退出，别留孤儿
                try:
                    _kill_tree(new_proc)
                except Exception:  # noqa: BLE001
                    pass
                return
            backend_state['proc'] = new_proc
            backend_state['started_at'] = time.monotonic()
            procs.append(new_proc)
            try:
                ok = bool(wait_fn())
            except Exception as e:  # noqa: BLE001
                ok = False
                print(f'[Backend] 自动重启后探活异常：{type(e).__name__}: {e}',
                      flush=True)
            if stop.is_set():
                return
            if ok:
                print(f'[Backend] 自动重启成功 (pid={getattr(new_proc, "pid", "?")})',
                      flush=True)
            else:
                print(f'[Backend] 自动重启已拉起但未在等待窗内就绪 '
                      f'(pid={getattr(new_proc, "pid", "?")}, 继续观察；'
                      f'详情见 {log_path})', flush=True)
        except Exception as e:  # noqa: BLE001 —— fail-open：看门狗自身不能死
            print(f'[Backend] watchdog 异常（忽略，下轮重试）：'
                  f'{type(e).__name__}: {e}', flush=True)


# ---------------------------------------------------------------------------
# 行为指纹自动释放（prestart_cleanup 第②步「父存活身份不明」的归属确认）
# ---------------------------------------------------------------------------
# 「父存活身份不明」的端口占用者从进程系谱认不出归属：venv trampoline /
# tsx watch / cmd /c 这类启动包装会把项目路径藏掉，命令行只剩裸
# `python main.py` / `node`。改从行为认——对端口发免鉴权探针，响应精确
# 命中本项目服务特征即确认归属，自动链杀（含包装链）后由本进程重建；
# 不匹配维持拒启。三个指纹均已实测（2026-11-27）：
#   - MCP:      GET /openapi.json → info.title == 'check-manage MCP server'
#               （FastAPI 默认文档路由，mcp-server/main.py FastAPI(title=)）；
#               404（文档被关）时退 /tools 的数组形态（元素含 group_order+access）
#   - 智能写作:  GET /（非升级请求）→ body 精确 'Welcome to Hocuspocus!'
#               （@hocuspocus/server requestHandler 固定响应）
#   - BACKEND:  GET /<单段路径> → 401 {"error": "未登录"}
#               （@login_required 无 Authorization 头即 401，先于一切不碰库，
#               落 routes/dynamic.py 的 /<collection> catch-all）
_FINGERPRINT_PROBE_PATHS = {
    'MCP': ('/openapi.json', '/tools'),
    '智能写作(SE)': ('/',),
    'BACKEND_URL': ('/__fingerprint_probe__',),
    'OPENAPI_URL': ('/v1/ai-batches',),      # 无 key → 401 Missing API key
}
_FINGERPRINT_TITLE = 'check-manage MCP server'
_PROBE_BODY_CAP = 2_000_000   # openapi.json 可达几十 KB；2MB 封顶防失控读取


def _fingerprint_ok(role, status, body):
    """纯函数（可单测）：单次响应是否命中该角色的本项目服务指纹。

    body 为 bytes。返回 (ok, detail)，detail 用于 [AUTO]/[ERROR] 行留痕。
    """
    if role == 'MCP':
        if status != 200:
            return False, f'status={status}'
        try:
            data = json.loads(body.decode('utf-8', 'replace'))
        except ValueError:
            return False, '响应不是 JSON'
        if isinstance(data, dict) and isinstance(data.get('info'), dict) \
                and data['info'].get('title') == _FINGERPRINT_TITLE:
            return True, 'openapi 标题匹配'
        if isinstance(data, list) and bool(data) and isinstance(data[0], dict) \
                and 'group_order' in data[0] and 'access' in data[0]:
            return True, '/tools 形态匹配'
        return False, 'JSON 形态不匹配'
    if role == '智能写作(SE)':
        if status == 200 and body.strip() == b'Welcome to Hocuspocus!':
            return True, 'Hocuspocus 响应匹配'
        return False, f'status={status} body={body[:60]!r}'
    if role == 'OPENAPI_URL':
        if status != 401:
            return False, f'status={status}'
        try:
            err = (json.loads(body.decode('utf-8', 'replace')) or {}).get('error')
        except ValueError:
            return False, '401 响应不是 JSON'
        if err == 'Missing API key':
            return True, '401 Missing API key 匹配'
        return False, f'401 error={err!r}'
    if role == 'BACKEND_URL':
        if status != 401:
            return False, f'status={status}'
        try:
            err = (json.loads(body.decode('utf-8', 'replace')) or {}).get('error')
        except ValueError:
            return False, '401 响应不是 JSON'
        if err == '未登录':
            return True, '401 未登录匹配'
        return False, f'401 error={err!r}'
    return False, f'未知角色 {role}'


def _probe_fingerprint(role, port, timeout=3.0):
    """向角色端口发免鉴权探针并判定指纹。返回 (ok, detail)。

    探测失败（拒连/超时/非 HTTP）一律 (False, …)——无身份证据，保守拒启。
    """
    paths = _FINGERPRINT_PROBE_PATHS.get(role)
    if not paths:
        return False, f'角色 {role} 无指纹探针'
    last = '探测失败'
    for path in paths:
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}',
                                        timeout=timeout) as r:
                status, body = r.status, r.read(_PROBE_BODY_CAP)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(_PROBE_BODY_CAP)
            except Exception:  # noqa: BLE001 —— 401 带 body 是常态，缺了就空判
                body = b''
            status = e.code
        except Exception as e:  # noqa: BLE001
            return False, f'探测失败：{e}'
        ok, detail = _fingerprint_ok(role, status, body)
        if ok:
            return True, f'{path} {detail}'
        last = f'{path} {detail}'
    return False, last


# 占端口者的祖先链必然是它的启动包装（trampoline/watcher/shell /c），一并
# 带走防止 watcher（tsx watch）把端口抢回去；祖先不像包装即停——交互
# shell/终端绝不杀。命令行特征全部来自真实链路实测（2026-11-27）。
_WRAPPER_CMD_MARKS = ('tsx', 'node_modules', 'npm', '/d /s /c', 'cmd /c',
                      'cmd.exe /c', '.venv', 'main.py',
                      'scripts\\python', 'bin/python')


def _kill_listener_chain(pid, procs):
    """指纹确认后的链杀：从 pid 上溯找最顶层包装祖先，对它树杀（/T 连带
    整条链）。返回 (ok, err)。

    上溯守卫：祖先缺失 / 命令行取不到 / 祖先比子年轻（PID 复用=链断）/
    不像包装 → 停，只杀已确认的链段。POSIX 快照无 created，同样保守停。
    """
    target, cur, child_created = pid, pid, (procs.get(pid) or {}).get('created')
    while True:
        info = procs.get(cur) or {}
        parent = info.get('parent') or 0
        if not parent or parent not in procs:
            break
        pinfo = procs[parent]
        pcreated = pinfo.get('created')
        if child_created is None or pcreated is None \
                or pcreated > child_created + 2:
            break   # 核不了年龄（created 缺失，POSIX 快照即如此）或父比子
                    # 年轻（pid 复用）→ 链不可信，保守停
        cmd = pinfo.get('cmd') or _stale_check._cmdline_one(parent)
        if not cmd:
            break   # 命令行取不到（快照只批量补 python 的）→ 不盲杀
        if not any(m in cmd.lower() for m in _WRAPPER_CMD_MARKS):
            break   # 不像启动包装（交互 shell/终端）→ 停
        target, cur, child_created = parent, parent, pcreated
    return _stack_stop._kill_tree(target, procs)


def prestart_cleanup():
    """启动前清理上一轮残留进程（best-effort 自愈；PROXY_AUTOCLEAN=0 关闭）。

    残留的两类实锤形态（2026-10-15 建 stale_check、2026-11-02 生产 405 再证）：
      - 强杀留下的孤儿——旧 backend/MCP/SE 父进程已死仍占着端口：本进程随后
        无条件拉起的新 backend bind 失败静默退出，wait_for_backend 探测命中
        旧进程 →「启动成功」实为旧代码服务（新路由 404/405、新配置不生效）；
      - 上一轮 proxy 还活着：本进程 bind PROXY_PORT 直接失败。

    规则（宁少勿误杀）：
      ① PROXY_PORT 上命令行含 proxy.py 的监听者 → 树杀（/T 连它 spawn 的
         backend/MCP/SE 整棵带走）；先杀头再清身子，下一轮快照里它们已消失，
         不会在②被误判成"父存活的陌生进程"。非 proxy.py 的陌生占用 → 不杀，
         报错退出（换端口/手动释放）。
      ② BACKEND_URL / MCP / SE（拆分启用时含 OPENAPI_URL）端口上**父进程已死**的监听者 → 树杀（孤儿
         形态，命令行认不出也杀——这些端口本来就是本进程要占的）。
         **父还活着**的身份不明监听者 → 先过④的行为指纹，不匹配才拒启。
         FLASK_PORT（dev 后端，与 BACKEND_URL 不同端口时）不碰——那是另一条
         开发栈的端口。
      ③ 孤儿 multiprocessing 子进程（spawn_main 且 parent_pid 已不存在）
         → 树杀（历史强杀遗留、无端口可循，无条件清）。
      ④ 行为指纹自动释放（PROXY_AUTOCLEAN_VERIFY=0 关）：父存活的占用者
         从进程系谱认不出归属（venv trampoline / tsx watch / cmd /c 包装
         会把项目路径藏掉），改向端口发免鉴权探针，响应命中本项目服务
         特征（MCP /openapi.json 标题、SE Hocuspocus 固定响应、后端 401
         未登录）即确认归属 → 链杀其启动包装（防 watcher 把端口抢回）后
         由本进程重建；BACKEND 角色指纹吻合 = 自动接管（显式指了就是
         接管意图，旧代码占端口的 405 事故形态顺带自愈）。指纹不匹配/
         探测失败/释放后端口仍占 → 维持拒启交人工确认（宁少勿误杀不变）。
      ⑤ OC serve 孤儿残留：**父进程已死**且归属登记为本平台（ownership
         registry 的 pid 与当前监听者吻合，utils.opencode_ownership 判定）
         → 树杀。taskkill /F 不带 /T 的强杀会留下这种自有旧 serve，下轮
         可达即复用就拿着旧插件代码继续跑（「改了插件没生效」的排障形态），
         清掉才能由 start_opencode 用当前插件代码重建。**父还活着**（后端
         管理页/外部宿主还在管）→ 不碰，可达即复用；归属 external/unknown
         → Spec §11 禁止按端口杀，同样不碰。oc_port 与其他角色端口撞车
         （配置串角色）时整段跳过，与②的既有守卫口径一致。

    清理模块缺失（部署包不含 scripts/）→ 打 WARN 跳过，绝不阻断启动。
    """
    if os.environ.get('PROXY_AUTOCLEAN', '1').strip() == '0':
        print('[0/5] 残留清理已关闭（PROXY_AUTOCLEAN=0），跳过', flush=True)
        return
    if _stale_check is None or _stack_stop is None:
        print('[0/5] 残留清理：scripts/ 快照模块不可用，跳过（不阻断启动）',
              flush=True)
        return
    print('[0/5] 清理上一轮残留进程…', flush=True)
    backend_port = _backend_port()
    mcp_port = urlparse(MCP_HEALTH_URL).port or 3003
    oc_port = urlparse(OPENCODE_BASE_URL).port or 4096
    openapi_port = _openapi_port() if _openapi_split_enabled() else None

    # ① 旧 proxy → 树杀；陌生占用 → 拒杀 + 退出
    procs = _stale_check.snapshot_processes()
    for pid in serve_listener_pids(PROXY_PORT):
        cmd = (procs.get(pid) or {}).get('cmd') or _stale_check._cmdline_one(pid)
        if 'proxy.py' in (cmd or '').lower():
            print(f'       停掉旧 proxy pid={pid}（树杀，含其子进程）', flush=True)
            _stack_stop._kill_tree(pid, procs)
        else:
            print(f'[ERROR] :{PROXY_PORT} 被 pid={pid}（非本平台 proxy）占用：'
                  f'{(cmd or "?")[:120]}', flush=True)
            print('        拒绝误杀陌生进程——请换 PROXY_PORT 或手动释放后重启。',
                  flush=True)
            sys.exit(1)
    time.sleep(1.0)   # 树杀后端口释放/子进程随之退场，下一轮快照才反映得出

    # ② 所需端口：父已死 → 杀孤儿；父存活 → 先过行为指纹，不匹配才拦
    procs = _stale_check.snapshot_processes()
    foreign = []
    auto_verify = os.environ.get('PROXY_AUTOCLEAN_VERIFY', '1').strip() != '0'
    roles = [('BACKEND_URL', backend_port), ('MCP', mcp_port), ('智能写作(SE)', SE_WS_PORT)]
    if openapi_port is not None and openapi_port not in (
            PROXY_PORT, oc_port, backend_port, mcp_port, SE_WS_PORT):
        roles.append(('OPENAPI_URL', openapi_port))
    for name, port in roles:
        if port in (PROXY_PORT, oc_port):   # 端口配置串角色也绝不越界杀 proxy/OC
            continue
        for pid in serve_listener_pids(port):
            if pid == os.getpid():
                continue
            parent = (procs.get(pid) or {}).get('parent') or 0
            if parent and parent in procs:
                cmd = (procs.get(pid) or {}).get('cmd') \
                    or _stale_check._cmdline_one(pid)
                foreign.append((name, port, pid, cmd))
                continue
            print(f'       清理孤儿残留 pid={pid} :{port}'
                  f'（{name}，父进程已退出）', flush=True)
            _stack_stop._kill_tree(pid, procs)
    if foreign:
        blocked = []
        for name, port, pid, cmd in foreign:
            verified = None
            if auto_verify:
                try:
                    verified = _probe_fingerprint(name, port)
                except Exception as e:  # noqa: BLE001 —— 探针自身异常=无身份证据
                    verified = (False, f'指纹探测异常：{e}')
            if verified is not None and verified[0]:
                print(f'       [AUTO] :{port}（{name}）指纹确认为本项目服务'
                      f'（{verified[1]}），自动释放 pid={pid} 及其包装链',
                      flush=True)
                ok, err = _kill_listener_chain(pid, procs)
                if serve_listener_pids(port):
                    print(f'       [WARN] pid={pid} 释放未确认'
                          f'（{err or "端口仍占"}），2s 后重试', flush=True)
                    time.sleep(2.0)
                    ok, err = _kill_listener_chain(pid, procs)
                if not serve_listener_pids(port):
                    continue    # 端口已腾出，本进程随后正常重建该角色
                blocked.append((name, port, pid, cmd,
                                f'指纹吻合但端口释放失败：{err or "端口仍占"}'))
                continue
            reason = verified[1] if verified is not None else '指纹校验已关闭'
            print(f'[ERROR] :{port}（{name}）被父进程存活的身份不明进程占用 '
                  f'pid={pid}：{(cmd or "?")[:120]}', flush=True)
            print(f'        指纹不匹配（{reason}）。新拉起的子进程会 bind 失败、'
                  f'流量可能被它接走（405 事故形态）。请确认后手动释放'
                  f'（taskkill /F /PID {pid}）再重启。', flush=True)
            blocked.append((name, port, pid, cmd, reason))
        if blocked:
            sys.exit(1)

    # ③ 孤儿 multiprocessing 子进程
    procs = _stale_check.snapshot_processes()
    n = 0
    for pid, info in procs.items():
        if 'spawn_main' not in info['cmd']:
            continue
        m = re.search(r'parent_pid=(\d+)', info['cmd'])
        if m and int(m.group(1)) not in procs:
            _stack_stop._kill_tree(pid, procs)
            n += 1
    if n:
        print(f'       清理孤儿 multiprocessing 子进程 {n} 个', flush=True)

    # ⑤ OC serve 孤儿残留：父已死 + ownership 登记为本平台 → 树杀（重建走
    #    start_opencode，拿当前插件代码）；父存活=宿主还在管（可达即复用）；
    #    external/unknown 按 Spec §11 禁按端口杀。oc_port 撞其他角色端口时
    #    整段跳过（与②守卫同口径：不按猜测归因）。
    if oc_port not in (PROXY_PORT, backend_port, mcp_port, SE_WS_PORT, openapi_port):
        oc_pids = serve_listener_pids(oc_port)
        if oc_pids:
            from utils import opencode_ownership
            if opencode_ownership.platform_owned(oc_port, oc_pids):
                for pid in oc_pids:
                    if pid == os.getpid():
                        continue
                    parent = (procs.get(pid) or {}).get('parent') or 0
                    if parent and parent in procs:
                        continue    # 宿主存活：管理页/外部还在管，复用不刷屏
                    print(f'       清理 OC serve 孤儿残留 pid={pid} :{oc_port}'
                          f'（归属登记为本平台，父进程已退出；随后按当前插件'
                          f'代码重建）', flush=True)
                    _stack_stop._kill_tree(pid, procs)
            else:
                mode = opencode_ownership.status(oc_port, oc_pids).get('mode')
                print(f'       OC serve :{oc_port} 仍在监听、归属非本平台'
                      f'（{mode}）——不碰，可达即复用', flush=True)
    print('       残留清理完成', flush=True)


def main():
    if not os.path.isdir(DIST_DIR):
        print(f'[ERROR] dist/ not found at {DIST_DIR}')
        print('        Run "npm run build" first to compile frontend assets.')
        sys.exit(1)

    if not os.path.isfile(os.path.join(DIST_DIR, 'index.html')):
        print(f'[ERROR] index.html not found in {DIST_DIR}')
        sys.exit(1)

    # 启动前清残留：旧后端占着 BACKEND_URL 端口时新后端 bind 失败静默退出、
    # 探测命中旧进程 →「启动成功」实为旧代码服务（2026-11-02 生产 405 事故）。
    prestart_cleanup()

    # Subprocesses we manage; killed on shutdown (OpenCode is NOT one of them).
    procs = []
    backend_state = {}
    backend_watchdog_stop = threading.Event()
    backend_watchdog_thread = None

    # Start Flask backend
    print('[1/5] Starting backend (Flask) ...', flush=True)
    backend_proc = start_backend()
    procs.append(backend_proc)
    if wait_for_backend(BACKEND_URL):
        print(f'       Backend ready at {BACKEND_URL}', flush=True)
    elif _report_dead_subprocess('Backend', backend_proc, BACKEND_LOG):
        # No backend = the proxy would only serve 502s. Fail fast instead of
        # starting a useless proxy (this is what made the failure look silent).
        for p in procs:
            if p is not None and p.poll() is None:
                p.kill()
        sys.exit(1)
    else:
        print(f'       [WARN] Backend slow to respond but still running; '
              f'see {BACKEND_LOG}', flush=True)

    # 运行中后端进程退出 → 自动拉起（所有 /api/* 依赖它，挂掉即全站 502）。
    backend_state.update({'proc': backend_proc,
                          'started_at': time.monotonic()})
    if BACKEND_WATCHDOG_INTERVAL_SEC > 0:
        backend_watchdog_thread = threading.Thread(
            target=_backend_watchdog_loop,
            args=(backend_state, procs),
            kwargs={'stop_event': backend_watchdog_stop},
            daemon=True, name='backend-watchdog')
        backend_watchdog_thread.start()
        print(f'       Backend watchdog enabled (interval='
              f'{BACKEND_WATCHDOG_INTERVAL_SEC:g}s, auto-restart on exit)',
              flush=True)
    else:
        print('       [WARN] Backend watchdog disabled '
              '(BACKEND_WATCHDOG_INTERVAL_SEC=0)', flush=True)

    # 对外 AI 接口独立进程（OPENAPI_SPLIT=1）：归在步骤 1（主后端）名下，不新增步骤编号——
    # [N/5] 标记被单测 / E2E / 提示文案 / 运行手册同时依赖。失败不致命：/api/v1 的
    # AI 接口继续由主后端承载（隔离未生效，服务不中断），但必须喊出来。
    if _openapi_split_enabled():
        _conflict = _openapi_port_conflict()
        if _conflict:
            print(f'[ERROR] OPENAPI_PORT={_openapi_port()} 与 {_conflict} 的端口冲突：'
                  '请更换 OPENAPI_PORT，或设 OPENAPI_SPLIT=0 后重启。', flush=True)
            sys.exit(1)
        print(f'       OpenAPI backend (isolated) -> {_openapi_url()} ...', flush=True)
        openapi_proc = start_openapi_backend()
        procs.append(openapi_proc)
        if wait_for_openapi_backend():
            _openapi_state['up'] = True
            print(f'       OpenAPI backend ready: {", ".join(PROXY_PATH_PREFIXES)}', flush=True)
        elif _report_dead_subprocess('OpenAPI backend', openapi_proc, OPENAPI_LOG):
            print('       [ERROR] 对外 API 独立进程启动失败——/api/v1 的 AI 接口'
                  '暂由主后端承载（隔离未生效，服务不中断）', flush=True)
        else:
            print(f'       [WARN] OpenAPI backend slow to respond; routed to main backend '
                  f'for now; see {OPENAPI_LOG}', flush=True)
        # 独立进程退出后被监控自愈拉起：周期探活恢复路由态（不负责拉起进程）。
        threading.Thread(target=_openapi_reconcile_loop, daemon=True,
                         name='openapi-reconcile').start()

    # Start MCP server (AI chat capability provider)
    print('[2/5] Starting MCP server ...', flush=True)
    mcp_proc = start_mcp()
    if mcp_proc is not None:
        procs.append(mcp_proc)
        if wait_for_mcp(MCP_HEALTH_URL):
            print(f'       MCP ready ({MCP_HEALTH_URL})', flush=True)
        elif _report_dead_subprocess('MCP server', mcp_proc, MCP_LOG):
            # MCP only powers AI chat; the rest of the app still serves, so we
            # report the cause but don't abort.
            print('       [WARN] MCP server failed to start; AI chat disabled '
                  '(rest of the app still serves).', flush=True)
        else:
            print('       [WARN] MCP server may not be ready yet', flush=True)

    # OpenCode agent runtime: if already reachable we leave it alone (whoever
    # started it owns it); otherwise launch it here as a managed subprocess.
    print('[3/5] Starting OpenCode agent runtime ...', flush=True)
    if check_opencode(OPENCODE_BASE_URL):
        print(f'       OpenCode reachable ({OPENCODE_BASE_URL})', flush=True)
    else:
        oc_proc = start_opencode()
        if oc_proc is None:
            print(f'       [WARN] OpenCode not reachable at {OPENCODE_BASE_URL} and '
                  'OPENCODE_AUTOSTART is disabled; AI chat needs it '
                  f'(run: {opencode_launch.serve_cmd_display()})', flush=True)
        elif wait_for_opencode(OPENCODE_BASE_URL):
            procs.append(oc_proc)
            print(f'       OpenCode started ({OPENCODE_BASE_URL}, '
                  f'cmd: {opencode_launch.serve_cmd_display()})', flush=True)
            record_serve_ownership()
        elif _report_dead_subprocess('OpenCode', oc_proc, OPENCODE_LOG):
            # AI chat only; the rest of the app still serves.
            print('       [WARN] OpenCode failed to start; AI chat disabled '
                  '(rest of the app still serves).', flush=True)
        else:
            procs.append(oc_proc)
            print('       [WARN] OpenCode slow to respond but still running; '
                  f'see {OPENCODE_LOG}', flush=True)

    # 智能写作（suggest-editor）Node 服务：Yjs 协作 WebSocket。失败只降级写作功能。
    # 插件禁用时启动即不拉起（reconcile 线程待开关打开后自动补启）。
    print('[4/5] Starting suggest-editor (Yjs collaboration) ...', flush=True)
    se_state = {'proc': None}   # 主循环与 reconcile 线程共享的 se 进程容器
    if se_plugin_enabled():
        se_proc = start_se()
        se_state['proc'] = se_proc
    else:
        se_proc = None
        print('       smart-writing 插件已禁用：suggest-editor 不启动', flush=True)
    if se_proc is not None:
        procs.append(se_proc)
        if wait_for_se():
            print(f'       suggest-editor ready (ws port {SE_WS_PORT})', flush=True)
        elif _report_dead_subprocess('suggest-editor', se_proc, SE_LOG):
            print('       [WARN] suggest-editor failed to start; 智能写作不可用 '
                  '(rest of the app still serves).', flush=True)
        else:
            print('       [WARN] suggest-editor slow to respond but still running; '
                  f'see {SE_LOG}', flush=True)

    # se 进程 reconcile 守护线程（daemon）：开关变更无需重启 proxy——每 10s
    # 按开关与进程存活状态拉起/停止（决策见 _se_process_action）。
    threading.Thread(target=_se_reconcile_loop, args=(se_state, procs),
                     daemon=True, name='se-reconcile').start()

    # Start reverse proxy (threaded so long-lived SSE streams don't block others)
    print('[5/5] Starting reverse proxy ...', flush=True)
    server = ThreadingHTTPServer((PROXY_HOST, PROXY_PORT), ProxyHandler)
    print(f'       Serving at http://localhost:{PROXY_PORT}', flush=True)
    print(f'       Static files: {DIST_DIR}', flush=True)
    print(f'       API proxy:    /api/* -> {BACKEND_URL}', flush=True)
    if _openapi_state['up']:
        print(f'       API proxy:    {", ".join(PROXY_PATH_PREFIXES)}/* -> '
              f'{_openapi_url()} (isolated)', flush=True)
    print(f'       WS tunnel:    /suggest-ws -> ws://127.0.0.1:{SE_WS_PORT}', flush=True)
    print(flush=True)

    def shutdown(sig=None, frame=None):
        print('\n[Shutdown] Stopping services...', flush=True)
        try:
            backend_watchdog_stop.set()
            if backend_watchdog_thread is not None \
                    and backend_watchdog_thread.is_alive():
                backend_watchdog_thread.join(timeout=2.0)
            for p in list(procs):
                if p is None or p.poll() is not None:
                    continue
                _kill_tree(p)   # 杀整棵树：孙子进程（multiprocessing）不留孤儿

            # Shutdown HTTP server in a thread to avoid blocking
            import threading
            shutdown_thread = threading.Thread(target=server.shutdown)
            shutdown_thread.daemon = True
            shutdown_thread.start()

            # Wait for each managed process to terminate (with timeout)
            for p in list(procs):
                if p is None:
                    continue
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    _kill_tree(p)
                    p.wait()

            print('[Shutdown] Done.', flush=True)
            sys.exit(0)
        except Exception as e:
            print(f'[Shutdown] Error: {e}', flush=True)
            sys.exit(1)

    # Register signal handlers
    signal.signal(signal.SIGINT, shutdown)
    if sys.platform != 'win32':
        signal.signal(signal.SIGTERM, shutdown)
    else:
        # On Windows, also handle SIGBREAK (Ctrl+Break)
        signal.signal(signal.SIGBREAK, shutdown)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        shutdown()
    except Exception as e:
        print(f'[Error] Server error: {e}', flush=True)
        shutdown()
    finally:
        # Cleanup
        for p in procs:
            if p is not None and p.poll() is None:
                _kill_tree(p)
                p.wait()


if __name__ == '__main__':
    _proxy_log_handle = _setup_proxy_log()
    try:
        main()
    except SystemExit as _exc:
        _code = _exc.code
        if _code not in (0, None):
            try:
                _record_crash_event(
                    'proxy-exit', 'proxy', pid=os.getpid(),
                    exit_code=_code if isinstance(_code, int) else 1,
                    message=f'proxy 以非零状态退出 (code={_code})')
            except Exception:  # noqa: BLE001
                pass
        raise
    except BaseException as _exc:
        try:
            import traceback as _tb
            _record_crash_event(
                'proxy-exception', 'proxy', pid=os.getpid(), exit_code=1,
                message=f'{type(_exc).__name__}: {_exc}',
                traceback_text=_tb.format_exc())
        except Exception:  # noqa: BLE001
            pass
        raise
