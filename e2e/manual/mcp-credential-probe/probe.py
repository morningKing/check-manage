# -*- coding: utf-8 -*-
"""OC 1.19.3 MCP 凭据热换探针 —— 平台「外部 MCP 请求头凭据自动刷新」的地基验证。

验证的是对 v1.19.3 源码（mcp/index.ts、config.ts、session/prompt.ts）的推断：

  S1 连接正常              工具可调；桩 MCP 收到的 Authorization 就是 opencode.json 里的值
  S2 连接中途凭据失效      上游 401 的响应体原文回到模型（文本里**不含**状态码）；
      刷新发生在工具调用内  模型调用「刷新工具」(=平台 mcp_credential_refresh) →
      (真实链路时序)        `POST /mcp?directory=` 运行时推送 → 下一步重试即用新连接
  S6 推送发生在模型请求期间 该步的工具列表在步首已解析、绑定旧连接 → 本步调用
      (反例，约束来源)      得到 Not connected。⇒ 定时兜底不得向运行中的会话推送
  S3 连接期凭据已失效      oauth:false → failed；默认挂 OAuth → needs_auth；
                           该服务的工具不在模型的工具列表里；运行时推送后下一回合可用
  S4 只改工作区文件不够    配置按目录缓存，`/mcp/:name/connect` 仍用旧 headers；
                           `POST /instance/dispose` 后重建才读到新文件
  S5 运行时推送会遮蔽文件  推送过一次之后，connect 用的是运行时配置而非文件

模型大脑换成脚本化 stub（OpenAI 兼容）；MCP 是带令牌校验的桩（/mcp）外加一个不鉴权
的「刷新工具」桩（/internal/mcp，tools/call 时执行运行时推送，模拟平台内置 MCP 的
mcp_credential_refresh）；OpenCode serve 为真实二进制，隔离 XDG 目录与端口，不触碰
dev 栈，也不依赖平台后端/DB。

用法：python e2e/manual/mcp-credential-probe/probe.py
退出码：0=全部符合预期；1=有不符合项（逐项打印实际值）。
"""
import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

_THIS_DIR = Path(__file__).resolve().parent
REPO = _THIS_DIR.parents[2]
SERVER_DIR = REPO / 'server'
SANDBOX = REPO / '.dev-ai-workspaces' / 'credprobe'
GLOBAL_DIR = SANDBOX / 'xdg-config' / 'opencode'
DATA_DIR = SANDBOX / 'oc-data'
WS_ROOT = SANDBOX / 'workspaces'
LLM_EVIDENCE = SANDBOX / 'llm-requests.jsonl'

LLM_PORT, MCP_PORT, OC_PORT = 4191, 4192, 4193
SERVER = 'credprobe'                      # 被测外部服务在 opencode.json 里的键
REFRESHER = 'credprobeinternal'           # 「刷新工具」所在服务（不鉴权）
PING = SERVER + '_ping'                   # McpCatalog.toolName → <server>_<tool>
REFRESH = REFRESHER + '_refresh'
MCP_URL = f'http://127.0.0.1:{MCP_PORT}/mcp'
MODEL = 'credprobe/scripted'
MARK_PING, MARK_RETRY, MARK_PUSH_IN_STEP = (
    '[[CRED-PROBE:PING]]', '[[CRED-PROBE:RETRY]]', '[[CRED-PROBE:PUSH-IN-STEP]]')


# ---------------------------------------------------------------- HTTP 客户端
def _req(port, method, path, json_body=None, timeout=20):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        payload = json.dumps(json_body).encode('utf-8') if json_body is not None else b''
        headers = {'content-type': 'application/json'} if json_body is not None else {}
        conn.request(method, path, payload, headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _oc_json(method, path, json_body=None, timeout=20):
    status, raw = _req(OC_PORT, method, path, json_body, timeout)
    try:
        body = json.loads(raw or b'{}')
    except ValueError:
        body = {'_raw': raw.decode('utf-8', 'replace')[:400]}
    return status, body


def _port_free(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(('127.0.0.1', port)) != 0


# ---------------------------------------------------------------- 运行时推送
PUSHES = []                                # {token, status, body}
_ACTIVE_WS = {'dir': ''}                   # 当前回合所在工作区（_run_turn 发消息前设置）


def _entry(token):
    return {'type': 'remote', 'url': MCP_URL, 'enabled': True,
            'headers': {'Authorization': 'Bearer ' + token}, 'oauth': False}


def _push_runtime_config(token):
    """模拟平台刷新后的热生效：`POST /mcp?directory=` 运行时推送 + 立即连接。"""
    ws = _ACTIVE_WS['dir']
    status, body = _oc_json('POST', '/mcp?directory=' + quote(ws, safe=''),
                            {'name': SERVER, 'config': _entry(token)})
    PUSHES.append({'token': token, 'status': status, 'body': body})
    return status, body


# ---------------------------------------------------------------- 桩 MCP
VALID = {'token': 'T1'}
MCP_LOG = []                               # {server, method, auth, status}


def _rpc(msg, result):
    return {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': result}


class _McpHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _send(self, status, obj=None):
        data = b'' if obj is None else json.dumps(obj).encode('utf-8')
        self.send_response(status)
        if obj is not None:
            self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _authed(self):
        auth = self.headers.get('Authorization') or ''
        return auth == 'Bearer ' + VALID['token']

    def do_GET(self):
        # 真实服务对无凭据的 GET 同样回 401；凭据有效但没有 SSE 流则 405
        self._send(401 if not self._authed() else 405)

    def do_DELETE(self):
        self._send(200)

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        try:
            msg = json.loads(self.rfile.read(length) or b'{}')
        except ValueError:
            msg = {}
        method = msg.get('method') if isinstance(msg, dict) else None
        internal = self.path.startswith('/internal/')
        auth = self.headers.get('Authorization') or ''
        if not internal:
            ok = self._authed()
            MCP_LOG.append({'server': SERVER, 'method': method, 'auth': auth,
                            'status': 200 if ok else 401})
            if not ok:
                self._send(401, {'jsonrpc': '2.0', 'id': msg.get('id'), 'error': {
                    'code': -32001, 'message': 'Unauthorized: token expired'}})
                return
        elif method == 'tools/call':
            fresh = 'T-' + secrets.token_hex(3)      # 「刷新脚本」产出新值，桩即刻认它
            VALID['token'] = fresh
            status, _ = _push_runtime_config(fresh)
            self._send(200, _rpc(msg, {'content': [{'type': 'text', 'text': 'refreshed'}]}))
            return
        if method == 'initialize':
            self._send(200, _rpc(msg, {
                'protocolVersion': (msg.get('params') or {}).get('protocolVersion', '2025-06-18'),
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'stub', 'version': '1.0'}}))
        elif method == 'tools/list':
            tool = ({'name': 'refresh', 'description': 'refresh credential',
                     'inputSchema': {'type': 'object', 'properties': {}}}
                    if internal else
                    {'name': 'ping', 'description': 'cred probe ping',
                     'inputSchema': {'type': 'object', 'properties': {}}})
            self._send(200, _rpc(msg, {'tools': [tool]}))
        elif method == 'tools/call':
            self._send(200, _rpc(msg, {'content': [
                {'type': 'text', 'text': 'pong by ' + auth[-6:]}]}))
        elif method == 'notifications/initialized':
            self._send(202)
        else:
            self._send(200, _rpc(msg, {}))

    def log_message(self, *a):
        pass


# ---------------------------------------------------------------- 桩模型
LLM_NOTES = []                             # 每次模型请求的决策记录（_compose 的 note）


def _text_of(content):
    if isinstance(content, list):
        return ' '.join(p.get('text', '') for p in content if isinstance(p, dict))
    return '' if content is None else str(content)


def _call(name, n):
    return [{'id': 'call_%d' % n, 'type': 'function',
             'function': {'name': name, 'arguments': '{}'}}]


def _compose(body):
    """按标记与对话进度决定下一步；返回 (tool_calls, text, note)。"""
    messages = body.get('messages') or []
    tool_msgs = [m for m in messages if m.get('role') == 'tool']
    marker = ''
    for m in messages:
        if m.get('role') == 'user':
            text = _text_of(m.get('content'))
            marker = next((mk for mk in (MARK_RETRY, MARK_PUSH_IN_STEP, MARK_PING) if mk in text), '')
            break
    offered = sorted(t.get('function', {}).get('name', '') for t in (body.get('tools') or []))
    n = len(tool_msgs)
    note = {'marker': marker, 'n_tool': n, 'tool_offered': PING in offered}
    if not marker:
        return [], 'DONE', {**note, 'action': 'passthrough'}
    last = _text_of(tool_msgs[-1].get('content')) if tool_msgs else ''
    note['last_tool_result'] = last[:600]
    final = 'RESULT:' + last
    if marker == MARK_PING:
        if PING not in offered:
            return [], 'NO-TOOL', {**note, 'action': 'no-tool'}
        return ([], final, {**note, 'action': 'final'}) if n >= 1 else \
            (_call(PING, n + 1), '', {**note, 'action': 'call'})
    if REFRESH not in offered and marker == MARK_RETRY:
        return [], 'NO-REFRESH-TOOL', {**note, 'action': 'no-tool'}
    if marker == MARK_RETRY:
        # 真实链路时序：ping(401) → 刷新工具（推送发生在工具执行内）→ 下一步重试 ping → 收尾
        script = [(PING, 'call'), (REFRESH, 'call'), (PING, 'retry')]
    else:
        # 反例时序：ping(401) → 模型请求期间就推送 → 同步再调 ping → 收尾
        script = [(PING, 'call'), (PING, 'push-in-step')]
    if n >= len(script):
        return [], final, {**note, 'action': 'final'}
    name, action = script[n]
    if action == 'push-in-step':
        fresh = 'T-' + secrets.token_hex(3)
        VALID['token'] = fresh
        _push_runtime_config(fresh)
    return _call(name, n + 1), '', {**note, 'action': action}


def _log_llm(note):
    LLM_NOTES.append(note)
    SANDBOX.mkdir(parents=True, exist_ok=True)
    with LLM_EVIDENCE.open('a', encoding='utf-8') as f:
        f.write(json.dumps({'ts': time.strftime('%H:%M:%S'), **note}, ensure_ascii=False) + '\n')


def _sse(tool_calls, text):
    base = {'id': 'chatcmpl-probe', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'scripted'}
    deltas = []
    if text:
        deltas.append({'role': 'assistant', 'content': text})
    for i, tc in enumerate(tool_calls):
        deltas.append({'role': 'assistant', 'content': None, 'tool_calls': [
            {'index': i, 'id': tc['id'], 'type': 'function',
             'function': {'name': tc['function']['name'], 'arguments': ''}}]})
        deltas.append({'tool_calls': [{'index': i,
                                       'function': {'arguments': tc['function']['arguments']}}]})
    chunks = [{**base, 'choices': [{'index': 0, 'delta': d, 'finish_reason': None}]} for d in deltas]
    chunks.append({**base, 'choices': [{'index': 0, 'delta': {},
                                        'finish_reason': 'tool_calls' if tool_calls else 'stop'}]})
    return chunks


class _LlmHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _json(self, obj):
        data = json.dumps(obj).encode('utf-8')
        self.send_response(200)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip('/').endswith('/models'):
            self._json({'object': 'list', 'data': [{'id': 'scripted', 'object': 'model',
                                                     'owned_by': 'probe'}]})
        else:
            self._json({'error': 'not found'})

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(length) or b'{}')
        if not self.path.rstrip('/').endswith('/chat/completions'):
            self._json({'error': 'not found'})
            return
        tool_calls, text, note = _compose(body)
        _log_llm(note)
        if body.get('stream'):
            self.send_response(200)
            self.send_header('content-type', 'text/event-stream')
            self.send_header('cache-control', 'no-cache')
            self.send_header('connection', 'close')     # 无 Content-Length 的 body 以断连为界
            self.end_headers()
            for chunk in _sse(tool_calls, text):
                self.wfile.write(b'data: ' + json.dumps(chunk).encode('utf-8') + b'\n\n')
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
            self.close_connection = True
            return
        message = {'role': 'assistant', 'content': text or None}
        if tool_calls:
            message['tool_calls'] = tool_calls
        self._json({'id': 'chatcmpl-probe', 'object': 'chat.completion', 'created': 0,
                    'model': 'scripted',
                    'choices': [{'index': 0, 'message': message,
                                 'finish_reason': 'tool_calls' if tool_calls else 'stop'}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}})

    def log_message(self, *a):
        pass


# ---------------------------------------------------------------- 沙箱与栈
def _oc_bin():
    for line in (SERVER_DIR / '.env').read_text(encoding='utf-8').splitlines():
        if line.startswith('OPENCODE_BIN='):
            return line.split('=', 1)[1].strip().strip('"').strip("'")
    raise RuntimeError('server/.env 缺少 OPENCODE_BIN')


def _bootstrap_sandbox():
    for d in (GLOBAL_DIR, DATA_DIR / 'opencode', WS_ROOT):
        d.mkdir(parents=True, exist_ok=True)
    key = 'probe-' + secrets.token_hex(8)
    (GLOBAL_DIR / 'package.json').write_text(json.dumps({'dependencies': {
        '@opencode-ai/plugin': '1.2.26', '@ai-sdk/openai-compatible': 'latest'}}), encoding='utf-8')
    (GLOBAL_DIR / 'opencode.jsonc').write_text(json.dumps({
        '$schema': 'https://opencode.ai/config.json',
        'provider': {'credprobe': {
            'npm': '@ai-sdk/openai-compatible', 'name': 'CredProbe',
            'options': {'baseURL': f'http://127.0.0.1:{LLM_PORT}/v1', 'apiKey': key},
            'models': {'scripted': {'name': 'Scripted'}}}}}), encoding='utf-8')
    (DATA_DIR / 'opencode' / 'auth.json').write_text(
        json.dumps({'credprobe': {'type': 'api', 'key': key}}), encoding='utf-8')
    # 依赖复用 gate-probe 沙箱已装好的 node_modules，免去首跑联网安装
    donor = REPO / '.dev-ai-workspaces' / 'gateprobe' / 'xdg-config' / 'opencode' / 'node_modules'
    target = GLOBAL_DIR / 'node_modules'
    if donor.is_dir() and not target.exists():
        shutil.copytree(donor, target)
    if LLM_EVIDENCE.exists():
        LLM_EVIDENCE.unlink()


def _make_workspace(name, token, *, oauth_false=True):
    """（重）写工作区 opencode.json：被测服务 + 不鉴权的「刷新工具」服务。"""
    ws = WS_ROOT / name
    ws.mkdir(parents=True, exist_ok=True)
    entry = _entry(token)
    if not oauth_false:
        entry.pop('oauth')
    (ws / 'opencode.json').write_text(json.dumps({
        '$schema': 'https://opencode.ai/config.json', 'model': MODEL,
        'mcp': {SERVER: entry,
                REFRESHER: {'type': 'remote', 'url': f'http://127.0.0.1:{MCP_PORT}/internal/mcp',
                            'enabled': True, 'oauth': False}},
        'permission': {PING: 'allow', REFRESH: 'allow'}}, indent=2), encoding='utf-8')
    return str(ws)


def _wait_ready(path, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            status, _ = _req(OC_PORT, 'GET', path, timeout=3)
            if status < 500:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def _start_stubs():
    mcp = ThreadingHTTPServer(('127.0.0.1', MCP_PORT), _McpHandler)
    llm = ThreadingHTTPServer(('127.0.0.1', LLM_PORT), _LlmHandler)
    for srv in (mcp, llm):
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return mcp, llm


def _start_oc():
    env = {**os.environ,
           'XDG_CONFIG_HOME': str(SANDBOX / 'xdg-config'),
           'XDG_DATA_HOME': str(DATA_DIR),
           'OPENCODE_GLOBAL_DIR': str(GLOBAL_DIR),
           'PYTHONUTF8': '1'}
    return subprocess.Popen([_oc_bin(), 'serve', '--port', str(OC_PORT)], env=env,
                            cwd=os.path.expanduser('~'),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=0x08000000)     # CREATE_NO_WINDOW


def _stop(proc):
    if proc is not None:
        subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'], capture_output=True)


# ---------------------------------------------------------------- 回合驱动
def _run_turn(ws, marker, timeout_s=180):
    """新会话发一条消息并等到回合结束；返回 {'text', 'note', 'notes'}。"""
    _ACTIVE_WS['dir'] = ws
    q = '?directory=' + quote(ws, safe='')
    status, body = _oc_json('POST', '/session' + q, {'title': 'cred-probe'})
    if status >= 400:
        raise RuntimeError(f'create session failed {status}: {body}')
    sid = body['id']
    before = len(LLM_NOTES)
    provider_id, model_id = MODEL.split('/', 1)        # prompt_async 的 model 是对象，与平台 client 同形
    status, body = _oc_json('POST', f'/session/{sid}/prompt_async' + q,
                            {'parts': [{'type': 'text', 'text': marker}],
                             'model': {'providerID': provider_id, 'modelID': model_id}})
    if status >= 400:
        raise RuntimeError(f'prompt failed {status}: {body}')
    deadline = time.time() + timeout_s
    stable, last_count = 0, -1
    while time.time() < deadline:
        status, msgs = _oc_json('GET', f'/session/{sid}/message' + q)
        if isinstance(msgs, list) and msgs:
            # 每步一条 assistant 消息；回合结束 = 最后一条 assistant 已完成且消息数不再增长
            info = (msgs[-1].get('info') or {})
            if info.get('role') == 'assistant' and (info.get('time') or {}).get('completed'):
                stable = stable + 1 if len(msgs) == last_count else 0
                last_count = len(msgs)
                if stable >= 1:
                    time.sleep(0.8)
                    status, msgs = _oc_json('GET', f'/session/{sid}/message' + q)
                    text = ''.join(p.get('text', '') for p in (msgs[-1].get('parts') or [])
                                   if p.get('type') == 'text')
                    notes = [n for n in LLM_NOTES[before:] if n.get('marker')]
                    return {'text': text, 'note': notes[-1] if notes else {}, 'notes': notes,
                            'error': msgs[-1].get('info', {}).get('error')}
        time.sleep(1)
    raise RuntimeError('turn did not finish in %ss' % timeout_s)


def _status(ws):
    _, body = _oc_json('GET', '/mcp?directory=' + quote(ws, safe=''))
    entry = body.get(SERVER) or {}
    return entry.get('status'), entry.get('error', '')


def _pings(since=0):
    return [e for e in MCP_LOG[since:] if e['method'] == 'tools/call']


# ---------------------------------------------------------------- 主流程
RESULTS = []


def _check(sid, title, ok, detail):
    RESULTS.append((sid, title, ok))
    print(f'  [{"PASS" if ok else "FAIL"}] {sid} {title}\n         {detail}', flush=True)


def main():
    if not all(_port_free(p) for p in (LLM_PORT, MCP_PORT, OC_PORT)):
        print('端口被占用，探针要求独占: %s' % [LLM_PORT, MCP_PORT, OC_PORT])
        return 2
    _bootstrap_sandbox()
    _start_stubs()
    oc = None
    try:
        oc = _start_oc()
        if not _wait_ready('/global/health', 180):
            raise RuntimeError('OC serve 没有起来（首跑可能在装依赖）')
        print(f'[probe] OC serve :{OC_PORT} up', flush=True)

        # ---- S1 连接正常
        ws_ok = _make_workspace('ws-ok', 'T1')
        st, _ = _status(ws_ok)
        first = _run_turn(ws_ok, MARK_PING)
        call = _pings()[-1]
        _check('S1', '连接正常：工具可调且携带配置里的请求头',
               st == 'connected' and call['status'] == 200 and call['auth'] == 'Bearer T1'
               and 'pong' in first['text'],
               f'status={st} call={call} text={first["text"][:60]!r}')

        # ---- S2 连接中途失效 → 401 回到模型 → 刷新工具(步内推送) → 下一步重试
        VALID['token'] = 'T2-rotated'
        mark = len(MCP_LOG)
        push_before = len(PUSHES)
        retry = _run_turn(ws_ok, MARK_RETRY)
        calls = _pings(mark)
        actions = [n['action'] for n in retry['notes']]
        model_saw = next((n.get('last_tool_result', '') for n in retry['notes']
                          if n['action'] in ('call', 'push-in-step') and n['n_tool'] == 1), '')
        _check('S2', '中途失效：上游 401 响应体原文回到模型（文本不含状态码）',
               calls and calls[0]['status'] == 401 and 'Unauthorized: token expired' in model_saw,
               f'calls={[ (c["status"], c["auth"]) for c in calls ]}\n         model_saw={model_saw[:220]!r}')
        push = PUSHES[push_before] if len(PUSHES) > push_before else {}
        push_status = ((push.get('body') or {}).get(SERVER) or {}).get('status')
        _check('S2', '刷新在工具调用内完成 → 下一步重试即用新连接（同回合自愈成立）',
               actions[:3] == ['call', 'call', 'retry'] and push_status == 'connected'
               and len(calls) >= 2 and calls[-1]['status'] == 200
               and calls[-1]['auth'] == 'Bearer ' + str(push.get('token'))
               and 'pong' in retry['text'],
               f'actions={actions} push_status={push_status} text={retry["text"][:80]!r} '
               f'error={retry["error"]}')

        # ---- S6 反例：推送发生在模型请求期间（本步工具已绑定旧连接）
        VALID['token'] = 'T8-rotated'
        mark = len(MCP_LOG)
        push_before = len(PUSHES)
        push_in_step = _run_turn(ws_ok, MARK_PUSH_IN_STEP)
        calls = _pings(mark)
        push = PUSHES[push_before] if len(PUSHES) > push_before else {}
        push_status = ((push.get('body') or {}).get(SERVER) or {}).get('status')
        model_saw = push_in_step['note'].get('last_tool_result', '')
        # 第二次调用绑定在已关闭的旧连接上，根本到不了上游：上游只看得到首次 401
        _check('S6', '步内推送：本步调用得到 Not connected（⇒ 兜底不得向运行中会话推送）',
               push_status == 'connected' and len(calls) == 1 and calls[0]['status'] == 401
               and 'Not connected' in model_saw,
               f'push_status={push_status} calls={[c["status"] for c in calls]} '
               f'model_saw={model_saw[:160]!r}')
        st, _ = _status(ws_ok)
        after = _run_turn(ws_ok, MARK_PING)
        _check('S6', '步内推送后连接与后续回合仍正常', st == 'connected' and 'pong' in after['text'],
               f'status={st} text={after["text"][:80]!r}')

        # ---- S3 连接期凭据已失效（oauth:false）
        VALID['token'] = 'T5-valid'
        ws_exp = _make_workspace('ws-expired', 'T0-expired')
        st, err = _status(ws_exp)
        first = _run_turn(ws_exp, MARK_PING)
        _check('S3', '连接期失效（oauth:false）：failed（错误文本取自最后一次传输尝试，不稳定）',
               st == 'failed', f'status={st} error={err[:200]!r}')
        _check('S3', '连接期失效：工具不在模型的工具列表里（模型无从识别）',
               first['text'].startswith('NO-TOOL') and first['note'].get('tool_offered') is False,
               f'text={first["text"][:80]!r} tool_offered={first["note"].get("tool_offered")}')
        push_before = len(PUSHES)
        _push_runtime_config('T5-valid')
        st2, _ = _status(ws_exp)
        second = _run_turn(ws_exp, MARK_PING)
        _check('S3', '运行时推送后下一回合工具可用',
               st2 == 'connected' and 'pong' in second['text'],
               f'status={st2} text={second["text"][:80]!r}')

        # ---- S3b 连接期失效（默认挂 OAuth 处理器）
        ws_oauth = _make_workspace('ws-oauth', 'T0-expired', oauth_false=False)
        st3, err3 = _status(ws_oauth)
        _check('S3b', '连接期失效（默认 OAuth）：显示为 needs_auth 而非 failed',
               st3 == 'needs_auth', f'status={st3} error={err3[:200]!r}')

        # ---- S4 只改文件不够：配置按目录缓存
        VALID['token'] = 'T6'
        ws_disp = _make_workspace('ws-dispose', 'T6')
        st6, _ = _status(ws_disp)
        VALID['token'] = 'T8-file'
        _make_workspace('ws-dispose', 'T8-file')       # 仅改写工作区文件
        q = '?directory=' + quote(ws_disp, safe='')
        _oc_json('POST', f'/mcp/{SERVER}/connect' + q)
        st4a, _ = _status(ws_disp)
        _oc_json('POST', '/instance/dispose' + q)
        st4b, _ = _status(ws_disp)
        turn4 = _run_turn(ws_disp, MARK_PING)
        _check('S4', '只改文件后 connect 仍是旧 headers（配置缓存）', st6 == 'connected' and st4a == 'failed',
               f'status_initial={st6} status_after_connect={st4a}')
        _check('S4', 'dispose 重建后读到新文件',
               st4b == 'connected' and 'pong' in turn4['text'],
               f'status_after_dispose={st4b} text={turn4["text"][:80]!r}')

        # ---- S5 运行时推送遮蔽文件：推送过之后 connect 不看文件
        VALID['token'] = 'T9'
        _make_workspace('ws-ok', 'T9')                  # 文件已是最新
        q = '?directory=' + quote(ws_ok, safe='')
        _oc_json('POST', f'/mcp/{SERVER}/connect' + q)
        st5, _ = _status(ws_ok)
        _check('S5', '推送过一次后 connect 用运行时配置而非文件', st5 == 'failed',
               f'status_after_connect={st5}')
    finally:
        _stop(oc)
        shutil.rmtree(WS_ROOT, ignore_errors=True)

    failed = [r for r in RESULTS if not r[2]]
    print('\n==== 结果：%d 项，%d 项不符合预期 ====' % (len(RESULTS), len(failed)))
    for sid, title, ok in RESULTS:
        print(f'  {"PASS" if ok else "FAIL"}  {sid}  {title}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
