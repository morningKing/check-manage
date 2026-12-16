# -*- coding: utf-8 -*-
"""Open API 热点查询的索引覆盖核查（db_diag.py 调用）。

判据不是「计划里有没有 Seq Scan」——小表本就该顺扫——而是关掉 seqscan 后规划器
**能否给出索引路径**：给不出 = 谓词列上没有可用索引。再对照表的堆页数：小表
没索引不是问题，大表才是。

2026-12-16 设计核对（docs/superpowers/specs/2026-12-16-openapi-process-split-design.md §3）：
开发库上 13 条热点查询里 12 条已有索引路径，只有 api_keys.key_hash 没有（19 行、
1 页，不是瓶颈）。本脚本把同一核查搬到生产库——那才是数据量说话的地方。

用法:  cd <部署根>/server && python ../scripts/prod-slow-diag/db_diag.py
       （会自动带上这一段）
"""
import re

_SEQ_RE = re.compile(r'Seq Scan on (?:public\.)?(\w+)')
# PG 的 EXPLAIN 文本：Index Scan using <idx> / Bitmap Index Scan on <idx>（两种连接词）
_IDX_RE = re.compile(
    r'(?:Index(?: Only)? Scan(?: Backward)?|Bitmap Index Scan) (?:using|on) (\w+)')

# 表堆页数超过它、且热点查询在它上面仍无索引路径时才标 [!]
BIG_TABLE_PAGES = 1000


def plan_summary(plan_lines):
    """纯函数：EXPLAIN 文本 → (用到的索引名, 仍为 Seq Scan 的表名)，均已去重排序。"""
    text = '\n'.join(plan_lines)
    return sorted(set(_IDX_RE.findall(text))), sorted(set(_SEQ_RE.findall(text)))


def verdict(indexes, seq_tables, pages):
    """纯函数：返回 (是否告警, 一行结论)。"""
    detail = '索引路径: ' + (', '.join(indexes) or '无')
    if seq_tables:
        detail += '; 顺扫: ' + ', '.join(
            f'{t}({pages.get(t, 0)} 页)' for t in seq_tables)
    missing = [t for t in seq_tables if pages.get(t, 0) > BIG_TABLE_PAGES]
    return bool(missing), detail + ('  [!] 大表无索引路径' if missing else '')


def _heap_pages(cur):
    cur.execute("SELECT c.relname, pg_relation_size(c.oid) / 8192 "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r'")
    return {name: int(pages or 0) for name, pages in cur.fetchall()}


def _samples(cur):
    """取真实样本 id（空库/无样本时对应查询跳过）。"""
    cur.execute("SELECT id FROM ai_chat_batches ORDER BY created_at DESC LIMIT 1")
    batch = (cur.fetchone() or [None])[0]
    cur.execute("SELECT id FROM ai_chat_sessions WHERE batch_id IS NOT NULL "
                "ORDER BY created_at DESC LIMIT 1")
    session = (cur.fetchone() or [None])[0]
    cur.execute("SELECT batch_id, COALESCE(MAX(event_seq), 0) FROM ai_batch_events "
                "GROUP BY batch_id ORDER BY 2 DESC LIMIT 1")
    row = cur.fetchone()
    ev_batch, ev_seq = (row[0], max(0, int(row[1]) - 5)) if row else (None, 0)
    cur.execute("SELECT key_hash FROM api_keys ORDER BY last_used_at DESC NULLS LAST LIMIT 1")
    key_hash = (cur.fetchone() or [None])[0]
    cur.execute("SELECT user_id, api_key_id FROM ai_chat_batches "
                "WHERE api_key_id IS NOT NULL ORDER BY created_at DESC LIMIT 1")
    row = cur.fetchone()
    owner, key_id = (row[0], row[1]) if row else (None, None)
    return {'batch': batch, 'session': session, 'ev_batch': ev_batch, 'ev_seq': ev_seq,
            'key_hash': key_hash, 'owner': owner, 'key_id': key_id}


def _plans(cur, s):
    """逐条 EXPLAIN。每条的首参都是字面量（项目安全钩子规则：execute 不做字符串拼接）。"""
    out = {}

    def take():
        return [r[0] for r in cur.fetchall()]

    if s['key_hash'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT k.id, k.name, k.is_active, k.owner_user_id, '
                    'u.username, u.role FROM api_keys k LEFT JOIN users u '
                    'ON u.id = k.owner_user_id WHERE k.key_hash = %s', (s['key_hash'],))
        out['A api_key_auth'] = take()
    if s['batch'] is not None:
        b = s['batch']
        cur.execute('EXPLAIN (COSTS OFF) SELECT id, status, batch_seq, batch_input_file, '
                    'workspace_path, opencode_session_id, error_message, last_message_preview, '
                    'model, (SELECT count(*) FROM action_expectations e '
                    'WHERE e.scope_id = ai_chat_sessions.id '
                    "AND e.last_status = 'failed') AS gate_failed "
                    'FROM ai_chat_sessions WHERE batch_id = %s AND deleted_at IS NULL '
                    'ORDER BY batch_seq', (b,))
        out['C sessions_with_gate'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT id, batch_seq, batch_input_file, status, '
                    'execution_generation, retry_count, error_message, gate_status, '
                    'gate_error, last_active_at FROM ai_chat_sessions '
                    'WHERE batch_id = %s AND deleted_at IS NULL ORDER BY batch_seq', (b,))
        out['D children_progress'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT max(execution_generation), max(last_active_at) '
                    'FROM ai_chat_sessions WHERE batch_id = %s', (b,))
        out['E progress_max'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT b.created_at, min(s.created_at) FILTER '
                    "(WHERE s.status IN ('running','completed','failed','cancelled','partial')) "
                    'FROM ai_chat_batches b LEFT JOIN ai_chat_sessions s ON s.batch_id = b.id '
                    'WHERE b.id = %s GROUP BY b.created_at', (b,))
        out['F progress_first_started'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT COALESCE(MAX(event_seq), 0) '
                    'FROM ai_batch_events WHERE batch_id = %s', (b,))
        out['G event_cursor'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT EXISTS(SELECT 1 FROM ai_chat_sessions '
                    "WHERE batch_id = %s AND status = 'paused')", (b,))
        out['H paused_exists'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT id FROM ai_chat_sessions '
                    'WHERE batch_id = %s AND deleted_at IS NULL', (b,))
        out['I usage_child_ids'] = take()
    if s['session'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT meta FROM ai_chat_messages '
                    "WHERE session_id = %s AND role = 'assistant' AND meta IS NOT NULL",
                    (s['session'],))
        out['J session_usage'] = take()
    if s['owner'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT *, '
                    '(SELECT count(*) FROM ai_chat_sessions s '
                    'WHERE s.batch_id = ai_chat_batches.id '
                    "AND s.status = 'cancelled') AS cancelled, "
                    '(SELECT count(*) FROM ai_chat_sessions s '
                    'WHERE s.batch_id = ai_chat_batches.id '
                    "AND s.status = 'paused') AS paused "
                    'FROM ai_chat_batches WHERE user_id = %s AND api_key_id = %s '
                    'ORDER BY created_at DESC LIMIT %s OFFSET %s',
                    (s['owner'], s['key_id'], 20, 0))
        out['K list_page'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT count(*) AS n FROM ai_chat_batches '
                    'WHERE user_id = %s AND api_key_id = %s', (s['owner'], s['key_id']))
        out['L list_count'] = take()
    if s['ev_batch'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT event_seq, event_id, event_type, '
                    'aggregate_type, payload FROM ai_batch_events '
                    'WHERE batch_id = %s AND event_seq > %s ORDER BY event_seq LIMIT %s',
                    (s['ev_batch'], s['ev_seq'], 5))
        out['M events_after_seq'] = take()
    return out


def run(cur, out=print):
    """核查主流程。返回需要处理的条目名（空 = 没有「大表且无索引路径」）。"""
    pages = _heap_pages(cur)
    s = _samples(cur)
    cur.execute('SET enable_seqscan = off')
    try:
        plans = _plans(cur, s)
    finally:
        cur.execute('RESET enable_seqscan')
    alerts = []
    for name in sorted(plans):
        indexes, seq_tables = plan_summary(plans[name])
        bad, line = verdict(indexes, seq_tables, pages)
        out(f'  {name}: {line}')
        if bad:
            alerts.append(name)
    if not plans:
        out('  （库里没有批任务/事件/API 密钥样本，无可核查的查询）')
    out('  判读：只有带 [!] 的行需要处理（大表且无索引路径）；小表顺扫是正常的')
    return alerts
