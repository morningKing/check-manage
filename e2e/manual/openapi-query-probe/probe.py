"""对外批任务查询减压探针：真实 HTTP 链路，改动前后对比。

链路全真：独立 waitress 进程（serve_probe.py，用**指定检出的代码**）→ 真实 Flask
应用 → 真实 PostgreSQL（casemanage_test）。唯一的非生产因素是服务进程内的计数器
（统计 SQL 执行次数 / 连接借出次数），由 GET /__probe_stats 读出。

做法：往测试库种一组有代表性的数据（1 个已完成批次、1 个运行中批次、列表一页
20 个批次），先用**基线检出**起服务跑一遍场景，再用**特性分支检出**起服务跑同
一套场景，对比每个请求消耗的 SQL 次数 / 连接借出次数 / 延迟。两边读的是同一份
数据，所以还能顺带比对响应体是否一致（剔除随时间变的字段）。

用法（在任意检出下执行；两个目录可以是任意两个检出）：
    python e2e/manual/openapi-query-probe/probe.py \
        --base-server    <基线检出的 server 目录> \
        --feature-server <特性分支检出的 server 目录> \
        --env-file       <本机 server/.env 的路径>

退出码：特性分支的行为断言全部成立、且两边响应体指纹一致为 0，否则为 1。
种下的数据用随机后缀，结束时（含异常路径）清理，并顺带清掉上次异常退出遗留的
同前缀数据。输出末尾的 `RAW_RESULTS` 一行是完整结果的 JSON，便于留档。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, RemoteDisconnected

import psycopg2
import psycopg2.extras

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = '/v1/ai-batches'
# 详情/列表里随时间流动的字段：两边先后跑，不可能逐字节相等。
_VOLATILE = ('runningMs', 'queueWaitMs')

_DONE, _RUN = 'completed', 'running'


# ---------- 种数据 ----------

def _meta(i):
    return json.dumps({'durationMs': 1000 + i, 'tokensInput': 5000 + 100 * i,
                       'tokensOutput': 50 * i, 'cost': 0.001 * i})


def seed(dsn):
    """返回 (raw_key, ids, 规模)。贴近「一页列表 + 大批次」的真实轮询现场。"""
    tag = uuid.uuid4().hex[:8]
    uid, key_id = f'u-probe-{tag}', f'ak-probe-{tag}'
    raw_key = 'cm_probe_' + uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    hour_ago = now - timedelta(hours=1)
    batches, sessions = [], []

    def add(code, status, done, completed_at, n_done, n_running, msgs_done, msgs_running,
            created_at):
        bid = f'b-probe-{tag}-{code}'
        batches.append((bid, uid, f'probe-{code}', 'p', status, n_done + n_running, done,
                        0, created_at, completed_at, key_id))
        for seq in range(n_done + n_running):
            is_done = seq < n_done
            sessions.append((f's-probe-{tag}-{code}-{seq}', uid, _DONE if is_done else _RUN,
                             bid, seq, f'uploads/{seq}.txt', now, 1, 0,
                             msgs_done if is_done else msgs_running))

    add('T', _DONE, 200, hour_ago, 200, 0, 20, 0, now - timedelta(hours=2))   # 已完成：200 子任务 × 20 条
    add('R', _RUN, 60, None, 60, 140, 20, 10, hour_ago)                          # 运行中：60 完成 / 140 在跑
    for i in range(9):                                                           # 列表页其余 18 个批次
        add(f'L{i}', _DONE, 50, now - timedelta(minutes=30 + i), 50, 0, 20, 0,
            now - timedelta(minutes=31 + i))
        add(f'M{i}', _RUN, 20, None, 20, 30, 20, 10, now - timedelta(minutes=10 + i))

    messages, n = [], 0
    for sid, _uid, _status, _bid, _seq, _file, _active, _gen, _retry, msgs in sessions:
        messages.append((f'm-probe-{tag}-{n}', sid, 'user', '[]', None, 0))
        n += 1
        for j in range(msgs):
            messages.append((f'm-probe-{tag}-{n}', sid, 'assistant', '[]', _meta(j), j + 1))
            n += 1

    conn = psycopg2.connect(connect_timeout=10, **dsn)
    try:
        with conn, conn.cursor() as cur:
            cleanup(cur)
            cur.execute("INSERT INTO users (id, username, password_hash, display_name, role) "
                        "VALUES (%s,%s,'x',%s,'developer')", (uid, uid, uid))
            cur.execute("INSERT INTO api_keys (id, name, key_hash, owner_user_id) "
                        "VALUES (%s,'query-probe',%s,%s)",
                        (key_id, hashlib.sha256(raw_key.encode()).hexdigest(), uid))
            psycopg2.extras.execute_values(cur,
                "INSERT INTO ai_chat_batches (id,user_id,name,prompt,status,total,done,failed,"
                "created_at,completed_at,api_key_id) VALUES %s", batches, page_size=500)
            # 元组末位是「assistant 消息条数」，只用于上面生成消息，不进表（前 9 列才是）
            psycopg2.extras.execute_values(cur,
                "INSERT INTO ai_chat_sessions (id,user_id,status,batch_id,batch_seq,"
                "batch_input_file,last_active_at,execution_generation,retry_count) VALUES %s",
                [row[:9] for row in sessions], page_size=500)
            psycopg2.extras.execute_values(cur,
                "INSERT INTO ai_chat_messages (id,session_id,role,content,meta,seq) VALUES %s",
                messages, page_size=1000)
    finally:
        conn.close()
    ids = {row[0].rsplit('-', 1)[-1]: row[0] for row in batches}
    return raw_key, ids, {'batches': len(batches), 'sessions': len(sessions),
                          'messages': len(messages)}


def cleanup(cur):
    """清掉本探针的全部数据（含上次异常退出遗留的）。"""
    cur.execute("DELETE FROM operation_logs WHERE target_id LIKE 'b-probe-%'")
    cur.execute("DELETE FROM ai_chat_batches WHERE id LIKE 'b-probe-%'")   # 子会话/消息级联
    cur.execute("DELETE FROM api_keys WHERE id LIKE 'ak-probe-%'")
    cur.execute("DELETE FROM users WHERE id LIKE 'u-probe-%'")


# ---------- HTTP ----------

class Client:
    """带 keep-alive 的最小 HTTP 客户端：每个线程一条连接（HTTPConnection 不是
    线程安全的）；连接被服务端回收时自动重连一次。"""

    def __init__(self, port, api_key):
        self._port, self._key = port, api_key
        self._local = threading.local()

    def call(self, method, path, headers=None, body=None):
        hdrs = {'X-API-Key': self._key}
        hdrs.update(headers or {})
        for attempt in (1, 0):
            try:
                conn = getattr(self._local, 'conn', None)
                if conn is None:
                    conn = self._local.conn = HTTPConnection('127.0.0.1', self._port,
                                                             timeout=120)
                conn.request(method, path, body=body, headers=hdrs)
                resp = conn.getresponse()
                data = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
            except (RemoteDisconnected, ConnectionError):
                self._local.conn = None
                if not attempt:
                    raise


def read_stats(port, reset=False):
    conn = HTTPConnection('127.0.0.1', port, timeout=30)
    try:
        conn.request('GET', '/__probe_stats' + ('?reset=1' if reset else ''))
        resp = conn.getresponse()
        return json.loads(resp.read())
    finally:
        conn.close()


def start_server(server_dir, port, env_file, tracer=True):
    log, lock = [], threading.Lock()
    cmd = [sys.executable, os.path.join(HERE, 'serve_probe.py'),
           '--server-dir', server_dir, '--port', str(port), '--env-file', env_file]
    if not tracer:
        cmd.append('--no-tracer')
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors='replace')

    def drain():
        for line in proc.stdout:
            with lock:
                log.append(line.rstrip())
                del log[:-200]

    threading.Thread(target=drain, daemon=True).start()
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            read_stats(port)
            return proc
        except OSError:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    with lock:
        tail = '\n'.join(log[-40:])
    stop_server(proc)
    raise SystemExit(f'后端未能启动（exit={proc.poll()}）：\n{tail}')


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


# ---------- 场景 ----------

def _pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def measure(client, port, label, n, path, interval=0.0, headers_fn=None, threads=1):
    read_stats(port, reset=True)
    latencies, codes, cache = [], Counter(), Counter()
    acc = {'bytes': 0, 'etag': None}
    lock = threading.Lock()

    def once():
        headers = headers_fn(acc) if headers_fn else None
        t0 = time.perf_counter()
        status, resp_headers, body = client.call('GET', path, headers=headers)
        ms = (time.perf_counter() - t0) * 1000
        with lock:
            latencies.append(ms)
            codes[status] += 1
            cache[resp_headers.get('x-cache', '-')] += 1
            acc['bytes'] += len(body)
            if resp_headers.get('etag'):
                acc['etag'] = resp_headers['etag']

    t0 = time.perf_counter()
    if threads == 1:
        for _ in range(n):
            once()
            if interval:
                time.sleep(interval)
    else:
        per_thread = n // threads
        pool = [threading.Thread(target=lambda: [once() for _ in range(per_thread)])
                for _ in range(threads)]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
    wall = time.perf_counter() - t0
    stats = read_stats(port)
    return {'label': label, 'n': n, 'codes': dict(codes), 'x_cache': dict(cache),
            'exec_per_req': round(stats['execute'] / n, 2),
            'getconn_per_req': round(stats['getconn'] / n, 2),
            'p50_ms': round(_pct(latencies, 0.50), 1),
            'p95_ms': round(_pct(latencies, 0.95), 1),
            'rps': round(n / wall, 1), 'bytes_avg': acc['bytes'] // n,
            'top_statements': sorted(stats['by_statement'].items(),
                                     key=lambda kv: -kv[1])[:4]}


def fingerprint(client, path):
    """响应体指纹：剔除随时间变的字段后做规范化散列，用于比对改动前后是否一致。"""
    status, _headers, body = client.call('GET', path)
    data = json.loads(body)

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k not in _VOLATILE}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    canonical = json.dumps(strip(data), sort_keys=True, ensure_ascii=False)
    return status, hashlib.sha256(canonical.encode()).hexdigest()[:16]


def run_suite(client, port, ids, feature):
    t, r = ids['T'], ids['R']
    listing = f'{BASE}?pageSize=20'
    results = []

    def run(label, n, path, **kw):
        results.append(measure(client, port, label, n, path, **kw))
        return results[-1]

    run('详情·已完成批次（冷，1 次）', 1, f'{BASE}/{t}')
    run('详情·运行中批次（冷，1 次）', 1, f'{BASE}/{r}')
    run('列表·一页 20 条（冷，1 次）', 1, listing)
    run('轮询 详情·已完成 0.5s×20', 20, f'{BASE}/{t}', interval=0.5)
    run('轮询 详情·运行中 0.5s×20', 20, f'{BASE}/{r}', interval=0.5)
    run('轮询 列表 0.5s×20', 20, listing, interval=0.5)
    burst = run('突发 详情·已完成 ×200（无间隔）', 200, f'{BASE}/{t}')
    run('突发 列表 ×100（无间隔）', 100, listing)
    run('并发 8 线程 ×6 详情·已完成', 48, f'{BASE}/{t}', threads=8)

    prints = {'详情·已完成': fingerprint(client, f'{BASE}/{t}'),
              '详情·运行中': fingerprint(client, f'{BASE}/{r}'),
              '列表': fingerprint(client, listing)}

    checks = {}
    if feature:
        # 条件请求：先取一次拿到 ETag（不计入测量），之后回带 ETag 应全部 304
        _status, headers, _body = client.call('GET', f'{BASE}/{t}')
        etag = headers.get('etag')
        cond = run('条件请求 详情·已完成（If-None-Match）×10', 10, f'{BASE}/{t}',
                   headers_fn=lambda acc: {'If-None-Match': etag} if etag else None)
        checks['条件请求全部 304'] = bool(etag) and cond['codes'] == {304: 10}

        # 写后立刻读：必须重新读库（X-Cache: MISS），不能回缓存
        status, _h, _b = client.call('POST', f'{BASE}/{r}/cancel')
        after = run('取消后立刻查详情（1 次）', 1, f'{BASE}/{r}')
        checks['写后立刻读是新数据'] = (status == 200 and after['codes'] == {200: 1}
                                        and after['x_cache'] == {'MISS': 1})

        # 短窗口内重复请求不碰库：200 次连发，平均每请求 SQL 数应接近 0
        checks['突发请求走缓存不查库'] = (burst['x_cache'].get('MISS') == 1
                                        and burst['exec_per_req'] < 1)
    return results, checks, prints


# ---------- 输出 ----------

def _codes_text(codes):
    return ' '.join(f'{status}×{n}' for status, n in sorted(codes.items()))


def print_comparison(base, feat, base_prints, feat_prints, seeded, validation):
    print()
    print(f'数据规模：批次 {seeded["batches"]} 个、子任务 {seeded["sessions"]} 个、'
          f'消息 {seeded["messages"]} 条（库：casemanage_test；服务端 waitress 64 线程）')
    print()
    print('| 场景 | SQL/请求（前 → 后） | 借连接/请求（前 → 后） | p50 ms（前 → 后） | '
          'p95 ms（前 → 后） | 后：X-Cache | 后：状态码 |')
    print('| --- | --- | --- | --- | --- | --- | --- |')
    for i, f in enumerate(feat):
        b = base[i] if i < len(base) else None
        cols = [f"{b[k]} → {f[k]}" for k in ('exec_per_req', 'getconn_per_req',
                                             'p50_ms', 'p95_ms')] if b else ['—'] * 4
        print(f"| {f['label']} | " + ' | '.join(cols) +
              f" | {json.dumps(f['x_cache'], ensure_ascii=False)} | {_codes_text(f['codes'])} |")
    print()
    print('改动后各场景的主要语句（按次数前 4 类）：')
    for f in feat:
        print(f"  - {f['label']}: {f['top_statements']}")
    print()
    print('不装计数器的复测（确认计数器本身没有左右延迟结论）：')
    print('| 场景 | p50 ms（前 → 后） | p95 ms（前 → 后） | 吞吐 req/s（前 → 后） |')
    print('| --- | --- | --- | --- |')
    for b, f in zip(validation.get('基线', []), validation.get('特性分支', [])):
        print(f"| {f['label']} | {b['p50_ms']} → {f['p50_ms']} | {b['p95_ms']} → {f['p95_ms']} |"
              f" {b['rps']} → {f['rps']} |")
    print()
    print('响应体指纹（剔除 runningMs/queueWaitMs 后的规范化散列）：')
    mismatch = False
    for key, before in base_prints.items():
        after = feat_prints.get(key)
        same = before == after
        mismatch = mismatch or not same
        print(f"  - {key}: 前 {before} / 后 {after} {'一致' if same else '**不一致**'}")
    return not mismatch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-server', required=True)
    parser.add_argument('--feature-server', required=True)
    parser.add_argument('--env-file', required=True)
    parser.add_argument('--base-port', type=int, default=3781)
    parser.add_argument('--feature-port', type=int, default=3782)
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)      # 重定向到文件时也能实时看进度

    sys.path.insert(0, os.path.abspath(args.feature_server))
    from dotenv import load_dotenv
    os.environ['DB_NAME'] = 'casemanage_test'            # 强制测试库
    load_dotenv(os.path.abspath(args.env_file), override=False)
    from config import DB_CONFIG
    dsn = dict(DB_CONFIG)

    raw_key, ids, seeded = seed(dsn)
    print(f'已种数据：{seeded}')
    servers = (('基线', args.base_server, args.base_port),
               ('特性分支', args.feature_server, args.feature_port))
    base = feat = None
    base_prints, feat_prints, checks = {}, {}, {}
    validation = {}
    detail_t, listing = f'{BASE}/{ids["T"]}', f'{BASE}?pageSize=20'
    try:
        for name, server_dir, port in servers:
            print(f'[带计数器] 启动{name}后端：{server_dir} :{port}')
            proc = start_server(server_dir, port, args.env_file)
            try:
                results, run_checks, prints = run_suite(
                    Client(port, raw_key), port, ids, feature=(name == '特性分支'))
            finally:
                stop_server(proc)
            if name == '基线':
                base, base_prints = results, prints
            else:
                feat, feat_prints, checks = results, prints, run_checks

        # 第二轮不装计数器：复测冷请求与并发场景，确认上面的延迟结论不是计数器带来的
        for name, server_dir, port in servers:
            print(f'[无计数器] 启动{name}后端：{server_dir} :{port}')
            proc = start_server(server_dir, port, args.env_file, tracer=False)
            try:
                client = Client(port, raw_key)
                validation[name] = [
                    measure(client, port, '详情·已完成批次（冷，1 次）', 1, detail_t),
                    measure(client, port, '列表·一页 20 条（冷，1 次）', 1, listing),
                    measure(client, port, '并发 8 线程 ×6 详情·已完成', 48, detail_t,
                            threads=8)]
            finally:
                stop_server(proc)
    finally:
        conn = psycopg2.connect(connect_timeout=10, **dsn)
        try:
            with conn, conn.cursor() as cur:
                cleanup(cur)
        finally:
            conn.close()
        print('已清理探针数据。')

    bodies_match = print_comparison(base, feat, base_prints, feat_prints, seeded, validation)
    print()
    print('特性分支行为断言：')
    failed = [k for k, ok in checks.items() if not ok]
    for k, ok in checks.items():
        print(f"  - {k}：{'通过' if ok else '**失败**'}")
    print(f"  - 改动前后响应体一致：{'通过' if bodies_match else '**失败**'}")
    print()
    print('RAW_RESULTS ' + json.dumps({'base': base, 'feature': feat,
                                       'validation': validation}, ensure_ascii=False))
    return 1 if failed or not bodies_match else 0


if __name__ == '__main__':
    sys.exit(main())
