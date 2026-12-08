import logging
import re

logger = logging.getLogger(__name__)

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
    from ai.opencode.opencode_parts import format_opencode_error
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



__all__ = [
    'MAX_SUBTASK_DEPTH',
    'discover_subtasks',
    'subtask_status_from_messages',
    '_background_job_state',
    '_BG_TASK_TAG_RE',
    '_BG_TASK_SUMMARY_RE',
    '_has_background_marker',
    '_raw_has_open_delegation',
    'gate_participates',
    '_require_fencing',
    'logger',
]
