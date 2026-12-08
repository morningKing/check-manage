"""内置工具超时门限——OpenCode 插件自动部署。

随 Flask 启动把 `plugin/baize-tool-timeout.js` 写入 OPENCODE_GLOBAL_DIR
（幂等；与 subagent_reuse_plugin / SkillOpt baize-trace 同模式）。插件在
OpenCode 进程内给每一次内置工具调用挂看门狗：

- tool.execute.before：按 (sessionID, callID) 记录开始时间与入参摘要并起
  setTimeout；
- 计时器到点且工具仍未返回 → 打带时间戳/入参的日志 → 调
  client.session.abort({sessionID}) 中断该回合（OpenCode 没有"取消单个
  工具"的 API，abort 会话是唯一的外部断开手段——与批任务引擎 tool-stuck
  看门狗同语义）；
- tool.execute.after：清计时器；耗时超过 30s 的正常完成也留一行日志
  （归因数据：区分"工具真的慢"与"看门狗误报"）。

会话删除时清理计时器（2026-09-30 泄漏修复）：会话被停止/abort/删除时，
在途工具不会触发 tool.execute.after——看门狗计时器泄漏，900s 后对（可能
已被删除或已开新回合的）会话补一次 abort，误杀新回合。插件订阅
`session.deleted` 总线事件，按 sessionID 前缀清理全部 pending 计时器。

为什么需要：OC 内置工具只有 bash(默认 120s/上限 600s) 和 webfetch(30s/上限
120s) 有门限，read/grep/glob/edit/write/task 以及 MCP 调用没有任何超时——
卡死的工具在交互会话里会永远挂着（批任务有 900s tool-stuck 看门狗兜底，
交互会话没有）。本插件补齐交互侧的门限。

配置（serve 进程环境变量，opencode_launch.serve_env 透传）：
  OPENCODE_TOOL_TIMEOUT_MS      单工具门限，默认 900000（15 分钟）
  OPENCODE_TOOL_TIMEOUT_EXEMPT  豁免的工具名，逗号分隔，默认 "task"
                                （子代理委派合法耗时可能很长，批任务侧
                                已有带子代理存活检测的更聪明看门狗）

作用域（2026-11-24）：插件装在 OpenCode 全局目录，随本机每一个 OpenCode 实例
加载。按目录实例初始化时的入参 directory 判定——不在平台工作区根下（= 用户
自己的工作会话）则返回空钩子，不挂看门狗。根清单与逃生口见 oc_plugin_scope。

注意：OC serve 在启动时加载 plugin 目录——部署后需重启 serve 生效。
"""
import os
import logging
from pathlib import Path

from ai.sessions.oc_plugin_scope import inject_scope

logger = logging.getLogger(__name__)

PLUGIN_NAME = 'baize-tool-timeout.js'

DEFAULT_TIMEOUT_MS = 900_000
DEFAULT_EXEMPT = 'task'

_PLUGIN_TEMPLATE = r"""// Baize tool timeout watchdog plugin (auto-installed by Baize server).
// Enforces a wall-clock threshold on EVERY built-in tool call: if a tool
// hasn't returned within OPENCODE_TOOL_TIMEOUT_MS, abort the session.
// OC has no per-tool cancel API — session abort is the only external
// cut-off, same semantics as the batch engine's tool-stuck watchdog.
// Logging: every line is ISO-timestamped and carries the tool args summary;
// completions over 30s are logged too (attribution data). Session deletion
// clears leaked watchdog timers (in-flight tools never fire .after).
const TIMEOUT_MS = Number(process.env.OPENCODE_TOOL_TIMEOUT_MS || '__TIMEOUT_MS__') || 900000
const EXEMPT = new Set(
  (process.env.OPENCODE_TOOL_TIMEOUT_EXEMPT || '__EXEMPT__')
    .split(',').map(s => s.trim()).filter(Boolean))
const SLOW_COMPLETION_MS = 30000

const pending = new Map() // `${sessionID}:${callID}` -> { timer, startedAt, args, tool }
const ts = () => new Date().toISOString()
// 参数摘要要能复核（2026-11-03：生产日志里 filePath 被截在 80 字符处、GUID 都
// 没打全，排障时无法确认工具到底读了哪个 workspace）。上限放宽到单值 1000/
// 整行 4000，超限时带 `…(+N)` 标记——"被截断"必须看得出来，不能静默丢内容。
// 换行压成字面 \n：oc-serve.log 与日志查看器都按行消费，一条事件必须一行。
const ARG_VALUE_MAX = 1000
const ARGS_MAX = 4000
const clip = (s, n) => (s.length > n ? `${s.slice(0, n)}…(+${s.length - n})` : s)
const oneLine = (v) => {
  try {
    const s = typeof v === 'string'
      ? v
      : (JSON.stringify(v) === undefined ? String(v) : JSON.stringify(v))
    return String(s).replace(/\r?\n/g, '\\n')
  } catch { return '[unserializable]' }
}
const argsSummary = (args) => {
  try {
    if (args == null) return ''
    if (typeof args === 'string') return clip(oneLine(args), ARGS_MAX)
    return clip(Object.keys(args)
      .map(k => `${k}=${clip(oneLine(args[k]), ARG_VALUE_MAX)}`)
      .join(' '), ARGS_MAX)
  } catch { return '' }
}

/*__BAIZE_SCOPE__*/
const _hooks = async ({ client }) => ({
  // 会话删除/清理 → 该会话在途工具不会再触发 tool.execute.after，
  // 计时器会泄漏并在门限到点后对死会话（或其新回合）补 abort——误杀。
  async event({ event }) {
    try {
      const type = event?.type || ''
      if (type !== 'session.deleted' && type !== 'session.removed') return
      const props = event?.properties || {}
      const sid = props.sessionID || (props.info || {}).id || props.id || ''
      if (!sid) return
      for (const [key, entry] of [...pending]) {
        if (!key.startsWith(sid + ':')) continue
        clearTimeout(entry.timer)
        pending.delete(key)
        console.error(`[baize-tool-timeout] ${ts()} session=${sid} deleted ` +
          `→ cleared watchdog tool=${entry.tool} args=[${entry.args}]`)
      }
    } catch { /* 清理失败不阻断 */ }
  },
  async 'tool.execute.before'(input, output) {
    try {
      if (!input || !input.sessionID || !input.callID) return
      if (EXEMPT.has(input.tool)) return
      const key = `${input.sessionID}:${input.callID}`
      const entry = { timer: null, startedAt: Date.now(),
                      args: argsSummary(output && output.args), tool: input.tool }
      entry.timer = setTimeout(async () => {
        const cur = pending.get(key)
        if (!cur || cur.timer !== entry.timer) return  // 已结束：after 已清理
        pending.delete(key)
        console.error(`[baize-tool-timeout] ${ts()} tool=${entry.tool} ` +
          `session=${input.sessionID} args=[${entry.args}] ` +
          `exceeded ${Date.now() - entry.startedAt}ms → abort`)
        try {
          await client.session.abort({ sessionID: input.sessionID })
        } catch (e) {
          console.error(`[baize-tool-timeout] ${ts()} abort failed: ${e && e.message}`)
        }
      }, TIMEOUT_MS)
      pending.set(key, entry)
    } catch { /* 看门狗自身故障不阻断工具执行 */ }
  },
  async 'tool.execute.after'(input) {
    try {
      if (!input || !input.sessionID || !input.callID) return
      const key = `${input.sessionID}:${input.callID}`
      const entry = pending.get(key)
      if (!entry) return
      clearTimeout(entry.timer)
      pending.delete(key)
      const dur = Date.now() - entry.startedAt
      if (dur > SLOW_COMPLETION_MS) {
        console.error(`[baize-tool-timeout] ${ts()} tool=${entry.tool} ` +
          `session=${input.sessionID} args=[${entry.args}] completed in ${dur}ms (slow)`)
      }
    } catch { /* 清理失败无碍 */ }
  },
})

// 作用域守卫：OpenCode 按目录实例各初始化一份插件，入参 directory 就是该
// 实例会话的目录。非平台会话（用户自己的工作目录）→ 空钩子，不挂看门狗。
export const BaizeToolTimeoutPlugin = async (input) => {
  if (!inPlatformWorkspace(input && input.directory)) return {}
  return _hooks(input)
}
"""


def plugin_source(timeout_ms: int = DEFAULT_TIMEOUT_MS,
                  exempt: str = DEFAULT_EXEMPT,
                  workspace_roots=None) -> str:
    return (inject_scope(_PLUGIN_TEMPLATE, workspace_roots)
            .replace('__TIMEOUT_MS__', str(int(timeout_ms)))
            .replace('__EXEMPT__', exempt))


# ---------------------------------------------------------------------------
# V2 版（OC2 适配阶段四）：与 V1 watchdog 同逻辑，V2 插件 API 形态。
# 差异（按 v2.2.6 探针）：tool hook 事件 {tool, sessionID, id, input}——
# callID 等价物是事件上的 id；超时切断 client.session.abort →
# ctx.session.interrupt；泄漏计时器清理走 ctx.event.subscribe
# ({types:['session.deleted']})（V1 是 event 回调）。
# 部署：V2 目录形态（plugins_root/<name>/index.js），与 V1 文件物理隔离。
# ---------------------------------------------------------------------------
_PLUGIN_TEMPLATE_V2 = r"""// Baize tool timeout watchdog plugin — V2 (OpenCode 2.x plugin API).
// 与 V1 版（baize-tool-timeout.js）逻辑等价：每个内置工具调用挂墙钟
// 看门狗，超时 interrupt 会话；会话删除清理泄漏计时器。
const TIMEOUT_MS = Number(process.env.OPENCODE_TOOL_TIMEOUT_MS || '__TIMEOUT_MS__') || 900000
const EXEMPT = new Set(
  (process.env.OPENCODE_TOOL_TIMEOUT_EXEMPT || '__EXEMPT__')
    .split(',').map(s => s.trim()).filter(Boolean))
const SLOW_COMPLETION_MS = 30000

const pending = new Map() // `${sessionID}:${callID}` -> { timer, startedAt, args, tool }
const ts = () => new Date().toISOString()
const ARG_VALUE_MAX = 1000
const ARGS_MAX = 4000
const clip = (s, n) => (s.length > n ? `${s.slice(0, n)}…(+${s.length - n})` : s)
const oneLine = (v) => {
  try {
    const s = typeof v === 'string'
      ? v
      : (JSON.stringify(v) === undefined ? String(v) : JSON.stringify(v))
    return String(s).replace(/\r?\n/g, '\\n')
  } catch { return '[unserializable]' }
}
const argsSummary = (args) => {
  try {
    if (args == null) return ''
    if (typeof args === 'string') return clip(oneLine(args), ARGS_MAX)
    return clip(Object.keys(args)
      .map(k => `${k}=${clip(oneLine(args[k]), ARG_VALUE_MAX)}`)
      .join(' '), ARGS_MAX)
  } catch { return '' }
}

/*__BAIZE_SCOPE__*/
export default {
  id: 'baize-tool-timeout',
  async setup(ctx) {
    // 作用域守卫：V2 插件按 location 实例化，ctx.location.directory 是本实例
    // 所属目录。非平台会话（用户自己的工作目录）→ 不注册钩子、不订阅事件。
    if (!inPlatformWorkspace(ctx && ctx.location && ctx.location.directory)) {
      return () => {}
    }
    // 会话删除/清理 → 在途工具不会再触发 after，计时器泄漏会误杀——
    // V2 经事件订阅清理（V1 是 event 回调）。
    const ctrl = new AbortController()
    void (async () => {
      try {
        for await (const ev of ctx.event.subscribe(
            { types: ['session.deleted'], signal: ctrl.signal })) {
          const sid = (ev.data || {}).sessionID || ''
          if (!sid) continue
          for (const [key, entry] of [...pending]) {
            if (!key.startsWith(sid + ':')) continue
            clearTimeout(entry.timer)
            pending.delete(key)
            console.error(`[baize-tool-timeout] ${ts()} session=${sid} deleted ` +
              `→ cleared watchdog tool=${entry.tool} args=[${entry.args}]`)
          }
        }
      } catch { /* 清理流失败不阻断 */ }
    })()
    await ctx.tool.hook('execute.before', (event) => {
      try {
        if (!event || !event.sessionID || !event.id) return
        if (EXEMPT.has(event.tool)) return
        const key = `${event.sessionID}:${event.id}`
        const entry = { timer: null, startedAt: Date.now(),
                        args: argsSummary(event && event.input), tool: event.tool }
        entry.timer = setTimeout(async () => {
          const cur = pending.get(key)
          if (!cur || cur.timer !== entry.timer) return  // 已结束：after 已清理
          pending.delete(key)
          console.error(`[baize-tool-timeout] ${ts()} tool=${entry.tool} ` +
            `session=${event.sessionID} args=[${entry.args}] ` +
            `exceeded ${Date.now() - entry.startedAt}ms → interrupt`)
          try {
            await ctx.session.interrupt({ sessionID: event.sessionID })
          } catch (e) {
            console.error(`[baize-tool-timeout] ${ts()} interrupt failed: ${e && e.message}`)
          }
        }, TIMEOUT_MS)
        pending.set(key, entry)
      } catch { /* 看门狗自身故障不阻断工具执行 */ }
    })
    await ctx.tool.hook('execute.after', (event) => {
      try {
        if (!event || !event.sessionID || !event.id) return
        const key = `${event.sessionID}:${event.id}`
        const entry = pending.get(key)
        if (!entry) return
        clearTimeout(entry.timer)
        pending.delete(key)
        const dur = Date.now() - entry.startedAt
        if (dur > SLOW_COMPLETION_MS) {
          console.error(`[baize-tool-timeout] ${ts()} tool=${entry.tool} ` +
            `session=${event.sessionID} args=[${entry.args}] completed in ${dur}ms (slow)`)
        }
      } catch { /* 清理失败无碍 */ }
    })
    console.error(`[baize-tool-timeout] v2 plugin loaded (timeout=${TIMEOUT_MS}ms ` +
      `exempt=[${[...EXEMPT].join(',')}])`)
    return () => ctrl.abort()   // 插件卸载清理：停订阅流
  },
}
"""


def plugin_source_v2(timeout_ms: int = DEFAULT_TIMEOUT_MS,
                     exempt: str = DEFAULT_EXEMPT,
                     workspace_roots=None) -> str:
    return (inject_scope(_PLUGIN_TEMPLATE_V2, workspace_roots)
            .replace('__TIMEOUT_MS__', str(int(timeout_ms)))
            .replace('__EXEMPT__', exempt))


PLUGIN_NAME_V2 = 'baize-tool-timeout'


def ensure_tool_timeout_plugin_v2(plugins_root: str,
                                  timeout_ms: int = DEFAULT_TIMEOUT_MS,
                                  exempt: str = DEFAULT_EXEMPT,
                                  workspace_roots=None) -> str | None:
    """写入 <V2 plugins_root>/baize-tool-timeout/index.js（幂等）。
    V2 目录形态部署，与 V1 文件物理隔离；部署后需重启 V2 serve。
    workspace_roots=None → 平台工作区根清单（oc_plugin_scope）。"""
    if not plugins_root:
        return None
    try:
        root = os.path.realpath(plugins_root)
        pdir = os.path.realpath(os.path.join(root, PLUGIN_NAME_V2))
        if os.path.commonpath([pdir, root]) != root:
            raise ValueError('plugin path escapes plugins root')
        os.makedirs(pdir, exist_ok=True)
        path = os.path.join(pdir, 'index.js')
        source = plugin_source_v2(timeout_ms, exempt, workspace_roots)
        current = Path(path).read_text(encoding='utf-8') \
            if os.path.isfile(path) else ''
        if current != source:
            Path(path).write_text(source, encoding='utf-8')
            logger.info('tool timeout plugin (v2) installed: %s', path)
        return path
    except Exception as e:  # noqa: BLE001 —— 插件部署失败不阻断启动
        logger.warning('tool timeout plugin (v2) deploy failed: %s', e)
        return None


def ensure_tool_timeout_plugin(global_dir: str,
                               timeout_ms: int = DEFAULT_TIMEOUT_MS,
                               exempt: str = DEFAULT_EXEMPT,
                               workspace_roots=None) -> str | None:
    """写入 <OPENCODE_GLOBAL_DIR>/plugin/baize-tool-timeout.js（幂等）。

    内容无变化时不重写。部署后需重启 OC serve 才被加载。
    workspace_roots=None → 平台工作区根清单（oc_plugin_scope）：插件只对
    这些根之下的目录实例生效，用户自己的工作会话不受影响。"""
    if not global_dir:
        return None
    try:
        root = os.path.realpath(global_dir)
        plugin_dir = os.path.join(root, 'plugin')
        os.makedirs(plugin_dir, exist_ok=True)
        dest = os.path.realpath(os.path.join(plugin_dir, PLUGIN_NAME))
        # 写点必须落在全局目录内（global_dir 来自环境配置，防止误配 ../ 逃逸）
        if os.path.commonpath([dest, root]) != root:
            raise ValueError('plugin path escapes global dir')
        source = plugin_source(timeout_ms, exempt, workspace_roots)
        if os.path.isfile(dest):
            with open(dest, 'r', encoding='utf-8') as f:
                if f.read() == source:
                    return dest
        with open(dest, 'w', encoding='utf-8', newline='\n') as f:
            f.write(source)
        logger.info('tool timeout plugin installed: %s (timeout=%sms exempt=%s)',
                    dest, timeout_ms, exempt)
        return dest
    except Exception as e:  # noqa: BLE001 —— 插件部署失败不阻断启动
        logger.warning('tool timeout plugin deploy failed: %s', e)
        return None
