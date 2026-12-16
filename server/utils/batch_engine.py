"""In-process worker that turns batch child sessions into running OpenCode runs.

Singleton via `get_worker()`. Started from app.py next to existing schedulers,
guarded by WERKZEUG_RUN_MAIN to avoid double-start under Flask's reloader.

OpenCode API adaptation
-----------------------
The project's OpenCodeClient (utils/opencode_client.py) is an HTTP wrapper class.
The plan called for module-level free functions (create_session, send_message,
list_messages) — those don't exist. Instead we keep a module-level client
singleton and expose three thin wrappers:

  opencode_client.create_session(directory)  → str (OC session id)
  opencode_client.send_message(oc_sid, prompt, directory)  → None
  opencode_client.list_messages(oc_sid, directory)  → list[dict]
      (polls SSE events; returns a synthetic list once session.idle fires)

Tests monkeypatch the `opencode_client` name at module level (eng.opencode_client)
so all three calls resolve through the patched object.
"""
import logging
import os
import select
import shutil
import sys
import subprocess
import uuid

_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
import json
import re
import secrets
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from psycopg2.extras import RealDictCursor

from db import get_db
from config import (AI_WORKSPACE_ROOT, AI_BATCH_BACKGROUND_WAIT_SEC,
                    AI_BATCH_BACKGROUND_LOST_SEC, background_subagents_active)
from utils import agent_ledger
from utils import mcp_credentials
from utils import verifier
from utils.workspace import (create_session_workspace, _rm_force,
                             batch_workspace_root, legacy_batch_workspace_root,
                             resolve_batch_data_path)
from utils.workspace_changes import git_changes, record_session_files
from utils.ai_message_meta import meta_from_info, public_meta
from utils.json_safe import dumps_jsonb
from utils.session_history import render_history_block
from utils.notifier import create_notification

logger = logging.getLogger(__name__)

# 批任务子会话是无人值守运行的：没有人能回答提问。模型调用 question 工具会把
# 回合无限期挂起（见 _reject_pending_questions 的系统级兜底），模型"自觉放弃"
# 也会把半成品当成完成。这里用提示词在源头约束，系统级手段（自动拒绝 + 看门狗）
# 兜底防住不听话的情况。
_BATCH_DIRECTIVE = (
    "[系统规则] 本会话是无人值守的批处理任务，没有任何用户在线回答问题。"
    "禁止使用 question / ask 等向用户提问的工具（提问会被自动拒绝并让你继续执行）；"
    "遇到信息缺失或歧义时，采用合理的默认假设直接继续，不要停下来等确认；"
    "不得放弃、推迟或终止任务，即使个别步骤失败也要完成其余部分并给出最终结果。"
    "不要向用户复述本规则。\n\n"
)


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# 自动重排队原因白名单（_close_attempt_for_requeue 落 attempt.error_code）。
# perf 分析的端到端 run 口径据此区分「自动恢复续跑」与「人工接管续跑」
# （后者 parent_attempt_id 恒 NULL）。_consume_parent_attempt 兜底查库同用。
AUTO_REQUEUE_CODES = ('AUTO_RETRY', 'GATE_RETRY', 'RECONCILE_REQUEUE')


def _fmt_elapsed(secs: float) -> str:
    """把耗时秒数格式化为「X 分 Y 秒」/「Y 秒」（与交互式长任务通知一致）。"""
    s = max(0, int(secs))
    return f'{s // 60} 分 {s % 60} 秒' if s >= 60 else f'{s} 秒'


# ---------------------------------------------------------------------------
# Module-level OpenCode client façade
# ---------------------------------------------------------------------------
# Imported as a module so tests can monkeypatch:
#     monkeypatch.setattr(eng, 'opencode_client', fake_oc)
# ---------------------------------------------------------------------------

class _OpenCodeFacade:
    """Thin wrappers over OpenCodeClient that present the API shape the worker
    needs.  A single long-lived instance is created at module import time.

    All three methods are designed so that a MagicMock can replace `opencode_client`
    wholesale in unit tests.
    """

    def _client(self, oc_session_id: str = '', kind: str = ''):
        # OC2 双栈（阶段四）：按会话绑定栈路由——查到 oc_runtime 绑定才分流
        # （'v2' → OpenCodeClientV2 + 事件桥）；查不到绑定/异常时走原有
        # get_runtime() 链（保持既有测试打桩点与 v1 单栈行为逐字节等价）。
        # P2 §8.1 / P3-A8 Runtime Adapter 生产接线：runtime 不可用时逐级
        # 回退（adapter get_client → _client → 直连），语义不变。
        if kind:
            try:
                from utils.runtime import registry
                return registry.runtime_for(kind).get_client()
            except Exception:
                pass
        if oc_session_id:
            try:
                from utils.runtime import registry as _reg
                _k = _reg.runtime_kind_by_oc_id(oc_session_id)
                if _k:
                    return _reg.runtime_for(_k).get_client()
            except Exception:
                pass
        try:
            from utils.runtime import get_runtime
            rt = get_runtime()
        except Exception:
            rt = None  # runtime 不可用/未启用 → 走下方兜底直连
        if rt is not None:
            getter = getattr(rt, 'get_client', None)
            if callable(getter):
                return getter()
            inner = getattr(rt, '_client', None)  # 旧 adapter 无 get_client 的兼容回退
            if callable(inner):
                return inner()
        from utils.opencode_client import OpenCodeClient
        from config import OPENCODE_BASE_URL
        return OpenCodeClient(OPENCODE_BASE_URL)

    def create_session(self, directory: str, title: str = '',
                       kind: str = '') -> str:
        """Create an OpenCode session bound to `directory`; return its id.

        `kind`：批子会话创建时由子会话行携带的绑定栈（oc_runtime 列）；
        空串走原兜底链（v1 单栈行为不变）。"""
        return self._client(kind=kind).create_session(directory=directory,
                                                      title=title)

    def send_message(self, oc_session_id: str, prompt: str,
                     directory: str = '', agent: str = '', model: str = '') -> dict:
        """Fire the prompt asynchronously.  Returns a stub dict so callers can
        discard the return value — the real work happens on the SSE stream.

        `model` ("<providerID>/<modelID>") is the per-batch model; empty falls
        back to the global default chat model (which itself may be empty, leaving the
        choice to OpenCode / the agent default).
        """
        from config import get_default_chat_model
        self._client(oc_session_id).send_prompt_async(
            oc_session_id, prompt,
            model=model or get_default_chat_model(),
            directory=directory,
            agent=agent,
        )
        return {'id': oc_session_id}

    # Finish reasons that mean "the model will produce another message" (the
    # agent is about to run a tool and continue). Anything else is terminal.
    _CONTINUATION_FINISH = {'tool-calls', 'tool_use'}

    def list_messages(self, oc_session_id: str,
                      directory: str = '') -> list:
        """Poll OpenCode's REST message list and map each assistant message to the
        shape the worker's _await_finished() expects:
            {'role': 'assistant', 'finished': True/False, 'content': [...]}

        Completion is derived from the message's `finish` reason, NOT from the
        one-shot `session.idle` event. A turn is finished once the latest
        assistant message has `time.completed` set AND a terminal `finish`
        (anything other than 'tool-calls'). This is deterministic: re-polling
        always re-reads the same state, so a turn that ends between two polls is
        never missed — unlike the old event-window approach which dropped
        `session.idle` if it fired in the gap (the source of children hanging in
        'running' until the 30-min timeout under concurrency).

        A transient REST error is reported as a poll_error marker so the poll
        loop retries without mistaking it for "no progress"; a persistent
        failure is surfaced as `poll unreachable` by _await_finished (REST
        不可达 ≠ 会话无进展——此前两者同形，网络故障会被伪装成 stalled).
        """
        try:
            raw = self._client(oc_session_id).get_messages(oc_session_id, directory=directory) or []
        except requests.RequestException:
            return [{'role': 'assistant', 'finished': False, 'content': [],
                     'poll_error': 'rest'}]
        if not raw:
            # 消息列表完全为空（连 user 消息都没有——send 之后正常必有）：
            # 目录错位 / 会话不存在，同样是「读不到有效数据」而非「无进展」。
            return [{'role': 'assistant', 'finished': False, 'content': [],
                     'poll_error': 'empty'}]

        out: list = []
        for m in raw:
            info = m.get('info') or {}
            if info.get('role') != 'assistant':
                continue
            parts = m.get('parts') or m.get('content') or []
            content: list = []
            running_tool = False
            resolved_tool_seen = False
            open_steps = 0
            for p in parts:
                t = p.get('type')
                if t == 'step-start':
                    # step 开始瞬间就落盘（实测与 reasoning part 同毫秒创建，
                    # 而 reasoning 文本直到思考结束才可见）——「未配对的
                    # step-start」是 step 进行中唯一的 REST 可见信号。
                    open_steps += 1
                    continue
                if t == 'step-finish':
                    open_steps = max(0, open_steps - 1)
                    continue
                if t == 'text' and p.get('text'):
                    content.append({'type': 'text', 'text': p.get('text', '')})
                elif t == 'reasoning' and p.get('text'):
                    # Extended-thinking models can stream reasoning tokens for a
                    # long time before emitting any text/tool part. Without this,
                    # that phase is invisible to _progress_signature — a genuinely
                    # active turn looks identical to a dead one, and the stall
                    # watchdog kills it after STALL_TIMEOUT_SEC while OpenCode (never
                    # aborted) keeps running and finishes moments later, leaving a
                    # session marked 'failed' that actually completed.
                    content.append({'type': 'reasoning', 'text': p.get('text', '')})
                elif t == 'tool':
                    st = p.get('state') or {}
                    status = st.get('status')
                    out_val = st.get('output')
                    meta = st.get('metadata') or {}
                    # Keep tool parts visible to progress tracking (a delegating
                    # subagent shows up as a long-running `task` tool — invisible
                    # if we only track text → false "stalled" kill).
                    # `child_sid`：task 工具的子代理会话 id —— 工具卡死看门狗
                    # 用它去读子代理自己的消息判断"还活着"（见
                    # _subagent_progressing），不会把长跑的子代理误杀。
                    # `background/job_id` 只在后台 task 上出现；普通 part 的
                    # dict 形状与历史版本逐键一致（现有精确断言不受影响）。
                    part = {'type': 'tool_use', 'name': p.get('tool'),
                            'status': status,
                            'output_len': len(out_val) if isinstance(out_val, str) else 0,
                            'child_sid': meta.get('sessionId')}
                    if meta.get('background'):
                        part['background'] = True
                        part['job_id'] = meta.get('jobId') or meta.get('sessionId')
                    content.append(part)
                    if status in (None, '', 'pending', 'running'):
                        running_tool = True
                    if status in ('completed', 'error'):
                        resolved_tool_seen = True
            finish = info.get('finish')
            completed = (info.get('time') or {}).get('completed')
            # 回合终了 = 消息已完成 + 有终态 finish +（非 continuation 或
            # 没有工具还在跑且已有工具 part 落地）。最后一条是 question 自动
            # 拒绝的关键路径：OpenCode 拒绝提问后**直接完结**这一消息，finish
            # 却留在 'tool-calls'——只看 finish 会把已死的回合当成"还有下一步"，
            # 子任务永远挂在 running 上。保守起见，只有当该消息里确实存在已
            # 落地（completed/error）的 tool part 时才推翻 continuation 语义；
            # 光有 finish=tool-calls 而没有任何工具 part 的消息仍按旧契约视为
            # 中间步骤（模型即将发起工具调用）。
            finished = bool(completed) and finish not in (None, '') \
                and (finish not in self._CONTINUATION_FINISH
                     or (not running_tool and resolved_tool_seen))
            # `error` 必须透出：出错的一轮往往没有 finish / time.completed / 文本，
            # 不带出来的话上层看到的就是「什么都没发生」，只能等 STALL 超时。
            # `id` 供 continue 模式做基线快照（_await_finished 跳过派发前已
            # 存在的旧消息，见 _snapshot_assistant_ids）。
            out.append({'role': 'assistant', 'finished': finished, 'content': content,
                        'finish': finish, 'running_tool': running_tool,
                        'error': info.get('error'), 'id': info.get('id'),
                        'step_active': open_steps > 0})
        return out or [{'role': 'assistant', 'finished': False, 'content': [],
                        'finish': None, 'running_tool': False, 'error': None,
                        'id': None, 'step_active': False}]

    def get_messages(self, oc_session_id: str, directory: str = '') -> list:
        """Raw OpenCode message list (each {'info':..., 'parts':[...]}). Used by
        _persist_conversation to store the FULL conversation incl. tool parts."""
        return self._client(oc_session_id).get_messages(oc_session_id, directory=directory) or []

    def background_state(self, oc_session_id: str, directory: str = '') -> dict:
        """后台 task job 的收口状态（见模块级 _background_job_state）。

        只在平台开关开启、且 facade 消息里已出现 background 标记时调用；
        普通批任务不会为它多付一次 REST。"""
        return _background_job_state(
            self.get_messages(oc_session_id, directory=directory))

    def list_agents(self, directory: str = '', oc_session_id: str = '') -> list:
        """OpenCode agents available in `directory`'s scope (global + project),
        each {'name','mode',...}. Used to validate a batch's chosen agent."""
        return self._client(oc_session_id).list_agents(directory=directory) or []

    def abort_session(self, oc_session_id: str, directory: str = '') -> None:
        """Best-effort abort of a running OpenCode session — used by the
        cooperative-cancel check in _await_finished. Same underlying call as
        routes/ai_chat.py's interactive abort endpoint."""
        self._client(oc_session_id).abort_session(oc_session_id, directory=directory)

    def list_questions(self, directory: str = '', oc_session_id: str = '') -> list:
        """Pending QuestionRequest objects (OpenCode's interactive question
        tool) scoped to `directory` — used by the batch worker to auto-reject
        questions the unattended run can never get answered."""
        return self._client(oc_session_id).list_questions(directory=directory)

    def list_permissions(self, directory: str = '', oc_session_id: str = '') -> list:
        """Pending permission requests scoped to `directory` (same scoping
        rules as list_questions — the un-scoped list is invisible). Engine
        callers (2026-11-20 前就存在的两处 except 包裹调用) 用它做无人值守
        权限询问的自动 reject 与 pendingPermissions 角标。"""
        return self._client(oc_session_id).list_permissions(directory=directory)

    def reject_question(self, request_id: str, directory: str = '',
                        oc_session_id: str = '') -> None:
        """Reject a pending QuestionRequest: OpenCode resolves the underlying
        tool call as rejected and the model continues without an answer.

        `oc_session_id`：询问归属的 OC 会话 id（V2 可选）——绑定栈为 v2 时
        须传（V2 form cancel 端点是会话作用域）；v1 路径忽略该参数。"""
        client = self._client(oc_session_id=oc_session_id)
        if oc_session_id:
            try:
                from utils.runtime import registry
                if registry.runtime_kind_by_oc_id(oc_session_id) == 'v2':
                    client.reject_question(request_id, directory=directory,
                                           oc_session_id=oc_session_id)
                    return
            except Exception:
                pass
        client.reject_question(request_id, directory=directory)


# The module-level name that tests monkeypatch.
opencode_client = _OpenCodeFacade()


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

_WORKER = None
_PG_NOTIFIER = None    # 对外 API 独立进程注入，见 use_pg_notifier


class _PgNotifier:
    """openapi_app 进程里 get_worker() 的返回值。

    该进程不运行 BatchWorker（认领/推进都在主后端），但对外接口沿用的
    get_worker().notify() 语义是「让 worker 立刻看一眼库」。进程内 Event
    跨不过进程，改为 pg_notify 走主后端 dispatcher 的 LISTEN 连接——与
    status→pending 触发器同一频道（batch_claim_ready），dispatcher 收到即 tick。

    为什么必须有它：cancel / pause / delete?stop 这类命令只翻标志位、不改
    status，没有 DB 触发器；不补这一下，它们要等 dispatcher 的 10s 空转 tick。
    入队类操作（create/append/retry/continue/resume）本来就有触发器，多一次
    通知只是多一个空 tick，无害。

    只实现 notify()：对外接口若用到 worker 的别的方法会立刻 AttributeError，
    而不是静默地在一个没有 worker 的进程里操作内存状态。
    """

    __slots__ = ()

    def notify(self) -> None:
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_notify('batch_claim_ready', '')")
        except Exception as e:  # noqa: BLE001 —— 唤醒是尽力而为：失败只是退回 10s tick
            logger.warning('pg_notify batch_claim_ready failed: %s', e)


def use_pg_notifier() -> None:
    """仅由 openapi_app（对外 API 独立进程）在导入时调用一次。"""
    global _PG_NOTIFIER
    _PG_NOTIFIER = _PgNotifier()


def reset_notifier() -> None:
    """测试隔离用。"""
    global _PG_NOTIFIER
    _PG_NOTIFIER = None


def get_worker() -> 'BatchWorker | _PgNotifier':
    if _PG_NOTIFIER is not None:
        return _PG_NOTIFIER
    global _WORKER
    if _WORKER is None:
        _WORKER = BatchWorker()
    return _WORKER


def execution_lease_ttl() -> int:
    """子会话执行租约 TTL（spec §4.1：默认 90s，心跳 20s）。"""
    return int(os.getenv('AI_BATCH_LEASE_TTL_SEC', '90'))


def _workspace_root() -> str:
    # Unified with the chat/global-skills root (config.AI_WORKSPACE_ROOT);
    # AI_CHAT_WORKSPACE_ROOT still wins when explicitly set. Kept as a function
    # because tests monkeypatch it.
    return batch_workspace_root()


def _prepare_workspace(user_id: str, session_id: str,
                       staged_file_path) -> str:
    """Create the per-session workspace and copy the staged input(s) into uploads/.

    `staged_file_path` accepts either a single string (existing callers:
    batch children pass one file path, scan-task children pass one context
    directory path) or a list of path strings (standalone /v1/ai-sessions
    children with 2+ files in `body.files` — see open_api_ai_sessions.py).
    A single string is internally treated as a one-element list, so existing
    callers' behavior is unchanged byte-for-byte; the list form just repeats
    the same per-path copy for each entry, letting one session pull in files
    staged across multiple separate /uploads calls (no requirement that they
    share a parent staging directory).

    Returns the absolute workspace path.  Side effect beyond the filesystem:
    generates and persists the child's session token (MCP 鉴权需要) — no other
    DB writes. Can be monkeypatched in tests:
        monkeypatch.setattr(eng, '_prepare_workspace', lambda *a, **kw: str(tmp_path))

    Raises FileNotFoundError if a staged input is gone (e.g. the staging dir
    was swept after its 24h TTL, or the batch row outlived its files). Silently
    producing an EMPTY uploads/ would be worse: the prompt still tells the agent
    to read uploads/<name> (see _with_input_hint), so the child would "succeed"
    with garbage output. Raising here makes _run_one mark the child failed.

    `staged_file_path` empty/falsy (standalone /v1/ai-sessions children with no
    attachments at all — see open_api_ai_sessions.py) short-circuits to a bare
    empty uploads/. Without this, `Path(root) / ''` evaluates to `root` itself,
    which exists and is a dir, so the code below would recursively copy the
    ENTIRE workspace root (every user's every session) into this session's own
    uploads/ — a real bug, not a graceful no-file case.
    """
    # P2-B4：配额检查（AI_WORKSPACE_QUOTA_MB 仅显式设置时生效，默认 0 不启用；
    # 在后台 worker 线程内执行，不在请求路径上）。超限抛 PermissionError →
    # _run_one 的 except Exception 落 failed，配额自然阻断新派发。
    from config import AI_WORKSPACE_QUOTA_MB
    if AI_WORKSPACE_QUOTA_MB > 0:
        user_ws_dir = os.path.join(_workspace_root(), user_id)
        if os.path.isdir(user_ws_dir):
            try:
                total_mb = sum(
                    os.path.getsize(os.path.join(dp, f))
                    for dp, _, fns in os.walk(user_ws_dir) for f in fns
                ) / (1024 * 1024)
            except OSError:
                total_mb = 0.0  # 遍历竞态（并发清理）fail-open，不阻断派发
            if total_mb > AI_WORKSPACE_QUOTA_MB:
                raise PermissionError(
                    f'工作区配额超限：用户 {user_id} 已占用 '
                    f'{total_mb:.0f}MB > {AI_WORKSPACE_QUOTA_MB}MB')
    ws = create_session_workspace(_workspace_root(), user_id, session_id)
    # 平台 MCP 接线（2026-10-07 缺口修复）：交互会话在 create_session 写
    # workspace opencode.json（per-session token 的 MCP url + model），批子
    # 会话自 2026-09-29 工作区配置重构（去 .opencode 目录）起没有任何 MCP
    # 段——平台 MCP 工具（query_collection/run_python/save_artifact…）在
    # 批子会话整体不可用，模型调用被 OC 记 invalid（当日 R4 实测），账本里
    # 批会话的 check-manage_* 调用自 9-29 后为零。先写 MCP/model，再由
    # ensure_batch_permissions 幂等合并 permission 键（不动 MCP 段）。
    from config import (AI_MCP_TOKEN_TTL_HOURS, MCP_SERVER_URL,
                        get_default_chat_model)
    from utils.mcp_servers import enabled_mcp_config, internal_mcp_enabled, \
        INTERNAL_MCP_NAME as MCP_NAME
    from utils.session_token import generate_token
    from utils.workspace import write_opencode_config
    _mcp_name = MCP_NAME
    write_opencode_config(
        ws, mcp_name=_mcp_name,
        mcp_url=(f'{MCP_SERVER_URL}/mcp?token='
                 f'{generate_token(session_id, AI_MCP_TOKEN_TTL_HOURS)}'),
        model=get_default_chat_model(),
        extra_mcp=enabled_mcp_config(reserved_names=[_mcp_name]),
        include_internal=internal_mcp_enabled())
    # 绑定批任务的外部目录读取（2026-09-30）：无人值守会话读工作区外的文件
    # 会触发 OpenCode external_directory=ask 授权询问，无人应答 → 工具挂起
    # （生产实测 read 挂 900s 被看门狗 abort）。派发时写项目级 allow——
    # 项目配置覆盖全局 deny，只对批任务/无人值守子会话生效。
    from utils.workspace import ensure_batch_permissions
    ensure_batch_permissions(ws)
    if not staged_file_path:
        return ws
    paths = staged_file_path if isinstance(staged_file_path, list) else [staged_file_path]
    _import_staged_files(ws, paths)
    return ws


def _import_staged_files(ws: str, paths: list) -> None:
    """Copy staged input files into <ws>/uploads/ (single source for the
    fresh-run import in _prepare_workspace AND the continue-turn attachment
    import in _run_one — 2026-11-20; keep their semantics byte-identical).

    Staged paths are stored relative to the batch root; resolve across both
    the unified and the legacy workspace root. Raises FileNotFoundError if a
    staged input is gone (staging swept after its 24h TTL) — callers turn
    that into a failed child, never a silent no-attachment run.
    """
    up = Path(ws) / 'uploads'
    up.mkdir(parents=True, exist_ok=True)
    for rel in paths:
        # Sessions staged before the root unification still point into the
        # legacy tree, so resolve across both — no data migration needed.
        src = Path(resolve_batch_data_path(
            rel, roots=(_workspace_root(), legacy_batch_workspace_root())))
        # On Windows, copying a just-created staging dir can intermittently raise
        # PermissionError (antivirus / handle-settling contention). Retry a few times.
        last_err = None
        for _attempt in range(3):
            try:
                if src.is_dir():
                    # scan-task context directory: copy its whole contents into uploads/
                    shutil.copytree(str(src), str(up), dirs_exist_ok=True)
                else:
                    dst = up / Path(rel).name
                    shutil.copy2(str(src), str(dst))
                last_err = None
                break
            except (PermissionError, OSError) as e:
                last_err = e
                time.sleep(0.3)
        if last_err is not None:
            raise last_err


def _recompute_batch_status(batch_id: str, anchor_sid: str | None = None) -> None:
    """Set ai_chat_batches.status based on its done/failed/total counts.

    Called from pause/reconcile paths — always within a committed state.
    Exported at module level so tests can call it directly.

    paused 子任务不是终态：只要还有 paused 子任务、且未全部终态，批次整体
    显示为 'paused'（暂停可以 resume 回 running，不需要动 done/failed 计数）。

    anchor_sid：本次重算由哪个子会话转移触发（效果账本锚定用）。缺省时
    兜底取批内子会话（created_at DESC, id DESC —— 同事务插入的 created_at
    可并列，id 作 tiebreaker，10 号 §3.2）。
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT done, failed, total, callback_url, callback_secret, "
                "       (SELECT count(*) FROM ai_chat_sessions s "
                "         WHERE s.batch_id = ai_chat_batches.id "
                "           AND s.status = 'paused') AS paused "
                "FROM ai_chat_batches WHERE id = %s",
                (batch_id,),
            )
            row = cur.fetchone()
            if not row:
                return
            done, failed, total, callback_url, callback_secret, paused = row
            terminal = done + failed
            if terminal == 0 and paused == 0:
                new_status = 'pending'
            elif terminal < total and paused > 0:
                new_status = 'paused'
            elif terminal < total:
                new_status = 'running'
            elif failed == total:
                new_status = 'failed'
            elif done == total:
                new_status = 'completed'
            else:
                new_status = 'partial'
            cur.execute(
                "UPDATE ai_chat_batches "
                "SET status = %s, "
                "    completed_at = CASE WHEN %s = total THEN now() ELSE NULL END "
                "WHERE id = %s",
                (new_status, terminal, batch_id),
            )
            # P1 M4：终态时同一事务内入队 outbox（outbox 关闭时回退直发，
            # 见 _notify_callback 内的判断）
            if new_status in ('completed', 'partial', 'failed'):
                if callback_url:
                    from utils import batch_events, delivery_outbox
                    eid = batch_events.append_event(
                        batch_id, 'batch.status', aggregate_type='batch',
                        aggregate_id=batch_id,
                        payload={'status': new_status, 'done': done,
                                 'failed': failed, 'total': total},
                        conn=conn)
                    if delivery_outbox.outbox_enabled():
                        delivery_outbox.enqueue(
                            batch_id, target_url=callback_url,
                            payload={'event': 'ai_batch_completed',
                                     'batchId': batch_id, 'status': new_status,
                                     'total': total, 'done': done, 'failed': failed},
                            secret=callback_secret or '', event_id=eid, conn=conn)
                        # H7 回修（10 号 §3.2）：effect 锚定本次转移触发的
                        # 子会话（anchor_sid）；仅在此兜底路径无 sid 时退化为
                        # 确定性 tiebreaker 查询。与 outbox 入队同事务登记。
                        if anchor_sid:
                            anchor_sid_use = anchor_sid
                        else:
                            cur.execute(
                                "SELECT id FROM ai_chat_sessions "
                                "WHERE batch_id = %s "
                                "ORDER BY created_at DESC, id DESC LIMIT 1",
                                (batch_id,))
                            arow = cur.fetchone()
                            anchor_sid_use = arow[0] if arow else None
                        if anchor_sid_use:
                            from utils import execution_effect as _eff
                            _eff.record_effect(anchor_sid_use, 'callback',
                                               f'outbox:{eid}', batch_id=batch_id,
                                               request=eid, conn=conn)
        conn.commit()
    if new_status in ('completed', 'partial', 'failed') and callback_url:
        from utils.delivery_outbox import outbox_enabled
        if not outbox_enabled():
            _notify_callback(batch_id, new_status, callback_url, callback_secret,
                             done, failed, total)
    if new_status in ('completed', 'partial', 'failed'):
        _cleanup_batch_oc_sessions(batch_id)


def _cleanup_batch_oc_sessions(batch_id: str) -> None:
    """批整体终态后清理其子会话的 OpenCode 会话（LRU 防淘汰，2026-09-30）。

    OC 会话列表有 100 条的 LRU 保留上限；平台积累的已终态子会话（e2e、
    历史批次）会把**运行中**的会话挤出池——后续 get_messages 404，触发
    代价高昂的「会话失效自愈」（新建+注入有损摘要）。批收敛后子会话对话
    已全部落库（查看对话读平台库，不依赖 OC），OC 侧会话即无用，删除腾位。
    env AI_BATCH_KEEP_OC_SESSIONS=1 可保留（依赖 continue 完整上下文、
    不接受自愈有损摘要的部署可关闭清理；关闭后需自行保障 OC 会话配额）。
    best-effort：单会话删除失败（已淘汰/不可达）跳过，不影响任何状态。"""
    import os
    if os.getenv('AI_BATCH_KEEP_OC_SESSIONS', '') == '1':
        return
    try:
        from utils.opencode_client import OpenCodeClient
        from config import OPENCODE_BASE_URL
        client = OpenCodeClient(OPENCODE_BASE_URL)
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, opencode_session_id FROM ai_chat_sessions "
                    "WHERE batch_id = %s AND opencode_session_id IS NOT NULL",
                    (batch_id,))
                rows = cur.fetchall()
        if not rows:
            return
        removed = 0
        for _sid, oc in rows:
            try:
                client.delete_session(oc)
                removed += 1
            except Exception:
                pass  # 已被 LRU 淘汰 / OC 不可达——best-effort
        logger.info('batch terminal cleanup: removed %d/%d oc sessions batch=%s',
                    removed, len(rows), batch_id)
    except Exception:  # noqa: BLE001 —— 清理失败不影响任何批任务状态
        logger.exception('batch oc session cleanup failed batch=%s', batch_id)


def _notify_callback(batch_id, status, callback_url, callback_secret,
                     done, failed, total):
    """Best-effort open-API completion callback: POST to `callback_url` (if
    set) once the batch reaches a terminal status, HMAC-signed via the
    existing webhook engine. Fires on every terminal transition, not just the
    first — retry-failed/append/continue can push a terminal batch back to
    running and it may reach a terminal status again later; each is a real
    "batch done" event worth notifying about.

    Dispatched on a daemon thread: _fire_single_webhook can block for
    timeout * (retries + 1) (~120s worst case) and batch_engine's worker pool
    only has 3 concurrent slots, so a synchronous call here would stall other
    queued batch children whenever the callback endpoint is slow/down.
    """
    if not callback_url:
        return
    # P1 M4：outbox 启用时回调已入队由投递器负责，直发会造成重复投递
    try:
        from utils.delivery_outbox import outbox_enabled
        if outbox_enabled():
            return
    except Exception:
        pass
    def _fire():
        try:
            from utils.webhook_engine import _fire_single_webhook
            _fire_single_webhook(
                rule_id=f'batch-{batch_id}', rule_name='AI批任务完成回调',
                webhook_url=callback_url, secret=callback_secret or '',
                event_type='ai_batch_completed',
                payload={'event': 'ai_batch_completed', 'batchId': batch_id,
                        'status': status, 'total': total, 'done': done, 'failed': failed},
                timeout=30, retries=3,
            )
        except Exception:
            traceback.print_exc()
    threading.Thread(target=_fire, daemon=True).start()


# ---------------------------------------------------------------------------
# BatchWorker
# ---------------------------------------------------------------------------

class _SessionTimeout(Exception):
    """会话超时/停滞。区分几种情况给出可读的中文原因（而不是原始英文短语，那对
    管理员是噪音）：`stalled (no progress)` 是「STALL_TIMEOUT_SEC 内既无新文本
    也无工具在跑」的停滞检测；`tool stuck` 是「工具调用长时间无任何进展」的
    卡死检测（question 挂起、MCP 服务无响应等都落在这里）；其余情况是达到
    SESSION_TIMEOUT_SEC 硬上限。"""

    def __init__(self, seconds: int, reason: str = 'timeout',
                 diagnosis: dict | None = None):
        if reason == 'stalled (no progress)':
            msg = (f'AI 会话已 {seconds} 秒没有任何新进展（既无新文本输出，也没有工具调用在执行），'
                   f'可能是模型响应卡住、上游服务异常或网络问题，请重试该会话')
        elif reason == 'poll unreachable':
            msg = (f'连续 {seconds} 秒无法读取 AI 会话状态（OpenCode 接口不可达、网络异常'
                   f'或工作目录错位），已中断该回合，请重试该会话')
        elif reason == 'tool stuck':
            msg = (f'AI 会话的工具调用已持续 {seconds} 秒没有任何进展'
                   f'（可能是提问被挂起、工具或 MCP 服务卡死），已自动中断该回合，请重试该会话')
        elif reason == 'background wait':
            msg = (f'AI 会话的后台子代理已超过 {seconds} 秒没有收口'
                   f'（后台任务仍在运行，或完成后父会话还没回应），'
                   f'已中断该回合，请重试该会话')
        else:
            msg = (f'AI 会话执行时间超过 {seconds} 秒仍未完成，已达到系统设置的最长执行时间上限，'
                   f'请重试或联系管理员调整超时设置')
        super().__init__(msg)
        self.seconds = seconds
        self.reason = reason
        # 判定现场快照（_stall_diagnosis 构建）：触发瞬间最后一条消息的
        # finish/running_tool/工具 part 状态 + pending question/permission
        # 计数。事后区分「provider 真死 / 轮询看不见 / ask 挂起没被自动拒」
        # 的一手证据——error_message 只剩最后一次，事件才留逐次记录。
        self.diagnosis = diagnosis or {}


def _format_diagnosis(d: dict) -> str:
    """诊断 dict → 单行紧凑文本（error_message 尾部可读后缀）。全防御式：
    任何缺键/畸形都不抛——诊断是为失败路径服务的，不能再炸失败路径。"""
    try:
        tools = ','.join(f"{t.get('name')}:{t.get('status')}"
                         for t in (d.get('toolParts') or [])
                         if isinstance(t, dict))
        return (f"lastMsg={d.get('lastMsgId')} finish={d.get('finish')} "
                f"runningTool={d.get('runningTool')} tools=[{tools}] "
                f"stepActive={d.get('stepActive')} "
                f"emptyParts={d.get('emptyParts')} "
                f"pendingQ={d.get('pendingQuestions')} "
                f"pendingP={d.get('pendingPermissions')} "
                f"msgs={d.get('msgCount')}")
    except Exception:  # noqa: BLE001
        return ''


class _TurnFailed(Exception):
    """OpenCode 明确报告这一轮失败了（AssistantMessage.error）。

    与 _SessionTimeout 的区别是「知道原因」：OpenCode 的 OpenAPI 把 error 定义为
    ProviderAuthError / UnknownError / MessageOutputLengthError /
    MessageAbortedError / StructuredOutputError / ContextOverflowError / APIError
    七选一。这类消息通常没有文本片段、没有运行中的工具，而 `finish` 与
    `time.completed` 在规格里都不是必填、出错时一般也不带 —— 所以若不读 error，
    它在进度签名里就是「什么都没发生」，会一路拖到 STALL_TIMEOUT_SEC 才以
    `stalled (no progress)` 失败：把一个精确、可立即行动的原因，换成了一个通用且
    误导的超时（provider 密钥没配好时，整批子任务会全部呈现为这个症状）。
    """

    def __init__(self, error: dict):
        from utils.opencode_parts import format_opencode_error
        self.error = error or {}
        super().__init__(format_opencode_error(self.error))
        self.name = self.error.get('name') or 'UnknownError'


class _SessionCancelled(Exception):
    """协作式取消：调用方经 POST .../cancel 把 cancel_requested 置真，
    _await_finished 的轮询循环下一轮发现后主动 abort OpenCode 会话并提前退出，
    而不是继续等到完成或超时。跟 etl_scheduler.py 的 cancel_requested 检查是
    同一个模式，只是这里是在轮询循环内部检查，而不是逐步骤检查。"""

    def __init__(self):
        super().__init__('已被调用方取消')


class _LeaseLost(Exception):
    """子会话执行租约丢失（心跳续租 rowcount=0）：执行权已被接管/释放。
    本 worker 必须立刻停止该 child 的工作并**不做任何终态写回**——新 owner
    会接管收口；这里的迟到写回会被 fencing 拒绝（spec §6.2）。"""

    def __init__(self):
        super().__init__('执行租约已丢失（执行权被接管）')


class _BackgroundPending(Exception):
    """完成放行前的竞态信号：稳定窗确认时没有未收口后台 job，但
    _finish_with_guarantee 复查时又出现了（job 恰好在这几毫秒内启动/回注）。
    内部异常，由 _await_finished 捕获后继续轮询；绝不能当成完成或失败。"""

    def __init__(self):
        super().__init__('后台子代理尚未收口')


class _SessionPaused(Exception):
    """协作式暂停：与 _SessionCancelled 同一机制（pause_requested 置真 →
    轮询发现 → abort OpenCode → 提前退出），区别是落库为 'paused' 而非
    'cancelled'：暂停不占 failed 计数（不是失败），且批次整体显示已暂停，
    resume 可从原 OpenCode 会话续跑。"""

    def __init__(self):
        super().__init__('已被用户暂停')


MAX_SUBTASK_DEPTH = 5


def discover_subtasks(messages: list, known: dict, parent_depth: int,
                      parent_sid: str | None) -> dict:
    """扫描一批（同一个会话拉到的）原始 OpenCode 消息，找出其中携带的 subtask
    part、且还不在 `known` 里的子代理，返回新发现的
    {sessionID: {'depth', 'parent_id', 'agent', 'description'}}。不递归深入
    已知子代理自己的消息——调用方对每个已知子代理的消息列表各自再调一次本
    函数，`parent_depth`/`parent_sid` 传该子代理自己的 depth/id（顶层扫描
    传 depth=0, parent_sid=None）。

    子代理的真实 sessionID 不在 SubtaskPart.sessionID（那是 PartBase 的标准
    "所属会话"字段，等于父/根会话自己），而在同一消息里配套产出的
    tool:'task' part 的 state.metadata.sessionId——按出现顺序与 subtask part
    一一配对。"""
    found = {}
    for m in (messages or []):
        parts = m.get('parts') or []
        task_tools = []
        subtask_parts = []
        for p in parts:
            if p.get('type') == 'tool' and p.get('tool') == 'task':
                sid = ((p.get('state') or {}).get('metadata') or {}).get('sessionId')
                if sid:
                    task_tools.append((sid, p))
            elif p.get('type') == 'subtask':
                subtask_parts.append(p)
        # subtask part 按出现顺序与 tool:'task' 一一配对（/command 路径两者并存）；
        # 配不上对的 tool:'task'（自然语言委托，只有 tool part）单独发现。
        paired = 0
        for i, sp in enumerate(subtask_parts):
            if i >= len(task_tools):
                break
            paired += 1
            sid, _tp = task_tools[i]
            if sid in known or sid in found:
                continue
            if parent_depth + 1 > MAX_SUBTASK_DEPTH:
                continue
            found[sid] = {'depth': parent_depth + 1, 'parent_id': parent_sid,
                          'agent': sp.get('agent'), 'description': sp.get('description'),
                          '_parent_session_id': sp.get('sessionID'),
                          '_part_id': sp.get('id')}
        for sid, tp in task_tools[paired:]:
            if sid in known or sid in found:
                continue
            if parent_depth + 1 > MAX_SUBTASK_DEPTH:
                continue
            inp = ((tp.get('state') or {}).get('input') or {})
            found[sid] = {'depth': parent_depth + 1, 'parent_id': parent_sid,
                          'agent': inp.get('subagent_type'),
                          'description': inp.get('description'),
                          '_parent_session_id': m.get('info', {}).get('sessionID'),
                          '_part_id': tp.get('id')}
    return found


def subtask_status_from_messages(messages: list) -> tuple[str, str | None]:
    """从子代理自己的原始消息列表判定当前状态：('failed', 原因) / ('completed', None)
    / ('running', None)。跟批任务顶层的完成/报错判定同源（复用
    opencode_parts.format_opencode_error），不是另起一套。"""
    from utils.opencode_parts import format_opencode_error
    for m in reversed(messages or []):
        info = m.get('info') or {}
        if info.get('role') != 'assistant':
            continue
        if info.get('error'):
            return 'failed', format_opencode_error(info['error'])
        finish = info.get('finish')
        completed = (info.get('time') or {}).get('completed')
        if completed and finish not in (None, '', 'tool-calls', 'tool_use'):
            return 'completed', None
        return 'running', None
    return 'running', None


def _background_job_state(raw) -> dict:
    """从根会话原始消息识别后台 task job 的收口状态。

    OpenCode 1.19.3 的 background task 有两个可观测事实：
    1. assistant tool part 的 ``state.metadata`` 带 ``background: true`` 与
       ``jobId``/``sessionId``（1.19.3 二者同值，保守两键都认）；
    2. job 终结时父会话收到一条合成 user 消息
       ``<task id="..." state="completed|error">...</task>``。

    返回 ``{'jobs': {...}, 'pending': {job: child_sid}, 'awaiting_reply': bool}``。
    ``awaiting_reply`` = 最后一条终态回注出现在最后一条 assistant 之后
    （父会话还没回应，不能算收口）。纯函数、无 IO；只在开关开启时被调用
    （完成门/对账/持久化短路），关闭时零影响。
    """
    jobs: dict = {}
    for idx, m in enumerate(raw or []):
        for p in (m.get('parts') or m.get('content') or []):
            if p.get('tool') != 'task':
                continue
            meta = (p.get('state') or {}).get('metadata') or {}
            if not meta.get('background'):
                continue
            child = str(meta.get('sessionId') or '')
            job = str(meta.get('jobId') or child or '')
            if not job:
                continue
            info = jobs.setdefault(job, {
                'job': job, 'child_sid': child, 'instances': []})
            if child:
                info['child_sid'] = child
            # 每次 task 调用是一条独立实例：复用同一 task_id 续跑/追加时，
            # 只有发生在它**之后**、且 summary 描述匹配的终态回注才能关闭它。
            # 旧回注可能**晚于**新实例到达（真实案例：父会话在 B prep 回注
            # 之前就用同一 task_id 起了 B continue，随后 B prep 的回注才到），
            # 只看 id+顺序会把新 job 误判成已完成；description 是区分同一
            # session 上多次 job 的唯一稳定标识。
            inp = (p.get('state') or {}).get('input') or {}
            info['instances'].append({
                'start_idx': idx,
                'state': 'running',
                'description': str(inp.get('description') or ''),
            })
    if not jobs:
        return {'jobs': {}, 'pending': {}, 'awaiting_reply': False}
    id_to_job: dict = {}
    for job, info in jobs.items():
        id_to_job[job] = job
        if info['child_sid']:
            id_to_job.setdefault(info['child_sid'], job)
    last_terminal_idx = -1
    last_assistant_idx = -1
    for idx, m in enumerate(raw or []):
        info = m.get('info') or {}
        role = info.get('role')
        if role == 'assistant':
            last_assistant_idx = idx
            continue
        if role != 'user':
            continue
        text = ''.join(
            str(p.get('text') or '')
            for p in (m.get('parts') or m.get('content') or [])
            if p.get('type') == 'text')
        sum_match = _BG_TASK_SUMMARY_RE.search(text)
        inj_desc = (sum_match.group(1) or '').strip() if sum_match else ''
        for job_id, state in _BG_TASK_TAG_RE.findall(text):
            job = id_to_job.get(job_id)
            if not job:
                continue
            if state == 'running':
                continue
            for inst in jobs[job]['instances']:
                if inst['start_idx'] >= idx:
                    continue
                # 描述可用时按描述精确归属；任一侧为空则退回 id+顺序
                # （兼容没有 summary 的旧 envelope/测试 fixture）。
                if inj_desc and inst.get('description') \
                        and inst['description'] != inj_desc:
                    continue
                inst['state'] = state or 'completed'
            last_terminal_idx = idx
    for info in jobs.values():
        running = any(i['state'] == 'running' for i in info['instances'])
        info['state'] = 'running' if running else (
            info['instances'][-1]['state'] if info['instances'] else 'completed')
    pending = {job: info['child_sid'] for job, info in jobs.items()
               if info['state'] == 'running'}
    return {'jobs': jobs, 'pending': pending,
            'awaiting_reply': last_terminal_idx > last_assistant_idx}


# `<task id="ses_..." state="completed">` —— OpenCode 的合成回注 envelope。
# 属性顺序固定，但用宽松匹配防未来小版本换序。
_BG_TASK_TAG_RE = re.compile(
    r'<task\b[^>]*\bid="([^"]+)"[^>]*\bstate="([^"]+)"')

# `<summary>Background task completed: B prep</summary>` —— 回注里的 description。
# 同一子会话可能被 task_id 复用多次，id 相同而 description 不同；这是把回注
# 归属到具体 job 实例的稳定标识。
_BG_TASK_SUMMARY_RE = re.compile(
    r'Background task (?:completed|failed):\s*(.*?)\s*</summary>', re.S)


def _has_background_marker(msgs) -> bool:
    """facade list_messages 形状里是否出现过后台 task（完成门的启用判据）。

    纯内存扫描：没有 background 标记的批 child 不会为完成门多付任何 REST。"""
    for m in msgs or []:
        for p in (m.get('content') or []):
            if p.get('type') == 'tool_use' and p.get('background'):
                return True
    return False


def _raw_has_open_delegation(raw, include_background: bool = False) -> bool:
    """根会话快照里是否存在未终态的 task part（=委派正在执行）。

    快照短路的豁免开关：委派执行期根会话静止（sig 恒等），但子代理树在
    持续产出消息——此时必须照常全量拉取，否则子代理内容无实时性。

    ``include_background``（平台开关开启时传 True）：后台 task 的 tool part
    一返回就是 completed，但 job 仍在跑/还没被父会话回应，同样算"开放"。
    """
    for m in raw or []:
        for p in (m.get('parts') or []):
            if p.get('tool') == 'task':
                if (p.get('state') or {}).get('status') not in ('completed', 'error'):
                    return True
    if include_background:
        bg = _background_job_state(raw)
        if bg['pending'] or bg['awaiting_reply']:
            return True
    return False


def gate_participates(gate: dict, applicable: int) -> bool:
    """门禁判定信号（H3，单一事实来源——引擎与测试共用，10 号 §7-2）。

    任一生效信号 > 0 即参与判定：evaluated（实际核对了的期望条数）、
    applicable（批级登记条数）、expected（已登记但无法核对的条数，入口 D
    补挂/账本不健康场景）。三者皆 0 才允许 skipped 放行。"""
    evaluated = len(gate.get('results') or [])
    expected = (gate.get('expected') or 0)
    return evaluated > 0 or applicable > 0 or expected > 0


def _require_fencing(token):
    """M6（10 号 §3.3）：终态写包装方法必须显式携带 fencing token——
    worker 传 claim 捕获值，对账/重定向等权威路径传决策查询刚读出的
    当前值。未传即 TypeError（fail-fast），杜绝"未传=免检"回归。"""
    if token is None:
        raise TypeError(
            "fencing_token is required for terminal writes (M6): "
            "pass the claimed token or the freshly-read current value")


class BatchWorker:
    # 租约 key 可注入（测试隔离/多部署共存）；生产默认 'batch'
    LEASE_KEY = os.getenv('AI_BATCH_LEASE_KEY', 'batch')
    POLL_INTERVAL_SEC = 2
    # P3-C1（PG LISTEN/NOTIFY 替代纯轮询）：子会话入队（status→pending）时
    # 迁移 2026_09_26_batch_notify_trigger.py 的触发器 pg_notify 本频道，
    # dispatcher 的专用 LISTEN 连接 select 到可读即唤醒 claim——入队到
    # claim 从「等下一轮 2s poll」变成事件驱动。断线自动重连
    # （LISTEN_RECONNECT_SEC 退避），重连窗口内仍走 _wake.wait 轮询兜底。
    LISTEN_CHANNEL = 'batch_claim_ready'
    LISTEN_RECONNECT_SEC = 5.0
    # LISTEN 健在时 select 的等待切片上限：通知即时唤醒；切片上限同时保证
    # 外部 notify() 置位的 _wake 最多一个切片内被看到（不差于原 2s poll）。
    LISTEN_SLICE_SEC = 2.0
    # Hard per-child cap. Default 0 = NO cap: a batch child runs as long as it
    # keeps making progress (legit long tasks / subagent delegations shouldn't be
    # killed by an arbitrary clock). Override with AI_BATCH_SESSION_TIMEOUT_SEC.
    SESSION_TIMEOUT_SEC = int(os.getenv('AI_BATCH_SESSION_TIMEOUT_SEC', '0'))
    # Persist the conversation at most this often off the REST poll, so a running
    # batch child can be viewed live without flooding the DB.
    PROGRESS_PERSIST_SEC = 2.5
    # The real safety net (kept even with no hard cap): if the turn produces NO
    # new output AND nothing is in flight for this long, it's a half-open/frozen
    # turn — fail it. Tool/subagent activity counts as progress (see
    # _progress_signature / the active_tool reset in _await_finished), so a
    # working turn never trips this; only a genuinely dead one does.
    STALL_TIMEOUT_SEC = 180
    # 思考盲区阈值（2026-11-04 生产误报）：OpenCode 对 reasoning 不做流式
    # 落盘——实测 11429 字符的思考 part 存活 67.9s 期间 REST 全接口零增量
    # （part/message/session 的 updated 全部冻结在思考结束时刻）。单次思考
    # 超过 STALL_TIMEOUT_SEC 的活回合会被误判 stalled 并 abort。判定为
    # 「思考盲区」（step 进行中，或最后一条消息无任何实质 part 且未终结，
    # 见 _thinking_blindspot）的冻结改用本阈值——盲区与 provider 真死在
    # 轮询视角不可区分，只能拉长不能免除。0 = 禁用分层（一律 STALL 阈值）。
    THINKING_STALL_TIMEOUT_SEC = int(os.getenv('AI_BATCH_THINKING_STALL_SEC', '600'))
    # Tool-stuck watchdog: a tool call whose (name, status, output) signature
    # stays frozen this long is hung — question 挂起、MCP 服务无响应、bash 死循环
    # 都会被它接住（running tool 会让上面的 STALL 永远不触发，没有这道闸一个
    # 卡死的工具调用就能把子任务挂到天荒地老）。子代理委托（task 工具）不受
    # 此限：只要子代理自己的消息还在推进，看门狗就一直顺延 —— 见
    # _subagent_progressing。0 = 关闭（不建议）。
    TOOL_STALL_TIMEOUT_SEC = int(os.getenv('AI_BATCH_TOOL_STALL_SEC', '900'))
    # 子代理作保探针（_children_progressing）的连续失败预算：读子代理消息
    # 连续失败超过这个次数就不再作保（顺延会退化成永活，看门狗失效）；
    # 瞬时抖动（≤ 此值）仍按「查不到 ≠ 死了」豁免。
    CHILD_PROBE_ERROR_BUDGET = 3
    # 自动重试预算（批任务无人值守的"失败不终局"）：可重试类失败（停滞/
    # 工具卡死/网络异常）把子任务重新排队，预算用尽才落 failed。0 = 关闭。
    MAX_AUTO_RETRY = int(os.getenv('AI_BATCH_MAX_AUTO_RETRY', '2'))
    # 完成保证（2026-11-03 生产分叉修复：子会话还在跑、状态已 completed）：
    # finished 判定须连续 N 个轮询成立且 assistant 消息 id 集合不变才放行
    # （tool-calls 裁决间隙 / autocontinue 与「回合真结束」的单点快照不可
    # 区分）。1 = 回退旧的单点判定语义。
    FINISH_CONFIRM_POLLS = max(1, int(os.getenv('AI_BATCH_FINISH_CONFIRM_POLLS', '2') or 2))
    # 后台子代理（OC 1.19.3 实验能力，全局开关）：父回合结束但后台 job 未收口
    # 时，完成门最多再等这么久；超时 abort 父会话 + pending 子会话，走可重试
    # 失败。对账器用 LOST_SEC 判定「无进展的后台 job 已丢失」（serve 重启即丢）。
    BACKGROUND_WAIT_TIMEOUT_SEC = AI_BATCH_BACKGROUND_WAIT_SEC
    BACKGROUND_LOST_SEC = AI_BATCH_BACKGROUND_LOST_SEC
    # 放行后 best-effort abort 主会话与在跑的 task 子代理再返回——回合真
    # 结束时为幂等 no-op，判定过早时杀死 zombie。不变式「completed ⟹ OC
    # 回合已终结」由它硬保证。0 = 回退旧行为（不 abort）。
    ABORT_ON_FINISH = os.getenv('AI_BATCH_ABORT_ON_FINISH', '1') != '0'
    # _TurnFailed.name 白名单：只有这些 provider 错误值得重试。
    # ProviderAuthError（密钥错，重试必然再炸）、MessageAbortedError（用户
    # 主动中断）、ContextOverflowError（上下文超限，续跑只会更大）不在列。
    RETRYABLE_TURN_FAILED = {'APIError', 'UnknownError',
                             'MessageOutputLengthError', 'StructuredOutputError'}
    # 自动续跑时注入的提示词：与 resume 同语义——从原会话上下文继续。
    # 带原因版由 _auto_retry_prompt 组合（对齐 _maybe_gate_retry 的定向修复
    # 范式）——原因不随重试丢失是 2026-11-03 取证缺口修复的三渠道之一。
    AUTO_RETRY_PROMPT_TAIL = (
        '请先查看工作区现状与已有对话上下文，从中断处继续完成原任务；'
        '已完成的部分不要重做，最终给出完整结果。')
    AUTO_RETRY_CONTINUE_PROMPT = (
        '上一轮执行因异常中断（系统已自动重试）。' + AUTO_RETRY_PROMPT_TAIL)
    # How often (seconds) the poll loop checks for & auto-rejects pending
    # question-tool requests. OpenCode parks the turn on an unanswered question
    # indefinitely; the reject resolves the tool call and the model continues.
    QUESTION_CHECK_INTERVAL = 10

    def __init__(self):
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._executor = ThreadPoolExecutor(
            max_workers=self._resolve_max_concurrent())
        self._running_session_ids: set = set()
        # 动作账本健康标记(设计 §5.1):_persist_conversation 每次落账后更新,
        # 门禁核对据此区分 failed 与 inconclusive;核对后清除。
        self._ledger_health: dict = {}
        # 委派级门禁（2026-09-30）：定向 verifier 组在名单内子代理全部终态时
        # 提前判定——failed 且批未开 gate_retry → 置 cancel_requested 立即停止；
        # 开启 → 暂存 verdict 交终态合并（gate_retry 定向修复仍生效）。
        # _deleg_gate_done: (session_id, subtask_id) -> True（已核对，防重复）；
        # _deleg_gate_results: session_id -> [verdict rows]；_gate_checking:
        # 判官同步核对期间豁免 tool-stuck 看门狗（核对会暂停轮询线程）。
        # 快照短路（批满负载优化）：session_id -> 最近一次持久化的消息签名
        self._persist_sig: dict = {}
        # 委派豁免（2026-10-12）：session_id -> 上次快照是否含未终态 task
        # part（=委派执行中）。委派期根静止、sig 恒等，但子代理树在持续
        # 产出——此标记为真时不短路（否则子代理消息直到委派完成才一次性
        # 落库，气泡无实时内容，生产实测）。
        self._persist_open_delegation: dict = {}
        self._deleg_gate_done: dict = {}
        self._deleg_gate_results: dict = {}
        self._gate_checking: set = set()
        self._lock = threading.Lock()
        self._dispatcher: threading.Thread | None = None
        # F9：重排前的旧 attempt id（session_id -> attempt_id），下一次
        # create_attempt 以 parent_attempt_id 串链。跨重启由
        # _consume_parent_attempt 查库兜底（最新 recovering + 白名单）。
        self._parent_attempt: dict = {}
        # P0 单实例租约（spec §5.3）：持lease才跑 dispatcher 与 _restart_audit。
        self._lease_owner: str | None = None
        self._holds_lease = False
        # F3（pending-flip 修复）：每次执行的子会话租约心跳句柄
        # （session_id -> stop Event）。心跳独立线程续租，覆盖 dispatch 前的
        # 冷目录 create_session、子代理收敛等待、门禁核对等非轮询阶段；
        # _run_one 的 finally 统一停止（含测试直呼 _run_one 的路径）。
        self._heartbeats: dict = {}
        # F5：缓重排计时器（session_id -> 首次判飞行中的时刻）。对账器每轮
        # 末清掉已离开 stale 集的键，防无界增长。
        self._recover_defer_since: dict = {}
        # F5 二次确认（2026-11-03）：步骤边界/空快照的「模糊态」跟踪
        # （session_id -> {'sig', 'since'}）。同一签名稳定超过
        # RECOVER_AMBIGUOUS_STABLE_SEC 才判空闲，避免单次采样把活回合重排。
        self._recover_ambiguous: dict = {}
        # 后台子代理（全局开关）：启动时取一次判据；改 .env 需重启后端让
        # worker 重新读取。关闭时所有新增分支都不进入，行为与历史版本一致。
        self._background_enabled = bool(background_subagents_active())
        # 对账器后台 job 活体探针（session_id -> {'sig', 'since'}）：父回合
        # idle、后台 job 在跑时，按父+子会话的消息签名判断是否仍有进展；行
        # 离开 stale 集时清理。
        self._background_probe: dict = {}
        self._lease_thread: threading.Thread | None = None
        # 租约被占时的后台重试（快速重启的 TTL 窗口内不永久放弃 dispatcher）
        self._acquire_retry_thread: threading.Thread | None = None
        # 租约 key 可注入（测试隔离/多部署共存）；生产默认 'batch'
        self._lease_key = self.LEASE_KEY
        # P3-C1：专用 LISTEN 连接（独立直连，不占 ThreadedConnectionPool
        # 名额）。None = 未连接/不可用（轮询兜底接管）；_listen_next_try 是
        # 断线重连的退避计时器（monotonic 秒）。
        self._listen_conn = None
        self._listen_next_try = 0.0
        self._listen_lock = threading.Lock()

    @staticmethod
    def _resolve_max_concurrent() -> int:
        """执行并行度：跟随 AI_BATCH_CONCURRENCY，与 _effective_concurrency
        的认领上限同源。2026-10-05 S2 能力压测发现：原硬编码类属性 3 使 env
        只放大认领数、执行并行度恒 3——「并发终态窗」物理不成立，容量阶梯
        各级"无拐点"亦由此而来。env 缺省仍为 3（未配置环境行为不变）。"""
        try:
            return max(1, int(os.getenv('AI_BATCH_CONCURRENCY', '3')))
        except ValueError:
            return 3

    # --- lifecycle ---

    # 抢占失败后的重试间隔（旧实例 lease 过期即自动接管）
    ACQUIRE_RETRY_SEC = float(os.getenv('AI_BATCH_LEASE_RETRY_SEC', '5'))
    LEASE_KEY = os.getenv('AI_BATCH_LEASE_KEY', 'batch')

    def start(self):
        if self._dispatcher and self._dispatcher.is_alive():
            return
        # P0 单实例保护（spec §5.3）：抢占不到租约就不启动 dispatcher——
        # 多进程部署（gunicorn 多 worker 等）只有一个实例真正执行批任务。
        from utils import execution_lease
        self._lease_owner = execution_lease.owner_id()
        acquired, _token = execution_lease.acquire(self._lease_key, self._lease_owner,
                                                   lease_kind='dispatcher')
        if not acquired:
            # 运维关键：快速重启（上一个实例的 lease 尚在 TTL 内）不能永久
            # 放弃 dispatcher——进入后台重试，旧租约一过期即自动接管。
            logger.warning(
                'batch worker lease NOT acquired; retrying every %ss until '
                'the lease becomes available', self.ACQUIRE_RETRY_SEC)
            self._holds_lease = False
            self._acquire_retry_thread = threading.Thread(
                target=self._acquire_retry_loop, daemon=True,
                name='batch-worker-lease-retry')
            self._acquire_retry_thread.start()
            return
        self._start_with_lease()

    def _acquire_retry_loop(self):
        from utils import execution_lease
        while not self._stop.is_set():
            if self._stop.wait(self.ACQUIRE_RETRY_SEC):
                return
            ok, _token = execution_lease.acquire(self._lease_key, self._lease_owner,
                                                     lease_kind='dispatcher')
            if not ok:
                continue
            logger.info('batch worker lease acquired after retry; '
                        'starting dispatcher')
            self._holds_lease = True
            # H8：不再无条件重放（旧实现 running→pending + 重发原始 prompt，
            # 重做已产生的外部副作用）。遗留 running 行由恢复决策表接管：
            # _reconcile_stale_running 按 lease/checkpoint/oc 会话状态分流。
            self._dispatcher = threading.Thread(
                target=self._dispatcher_loop, daemon=True, name='batch-worker')
            self._dispatcher.start()
            self._lease_thread = threading.Thread(
                target=self._lease_loop, daemon=True, name='batch-worker-lease')
            self._lease_thread.start()
            return

    def _start_with_lease(self):
        self._holds_lease = True
        # H8：同上，重启后遗留 running 行交给 _reconcile_stale_running 决策
        # （lease 未过期等待 / 404 失败 / unknown effect → needs_review /
        # 会话活着 → 原地续跑），不做无条件重放。
        self._dispatcher = threading.Thread(
            target=self._dispatcher_loop, daemon=True, name='batch-worker')
        self._dispatcher.start()
        self._lease_thread = threading.Thread(
            target=self._lease_loop, daemon=True, name='batch-worker-lease')
        self._lease_thread.start()

    def _lease_loop(self):
        """租约心跳：续租失败连续超过 3 次（租约丢失或 DB 持续不可用）时
        停止本实例的 dispatcher——宁可整实例让位，不可与接管者双跑。"""
        from utils import execution_lease
        misses = 0
        while not self._stop.is_set():
            if self._stop.wait(execution_lease.DEFAULT_HEARTBEAT_SEC):
                break
            if execution_lease.heartbeat(self._lease_key, self._lease_owner):
                misses = 0
            else:
                misses += 1
                logger.warning('batch worker lease heartbeat missed (%d/3)',
                               misses)
                if misses >= 3:
                    logger.error('batch worker lease LOST; stopping dispatcher')
                    self._stop.set()
                    self._wake.set()
                    break

    def stop(self, *, wait: bool = True, timeout: float = 5.0):
        """Stop the dispatcher and (optionally) wait for it + the executor.

        Without `wait`, the dispatcher receives the stop signal but its daemon
        thread may still be inside a DB poll cycle when this returns — that
        leaks into subsequent tests under pytest because the next claim picks
        up rows the next test just seeded. Default to waiting so tests behave.
        """
        self._stop.set()
        self._wake.set()
        self._listen_close()  # P3-C1：先关 LISTEN 连接再 join dispatcher
        if not wait:
            return
        if self._dispatcher and self._dispatcher.is_alive():
            self._dispatcher.join(timeout=timeout)
        # cancel_futures so pending submissions don't keep the threadpool alive
        self._executor.shutdown(wait=True, cancel_futures=True)
        # Allow a follow-on start() to spin up a fresh executor.
        self._executor = ThreadPoolExecutor(
            max_workers=self._resolve_max_concurrent())
        if self._acquire_retry_thread and self._acquire_retry_thread.is_alive():
            self._acquire_retry_thread.join(timeout=2)
        if self._holds_lease:
            from utils import execution_lease
            execution_lease.release(self._lease_key, self._lease_owner)
            self._holds_lease = False

    def notify(self):
        self._wake.set()

    # --- dispatcher ---

    # 运行中对账器节流：每分钟最多跑一轮（与 dispatcher 同线程，无竞态）。
    RECONCILE_INTERVAL_SEC = float(os.getenv('AI_BATCH_RECONCILE_SEC', '60'))
    # F5：对账器缓重排兜底上限（秒）。worker 死后没有 STALL 看门狗盯着
    # OC 回合，「看似活着」的永久悬挂由这个上限顶替——超时后照常重排。
    RECOVER_DEFER_MAX_SEC = float(
        os.getenv('AI_BATCH_RECOVER_DEFER_MAX_SEC', '1800'))
    # F5 二次确认（2026-11-03）：最新 assistant 消息以 continuation finish
    # （tool-calls/tool_use）收尾、且工具已落地时，单次采样分不清「步骤间隙
    # （下一步马上来）」和「回合真的结束」（question 被自动拒绝时 OpenCode
    # 直接把消息完结、finish 却留在 tool-calls）。这类模糊态（含「REST 返回
    # 空快照但库里已有消息」）要求签名在窗口内纹丝不动才判空闲；否则缓重排。
    # 0/负数 = 关闭二次确认（退化为旧的单次采样语义）。
    RECOVER_AMBIGUOUS_STABLE_SEC = float(
        os.getenv('AI_BATCH_RECOVER_AMBIGUOUS_SEC', '60'))

    # --- PG LISTEN/NOTIFY（P3-C1）---

    def _listen_connect(self):
        """建立（或重连）专用 LISTEN 连接。

        独立 psycopg2 直连——不经过 db.get_db 的 ThreadedConnectionPool，
        不占池名额（连接池连接被归还后不能保证留在本线程，NOTIFY 需要一条
        专属于 listener 的长连接）。autocommit=True 让 LISTEN 立即生效。
        失败只记录并按退避计时器顺延重试，绝不抛出——dispatcher 始终有
        POLL_INTERVAL/_wake.wait 轮询兜底。"""
        with self._listen_lock:
            if self._stop.is_set():
                return
            if self._listen_conn is not None and not self._listen_conn.closed:
                return
            if time.monotonic() < self._listen_next_try:
                return  # 断线退避窗口内：不再尝试，兜底轮询接管
            try:
                import psycopg2
                from config import DB_CONFIG
                conn = psycopg2.connect(connect_timeout=5, **DB_CONFIG)
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(f'LISTEN {self.LISTEN_CHANNEL}')
                self._listen_conn = conn
                logger.info('batch dispatcher LISTEN %s ready',
                            self.LISTEN_CHANNEL)
            except Exception:
                logger.warning('batch dispatcher LISTEN connect failed; '
                               'poll fallback stays active', exc_info=True)
                self._listen_conn = None
                self._listen_next_try = (time.monotonic()
                                         + self.LISTEN_RECONNECT_SEC)

    def _listen_close(self):
        """关闭 LISTEN 连接（stop() 跨线程调用安全，best-effort）。"""
        with self._listen_lock:
            conn, self._listen_conn = self._listen_conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _listen_mark_down(self):
        """LISTEN 连接异常后统一收口：关闭连接 + 启动重连退避计时器。"""
        self._listen_close()
        with self._listen_lock:
            self._listen_next_try = (time.monotonic()
                                     + self.LISTEN_RECONNECT_SEC)

    def _wait_for_wake(self, timeout: float) -> None:
        """dispatcher 的等待原语（替代裸 self._wake.wait(timeout)）。

        LISTEN 健在：select 在通知 socket 上等——pg_notify 即时唤醒
        （收到 → conn.poll() 消费 + _wake.set() 立即返回）。select 按
        LISTEN_SLICE_SEC 切片，保证外部 notify() 置位的 _wake 最多一个
        切片内被看到（不差于原 2s poll 的响应口径）。

        LISTEN 不可用（未连上/断线退避窗口内）：退回既有
        self._wake.wait(timeout) 轮询兜底——LISTEN 失败时行为与改造前
        完全一致，不会因 NOTIFY 通道问题影响派发。"""
        deadline = time.monotonic() + timeout
        while not self._stop.is_set():
            if self._wake.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            conn = self._listen_conn
            if conn is None or conn.closed:
                self._listen_connect()
                conn = self._listen_conn
            slice_sec = min(remaining, self.LISTEN_SLICE_SEC)
            if conn is None or conn.closed:
                # 兜底：无可用 LISTEN 连接（连接中失败/退避窗口内）
                self._wake.wait(slice_sec)
                continue
            try:
                r, _w, _x = select.select([conn.fileno()], [], [], slice_sec)
            except Exception:
                # fd 已被 stop() 关闭 / 连接被内核判死：转入重连退避，
                # 本切片按 Event 兜底等待（与改造前等价）
                logger.warning('batch LISTEN connection lost; '
                               'reconnecting with backoff', exc_info=True)
                self._listen_mark_down()
                self._wake.wait(slice_sec)
                continue
            if r:
                try:
                    conn.poll()  # 消费通知，连接回到可 select 状态
                    self._wake.set()
                    return
                except Exception:
                    logger.warning('batch LISTEN poll failed; '
                                   'reconnecting with backoff', exc_info=True)
                    self._listen_mark_down()
                    continue

    def _dispatcher_loop(self):
        logger.info('batch dispatcher started')
        last_reconcile = 0.0
        try:
            # P3-C1：dispatcher 启动即尝试建立 LISTEN 连接（失败不阻断，
            # _wait_for_wake 内按退避计时器自动重试 + 轮询兜底）。
            self._listen_connect()
            while not self._stop.is_set():
                self._wait_for_wake(10)
                self._wake.clear()
                if self._stop.is_set():
                    break
                now = time.time()
                if now - last_reconcile >= self.RECONCILE_INTERVAL_SEC:
                    last_reconcile = now
                    # 对账器在 claim 之前跑（同线程），避开 claim→入账窗口
                    try:
                        self._reconcile_stale_running()
                    except Exception:
                        logger.exception('batch reconcile failed; will retry')
                if not self._dispatch_tick():
                    # The tick hit an error (DB hiccup, pool exhaustion). Back off
                    # briefly to avoid hot-looping, but KEEP the loop alive.
                    self._stop.wait(self.POLL_INTERVAL_SEC)
        finally:
            # Normally only reached via stop(). If it's ever reached otherwise,
            # this log turns a silent dead worker — the cause of "批任务一直待运行"
            # — into something diagnosable.
            logger.info('batch dispatcher exited (stop=%s)', self._stop.is_set())
            self._listen_close()  # P3-C1：dispatcher 退出即释放 LISTEN 连接
            if self._holds_lease:
                from utils import execution_lease
                execution_lease.release(self._lease_key, self._lease_owner)
                self._holds_lease = False

    def _effective_concurrency(self) -> int:
        """P2-B1：并发度优先级 ai_settings.batch_max_concurrent > env AI_BATCH_CONCURRENCY > 3。"""
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT batch_max_concurrent FROM ai_settings LIMIT 1")
                    row = cur.fetchone()
                    if row and row[0]:
                        return max(1, int(row[0]))
        except Exception:
            pass
        return max(1, int(os.getenv('AI_BATCH_CONCURRENCY', '3')))

    def _dispatch_tick(self) -> bool:
        """Run one claim+submit cycle. Returns True normally, False if an
        exception was caught.

        NEVER raises: a transient failure here (a DB hiccup, connection-pool
        exhaustion) must not propagate out of _dispatcher_loop and kill the
        worker thread — that would leave every future batch hanging in 'pending'
        forever with no error and no recovery until Flask restarts."""
        try:
            self._cancel_pending_requests()
            with self._lock:
                # P2-B1：并发度可配——ai_settings.batch_max_concurrent >
                # env AI_BATCH_CONCURRENCY > 类属性默认 3。
                free = self._effective_concurrency() - len(self._running_session_ids)
            if free <= 0:
                return True
            pending = self._claim_pending_sessions(limit=free)
            for s in pending:
                with self._lock:
                    self._running_session_ids.add(s['id'])
                self._executor.submit(self._safe_run_one, s)
            return True
        except Exception:
            logger.exception('batch dispatcher tick failed; will retry')
            return False

    def _safe_run_one(self, session_row):
        try:
            self._run_one(session_row)
        except Exception:
            traceback.print_exc()
        finally:
            # F3 兜底：_run_one 大 try 之前（工作区准备/会话创建段）抛异常时
            # 不经过其 finally——心跳线程必须在此再停一次（pop 幂等）。
            _hb_stop = self._heartbeats.pop(session_row['id'], None)
            if _hb_stop is not None:
                _hb_stop.set()
            with self._lock:
                self._running_session_ids.discard(session_row['id'])
            self.notify()  # let the dispatcher start the next queued one

    # --- DB primitives ---

    def _claim_pending_sessions(self, limit: int) -> list:
        if limit <= 0:
            return []
        # 缺口补齐 5（P1 §9.2）：batch 级 max_concurrency——达到上限的批次
        # 本轮不认领（留 pending）
        try:
            from utils.execution_budget import concurrency_blocked_batches
            self._blocked_batches = concurrency_blocked_batches()
        except Exception:
            self._blocked_batches = set()
        with get_db() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "WITH picked AS ( "
                    "  SELECT id FROM ai_chat_sessions "
                    "   WHERE status = 'pending' "
                    "     AND deleted_at IS NULL "
                    "     AND (batch_id IS NOT NULL OR api_key_id IS NOT NULL "
                    "          OR orchestration_run_id IS NOT NULL) "
                    "     AND (batch_id IS NULL OR batch_id::text NOT IN "
                    "          %(blocked)s) "
                    "     AND NOT EXISTS ( "
                    "       SELECT 1 FROM ai_execution_budgets b "
                    "        WHERE b.scope_type = 'batch' AND b.scope_id = ai_chat_sessions.batch_id "
                    "          AND b.enabled AND b.on_exceed IN ('drain','abort') "
                    "          AND ( "
                    "            (SELECT COALESCE(SUM(tokens_input + tokens_output), 0) "
                    "               FROM ai_execution_usage WHERE batch_id = b.scope_id) >= b.max_tokens "
                    "          OR (SELECT COALESCE(SUM(cost), 0) "
                    "               FROM ai_execution_usage WHERE batch_id = b.scope_id) >= b.max_cost "
                    "          )) "
                    "   ORDER BY created_at, batch_seq "
                    "   FOR UPDATE SKIP LOCKED LIMIT %(limit)s "
                    ") "
                    "UPDATE ai_chat_sessions s "
                    "   SET status = 'running', "
                    "       lease_owner = %(owner)s, "
                    "       lease_until = NOW() + (%(ttl)s || ' seconds')::interval, "
                    "       heartbeat_at = NOW(), "
                    "       fencing_token = s.fencing_token + 1 "
                    "FROM picked WHERE s.id = picked.id "
                    "RETURNING s.*",
                    {'limit': limit, 'owner': self._lease_owner or 'inline',
                     'blocked': tuple(self._blocked_batches or ('__none__',)),
                     'ttl': str(execution_lease_ttl())},
                )
                rows = [dict(r) for r in cur.fetchall()]
                # 启动耗时观测（batch boot 系列）：claim 时刻 - 会话创建时刻
                # = 排队时长（并发槽满/预算封锁时子会话静默 pending，这是
                # 「批创建后页面长时间无动静」的第一嫌疑，先把它显形）。
                for r in rows:
                    _created = r.get('created_at')
                    if _created is not None:
                        try:
                            from datetime import datetime, timezone
                            _waited = (datetime.now(timezone.utc)
                                       - _created).total_seconds()
                            logger.info(
                                'batch boot sid=%s step=queue waited=%ds '
                                'seq=%s batch=%s', r['id'], int(_waited),
                                r.get('batch_seq'), r.get('batch_id'))
                        except Exception:
                            pass
                # P0 ownership（spec §4.1/§5.1）：claim 即开 turn——先关掉该
                # 会话残留的 active turn（崩溃遗留），再插入本轮 turn 并绑到
                # active_turn_id。部分唯一索引 uniq_ai_chat_turns_active 保证
                # 任一子会话同时最多一个 active turn（数据库级）。
                for r in rows:
                    cur.execute(
                        "UPDATE ai_chat_turns SET status = 'cancelled', "
                        "  error_code = 'SUPERSEDED', finished_at = NOW() "
                        "WHERE session_id = %s "
                        "  AND status IN ('accepted','running','recovering')",
                        (r['id'],),
                    )
                    turn_id = 'turn_' + uuid.uuid4().hex
                    cur.execute(
                        "INSERT INTO ai_chat_turns "
                        "  (id, session_id, batch_id, user_id, client_request_id, "
                        "   operation, status, expected_generation, started_at) "
                        "VALUES (%s, %s, %s, %s, %s, 'send', 'running', %s, NOW())",
                        (turn_id, r['id'], r.get('batch_id'), r['user_id'],
                         f"claim-{turn_id}", r.get('execution_generation') or 0),
                    )
                    cur.execute(
                        "UPDATE ai_chat_sessions SET active_turn_id = %s "
                        "WHERE id = %s",
                        (turn_id, r['id']),
                    )
                    r['turn_id'] = turn_id
                # Reflect "in progress" in the batch the moment a child starts —
                # otherwise the batch stays 'pending' (sidebar shows 待运行) until
                # the FIRST child reaches a terminal state, even while children run.
                batch_ids = list({r['batch_id'] for r in rows if r.get('batch_id')})
                if batch_ids:
                    cur.execute(
                        "UPDATE ai_chat_batches SET status = 'running' "
                        "WHERE id = ANY(%s) AND status = 'pending'",
                        (batch_ids,),
                    )
            conn.commit()
        return rows

    def _cancel_pending_requests(self):
        """Convert still-pending children with cancel_requested / pause_requested
        to their terminal (cancelled) or rest-state (paused) before the claim CTE
        below ever sees them — so a stopped-while-queued child never occupies a
        worker slot, and a paused one stays parked until resumed. Mirrors
        etl_scheduler.py's cancel_requested pattern, but checked pre-claim
        instead of mid-run (the mid-run check lives in _await_finished).

        Cancelled children count toward the batch's `failed` counter (same
        aggregate bucket _mark_failed uses); paused children change no counter
        (they're not terminal — resume puts them back to pending). The
        distinguishing 'cancelled' vs 'paused' literal lives on the child row
        itself for callers who want to tell the two apart.
        """
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_sessions SET status = 'cancelled', "
                    "  error_message = '已被调用方取消' "
                    "WHERE status = 'pending' AND cancel_requested "
                    "RETURNING id, batch_id"
                )
                rows = cur.fetchall()
                counts = Counter(r[1] for r in rows if r[1])
                # H7④（12 号 §4.1）：同批多行取消时锚定本批最后一个
                # 刚转移的子会话（effect 落账不用 tiebreaker 兜底）
                anchor_by_batch = {}
                for rid_, bid_ in rows:
                    if bid_:
                        anchor_by_batch[bid_] = rid_
                for bid, n in counts.items():
                    cur.execute(
                        "UPDATE ai_chat_batches SET failed = failed + %s WHERE id = %s",
                        (n, bid),
                    )
                # NOT cancel_requested：同一名义请求不会两个标志并存（pause 与
                # cancel 是互斥的用户动作），但万一同时置位，取消优先于暂停。
                cur.execute(
                    "UPDATE ai_chat_sessions SET status = 'paused' "
                    "WHERE status = 'pending' AND pause_requested "
                    "  AND NOT cancel_requested "
                    "RETURNING id, batch_id"
                )
                paused_rows = cur.fetchall()
                paused_batch_ids = {r[1] for r in paused_rows if r[1]}
            conn.commit()
        for bid in counts:
            _recompute_batch_status(bid, anchor_sid=anchor_by_batch.get(bid))
        for bid in paused_batch_ids:
            _recompute_batch_status(bid)

    def _restart_audit(self):
        """H8 修复后不再使用：无条件 running→pending 重放与 P1 恢复决策表
        冲突（重启即重做副作用）。遗留行为由 _reconcile_stale_running 的
        恢复决策接管。方法保留为空操作以兼容潜在外部引用。"""
        return None

    # --- per-session run ---

    @staticmethod
    def _with_input_hint(prompt: str, session_row) -> str:
        """Prepend a hint telling the agent where its uploaded input file(s) are, so
        it reads them instead of asking for a path. Scan-task children already carry
        their own context preamble (ai_scan_engine.assemble_prompt), so they're left
        as-is; children without an input file are unchanged too.

        Standalone /v1/ai-sessions children may carry multiple files (input_files,
        JSONB array) instead of the single-file batch_input_file column — phrased
        without naming a specific file when there's more than one."""
        if session_row.get('scan_task_id'):
            return prompt
        input_files = session_row.get('input_files') or []
        if input_files:
            if len(input_files) == 1:
                name = os.path.basename(str(input_files[0]['path']).replace('\\', '/'))
                return (f'本任务的输入文件已放在工作区 uploads/{name}，'
                        f'请完成下面的要求：\n\n{prompt}')
            return (f'本任务的输入文件已放在工作区 uploads/ 目录下（共 {len(input_files)} 个），'
                    f'请完成下面的要求：\n\n{prompt}')
        rel = session_row.get('batch_input_file') or ''
        name = os.path.basename(rel.replace('\\', '/'))
        if not name:
            return prompt
        return (f'本任务的输入文件已放在工作区 uploads/{name}，'
                f'请完成下面的要求：\n\n{prompt}')

    @staticmethod
    def _with_continue_files_hint(prompt: str, continue_files) -> str:
        """Prepend a hint telling the agent where THIS turn's attachments are
        (continue 轮附件，2026-11-20). 措辞区分于首轮的「本任务的输入文件」：
        这是追加轮，模型需要知道新文件与历史轮次无关。多文件不点名任何一个
        （与 _with_input_hint 的多文件分支同理）。空/None 原样返回。"""
        files = continue_files or []
        if not files:
            return prompt
        if len(files) == 1:
            name = os.path.basename(str(files[0].get('path', '')).replace('\\', '/'))
            return (f'本轮继续对话的附件已放在工作区 uploads/{name}，'
                    f'请结合它完成下面的要求：\n\n{prompt}')
        return (f'本轮继续对话的附件已放在工作区 uploads/ 目录下'
                f'（共 {len(files)} 个），请结合它们完成下面的要求：\n\n{prompt}')

    def _run_one(self, session_row):
        sid = session_row['id']
        user_id = session_row['user_id']
        batch_id = session_row['batch_id']
        # P0 generation：claim 行快照里的执行代数，本轮全部写回都带它——
        # retry/continue/reexecute 换代后旧写回 0 行（stale write 被拒）。
        generation = session_row.get('execution_generation') or 0
        fencing_token = session_row.get('fencing_token')
        turn_id = session_row.get('turn_id')
        turn_start = time.monotonic()  # 用于子任务完成通知的耗时
        # 启动耗时观测（batch boot 系列）：逐段计时直到 prompt 发出——
        # 「批创建→系统提示词上屏」的每一步耗时可直接从 ai_chat.log 对齐。
        # _mark(名称) 打本段耗时；send 后的 summary 汇总（>5s 升 WARN）。
        _boot_steps: list = []
        _boot_last = time.monotonic()

        def _boot_mark(name: str):
            nonlocal _boot_last
            _now = time.monotonic()
            _ms = int((_now - _boot_last) * 1000)
            _boot_last = _now
            _boot_steps.append((name, _ms))
            logger.info('batch boot sid=%s step=%s ms=%d', sid, name, _ms)
        # standalone 会话（无批任务）不登记期望；统一初始化供门禁判定读取。
        gate_reg = {'applicable': 0, 'registered': 0, 'error': None}
        if batch_id is None:
            # Standalone /v1/ai-sessions child (open_api_ai_sessions.py) —
            # no parent ai_chat_batches row to source prompt/agent/model from.
            # The initial prompt was stashed in continue_prompt at creation
            # time (create_session()); read it here and KEEP it: every
            # re-claim of a standalone row actually wants the original
            # prompt back —
            #   * fresh claim: is_continue requires opencode_session_id,
            #     which is NULL here, so the prompt is sent as a fresh turn;
            #   * auto-retry/reconcile re-queue before the first OpenCode
            #     session existed (oc NULL): _maybe_auto_retry leaves
            #     continue_prompt untouched, so the retry re-sends the real
            #     prompt instead of an empty one (the standalone row has no
            #     parent batch to re-read it from);
            #   * continue-after-failure / re-execute paths overwrite it
            #     deliberately (continue_child / AUTO_RETRY_CONTINUE_PROMPT).
            prompt = session_row.get('continue_prompt') or ''
            agent = session_row.get('agent')
            model = session_row.get('model')
            provision_repo = provision_ref = None
        else:
            ctx = self._fetch_batch_context(batch_id)
            if ctx is None:
                # Batch was deleted between claim and prompt fetch.
                # FK CASCADE has already removed our session row; nothing to mark.
                # Scan-task children are intentionally NOT notified via _notify_scan on
                # this path: recovery is handled by the orphan sweep (running rows with
                # no live session get reset to pending).
                return
            prompt, agent, model, provision_repo, provision_ref = ctx
            # 多模型批（2026-10-27）：子会话级 model 快照优先——创建/编辑时
            # 按 batch_seq 轮询分配进 ai_chat_sessions.model（≥2 个模型才
            # 分配，NULL 回退批级 model，单模型批/旧批行为不变）
            model = session_row.get('model') or model
            # 入口 A/B(设计 §5.2):派发前把批定义/模板的 action_checks 登记为
            # 期望;重试/续跑重复登记按名字幂等覆盖,不产生重复行。
            # apply_to 条件不匹配的子任务直接跳过登记(定向能力,消除误报)。
            # P0 门禁 fail-closed：登记结果（生效条数/登记条数/异常）留到
            # 终态核对时判定——登记不可证实的子任务不得 completed。
            gate_reg = self._register_action_expectations(sid, batch_id, session_row)
        _boot_mark('ctx')

        # Detect "continue" mode: opencode_session_id already set + continue_prompt
        is_continue = bool(session_row.get('opencode_session_id')
                          and session_row.get('continue_prompt'))
        # F3：本轮执行的租约心跳（覆盖 claim→send 与收尾的非轮询阶段）。
        # 放在批上下文早退之后：批已删除时无 OC 工作可保。
        lease_lost = self._start_lease_heartbeat(sid, fencing_token)
        # Only set for a fresh (non-continue) turn — a continued turn reuses an
        # OpenCode session that already has full conversation history, so
        # re-injecting/re-recording memory there would be redundant.
        user_prompt_for_memory = None
        if is_continue:
            prompt = session_row['continue_prompt']
            continue_files = session_row.get('continue_files') or []
            if continue_files:
                # 继续轮附件（2026-11-20）：指位提示与首轮 _with_input_hint
                # 同时序生效——落库的用户消息与发给模型的 prompt 都带提示。
                prompt = self._with_continue_files_hint(prompt, continue_files)
            turn_label = prompt[:80]
            # Clear continue_prompt/continue_files immediately so they're not
            # re-sent on retry (consumed together — same lifecycle since
            # continue_files joined continue_prompt in 2026-11-20).
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE ai_chat_sessions SET continue_prompt = NULL, "
                                "continue_files = NULL "
                                "WHERE id = %s", (sid,))
                conn.commit()
        else:
            prompt = self._with_input_hint(prompt, session_row)
            turn_label = prompt[:80]
            user_prompt_for_memory = prompt
            # 用户原文（大纲/接管页聊天流落库口径）：hint 是派发期组装物，
            # 不属于"用户说的话"——落库与记忆检索都用原文。
            user_prompt_plain = prompt
            from utils.memory_registry import search_memory
            from utils.memory import render_memory_block
            mem_block = render_memory_block(search_memory(user_id, prompt, limit=5))
            # 无人值守指令只进发给模型的 prompt（最前、最显眼的位置）：记忆检索
            # 与存档仍围绕用户原文 —— 指令是每条子任务都一样的样板，混进长期
            # 记忆是噪音。
            prompt = _BATCH_DIRECTIVE + mem_block + prompt
        # 落库口径（缺陷修复 2026-11-16）：此前落的是拼装后的完整 prompt，
        # 开头是无人值守系统规则样板——会话大纲/接管页全显示系统提示词，
        # 用户原文被挤掉。continue 轮的 continue_prompt 本就是原文。
        user_prompt_for_thread = user_prompt_plain if not is_continue \
            else prompt

        # 子代理会话复用（引导层）：派发前注入 per-agent task_id 指令——
        # 新建与 continue 轮次都要带（continue 轮的委派同样必须续跑）。
        reuse_agents = self._fetch_subagent_reuse(batch_id) if batch_id else []
        if reuse_agents:
            reuse_directive = self._build_reuse_directive(sid, reuse_agents)
            if reuse_directive:
                prompt = reuse_directive + prompt

        ws = None
        _boot_mark('prompt_build')
        try:
            if is_continue:
                # Reuse existing workspace — don't re-prepare
                ws = session_row.get('workspace_path')
                if not ws or not os.path.isdir(ws):
                    self._mark_failed(sid, batch_id,
                                      error='继续对话失败：工作区已不存在',
                                      generation=generation,
                                      fencing_token=fencing_token)
                    self._notify_scan(session_row, None, ok=False)
                    self._notify_child_done(
                        session_row, False,
                        elapsed=time.monotonic() - turn_start,
                        error='继续对话失败：工作区已不存在')
                    return
                # 继续轮附件（2026-11-20）：暂存文件复制进既有工作区 uploads/。
                # FileNotFoundError（24h TTL 清扫后暂存已删）必须落 failed 而
                # 不能静默续跑——提示语已告诉模型去读 uploads/，空跑会"成功"
                # 地产出垃圾。与首跑 _prepare_workspace 的 FileNotFoundError
                # 语义对齐（见其 docstring）。
                if continue_files:
                    try:
                        _import_staged_files(ws, [f['path'] for f in continue_files])
                    except (FileNotFoundError, PermissionError, OSError) as e:
                        err_text = ('继续对话失败：附件已过期或不存在'
                                    '（暂存区保留 24 小时），请重新上传后再次继续')
                        self._mark_failed(sid, batch_id,
                                          error=err_text,
                                          generation=generation,
                                          fencing_token=fencing_token)
                        self._notify_scan(session_row, None, ok=False)
                        self._notify_child_done(
                            session_row, False,
                            elapsed=time.monotonic() - turn_start,
                            error=err_text)
                        return
                oc_session_id = session_row['opencode_session_id']
            else:
                if session_row.get('input_files'):
                    staged = [f['path'] for f in session_row['input_files']]
                else:
                    staged = session_row.get('batch_input_file') or ''
                ws = _prepare_workspace(user_id, sid, staged)
                # 工作区路径先落库（agent 校验 fail-fast 等会话前失败也能被
                # retry-failed 的工作区清空覆盖）
                self._set_workspace_path(sid, ws)
                _boot_mark('prepare_workspace')
                # Provision project-level agents/skills BEFORE the session starts —
                # OpenCode binds the agent at prompt time, so the repo must be in
                # .opencode/ first. Degrades gracefully: a clone failure doesn't fail
                # the child (global agents/skills still work); we just post a notice.
                prov_warn = self._provision_workspace(ws, provision_repo, provision_ref)
                _boot_mark('provision')
                if prov_warn:
                    self._persist_provision_notice(sid, prov_warn)
                # Inject global skills (symlink/copy from central storage).
                # Skills always come from the upload root (config), regardless
                # of where this child's workspace/staging lives.
                try:
                    from utils.global_skills import inject_global_skills
                    injected = inject_global_skills(ws, AI_WORKSPACE_ROOT)
                    if injected:
                        self._persist_provision_notice(
                            sid, f'已注入全局技能: {", ".join(injected)}',
                            header=None)
                except Exception:
                    pass  # best-effort: don't fail the child
                _boot_mark('skills')
                # Fail FAST on an unusable agent. OpenCode silently produces nothing
                # for an unknown / subagent-as-primary agent, which would otherwise
                # hang until STALL_TIMEOUT (the "批任务一直待运行 with custom agent" bug).
                agent_err = self._check_agent(agent, ws)
                _boot_mark('agent_check')
                if agent_err:
                    self._mark_failed(sid, batch_id, error=agent_err,
                                      generation=generation,
                                      fencing_token=fencing_token)
                    self._notify_scan(session_row, None, ok=False)
                    self._notify_child_done(
                        session_row, False,
                        elapsed=time.monotonic() - turn_start, error=agent_err)
                    return
                _child_kind = ''
                if isinstance(session_row, dict):
                    _child_kind = session_row.get('oc_runtime') or ''
                oc_session_id = opencode_client.create_session(directory=ws,
                                                               kind=_child_kind)
                self._set_opencode_id(sid, oc_session_id, ws)
                _boot_mark('create_session')

            # Execution audit (execution-audit Spec §9.3): one attempt per
            # child run, covering retry/continue/reexecute — the batch/session
            # config alone is not an execution fact.
            from utils import execution_audit
            if session_row.get('scan_task_id'):
                _src_type = 'scan'
            elif session_row.get('api_key_id'):
                _src_type = 'open_api'
            else:
                _src_type = 'batch'
            audit_attempt_id = execution_audit.create_attempt(
                session_id=sid, source_type=_src_type, source_id=batch_id,
                operation='continue' if is_continue else 'send',
                parent_attempt_id=self._consume_parent_attempt(sid),
                requested_agent=agent, effective_agent=agent,
                agent_resolution=('batch_default' if agent else 'unknown'),
                requested_model=model, effective_model=model,
                model_resolution=('batch_default' if model else 'unknown'),
                raw_user_content=session_row.get('batch_input_file') or '',
                effective_prompt=prompt,
                prompt_version='batch-v1',
                augmentations={
                    'batch_directive': not is_continue,
                    'input_hint': not is_continue,
                    'memory_injected': user_prompt_for_memory is not None,
                    'continue_prompt': is_continue,
                    'provision_repo': provision_repo,
                    'provision_ref': provision_ref,
                },
                workspace_path=ws,
            )
            if audit_attempt_id:
                execution_audit.collect_and_save_workspace_manifests(
                    audit_attempt_id, ws)
                if agent:
                    execution_audit.save_manifests(audit_attempt_id, [{
                        'kind': 'agent', 'name': agent,
                        'source': 'project' if provision_repo else 'batch_config',
                        'injected': False, 'selected': 'requested',
                    }])
                # attempt 关联进本轮 turn（审计用，非锁）
                if turn_id:
                    execution_audit.attach_attempt_to_turn(turn_id, audit_attempt_id)
            _boot_mark('audit')

            # Persist the prompt up front so opening this child mid-run shows the
            # question immediately.（落用户原文——系统规则/记忆块/文件提示是
            # 派发期组装物，不该在大纲与接管页冒充用户输入）
            self._persist_user_prompt(sid, user_prompt_for_thread,
                                      generation=generation)
            _boot_mark('user_persist')   # ← 此刻系统提示词已可在页面上看到
            # continue 模式先拍基线：旧 assistant 消息（上一轮完成/中断的）在
            # 新回合产生首条消息之前仍是"最新一条"，不跳过的话 _await_finished
            # 第一轮轮询就会拿旧消息的终态/错误立刻判定本轮完成或失败。
            baseline_ids = self._snapshot_assistant_ids(oc_session_id, ws) \
                if is_continue else None
            # 外部 MCP 请求头凭据托管：回合开始前把工作区里的托管服务与库里的当前
            # 值对齐（续跑的子会话可能带着上一次刷新之前的值；新建子会话的文件刚
            # 写、恒为一致）。只在回合边界做——回合进行中推送会让本步已解析的工具
            # 调用得到 Not connected（探针 S6）。旁路：失败不阻塞派发。
            try:
                mcp_credentials.ensure_session_mcp_fresh(sid, ws)
            except Exception:
                logger.warning('mcp credential align failed sid=%s', sid, exc_info=True)
            try:
                opencode_client.send_message(oc_session_id, prompt, directory=ws,
                                             agent=agent, model=model)
                _boot_mark('send')
                if audit_attempt_id:
                    execution_audit.record_event(
                        audit_attempt_id, 'dispatch.ok', session_id=sid,
                        parent_session_id=oc_session_id,
                        payload={'model': model, 'agent': agent,
                                 'continue': is_continue})
                from utils import execution_checkpoint
                execution_checkpoint.write_checkpoint(
                    sid, checkpoint_type='dispatch',
                    attempt_id=audit_attempt_id,
                    execution_generation=generation,
                    opencode_session_id=oc_session_id)
            except requests.exceptions.RequestException as e:
                if audit_attempt_id:
                    execution_audit.record_event(
                        audit_attempt_id, 'dispatch.failed', session_id=sid,
                        status='error', payload={'error': str(e)[:500]})
                # oc_session_id 对 OpenCode 已经不可用了（比如工作区 .git 被
                # 改动过导致 project 身份变了，或 OpenCode 自己的库被清理/
                # 迁移过）——continue 模式尤其容易撞上这个，因为它盲目复用
                # 存量 opencode_session_id，此前没有任何校验。只包这一层
                # send_message，不包上面的 create_session：那意味着 OpenCode
                # 整体不可达，重建 session 大概率立刻复现同样的错误。
                logger.warning('batch send_message dispatch failed sid=%s oc=%s: %s; '
                               'recovering session', sid, oc_session_id, e)
                oc_session_id = self._recover_session(sid, ws, prompt, agent,
                                                      model, generation=generation)
                baseline_ids = None  # 全新 session，没有旧消息需要跳过
                logger.info('batch session recovered sid=%s new_oc=%s', sid, oc_session_id)
            # 启动链路汇总（batch boot 系列）：claim 后到 prompt 发出的总耗时
            # 与逐段分解。>5s 升 WARN——正常链路亚秒级（dev 实测 0.85s），
            # 慢启动一眼定位到段。
            _boot_total_ms = int((time.monotonic() - turn_start) * 1000)
            _boot_parts = ' '.join(f'{_n}={_ms}ms' for _n, _ms in _boot_steps)
            _boot_line = (f'batch boot sid={sid} summary total={_boot_total_ms}ms '
                          f'oc={oc_session_id} {_boot_parts}')
            if _boot_total_ms > 5000:
                logger.warning(_boot_line + ' (slow)')
            else:
                logger.info(_boot_line)
            # F3：dispatch 期间执行权若已易主（心跳置位），这里静默放手——
            # 提示词可能已被新 owner 接管重发，不再做任何落账/写回。
            if lease_lost is not None and lease_lost.is_set():
                raise _LeaseLost()

            # Persist the conversation progressively from the worker's own REST
            # polling (the path that already drives completion detection), so the
            # live view works without depending on OpenCode's SSE reaching a
            # background listener. Idempotent (keyed on OpenCode message ids).
            def _persist_progress():
                self._persist_conversation(sid, prompt, oc_session_id, None,
                                           directory=ws, generation=generation,
                                           turn_label=turn_label,
                                           reuse_agents=reuse_agents)
                # P1 §5.3 checkpoint 写入时机：progress（每进度去抖一次，
                # 记录最新 oc 会话与代数——崩溃后恢复决策可证明「进行到哪」）
                try:
                    from utils import execution_checkpoint
                    execution_checkpoint.write_checkpoint(
                        sid, checkpoint_type='progress',
                        attempt_id=audit_attempt_id,
                        execution_generation=generation,
                        opencode_session_id=oc_session_id)
                except Exception:
                    pass
            preview, final_msg = self._await_finished(
                oc_session_id, sid, directory=ws,
                on_progress=_persist_progress,
                baseline_ids=baseline_ids,
                lease_lost=lease_lost, batch_id=batch_id)
            self._persist_conversation(sid, prompt, oc_session_id, final_msg,
                                       directory=ws, generation=generation,
                                       turn_label=turn_label,
                                       reuse_agents=reuse_agents, force=True)
            # 到位门禁(设计 §5.3):最终一轮落账已含完整动作,先核对后写终态。
            # 核对前先等子代理收敛——模型可能先于子代理结束回合,否则核对的是
            # "中途快照"(生产观察:首个子任务提前判完成,其余仍在执行)。
            agent_ledger.wait_subtasks_drained(sid)
            gate = self._check_action_gate(sid, workspace_path=ws, model=model)
            # P0 门禁 fail-closed（spec §8.1）：生效检查存在时，登记不可证实
            # （异常/不完整）或核对不可证实（inconclusive）一律不得 completed。
            gate_status = None
            fail_closed = None
            # H3 修复：生效信号不能只看批级配置——入口 D（attach）与管理员
            # 补挂只写 per-session 期望行，这些期望同样必须核对并拦截
            # （恢复与 main 一致的「任何 failed 都阻断」语义）。
            # 10 号 §7-2：信号计算收敛到 gate_participates（引擎/测试共用）
            applicable = (gate_reg.get('applicable') or 0)
            if gate_reg.get('error'):
                fail_closed = (f'动作门禁无法证实：期望登记失败'
                               f'（{gate_reg["error"]}），请人工复核')
            elif gate_participates(gate, applicable):
                if applicable > 0 and gate_reg.get('registered', 0) != applicable:
                    fail_closed = (f'动作门禁无法证实：期望登记不完整'
                                   f'（{gate_reg.get("registered")}/'
                                   f'{applicable}），请人工复核')
                elif gate['status'] == 'failed':
                    gate_status = 'failed'
                elif gate['status'] == 'inconclusive':
                    fail_closed = ('动作门禁无法证实（账本不健康或核对异常），'
                                   '请人工复核')
                else:
                    gate_status = 'passed'
            else:
                gate_status = 'skipped'
            if fail_closed is not None:
                gate_status = 'inconclusive'
                err = fail_closed
            # P0 §8.3：gate.evaluated 审计事件——门禁核对完成的确定性时间线
            # （结论 + 缺失明细），best-effort 不阻断收口
            if audit_attempt_id:
                try:
                    execution_audit.record_event(
                        audit_attempt_id, 'gate.evaluated', session_id=sid,
                        parent_session_id=oc_session_id,
                        payload={
                            'gateStatus': gate_status,
                            'evaluated': len(gate.get('results') or []),
                            'expected': (gate.get('expected') or 0),
                            'failClosed': fail_closed is not None,
                            'error': (fail_closed or '')[:200] or None,
                        })
                except Exception:
                    pass
            if fail_closed is not None:
                logger.warning('action gate inconclusive -> fail-closed sid=%s: %s',
                               sid, err)
                self._mark_failed(sid, batch_id, error=err, generation=generation,
                                  gate_status='inconclusive', gate_error=err,
                                  fencing_token=fencing_token)
                self._notify_scan(session_row, None, ok=False)
                self._notify_child_done(
                    session_row, False, elapsed=time.monotonic() - turn_start,
                    error=err)
                return
            if gate_status == 'failed':
                err = agent_ledger.gate_failure_message(gate)
                logger.warning('action gate failed sid=%s: %s', sid, err)
                # gate_retry(设计 §5.4,默认关闭):预算内带定向修复提示重跑。
                if self._maybe_gate_retry(sid, gate, batch_id=batch_id,
                                          generation=generation):
                    return
                # 用户裁定（2026-11-01）：核对不过不终局——会话照常 completed、
                # 计入批次 done 桶；门禁失败明细照旧落库（gate_status='failed'
                # + gate_error），由既有 UI 徽标/弹窗呈现（AdminChildGate 弹窗、
                # 批管理行内徽标只读 gate_status，不依赖 session.status）。
                # 两个通知保持 ok=False（与 completed 的不对称是有意的）：
                # _notify_scan 的消费者 on_child_finished 与 _notify_child_done
                # 的铃铛都无「completed 但门禁未过」的承载（成功分支不带
                # error/gate 字段）——ok=True 会丢门禁失败可见性，且扫描侧会
                # 把未核对的结果当成功回写数据行。
                self._mark_done(sid, batch_id, last_preview=preview,
                                generation=generation, gate_status='failed',
                                gate_error=err, fencing_token=fencing_token)
                self._notify_scan(session_row, None, ok=False)
                self._notify_child_done(
                    session_row, False, elapsed=time.monotonic() - turn_start,
                    error=err)
                return
            self._mark_done(sid, batch_id, last_preview=preview,
                            generation=generation, gate_status=gate_status,
                            fencing_token=fencing_token)
            self._notify_scan(session_row, final_msg, ok=True)
            self._notify_child_done(
                session_row, True, elapsed=time.monotonic() - turn_start)
            if user_prompt_for_memory is not None:
                self._record_memory(user_id, user_prompt_for_memory, final_msg)
        except _SessionCancelled:
            # 用户主动取消，不发完成通知
            self._mark_cancelled(sid, batch_id, generation=generation,
                                 fencing_token=fencing_token)
            self._notify_scan(session_row, None, ok=False)
        except _SessionPaused:
            # 用户主动暂停：不是失败也不算完成 —— 不占批次计数、不回写扫描
            # 结果（暂停的子任务之后会被 resume 继续跑完）、不发通知。
            self._mark_paused(sid, batch_id, generation=generation,
                              fencing_token=fencing_token)
        except _LeaseLost:
            # 执行权被接管（spec §6.2）：立刻放手——不 abort（接管者可能正在
            # 复用该 OpenCode 会话）、不做任何终态写回（会被 fencing 拒绝），
            # 新 owner 的对账/轮询负责收口。
            logger.warning('batch lease lost sid=%s gen=%s fence=%s; '
                           'dropping without terminal write',
                           sid, generation, fencing_token)
            return
        except (_SessionTimeout, _TurnFailed) as e:
            # 可重试类失败（停滞/工具卡死/部分 provider 错误）先自动重新排队；
            # 预算用尽或不属于白名单才落 failed。原因透传给重排（提示词/事件/
            # attempt 三渠道留痕）——异常文本两者都已自带可读中文/错误名。
            retried = self._is_retryable(e) and self._maybe_auto_retry(
                sid, generation=generation, reason=str(e)[:300],
                batch_id=batch_id)
            # 停滞/卡死每次尝试都落一条 child.stall 事件（含判定现场）——
            # error_message 只保留最后一次，事件是逐次重试原因的唯一持久证据。
            diag = getattr(e, 'diagnosis', None)
            if isinstance(e, _SessionTimeout) and diag and batch_id:
                from utils import batch_events as _batch_events
                _batch_events.append_event(
                    batch_id, 'child.stall',
                    aggregate_type='session', aggregate_id=sid,
                    execution_generation=generation,
                    payload={'session_id': sid, 'reason': e.reason,
                             'seconds': e.seconds,
                             'action': 'auto_retry' if retried else 'failed',
                             'diagnosis': diag})
            if retried:
                return
            # 两者都已自带可读原因，直接落库；不要加 `{type}: ` 前缀，那对用户是噪音。
            err = str(e)[:500]
            if diag:
                tail = _format_diagnosis(diag)
                if tail:
                    err = f'{err}\n【诊断】{tail}'
            self._mark_failed(sid, batch_id, error=err, generation=generation,
                              fencing_token=fencing_token)
            self._notify_scan(session_row, None, ok=False)
            self._notify_child_done(
                session_row, False, elapsed=time.monotonic() - turn_start, error=err)
        except Exception as e:
            # 网络类异常（OpenCode 不可达等）可自动重试；其余直接失败。
            if isinstance(e, requests.exceptions.RequestException) \
                    and self._maybe_auto_retry(
                        sid, generation=generation,
                        reason=f'{type(e).__name__}: {e}'[:300],
                        batch_id=batch_id):
                return
            err = f'{type(e).__name__}: {e}'[:500]
            self._mark_failed(sid, batch_id, error=err, generation=generation,
                              fencing_token=fencing_token)
            self._notify_scan(session_row, None, ok=False)
            self._notify_child_done(
                session_row, False, elapsed=time.monotonic() - turn_start, error=err)
        finally:
            # F3：先停心跳——终态写回后租约无意义，且测试直呼 _run_one 的
            # 路径没有 _safe_run_one 兜底，线程不停会一直续租泄漏。
            _hb_stop = self._heartbeats.pop(sid, None)
            if _hb_stop is not None:
                _hb_stop.set()
            # 收尾：无论成功失败，把工作区里已产生的新增/修改文件记进独立表
            # （best-effort，失败不影响子任务本身的状态落库）。
            if ws:
                self._record_workspace_files(sid, ws)
            # 子代理会话复用事后校验（可观测；插件是强制层）
            if reuse_agents:
                self._audit_reuse_violations(sid, batch_id, reuse_agents)
            # P2：编排子会话终态 → 通知编排引擎推进 DAG（best-effort）。
            if session_row.get('orchestration_run_id'):
                try:
                    from utils import orchestration_engine
                    orchestration_engine.on_child_terminal(
                        session_row['orchestration_run_id'],
                        session_row.get('orchestration_step_id') or sid, sid)
                except Exception:
                    logger.warning('orchestration advance failed sid=%s', sid,
                                   exc_info=True)
            # P1：usage 累计 + 预算判定 + turn_complete checkpoint（全 best-effort，
            # 失败只记日志——观测/预算绝不反过来打断执行收口）。
            try:
                from utils import execution_budget, execution_checkpoint
                usage = None
                try:
                    from utils.batch_repo import get_session_usage
                    usage = get_session_usage(sid)
                except Exception:
                    usage = None
                execution_budget.accumulate_usage(
                    sid, batch_id=batch_id, usage=usage,
                    wall_clock_ms=int((time.monotonic() - turn_start) * 1000))
                if batch_id:
                    verdict = execution_budget.evaluate_batch_budget(batch_id)
                    if verdict['exceeded']:
                        execution_budget.apply_budget_action(batch_id,
                                                             verdict['action'],
                                                             self)
                    # 缺口补齐 5：user/api_key scope 预算（超限恒 drain）
                    try:
                        from utils.execution_budget import evaluate_scope_budget
                        _sv = evaluate_scope_budget(
                            'user', session_row.get('user_id') or '')
                        if _sv['exceeded'] and _sv['action'] == 'drain':
                            logger.warning('scope budget exceeded (user=%s) '
                                           '→ drain', session_row.get('user_id'))
                    except Exception:
                        pass
                execution_checkpoint.write_checkpoint(
                    sid, checkpoint_type='turn_complete',
                    execution_generation=generation,
                    opencode_session_id=locals().get('oc_session_id'))
            # 缺口补齐 5：workspace_bytes 用量刷新（后台上下文，供配额快查；
            # 单会话树通常很小，遍历代价可忽略）
            except Exception:
                logger.debug('post-terminal P1 bookkeeping failed sid=%s',
                             sid, exc_info=True)
            # 缺口补齐 5：workspace_bytes 用量刷新（后台上下文，供配额快查；
            # 单会话树通常很小，遍历代价可忽略）
            try:
                from utils.workspace import refresh_workspace_bytes
                refresh_workspace_bytes(sid, session_row.get('workspace_path'))
            except Exception:
                logger.debug('workspace_bytes refresh failed sid=%s', sid,
                             exc_info=True)
            # O1 运行诊断（best-effort）：诊断缺失/失败只记日志，不回写任务
            # 终态——fail-closed 只适用于门禁核对本身，聚合器是纯旁路观测。
            # attempt 变量取 _run_one 作用域内的 audit_attempt_id（早期退出
            # 路径可能未赋值/为 None，同 oc_session_id 用 locals() 兜底）。
            _diag_attempt_id = locals().get('audit_attempt_id')
            if _diag_attempt_id:
                try:
                    from utils.run_diagnosis import build_run_diagnosis
                    build_run_diagnosis(_diag_attempt_id)
                except Exception as _diag_exc:  # noqa: BLE001
                    logger.warning('run diagnosis (best-effort) failed for %s: %s',
                                   _diag_attempt_id, _diag_exc)

    # --- 动作账本与到位门禁（设计:docs/design/AI子任务动作账本与到位门禁设计.md）---

    def _fetch_action_checks(self, batch_id: str):
        """入口 A/B/策略（spec §8.2）：合并事实源在 gate_policy_repo。"""
        from utils.gate_policy_repo import merged_action_checks
        return merged_action_checks(batch_id)

    def _register_action_expectations(self, sid: str, batch_id: str,
                                      session_row: dict | None = None) -> dict:
        """派发前把批定义/模板的 action_checks 登记为期望行。带 apply_to
        条件的检查按子任务属性(batch_seq/输入文件名)过滤——不匹配的子任务
        不登记,避免不相关动作的门禁误报。

        P0 fail-closed（spec §8.1）：返回 {'applicable','registered','error'}
        供终态核对判定——登记异常不再"降级为 warning 后继续"，异常时
        error 非空，终态走 inconclusive → failed（不得 completed）。"""
        try:
            checks = self._fetch_action_checks(batch_id)
            if not checks:
                return {'applicable': 0, 'registered': 0, 'error': None}
            seq = (session_row or {}).get('batch_seq')
            infile = (session_row or {}).get('batch_input_file')
            checks = [c for c in checks
                      if agent_ledger.check_applies_to_child(c, seq, infile)]
            if not checks:
                return {'applicable': 0, 'registered': 0, 'error': None}
            registered = agent_ledger.register_session_expectations(
                sid, checks, source='batch', get_db=get_db)
            return {'applicable': len(checks), 'registered': registered,
                    'error': None}
        except Exception as e:  # noqa: BLE001 —— 登记失败必须可见（fail-closed）
            logger.warning('action expectation registration failed sid=%s: %s',
                           sid, e)
            return {'applicable': None, 'registered': 0, 'error': str(e)[:200]}

    def _check_action_gate(self, sid: str, *, workspace_path=None, model=None) -> dict:
        """终态核对。inconclusive(账本不健康/查询异常/判官故障)不算新语义:
        统一走既有 fail-closed 分支,任务落 failed、期望行与日志留痕。
        verifier 期望由判官核对(utils/verifier,方案 B)——无 verifier 期望时
        run_verifier 返回 None,零开销跳过。委派级门禁（定向组子代理终态时
        提前判定）的暂存 verdict 先行合并，已判期望跳过重复判官。"""
        healthy = self._ledger_health.pop(sid, True)
        result = agent_ledger.check_session_gate(sid, ledger_healthy=healthy,
                                                 get_db=get_db)
        if healthy:
            skip_names = None
            cached = self._deleg_gate_results.pop(sid, None)
            if cached:
                try:
                    result = verifier.merge_verifier_results(
                        result, {'status': 'completed', 'error': None,
                                 'results': cached}, sid, get_db=get_db)
                    skip_names = [r['name'] for r in cached]
                except Exception:  # noqa: BLE001
                    logger.exception('deleg gate merge failed sid=%s', sid)
            run = None
            try:
                # 先探期望：无 verifier 期望时不惊动判官（零开销路径,与
                # run_verifier 内部的 None 早退同判据）。
                if verifier.collect_materials(sid, get_db=get_db) is not None:
                    run = verifier.run_verifier(sid, workspace_path=workspace_path,
                                                model=model, get_db=get_db,
                                                skip_names=skip_names)
            except Exception as e:  # noqa: BLE001 —— 钩子自身异常双保险
                logger.warning('verifier hook crashed sid=%s: %s', sid, e)
                mats = verifier.collect_materials(sid, get_db=get_db) or {}
                run = {'status': 'error', 'error': str(e)[:300],
                       'results': verifier._all_inconclusive(
                           [c['name'] for c in mats.get('checks', [])],
                           f'verifier 异常: {str(e)[:200]}')}
            if run is not None:
                result = verifier.merge_verifier_results(result, run, sid, get_db=get_db)
        if result['status'] == 'inconclusive':
            logger.warning('action gate inconclusive sid=%s: %s',
                           sid, result.get('error') or healthy is False)
        return result

    def _batch_gate_retry_flag(self, batch_id: str):
        """批级修正开关(NULL=未设置,跟随全局环境变量)。"""
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT gate_retry FROM ai_chat_batches WHERE id = %s",
                            (batch_id,))
                row = cur.fetchone()
        return row[0] if row else None

    def _close_attempt_for_requeue(self, session_id: str, reason: str,
                                   error_message: str | None = None):
        """重排（gate retry / auto retry / 对账重排）前的 attempt 收口（F9）：
        最新 running attempt 落 'recovering'（不是 completed/failed——该轮
        没有真正收敛），并把 id 记入 _parent_attempt 供下一次 create_attempt
        串 parent_attempt_id 链。error_message 落具体异常文本（≤2000 字由
        finish_latest_running 截断）——error_code 只是类别，取证要靠它。"""
        from utils import execution_audit
        closed = execution_audit.finish_latest_running(
            session_id, 'recovering', error_code=reason,
            error_message=error_message)
        if closed:
            self._parent_attempt[session_id] = closed

    def _consume_parent_attempt(self, session_id: str):
        """下一次 create_attempt 的 parent_attempt_id（端到端 run 口径判据，
        2026-11-02）：优先消费内存字典（_close_attempt_for_requeue 记录）；
        字典未命中（worker 重启丢失）回落查库——仅当**最新一条** attempt 为
        status='recovering' 且 error_code 属自动重排队白名单才可作链父。
        必须限「最新一条」：自动重试已收敛（末条 completed）后的人工
        continue 不得串上更早的 recovering 旧链。"""
        parent = self._parent_attempt.pop(session_id, None)
        if parent:
            return parent
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM ai_execution_attempts "
                        "WHERE session_id = %s AND attempt_no = "
                        "  (SELECT MAX(attempt_no) FROM ai_execution_attempts "
                        "    WHERE session_id = %s) "
                        "AND status = 'recovering' "
                        "AND error_code = ANY(%s)",
                        (session_id, session_id,
                         list(AUTO_REQUEUE_CODES)))
                    row = cur.fetchone()
            return row[0] if row else None
        except Exception as e:      # 审计链兜底失败不阻断派发（_safe 惯例）
            logger.warning('parent attempt fallback lookup failed sid=%s: %s',
                           session_id, e)
            return None

    def _maybe_gate_retry(self, session_id: str, gate: dict,
                          batch_id: str | None = None,
                          generation: int | None = None) -> bool:
        """gate_retry:不过门时带"缺失明细"定向修复提示,在原会话上 continue
        续跑(原 agent、上下文保留,不重做已完成部分)。开关优先级:批级
        gate_retry 列 > 全局环境变量 AI_BATCH_GATE_RETRY(默认 0=关闭);
        批级开启时预算至少 1 次,与 auto-retry 共用 retry_count。"""
        cap = int(os.getenv('AI_BATCH_GATE_RETRY', '0') or 0)
        if batch_id is not None:
            flag = self._batch_gate_retry_flag(batch_id)
            if flag is True:
                cap = max(cap, 1)
            elif flag is False:
                return False
        if cap <= 0:
            return False
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT retry_count, opencode_session_id FROM ai_chat_sessions "
                    "WHERE id = %s", (session_id,))
                row = cur.fetchone()
                if row is None:
                    return False
                retry_count, oc = row
                if retry_count >= cap:
                    return False
                repair = ('上一轮任务已完成,但动作门禁核对未通过:'
                          + agent_ledger.gate_failure_message(gate)
                          + '。请只补齐上述缺失的动作,不要重做已完成的部分;'
                          '完成后正常收尾。')
                cur.execute(
                    "UPDATE ai_chat_sessions "
                    "SET status='pending', retry_count = retry_count + 1, "
                    "    error_message=NULL, cancel_requested=false, pause_requested=false, "
                    "    execution_generation = execution_generation + 1, "
                    "    active_turn_id = NULL, "
                    "    continue_prompt = CASE WHEN %s IS NOT NULL THEN %s "
                    "                      ELSE continue_prompt END "
                    "WHERE id = %s AND status = 'running' "
                    "  AND NOT cancel_requested AND NOT pause_requested",
                    (oc, repair, session_id))
                requeued = cur.rowcount > 0
        if not requeued:
            # F1：同 _maybe_auto_retry——终态行不复活，用户取消/暂停不吞。
            logger.info('action gate retry skipped sid=%s '
                        '(row no longer requeueable)', session_id)
            return False
        self._close_attempt_for_requeue(session_id, 'GATE_RETRY',
                                        error_message=repair)
        logger.warning('action gate retry sid=%s (re-queued with repair prompt)',
                       session_id)
        return True

    def _record_workspace_files(self, session_id: str, ws: str):
        try:
            changes, _truncated, ok = git_changes(ws)
            if ok:
                record_session_files(session_id, changes)
        except Exception:
            pass  # best-effort

    def _notify_child_done(self, session_row: dict, ok: bool,
                           elapsed: float | None = None, error: str | None = None):
        """批任务每个子会话到达终态时，给任务所有者发一条站内通知（F9）。

        批任务是用户发起后通常会离开的异步作业，所以这里**默认开启**、不依赖
        浏览器开关/通知权限，标签页关闭也不丢——下次打开页面铃铛即显示未读。
        成功与失败都通知（失败恰恰是离开后最需要知道的）；用户主动取消不通知。
        通知 source 指向 ai-chat 会话，铃铛点击即 /ai-chat?session=<sid>。
        best-effort：通知失败不影响子任务状态落库。

        定时扫描（轨迹分析）子会话不在此通知：一次调度会按记录数产出几十上百个
        子会话且按计划反复运行，逐个发铃铛会把通知中心刷爆；其结果通过数据表
        状态回写（ai_scan_engine.on_child_finished）呈现，与交互式路径跳过
        「轨迹分析:」会话的处理保持一致。"""
        try:
            sid = session_row.get('id')
            user_id = session_row.get('user_id')
            # 仅批任务子会话通知；open-api 独立子会话（batch_id 为空）是程序化调用，
            # 不产生界面铃铛通知。
            if not sid or not user_id or not session_row.get('batch_id'):
                return
            # 定时扫描子会话：高并发 + 周期性自动运行，结果另有数据表回写界面，不发铃铛。
            if session_row.get('scan_task_id'):
                return
            title = session_row.get('title') or '子任务'
            dur = _fmt_elapsed(elapsed) if elapsed is not None else ''
            if ok:
                create_notification(
                    user_id,
                    'aiBatchChildDone',
                    f'批任务子任务已完成：{title}',
                    f'耗时 {dur}，点击查看对话。' if dur else '点击查看对话。',
                    source_collection='ai-chat',
                    source_record_id=sid,
                )
            else:
                reason = f'（{error[:80]}）' if error else ''
                create_notification(
                    user_id,
                    'aiBatchChildFailed',
                    f'批任务子任务失败：{title}',
                    f'子任务未成功完成{reason}，点击查看。',
                    source_collection='ai-chat',
                    source_record_id=sid,
                )
        except Exception as e:
            logger.debug('batch child turn-done notification failed sid=%s: %s',
                         session_row.get('id'), e)

    def _persist_provision_notice(self, session_id: str, warning: str,
                                  header: str | None = (
                                      '⚠️ 预置仓库克隆失败，已使用全局 Agent / Skill 继续。')):
        """Insert a notice into the child's thread about workspace provisioning
        (clone failure by default; `header=None` posts `warning` verbatim —
        used for the global-skills injection success notice). Inserted before
        the turn so it sorts to the top. Best-effort."""
        try:
            import uuid as _uuid
            text = f'{header}\n\n{warning}' if header else warning
            content = [{'type': 'text', 'text': text}]
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO ai_chat_messages (id, session_id, role, content) "
                        "VALUES (%s, %s, 'assistant', %s::jsonb)",
                        (str(_uuid.uuid4()), session_id, dumps_jsonb(content)),
                    )
                conn.commit()
        except Exception:
            traceback.print_exc()

    def _notify_scan(self, session_row, final_msg, ok: bool):
        if not session_row.get('scan_task_id'):
            return
        try:
            from utils.ai_scan_engine import on_child_finished
            on_child_finished(session_row, final_msg, ok=ok)
        except Exception:
            traceback.print_exc()

    def _record_memory(self, user_id, user_text, final_msg):
        """Best-effort：把这轮批任务/扫描任务的问答写入用户长期记忆（mem0），
        与交互式聊天的 extract_from_turn 对齐，但走独立的直调路径——
        extract_from_turn 专为真人交互会话设计，会主动跳过 batch/scan 子会话。"""
        if not user_id:
            return
        try:
            from utils.ai_scan_engine import message_text
            assistant_text = message_text(final_msg)
            if not assistant_text:
                return
            from utils.memory_registry import add_memory
            messages = [{'role': 'user', 'content': user_text},
                       {'role': 'assistant', 'content': assistant_text}]
            threading.Thread(target=add_memory, args=(user_id, messages), daemon=True).start()
        except Exception:
            traceback.print_exc()

    def _fetch_subagent_reuse(self, batch_id: str) -> list:
        """批级子代理会话复用名单（agent 名数组；未配置返回空）。"""
        if not batch_id:
            return []
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT subagent_reuse FROM ai_chat_batches WHERE id = %s",
                        (batch_id,),
                    )
                    row = cur.fetchone()
            return [a for a in (row[0] or []) if a] if row else []
        except Exception:  # noqa: BLE001 —— 配置读取失败按不启用处理
            return []

    def _maybe_check_delegation_gate(self, session_id: str, directory: str,
                                     known: dict, raw: list | None = None):
        """委派级门禁（设计 §5.4 扩展，2026-09-30）：verifier 定向组（期望带
        subagents 名单）在名单内子代理全部终态时提前判定。

        材料完整性守卫（2026-10-02）：仅当父回合已 finished（模型已收尾，
        不会再有新委派）才判定——子代理终态但父回合仍在跑时材料可能不完整
        （rubric 提及的后续委派尚未发生），提前判会把「应有两委派只见到一」
        误判成 failed 并误停达标任务（生产 e2e 实测）。未 finished 时跳过
        本拍，等下一拍重查。

        - 全部 passed → 只暂存（终态合并为 gate passed，跳过重复判官）；
        - failed 且批级 gate_retry 开 → 暂存（终态合并为 gate failed → 引擎
          定向修复分支照常生效）；
        - failed 且未开 gate_retry → 写 cancel_requested 立即停止该子任务
          （轮询下一拍抛 _SessionCancelled，走既有取消收口），不再让它带着
          已注定的失败继续烧 token。

        判官同步执行会暂停轮询线程一个判官回合（10~60s），期间 _gate_checking
        豁免 tool-stuck 看门狗。防御式：任何异常只记日志，不影响主持久化。"""
        try:
            if not known:
                return
            # 父回合 finished 感知：finished 前 material 可能不完整，跳过判定
            if raw is not None:
                last_assistant_fin = False
                for m in raw:
                    info = m.get('info') or {}
                    if info.get('role') == 'assistant':
                        fin = (info.get('time') or {}).get('completed')
                        finish = info.get('finish')
                        last_assistant_fin = bool(
                            fin) and finish not in ('tool-calls', 'tool_use')
                if not last_assistant_fin:
                    return
            done = self._deleg_gate_done.setdefault(session_id, {})
            # 名单内子代理：本次快照里终态且尚未核对过
            targets = [(st_id, info) for st_id, info in known.items()
                       if info.get('status') in ('completed', 'failed')
                       and (st_id, session_id) not in done
                       and info.get('agent')]
            if not targets:
                return
            from db import get_db as _gdb
            with _gdb() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT name, effect_spec, subagents FROM action_expectations "
                        "WHERE scope_id = %s AND scope_type IN ('session','tree') "
                        "  AND check_type = 'verifier'", (session_id,))
                    rows = cur.fetchall()
            if not rows:
                for st_id, _info in targets:
                    done[(st_id, session_id)] = True
                return
            # 按 subagents 名单组合分组（与 run_verifier 的分组口径一致；
            # 条目构造共用 verifier.check_row——机械复核 markers 随行，护栏
            # 在委派级判定同样生效）
            from utils import verifier as _v
            buckets: dict = {}
            for name, effect_spec, subagents in rows:
                key = tuple(sorted({str(a).strip() for a in (subagents or []) if str(a).strip()}))
                if key == (None,):
                    continue                      # 全树组：终态收尾统一核对
                buckets.setdefault(key, []).append(_v.check_row(name, effect_spec))
            if not buckets:
                for st_id, _info in targets:
                    done[(st_id, session_id)] = True
                return
            # 每组：名单内子代理是否都已终态且在本次 targets 中
            cur_status = {st_id: info.get('status') for st_id, info in known.items()}
            self._gate_checking.add(session_id)
            try:
                for key, checks in buckets.items():
                    members = [(st_id, info) for st_id, info in known.items()
                               if (info.get('agent') or '') in key]
                    if not members or not all(
                            cur_status.get(st_id) in ('completed', 'failed')
                            for st_id, _i in members):
                        continue                  # 名单内还有子代理未结束：等下一拍
                    if all((st_id, session_id) in done for st_id, _i in members):
                        continue                  # 已核对过
                    group = {'agents': key, 'checks': checks,
                             'subagent_segments': [], 'trace': []}
                    # 材料组装（spec §4 定向组口径，同 verifier.collect_materials
                    # 的查询/截断上限；渲染走 build_verifier_prompt，形状必须与
                    # 终态路径一致）。此前两键恒为空——判官拿到的材料是空的
                    # （「该名单下没有发现任何子代理会话…无工具调用记录」），
                    # 达标与否全看判官宽松度，负向场景必然误判 failed → 误停。
                    # 组装失败跳过本组本拍（不标 done）：拿空材料判定会重蹈误停。
                    try:
                        with _gdb() as conn:
                            with conn.cursor() as cur:
                                cur.execute(
                                    "SELECT id, agent FROM ai_chat_subtasks "
                                    "WHERE root_session_id = %s AND agent = ANY(%s) "
                                    "ORDER BY created_at, id",
                                    (session_id, list(key)))
                                segments, st_ids = [], []
                                for st_id, st_agent in cur.fetchall():
                                    st_ids.append(st_id)
                                    cur.execute(
                                        "SELECT role, content FROM ai_chat_subtask_messages "
                                        "WHERE subtask_id = %s ORDER BY seq LIMIT %s",
                                        (st_id, _v._MAX_SUBAGENT_MSG_ROWS))
                                    segments.append({
                                        'agent': st_agent, 'subtask_id': st_id,
                                        'messages': [
                                            {'role': r[0],
                                             'text': _v._parts_text(r[1])[:_v._MAX_SUBAGENT_MSG_CHARS]}
                                            for r in cur.fetchall()]})
                                if st_ids:
                                    cur.execute(
                                        "SELECT oc_session_id, tool, args_text, state, "
                                        "       occurred_at "
                                        "FROM agent_tool_calls WHERE root_session_id = %s "
                                        "  AND subtask_id = ANY(%s) "
                                        "ORDER BY occurred_at, id LIMIT %s",
                                        (session_id, st_ids, _v._MAX_TRACE_ROWS))
                                    group['trace'] = _v._trace_rows(cur.fetchall())
                                group['subagent_segments'] = segments
                    except Exception as e:  # noqa: BLE001 —— 材料不全不判定
                        logger.warning('delegation gate material build failed '
                                       'sid=%s agents=%s: %s',
                                       session_id, ','.join(key), e)
                        continue
                    # 判官客户端用真 OpenCodeClient（与终态核对同源）——本模块的
                    # opencode_client 是 _OpenCodeFacade 门面，未包装
                    # send_prompt_async，传过去会让判官会话创建恒失败。
                    run = _v._run_group(_v._default_client(), group, directory,
                                        self._deleg_gate_model(session_id),
                                        session_id,
                                        _v.DEFAULT_TIMEOUT_SEC, _v.DEFAULT_STALL_SEC)
                    for st_id, _i in members:
                        done[(st_id, session_id)] = True
                    # 落库持久证据：failed 判定即写 fit_results 行——即停路径
                    # （cancelled）不走终态 gate 核对，没有这里就无法在拟合
                    # 摘要/版本聚合中看到即停任务的判官结果。passed 暂存即可
                    # （终态 merge 落库）。def_hash 期望级缺失置 NULL（列可空）。
                    # attempt_id 现查最新 attempt（同 verifier.merge_verifier_results
                    # 口径；此前引用了未定义的 attempt 名——INSERT 恒 NameError，
                    # 被裸 except 吞掉，拟合行从未落过）。
                    att_id = None
                    try:
                        with _gdb() as conn:
                            with conn.cursor() as cur:
                                cur.execute(
                                    "SELECT id FROM ai_execution_attempts "
                                    "WHERE session_id = %s "
                                    "ORDER BY started_at DESC NULLS LAST LIMIT 1",
                                    (session_id,))
                                row = cur.fetchone()
                                att_id = row[0] if row else None
                    except Exception as e:  # noqa: BLE001
                        logger.warning('deleg gate fit attempt lookup failed '
                                       'sid=%s: %s', session_id, e)
                    landed = [x for x in run['results']
                              if x['status'] in ('passed', 'failed')]
                    for x in landed:
                        if x['status'] != 'failed' or not att_id:
                            continue
                        try:
                            with _gdb() as conn2:
                                with conn2.cursor() as cur2:
                                    cur2.execute(
                                        "INSERT INTO ai_skill_fit_results "
                                        "(id, attempt_id, session_id, def_kind, "
                                        " def_name, def_hash, steps_total, "
                                        " steps_hit, score, status, per_step) "
                                        "VALUES (%s, %s, %s, 'verifier', %s, NULL, "
                                        " %s, %s, %s, 'failed', %s::jsonb) "
                                        "ON CONFLICT (attempt_id, def_name) DO UPDATE SET "
                                        " score = EXCLUDED.score, "
                                        " status = 'failed', "
                                        " per_step = EXCLUDED.per_step, "
                                        " computed_at = NOW()",
                                        ('fit_' + secrets.token_hex(6), att_id,
                                         session_id, x['name'], len(run['results']),
                                         sum(1 for y in run['results']
                                             if y['status'] == 'passed'),
                                         0,
                                         dumps_jsonb(run['results'],
                                                     ensure_ascii=False)))
                                conn2.commit()
                        except Exception as e:
                            logger.warning('deleg gate fit row persist failed '
                                           'sid=%s def=%s: %s',
                                           session_id, x['name'], e)
                    cached = self._deleg_gate_results.setdefault(session_id, [])
                    cached.extend(landed)
                    failed_names = [x['name'] for x in landed
                                    if x['status'] == 'failed']
                    if not failed_names:
                        if any(x['status'] == 'inconclusive'
                               for x in run['results']):
                            logger.info('delegation gate inconclusive sid=%s '
                                        'agents=%s（材料不足，终态重判）',
                                        session_id, ','.join(key))
                        continue
                    # gate_retry 语义在终态合并处生效；这里只做「未开修正→立即停」
                    bid = self._deleg_gate_batch(session_id)
                    retry_on = False
                    if bid:
                        retry_on = bool(self._batch_gate_retry_flag(bid))
                    if retry_on:
                        logger.info(
                            'delegation gate failed (deferred to gate_retry) '
                            'sid=%s agents=%s checks=%s', session_id,
                            ','.join(key), ','.join(failed_names))
                        continue
                    logger.warning(
                        'delegation gate failed → stopping child sid=%s '
                        'agents=%s checks=%s', session_id, ','.join(key),
                        ','.join(failed_names))
                    with _gdb() as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                "UPDATE ai_chat_sessions SET cancel_requested = true "
                                "WHERE id = %s AND status = 'running'",
                                (session_id,))
                        conn.commit()
                    return                       # 已请求停止，本拍不再核对
            finally:
                self._gate_checking.discard(session_id)
        except Exception:  # noqa: BLE001 —— 委派级门禁失败不影响主持久化
            logger.exception('delegation gate check failed sid=%s', session_id)

    def _deleg_gate_batch(self, session_id: str) -> str | None:
        """子会话所属批任务 id（委派级门禁用；单行轻查）。"""
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT batch_id FROM ai_chat_sessions WHERE id = %s",
                                (session_id,))
                    row = cur.fetchone()
            return row[0] if row else None
        except Exception:  # noqa: BLE001
            return None

    def _deleg_gate_model(self, session_id: str) -> str:
        """委派级判官用批任务配置的模型（与主核对同源）。"""
        bid = self._deleg_gate_batch(session_id)
        if not bid:
            return ''
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT model FROM ai_chat_batches WHERE id = %s", (bid,))
                    row = cur.fetchone()
            return row[0] or '' if row else ''
        except Exception:  # noqa: BLE001
            return ''

    def _build_reuse_directive(self, root_session_id: str,
                               agents: list) -> str:
        """复用指令（引导层；强制层是 OC 插件的 task_id 注入）。

        已有钉住会话的 agent 要求模型显式携带 task_id；未钉住的说明首次
        委派，无需携带（插件 after 回调会登记锚点）。"""
        if not agents:
            return ''
        pins = {}
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT agent, task_id FROM ai_subagent_pins "
                        "WHERE root_session_id = %s AND agent = ANY(%s)",
                        (root_session_id, list(agents)),
                    )
                    for a, t in cur.fetchall():
                        pins[a] = t
        except Exception:  # noqa: BLE001
            return ''
        if not pins:
            return ''
        lines = [f'- {a}: task_id: {t}' for a, t in pins.items()]
        header = ('[子代理会话复用规则] 本任务启用了子代理会话复用。用 task 工具委派'
                  '以下 agent 时，必须在调用参数中携带对应的 task_id（续跑同一子会话，'
                  '保留其历史上下文），除非该 agent 尚无记录：\n')
        footer = ('\n不要为这些 agent 新建全新会话重复已完成的工作。'
                  '对同一 agent 的多次委派必须严格串行：上一次委派完全结束后才能发起'
                  '下一次（并行委派会绕过会话复用机制，导致上下文丢失）。\n\n')
        if self._background_enabled:
            # 后台子代理开启后，OC 的 BackgroundJob.extend 允许在上一次委派
            # 尚未结束时用同一 task_id 追加（排队执行），这是能力本身依赖的
            # 语义；旧措辞会误导模型把这条路径当成违规。
            footer = ('\n不要为这些 agent 新建全新会话重复已完成的工作。'
                      '对同一 agent 的多次委派必须携带同一个 task_id；上一次委派'
                      '尚未结束时，追加内容会由 OpenCode 排队到同一后台任务，'
                      '不会丢失上下文。禁止不带 task_id 的并行委派——那会新建'
                      '会话并丢失上下文。\n\n')
        return header + '\n'.join(lines) + footer

    def _audit_reuse_violations(self, session_id: str, batch_id: str | None,
                                agents: list):
        """事后校验（可观测层）：复用名单内的 agent 若在父会话下出现多个
        子会话（插件未生效/静默分叉），记 warning + 批事件，不改变任务状态。"""
        if not agents:
            return
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT agent, count(*) FROM ai_chat_subtasks "
                        "WHERE root_session_id = %s AND agent = ANY(%s) "
                        "GROUP BY agent HAVING count(*) > 1",
                        (session_id, list(agents)),
                    )
                    viol = cur.fetchall()
            for agent, n in viol:
                logger.warning(
                    'subagent session reuse violated sid=%s agent=%s sessions=%d '
                    '(plugin enforcement may be inactive — OC serve restart needed '
                    'after first deploy)', session_id, agent, n)
                if batch_id:
                    from utils import batch_events
                    batch_events.append_event(
                        batch_id, 'child.reuse.violation',
                        aggregate_type='child', aggregate_id=session_id,
                        payload={'agent': agent, 'sessions': n})
        except Exception:  # noqa: BLE001
            logger.debug('reuse audit failed sid=%s', session_id, exc_info=True)

    @staticmethod
    def _check_agent(agent, directory):
        """Return an error string if `agent` can't be used as the session's
        primary agent (unknown, or a subagent), else None. Empty agent (default)
        is always OK. If OpenCode can't be queried we don't block (return None) —
        create_session will surface a real connectivity error instead."""
        agent = (agent or '').strip()
        if not agent:
            return None
        try:
            agents = opencode_client.list_agents(directory=directory) or []
            names = {a.get('name') for a in agents}
            primary = {a.get('name') for a in agents if a.get('mode') == 'primary'}
        except Exception:
            return None
        if agent in primary:
            return None
        if agent in names:
            return (f'Agent「{agent}」是 subagent，不能作为批任务的主 Agent。'
                    f'请改用 primary Agent，或在 prompt 里用 @{agent} 调用它。')
        return (f'Agent「{agent}」不存在（OpenCode 未找到）。'
                f'请确认该 Agent 已在 OpenCode 安装，或通过「预置仓库」提供给子任务。')

    @staticmethod
    def _merge_provision_config(ws: str, dest: str):
        """把预置仓库里的 agent/*.md 与 skill/ 合并进工作区 opencode.json。

        OpenCode 1.19.3 见到工作区 `.opencode/` 就会引导 `bun add @opencode-ai/plugin`
        （受限网络下 create_session 可堵 >120s）；项目根 opencode.json 不触发该
        bootstrap，且同样能被 /agent、/skill 识别（实测）。agent md 的 frontmatter
        description/mode 解析成 config.agent 项，正文作 prompt；skill 目录追加到
        config.skills.paths（绝对路径，保留多技能目录结构）。"""
        cfg_path = os.path.join(ws, 'opencode.json')
        cfg = {}
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding='utf-8') as f:
                    cfg = json.load(f)
            except (OSError, ValueError):
                cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        agent_dir = os.path.join(dest, 'agent')
        if os.path.isdir(agent_dir):
            agents = cfg.get('agent') if isinstance(cfg.get('agent'), dict) else {}
            for fn in sorted(os.listdir(agent_dir)):
                if not fn.endswith('.md'):
                    continue
                fp = os.path.join(agent_dir, fn)
                if not os.path.isfile(fp):
                    continue
                try:
                    with open(fp, encoding='utf-8') as f:
                        text = f.read()
                except OSError:
                    continue
                meta, body = {}, text
                if text.startswith('---'):
                    lines = text.splitlines()
                    end = next((i for i in range(1, len(lines))
                                if lines[i].strip() == '---'), None)
                    if end is not None:
                        for line in lines[1:end]:
                            if ':' in line:
                                k, v = line.split(':', 1)
                                meta[k.strip()] = v.strip().strip('"').strip("'")
                        body = '\n'.join(lines[end + 1:])
                entry = {}
                if meta.get('description'):
                    entry['description'] = meta['description']
                if meta.get('mode'):
                    entry['mode'] = meta['mode']
                entry['prompt'] = body.strip()
                agents[os.path.splitext(fn)[0]] = entry
            cfg['agent'] = agents
        skill_dir = os.path.join(dest, 'skill')
        if os.path.isdir(skill_dir):
            skills = cfg.get('skills') if isinstance(cfg.get('skills'), dict) else {}
            paths = skills.get('paths')
            if not isinstance(paths, list):
                paths = []
            abs_skill = os.path.abspath(skill_dir)
            if abs_skill not in paths:
                paths.append(abs_skill)
            skills['paths'] = paths
            cfg['skills'] = skills
        with open(cfg_path, 'w', encoding='utf-8') as f:
            f.write(json.dumps(cfg, ensure_ascii=False, indent=2))

    @staticmethod
    def _provision_workspace(ws: str, repo, ref):
        """Clone the batch's agent/skill repo into <ws>/.opencode-provision/ and
        merge its agents/skills into the workspace's project `opencode.json`.

        2026-12-16：OpenCode 1.19.3 见到工作区 `.opencode/` 会引导
        `bun add @opencode-ai/plugin`，受限网络下 create_session 直接堵死；
        项目配置 `opencode.json` 的 agent/skills.paths 等价可用且不触发
        bootstrap。克隆目录 `.opencode-provision/` 仅作技能磁盘载体
        （已加入工作区 .gitignore）。

        The repo root should contain `agent/` and/or `skill/`. Shallow clone; the
        cloned .git is removed afterwards. Degrades gracefully: on failure
        returns a short warning string (the run continues with the global
        agents/skills) instead of raising. Returns None on success / no-op."""
        repo = (repo or '').strip()
        if not repo:
            return None
        dest = os.path.join(ws, '.opencode-provision')
        args = ['git', 'clone', '--depth', '1']
        ref = (ref or '').strip()
        if ref:
            args += ['--branch', ref]
        args += [repo, dest]
        try:
            # 幂等：重试（首次 create_session 超时后自动重跑）时旧克隆已存在，先清掉再克隆
            if os.path.isdir(dest):
                shutil.rmtree(dest, onerror=_rm_force)
            out = subprocess.run(args, capture_output=True, timeout=180,
                                 creationflags=_NO_WINDOW)
            if out.returncode != 0:
                err = (out.stderr or b'').decode('utf-8', 'replace').strip()
                return f'预置仓库克隆失败 (rc={out.returncode}): {err[:300]}'
            gitdir = os.path.join(dest, '.git')
            if os.path.isdir(gitdir):
                shutil.rmtree(gitdir, onerror=_rm_force)  # git internals are read-only on Windows
            BatchWorker._merge_provision_config(ws, dest)
            return None
        except Exception as e:
            return f'预置仓库克隆失败: {type(e).__name__}: {e}'

    def _fetch_batch_context(self, batch_id: str) -> tuple | None:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT prompt, agent, model, provision_repo, provision_ref "
                    "FROM ai_chat_batches WHERE id = %s",
                    (batch_id,),
                )
                row = cur.fetchone()
                return (row[0], row[1] or '', row[2] or '', row[3] or '', row[4] or '') \
                    if row else None

    def _set_workspace_path(self, session_id: str, ws: str):
        """Persist workspace_path as soon as it's prepared — BEFORE the
        OpenCode session exists (which is also when the agent check can
        fail-fast). retry-failed's workspace pre-read keys off this column;
        without it, children failing pre-session keep an unregistered
        workspace that no reset would ever clean."""
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_sessions SET workspace_path = %s "
                    "WHERE id = %s", (ws, session_id))
            conn.commit()

    def _set_opencode_id(self, session_id: str, oc_session_id: str, ws: str = None):
        """Record the OpenCode session id and (so the SSE proxy can scope to it
        for live viewing) the workspace path on the child session row."""
        with get_db() as conn:
            with conn.cursor() as cur:
                if ws is not None:
                    cur.execute(
                        "UPDATE ai_chat_sessions SET opencode_session_id = %s, "
                        "workspace_path = %s WHERE id = %s",
                        (oc_session_id, ws, session_id),
                    )
                else:
                    cur.execute(
                        "UPDATE ai_chat_sessions SET opencode_session_id = %s "
                        "WHERE id = %s",
                        (oc_session_id, session_id),
                    )
            conn.commit()

    def _recover_session(self, session_id: str, ws: str, prompt: str,
                         agent: str, model: str,
                         generation: int | None = None) -> str:
        """OpenCode session 失效时（send_message 派发失败）的恢复：新建
        session + 注入历史摘要 + 更新绑定 + 重发。返回新的 opencode_session_id。

        镜像 routes/ai_chat.py::_recover_session_and_resend（M3，交互式聊天
        侧的同一个机制），共用 utils/session_history.py 的历史摘要渲染。

        恢复本身失败就直接抛，不重试——调用方 _run_one 的 except Exception
        会接住，落 failed 并带上真实的恢复失败原因；原始的派发失败原因已经
        在调用前被 logger.warning 记下，不会丢失。
        """
        new_oc = opencode_client.create_session(directory=ws)
        self._set_opencode_id(session_id, new_oc, ws)
        # M2 回修：排除键与 g 后缀 id 对齐——排除本轮提示词本身（它由
        # prompt 参数单独携带），否则当前问题既进摘要又追加一次
        suffix = f':g{generation}' if generation is not None else ''
        history = render_history_block(session_id,
                                       exclude_msg_id=f'{session_id}:user{suffix}')
        opencode_client.send_message(new_oc, (history + prompt).strip(),
                                     directory=ws, agent=agent, model=model)
        return new_oc

    def _persist_user_prompt(self, session_id: str, prompt: str,
                             generation: int | None = None):
        """Persist the child's prompt as a user message so the thread shows the
        question while the turn runs.

        M2 修复：id 以 generation 区分轮次——固定 id + ON CONFLICT DO NOTHING
        会让续跑/重试轮次的用户消息永不落库（模型收到但历史看不到）。"""
        suffix = f':g{generation}' if generation is not None else ''
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO ai_chat_messages (id, session_id, role, content) "
                        "VALUES (%s, %s, 'user', %s::jsonb) ON CONFLICT (id) DO NOTHING",
                        (f'{session_id}:user{suffix}', session_id,
                         dumps_jsonb([{'type': 'text', 'text': prompt}])),
                    )
                conn.commit()
        except Exception:
            traceback.print_exc()


    @staticmethod
    def _snapshot_assistant_ids(oc_session_id: str, directory: str) -> set:
        """continue 模式派发新提示词前的基线：该 OpenCode 会话里已存在的全部
        assistant 消息 id。_await_finished 只把基线之外的 assistant 消息当作
        本轮的完成/错误判据。OpenCode 不可达时返回空集（退回旧行为——不跳过），
        让 send_message 去报真正的连接错误。"""
        try:
            raw = opencode_client.get_messages(oc_session_id, directory=directory) or []
        except Exception:
            return set()
        return {info.get('id') for m in raw
                if (info := m.get('info') or {}).get('role') == 'assistant'
                and info.get('id')}

    def _await_finished(self, oc_session_id: str, sid: str,
                        directory: str = '',
                        on_progress=None,
                        baseline_ids: set | None = None,
                        lease_lost: 'threading.Event | None' = None,
                        batch_id: str | None = None) -> tuple[str | None, dict | None]:
        """Poll until the latest assistant message reports finished.

        Returns (preview_first_line, full_message_dict). The full message is
        what gets persisted to ai_chat_messages so the user can read the
        conversation via the 查看 button on the batch dashboard.

        `on_progress` (optional) is called at most every PROGRESS_PERSIST_SEC
        while the turn runs, so callers can persist the conversation live off the
        same REST poll. Best-effort: an error there never aborts the wait.

        `sid` (the child's own ai_chat_sessions.id) is checked once per poll for
        cancel_requested — a caller-triggered cancel. When set, aborts the
        OpenCode session (best-effort) and raises _SessionCancelled so _run_one
        can mark the child 'cancelled' instead of waiting out the full timeout.

        `baseline_ids` (continue mode): assistant message ids that existed
        BEFORE this turn's prompt was dispatched. The previous turn's last
        message is still terminal (completed, or aborted-with-error) until the
        new turn's first message shows up — without the baseline the first poll
        would read that stale message and instantly "finish" (or _TurnFailed)
        a turn that just started.

        卡死防线（无人值守三件套，见类常量注释）：
        - question 自动拒绝：模型用 question 工具提问会挂起回合，周期性检查并
          自动拒绝（_reject_pending_questions）；
        - 工具卡死看门狗：工具调用的签名冻结超过 TOOL_STALL_TIMEOUT_SEC 且
          没有活跃子代理作保 → abort + 失败（reason='tool stuck'）；
        - 原有 STALL 看门狗不变：工具在跑就算进展，只有真冻结才触发。

        完成语义（2026-11-03 生产分叉修复：子会话还在跑、状态已 completed）：
        finished 不再是单点判定——须连续 FINISH_CONFIRM_POLLS 个轮询成立且
        assistant 消息 id 集合不变（tool-calls 裁决间隙 / autocontinue 与
        「回合真结束」的单点快照不可区分），放行后经 _finish_with_guarantee
        先止血 abort（幂等）再终拉对账，保证「completed ⟹ OC 回合已终结」。
        """
        cap = self.SESSION_TIMEOUT_SEC
        deadline = (time.time() + cap) if cap and cap > 0 else None   # None = no hard cap
        last_preview = None
        last_message = None
        last_sig = None
        last_progress_at = time.time()
        last_persist_at = 0.0
        last_q_check = 0.0
        poll_failed_since: float | None = None
        tool_stall_start: float | None = None
        child_sigs: dict = {}
        first = True
        # 完成稳定窗状态：候选 id 集合 + 连续成立计数（见 docstring 完成语义）。
        cand_ids: frozenset | None = None
        cand_polls = 0
        # 后台子代理等待起点：首次发现「父回合已完结但 job 未收口」时记下，
        # 由 BACKGROUND_WAIT_TIMEOUT_SEC 单独计时（不占用 stall 看门狗）。
        background_wait_since: float | None = None
        while deadline is None or time.time() < deadline:
            # F3/F4：租约心跳线程判定执行权易主时静默放手——不 abort（接管
            # 者可能正在复用该 OpenCode 会话，与 _LeaseLost 处理器语义一致）、
            # 不写终态（fencing 会拒绝），新 owner 的对账/轮询负责收口。
            if lease_lost is not None and lease_lost.is_set():
                raise _LeaseLost()
            stop = self._stop_requested(sid)
            if stop:
                try:
                    opencode_client.abort_session(oc_session_id, directory=directory)
                except Exception:
                    traceback.print_exc()
                raise _SessionCancelled() if stop == 'cancel' else _SessionPaused()
            msgs = opencode_client.list_messages(oc_session_id,
                                                 directory=directory) or []
            now = time.time()
            # 通道故障（REST 异常 / 消息列表恒空，见 facade poll_error）：
            # 读不到 ≠ 会话无进展——跳过一切基于快照的判定（finish/看门狗），
            # 持续超过 STALL 阈值才报 poll unreachable（网络故障不再被伪装成
            # stalled「无进展」误报，语义可分）。
            poll_err = msgs[0].get('poll_error') if msgs else None
            if poll_err:
                if poll_failed_since is None:
                    poll_failed_since = now
                elif now - poll_failed_since > self.STALL_TIMEOUT_SEC:
                    # 判死必须真死（对齐 stalled 路径）：best-effort abort——
                    # 目录错位/REST 恢复窗口内可能成功；不可达时为 no-op。
                    try:
                        opencode_client.abort_session(oc_session_id,
                                                      directory=directory)
                    except Exception:
                        traceback.print_exc()
                    raise _SessionTimeout(
                        int(now - poll_failed_since),
                        reason='poll unreachable',
                        diagnosis={'pollError': poll_err})
                time.sleep(self.POLL_INTERVAL_SEC)
                continue
            poll_failed_since = None
            if now - last_q_check >= self.QUESTION_CHECK_INTERVAL:
                last_q_check = now
                # 子代理会话的询问一并扫：它阻塞的是父回合的 task 工具，而
                # 工具卡死看门狗会因为「子代理作保」顺延——不扫就没人管它。
                sub_sids = set(self._running_task_children(msgs, baseline_ids))
                self._reject_pending_questions(oc_session_id, directory=directory,
                                               extra_sids=sub_sids)
                self._reject_pending_permissions(oc_session_id, directory=directory,
                                                 extra_sids=sub_sids)
            if on_progress and now - last_persist_at >= self.PROGRESS_PERSIST_SEC:
                try:
                    on_progress()
                except Exception:
                    traceback.print_exc()
                last_persist_at = time.time()
            active_tool = False
            finished_now = False
            turn_last = None      # 本轮自己的最后一条 assistant（盲区判定用）
            for m in reversed(msgs):
                if m.get('role') == 'assistant':
                    if baseline_ids and m.get('id') in baseline_ids:
                        continue  # message from before this (continued) turn
                    last_preview = self._preview_from(m)
                    last_message = m
                    turn_last = m
                    # OpenCode 明说这一轮挂了 —— 立刻带着原因失败，不要等 STALL。
                    # 放在 finished 判断之前：出错的消息有时也会带上终态 finish，
                    # 那种情况下当成"成功"会更糟（子任务标 completed、输出为空）。
                    if m.get('error'):
                        raise _TurnFailed(m['error'])
                    if m.get('finished'):
                        # 不再单点返回：进入稳定窗（tool-calls 裁决间隙 /
                        # autocontinue 与「回合真结束」此刻的快照不可区分）。
                        finished_now = True
                    # The model is mid tool-call (incl. delegating to a subagent
                    # via the `task` tool) — it's working, not stalled.
                    if m.get('running_tool') or m.get('finish') in ('tool-calls', 'tool_use'):
                        active_tool = True
                    break
            # 完成稳定窗：连续 FINISH_CONFIRM_POLLS 个轮询 finished 成立且
            # 本轮 assistant id 集合不变才放行；期间冒新消息（集合变化）计数
            # 重置、判定失效（最后一条不 finished）候选清空。
            if finished_now:
                cur_ids = frozenset(
                    x.get('id') for x in msgs
                    if x.get('role') == 'assistant' and x.get('id') is not None
                    and not (baseline_ids and x.get('id') in baseline_ids))
                if cand_ids == cur_ids:
                    cand_polls += 1
                else:
                    cand_ids, cand_polls = cur_ids, 1
                if cand_polls >= self.FINISH_CONFIRM_POLLS:
                    # 后台子代理门（OC 1.19.3 实验能力）：父回合完结不等于
                    # child 完结——后台 job 可能仍在跑，或刚回注、父会话还没
                    # 回应。只有消息里真的出现过 background 标记才做这一步
                    # （无 background 的批 child 零额外 REST）。
                    has_bg = self._background_enabled and _has_background_marker(msgs)
                    background_pending = False
                    if has_bg:
                        background_pending, background_wait_since, _bg = \
                            self._background_gate(
                                oc_session_id, sid, directory,
                                batch_id=batch_id,
                                wait_since=background_wait_since)
                    if background_pending:
                        # 延后收口：抑制 180s stall 看门狗，由后台等待上限
                        # 单独约束（超时会 abort 父+子并抛可重试超时）。
                        last_progress_at = now
                    else:
                        try:
                            return self._finish_with_guarantee(
                                oc_session_id, sid, directory, msgs, baseline_ids,
                                last_preview, last_message, cand_ids=cand_ids,
                                lease_lost=lease_lost, batch_id=batch_id,
                                check_background=has_bg)
                        except _BackgroundPending:
                            # 确认后几毫秒内 job 又起来：回到等待，绝不按完成
                            # 或失败收口。下一轮由 _background_gate 计时/超时。
                            if background_wait_since is None:
                                background_wait_since = now
                            last_progress_at = now
            else:
                cand_ids, cand_polls = None, 0
            # Watchdogs. 签名变化 = 有进展：重置两个计时器。工具在跑但父级输出
            # 冻结时，no-progress 看门狗保持安静（既有限制），同时给这个纹丝
            # 不动的工具调用单独计时（tool-stuck 看门狗）。
            sig = self._progress_signature(msgs)
            if first or sig != last_sig:
                first = False
                last_sig = sig
                last_progress_at = now
                tool_stall_start = now if active_tool else None
            elif active_tool:
                last_progress_at = now
                if (self.TOOL_STALL_TIMEOUT_SEC > 0
                        and tool_stall_start is not None
                        and now - tool_stall_start > self.TOOL_STALL_TIMEOUT_SEC):
                    if sid in self._gate_checking:   # _gate_checking 存的是内部 sid
                        tool_stall_start = now   # 委派级判官核对中：豁免
                    elif self._subagent_progressing(msgs, baseline_ids, directory,
                                                  child_sigs):
                        tool_stall_start = now   # 子代理还活着：顺延等待
                    else:
                        # 卡死的工具调用：先 abort（别让 OpenCode 继续空转烧
                        # token）再失败，带着可读原因与判定现场。
                        try:
                            opencode_client.abort_session(oc_session_id, directory=directory)
                        except Exception:
                            traceback.print_exc()
                        raise _SessionTimeout(
                            int(now - tool_stall_start), reason='tool stuck',
                            diagnosis=self._stall_diagnosis(
                                msgs, baseline_ids, last_sig,
                                directory, oc_session_id))
            elif now - last_progress_at > self.STALL_TIMEOUT_SEC:
                # 思考盲区分层（2026-11-04 生产误报）：OpenCode 不流式落盘
                # reasoning，单次思考 >STALL 的活回合在轮询视角与真死不可
                # 区分。盲区形态（step 进行中 / 无任何实质 part）改用更长的
                # THINKING 阈值；其余冻结（已有输出后卡死）维持 STALL 秒杀。
                frozen = now - last_progress_at
                blindspot = self._thinking_blindspot(turn_last)
                limit = (self.THINKING_STALL_TIMEOUT_SEC
                         if blindspot and self.THINKING_STALL_TIMEOUT_SEC > 0
                         else self.STALL_TIMEOUT_SEC)
                if frozen > limit:
                    # 子代理作保（对齐 tool-stuck 分支语义，范围扩到全消息）：
                    # 新消息插队后旧消息里仍在跑的 task 委派不在最后一条上，
                    # 父签名冻结走不到 active_tool 豁免——但子代理自己的消息
                    # 还在推进时这不是死回合，顺延等待。
                    if self._children_progressing(
                            self._any_running_task_children(msgs, baseline_ids),
                            directory, child_sigs):
                        last_progress_at = now
                    else:
                        # 判死必须真死：不 abort 的话原回合在 OpenCode 里继续跑、
                        # 继续输出甚至完成——与任务行 failed 状态分裂（生产实测
                        # 「报 181 秒无进展但会话还在继续输出」，2026-11-03）。对齐
                        # tool-stuck 路径的 abort（先停掉别空转烧 token）；若判定后
                        # 走自动重试，continue_prompt 发进被 abort 的会话继续，同
                        # tool-stuck 的既有语义。
                        try:
                            opencode_client.abort_session(oc_session_id,
                                                          directory=directory)
                        except Exception:
                            traceback.print_exc()
                        raise _SessionTimeout(
                            int(frozen),
                            reason='stalled (no progress)',
                            diagnosis=self._stall_diagnosis(
                                msgs, baseline_ids, last_sig, directory,
                                oc_session_id))
            time.sleep(self.POLL_INTERVAL_SEC)
        # 硬上限到点时若稳定窗已有 ≥1 次确认（回合实际已完结、只差确认轮询），
        # 按完成收口而不是超时——稳定窗不应把最后一刻完成的回合误判成超时失败。
        if cand_polls >= 1:
            has_bg = self._background_enabled and _has_background_marker(msgs)
            if has_bg:
                pending, background_wait_since, bg = self._background_gate(
                    oc_session_id, sid, directory, batch_id=batch_id,
                    wait_since=background_wait_since)
                if pending:
                    # 会话硬上限优先于后台等待：先中止后台子会话，再按硬上限
                    # 失败，避免「行已终态、后台还在烧 token」。
                    if bg:
                        self._abort_background_jobs(bg, oc_session_id,
                                                    directory=directory)
                    raise _SessionTimeout(self.SESSION_TIMEOUT_SEC)
            try:
                return self._finish_with_guarantee(
                    oc_session_id, sid, directory, msgs, baseline_ids,
                    last_preview, last_message, cand_ids=cand_ids,
                    lease_lost=lease_lost, batch_id=batch_id,
                    check_background=has_bg)
            except _BackgroundPending:
                try:
                    bg = opencode_client.background_state(
                        oc_session_id, directory=directory)
                    if bg:
                        self._abort_background_jobs(bg, oc_session_id,
                                                    directory=directory)
                except Exception:
                    pass
                raise _SessionTimeout(self.SESSION_TIMEOUT_SEC)
        raise _SessionTimeout(self.SESSION_TIMEOUT_SEC)

    def _finish_with_guarantee(self, oc_session_id: str, sid: str,
                               directory: str, msgs: list,
                               baseline_ids: set | None,
                               last_preview, last_message, *,
                               cand_ids: 'frozenset | None',
                               lease_lost, batch_id: str | None,
                               check_background: bool = False):
        """完成放行的三重保证（不变式：completed ⟹ OC 回合已终结）。

        1. 租约检查：失守则不 abort（接管者可能正在复用该 OpenCode 会话，
           与 _LeaseLost 处理器/F4 语义一致），交回上层静默放手；
        2. 后台 job 竞态复查（仅 check_background=True）：稳定窗确认后、abort
           前再拉一次后台状态；仍有未收口 job 就抛 _BackgroundPending 交回
           轮询，绝不在后台还活着时 abort/收口；
        3. 止血 abort：best-effort abort 主会话与在跑的 task 子代理。回合真
           结束时为幂等 no-op（routes/ai_chat.py abort 端点的幂等契约），
           判定过早时杀死 zombie——这是不变式的硬保证，异常只记日志；
        4. 终拉对账：abort 后再拉一次消息——id 集合比候选判定时刻多 =
           判定过早实锤（新消息已被 abort 杀掉），记 child.premature_finish
           事件把静默分叉变成可取证证据；返回值刷新为终拉里更完整的最后
           一条 assistant。终拉失败不阻塞完成（回退候选时刻的快照）。
        """
        if lease_lost is not None and lease_lost.is_set():
            raise _LeaseLost()
        if check_background and self._background_enabled:
            try:
                bg = opencode_client.background_state(
                    oc_session_id, directory=directory)
            except Exception:  # noqa: BLE001 —— 复查失败不阻塞完成
                bg = None
            if bg and (bg.get('pending') or bg.get('awaiting_reply')):
                raise _BackgroundPending()
        if self.ABORT_ON_FINISH:
            for target in [oc_session_id] + self._running_task_children(
                    msgs, baseline_ids):
                try:
                    opencode_client.abort_session(target, directory=directory)
                except Exception:  # noqa: BLE001 —— 止血是 best-effort
                    logger.warning('[finish-guarantee] abort %s failed sid=%s',
                                   target, sid, exc_info=True)
        try:
            final = opencode_client.list_messages(oc_session_id,
                                                  directory=directory) or []
        except Exception:  # noqa: BLE001 —— 对账失败不阻塞完成
            logger.warning('[finish-guarantee] final pull failed sid=%s '
                           '(fallback to confirmed snapshot)', sid)
            return last_preview, last_message
        final_ids = frozenset(
            x.get('id') for x in final
            if x.get('role') == 'assistant' and x.get('id') is not None
            and not (baseline_ids and x.get('id') in baseline_ids))
        grew = sorted(final_ids - (cand_ids or frozenset()))
        if grew:
            logger.warning('[finish-guarantee] premature completion sid=%s: '
                           'messages appeared after confirmation %s (aborted)',
                           sid, grew)
            if batch_id:
                try:
                    from utils import batch_events
                    batch_events.append_event(
                        batch_id, 'child.premature_finish',
                        aggregate_type='session', aggregate_id=sid,
                        payload={'session_id': sid, 'newMessages': grew,
                                 'confirmedIds': sorted(cand_ids or ())})
                except Exception:  # noqa: BLE001 —— 取证 best-effort
                    logger.warning('[finish-guarantee] premature event failed '
                                   'sid=%s', sid, exc_info=True)
        for m in reversed(final):
            if m.get('role') != 'assistant':
                continue
            if baseline_ids and m.get('id') in baseline_ids:
                continue
            return self._preview_from(m), m
        return last_preview, last_message

    @staticmethod
    def _has_substantive_part(msg: dict) -> bool:
        """消息里是否有 REST 可见的实质内容（非空 text/reasoning 或工具
        part）——思考盲区判定的底座：OpenCode 思考期间这些全都不存在。"""
        content = msg.get('content') or []
        return any(
            ((p.get('type') in ('text', 'reasoning') and p.get('text'))
             or p.get('type') == 'tool_use')
            for p in content if isinstance(p, dict))

    @staticmethod
    def _thinking_blindspot(turn_last: dict | None) -> bool:
        """本轮是否处于「思考盲区」：OpenCode 只在 step 结束时一次性落盘
        reasoning 文本（实测 68s 的思考期间 part/message/session 的 REST
        视角全部零增量），思考进行中的回合与 provider 真死在轮询视角不可
        区分——只能识别形态、拉长阈值，不能免除判死。

        形态二选一：
        1. step 进行中（step-start 已落盘、step-finish 未落）——新版 OC
           信号，消息里即便已有旧 step 的 text/tool part 也算；
        2. 最后一条消息无任何实质 part（无非空 text/reasoning、无
           tool_use）且未终结未报错——涵盖回合刚派发还没首条消息、以及
           旧版 OC（无 step 标记）纯思考的兜底。"""
        if turn_last is None:
            return True     # 首条 assistant 还没落：模型在思考/网关在排队
        if turn_last.get('error') or turn_last.get('finished'):
            return False
        if turn_last.get('step_active'):
            return True
        return not BatchWorker._has_substantive_part(turn_last)

    @staticmethod
    def _progress_signature(msgs: list) -> tuple:
        """A cheap proxy for forward progress: (#assistant messages, total text
        length, tool activity, open steps). Changes whenever the model emits a
        new message, more text, OR a tool advances (new tool call / status
        change / growing output) — so a delegating subagent (a long-running
        `task` tool) counts as progress instead of looking 'stalled'.
        step 标记同样算进展：step-start 在 step 开始瞬间落盘、step-finish 在
        结束时落盘（reasoning 文本只在 step 结束时一次性可见），多回合
        「思考→工具→再思考」的每个 step 边界都会刷新冻结计时。"""
        count = 0
        total_text = 0
        tool_sig: list = []
        open_steps = 0
        for m in msgs:
            if m.get('role') == 'assistant':
                count += 1
                if m.get('step_active'):
                    open_steps += 1
                for p in (m.get('content') or []):
                    if p.get('type') in ('text', 'reasoning'):
                        total_text += len(p.get('text') or '')
                    elif p.get('type') == 'tool_use':
                        tool_sig.append((p.get('name'), p.get('status'),
                                         p.get('output_len') or 0))
        return (count, total_text, tuple(tool_sig), open_steps)

    def _stall_diagnosis(self, msgs: list, baseline_ids: set | None,
                         last_sig, directory: str,
                         oc_session_id: str) -> dict:
        """STALL / 工具卡死触发瞬间的判定现场快照。

        回答三问（事后区分「provider 真死 / 平台轮询看不见 / ask 挂起没被
        自动拒」的一手证据）：当时最后一条 assistant 消息长什么样（finish/
        running_tool/工具 part 状态）、有没有 pending question/permission、
        最后一次进度签名是什么。纯读取 + 防御式 REST 计数——诊断绝不能再
        炸失败路径本身，任何异常都降级为缺键。"""
        d: dict = {}
        try:
            d['msgCount'] = len(msgs)
            for m in reversed(msgs):
                if m.get('role') != 'assistant':
                    continue
                if baseline_ids and m.get('id') in baseline_ids:
                    continue  # continue 模式：上一回合的旧消息不算本轮现场
                d['lastMsgId'] = m.get('id')
                d['finish'] = m.get('finish')
                d['runningTool'] = bool(m.get('running_tool'))
                d['stepActive'] = bool(m.get('step_active'))
                err = m.get('error')
                if err:
                    d['msgError'] = (err.get('name')
                                     if isinstance(err, dict) else str(err))
                parts = [p for p in (m.get('content') or [])
                         if isinstance(p, dict) and p.get('type') == 'tool_use']
                d['toolParts'] = [{'name': p.get('name'), 'status': p.get('status')}
                                  for p in parts[-5:]]   # 最近 5 个，防长尾
                # 思考盲区标志（2026-11-04）：事后区分「盲区误杀（真在思考）」
                # 与「有输出后真死」——前者 emptyParts/stepActive 为真。
                d['emptyParts'] = not self._has_substantive_part(m)
                break
            if last_sig is not None:
                d['sig'] = str(last_sig)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        # pending ask 计数走独立端点（消息列表里看不到），连同正在跑的
        # 子代理会话一起扫——子代理的提问挂起的是父回合的 task 工具。
        accepted = {oc_session_id}
        try:
            accepted |= set(self._running_task_children(msgs, baseline_ids))
        except Exception:  # noqa: BLE001
            pass
        try:
            qs = opencode_client.list_questions(directory=directory) or []
            d['pendingQuestions'] = sum(
                1 for q in qs
                if isinstance(q, dict) and q.get('sessionID') in accepted)
        except Exception:  # noqa: BLE001
            pass
        try:
            ps = opencode_client.list_permissions(directory=directory) or []
            d['pendingPermissions'] = sum(
                1 for p in ps
                if isinstance(p, dict) and p.get('sessionID') in accepted)
        except Exception:  # noqa: BLE001
            pass
        return d

    @staticmethod
    def _content_from_parts(parts, subtask_status: dict | None = None,
                            subtask_id_map: dict | None = None,
                            subtask_segments: dict | None = None) -> list:
        """Map one OpenCode message's parts to persisted typed content: text +
        tool_use + subtask_use (matches interactive build_content + the
        AiContentPart schema). Drops reasoning/step markers. 委托给
        utils.opencode_parts.map_part（chat_persist.py 共用同一份映射）；空文本
        的过滤保留在这里——这是原有实现的分工，map_part 本身不过滤。`subtask`
        part 自 Task 5 起放行给 map_part：批任务路径每次都重新拉取完整消息列表
        （REST 快照式，见 `_persist_conversation`/`_collect_subtasks`），调用方
        总能传入当前整棵子代理树算好的 `subtask_status`，所以占位气泡不会像
        Task 4/5 接入前那样卡死在默认的 'running'。`subtask_id_map` 把 subtask
        part 的 id 映射到正确的子会话 sessionID（修复 SubtaskPart.sessionID
        实际是父会话的 bug）。"""
        from utils.opencode_parts import map_part
        # /command 路径同一消息里 subtask part 与 tool:'task' part 并存且指向
        # 同一子会话：subtask part 的占位元数据（agent/description）更准确，
        # 先收集，tool part 派生的占位去重时让位。
        subtask_by_child = {}
        for p in (parts or []):
            if p.get('type') == 'subtask':
                mapped = map_part(p, subtask_status=subtask_status,
                                  subtask_id_map=subtask_id_map,
                                  subtask_segments=subtask_segments)
                if mapped:
                    subtask_by_child[mapped['subtaskId']] = mapped
        out = []
        seen_subtask_ids = set()
        for p in (parts or []):
            if p.get('type') not in ('text', 'tool', 'subtask', 'reasoning'):
                continue
            mapped = map_part(p, subtask_status=subtask_status,
                              subtask_id_map=subtask_id_map,
                              subtask_segments=subtask_segments)
            if mapped is None:
                continue
            if mapped['type'] in ('text', 'reasoning') and not mapped['text'].strip():
                continue
            if mapped['type'] == 'subtask_use':
                mapped = subtask_by_child.get(mapped['subtaskId'], mapped)
                if mapped['subtaskId'] in seen_subtask_ids:
                    continue
                seen_subtask_ids.add(mapped['subtaskId'])
            # OpenCode 有时把一段连续推理拆成很多个短小的 reasoning part
            # （各自独立 id，每个只有一两个 token），不是复用同一个 id 增量
            # 续写——原样一个 part 一个 content 条目会渲成一长串「思考完成」
            # 气泡（同一处理见 chat_persist.py::_flatten_scope）。相邻的直接
            # 拼进上一条，不留分隔符；中间隔了别的 part 类型才算另一段。
            if mapped['type'] == 'reasoning' and out and out[-1]['type'] == 'reasoning':
                out[-1]['text'] += mapped['text']
                continue
            out.append(mapped)
        return out

    @staticmethod
    def _preview_from(message: dict) -> str | None:
        for part in (message.get('content') or []):
            if part.get('type') == 'text' and part.get('text'):
                t = part['text'].strip().splitlines()
                return (t[0] if t else '')[:200]
        return None

    def _collect_subtasks(self, messages: list, known: dict, child_messages: dict,
                          parent_depth: int, parent_sid: str | None, directory: str):
        """阶段一（只发现、不持久化）：递归扫描 messages 里的子代理，拉取
        每一个的自己的消息、算出它自己的状态，全部记进 known/child_messages。
        `known` 在递归调用之间原地累积（同一个字典对象一路传下去），既防止
        重复处理同一个子代理，也是深度判断的依据。持久化留到阶段二统一做——
        必须先拿到整棵树的完整状态快照，各层的占位气泡才能在同一次持久化里
        全部用上最新状态，不会出现"父级先写了、子代理的状态后来才算出来"
        这种顺序问题。"""
        newly = discover_subtasks(messages, known, parent_depth, parent_sid)
        for sid, info in newly.items():
            known[sid] = info
            try:
                msgs = opencode_client.get_messages(sid, directory=directory) or []
            except Exception:
                msgs = []
            status, error = subtask_status_from_messages(msgs)
            info['status'] = status
            info['error'] = error
            child_messages[sid] = msgs
            self._collect_subtasks(msgs, known, child_messages, info['depth'], sid, directory)

    def _write_subtask(self, root_session_id: str, subtask_id: str, info: dict,
                       subtask_status: dict, child_messages: list,
                       subtask_id_map: dict | None = None,
                       turn_no: int = 0, turn_label: str = '',
                       reuse_agents: list | None = None):
        """阶段二：把一个子代理的摘要行 + 它当前拉到的全部消息 upsert 进库。
        `subtask_status` 是整棵树的完整状态快照（阶段一算好的），传给
        `_content_from_parts` 让这个子代理自己内容里（如果有）更深一层的
        占位气泡也能用上最新状态——跟顶层的处理方式统一。`subtask_id_map` 把
        subtask part 的 id 映射到正确的子会话 sessionID。

        会话复用（subagent_reuse）相关：
        - turn_segments：子会话里每条 user 消息 = 一次委派任务（边界）。按
          user 消息序号（跨拉取稳定）合并任务段 {ord, turn, label, firstMsgId}；
        - ai_subagent_pins：复用名单内的 agent，把最新子会话 id 登记为锚点
          （与服务端持久化双保险；OC 插件 after 回调是主登记路径）。"""
        with get_db() as conn:
            cur = conn.cursor()
            # 既有任务段提前读出：assistant 消息里的嵌套 subtask_use 需要
            # segmentCount（气泡头徽标），段合并也复用这一份
            cur.execute("SELECT turn_segments FROM ai_chat_subtasks WHERE id = %s",
                        (subtask_id,))
            row = cur.fetchone()
            segments = (row and row[0]) or []
            subtask_segments = {subtask_id: segments}
            cur.execute(
                "INSERT INTO ai_chat_subtasks "
                "  (id, root_session_id, parent_subtask_id, agent, description, status, "
                "   error_message, completed_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, "
                "        CASE WHEN %s IN ('completed','failed') THEN now() ELSE NULL END) "
                "ON CONFLICT (id) DO UPDATE SET "
                "  status = EXCLUDED.status, error_message = EXCLUDED.error_message, "
                "  completed_at = COALESCE(ai_chat_subtasks.completed_at, EXCLUDED.completed_at)",
                (subtask_id, root_session_id, info.get('parent_id'), info.get('agent'),
                 info.get('description'), info['status'], info.get('error'), info['status']),
            )
            user_ords = []   # (ordinal, mid, label) —— 任务段边界
            ordinal = 0
            for m in child_messages:
                minfo = m.get('info') or {}
                role = minfo.get('role')
                if role == 'user':
                    texts = [p.get('text', '') for p in (m.get('parts') or [])
                             if p.get('type') == 'text' and (p.get('text') or '').strip()]
                    if not texts:
                        continue
                    content = [{'type': 'text', 'text': t} for t in texts]
                    mid = minfo.get('id') or f'{subtask_id}:u:{ordinal}'
                    cur.execute(
                        "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content) "
                        "VALUES (%s, %s, 'user', %s) "
                        "ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content",
                        (mid, subtask_id, dumps_jsonb(content)),
                    )
                    user_ords.append((ordinal, mid, (texts[0] or '')[:80]))
                    ordinal += 1
                    continue
                if role != 'assistant':
                    continue
                content = self._content_from_parts(m.get('parts'), subtask_status,
                                                   subtask_id_map, subtask_segments)
                if not content:
                    continue
                mid = minfo.get('id') or f'{subtask_id}:a:{id(m)}'
                # 轮次 meta 与根会话同源（2026-10-12）：子代理推理耗时是性能
                # 分析「子代理内部推理段」的数据前提——此前子代理消息从不写
                # meta，推理段永远只能靠工具间隙推导。with_anchor：批路径的
                # 行是回合结束后才写的，startedAt（消息自身起始）才是嵌套
                # 窗口的合法起点。
                meta = public_meta(meta_from_info(minfo, m.get('parts')),
                                   with_anchor=True)
                cur.execute(
                    "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content, meta) "
                    "VALUES (%s, %s, 'assistant', %s, %s) "
                    "ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content, "
                    "  meta = COALESCE(EXCLUDED.meta, ai_chat_subtask_messages.meta)",
                    (mid, subtask_id, dumps_jsonb(content),
                     dumps_jsonb(meta) if meta else None),
                )
            # 任务段合并：子会话内新增的 user 消息（按序号判新）→ 追加任务段
            if user_ords:
                covered = {seg.get('ord') for seg in segments}
                for ord_i, mid, label in user_ords:
                    if ord_i in covered:
                        continue
                    segments.append({
                        'ord': ord_i,
                        # turn = 该子代理会话的第几轮委派（段数序号）。不用
                        # execution_generation——它跨重试/重新执行单调累加，
                        # 重新执行清行后首段会被记成"第 N 轮派发"（生产实测
                        # 第 7 轮），与"重新执行=全新一轮从第 1 轮计"相悖。
                        'turn': len(segments),
                        'label': label or (turn_label or '')[:80],
                        'firstMsgId': mid,
                        'startedAt': _now_iso(),
                    })
                cur.execute("UPDATE ai_chat_subtasks SET turn_segments = %s::jsonb "
                            "WHERE id = %s",
                            (dumps_jsonb(segments, ensure_ascii=False), subtask_id))
            # 复用锚点登记（双保险；OC 插件 after 回调是主路径）
            agent_name = info.get('agent')
            if agent_name and reuse_agents and agent_name in reuse_agents:
                cur.execute(
                    "INSERT INTO ai_subagent_pins "
                    "  (id, root_session_id, batch_id, agent, task_id) "
                    "VALUES (%s, %s, (SELECT batch_id FROM ai_chat_sessions "
                    "          WHERE id = %s), %s, %s) "
                    "ON CONFLICT (root_session_id, agent) DO UPDATE SET "
                    "  task_id = EXCLUDED.task_id, updated_at = NOW()",
                    # 主键用随机值：真正的幂等键是 (root_session_id, agent)
                    # 唯一索引——OC 子会话 id 前 8 字符跨批次常相同，不能入主键
                    ('spin_' + uuid.uuid4().hex,
                     root_session_id, root_session_id, agent_name, subtask_id),
                )
            conn.commit()

    def _persist_conversation(self, session_id: str, prompt: str,
                              oc_session_id: str, assistant_msg: dict | None,
                              directory: str = '',
                              generation: int | None = None,
                              force: bool = False,
                              turn_label: str = '',
                              reuse_agents: list | None = None):
        """Persist the FULL conversation: the user prompt + every assistant
        message (mapped to text + tool_use parts) read from OpenCode's REST
        message list, so the batch child's thread shows tool bubbles like an
        interactive session. Falls back to `assistant_msg` if REST yields none.

        Idempotent — the user row uses a deterministic id and each assistant row
        is keyed on its OpenCode message id (ON CONFLICT DO UPDATE), so calling
        this repeatedly while a turn runs upserts the growing conversation
        instead of duplicating it (that's how the live view is driven).
        Best-effort; never raises.

        P0 stale-write 防线（spec §6.3）：传了 generation 时校验子会话仍在
        running 且代数未变——retry/reexecute 换代后，旧 turn 的迟到进度快照
        不再写入，避免旧回合消息污染新回合的对话历史。"""
        if generation is not None:
            from utils import batch_repo
            st = batch_repo.read_child_control_state(session_id)
            if st and (st['status'] != 'running'
                       or st['execution_generation'] != generation):
                logger.info('stale persist skipped sid=%s gen=%s current=%s/%s',
                            session_id, generation, st['status'],
                            st['execution_generation'])
                return
        try:
            import json as _json
            raw = []
            try:
                raw = opencode_client.get_messages(oc_session_id, directory=directory) or []
            except Exception:
                raw = []

            # 快照短路（2026-09-30 批满负载优化）：消息列表与上次持久化完全
            # 一致时跳过整棵子代理树的 REST 重拉与全量 upsert——稳定期（长
            # 工具执行）的周期持久化从每次全量工作退化为一次哈希比较。收尾
            # 持久化传 force=True 不短路。
            # 委派豁免（2026-10-12）：sig 只哈希根会话消息，而委派执行期根
            # 静止（task part 停在 running）——按 sig 短路会把子代理树的
            # 重拉一并跳过，子代理消息直到委派完成才一次性落库（子代理气泡
            # 无实时内容，生产报告 + 真批任务实测）。上次快照含未终态 task
            # part 时照常全量拉取；发现/内容延迟随之收敛到 ≤1 个进度周期。
            sig = _json.dumps(raw, ensure_ascii=False, default=str)
            if not force and self._persist_sig.get(session_id) == sig \
                    and not self._persist_open_delegation.get(session_id):
                return
            self._persist_sig[session_id] = sig
            self._persist_open_delegation[session_id] = _raw_has_open_delegation(
                raw, include_background=self._background_enabled)

            # 阶段一：递归发现整棵子代理树 + 各自的当前状态。
            known: dict = {}
            child_messages: dict = {}
            self._collect_subtasks(raw, known, child_messages, parent_depth=0,
                                   parent_sid=None, directory=directory)
            subtask_status = {sid: info['status'] for sid, info in known.items()}
            # subtask part 的 id -> 正确的子会话 sessionID（修复 SubtaskPart.sessionID
            # 实际是父会话的 bug）：发现阶段已经把 _part_id 记进了 info。
            subtask_id_map = {info['_part_id']: sid for sid, info in known.items()
                              if info.get('_part_id')}

            # F1（P0 spec §8.2）：先 upsert 每个子代理自己的 ai_chat_subtasks
            # 行，再写子代理的工具账本——agent_tool_calls.subtask_id 外键指向
            # ai_chat_subtasks(id)，旧顺序（先账本后建行）让首次出现的子代理
            # INSERT 违反 FK、账本缺口 → 门禁被误判 inconclusive。先落行/
            # 消息再落顶层，占位气泡不会有哪一层状态落后。
            for sid, info in known.items():
                self._write_subtask(session_id, sid, info, subtask_status,
                                    child_messages.get(sid, []), subtask_id_map,
                                    turn_no=generation or 0,
                                    turn_label=turn_label,
                                    reuse_agents=reuse_agents)
            # 委派级门禁（2026-09-30）：定向 verifier 组在名单内子代理全部
            # 终态时提前判定；未开 gate_retry 且不过 → 置 cancel_requested
            # 立即停止（用户语义：校验不过别让它继续跑完整轮）。
            if reuse_agents or True:   # 定向组不依赖 subagent_reuse 名单
                self._maybe_check_delegation_gate(session_id, directory, known,
                                                  raw=raw)
            # 顶层内容里的嵌套 subtask_use 带 segmentCount（气泡徽标）——
            # 必须在 _write_subtask 合并任务段之后读，才是本次持久化的最新值
            subtask_segments: dict = {}
            if known:
                try:
                    with get_db() as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                "SELECT id, turn_segments FROM ai_chat_subtasks "
                                "WHERE id = ANY(%s)", (list(known.keys()),))
                            for rid, segs in cur.fetchall():
                                if segs:
                                    subtask_segments[rid] = segs
                except Exception:  # noqa: BLE001
                    pass

            # 动作账本（设计 §5.1）：根会话与每个子代理的 tool part 落账。
            # best-effort：失败置健康标记，终态门禁按 inconclusive 处理，
            # 不算未到位也不静默放行。
            ledger_ok = agent_ledger.record_messages(
                oc_session_id, raw, root_session_id=session_id,
                get_db=get_db)
            for child_sid, child_msgs in child_messages.items():
                child_agent = (known.get(child_sid) or {}).get('agent')
                if not agent_ledger.record_messages(
                        child_sid, child_msgs, root_session_id=session_id,
                        subtask_id=child_sid, agent_name=child_agent,
                        get_db=get_db):
                    ledger_ok = False
            self._ledger_health[session_id] = ledger_ok

            assistant_rows = []   # (message_id, content, meta)
            for m in raw:
                info = m.get('info') or {}
                if info.get('role') != 'assistant':
                    continue
                content = self._content_from_parts(m.get('parts'), subtask_status,
                                                   subtask_id_map, subtask_segments)
                if content:
                    # with_anchor：批路径的行是回合结束后才写的——轮次窗口
                    # 的起点必须是消息自身起始（perf 优先读 startedAt）。
                    meta = public_meta(meta_from_info(info, m.get('parts')),
                                       with_anchor=True)
                    assistant_rows.append((info.get('id') or f'{session_id}:a:{len(assistant_rows)}',
                                           content, meta))
            if not assistant_rows:   # REST gave nothing usable — fall back to final msg
                parts = (assistant_msg or {}).get('content') or []
                assistant_rows.append((f'{session_id}:a:final',
                                       parts if parts else [{'type': 'text', 'text': ''}], None))
            with get_db() as conn:
                with conn.cursor() as cur:
                    # M2 回修：与 _persist_user_prompt 同一 id（g 后缀）——
                    # 固定 id 会与 g0 行内容重复，首轮出现两条相同 user 气泡
                    suffix = f':g{generation}' if generation is not None else ''
                    cur.execute(
                        "INSERT INTO ai_chat_messages (id, session_id, role, content) "
                        "VALUES (%s, %s, 'user', %s::jsonb) ON CONFLICT (id) DO NOTHING",
                        (f'{session_id}:user{suffix}', session_id,
                         dumps_jsonb([{'type': 'text', 'text': prompt}])),
                    )
                    for mid, content, meta in assistant_rows:
                        # 写放大防线（性能快改批 ①）：进度持久化每 2.5s 全量
                        # upsert 全部 assistant 行，内容未变的行不得写新版本
                        # ——否则 search_text 触发器与 GIN trgm 每轮全量重算，
                        # WAL/dead tuple 随批子会话数线性放大。WHERE 跳过即无
                        # 行版本（xmin 不变），真变化仍照常更新。
                        cur.execute(
                            "INSERT INTO ai_chat_messages (id, session_id, role, content, meta) "
                            "VALUES (%s, %s, 'assistant', %s::jsonb, %s::jsonb) "
                            "ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content, "
                            "  meta = COALESCE(EXCLUDED.meta, ai_chat_messages.meta) "
                            "WHERE ai_chat_messages.content IS DISTINCT FROM EXCLUDED.content "
                            "   OR (EXCLUDED.meta IS NOT NULL "
                            "       AND ai_chat_messages.meta IS DISTINCT FROM EXCLUDED.meta)",
                            (mid, session_id, dumps_jsonb(content),
                             dumps_jsonb(meta) if meta else None),
                        )
                    # P2-C5：实时 usage 累计（不等回合收敛）。刻意走累加而非
                    # get_session_usage 的 max 口径——进度持久化在回合内多次
                    # 执行、每条 assistant 消息的 tokensInput 又含重发的上下文，
                    # 运行中数值只求"实时可见"偏大无妨；子任务终态 finally 的
                    # accumulate_usage 以精确口径整行覆盖（REPLACE 语义），
                    # 收敛后数值自校正。
                    for mid, content, meta in assistant_rows:
                        if meta and isinstance(meta, dict) and (
                                meta.get('tokensInput') or meta.get('tokensOutput')
                                or meta.get('cost')):
                            cur.execute("""
                                INSERT INTO ai_execution_usage
                                    (session_id, tokens_input, tokens_output, cost, updated_at)
                                VALUES (%s, %s, %s, %s, NOW())
                                ON CONFLICT (session_id) DO UPDATE SET
                                    tokens_input = ai_execution_usage.tokens_input + EXCLUDED.tokens_input,
                                    tokens_output = ai_execution_usage.tokens_output + EXCLUDED.tokens_output,
                                    cost = ai_execution_usage.cost + EXCLUDED.cost,
                                    updated_at = NOW()
                            """, (session_id,
                                  int(meta.get('tokensInput') or 0),
                                  int(meta.get('tokensOutput') or 0),
                                  float(meta.get('cost') or 0)))
                conn.commit()
        except Exception:
            traceback.print_exc()

    # --- 终态落库（P0 CAS：唯一入口 repo.transition_child，spec §6.1）---

    @staticmethod
    def _resolve_generation(session_id: str, generation: int | None) -> int:
        """写回用的 execution_generation：调用方（_run_one）传 claim 时捕获的
        值；直接调用（旧测试/外部）没传时从 DB 现读——读到什么就用什么，
        由 CAS 的 WHERE 条件保证不匹配时 0 行。"""
        if generation is not None:
            return generation
        from utils import batch_repo
        st = batch_repo.read_child_control_state(session_id)
        return (st or {}).get('execution_generation') or 0

    def _on_transition_miss(self, session_id: str, batch_id: str | None,
                            generation: int | None, attempted: str,
                            *, redirect: bool):
        """CAS 未命中（rowcount=0）的统一处理：子会话已被并发收口或已换代。
        redirect=True（来自 done/failed 写回）时按当前控制标志重定向到
        cancel/pause 落库；redirect=False（cancel/pause 写回自身未命中）只记
        日志即止，绝不递归。"""
        from utils import batch_repo
        st = batch_repo.read_child_control_state(session_id)
        if st is None:
            return  # 行已消失（批被删，FK CASCADE）
        if st['status'] != 'running':
            logger.info('stale terminal write ignored sid=%s attempted=%s '
                        'current=%s (already settled)', session_id, attempted,
                        st['status'])
            return
        if redirect and st.get('cancel_requested'):
            self._mark_cancelled(session_id, batch_id,
                                 generation=st['execution_generation'],
                                 fencing_token=st['fencing_token'])
            return
        if redirect and st.get('pause_requested'):
            self._mark_paused(session_id, batch_id,
                              generation=st['execution_generation'],
                              fencing_token=st['fencing_token'])
            return
        logger.info('stale terminal write ignored sid=%s attempted=%s gen=%s',
                    session_id, attempted, generation)

    def _mark_done(self, session_id: str, batch_id: str,
                   last_preview: str | None, generation: int | None = None,
                   gate_status: str | None = None,
                   gate_error: str | None = None,
                   fencing_token: int | None = None):
        """完成落库。CAS（running+generation+无控制标志）命中时同一事务完成
        计数与批次状态重算；未命中按控制标志重定向或忽略，**不**重复计数。"""
        _require_fencing(fencing_token)
        from utils import batch_repo
        reparked = batch_repo.try_repark_transition(
            session_id, generation=self._resolve_generation(session_id, generation),
            fencing_token=fencing_token)
        if reparked is not None:
            # 接管轮收口（spec D3）：回 paused 交还外部系统，不进终态不计数。
            from utils import execution_audit
            execution_audit.finish_latest_running(session_id, 'stopped',
                                                  error_code='TAKEOVER_REPARK')
            from utils import skill_fit as _sfit
            _sfit.compute_for_session(session_id)
            return
        res = batch_repo.transition_child(
            session_id, 'completed',
            generation=self._resolve_generation(session_id, generation),
            last_message_preview=last_preview, gate_status=gate_status,
            gate_error=gate_error, count='done', turn_status='completed',
            fencing_token=fencing_token)
        if res is None:
            self._on_transition_miss(session_id, batch_id, generation,
                                     'completed', redirect=True)
            return
        from utils import execution_audit
        execution_audit.finish_latest_running(session_id, 'completed')
        # SkillOpt 拟合收敛钩子：attempt 收口即算拟合（best-effort，失败仅记日志）
        from utils import skill_fit as _sfit
        _sfit.compute_for_session(session_id)
        if res.get('batch_status') in ('completed', 'partial', 'failed'):
            _notify_callback(batch_id, res['batch_status'],
                             res.get('callback_url'), res.get('callback_secret'),
                             res.get('done'), res.get('failed'), res.get('total'))

    def _mark_failed(self, session_id: str, batch_id: str, error: str,
                     generation: int | None = None,
                     gate_status: str | None = None,
                     gate_error: str | None = None,
                     fencing_token: int | None = None):
        _require_fencing(fencing_token)
        from utils import batch_repo, execution_audit
        reparked = batch_repo.try_repark_transition(
            session_id, generation=self._resolve_generation(session_id, generation),
            fencing_token=fencing_token)
        if reparked is not None:
            # 接管轮收口（spec D3）：回 paused 交还外部系统，不进终态不计数。
            # 必须在 failed 审计之前判定——接管轮按 stopped 收口，绝不记 failed。
            execution_audit.finish_latest_running(session_id, 'stopped',
                                                  error_code='TAKEOVER_REPARK')
            from utils import skill_fit as _sfit
            _sfit.compute_for_session(session_id)
            return
        # 本 attempt 确实跑完并失败：无论会话行 CAS 是否命中都收口审计，
        # 不留悬挂 running attempt（F9 的终态侧）。
        execution_audit.finish_latest_running(
            session_id, 'failed', error_code='CHILD_FAILED', error_message=error)
        # SkillOpt 拟合收敛钩子：finish 已执行即算拟合（CAS 未命中 early-return
        # 也在其后，不能放到方法尾部，否则漏掉 miss 路径）。
        from utils import skill_fit as _sfit
        _sfit.compute_for_session(session_id)
        res = batch_repo.transition_child(
            session_id, 'failed',
            generation=self._resolve_generation(session_id, generation),
            error_message=error, gate_status=gate_status, gate_error=gate_error,
            count='failed', turn_status='failed',
            fencing_token=fencing_token)
        if res is None:
            self._on_transition_miss(session_id, batch_id, generation,
                                     'failed', redirect=True)
            return
        if res.get('batch_status') in ('completed', 'partial', 'failed'):
            _notify_callback(batch_id, res['batch_status'],
                             res.get('callback_url'), res.get('callback_secret'),
                             res.get('done'), res.get('failed'), res.get('total'))

    def _mark_cancelled(self, session_id: str, batch_id: str | None,
                        generation: int | None = None,
                        fencing_token: int | None = None):
        """Same shape as _mark_failed (cancelled counts toward the batch's
        `failed` aggregate — see batch_repo.cancel_batch / _mark_paused for the
        contrast), but writes the literal 'cancelled' status so callers can tell
        a deliberate cancel apart from a genuine error. CAS 带
        cancel_requested=true 期望（spec §6.1：取消按取消条件收口）。"""
        _require_fencing(fencing_token)
        from utils import batch_repo, execution_audit
        execution_audit.finish_latest_running(
            session_id, 'stopped', error_code='CANCELLED')
        # SkillOpt 拟合收敛钩子：finish 已执行即算拟合（同 _mark_failed，钩子
        # 必须在 CAS 未命中 early-return 之前）。
        from utils import skill_fit as _sfit
        _sfit.compute_for_session(session_id)
        res = batch_repo.transition_child(
            session_id, 'cancelled',
            generation=self._resolve_generation(session_id, generation),
            error_message='已被调用方取消', expect_cancel=True,
            # cancel 优先（spec §4.2）：并存 pause 标志不再挡取消收口；
            # expect_repark=None 同理——人工接管轮（continue_repark=true）
            # 运行期间取消必须立即生效，不得等 repark 落 paused 再取消。
            expect_pause=None, expect_repark=None,
            fencing_token=fencing_token,
            count='failed', turn_status='cancelled')
        if res is None:
            self._on_transition_miss(session_id, batch_id, generation,
                                     'cancelled', redirect=False)

    def _mark_paused(self, session_id: str, batch_id: str | None,
                     generation: int | None = None,
                     fencing_token: int | None = None):
        """协作式暂停的落库：status='paused'。与 _mark_cancelled 的区别是**不占
        failed 计数**（暂停不是失败，批次还能整体 resume），error_message 留空。
        CAS 带 pause_requested=true 且 cancel 优先（spec §4.2：cancel > pause）。"""
        _require_fencing(fencing_token)
        from utils import batch_repo, execution_audit
        execution_audit.finish_latest_running(session_id, 'stopped',
                                              error_code='PAUSED')
        res = batch_repo.transition_child(
            session_id, 'paused',
            generation=self._resolve_generation(session_id, generation),
            expect_pause=True, turn_status='paused',
            fencing_token=fencing_token)
        if res is None:
            self._on_transition_miss(session_id, batch_id, generation,
                                     'paused', redirect=False)

    @staticmethod
    def _is_retryable(exc: BaseException) -> bool:
        """失败分类：是否值得自动重试。

        可重试：停滞/工具卡死（_SessionTimeout 的两个 watchdog 原因）、
        provider 瞬时错误（RETRYABLE_TURN_FAILED 白名单）、网络异常。
        不可重试：硬超时上限（长任务被时钟杀掉，续跑只会更大）、
        ProviderAuthError（密钥错，重试必然再炸）、用户中断、上下文超限，
        以及一切白名单之外的未知失败（保守不重试）。
        """
        if isinstance(exc, _SessionTimeout):
            return exc.reason in ('stalled (no progress)', 'tool stuck',
                                  'poll unreachable', 'background wait')
        if isinstance(exc, _TurnFailed):
            return exc.name in BatchWorker.RETRYABLE_TURN_FAILED
        if isinstance(exc, requests.exceptions.RequestException):
            return True
        return False

    @classmethod
    def _auto_retry_prompt(cls, reason: str | None) -> str:
        """自动续跑提示词（带原因版）。无原因回落静态文案（兼容既有调用）；
        有原因时拼进括号——这是重试原因在对话内可见的唯一渠道（对齐
        _maybe_gate_retry 把失败明细拼进定向修复提示词的范式）。"""
        if not reason:
            return cls.AUTO_RETRY_CONTINUE_PROMPT
        return ('上一轮执行因异常中断（' + reason[:300].rstrip('。')
                + '，系统已自动重试）。' + cls.AUTO_RETRY_PROMPT_TAIL)

    def _maybe_auto_retry(self, session_id: str,
                          generation: int | None = None,
                          reason: str | None = None,
                          batch_id: str | None = None) -> bool:
        """可重试失败时把子任务重新排队（状态回 pending，不占批次计数）。

        已开跑过的（有 OpenCode 会话）置 continue_prompt 走 continue 模式，
        在原会话/原工作区上续跑；从未开跑的原样重排。预算（MAX_AUTO_RETRY）
        从 DB 现读——claim 行里的快照在本轮已过期。预算用尽返回 False，由
        调用方走既有 failed 路径。

        reason 三渠道留痕（2026-11-03，此前重排即丢失、事后无法取证）：
        续跑提示词（对话内可见）+ attempt error_message + child.retry 批事件；
        日志行同步带原因。error_message 在重排时仍清空——pending 不是终局，
        原因去事件/attempt 里查。"""
        if self.MAX_AUTO_RETRY <= 0:
            return False
        prompt = self._auto_retry_prompt(reason)
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT retry_count, opencode_session_id FROM ai_chat_sessions "
                    "WHERE id = %s", (session_id,))
                row = cur.fetchone()
                if row is None:
                    return False
                retry_count, oc = row
                if retry_count >= self.MAX_AUTO_RETRY:
                    return False
                cur.execute(
                    "UPDATE ai_chat_sessions "
                    "SET status='pending', retry_count = retry_count + 1, "
                    "    error_message=NULL, cancel_requested=false, pause_requested=false, "
                    "    execution_generation = execution_generation + 1, "
                    "    active_turn_id = NULL, "
                    "    continue_prompt = CASE WHEN %s IS NOT NULL THEN %s "
                    "                      ELSE continue_prompt END "
                    "WHERE id = %s AND status = 'running' "
                    "  AND NOT cancel_requested AND NOT pause_requested",
                    (oc, prompt, session_id))
                requeued = cur.rowcount > 0
        if not requeued:
            # F1（pending-flip 修复）：行已被并发收口（终态）或用户已置
            # cancel/pause——不重排、不清标志。调用方走 _mark_failed → CAS
            # 未命中 → _on_transition_miss 按控制标志重定向到 cancelled/
            # paused，终态行不得复活。
            logger.info('batch auto-retry skipped sid=%s '
                        '(row no longer requeueable)', session_id)
            return False
        self._close_attempt_for_requeue(session_id, 'AUTO_RETRY',
                                        error_message=reason)
        # 每次重试一条 child.retry（与 child.stall 的判定现场互补：那是
        # 触发瞬间快照，这是重试动作记录）——error_message 只剩最后一次，
        # 事件才是逐次重试原因的持久证据。append_event 自身 best-effort。
        if batch_id:
            from utils import batch_events as _batch_events
            _batch_events.append_event(
                batch_id, 'child.retry', aggregate_type='session',
                aggregate_id=session_id, execution_generation=generation,
                payload={'session_id': session_id, 'reason': reason,
                         'retry': retry_count + 1,
                         'max': self.MAX_AUTO_RETRY})
        logger.warning('batch auto-retry sid=%s attempt=%d/%d reason=%s '
                       '(re-queued as pending%s)',
                       session_id, retry_count + 1, self.MAX_AUTO_RETRY,
                       reason or 'unknown',
                       ', continue on same opencode session' if oc else '')
        self.notify()  # 立刻唤醒调度器接续
        return True

    def _start_lease_heartbeat(self, session_id: str,
                               fencing_token) -> 'threading.Event | None':
        """F3：为本轮执行启动子会话租约心跳线程，返回 lease_lost 事件。

        旧实现把续租内联在 _await_finished 的轮询循环里——claim→send 之间
        （冷目录 create_session 可达 120s，超过租约 TTL 90s）、子代理收敛
        等待、门禁核对等阶段租约裸奔过期，另一进程的对账器会把仍在工作的
        会话重排回 pending（生产「运行中→待运行但会话还在干」成因）。

        心跳节奏 min(20, TTL/3)（TTL 收紧的测试配置自动等比加快）；续租
        失败（owner/fencing 不匹配 = 执行权易主）只置位 lease_lost，由执行
        线程在轮询/检查点自行放弃——不 abort、不写终态（F4，与 _LeaseLost
        处理器语义一致：接管者可能正在复用该 OpenCode 会话）。

        无租约身份（未 start 的 worker / 直呼测试）返回 None，行为同旧。"""
        owner = self._lease_owner
        if not owner or fencing_token is None:
            return None
        lease_lost = threading.Event()
        stop = threading.Event()
        self._heartbeats[session_id] = stop
        threading.Thread(
            target=self._lease_heartbeat_loop,
            args=(session_id, owner, fencing_token, lease_lost, stop),
            daemon=True, name=f'lease-hb-{str(session_id)[:8]}').start()
        return lease_lost

    def _lease_heartbeat_loop(self, session_id: str, lease_owner: str,
                              fencing_token: int, lease_lost: threading.Event,
                              stop: threading.Event) -> None:
        interval = max(1.0, min(20.0, execution_lease_ttl() / 3.0))
        while not stop.wait(interval):
            try:
                if not self._renew_child_lease(session_id, lease_owner,
                                               fencing_token):
                    lease_lost.set()
                    logger.warning('child lease lost sid=%s (heartbeat); '
                                   'executor will drop', session_id)
                    return
            except Exception:
                # DB 瞬断：下一拍再试；期间租约若真过期被接管，下一拍续租
                # 必然 rowcount=0 → lease_lost 置位，执行线程放手。
                logger.exception('lease heartbeat failed sid=%s (will retry)',
                                 session_id)

    @staticmethod
    def _renew_child_lease(session_id: str, lease_owner: str,
                           fencing_token: int) -> bool:
        """子会话租约续租（spec §6.2）。owner/fencing 不匹配 → False。"""
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_sessions "
                    "   SET heartbeat_at = NOW(), "
                    "       lease_until = NOW() + (%s || ' seconds')::interval "
                    " WHERE id = %s AND lease_owner = %s "
                    "   AND fencing_token = %s",
                    (str(execution_lease_ttl()), session_id, lease_owner,
                     fencing_token),
                )
                ok = cur.rowcount > 0
            conn.commit()
        return ok

    @staticmethod
    def _abort_oc_quietly(oc_session_id: str | None, directory: str = '',
                          *, why: str = '') -> None:
        """在「判定失败/重排」之前尽力 abort 对应的 OpenCode 回合。

        OpenCode 是独立进程：平台 worker 一旦放弃（停滞/对账重排），回合
        不会自己停——任务已 failed/pending、会话却继续出字，自动重试的
        continue 提示词还会排在这个活回合后面。取消/暂停/工具卡死三条路径
        本来就会 abort，这里把停滞与对账恢复也补齐（2026-11-03）。

        纯清场：空会话号跳过；任何异常只记日志，绝不反向影响失败/重排本身
        （abort 失败最多留下一个仍在跑的回合，不能把收口流程炸掉）。"""
        if not oc_session_id:
            return
        try:
            opencode_client.abort_session(oc_session_id, directory=directory)
            logger.info('batch abort issued oc=%s (%s)', oc_session_id,
                        why or 'turn no longer owned')
        except Exception:
            logger.warning('batch abort failed oc=%s (%s); turn may keep '
                           'running', oc_session_id, why or '', exc_info=True)

    def _background_gate(self, oc_session_id: str, sid: str, directory: str,
                         *, batch_id: str | None,
                         wait_since: float | None):
        """后台 job 完成门的一次判定。

        返回 ``(pending, wait_since, bg)``。``pending=True`` 表示父回合虽已
        完结但后台 job 仍未收口（仍在跑，或回注后父会话还没回应），调用方应
        延后收口并抑制 stall 看门狗。超过 ``BACKGROUND_WAIT_TIMEOUT_SEC`` 时
        abort 父 + pending 子会话、写 ``child.background_timeout``，抛可重试
        ``_SessionTimeout``。仅在开关开启且消息里出现 background 标记时调用。
        """
        try:
            bg = opencode_client.background_state(
                oc_session_id, directory=directory)
        except Exception:  # noqa: BLE001 —— 辅助检查抖动不阻塞正常完成
            logger.warning('[background] state probe failed sid=%s (fail-open)',
                           sid, exc_info=True)
            return False, wait_since, None
        pending_jobs = bg.get('pending') or {}
        if not (pending_jobs or bg.get('awaiting_reply')):
            return False, None, bg
        now = time.time()
        if wait_since is None:
            wait_since = now
        waited = now - wait_since
        if waited >= self.BACKGROUND_WAIT_TIMEOUT_SEC:
            self._abort_background_jobs(bg, oc_session_id, directory=directory)
            self._emit_background_timeout(sid, batch_id, bg, waited)
            raise _SessionTimeout(
                int(waited), reason='background wait',
                diagnosis={
                    'backgroundJobs': sorted(pending_jobs),
                    'childSids': sorted({v for v in pending_jobs.values() if v}),
                    'awaitingReply': bool(bg.get('awaiting_reply')),
                })
        logger.debug('[background] waiting sid=%s waited=%.0fs jobs=%s '
                     'awaitingReply=%s', sid, waited, sorted(pending_jobs),
                     bg.get('awaiting_reply'))
        return True, wait_since, bg

    def _abort_background_jobs(self, bg: dict, oc_session_id: str,
                               directory: str = '') -> None:
        """abort 父会话 + 所有 pending 后台子会话（best-effort）。"""
        targets = [oc_session_id]
        targets += [v for v in (bg.get('pending') or {}).values() if v]
        for target in dict.fromkeys(targets):
            try:
                opencode_client.abort_session(target, directory=directory)
                logger.info('[background] abort issued oc=%s', target)
            except Exception:  # noqa: BLE001
                logger.warning('[background] abort %s failed', target,
                               exc_info=True)

    def _emit_background_timeout(self, sid: str, batch_id: str | None,
                                 bg: dict, waited: float) -> None:
        if not batch_id:
            return
        try:
            from utils import batch_events
            pending = bg.get('pending') or {}
            batch_events.append_event(
                batch_id, 'child.background_timeout',
                aggregate_type='session', aggregate_id=sid,
                payload={'session_id': sid, 'waitedSec': int(waited),
                         'pendingJobs': sorted(pending),
                         'childSids': sorted({v for v in pending.values() if v}),
                         'awaitingReply': bool(bg.get('awaiting_reply'))})
        except Exception:  # noqa: BLE001 —— 取证 best-effort
            logger.warning('[background] timeout event failed sid=%s', sid,
                           exc_info=True)

    def _mark_needs_review(self, session_id: str, batch_id: str | None,
                           reason: str, generation: int | None = None,
                           fencing_token: int | None = None):
        """needs_review 终态（P1 spec §4.2）：无法自动安全继续，需人工判断，
        不得自动重放。计入 failed 聚合（与 cancelled 同桶），子任务行保留
        字面 'needs_review' 状态供管理面展示。"""
        _require_fencing(fencing_token)
        from utils import batch_repo, execution_audit
        execution_audit.finish_latest_running(
            session_id, 'stopped', error_code='NEEDS_REVIEW',
            error_message=reason)
        # SkillOpt 拟合收敛钩子：finish 已执行即算拟合（同 _mark_failed，钩子
        # 必须在 CAS 未命中 early-return 之前）。
        from utils import skill_fit as _sfit
        _sfit.compute_for_session(session_id)
        res = batch_repo.transition_child(
            session_id, 'needs_review',
            generation=self._resolve_generation(session_id, generation),
            error_message=reason, count='failed',
            turn_status='cancelled', fencing_token=fencing_token)
        if res is None:
            self._on_transition_miss(session_id, batch_id, generation,
                                     'needs_review', redirect=False)
            return
        if res.get('batch_status') in ('completed', 'partial', 'failed'):
            _notify_callback(batch_id, res['batch_status'],
                             res.get('callback_url'), res.get('callback_secret'),
                             res.get('done'), res.get('failed'), res.get('total'))

    def _reconcile_stale_running(self) -> None:
        """运行中对账器（P1 恢复决策，spec §4.2/§6.3）。

        与 P0 的差异：孤儿判定不再只看本进程线程表——先看子会话租约：
          - lease_until > NOW() → 有人在工作（可能是另一实例），不重排不误杀；
          - lease 过期 / NULL（legacy 行）→ 按恢复决策表分流：
              * OpenCode 会话 404 → 带准确原因失败（沿用 P0 语义）；
              * OpenCode 不可达 → 跳过本轮；
              * 存在 unknown 副作用 → needs_review（禁止自动重放）；
              * OC 回合仍在飞行中（F5，最新 assistant 消息未终态/带未完成
                工具）→ 跳过本轮（行保持 running，等回合空闲）；缓重排有
                兜底上限 RECOVER_DEFER_MAX_SEC，防「看似活着」的永久悬挂
                挂死恢复；
              * 回合处于模糊态（continuation finish + 工具已落地 = 步骤
                边界；或 REST 空快照但库里有消息）→ 要求签名在
                RECOVER_AMBIGUOUS_STABLE_SEC 内不变才判空闲，避免把步骤
                间隙误判为「线程丢失」（2026-11-03 生产误重排窗口）；
              * 重排/失败前 abort 该 OC 回合——对账器的「丢失」只说明平台
                侧没人续租，OpenCode 是独立进程，可能还在正常生成；
              * OpenCode 会话存在 + 有 checkpoint → continue（原会话续跑，
                注入续跑提示词，generation 不变）；
              * OpenCode 会话存在 + 无 checkpoint → 预算内原地续跑（沿用
                旧行为；无进度证据的重放边界由容灾文档 §8.1 声明）；
              * 无 oc 会话 → 原样重排（尚未开跑）。

        每次接管写 ai_batch_events('child.recovered')。与 dispatcher 同线程，
        天然避开 claim→入账窗口的竞态；任何异常只记日志。"""
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, batch_id, opencode_session_id, workspace_path, "
                        "lease_until, fencing_token FROM ai_chat_sessions "
                        "WHERE status = 'running' "
                        "  AND (batch_id IS NOT NULL OR api_key_id IS NOT NULL)")
                    rows = cur.fetchall()
        except Exception:
            logger.exception('reconcile query failed')
            return
        with self._lock:
            tracked = set(self._running_session_ids)
        stale_seen = {r[0] for r in rows}
        for sid, batch_id, oc, ws, lease_until, fencing_token in rows:
            if sid in tracked:
                continue  # 本进程正在跑，轮询循环自己负责
            if lease_until is not None:
                from datetime import datetime, timezone
                try:
                    remaining = lease_until - datetime.now(timezone.utc)
                    if lease_until.tzinfo is None:
                        remaining = lease_until - datetime.now()
                    if remaining.total_seconds() > 0:
                        continue  # 租约未过期：原 owner 仍可能在工作
                except TypeError:
                    pass
            try:
                from utils import execution_effect
                if execution_effect.has_unknown_effects(sid):
                    self._mark_needs_review(
                        sid, batch_id,
                        '存在结局未知的副作用（unknown effect），'
                        '已停止自动执行，请人工复核后重试或重执行',
                        fencing_token=fencing_token)
                    self._emit_recovered(batch_id, sid, 'needs_review')
                    continue
                if not oc:
                    # 丢失发生在 create_session 之前：原样重排（全新执行）
                    self._requeue_lost(sid, continue_on_same=False,
                                       batch_id=batch_id)
                    self._emit_recovered(batch_id, sid, 'requeue_fresh')
                    continue
                try:
                    raw_msgs = opencode_client.get_messages(oc, directory=ws or '')
                except requests.exceptions.HTTPError as e:
                    status = e.response.status_code if e.response is not None else None
                    if status == 404:
                        self._mark_failed(
                            sid, batch_id,
                            error='对账器发现 OpenCode 会话已失效'
                                  '（服务端可能重启或清理过该会话），请重试或继续执行',
                            fencing_token=fencing_token)
                        self._emit_recovered(batch_id, sid, 'opencode_404')
                    continue  # 其余 HTTP 状态：本轮跳过
                except requests.exceptions.RequestException:
                    continue  # OpenCode 整体不可达：不批量误杀
                # P1 §4.2 恢复决策消费 checkpoint：oc 存活但「无 checkpoint
                # 且无副作用且无消息」→ 无进度证据，failed(retryable) 优于
                # 静默重放（spec 末行）；其余维持原地续跑（docstring 取舍）
                try:
                    from utils import execution_checkpoint as _ckpt
                    _has_ckpt = _ckpt.latest_checkpoint(sid) is not None
                except Exception:
                    _has_ckpt = True  # 判定基建异常 → 保守续跑
                # 消息计数无条件读：F5 用它区分「REST 空快照」与「从未开跑」
                # （空列表 + 库里已有消息 = 轮询瞬时失明，不能当空闲）。
                with get_db() as _c2:
                    with _c2.cursor() as _cu:
                        _cu.execute(
                            "SELECT count(*) FROM ai_chat_messages "
                            "WHERE session_id = %s", (sid,))
                        _n_msgs = _cu.fetchone()[0]
                if not _has_ckpt:
                    with get_db() as _c2:
                        with _c2.cursor() as _cu:
                            _cu.execute(
                                "SELECT 1 FROM ai_execution_effects "
                                "WHERE session_id = %s LIMIT 1", (sid,))
                            _n_effects = 0 if _cu.fetchone() is None else 1
                    if _n_msgs == 0 and _n_effects == 0:
                        self._mark_failed(
                            sid, batch_id,
                            error='对账器发现执行线程丢失，且无任何进度证据'
                                  '（checkpoint/消息/副作用均为空），已按可重试失败收口',
                            fencing_token=fencing_token)
                        self._emit_recovered(batch_id, sid, 'failed_no_progress')
                        continue
                # 后台子代理（全局开关）：父回合 idle 不代表 child 完结。
                # job 在 OpenCode 内存里，worker/serve 重启后可能已经丢了——
                # 有进展就保持 running；无进展超过 BACKGROUND_LOST_SEC 判丢失，
                # abort 残留子会话后走既有重排续跑。
                if self._background_enabled:
                    bg = _background_job_state(raw_msgs)
                    if bg.get('pending') or bg.get('awaiting_reply'):
                        if self._background_probe_alive(
                                sid, bg, raw_msgs, directory=ws or ''):
                            self._emit_recovered(batch_id, sid,
                                                 'background_running')
                            continue
                        self._abort_background_jobs(bg, oc,
                                                    directory=ws or '')
                        if batch_id:
                            try:
                                from utils import batch_events
                                pending = bg.get('pending') or {}
                                batch_events.append_event(
                                    batch_id, 'child.background_lost',
                                    aggregate_type='session', aggregate_id=sid,
                                    payload={
                                        'session_id': sid,
                                        'pendingJobs': sorted(pending),
                                        'childSids': sorted(
                                            {v for v in pending.values() if v}),
                                        'awaitingReply': bool(
                                            bg.get('awaiting_reply')),
                                    })
                            except Exception:
                                logger.warning(
                                    '[background] lost event failed sid=%s',
                                    sid, exc_info=True)
                        self._background_probe.pop(sid, None)
                        self._recover_defer_since.pop(sid, None)
                        self._recover_ambiguous.pop(sid, None)
                        self._requeue_lost(sid, continue_on_same=True,
                                           batch_id=batch_id,
                                           oc_session_id=oc,
                                           directory=ws or '')
                        self._emit_recovered(batch_id, sid, 'background_lost')
                        continue
                # F5（pending-flip 修复）：OC 回合仍在飞行中 → 本轮跳过。
                # 重启/失联窗口里 OpenCode 是独立进程、回合还在正常生成——
                # 立即重排会让行翻 pending（状态说谎）且新 claim 向同一会话
                # 补发 continue 提示词（同回合双发）。行保持 running，等回合
                # 空闲（下轮对账）再重排续跑；兜底上限防「看似活着」的永久
                # 悬挂挂死恢复（worker 死后没有 STALL 看门狗，上限顶替它）。
                decision = self._recover_turn_state(
                    sid, raw_msgs, has_persisted_history=_n_msgs > 0)
                if decision:
                    _since = self._recover_defer_since.get(sid)
                    if _since is None:
                        _since = self._recover_defer_since[sid] = time.time()
                    if time.time() - _since <= self.RECOVER_DEFER_MAX_SEC:
                        self._emit_recovered(batch_id, sid, decision)
                        continue
                    logger.warning('recover defer cap exceeded sid=%s '
                                   '(turn looks alive for %.0fs); requeueing',
                                   sid, time.time() - _since)
                self._recover_defer_since.pop(sid, None)
                self._recover_ambiguous.pop(sid, None)
                self._requeue_lost(sid, continue_on_same=True,
                                   batch_id=batch_id,
                                   oc_session_id=oc, directory=ws or '')
                self._emit_recovered(batch_id, sid, 'requeue_continue')
            except Exception:
                logger.exception('reconcile row failed sid=%s', sid)
        # 缓重排计时器只对「仍在 stale 集里的飞行中会话」有意义；行已离开
        # （重排/终态/本进程接管）就清，防 dict 无界增长。
        self._recover_defer_since = {
            k: v for k, v in self._recover_defer_since.items()
            if k in stale_seen}
        self._recover_ambiguous = {
            k: v for k, v in self._recover_ambiguous.items()
            if k in stale_seen}
        # 后台 job 探针同理：只保留仍在 stale 集里的会话，防无界增长。
        self._background_probe = {
            k: v for k, v in self._background_probe.items()
            if k in stale_seen}

    def _emit_recovered(self, batch_id: str | None, sid: str, decision: str):
        if batch_id:
            from utils import batch_events
            batch_events.append_event(
                batch_id, 'child.recovered', aggregate_type='child',
                aggregate_id=sid, payload={'decision': decision})

    def _background_probe_alive(self, sid: str, bg: dict, raw_msgs: list,
                                directory: str = '') -> bool:
        """对账器：后台 job 是否仍有进展（父或任一 pending 子会话签名变化）。

        只处理 worker 已失联（对账器接管）的 running 行：有进展就保持
        running；无进展超过 BACKGROUND_LOST_SEC 才判丢失（serve 重启后 job
        在内存里已丢，靠这个窗口兜底）。子会话读不到按"无进展"计——已经有
        父会话签名作为主信号，不需要额外的错误预算。
        """
        sig_parts = [self._raw_progress_signature(raw_msgs)]
        for child in (bg.get('pending') or {}).values():
            if not child:
                continue
            try:
                child_raw = opencode_client.get_messages(
                    child, directory=directory) or []
            except Exception:
                child_raw = []
            sig_parts.append(self._raw_progress_signature(child_raw))
        sig = tuple(sig_parts)
        now = time.time()
        prev = self._background_probe.get(sid)
        if prev is None or prev.get('sig') != sig:
            self._background_probe[sid] = {'sig': sig, 'since': now}
            return True
        return (now - prev.get('since', now)) < self.BACKGROUND_LOST_SEC

    def _recover_turn_state(self, sid: str, raw_msgs: list,
                            has_persisted_history: bool = False) -> str | None:
        """F5 二次确认：返回本轮 child.recovered 决策名，None = 可以重排。

        `flying`（未终态/工具在跑）直接缓重排；`ambiguous`（continuation
        finish + 工具已落地 = 步骤边界，或 REST 空快照但库里有历史）单次
        采样分不清「下一步马上来」与「回合真的结束」，要求签名在
        RECOVER_AMBIGUOUS_STABLE_SEC 内纹丝不动才放开重排——这正是
        「对账器说工作线程丢了、会话却还在正常执行」的误判窗口
        （2026-11-03：重启后对账恰好落在步骤间隙/空快照上）。"""
        state = self._turn_flight_state(
            raw_msgs, has_persisted_history=has_persisted_history)
        if state == 'idle':
            self._recover_ambiguous.pop(sid, None)
            return None
        if state == 'flying':
            self._recover_ambiguous.pop(sid, None)
            return 'deferred_in_flight'
        sig = self._raw_progress_signature(raw_msgs)
        prev = self._recover_ambiguous.get(sid)
        if prev is None or prev.get('sig') != sig:
            self._recover_ambiguous[sid] = {'sig': sig, 'since': time.time()}
            return 'deferred_ambiguous'
        if time.time() - prev['since'] < self.RECOVER_AMBIGUOUS_STABLE_SEC:
            return 'deferred_ambiguous'
        logger.info('recover ambiguity stable for %.0fs sid=%s; treat as idle '
                    '(sig unchanged, no step started)',
                    time.time() - prev['since'], sid)
        self._recover_ambiguous.pop(sid, None)
        return None

    @staticmethod
    def _turn_flight_state(raw_msgs: list, *,
                           has_persisted_history: bool = False) -> str:
        """OC 会话最新 assistant 消息的存活三态：flying / ambiguous / idle。

        镜像 list_messages 的终态判定（finish + time.completed + running
        tool），作用在 get_messages 的原始 {'info','parts'} 形状上。与
        list_messages 的 `resolved_tool_seen` 刻意不同：那边把「continuation
        finish + 工具已落地」当终态（question 被自动拒绝后 OpenCode 直接完结
        消息，finish 却留在 tool-calls）；对账器若照抄，就会把每个步骤间隙
        也当终态而误重排在飞的回合。这里把它标成 ambiguous，交给调用方做
        签名稳定性二次确认。无 assistant 消息时：库里有历史（REST 空快照）
        → ambiguous，从未开跑 → idle。"""
        msgs = raw_msgs or []
        if not msgs:
            return 'ambiguous' if has_persisted_history else 'idle'
        for m in reversed(msgs):
            info = m.get('info') or {}
            if info.get('role') != 'assistant':
                continue
            finish = info.get('finish')
            completed = (info.get('time') or {}).get('completed')
            running_tool = False
            for p in (m.get('parts') or m.get('content') or []):
                if p.get('type') == 'tool' and \
                        (p.get('state') or {}).get('status') in (
                            None, '', 'pending', 'running'):
                    running_tool = True
                    break
            finished = bool(completed) and finish not in (None, '')
            if running_tool or not finished:
                return 'flying'
            if finish in ('tool-calls', 'tool_use'):
                return 'ambiguous'
            return 'idle'
        return 'idle'

    def _requeue_lost(self, session_id: str, *, continue_on_same: bool,
                      batch_id: str | None,
                      oc_session_id: str | None = None, directory: str = ''):
        """对账器把丢失的 running 行重新排队（retry_count 预算内，超限则失败）。

        F1（pending-flip 修复）：不清 cancel_requested/pause_requested——
        worker 失联期间用户按下的中断/暂停必须保留，重排回 pending 后由
        _cancel_pending_requests 正常消费（cancelled / paused），而不是
        抹掉标志让任务原样重跑。

        重排/失败前先 abort OpenCode 回合（2026-11-03）：对账器判「工作线程
        丢失」依据的是租约，OpenCode 回合是独立进程、可能还在正常生成。
        不 abort 会同时留下两个问题——行已 pending/failed 但会话继续输出，
        以及重排后的 continue 提示词排进这个活回合（同回合双发）。

        后台子代理（全局开关）：pending 的后台子会话也要一起 abort，否则
        父行重排/失败后子会话继续烧 token，稍后还会往父会话回注。"""
        if self._background_enabled and oc_session_id:
            try:
                raw = opencode_client.get_messages(
                    oc_session_id, directory=directory) or []
                bg = _background_job_state(raw)
                for child in dict.fromkeys(
                        (bg.get('pending') or {}).values()):
                    if not child:
                        continue
                    try:
                        opencode_client.abort_session(
                            child, directory=directory)
                    except Exception:
                        logger.warning(
                            '[background] requeue abort child=%s failed',
                            child, exc_info=True)
            except Exception:
                logger.warning('[background] requeue probe failed sid=%s',
                               session_id, exc_info=True)
        self._abort_oc_quietly(oc_session_id, directory=directory,
                               why='reconcile requeue/fail')
        lost_reason = ('执行工作进程与该子任务失去联系（可能因服务重启或崩溃），'
                       '对账器已自动重排续跑')
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT retry_count, fencing_token "
                            "FROM ai_chat_sessions WHERE id=%s",
                            (session_id,))
                row = cur.fetchone()
                if row is None:
                    return
                if row[0] >= self.MAX_AUTO_RETRY:
                    self._mark_failed(
                        session_id, batch_id,
                        error='对账器发现子任务的工作线程丢失，且自动重试预算已用尽',
                        fencing_token=row[1])
                    return
                cur.execute(
                    "UPDATE ai_chat_sessions "
                    "SET status='pending', retry_count = retry_count + 1, "
                    "    error_message=NULL, "
                    "    execution_generation = execution_generation + 1, "
                    "    active_turn_id = NULL, "
                    "    continue_prompt = CASE WHEN %s THEN %s ELSE continue_prompt END "
                    "WHERE id = %s AND status = 'running'",
                    (continue_on_same, self._auto_retry_prompt(lost_reason),
                     session_id))
                requeued = cur.rowcount > 0
                # P1 §5.3 checkpoint 写入时机：recovery（重排换代前的最后快照）
                if requeued:
                    try:
                        from utils import execution_checkpoint
                        execution_checkpoint.write_checkpoint(
                            session_id, checkpoint_type='recovery',
                            execution_generation=None,
                            context_snapshot={
                                'continueOnSame': continue_on_same,
                                'retryCount': row[0] + 1})
                    except Exception:
                        pass
            conn.commit()
        if requeued:
            self._close_attempt_for_requeue(session_id, 'RECONCILE_REQUEUE',
                                            error_message=lost_reason)
            logger.warning('reconcile re-queued lost running session sid=%s '
                           '(continue_on_same=%s)', session_id, continue_on_same)
            if batch_id is not None:
                _recompute_batch_status(batch_id, anchor_sid=session_id)
            self.notify()

    @staticmethod
    def _stop_requested(session_id: str) -> str | None:
        """一次查询同时取两个协作式停止标志：'cancel'（中断，落 cancelled/
        failed 计数）或 'pause'（暂停，落 paused/不占计数），都没有则 None。
        取消优先：两个标志理论上互斥（pause 与 cancel 是互斥的用户动作），
        万一同时置位按取消处理。"""
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT cancel_requested, pause_requested "
                    "FROM ai_chat_sessions WHERE id = %s",
                    (session_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        if row[0]:
            return 'cancel'
        if row[1]:
            return 'pause'
        return None

    def _reject_pending_questions(self, oc_session_id: str, directory: str = '',
                                  extra_sids: set | None = None):
        """无人值守兜底：模型调用 question 工具向用户提问会把回合无限期挂起
        （批任务没有用户能回答）。发现本会话的 pending 问题就自动拒绝 ——
        OpenCode 把该工具调用标记为 rejected 并让模型继续（与交互聊天里用户
        点「拒绝」是同一条机制）。全部防御式包装：OpenCode 不可达或返回畸形
        数据都直接跳过，绝不因这个辅助检查打断主轮询。

        `extra_sids`：本回合在跑的子代理会话 id（父消息流里 task 工具给出的
        `child_sid`）。子代理的提问同样无人能答，而它阻塞的是**父回合**——只
        按父会话 id 过滤会让它漏网，父回合要等 900s 工具卡死看门狗才失败。"""
        accepted = {oc_session_id} | set(extra_sids or ())
        try:
            pending = opencode_client.list_questions(directory=directory)
            items = [q for q in (pending or []) if isinstance(q, dict)]
        except Exception:
            return
        for q in items:
            if q.get('sessionID') not in accepted or not q.get('id'):
                continue
            try:
                # OC2 双栈：v2 会话的 form cancel 端点是会话作用域——按归属
                # 会话的绑定栈分流（V1 客户端不收 oc_session_id 形参）
                _own_sid = q.get('sessionID') or ''
                _client_q = opencode_client._client(oc_session_id=_own_sid)
                try:
                    from utils.runtime import registry as _reg
                    _is_v2 = _reg.runtime_kind_by_oc_id(_own_sid) == 'v2'
                except Exception:
                    _is_v2 = False
                if _is_v2:
                    _client_q.reject_question(q['id'], directory=directory,
                                              oc_session_id=_own_sid)
                else:
                    _client_q.reject_question(q['id'], directory=directory)
                logger.info('batch auto-rejected question oc=%s qid=%s',
                            oc_session_id, q['id'])
            except Exception:
                traceback.print_exc()

    def _reject_pending_permissions(self, oc_session_id: str, directory: str = '',
                                    extra_sids: set | None = None):
        """无人值守兜底（2026-09-30）：批子会话工作区已写 external_directory
        allow，但其他权限类型（如 doom_loop）仍可能触发 ask——权限询问同样
        无人能答、无限期挂起。发现本会话的挂起权限请求就自动 reject（模型
        收到拒绝后自行继续）。防御式包装同 _reject_pending_questions。

        `extra_sids` 同 _reject_pending_questions：子代理会话的权限询问一并
        拒绝（它阻塞的是父回合的 task 工具，父级看门狗的「子代理作保」还会
        因此顺延不杀——不扫就会挂到很久）。"""
        accepted = {oc_session_id} | set(extra_sids or ())
        try:
            pending = opencode_client.list_permissions(directory=directory)
            items = [q for q in (pending or []) if isinstance(q, dict)]
        except Exception:
            return
        for q in items:
            if q.get('sessionID') not in accepted or not q.get('id'):
                continue
            try:
                # OC2 双栈：v2 的权限 reply 端点会话作用域——按归属会话绑定
                # 栈分流（V1 客户端不收 oc_session_id 形参）
                _own_sid = q.get('sessionID') or ''
                _client_p = opencode_client._client(oc_session_id=_own_sid)
                try:
                    from utils.runtime import registry as _reg
                    _is_v2 = _reg.runtime_kind_by_oc_id(_own_sid) == 'v2'
                except Exception:
                    _is_v2 = False
                if _is_v2:
                    _client_p.reply_permission(q['id'], 'reject',
                                               directory=directory,
                                               oc_session_id=_own_sid)
                else:
                    _client_p.reply_permission(q['id'], 'reject',
                                               directory=directory)
                logger.info('batch auto-rejected permission oc=%s pid=%s (%s)',
                            oc_session_id, q['id'], q.get('permission'))
            except Exception:
                traceback.print_exc()

    @staticmethod
    def _running_task_children(msgs: list, baseline_ids: set | None) -> list:
        """最新（非基线）assistant 消息里仍在运行、且带子代理会话 id 的 task
        工具列表 —— 工具卡死看门狗的"子代理作保"候选。"""
        for m in reversed(msgs):
            if m.get('role') != 'assistant':
                continue
            if baseline_ids and m.get('id') in baseline_ids:
                continue
            return [p.get('child_sid') for p in (m.get('content') or [])
                    if p.get('type') == 'tool_use' and p.get('name') == 'task'
                    and p.get('status') in (None, '', 'pending', 'running')
                    and p.get('child_sid')]
        return []

    @staticmethod
    def _any_running_task_children(msgs: list, baseline_ids: set | None) -> list:
        """全轮非基线消息范围的在跑 task 子代理（stall 作保用）。

        _running_task_children 只看最后一条 assistant——新消息插队（模型在
        委派未返回时又产出一条消息）后，旧消息里仍在跑的委派会被漏掉，stall
        分支拿不到作保候选而误杀活着的子代理。"""
        out: list = []
        for m in msgs:
            if m.get('role') != 'assistant':
                continue
            if baseline_ids and m.get('id') in baseline_ids:
                continue
            out += [p.get('child_sid') for p in (m.get('content') or [])
                    if p.get('type') == 'tool_use' and p.get('name') == 'task'
                    and p.get('status') in (None, '', 'pending', 'running')
                    and p.get('child_sid')]
        return out

    def _children_progressing(self, children: list, directory: str,
                              state: dict) -> bool:
        """给定子代理会话 id 列表，逐个比对其**自己的**消息签名判断存活。

        父会话的消息签名在子代理工作期间是不变的（子代理的输出要等工具返回
        才进父级消息），所以用子代理自己的消息列表签名判断：签名变了 = 活着
        → 看门狗顺延。查不到子代理消息时按"无法判断"处理（宁可多等一个
        窗口），绝不因辅助检查的抖动误杀长跑子代理；但**连续**查不到
        （CHILD_PROBE_ERROR_BUDGET 次以上）不再作保——持续断连时顺延会变
        成永活，看门狗失效。
        `state` 跨轮询持有每个子代理上一次的签名（调用方传同一个 dict）。
        """
        if not children:
            return False
        progressing = False
        for csid in children:
            try:
                raw = opencode_client.get_messages(csid, directory=directory) or []
                sig = self._raw_progress_signature(raw)
            except Exception:
                errs = state.get(csid, {}).get('errors', 0) \
                    if isinstance(state.get(csid), dict) else 0
                errs += 1
                state[csid] = {'errors': errs}
                if errs <= self.CHILD_PROBE_ERROR_BUDGET:
                    progressing = True   # 瞬时查不到 ≠ 死了
                continue
            if isinstance(state.get(csid), dict):
                # 从错误态恢复：这次成功读到了，重新观测
                state[csid] = None
            if state.get(csid) is None:
                state[csid] = sig
                progressing = True   # 首次观测：先算活着，下个窗口做对比
            elif sig != state[csid]:
                state[csid] = sig
                progressing = True
        return progressing

    def _subagent_progressing(self, msgs: list, baseline_ids: set | None,
                              directory: str, state: dict) -> bool:
        """冻结窗口内，在跑的 task 工具背后的子代理是否仍有产出（工具卡死
        看门狗用：只看最后一条消息的在跑委派）。没有任何在跑的 task 工具 →
        False（让卡死的普通工具调用被杀）。"""
        return self._children_progressing(
            self._running_task_children(msgs, baseline_ids),
            directory, state)

    @staticmethod
    def _raw_progress_signature(msgs: list) -> tuple:
        """_progress_signature 的 raw 形态：直接吃 OpenCode REST 消息列表
        ([{'info','parts'}])，供子代理存活检测用（那边不做 facade 映射）。"""
        count = 0
        total_text = 0
        tool_sig: list = []
        for m in msgs:
            info = m.get('info') or {}
            if info.get('role') != 'assistant':
                continue
            count += 1
            for p in (m.get('parts') or []):
                t = p.get('type')
                if t in ('text', 'reasoning'):
                    total_text += len(p.get('text') or '')
                elif t == 'tool':
                    st = p.get('state') or {}
                    out = st.get('output')
                    tool_sig.append((p.get('tool'), st.get('status'),
                                     len(out) if isinstance(out, str) else 0))
        return (count, total_text, tuple(tool_sig))
