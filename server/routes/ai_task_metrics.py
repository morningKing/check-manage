"""AI 任务指标聚合（仪表盘内置区数据源）。

任务口径（v1）：`ai_chat_sessions` 里的任务型会话——批任务/定时巡检/API 批/
行内动作的子会话；排除软删除、trace_analysis、以及交互聊天（active/closed）。
指标覆盖：任务量与成功率、耗时（平均/P50/P95）、Token/成本、模型分布、
工具调用 Top、失败原因 Top。

设计取舍：
- 不建 rollup 表/物化视图（首版），按 7/30/90 天窗口现算，窗口外数据不扫；
- 响应直接复用前端 ChartRenderer 的 AggregateResult 形状（grouped + metrics），
  前端零转换即可渲染；
- `ai_chat_messages.meta.tokensInput` 是「单回合工具步进中的输入峰值」，不是
  累加值——响应 meta.tokenNote 与 UI 都按此口径标注，避免误读。
"""

from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from auth import require_permission
from db import get_db

ai_task_metrics_bp = Blueprint(
    'ai_task_metrics', __name__, url_prefix='/ai/chat/admin/metrics')

ALLOWED_DAYS = (7, 30, 90)
DEFAULT_DAYS = 30

TASK_STATUSES = ('pending', 'running', 'completed', 'failed',
                 'cancelled', 'paused', 'needs_review')
TERMINAL_STATUSES = ('completed', 'failed', 'cancelled', 'needs_review')
FAILED_STATUSES = ('failed', 'cancelled', 'needs_review')

STATUS_LABELS = {
    'completed': '完成',
    'failed': '失败',
    'cancelled': '已取消',
    'needs_review': '待复核',
    'running': '运行中',
    'pending': '排队中',
    'paused': '已暂停',
}

FAILURE_LABELS = {
    'CHILD_FAILED': '子任务失败',
    'CANCELLED': '已取消',
    'NEEDS_REVIEW': '待复核',
    'ORPHANED': '执行丢失',
    'FORCE_STOPPED': '强制停止',
    'GATE_FAILED': '门禁失败',
    'RETRY_EXHAUSTED': '重试耗尽',
    'TIMEOUT': '超时',
    'UNKNOWN': '未知',
}

# 任务型会话范围（各查询共用）。%s = days（窗口 = 今天 + 前 days-1 天）。
_TASK_SCOPE = """
WITH task_sessions AS (
    SELECT s.id, s.status, s.model, s.batch_id, s.created_at, s.last_active_at
    FROM ai_chat_sessions s
    WHERE s.deleted_at IS NULL
      AND COALESCE(s.kind, 'chat') <> 'trace_analysis'
      AND s.status IN ('pending', 'running', 'completed', 'failed',
                       'cancelled', 'paused', 'needs_review')
      AND s.created_at >= (CURRENT_DATE - (%s - 1) * INTERVAL '1 day')
)
"""

_DAY_WINDOW = "(CURRENT_DATE - (%s - 1) * INTERVAL '1 day')"

# 最新 attempt（每会话一条）：耗时/终态时间都取它。
_LATEST_ATTEMPT = """
    LEFT JOIN LATERAL (
        SELECT a.started_at, a.finished_at
        FROM ai_execution_attempts a
        WHERE a.session_id = s.id
        ORDER BY a.started_at DESC NULLS LAST, a.created_at DESC
        LIMIT 1
    ) att ON TRUE
"""


def _clamp_days(raw) -> int:
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return days if days in ALLOWED_DAYS else DEFAULT_DAYS


def _num(v, default=0.0) -> float:
    if v is None:
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _round(v, digits=0):
    n = _num(v)
    return round(n, digits) if digits else int(round(n))


def _success_rate(completed, failed) -> float:
    total = completed + failed
    return round(completed / total, 4) if total else 0.0


def _failure_label(code) -> str:
    code = (code or '').strip() or 'UNKNOWN'
    return FAILURE_LABELS.get(code, code)


def _grouped(rows, metric_keys):
    """rows: [(key, {metric: value})] → AggregateResult(grouped) 形状。"""
    data = []
    for key, metrics in rows:
        if key is None:
            continue
        metrics = {k: metrics.get(k, 0) for k in metric_keys}
        first = metric_keys[0] if metric_keys else None
        data.append({
            'key': key,
            'value': metrics.get(first, 0) if first else 0,
            'metrics': metrics,
        })
    return {'type': 'grouped', 'data': data}


def _fetch(cursor, sql, params):
    cursor.execute(sql, params)
    return cursor.fetchall()


def _status_counts(rows):
    """KPI 主查询单行结果 → 状态计数 dict。"""
    if not rows:
        return {}
    r = rows[0]
    keys = ('total', 'today', 'completed', 'failed', 'cancelled',
            'needs_review', 'running', 'pending', 'paused')
    return {k: int(v or 0) for k, v in zip(keys, r)}


def _daily_series(rows):
    """按天结果 → (labels, {metric: values})；SQL 已用 generate_series 补天。"""
    labels, metrics = [], {}
    for row in rows:
        labels.append(row[0])
        for idx, name in enumerate(('created', 'completed', 'failed'), start=1):
            metrics.setdefault(name, []).append(int(row[idx] or 0))
    return labels, metrics


def build_payload(days: int, kpi_rows, trend_rows, overall_duration, daily_duration,
                  token_rows, model_rows, tool_rows, failure_rows) -> dict:
    """纯函数：把各查询结果装配成前端契约（便于单测，不碰 DB）。"""
    counts = _status_counts(kpi_rows)
    completed = counts.get('completed', 0)
    failed = (counts.get('failed', 0) + counts.get('cancelled', 0)
              + counts.get('needs_review', 0))

    # 状态分布（只保留有数据的状态，保持固定顺序）
    status_dist = []
    for status, label in STATUS_LABELS.items():
        n = counts.get(status, 0)
        if n:
            status_dist.append((label, {'任务数': n}))

    # 每日趋势（SQL 已补零日期）
    trend_labels, trend_metrics = _daily_series(trend_rows)

    # 耗时（毫秒）：总览一行 + 每日
    avg_ms = p50_ms = p95_ms = 0.0
    if overall_duration:
        avg_ms, p50_ms, p95_ms = (
            _num(overall_duration[0]), _num(overall_duration[1]),
            _num(overall_duration[2]))
    duration_trend = []
    for row in daily_duration:
        duration_trend.append((row[0], {
            '平均': _round(_num(row[1]) / 1000.0, 1),
            'P50': _round(_num(row[2]) / 1000.0, 1),
            'P95': _round(_num(row[3]) / 1000.0, 1),
        }))

    # Token/成本（KPI = 窗口累计；图 = 每日）
    tokens_in = tokens_out = cost = 0.0
    token_trend = []
    for row in token_rows:
        tin, tout, c = _num(row[1]), _num(row[2]), _num(row[3])
        tokens_in += tin
        tokens_out += tout
        cost += c
        token_trend.append((row[0], {'输入': int(tin), '输出': int(tout)}))

    # 模型分布：合并同名模型（跨 provider 用同一 modelID 时折叠），按任务数取 Top8
    model_agg = {}
    for row in model_rows:
        raw = (row[0] or '').strip() or '未标注'
        label = raw.split('/')[-1] if '/' in raw else raw
        agg = model_agg.setdefault(label, {'任务数': 0, '完成': 0})
        agg['任务数'] += int(row[1] or 0)
        agg['完成'] += int(row[2] or 0)
    model_dist = sorted(model_agg.items(), key=lambda kv: kv[1]['任务数'], reverse=True)[:8]

    tool_top = [(row[0] or '未知工具',
                 {'调用': int(row[1] or 0), '出错': int(row[2] or 0)})
                for row in tool_rows]

    failure_top = [(_failure_label(row[0]), {'次数': int(row[1] or 0)})
                   for row in failure_rows]

    return {
        'generatedAt': datetime.now(timezone.utc).isoformat(),
        'days': days,
        'kpis': {
            'total': counts.get('total', 0),
            'today': counts.get('today', 0),
            'successRate': _success_rate(completed, failed),
            'completed': completed,
            'failed': failed,
            'running': counts.get('running', 0),
            'pending': counts.get('pending', 0),
            'paused': counts.get('paused', 0),
            'avgDurationMs': _round(avg_ms),
            'p50DurationMs': _round(p50_ms),
            'p95DurationMs': _round(p95_ms),
            'tokensInput': int(tokens_in),
            'tokensOutput': int(tokens_out),
            'cost': round(cost, 4),
        },
        'charts': {
            'taskTrend': _grouped(
                [(label, {'新增': trend_metrics['created'][i],
                          '完成': trend_metrics['completed'][i],
                          '失败': trend_metrics['failed'][i]})
                 for i, label in enumerate(trend_labels)],
                ['新增', '完成', '失败']),
            'statusDist': _grouped(status_dist, ['任务数']),
            'durationTrend': _grouped(duration_trend, ['平均', 'P50', 'P95']),
            'tokenTrend': _grouped(token_trend, ['输入', '输出']),
            'modelDist': _grouped(model_dist, ['任务数', '完成']),
            'toolTop': _grouped(tool_top, ['调用', '出错']),
            'failureTop': _grouped(failure_top, ['次数']),
        },
        'meta': {
            'scopeNote': '任务范围：批任务 / 定时巡检 / API 批 / 行内动作子会话；'
                         '不含纯交互聊天与 trace_analysis，已排除软删除。',
            'tokenNote': '输入 Token 为单回合工具步进中的峰值（OpenCode 会重发上下文），'
                         '非跨回合累加；成本为 OpenCode 上报值（USD）。',
        },
    }


@ai_task_metrics_bp.get('/overview')
@require_permission('admin.ai_chat_admin')
def metrics_overview():
    """GET /ai/chat/admin/metrics/overview?days=30 — 一次性返回仪表盘面板数据。"""
    days = _clamp_days(request.args.get('days'))

    kpi_sql = _TASK_SCOPE + """
        SELECT
            count(*) AS total,
            count(*) FILTER (WHERE created_at >= CURRENT_DATE) AS today,
            count(*) FILTER (WHERE status = 'completed') AS completed,
            count(*) FILTER (WHERE status = 'failed') AS failed,
            count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
            count(*) FILTER (WHERE status = 'needs_review') AS needs_review,
            count(*) FILTER (WHERE status = 'running') AS running,
            count(*) FILTER (WHERE status = 'pending') AS pending,
            count(*) FILTER (WHERE status = 'paused') AS paused
        FROM task_sessions
    """

    trend_sql = _TASK_SCOPE + f"""
        , days AS (
            SELECT generate_series(
                CURRENT_DATE - (%s - 1) * INTERVAL '1 day',
                CURRENT_DATE, INTERVAL '1 day')::date AS day
        ),
        created AS (
            SELECT created_at::date AS day, count(*) AS n
            FROM task_sessions GROUP BY 1
        ),
        latest_finish AS (
            SELECT s.id, s.status,
                   COALESCE(
                       (SELECT max(a.finished_at) FROM ai_execution_attempts a
                        WHERE a.session_id = s.id),
                       s.last_active_at
                   ) AS finished_at
            FROM task_sessions s
            WHERE s.status IN ('completed', 'failed', 'cancelled', 'needs_review')
        ),
        finished AS (
            SELECT finished_at::date AS day,
                   count(*) FILTER (WHERE status = 'completed') AS completed,
                   count(*) FILTER (WHERE status IN ('failed', 'cancelled', 'needs_review')) AS failed
            FROM latest_finish
            WHERE finished_at IS NOT NULL
            GROUP BY 1
        )
        SELECT to_char(d.day, 'MM-DD') AS label,
               COALESCE(c.n, 0), COALESCE(f.completed, 0), COALESCE(f.failed, 0)
        FROM days d
        LEFT JOIN created c ON c.day = d.day
        LEFT JOIN finished f ON f.day = d.day
        ORDER BY d.day
    """

    overall_duration_sql = _TASK_SCOPE + """
        SELECT avg(EXTRACT(EPOCH FROM (att.finished_at - att.started_at)) * 1000),
               percentile_cont(0.5) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM (att.finished_at - att.started_at)) * 1000),
               percentile_cont(0.95) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM (att.finished_at - att.started_at)) * 1000)
        FROM task_sessions s
    """ + _LATEST_ATTEMPT + """
        WHERE att.started_at IS NOT NULL AND att.finished_at IS NOT NULL
          AND att.finished_at >= att.started_at
    """

    daily_duration_sql = _TASK_SCOPE + """
        SELECT to_char(att.finished_at::date, 'MM-DD') AS label,
               avg(EXTRACT(EPOCH FROM (att.finished_at - att.started_at)) * 1000),
               percentile_cont(0.5) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM (att.finished_at - att.started_at)) * 1000),
               percentile_cont(0.95) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM (att.finished_at - att.started_at)) * 1000)
        FROM task_sessions s
    """ + _LATEST_ATTEMPT + """
        WHERE att.started_at IS NOT NULL AND att.finished_at IS NOT NULL
          AND att.finished_at >= att.started_at
        GROUP BY att.finished_at::date ORDER BY att.finished_at::date
    """

    token_sql = _TASK_SCOPE + """
        SELECT to_char(m.created_at::date, 'MM-DD') AS label,
               COALESCE(SUM((m.meta->>'tokensInput')::numeric) FILTER (
                   WHERE jsonb_typeof(m.meta->'tokensInput') = 'number'), 0),
               COALESCE(SUM((m.meta->>'tokensOutput')::numeric) FILTER (
                   WHERE jsonb_typeof(m.meta->'tokensOutput') = 'number'), 0),
               COALESCE(SUM((m.meta->>'cost')::numeric) FILTER (
                   WHERE jsonb_typeof(m.meta->'cost') = 'number'), 0)
        FROM ai_chat_messages m
        JOIN task_sessions s ON s.id = m.session_id
        WHERE m.role = 'assistant' AND m.meta IS NOT NULL
        GROUP BY m.created_at::date ORDER BY m.created_at::date
    """

    model_sql = _TASK_SCOPE + """
        SELECT COALESCE(NULLIF(s.model, ''), NULLIF(att.effective_model, ''),
                        NULLIF(b.model, ''), '未标注') AS label,
               count(*) AS total,
               count(*) FILTER (WHERE s.status = 'completed') AS completed
        FROM task_sessions s
        LEFT JOIN LATERAL (
            SELECT a.effective_model
            FROM ai_execution_attempts a
            WHERE a.session_id = s.id
            ORDER BY a.started_at DESC NULLS LAST, a.created_at DESC
            LIMIT 1
        ) att ON TRUE
        LEFT JOIN ai_chat_batches b ON b.id = s.batch_id
        GROUP BY 1 ORDER BY total DESC LIMIT 20
    """

    tool_sql = _TASK_SCOPE + f"""
        SELECT t.tool,
               count(*) AS calls,
               count(*) FILTER (WHERE t.state = 'error') AS errors
        FROM agent_tool_calls t
        JOIN task_sessions s ON s.id = t.root_session_id
        WHERE t.occurred_at >= {_DAY_WINDOW}
          AND COALESCE(t.tool, '') <> 'task'
        GROUP BY t.tool ORDER BY calls DESC LIMIT 10
    """

    failure_sql = """
        SELECT COALESCE(NULLIF(a.error_code, ''), 'UNKNOWN') AS code,
               count(*) AS n
        FROM ai_execution_attempts a
        WHERE a.started_at >= (CURRENT_DATE - (%s - 1) * INTERVAL '1 day')
          AND a.status IN ('failed', 'stopped', 'orphaned')
          AND a.source_type IN ('batch', 'scan', 'open_api', 'row_action')
        GROUP BY 1 ORDER BY n DESC LIMIT 8
    """

    with get_db() as conn:
        cur = conn.cursor()
        kpi_rows = _fetch(cur, kpi_sql, (days,))
        trend_rows = _fetch(cur, trend_sql, (days, days))
        overall_duration = _fetch(cur, overall_duration_sql, (days,))
        daily_duration = _fetch(cur, daily_duration_sql, (days,))
        token_rows = _fetch(cur, token_sql, (days,))
        model_rows = _fetch(cur, model_sql, (days,))
        tool_rows = _fetch(cur, tool_sql, (days, days))
        failure_rows = _fetch(cur, failure_sql, (days,))

    return jsonify(build_payload(
        days, kpi_rows, trend_rows,
        overall_duration[0] if overall_duration else None,
        daily_duration, token_rows, model_rows, tool_rows, failure_rows,
    ))
