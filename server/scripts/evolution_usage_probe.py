#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2（O4 评估拆分 + O3 失败簇→策略草稿）设计前的生产现状探针 —— 只读。

背景：P1（O1 统一诊断 + O2 候选区）落地后，dev 库整条进化回路零调用（诊断 0 次、
候选 0 行）。O4 的指标口径与 O3 的失败簇门槛必须按生产的真实数据分布来定，本探针把
定设计要用的事实一次取齐：
  A 回路漏斗  attempt → 拟合 → 诊断 → 候选 → 验证 → 发布，各环节计数
  B O4 原料   技能调用证据二维分布（激活率的分子/分母）、模型记录完整度、
              各定义样本量（伪留出集是否凑得齐）
  C O3 原料   期望行状态分布、失败簇（是否达「≥3 行 × ≥2 个根会话」）、
              门禁策略存量与批任务挂接率

只读保证：连接级 READ ONLY + statement_timeout —— 写语句被数据库直接拒绝，
单条查询超时只记 ERR 不拖垮整轮，均不依赖脚本自觉。
输出只有聚合计数：不含 prompt、消息正文、会话 id、策略名、rubric 正文。唯一的
非聚合字段是失败簇的键 —— tool 类取 args_pattern、verifier 类取期望名 —— 均截断到
40 字符（用来判断簇是真实业务还是测试种子）；--no-patterns 可整体去掉。

在生产机上、用后端同一个 Python 环境运行（读同一份 server/.env）：
    cd server && python scripts/evolution_usage_probe.py                   # 打印报告
    cd server && python scripts/evolution_usage_probe.py --out probe.json  # 另存 JSON 便于回传
    --days N        时间窗（天，默认 30）
    --timeout-ms N  单条查询超时（默认 60000）
    --no-patterns   不输出失败簇的键

退出码：0 = 全部查询成功；1 = 有查询失败（失败项在报告里标 ERR，其余照常输出）。
"""
import argparse
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import get_pool  # noqa: E402

SECTION_TITLES = {
    'A': 'A 回路漏斗：attempt → 拟合 → 诊断 → 候选 → 验证 → 发布',
    'B': 'B O4 原料：调用证据 / 模型记录 / 各定义样本量',
    'C': 'C O3 原料：期望行 / 失败簇 / 门禁策略',
}


@contextmanager
def _q(cur, bucket, key, title):
    """一条查询一个 with 块：块内 execute（SQL 字面量内联在首参——Mimosa 约束），
    正常退出即取行列入报告；出错只记 ERR，后续查询照常（连接是 autocommit，
    单条失败不会把事务置为 aborted）。"""
    try:
        yield
        bucket[key] = {'title': title, 'rows': [list(r) for r in cur.fetchall()]}
    except Exception as e:  # 探针的职责是记录失败，不是中断
        bucket[key] = {'title': title,
                       'error': (str(e).strip().splitlines() or ['error'])[0][:160]}


def section_a(cur, out, cutoff):
    b = out['A']
    with _q(cur, b, 'attempts', 'attempt：总数 / 窗口内'):
        cur.execute("SELECT count(*), count(*) FILTER (WHERE created_at >= %s) "
                    "FROM ai_execution_attempts", (cutoff,))
    with _q(cur, b, 'attempts_by_source', 'attempt 按来源（source_type, operation, 行数）'):
        cur.execute("SELECT source_type, operation, count(*) "
                    "FROM ai_execution_attempts GROUP BY 1, 2 ORDER BY 3 DESC")
    with _q(cur, b, 'fit_by_status', '拟合结果按状态（状态, 行数, 不同 attempt, 已诊断, 最后计算日）'):
        cur.execute("SELECT status, count(*), count(DISTINCT attempt_id), "
                    "       count(*) FILTER (WHERE diagnosis IS NOT NULL), "
                    "       max(computed_at)::date "
                    "FROM ai_skill_fit_results GROUP BY 1 ORDER BY 2 DESC")
    with _q(cur, b, 'fit_window', '窗口内 attempt：总数 / 其中有拟合结果'):
        cur.execute("SELECT count(DISTINCT a.id), count(DISTINCT f.attempt_id) "
                    "FROM ai_execution_attempts a "
                    "LEFT JOIN ai_skill_fit_results f ON f.attempt_id = a.id "
                    "WHERE a.created_at >= %s", (cutoff,))
    with _q(cur, b, 'cand_by_status', '候选区按状态（状态, 来源, 行数, 最早创建, 最后决定）'):
        cur.execute("SELECT status, created_by, count(*), min(created_at)::date, "
                    "       max(decided_at)::date "
                    "FROM ai_skill_candidates GROUP BY 1, 2 ORDER BY 3 DESC")
    with _q(cur, b, 'cand_reject', '候选被拒原因（validation.rejectReason, 行数）'):
        cur.execute("SELECT validation->>'rejectReason', count(*) "
                    "FROM ai_skill_candidates WHERE status = 'rejected' "
                    "GROUP BY 1 ORDER BY 2 DESC")
    with _q(cur, b, 'cand_validation', '候选验证（模式, 是否证据不足, 行数）'):
        cur.execute("SELECT validation->>'mode', "
                    "       (validation->>'insufficientEvidence') IS NOT NULL, count(*) "
                    "FROM ai_skill_candidates WHERE validation IS NOT NULL "
                    "GROUP BY 1, 2 ORDER BY 3 DESC")
    with _q(cur, b, 'feedback', '建议反馈按动作（动作, 行数, 最后发生）'):
        cur.execute("SELECT action, count(*), max(created_at)::date "
                    "FROM ai_suggestion_feedback GROUP BY 1 ORDER BY 2 DESC")
    with _q(cur, b, 'versions', '定义版本（类, 版本数, 定义数, 经候选发布）'):
        cur.execute("SELECT def_kind, count(*), count(DISTINCT def_name), "
                    "       count(*) FILTER (WHERE left(version_label, 6) = '技能候选发布') "
                    "FROM ai_skill_def_versions GROUP BY 1")
    with _q(cur, b, 'run_diag', '统一运行诊断按结论（结论, 行数, 最后生成）'):
        cur.execute("SELECT overall, count(*), max(created_at)::date "
                    "FROM ai_run_diagnoses GROUP BY 1 ORDER BY 2 DESC")


def section_b(cur, out, cutoff):
    b = out['B']
    with _q(cur, b, 'inv_evidence', '调用证据二维分布（来源, 证据级, 结果, 行数, 技能数, 最后调用日）'):
        cur.execute("SELECT source, evidence_level, outcome, count(*), "
                    "       count(DISTINCT skill_name), max(invoked_at)::date "
                    "FROM ai_skill_invocations GROUP BY 1, 2, 3 ORDER BY 4 DESC")
    with _q(cur, b, 'inv_window', '窗口内调用：行数 / 运行时证实 / 有证实调用的 attempt'):
        cur.execute("SELECT count(*), "
                    "       count(*) FILTER (WHERE evidence_level = 'confirmed'), "
                    "       count(DISTINCT attempt_id) FILTER (WHERE evidence_level = 'confirmed') "
                    "FROM ai_skill_invocations WHERE invoked_at >= %s", (cutoff,))
    with _q(cur, b, 'inv_per_skill', '按技能：证实 / 推断 / 不同 attempt（前 15）'):
        cur.execute("SELECT skill_name, "
                    "       count(*) FILTER (WHERE evidence_level = 'confirmed'), "
                    "       count(*) FILTER (WHERE evidence_level = 'inferred'), "
                    "       count(DISTINCT attempt_id) "
                    "FROM ai_skill_invocations GROUP BY 1 ORDER BY 2 DESC, 3 DESC LIMIT 15")
    with _q(cur, b, 'model_recorded', 'attempt：总数 / 有生效模型 / 请求≠生效（模型替换证据）'):
        cur.execute("SELECT count(*), count(effective_model), "
                    "       count(*) FILTER (WHERE requested_model IS NOT NULL "
                    "                          AND effective_model IS NOT NULL "
                    "                          AND requested_model <> effective_model) "
                    "FROM ai_execution_attempts")
    with _q(cur, b, 'model_top', '生效模型分布（前 8）'):
        cur.execute("SELECT effective_model, count(*) FROM ai_execution_attempts "
                    "GROUP BY 1 ORDER BY 2 DESC LIMIT 8")
    with _q(cur, b, 'def_samples', '按定义：fit / 非 fit / 版本数（前 12，看伪留出凑不凑得齐）'):
        cur.execute("SELECT def_kind, def_name, "
                    "       count(*) FILTER (WHERE status = 'fit'), "
                    "       count(*) FILTER (WHERE status IN ('partial', 'diverged')), "
                    "       count(DISTINCT def_hash) "
                    "FROM ai_skill_fit_results GROUP BY 1, 2 ORDER BY 3 DESC, 4 DESC LIMIT 12")


def section_c(cur, out, cutoff, show_patterns):
    b = out['C']
    with _q(cur, b, 'exp_status', '期望行按状态（状态, 检查类型, 模式, 行数）'):
        cur.execute("SELECT last_status, check_type, mode, count(*) "
                    "FROM action_expectations GROUP BY 1, 2, 3 ORDER BY 4 DESC")
    with _q(cur, b, 'exp_source', '期望行按来源（来源, 行数）'):
        cur.execute("SELECT source, count(*) FROM action_expectations "
                    "GROUP BY 1 ORDER BY 2 DESC")
    with _q(cur, b, 'failed_window', '窗口内核对失败的期望：行数 / 涉及根会话'):
        cur.execute("SELECT count(*), count(DISTINCT scope_id) "
                    "FROM action_expectations "
                    "WHERE last_status = 'failed' AND last_checked_at >= %s", (cutoff,))
    if show_patterns:
        with _q(cur, b, 'clusters', '失败簇（检查类型, 模式, tool, 键, 行数, 根会话数, 首, 末）'):
            cur.execute("SELECT check_type, mode, tool, "
                        "       left(coalesce(nullif(args_pattern, ''), name), 40), "
                        "       count(*), count(DISTINCT scope_id), "
                        "       min(last_checked_at)::date, max(last_checked_at)::date "
                        "FROM action_expectations WHERE last_status = 'failed' "
                        "GROUP BY 1, 2, 3, 4 ORDER BY 6 DESC, 5 DESC LIMIT 20")
    else:
        with _q(cur, b, 'clusters', '失败簇（检查类型, 模式, tool, 行数, 根会话数, 首, 末）'):
            cur.execute("SELECT check_type, mode, tool, "
                        "       count(*), count(DISTINCT scope_id), "
                        "       min(last_checked_at)::date, max(last_checked_at)::date "
                        "FROM action_expectations WHERE last_status = 'failed' "
                        "GROUP BY 1, 2, 3 ORDER BY 5 DESC, 4 DESC LIMIT 20")
    with _q(cur, b, 'clusters_over_threshold', '达门槛（≥3 行 × ≥2 根会话）的失败簇数'):
        cur.execute("SELECT count(*) FROM (SELECT 1 FROM action_expectations "
                    "    WHERE last_status = 'failed' "
                    "    GROUP BY check_type, mode, tool, "
                    "             coalesce(nullif(args_pattern, ''), name) "
                    "    HAVING count(*) >= 3 AND count(DISTINCT scope_id) >= 2) c")
    with _q(cur, b, 'policies', '门禁策略：总数 / 启用 / 最早 / 最晚'):
        cur.execute("SELECT count(*), count(*) FILTER (WHERE enabled), "
                    "       min(created_at)::date, max(created_at)::date "
                    "FROM gate_policies")
    with _q(cur, b, 'policy_checks', '策略含检查项数分布（项数, 策略数）'):
        cur.execute("SELECT jsonb_array_length(checks), count(*) "
                    "FROM gate_policies GROUP BY 1 ORDER BY 1")
    with _q(cur, b, 'policy_attach', '批任务：总数 / 挂策略 / 窗口内 / 窗口内挂策略'):
        cur.execute("SELECT count(*), count(gate_policy_id), "
                    "       count(*) FILTER (WHERE created_at >= %s), "
                    "       count(gate_policy_id) FILTER (WHERE created_at >= %s) "
                    "FROM ai_chat_batches", (cutoff, cutoff))
    with _q(cur, b, 'gate_events', '门禁评估事件：总数 / 首 / 末'):
        cur.execute("SELECT count(*), min(occurred_at)::date, max(occurred_at)::date "
                    "FROM ai_execution_events WHERE event_type = 'gate.evaluated'")


def _headline(report):
    """速读：漏斗一行化。候选区为空是正常且最该显示的情形（0 行就是结论），
    只有相关环节查询出错才不给——宁缺勿给半截结论。"""
    def item(group, key):
        return report[group].get(key) or {}
    a = {k: item('A', k) for k in ('attempts', 'fit_window', 'cand_by_status')}
    c = {k: item('C', k) for k in ('policies', 'policy_attach')}
    if any('error' in v or 'rows' not in v for v in (*a.values(), *c.values())):
        return
    by = {r[0]: r[2] for r in a['cand_by_status']['rows']}
    att, fit = a['attempts']['rows'][0], a['fit_window']['rows'][0]
    pol, attach = c['policies']['rows'][0], c['policy_attach']['rows'][0]
    print(f"速读：窗口内 attempt {att[1]}，其中有拟合结果 {fit[1]}；"
          f"候选区共 {sum(by.values())} 行（validated {by.get('validated', 0)}、"
          f"promoted {by.get('promoted', 0)}）；"
          f"门禁策略 {pol[0]} 条，批任务挂接 {attach[1]} 个")


def _print_report(report):
    db = report.get('database') or ['?']
    where = f"{db[0]}@{db[1]}" if len(db) > 1 else str(db[0])
    print(f"进化回路现状探针  {report['generatedAt']}  "
          f"窗口 {report['windowDays']} 天（自 {report['windowFrom']} 起）")
    print(f"数据库：{where}")
    _headline(report)
    for name in ('A', 'B', 'C'):
        print(f"\n== {SECTION_TITLES[name]}")
        for item in report[name].values():
            if 'error' in item:
                print(f"[ERR] {item['title']}：{item['error']}")
            else:
                print(f"{item['title']}：{item['rows'] or '（无行）'}")


def main():
    ap = argparse.ArgumentParser(description='P2 设计前的生产现状探针（只读）')
    ap.add_argument('--days', type=int, default=30, help='时间窗（天）')
    ap.add_argument('--timeout-ms', type=int, default=60000, help='单条查询超时')
    ap.add_argument('--out', default='', help='另存 JSON 的路径')
    ap.add_argument('--no-patterns', action='store_true', help='不输出失败簇的键')
    args = ap.parse_args()
    now = datetime.now()
    cutoff = now - timedelta(days=args.days)

    out = {'database': None, 'A': {}, 'B': {}, 'C': {}}
    pool = get_pool()
    conn = pool.getconn()
    try:
        # READ ONLY 由连接强制：任何写语句被数据库拒绝；autocommit 让单条失败
        # 不把事务置为 aborted，后续查询照常。
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = %s", (args.timeout_ms,))
            with _q(cur, out, 'database', '库'):
                cur.execute("SELECT current_database(), "
                            "coalesce(host(inet_server_addr()), 'local')")
            section_a(cur, out, cutoff)
            section_b(cur, out, cutoff)
            section_c(cur, out, cutoff, not args.no_patterns)
    finally:
        pool.putconn(conn, close=True)   # 改过会话参数的连接不回池

    buckets = [out['A'], out['B'], out['C']]
    report = {
        'generatedAt': now.isoformat(timespec='seconds'),
        'windowDays': args.days,
        'windowFrom': cutoff.isoformat(timespec='seconds'),
        'database': (out['database'] or {}).get('rows', [None])[0],
        **{name: out[name] for name in ('A', 'B', 'C')},
    }
    _print_report(report)
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding='utf-8')
        print(f"\n已另存：{args.out}")
    failed = sum(1 for b in buckets for v in b.values() if 'error' in v)
    print(f"\n查询 {sum(len(b) for b in buckets)} 条，失败 {failed} 条")
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
