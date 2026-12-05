"""Extract per-message timing / token / cost metadata from OpenCode messages.

OpenCode message `info` carries `time {created, completed}` (epoch ms),
`tokens {input, output, ...}` and `cost`; tool parts carry `state.time
{start, end}`. We surface these so the chat UI can show execution time, tokens
and cost per turn (and per tool call). Shared by the interactive persist path
(chat_persist) and the batch persist path (batch_engine).
"""
from datetime import datetime, timezone


def meta_from_info(info, parts=None):
    """Per-message meta from an assistant message `info` (+ optional raw parts), or
    None if it never completed (no duration to report). Shape:
        {durationMs, tokensInput, tokensOutput, cost, generationMs?}

    `generationMs` 是**真实生成窗口**（text/reasoning part 的 time.start→end
    之和），用于 token 速度 = tokensOutput / generationMs。缺省不带该键
    （旧消息/上游不报 part 时间），前端不拿毛时长冒充生成速度。
    """
    if not isinstance(info, dict):
        return None
    t = info.get('time') or {}
    created, completed = t.get('created'), t.get('completed')
    if not created or not completed:
        return None
    tok = info.get('tokens') or {}
    meta = {
        'durationMs': max(0, int(completed) - int(created)),
        'tokensInput': int(tok.get('input') or 0),
        'tokensOutput': int(tok.get('output') or 0),
        'cost': float(info.get('cost') or 0),
        '_created': int(created),
        '_completed': int(completed),
    }
    gen_ms = generation_ms_from_parts(parts)
    if gen_ms:
        meta['generationMs'] = gen_ms
    return meta


def generation_ms_from_parts(parts):
    """文本/推理 part 的生成窗口之和（OpenCode part.time {start,end}，epoch ms）。

    多个 part 逐段相加：工具执行/等待子代理的间隙天然不计入——此前用整条
    assistant 消息的 created→completed 当分母，工具与排队时间把速度压得远低于
    实际生成速度（用户报障「token 速度不准」的根因）。无任何可用窗口 → None
    （不伪造样本）。"""
    total = 0
    seen = False
    for p in parts or []:
        if not isinstance(p, dict) or p.get('type') not in ('text', 'reasoning'):
            continue
        t = p.get('time') or {}
        s, e = t.get('start'), t.get('end')
        if s is None or e is None:
            continue
        try:
            s, e = int(s), int(e)
        except (TypeError, ValueError):
            continue
        seen = True
        total += max(0, e - s)
    return total if seen else None


def aggregate_metas(metas):
    """Combine several per-message metas into one turn-level meta.

    duration spans first start → last finish; output tokens + cost sum across
    messages; input tokens take the max (OpenCode resends the growing context
    each step, so summing would double-count — the last/largest is the real
    context size). Returns None if no usable metas.

    `_created`/`_completed`（聚合跨度端点）随结果带出——public_meta 缺省会
    剥掉；with_anchor=True 时转成 startedAt（性能分解的轮次/子代理窗口起点
    必须来自消息自身时间，见 public_meta 的 docstring）。"""
    usable = [m for m in metas if m]
    if not usable:
        return None
    created = min(m['_created'] for m in usable)
    completed = max(m['_completed'] for m in usable)
    gen_total = sum(int(m.get('generationMs') or 0) for m in usable)
    out = {
        'durationMs': max(0, completed - created),
        'tokensInput': max(m['tokensInput'] for m in usable),
        'tokensOutput': sum(m['tokensOutput'] for m in usable),
        'cost': round(sum(m['cost'] for m in usable), 6),
        '_created': created,
        '_completed': completed,
    }
    # 回合生成窗口：消息级窗口之和（工具间隙不计）；无样本则不带键
    if gen_total > 0:
        out['generationMs'] = gen_total
    return out


def public_meta(meta, with_anchor=False):
    """Strip internal `_created`/`_completed` keys before persisting/returning.

    `with_anchor=True` additionally surfaces the window anchor as
    `startedAt`（ISO UTC，来自 `_created`）——性能分解把落库行的 meta 当
    轮次/子代理窗口起点：交互行落库≈回合开始（created_at 恰好可用），但
    批路径的行是回合结束后才写的，created_at 落在调用之后，拿它当窗口
    起点会让整轮调用落不进窗口（前端时间轴渲染为空）。锚点必须来自消息
    自身时间。"""
    if not meta:
        return None
    out = {k: v for k, v in meta.items() if not k.startswith('_')}
    if with_anchor and meta.get('_created'):
        out['startedAt'] = datetime.fromtimestamp(
            int(meta['_created']) / 1000, tz=timezone.utc).isoformat()
    return out


def tool_duration_ms(state):
    """Duration (ms) of a tool call from its part `state.time {start, end}`,
    or None when unavailable."""
    if not isinstance(state, dict):
        return None
    t = state.get('time') or {}
    start, end = t.get('start'), t.get('end')
    if not start or not end:
        return None
    return max(0, int(end) - int(start))
