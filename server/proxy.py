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
from common.upload_limits import body_limit_for_path
from ai.opencode import opencode_launch as opencode_launch
from ai.opencode.opencode_global import serve_listener_pids, serve_stdio_file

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
OPENCODE_BASE_URL = os.environ.get('OPENCODE_BASE_URL', 'http://127.0.0.1:4096')

# Managed subprocesses log here (NOT /dev/null) so a failed start leaves a
# diagnosable trace. .gitignore already excludes *.log.
BACKEND_LOG = os.path.join(os.path.dirname(__file__), 'proxy-backend.log')
MCP_LOG = os.path.join(os.path.dirname(__file__), 'proxy-mcp.log')
# serve 输出与平台重启端点/watchdog 统一落 server/oc-serve.log（append +
# 轮转，见 ai.opencode.opencode_global.serve_stdio_file）——插件 console 输出只有
# 这一个落点，/admin/logs 日志查看器也读它。旧的 proxy-opencode.log 停用
# （'w' 截断模式，且与重启端点分叉，生产查日志要看两个文件）。
OPENCODE_LOG = os.path.join(os.path.dirname(__file__), 'oc-serve.log')

# 智能写作（suggest-editor）Node 服务：Yjs 协作编辑的 WebSocket（/suggest-ws 隧道
# 的目标）。见 suggest-editor-server/（受管子进程，与 backend/mcp 同一生命周期）。
SE_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'suggest-editor-server'))
SE_WS_PORT = int(os.environ.get('SE_WS_PORT', '1234'))
SE_LOG = os.path.join(os.path.dirname(__file__), 'proxy-se.log')
# se 进程 reconcile 轮询间隔（开关经 plugin_registry 的 3s TTL 缓存，最坏
# ~13s 生效——管理员关插件不需要亚秒级，别把 DB 查询频率打太高）。
SE_RECONCILE_INTERVAL_S = 10.0

# SE 端口被无法清掉的进程占据时的降级开关（2026-11 生产卡启动修复）：置位后
# 本轮不再拉起 SE（省一次注定 EADDRINUSE 的 spawn）、WS 隧道拒连（不把流量
# 交给 1234 上的陌生进程），reconcile 每轮探测端口、释放即自动解除并恢复
# 拉起——平台其余功能照常，只牺牲智能写作（该角色既定的降级语义）。
_SE_BLOCK = {'blocked': False, 'reason': ''}
# 快死退避：拉起后这么短时间就退出（典型 EADDRINUSE 崩溃）→ 退避一段时间再
# 试，防 reconcile 每 10s 一次 spawn-crash 刷屏。
SE_QUICK_DEATH_S = 10.0
SE_CRASH_BACKOFF_S = 60.0


def se_plugin_enabled() -> bool:
    """智能写作插件开关（隧道门与进程停启共用）。直查库（经 plugin_registry
    TTL 缓存）。库不可达 fail-open：开关面故障不应立刻掐断在线协作，
    进程轮询下一轮自愈。"""
    try:
        from ai.opencode.plugin_registry import plugin_enabled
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

        body = self.rfile.read(content_length) if content_length > 0 else None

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
                               'x-total-count', 'cache-control'):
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
        if _SE_BLOCK['blocked']:
            # 启动时 SE 端口上有清不掉的进程（prestart_cleanup 置位）：拒连，
            # 不把隧道交给 1234 上那个陌生进程。reconcile 线程探测到端口释放
            # 会解除降级并拉起 SE，届时隧道自然恢复，无需重启 proxy。
            msg = b'{"error":{"code":"SE_UNAVAILABLE","note":"ws port blocked; smart-writing degraded"}}'
            print(f'  [WS] 隧道拒连 {self.path.split("?", 1)[0]}'
                  f'（SE 端口被占，智能写作降级中）', flush=True)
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
        elif self.path.startswith('/api/') or self.path == '/api':
            self._proxy_to_backend(stream=self._is_sse())
        else:
            self._serve_static_or_fallback()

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


def start_backend():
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
    threads = max(1, int(os.environ.get(
        'BACKEND_THREADS', str(BACKEND_THREADS_DEFAULT))))
    # Send stdout+stderr to a log file, NOT DEVNULL: a failed start (missing
    # 'waitress', DB down, port in use, import error) must be diagnosable rather
    # than vanishing silently. _report_dead_subprocess() surfaces this on failure.
    log = open(BACKEND_LOG, 'w', encoding='utf-8', errors='replace')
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
    return proc


def _read_tail(path, n=40):
    """Return the last `n` lines of a text file (empty string if unreadable)."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return ''.join(f.readlines()[-n:])
    except OSError:
        return ''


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
    if tail.strip():
        print(f'       ----- {os.path.basename(log_path)} (last lines) -----', flush=True)
        for line in tail.rstrip().splitlines():
            print(f'       | {line}', flush=True)
    print('       Likely cause: backend dependencies are not installed in this '
          "Python. Run:  pip install -r requirements.txt", flush=True)
    print(f'       Full log: {log_path}', flush=True)
    return True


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


def start_mcp():
    """Start the standalone MCP server. Returns the process, or None if it can't
    be located (the rest of the app still serves; only AI chat is degraded)."""
    mcp_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'mcp-server'))
    if not os.path.isfile(os.path.join(mcp_dir, 'main.py')):
        print(f'       [WARN] mcp-server not found at {mcp_dir}; AI chat disabled', flush=True)
        return None
    log = open(MCP_LOG, 'w', encoding='utf-8', errors='replace')
    # 子进程端口必须跟随 MCP_HEALTH_URL（prestart 探针/指纹都认它），否则
    # MCP_HEALTH_URL 指了非默认端口时 spawn 落在 .env 默认 3003、proxy 却
    # 探测另一头——冒烟实锤的 spawn/探测漂移（2026-11-27）。
    env = opencode_launch.child_env()
    env['MCP_PORT'] = str(urlparse(MCP_HEALTH_URL).port or 3003)
    proc = subprocess.Popen(
        [_mcp_python(), 'main.py'],
        cwd=mcp_dir,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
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


def _se_reconcile_once(se_state, procs, now=None):
    """suggest-editor reconcile 单轮决策（从 _se_reconcile_loop 抽出，可单测）：
    降级探测/解除 → 按插件开关与进程存活拉起/停止。

    se_state 是主循环与本线程共享的可变容器：'proc'（Popen | None）外新增
    'last_start'（本轮成功拉起时刻）与 'retry_after'（退避到期时刻），替代
    旧版闭包局部变量。procs 只追加不摘除（见 loop docstring）。

    降级中（_SE_BLOCK，prestart_cleanup 置位）：每轮探测 SE 端口，仍被占就
    本轮不动；释放即解除降级并当轮照常决策——清不掉的进程消失后智能写作
    自动恢复，无需重启 proxy。"""
    if now is None:
        now = time.time()
    if _SE_BLOCK['blocked']:
        if serve_listener_pids(SE_WS_PORT):
            return   # 还占着，下轮再看
        _SE_BLOCK['blocked'] = False
        print(f'[SE] 端口 {SE_WS_PORT} 已释放 → 解除智能写作降级', flush=True)
    proc = se_state.get('proc')
    running = proc is not None and proc.poll() is None
    action = _se_process_action(se_plugin_enabled(), running)
    if action == 'start':
        if now < se_state.get('retry_after', 0.0):
            return
        # 上一次拉起后很快退出（端口被占的 EADDRINUSE 是典型）→ 退避一轮，
        # 防 spawn-crash 每 10s 一次无限刷屏。退避到期后照常重试。
        if (proc is not None and se_state.get('last_start')
                and now - se_state['last_start'] < SE_QUICK_DEATH_S):
            se_state['retry_after'] = now + SE_CRASH_BACKOFF_S
            print(f'[SE] suggest-editor 启动后 {SE_QUICK_DEATH_S:.0f}s 内退出'
                  f' → 退避 {SE_CRASH_BACKOFF_S:.0f}s 再重试', flush=True)
            return
        new_proc = start_se()   # 依赖缺失时它自己会打 WARN
        if new_proc is not None:
            se_state['proc'] = new_proc
            se_state['last_start'] = now
            se_state.pop('retry_after', None)
            procs.append(new_proc)
            print(f'[SE] 插件已启用 → 拉起 suggest-editor '
                  f'(pid {new_proc.pid})', flush=True)
        else:
            se_state['retry_after'] = now + SE_CRASH_BACKOFF_S
    elif action == 'stop':
        try:
            _kill_tree(proc)   # terminate 的树杀形态（POSIX 即 terminate）
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 —— 已死/杀失败都不阻塞置 None
            pass
        se_state['proc'] = None
        print('[SE] 插件已禁用 → 停止 suggest-editor', flush=True)


def _se_reconcile_loop(se_state, procs, interval=SE_RECONCILE_INTERVAL_S):
    """suggest-editor 进程 reconcile 守护线程（daemon）：每 interval 秒按
    插件开关与进程存活状态拉起/停止 se——决策在 _se_reconcile_once（可单测），
    开关变更因此**无需重启 proxy**。

    procs 只追加不摘除：shutdown 路径按 poll() 跳过已退出的进程，死进程
    留在表里无害，也免去跨线程的列表摘除。

    fail-open：循环里任何异常只记日志、绝不退出——这个线程一死，开关变更
    就再也无人执行。拉起失败（依赖缺失）或快死（见 SE_QUICK_DEATH_S）均设
    60s 退避，防 10s 一条刷屏。
    """
    while True:
        try:
            _se_reconcile_once(se_state, procs)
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
        # 管理界面操作的同一全局目录）——见 ai/opencode/opencode_launch.serve_env。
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
    永远不会被按端口误杀，见 ai/opencode/opencode_ownership）。best-effort：发现
    失败只影响下次重启的 ownership 判定（走 unknown 拒杀的安全侧路径），
    不阻断启动流程。"""
    try:
        from urllib.parse import urlparse
        from ai.opencode.opencode_global import serve_listener_pids
        from ai.opencode import opencode_ownership as opencode_ownership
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
      ② BACKEND_URL / MCP / SE 端口上**父进程已死**的监听者 → 树杀（孤儿
         形态，命令行认不出也杀——这些端口本来就是本进程要占的）；taskkill
         失败可见并重试一次，仍失败按角色分流（见下）。**父还活着**的判定
         走 _stale_check.parent_alive（感知 Windows PID 复用——真父退出后
         pid 被无关进程顶了名不算父存活，2026-11 生产实锤这种误判把残留 SE
         拦成「身份不明进程」、启动被拒每次卡同一处）。判定父存活时：
         先过④的行为指纹自动释放（本项目服务→链杀重建）；指纹不匹配时按
         角色分流——BACKEND_URL / MCP（关键端口，bind 失败=流量被接走）→
         报错退出；智能写作(SE) 是可降级角色 → 置 _SE_BLOCK 降级放行，端口
         释放后 reconcile 自动恢复。孤儿树杀仍失败的关键端口同样报错退出
         ——静默放行等于把「启动成功实为旧代码」再演一遍。
         FLASK_PORT（dev 后端，与 BACKEND_URL 不同端口时）不碰——那是另一条
         开发栈的端口；OC serve 永不碰（可达即复用是既有契约，别人的不归
         本进程管）。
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

    清理模块缺失（部署包不含 scripts/）→ 打 WARN 跳过，绝不阻断启动。

    返回 {'se_block_reason': str | None}——SE 端口被占降级的原因（同时已
    置 _SE_BLOCK）；其余路径不影响返回值。
    """
    if os.environ.get('PROXY_AUTOCLEAN', '1').strip() == '0':
        print('[0/5] 残留清理已关闭（PROXY_AUTOCLEAN=0），跳过', flush=True)
        return {'se_block_reason': None}
    if _stale_check is None or _stack_stop is None:
        print('[0/5] 残留清理：scripts/ 快照模块不可用，跳过（不阻断启动）',
              flush=True)
        return {'se_block_reason': None}
    print('[0/5] 清理上一轮残留进程…', flush=True)
    backend_port = _backend_port()
    mcp_port = urlparse(MCP_HEALTH_URL).port or 3003
    oc_port = urlparse(OPENCODE_BASE_URL).port or 4096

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

    # ② 所需端口：父已死 → 杀孤儿（失败重试一次，仍失败按角色分流）；
    # 父存活且身份不明 → 关键端口先过行为指纹自动释放，不匹配才拦；SE
    # 降级放行。父存活判定走 parent_alive（PID 复用感知）：真父退出后 pid
    # 被无关进程复用时不再误判成「陌生进程」——2026-11 生产实锤，残留 SE
    # 因此被 sys.exit 拦得每次重启都卡在同一处。
    procs = _stale_check.snapshot_processes()
    foreign = []          # 父存活的陌生占用 / 杀不掉的孤儿 → 按角色分流
    se_block = None       # SE 端口同类占用 → 降级放行（智能写作不可用）
    auto_verify = os.environ.get('PROXY_AUTOCLEAN_VERIFY', '1').strip() != '0'
    for name, port in (('BACKEND_URL', backend_port), ('MCP', mcp_port),
                       ('智能写作(SE)', SE_WS_PORT)):
        if port in (PROXY_PORT, oc_port):   # 端口配置串角色也绝不越界杀 proxy/OC
            continue
        for pid in serve_listener_pids(port):
            if pid == os.getpid():
                continue
            cmd = (procs.get(pid) or {}).get('cmd') \
                or _stale_check._cmdline_one(pid)
            if _stale_check.parent_alive(pid, procs):
                # 宁少勿误杀：父真活着的不直接杀——统一先进 foreign，由指纹
                # 自动释放兜底（本项目服务→链杀重建），不匹配再按角色分流
                # （关键端口拒启 / SE 降级放行）。
                foreign.append((name, port, pid, (cmd or '?')[:120], 'stranger'))
                continue
            print(f'       清理孤儿残留 pid={pid} :{port}'
                  f'（{name}，父进程已退出）', flush=True)
            ok, err = _stack_stop._kill_tree(pid, procs)
            if not ok:
                # 杀失败不再静默（旧实现忽略返回值——taskkill 拒绝访问时端口
                # 继续被占：SE 场景智能写作悄悄坏掉，backend 场景演变成
                # 「启动成功实为旧代码」的 405 事故）。
                print(f'       [WARN] taskkill pid={pid} 失败：{err or "未知原因"}'
                      f'；2s 后重试一次', flush=True)
                time.sleep(2.0)
                ok, err = _stack_stop._kill_tree(pid, procs)
            if not ok and serve_listener_pids(port):
                if port == SE_WS_PORT:
                    se_block = (f':{port} 残留 pid={pid} 清理失败'
                                f'（taskkill：{err or "未知原因"}）且端口仍被占')
                else:
                    foreign.append((name, port, pid,
                                    err or '未知原因', 'unkillable'))
    if foreign:
        blocked = []
        for name, port, pid, desc, kind in foreign:
            if kind == 'stranger':
                # 行为指纹自动释放（main 05f3e359）：父存活的占用者从进程
                # 系谱认不出归属时，探针响应命中本项目服务特征即确认归属
                # → 链杀其启动包装链（防 watcher 抢回端口）后由本进程重建。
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
                    _ok, err = _kill_listener_chain(pid, procs)
                    if serve_listener_pids(port):
                        print(f'       [WARN] pid={pid} 释放未确认'
                              f'（{err or "端口仍占"}），2s 后重试', flush=True)
                        time.sleep(2.0)
                        _ok, err = _kill_listener_chain(pid, procs)
                    if not serve_listener_pids(port):
                        continue    # 端口已腾出，本进程随后正常重建该角色
                    if port == SE_WS_PORT:
                        # SE 可降级：释放失败不拒启，降级放行（reconcile 恢复）
                        se_block = (f':{port} 指纹吻合但释放失败 pid={pid}：'
                                    f'{err or "端口仍占"}')
                        continue
                    print(f'[ERROR] :{port}（{name}）指纹吻合但释放失败 pid={pid}：'
                          f'{err or "端口仍占"}', flush=True)
                    print('        请用管理员 shell 手动 taskkill /F /T /PID '
                          f'{pid} 后重启。', flush=True)
                else:
                    reason = verified[1] if verified is not None else '指纹校验已关闭'
                    if port == SE_WS_PORT:
                        # SE 可降级（24282f5b 合并语义）：指纹不匹配也不拒启
                        se_block = (f':{port} 被父进程存活的进程占用 pid={pid}：'
                                    f'{(desc or "?")[:120]}（指纹不匹配：{reason}）')
                        continue
                    print(f'[ERROR] :{port}（{name}）被父进程存活的身份不明进程占用 '
                          f'pid={pid}：{(desc or "?")[:120]}', flush=True)
                    print(f'        指纹不匹配（{reason}）。新拉起的子进程会 bind 失败、'
                          '流量可能被它接走（405 事故形态）。请确认后手动释放'
                          f'（taskkill /F /PID {pid}；拒绝访问时用管理员 shell）'
                          '再重启。', flush=True)
            else:
                # unkillable：孤儿树杀两连败，指纹救不了（taskkill 已拒绝访问）
                print(f'[ERROR] :{port}（{name}）残留 pid={pid} 清理失败且端口'
                      f'仍被占：{desc}', flush=True)
                print('        新拉起的子进程会 bind 失败、探测会命中旧进程'
                      '（「启动成功实为旧代码」的 405 事故形态）。请用管理员 '
                      f'shell 手动 taskkill /F /T /PID {pid} 后重启。', flush=True)
            blocked.append((name, port, pid, desc))
        if blocked:
            sys.exit(1)
    if se_block:
        _SE_BLOCK['blocked'] = True
        _SE_BLOCK['reason'] = se_block
        print(f'[WARN] 智能写作降级：{se_block}', flush=True)
        print('        平台照常启动，仅智能写作暂不可用。人工清理（管理员 '
              'shell）：taskkill /F /T /PID <占用pid>；端口释放后 reconcile '
              '线程自动恢复拉起，无需重启。', flush=True)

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
    print('       残留清理完成', flush=True)
    return {'se_block_reason': se_block}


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
                  '(run: opencode serve)', flush=True)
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
    # 插件禁用时启动即不拉起（reconcile 线程待开关打开后自动补启）；SE 端口
    # 被清不掉的进程占据时同样不拉起（prestart_cleanup 已置 _SE_BLOCK 并打
    # 印原因——硬 spawn 只会 EADDRINUSE 崩溃；端口释放后 reconcile 自动补启）。
    print('[4/5] Starting suggest-editor (Yjs collaboration) ...', flush=True)
    se_state = {'proc': None}   # 主循环与 reconcile 线程共享的 se 进程容器
    if _SE_BLOCK['blocked']:
        se_proc = None
        print('       智能写作降级中（SE 端口被占）：suggest-editor 本轮不启动，'
              '端口释放后自动恢复', flush=True)
    elif se_plugin_enabled():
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
    print(f'       WS tunnel:    /suggest-ws -> ws://127.0.0.1:{SE_WS_PORT}', flush=True)
    print(flush=True)

    def shutdown(sig=None, frame=None):
        print('\n[Shutdown] Stopping services...', flush=True)
        try:
            for p in procs:
                if p is None or p.poll() is not None:
                    continue
                _kill_tree(p)   # 杀整棵树：孙子进程（multiprocessing）不留孤儿

            # Shutdown HTTP server in a thread to avoid blocking
            import threading
            shutdown_thread = threading.Thread(target=server.shutdown)
            shutdown_thread.daemon = True
            shutdown_thread.start()

            # Wait for each managed process to terminate (with timeout)
            for p in procs:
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
    main()
