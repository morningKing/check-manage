# -*- coding: utf-8 -*-
"""外部 MCP 请求头凭据托管：配置校验 / 刷新脚本 / 热生效。

场景：管理员登记的个人 MCP 用请求头携带会过期的凭据（如 Authorization）。
凭据失效有两种形态，平台的应对不同——

* **连接中途失效**：上游对 tools/call 回 401，错误原文会作为工具错误回到模型。
  模型调用内置工具 mcp_credential_refresh → 这里跑脚本取新值 → 写回 headers →
  运行时推送给 OpenCode → 模型下一步重试即用新连接。
* **连接期已失效**：该服务的工具根本不在模型的工具列表里，模型无从识别。
  只能由平台兜底：回合开始前把工作区配置与库里的当前值对齐，并按间隔定时刷新。

OpenCode 1.19.3 的行为边界由 e2e/manual/mcp-credential-probe/probe.py 实测确立，
下面三条直接约束实现（详见该目录 README）：

1. 配置按工作区目录缓存：只改 opencode.json 不会生效，必须 `POST /mcp`
   （add）运行时推送；改文件是为了 dispose/重启后的持久性，两步成对做。
2. 推送会关闭旧连接。某一步的工具在步首已绑定旧连接，推送若落在该步的模型
   请求期间，本步调用会得到 Not connected。⇒ 推送只发生在**回合边界**（回合前
   对齐）或**刷新工具调用内**；定时兜底只更新库，绝不向运行中的会话推送。
3. 远程服务默认会挂 OAuth 处理器，连接期失效显示成 needs_auth。托管凭据的服务
   写入 `oauth: false`，让失效如实显示为 failed。

脚本的 stdout 就是密钥：任何日志、接口返回、操作日志都只出现脱敏值。
"""
import re

RUNTIME_KEYS = ('expiresAt', 'version', 'lastRefreshAt', 'lastRefreshBy',
                'lastStatus', 'lastError', 'lastCheckAt')
_HEADER_RE = re.compile(r'^[A-Za-z0-9-]{1,100}$')
TRIGGERS = ('probe', 'expire', 'always')


class McpCredentialError(ValueError):
    """凭据配置非法或刷新失败。message 面向管理员/模型，不含密钥。"""


def fresh_runtime() -> dict:
    """运行态初始值（随配置一起入库，由平台维护，接口入参不可改写）。"""
    return {'expiresAt': None, 'version': 0, 'lastRefreshAt': None, 'lastRefreshBy': None,
            'lastStatus': None, 'lastError': None, 'lastCheckAt': None}


def _int(spec: dict, key: str, default, lo: int, hi: int) -> int:
    if spec.get(key) is None:
        return default
    value = spec[key]
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise McpCredentialError(f'{key} 必须是 {lo}–{hi} 的整数')
    return value


def _reject_unknown(spec: dict, allowed, where: str) -> None:
    unknown = sorted(set(spec) - set(allowed))
    if unknown:
        raise McpCredentialError(f'{where} 含不支持的键: {", ".join(unknown)}')


def _normalize_refresh(refresh) -> dict:
    if not isinstance(refresh, dict):
        raise McpCredentialError('refresh 必填，且必须是对象')
    _reject_unknown(refresh, {'type', 'command', 'cwd', 'timeoutSec', 'extract'}, 'refresh')
    if refresh.get('type') != 'command':
        raise McpCredentialError('刷新方式目前只支持 type=command（脚本输出新值）')
    command = refresh.get('command')
    if (not isinstance(command, list) or not command
            or not all(isinstance(c, str) and c.strip() for c in command)):
        raise McpCredentialError('refresh.command 必须是非空的参数数组（不经 shell）')
    out = {'type': 'command', 'command': [c.strip() for c in command]}
    cwd = refresh.get('cwd')
    if cwd:
        if not isinstance(cwd, str) or len(cwd) > 500 or '\x00' in cwd:
            raise McpCredentialError('refresh.cwd 非法')
        out['cwd'] = cwd.strip()
    out['timeoutSec'] = _int(refresh, 'timeoutSec', 60, 1, 300)
    extract = refresh.get('extract') or 'trim'
    if extract not in ('trim', 'last_line') and not (
            isinstance(extract, str) and extract.startswith('json:') and len(extract) > 5):
        raise McpCredentialError('refresh.extract 只支持 trim / last_line / json:<路径>')
    out['extract'] = extract
    return out


def normalize_credential(spec, *, server_type: str = 'remote') -> dict:
    """校验并补全管理员提交的凭据配置；None/空对象 → {}（未启用）。

    运行态键（version/lastRefreshAt/…）由平台维护，入参里出现即丢弃。
    """
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise McpCredentialError('credential 必须是对象')
    spec = {k: v for k, v in spec.items() if k not in RUNTIME_KEYS}
    if not spec:
        return {}
    if server_type != 'remote':
        raise McpCredentialError('凭据托管目前只支持 remote 服务的请求头')
    _reject_unknown(spec, {'header', 'prefix', 'refresh', 'trigger', 'ttlMinutes', 'autoRefresh'},
                    'credential')

    header = spec.get('header')
    if not isinstance(header, str) or not _HEADER_RE.match(header.strip()):
        raise McpCredentialError('header 必填，且只能是字母、数字与连字符')
    out = {'header': header.strip()}

    prefix = spec.get('prefix') or ''
    if not isinstance(prefix, str) or len(prefix) > 200 or '\n' in prefix or '\r' in prefix:
        raise McpCredentialError('prefix 必须是不含换行的短字符串')
    if prefix:
        out['prefix'] = prefix
    out['refresh'] = _normalize_refresh(spec.get('refresh'))

    trigger = spec.get('trigger') or 'probe'
    if trigger not in TRIGGERS:
        raise McpCredentialError(f'trigger 只支持 {" / ".join(TRIGGERS)}')
    out['trigger'] = trigger
    ttl = _int(spec, 'ttlMinutes', 0, 0, 525600)
    if trigger == 'expire' and ttl <= 0:
        raise McpCredentialError('trigger=expire 需要 ttlMinutes > 0')
    if ttl:
        out['ttlMinutes'] = ttl

    auto = spec.get('autoRefresh') or {}
    if not isinstance(auto, dict):
        raise McpCredentialError('autoRefresh 必须是对象')
    _reject_unknown(auto, {'enabled', 'intervalMinutes', 'leadMinutes'}, 'autoRefresh')
    auto_out = {'enabled': bool(auto.get('enabled', False)),
                'intervalMinutes': _int(auto, 'intervalMinutes', 10, 1, 1440),
                'leadMinutes': _int(auto, 'leadMinutes', 5, 0, 1440)}
    if ttl and auto_out['leadMinutes'] >= ttl:
        raise McpCredentialError('autoRefresh.leadMinutes 必须小于 ttlMinutes')
    out['autoRefresh'] = auto_out

    out.update(fresh_runtime())
    return out
