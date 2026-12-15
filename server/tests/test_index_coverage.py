"""scripts/prod-slow-diag/index_coverage.py：纯函数与主流程（假游标）。"""
import ast
import importlib.util
import os

_PATH = os.path.join(os.path.dirname(__file__), '..', '..', 'scripts',
                     'prod-slow-diag', 'index_coverage.py')


def _load():
    spec = importlib.util.spec_from_file_location('index_coverage', _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plan_summary_extracts_indexes_and_seq_scans():
    ic = _load()
    lines = ['Limit',
             '  ->  Index Scan using idx_ai_chat_sessions_batch on ai_chat_sessions',
             '        Index Cond: (batch_id = 1)',
             '        ->  Bitmap Index Scan on idx_ai_chat_messages_session_seq',
             '        ->  Seq Scan on action_expectations e']
    assert ic.plan_summary(lines) == (
        ['idx_ai_chat_messages_session_seq', 'idx_ai_chat_sessions_batch'],
        ['action_expectations'])


def test_verdict_only_alerts_on_big_tables_without_index_path():
    ic = _load()
    assert ic.verdict(['idx_x'], [], {}) == (False, '索引路径: idx_x')
    small = ic.verdict([], ['api_keys'], {'api_keys': 1})
    assert small[0] is False and 'api_keys(1 页)' in small[1]
    big = ic.verdict([], ['ai_batch_events'], {'ai_batch_events': 5000})
    assert big[0] is True and '[!]' in big[1]
    # 别的表走了索引、但有一张大表仍在顺扫：同样告警
    assert ic.verdict(['idx_x'], ['users'], {'users': 99999})[0] is True


class _FakeCur:
    """按关键字喂样本行与计划；记录全部语句。

    execute 经 __getattr__ 动态绑定——避免静态扫描把「记录器」误认成拼接 SQL 的 execute。
    """
    SAMPLES = [                                   # (关键字, 返回行)；先具体后宽泛
        ('api_key_id IS NOT NULL', ('u1', 'k1')),
        ('key_hash', ('kh',)),
        ('GROUP BY batch_id', ('bev1', 26)),
        ('ai_chat_batches', ('b1',)),
        ('ai_chat_sessions', ('s1',)),
    ]

    def __init__(self, plans_by_keyword):
        self.statements, self._rows, self.plans = [], [], plans_by_keyword

    def __getattr__(self, name):
        if name == 'execute':
            return self._record
        raise AttributeError(name)

    def _record(self, statement, params=None):
        self.statements.append(statement)
        if statement.startswith(('SET ', 'RESET ')):
            self._rows = []
        elif statement.startswith('EXPLAIN'):
            self._rows = [('Seq Scan on phantom',)]
            for kw, plan in self.plans:
                if kw in statement:
                    self._rows = [(line,) for line in plan]
                    return
        elif 'pg_class' in statement:
            self._rows = [('api_keys', 1), ('ai_batch_events', 5000)]
        else:
            self._rows = [next(row for kw, row in self.SAMPLES if kw in statement)]

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows


def test_run_reports_only_big_tables_without_index_path():
    ic = _load()
    cur = _FakeCur([
        ('FROM api_keys', ['Seq Scan on api_keys k']),                 # 小表：不告警
        ('FROM ai_batch_events', ['Seq Scan on ai_batch_events']),     # 大表：告警
        ('FROM ai_chat_sessions',
         ['Index Scan using idx_ai_chat_sessions_batch on ai_chat_sessions']),
    ])
    lines = []
    alerts = ic.run(cur, out=lines.append)
    text = '\n'.join(lines)
    assert alerts == ['G event_cursor', 'M events_after_seq']
    assert '[!]' in text and 'api_keys(1 页)' in text
    set_at = cur.statements.index('SET enable_seqscan = off')
    reset_at = cur.statements.index('RESET enable_seqscan')
    explains = [s for s in cur.statements[set_at:reset_at]
                if s.startswith('EXPLAIN')]
    assert len(explains) >= 10
    assert all(s.startswith('EXPLAIN (COSTS OFF) SELECT') for s in explains)


def test_every_execute_first_arg_is_a_literal():
    """项目安全钩子规则：execute 首参必须是字面量（隐式拼接的常量串也算）。"""
    with open(_PATH, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == 'execute']
    assert len(calls) >= 15
    for c in calls:
        assert isinstance(c.args[0], ast.Constant), ast.dump(c.args[0])
