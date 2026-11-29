"""服务端大文件导入压测脚本（M3 配套，开发/验收用）。

流程完全走公开 HTTP 接口（登录 → 建任务 → 分片上传 → 启动 → 轮询），
因此它同时也是「大文件导入」的端到端冒烟工具。

⚠️ 会向真实数据页写入记录。必须显式指定 --page-id 并加 --yes；建议先用
--rows 5000 跑一遍，再用 --cleanup 清掉（按记录名前缀删除）。

示例：
    python scripts/bench_bulk_import.py --page-id page-test-import --rows 50000 --yes

    # 压测后清理（按前缀匹配记录名/主键列）
    python scripts/bench_bulk_import.py --page-id page-test-import --cleanup --prefix BENCH --yes

脚本会打印各阶段耗时（上传/排队/解析/导入）与吞吐（行/秒），便于和
IMPORT_BATCH_SIZE / IMPORT_CONCURRENCY / IMPORT_FAST_COMMIT 调参前后对比。
"""
import argparse
import io
import json
import math
import os
import sys
import time

import requests
from openpyxl import Workbook

CHUNK = 8 * 1024 * 1024


def login(base, username, password):
    r = requests.post(f'{base}/auth/login',
                      json={'username': username, 'password': password}, timeout=30)
    r.raise_for_status()
    return r.json()['token']


def page_fields(token, base, page_id):
    r = requests.get(f'{base}/pageConfigs', headers={'Authorization': f'Bearer {token}'}, timeout=30)
    r.raise_for_status()
    rows = r.json()
    for cfg in rows:
        if cfg.get('id') == page_id:
            return cfg.get('name'), cfg.get('fields') or []
    raise SystemExit(f'page not found: {page_id}')


def exportable(fields):
    types = {'text', 'textarea', 'number', 'date', 'datetime', 'select', 'multiSelect',
             'radio', 'checkbox', 'relation', 'reference', 'autoTimestamp',
             'autoSequence', 'quoteSelect', 'richText', 'compositeText'}
    return [f for f in sorted(fields, key=lambda x: x.get('order') or 0)
            if f.get('controlType') in types and not f.get('hidden')]


def build_workbook(fields, rows, prefix):
    """按字段生成 xlsx：只用 text 字段填值，其它类型留空（避免误伤选项/引用）。"""
    wb = Workbook()
    ws = wb.active
    headers = [f.get('label') or f['fieldName'] for f in fields]
    ws.append(headers)
    text_fields = [f for f in fields if f.get('controlType') == 'text']
    for i in range(rows):
        row = []
        for f in fields:
            if f in text_fields:
                row.append(f'{prefix}-{i:08d}')
            else:
                row.append(None)
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base', default='http://127.0.0.1:3002', help='backend base url')
    ap.add_argument('--username', default='admin')
    ap.add_argument('--password', default='admin123')
    ap.add_argument('--page-id', required=True)
    ap.add_argument('--branch', default='main')
    ap.add_argument('--rows', type=int, default=10000)
    ap.add_argument('--prefix', default='BENCH', help='text 字段的记录名前缀（也用于 --cleanup）')
    ap.add_argument('--yes', action='store_true', help='确认会写入真实数据')
    ap.add_argument('--cleanup', action='store_true', help='按下标前缀清理记录后退出')
    args = ap.parse_args()

    if not args.yes:
        raise SystemExit('拒绝执行：该脚本会写入真实数据，确认请加 --yes')

    token = login(args.base, args.username, args.password)
    headers = {'Authorization': f'Bearer {token}'}
    page_name, fields = page_fields(token, args.base, args.page_id)
    collection = args.page_id.replace('page-', '')

    if args.cleanup:
        # 该页面所有记录中按前缀匹配 text 字段；逐条删除
        r = requests.get(f'{args.base}/{collection}', params={'all': 'true'},
                         headers=headers, timeout=120)
        r.raise_for_status()
        records = r.json().get('data') or []
        text_names = [f['fieldName'] for f in exportable(fields)
                      if f.get('controlType') == 'text']
        doomed = [rec['id'] for rec in records
                  if any(str(rec.get(n) or '').startswith(args.prefix) for n in text_names)]
        # 批量删除（逐条 DELETE 在几万条时非常慢）
        for i in range(0, len(doomed), 1000):
            batch = doomed[i:i + 1000]
            resp = requests.post(f'{args.base}/{collection}/batch-delete',
                                 json={'ids': batch}, headers=headers, timeout=120)
            resp.raise_for_status()
        print(f'cleaned {len(doomed)} record(s) with prefix {args.prefix!r}')
        return

    fields = exportable(fields)
    payload = build_workbook(fields, args.rows, args.prefix)
    chunks = max(1, math.ceil(len(payload) / CHUNK))
    print(f'page={page_name} collection={collection} rows={args.rows} '
          f'file={len(payload) / 1024 / 1024:.1f}MB chunks={chunks}')

    t0 = time.time()
    r = requests.post(f'{args.base}/importJobs', headers=headers, json={
        'pageId': args.page_id, 'branchId': args.branch,
        'files': [{'name': f'bench-{args.rows}.xlsx', 'bytes': len(payload), 'chunks': chunks}],
    }, timeout=60)
    r.raise_for_status()
    job = r.json()['job']
    file_id = r.json()['files'][0]['id']

    for i in range(chunks):
        r = requests.put(
            f"{args.base}/importJobs/{job['id']}/files/{file_id}/chunks/{i}",
            headers={**headers, 'Content-Type': 'application/octet-stream'},
            data=payload[i * CHUNK:(i + 1) * CHUNK], timeout=300)
        r.raise_for_status()
    t_upload = time.time() - t0

    t1 = time.time()
    requests.post(f"{args.base}/importJobs/{job['id']}/start", headers=headers, timeout=60).raise_for_status()
    phases = {}
    last = None
    while True:
        time.sleep(1)
        j = requests.get(f"{args.base}/importJobs/{job['id']}", headers=headers, timeout=60).json()['job']
        status = j['status']
        if status != last:
            phases.setdefault(status, time.time() - t1)
            last = status
        if status in ('completed', 'partial', 'failed', 'cancelled'):
            break
        if time.time() - t1 > 3600:
            raise SystemExit('timeout after 1h')
    t_total = time.time() - t0
    print(json.dumps({
        'status': status,
        'rows': j['totalRows'],
        'imported': j['importedRows'],
        'failed': j['failedCount'],
        'uploadSec': round(t_upload, 1),
        'queueAndRunSec': round(t_total - t_upload, 1),
        'totalSec': round(t_total, 1),
        'rowsPerSec': round(j['importedRows'] / max(t_total, 0.001), 1),
        'phaseFirstSeenSec': {k: round(v, 1) for k, v in phases.items()},
    }, ensure_ascii=False, indent=2))
    if status in ('partial', 'failed'):
        print(f'失败明细：{args.base}/api/importJobs/{job["id"]}/failures/export 或管理页查看')


if __name__ == '__main__':
    main()
