# -*- coding: utf-8 -*-
"""check-manage DB 侧慢现场诊断（部署机上运行；自动读 server/.env 的库配置）。

用法:  cd <部署根>/server && python ../scripts/prod-slow-diag/db_diag.py
输出：连接/事务形态、锁等待、大表体积与死行膨胀、消息表规模、Open API 热点查询索引覆盖。
判读标准写在每行 [!] 提示里。
"""
import os
import sys

SERVER_DIR = os.path.dirname(os.path.abspath(sys.argv[0])) if sys.argv[0] else '.'
# 允许从 server/ 或仓库根运行
for cand in (os.getcwd(), SERVER_DIR):
    if os.path.isfile(os.path.join(cand, '.env')):
        ENV_PATH = os.path.join(cand, '.env')
        break
else:
    ENV_PATH = os.path.join(os.getcwd(), 'server', '.env')

try:
    from dotenv import load_dotenv
    load_dotenv(ENV_PATH)
except ImportError:
    pass  # 手工 export DB_* 也可

import psycopg2

conn = psycopg2.connect(
    host=os.getenv('DB_HOST', 'localhost'), dbname=os.getenv('DB_NAME', 'casemanage'),
    user=os.getenv('DB_USER', 'postgres'), password=os.getenv('DB_PASSWORD', ''),
    port=os.getenv('DB_PORT', '5432'),
    connect_timeout=10,
)
cur = conn.cursor()

print('== 连接/事务形态 ==')
cur.execute("SELECT state, count(*), coalesce(max(now()-xact_start)::text, '-') "
            "FROM pg_stat_activity WHERE datname IS NOT NULL GROUP BY state ORDER BY 2 DESC")
for r in cur.fetchall():
    print(f'  {r[0]}: {r[1]} 条, 最长事务 {r[2]}')
    if r[0] == 'idle in transaction' and r[1] > 5:
        print('  [!] idle in transaction 偏多 —— 有事务没提交/回滚，会顶死 vacuum 与锁')

print('== 锁等待 ==')
cur.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
n = cur.fetchone()[0]
print(f'  等锁会话: {n}' + ('  [!] 存在锁等待链' if n else ''))

print('== 大表 top12（体积/活行/死行/上次autovacuum）==')
cur.execute("SELECT relname, pg_size_pretty(pg_total_relation_size(relid)), "
            "n_live_tup, n_dead_tup, coalesce(last_autovacuum::text, 'never') "
            "FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 12")
for r in cur.fetchall():
    mark = ''
    if r[2] and r[3] > max(1000, r[2]):        # 死行显著超过活行
        mark = '  [!] 死行膨胀，REVIEW/VACUUM'
    if r[4] == 'never' and (r[2] or r[3]):
        mark += '  [!] autovacuum 从未跑过（统计窗内）'
    print(f'  {r[0]}: {r[1]}  活{r[2]} 死{r[3]}  vacuum={r[4]}{mark}')

print('== AI 消息规模 ==')
cur.execute("SELECT count(*), coalesce(pg_size_pretty(avg(pg_column_size(content)::bigint)),'-') "
            "FROM ai_chat_messages")
r = cur.fetchone()
print(f'  ai_chat_messages: {r[0]} 行, 平均消息体 {r[1]}')
cur.execute("SELECT pg_size_pretty(pg_total_relation_size('ai_chat_messages'))")
print(f'  表+索引总体积: {cur.fetchone()[0]}')

print('== Open API 热点查询索引覆盖（seqscan 关闭下的计划） ==')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import index_coverage  # noqa: E402
    index_coverage.run(cur)
except Exception as e:  # noqa: BLE001 —— 诊断段失败不拖垮前面已有的输出
    print(f'  [warn] 索引覆盖核查失败：{e}')

conn.close()
print('== 完毕：与「正常时」的输出对比，看哪一路在长跑后劣化 ==')
