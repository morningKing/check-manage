"""进程崩溃根因诊断：采集证据 + 归类原因，供 Dashboard 展示。

证据来源：
1. 进程角色 running -> missing 的过渡（monitor 每轮采样扫描 psutil）；
2. server/crash-events.jsonl（proxy watchdog / proxy 启动失败 / proxy 未捕获异常
   写入的结构化事件，包含 exit code、uptime、崩溃前日志尾）；
3. 角色对应日志尾（proxy.log / proxy-backend.log / proxy-openapi.log / ...）；
4. Windows 事件日志 Application 1000/1001/1002（原生崩溃异常码/故障模块）；
5. 崩溃前若干轮采样指标（CPU / 可用内存 / 磁盘 / 进程 RSS）。

只做确定性规则归类，不调用 LLM；证据不足时明确返回 unknown 并保留原始证据。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime
from pathlib import Path

from monitor.collectors.processes import ROLE_META
from monitor.log_tail import read_tail

logger = logging.getLogger('monitor.crash')

WATCH_ROLES = ('proxy', 'backend', 'openapi', 'mcp', 'opencode', 'suggest-editor')
ROLE_LOG_SOURCES = {
    'proxy': ('proxy', 'proxy-backend'),
    'backend': ('proxy-backend', 'proxy'),
    'openapi': ('proxy-openapi', 'proxy'),
    'mcp': ('proxy-mcp', 'proxy'),
    'opencode': ('serve', 'proxy'),
    'suggest-editor': ('proxy-se', 'proxy'),
}
WINDOWS_CRASH_EVENT_IDS = (1000, 1001, 1002)
MAX_LOG_LINES = 40
MAX_LOG_LINE_CHARS = 500
MAX_WINDOWS_EVENTS = 8
METRICS_HISTORY_SIZE = 10
METRICS_EVIDENCE_COUNT = 6
INCIDENT_MERGE_WINDOW_MS = 120_000
MAX_RECENT_INCIDENTS = 20

_EXCEPTION_RE = re.compile(
    r'^(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning))'
    r'(?::\s*(?P<msg>.*))?$')
_FATAL_MARKERS = ('Fatal Python error', 'Windows fatal exception',
                  'Segmentation fault', 'Aborted (core dumped)')
_WIN_EXCEPTION_CODES = {
    '0xc0000005': '访问冲突（段错误）',
    '0xc00000fd': '栈溢出',
    '0xc0000374': '堆损坏',
    '0xc0000409': '快速失败（栈缓冲区溢出/abort）',
    '0xc0000135': '缺少 DLL',
    '0xc000013a': '被 Ctrl+C/外部终止',
    '0x80000003': '断点异常',
}


def _clip(value, limit: int) -> str:
    text = '' if value is None else str(value)
    return text if len(text) <= limit else text[-limit:]


def _parse_iso_ts(text: str) -> float | None:
    raw = str(text or '').strip()
    if not raw:
        return None
    raw = raw.replace('Z', '+00:00')
    raw = re.sub(r'(\.\d{6})\d+', r'\1', raw)
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def extract_exception(lines) -> dict | None:
    """从日志行中找最后一个 Python 异常行，并带上最近的 Traceback 块。"""
    clean = [str(line or '').rstrip('\r') for line in (lines or [])]
    for idx in range(len(clean) - 1, -1, -1):
        line = clean[idx].strip()
        if not line:
            continue
        if line.startswith(('File "', 'During handling of the above exception',
                            'The above exception was the direct cause')):
            continue
        match = _EXCEPTION_RE.match(line)
        if not match:
            continue
        tb_start = None
        for j in range(idx, max(-1, idx - 80), -1):
            if clean[j].strip() == 'Traceback (most recent call last):':
                tb_start = j
                break
        traceback_lines = clean[tb_start:idx + 1] if tb_start is not None else [line]
        return {
            'type': match.group('type').split('.')[-1],
            'message': (match.group('msg') or '').strip(),
            'line': line,
            'traceback': [_clip(item, MAX_LOG_LINE_CHARS) for item in traceback_lines[-60:]],
        }
    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def parse_windows_crash_events_xml(xml_text: str, *, pids=None,
                                   since_ts: float | None = None,
                                   until_ts: float | None = None) -> list[dict]:
    """解析 wevtutil qe /f:xml 输出（可能多个顶层 <Event>，包裹成单根解析）。"""
    raw = str(xml_text or '').strip()
    if not raw:
        return []
    try:
        root = ET.fromstring(f'<Events>{raw}</Events>')
    except ET.ParseError:
        return []
    pids_set = {int(p) for p in (pids or [])
                if isinstance(p, int) or (isinstance(p, str) and p.isdigit())}
    out: list[dict] = []
    for event in list(root):
        system = None
        data: list[str] = []
        for child in list(event):
            tag = _local_tag(child.tag)
            if tag == 'System':
                system = child
            elif tag == 'EventData':
                data = [(item.text or '').strip() for item in list(child)
                        if _local_tag(item.tag) == 'Data']
        if system is None:
            continue
        event_id = None
        time_raw = ''
        provider = ''
        for sub in list(system):
            tag = _local_tag(sub.tag)
            if tag == 'EventID':
                try:
                    event_id = int((sub.text or '').strip())
                except ValueError:
                    event_id = None
            elif tag == 'TimeCreated':
                time_raw = sub.attrib.get('SystemTime') or ''
            elif tag == 'Provider':
                provider = sub.attrib.get('Name') or ''
        if event_id not in WINDOWS_CRASH_EVENT_IDS:
            continue
        ts = _parse_iso_ts(time_raw)
        if since_ts is not None and ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts is not None and ts > until_ts:
            continue
        pid = None
        exception_code = None
        faulting_module = None
        application = ''
        if event_id == 1000 and len(data) >= 9:
            application = data[0]
            faulting_module = data[3] or None
            exception_code = (data[6] or '').lower() or None
            pid_hex = data[8] or ''
            if pid_hex.lower().startswith('0x'):
                try:
                    pid = int(pid_hex, 16)
                except ValueError:
                    pid = None
        if pid is None:
            for token in data:
                if re.fullmatch(r'0x[0-9a-fA-F]{1,8}', token):
                    try:
                        candidate = int(token, 16)
                    except ValueError:
                        continue
                    if not pids_set or candidate in pids_set:
                        pid = candidate
                        break
        pid_matched = bool(pid is not None and pids_set and pid in pids_set)
        if pids_set:
            if pid is not None and not pid_matched:
                continue
            if pid is None:
                joined = ' '.join(data)
                if not re.search(r'python|opencode|node', joined, re.I):
                    continue
        message = ' | '.join(item for item in data if item)[:800]
        out.append({
            'eventId': event_id,
            'time': time_raw,
            'ts': ts,
            'source': provider,
            'processId': pid,
            'pidMatched': pid_matched,
            'exceptionCode': exception_code,
            'faultingModule': faulting_module,
            'application': application,
            'message': message,
        })
        if len(out) >= MAX_WINDOWS_EVENTS:
            break
    return out


def query_windows_crash_events(pids, since_ts: float, until_ts: float,
                               timeout: float = 8.0) -> list[dict]:
    """查询 Windows Application 日志里的进程崩溃事件（非 Windows 返回空）。"""
    if not sys.platform.startswith('win'):
        return []
    try:
        proc = subprocess.run(
            ['wevtutil.exe', 'qe', 'Application',
             '/q', '*[System[(EventID=1000 or EventID=1001 or EventID=1002)]]',
             '/c:100', '/rd:true', '/f:xml'],
            capture_output=True, timeout=timeout, check=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    text = proc.stdout.decode('utf-8', errors='replace')
    return parse_windows_crash_events_xml(
        text, pids=pids, since_ts=since_ts, until_ts=until_ts)


def classify_incident(role: str, evidence: dict) -> tuple[str, str]:
    """按证据归类根因，返回 (category, summary)。确定性规则，不编造原因。"""
    log_lines = [str(item) for item in (evidence.get('logTail') or [])]
    message = str(evidence.get('message') or '')
    exc = evidence.get('exception') or extract_exception(log_lines + [message])

    def result(category: str, summary: str) -> tuple[str, str]:
        return category, _clip(summary, 200)

    windows_events = evidence.get('windowsEvents') or []
    if windows_events:
        event = windows_events[0]
        code = str(event.get('exceptionCode') or '').lower()
        description = _WIN_EXCEPTION_CODES.get(code)
        module = event.get('faultingModule') or ''
        if description:
            summary = f'原生崩溃：{description}（异常码 {code}'
            if module:
                summary += f'，故障模块 {module}'
            summary += '）'
            return result('native_crash', summary)
        raw = event.get('message') or str(event.get('eventId') or '')
        return result('native_crash', f'Windows 进程崩溃事件：{raw[:160]}')

    fatal_line = next(
        (line.strip() for line in log_lines
         if any(marker in line for marker in _FATAL_MARKERS)), None)
    if fatal_line:
        return result('native_crash', f'Python 进程致命错误：{fatal_line[:160]}')

    if exc:
        etype = str(exc.get('type') or '')
        emsg = str(exc.get('message') or '')
        line = str(exc.get('line') or f'{etype}: {emsg}')
        low = f'{etype} {emsg}'.lower()
        if etype in ('ModuleNotFoundError', 'ImportError') or 'no module named' in low:
            return result('dependency_error', f'Python 依赖/导入错误：{line}')
        if etype in ('SyntaxError', 'IndentationError', 'TabError'):
            return result('syntax_error', f'Python 语法错误：{line}')
        if etype == 'MemoryError':
            return result('memory_error', f'Python MemoryError（内存不足）：{line}')
        if etype == 'PermissionError':
            return result('permission_error', f'Python 权限错误：{line}')
        if re.search(r'winerror 10048|address already in use|errno 98', low, re.I):
            return result('port_bind_error', f'端口绑定失败：{line}')
        if re.search(
                r'operationalerror|connection refused|could not connect to server|'
                r'too many clients|psycopg2|timeout expired', low):
            return result('database_error', f'数据库异常：{line}')
        if etype == 'FileNotFoundError':
            return result('file_error', f'文件不存在：{line}')
        if etype in ('KeyboardInterrupt', 'SystemExit'):
            return result('interrupted', f'进程被中断：{line}')
        return result('python_exception', f'Python 异常：{line}')

    metrics = evidence.get('metricsBefore') or []
    mem_values = [item.get('memAvailablePct') for item in metrics
                  if isinstance((item or {}).get('memAvailablePct'), (int, float))]
    if mem_values and min(mem_values) <= 5:
        return result('memory_pressure',
                      f'崩溃前可用内存仅 {min(mem_values):.1f}%（疑似内存不足）')

    error_line = None
    for line in reversed(log_lines):
        if re.search(r'\b(ERROR|CRITICAL|Traceback|Fatal)\b', line, re.I):
            error_line = line.strip()
            break
    if error_line:
        return result('log_error', f'崩溃前日志异常：{error_line[:160]}')

    exit_code = evidence.get('exitCode')
    if exit_code == 0:
        return result('clean_exit', '进程以退出码 0 退出（正常停止或被外部关闭）')
    if exit_code is not None:
        return result('abnormal_exit',
                      f'进程异常退出（退出码 {exit_code}），未发现明确异常日志')
    return result(
        'unknown',
        '进程消失但未发现应用异常日志或系统崩溃事件；可能被外部终止'
        '（taskkill/手动停止/系统重启）或日志缺失')


class CrashDiagnostics:
    """从采样快照 + crash-events.jsonl 生成并持久化崩溃事件。"""

    def __init__(self, cfg, store, *, now_fn=time.time, event_log_query=None,
                 log_paths=None, crash_events_file=None):
        self.cfg = cfg
        self.store = store
        self.now = now_fn
        self._event_log_query = event_log_query
        self._log_paths_override = dict(log_paths) if log_paths is not None else None
        self._crash_events_override = crash_events_file
        self._prev_status: dict[str, bool] = {}
        self._prev_pids: dict[str, list[int]] = {}
        self._prev_seen_ms: dict[str, int] = {}
        self._history: deque = deque(maxlen=METRICS_HISTORY_SIZE)
        self._events_offset: int | None = None
        self._events_inode: tuple | None = None
        self._started_at = float(now_fn())
        self._active: list[dict] = []
        self._recent: list[dict] = []
        try:
            self._recent = list(store.recent_crash_incidents(MAX_RECENT_INCIDENTS))
        except Exception:  # noqa: BLE001
            self._recent = []

    def update_config(self, cfg) -> None:
        self.cfg = cfg

    def _log_paths(self) -> dict:
        if self._log_paths_override is not None:
            return self._log_paths_override
        stack = getattr(self.cfg, 'stack', None)
        return dict(getattr(stack, 'log_files', {}) or {})

    def _crash_events_path(self) -> str:
        if self._crash_events_override:
            return str(self._crash_events_override)
        stack = getattr(self.cfg, 'stack', None)
        configured = getattr(stack, 'crash_events_file', '') if stack is not None else ''
        if configured:
            return str(configured)
        return str(Path(self.cfg.deploy_root) / 'server' / 'crash-events.jsonl')

    def _sanitize(self, text: str) -> str:
        out = str(text or '')
        stack = getattr(self.cfg, 'stack', None)
        for secret in (getattr(self.cfg, 'token', ''),
                       getattr(stack, 'db_password', '') if stack is not None else ''):
            if secret and len(str(secret)) >= 4:
                out = out.replace(str(secret), '[redacted]')
        return out

    def _push_metrics_history(self, snapshot: dict, now_ms: int) -> None:
        host = (snapshot or {}).get('host') or {}
        disks = host.get('disks') or []
        free_pcts = [d.get('free_pct') for d in disks
                     if isinstance((d or {}).get('free_pct'), (int, float))]
        role_metrics = {}
        roles = ((snapshot or {}).get('processes') or {}).get('roles') or {}
        for role, item in roles.items():
            if isinstance(item, dict):
                role_metrics[role] = {
                    'cpuPct': item.get('cpu_pct'),
                    'rssMb': item.get('rss_mb'),
                    'threads': item.get('threads'),
                }
        self._history.append({
            'tsMs': now_ms,
            'cpuPct': host.get('cpu_pct'),
            'memAvailablePct': host.get('mem_available_pct'),
            'diskFreePct': min(free_pcts) if free_pcts else None,
            'roles': role_metrics,
        })

    def _metrics_before(self, role: str) -> list[dict]:
        out = []
        for entry in list(self._history)[-METRICS_EVIDENCE_COUNT:]:
            item = {
                'tsMs': entry.get('tsMs'),
                'cpuPct': entry.get('cpuPct'),
                'memAvailablePct': entry.get('memAvailablePct'),
                'diskFreePct': entry.get('diskFreePct'),
            }
            role_metrics = (entry.get('roles') or {}).get(role) or {}
            if role_metrics:
                item['roleCpuPct'] = role_metrics.get('cpuPct')
                item['roleRssMb'] = role_metrics.get('rssMb')
                item['roleThreads'] = role_metrics.get('threads')
            out.append({key: value for key, value in item.items() if value is not None})
        return out

    def _read_log_tail(self, role: str) -> tuple[str, list[str]]:
        sources = ROLE_LOG_SOURCES.get(role, ())
        paths = self._log_paths()
        first_source = sources[0] if sources else ''
        for source in sources:
            path = paths.get(source)
            if not path:
                continue
            try:
                result = read_tail(path, offset=-1, limit=MAX_LOG_LINES)
            except Exception:  # noqa: BLE001
                continue
            if result.get('missing'):
                continue
            lines = [self._sanitize(_clip(line, MAX_LOG_LINE_CHARS))
                     for line in (result.get('lines') or [])]
            if lines:
                return source, lines
        return first_source, []

    def _query_event_log(self, pids: list[int], crash_ts: float, now_ts: float) -> list[dict]:
        if self._event_log_query is not None:
            query = self._event_log_query
        elif sys.platform.startswith('win'):
            query = query_windows_crash_events
        else:
            return []
        if not pids:
            return []
        # 合并上一事件时窗口从最早 incident ts 往前留 5 分钟
        since_ts = min(crash_ts, now_ts) - 300
        until_ts = now_ts + 30
        try:
            events = query(list(pids), since_ts, until_ts) or []
        except Exception:  # noqa: BLE001
            return []
        return [item for item in events if isinstance(item, dict)][:MAX_WINDOWS_EVENTS]

    def _build_evidence(self, role: str, *, now_ts: float, pids: list[int],
                        log_tail_override=None, traceback_override=None,
                        message=None, exit_code=None, uptime_sec=None,
                        last_seen_ms=None, detected_ms=None,
                        sources=None) -> dict:
        if log_tail_override:
            log_source = (ROLE_LOG_SOURCES.get(role) or ('proxy',))[0]
            log_lines = [self._sanitize(_clip(line, MAX_LOG_LINE_CHARS))
                         for line in str(log_tail_override).splitlines()
                         if line.strip()][-MAX_LOG_LINES:]
        else:
            log_source, log_lines = self._read_log_tail(role)
        traceback_text = str(traceback_override or '')
        traceback_lines = [self._sanitize(_clip(line, MAX_LOG_LINE_CHARS))
                           for line in traceback_text.splitlines() if line.strip()]
        if traceback_lines:
            log_lines = (traceback_lines + log_lines)[-MAX_LOG_LINES:]
        exception = extract_exception(log_lines)
        if exception is None and message:
            exception = extract_exception([message])
        windows_events = self._query_event_log(
            pids, (last_seen_ms or detected_ms or int(now_ts * 1000)) / 1000.0, now_ts)
        evidence = {
            'role': role,
            'roleLabel': ROLE_META.get(role, role),
            'pid': pids[0] if pids else None,
            'pids': sorted(set(pids)),
            'detectedAtMs': int(detected_ms if detected_ms is not None else now_ts * 1000),
            'lastSeenAtMs': int(last_seen_ms) if last_seen_ms is not None else None,
            'exitCode': exit_code,
            'uptimeSec': uptime_sec,
            'message': self._sanitize(_clip(message, 1000)) if message else None,
            'exception': exception,
            'logSource': log_source,
            'logTail': log_lines,
            'windowsEvents': windows_events,
            'metricsBefore': self._metrics_before(role),
            'sources': sorted({str(item) for item in (sources or []) if item}),
        }
        return evidence

    def _merge_evidence(self, old: dict, new: dict) -> None:
        for key in ('exitCode', 'uptimeSec', 'pid', 'lastSeenAtMs'):
            if old.get(key) is None and new.get(key) is not None:
                old[key] = new[key]
        pids = sorted(set((old.get('pids') or []) + (new.get('pids') or [])))
        old['pids'] = pids
        if pids and old.get('pid') is None:
            old['pid'] = pids[0]
        for key in ('message', 'logSource'):
            if not old.get(key) and new.get(key):
                old[key] = new[key]
        if not old.get('logTail') and new.get('logTail'):
            old['logTail'] = new['logTail']
        if not old.get('exception') and new.get('exception'):
            old['exception'] = new['exception']
        if not old.get('metricsBefore') and new.get('metricsBefore'):
            old['metricsBefore'] = new['metricsBefore']
        merged_events = list(old.get('windowsEvents') or [])
        seen = {(e.get('eventId'), e.get('time'), e.get('processId'),
                 e.get('exceptionCode')) for e in merged_events}
        for event in (new.get('windowsEvents') or []):
            key = (event.get('eventId'), event.get('time'),
                   event.get('processId'), event.get('exceptionCode'))
            if key not in seen:
                seen.add(key)
                merged_events.append(event)
        old['windowsEvents'] = merged_events[:MAX_WINDOWS_EVENTS]
        merged_sources = sorted(set((old.get('sources') or []) + (new.get('sources') or [])))
        old['sources'] = merged_sources

    def _record_incident(self, role: str, evidence: dict, ts_ms: int,
                         now_ms: int) -> dict:
        pid = evidence.get('pid')
        active = None
        for inc in reversed(self._active):
            if inc['role'] != role:
                continue
            if now_ms - inc['ts_ms'] > INCIDENT_MERGE_WINDOW_MS:
                continue
            inc_pid = inc.get('pid')
            if pid is not None and inc_pid is not None and int(pid) != int(inc_pid):
                continue
            active = inc
            break
        if active is not None:
            self._merge_evidence(active['evidence'], evidence)
            active['pid'] = active['evidence'].get('pid')
            category, summary = classify_incident(role, active['evidence'])
            active['category'] = category
            active['summary'] = summary
            active['evidence']['category'] = category
            active['evidence']['summary'] = summary
            try:
                self.store.update_crash_incident(
                    active['id'], category, summary, active['evidence'],
                    updated_at_ms=now_ms)
            except Exception as exc:  # noqa: BLE001
                logger.warning('update crash incident failed: %s', exc)
            self._update_recent(active)
            return active

        evidence['category'] = ''
        category, summary = classify_incident(role, evidence)
        evidence['category'] = category
        evidence['summary'] = summary
        try:
            incident_id = self.store.record_crash_incident(
                ts_ms, role, category, summary, evidence, updated_at_ms=now_ms)
        except Exception as exc:  # noqa: BLE001
            logger.warning('record crash incident failed: %s', exc)
            incident_id = 0
        incident = {
            'id': incident_id, 'ts_ms': int(ts_ms), 'updated_at_ms': int(now_ms),
            'role': role, 'category': category, 'summary': summary,
            'evidence': evidence, 'pid': pid,
        }
        self._active.append(incident)
        self._active = self._active[-max(1, MAX_RECENT_INCIDENTS):]
        self._update_recent(incident)
        logger.warning('crash detected role=%s category=%s summary=%s',
                       role, category, summary)
        return incident

    def _update_recent(self, incident: dict) -> None:
        public = {
            'id': incident.get('id'),
            'ts_ms': incident.get('ts_ms'),
            'updated_at_ms': incident.get('updated_at_ms'),
            'role': incident.get('role'),
            'category': incident.get('category'),
            'summary': incident.get('summary'),
            'evidence': incident.get('evidence'),
        }
        for idx, item in enumerate(self._recent):
            if item.get('id') == public['id'] and public['id']:
                self._recent[idx] = public
                break
        else:
            self._recent.insert(0, public)
        self._recent.sort(key=lambda item: (item.get('ts_ms') or 0, item.get('id') or 0),
                          reverse=True)
        self._recent = self._recent[:MAX_RECENT_INCIDENTS]

    def _read_new_crash_events(self, now_ts: float) -> list[dict]:
        path = self._crash_events_path()
        if not path:
            return []
        p = Path(path)
        try:
            stat = p.stat()
        except OSError:
            return []
        inode = (stat.st_dev, stat.st_ino)
        first_read = False
        if self._events_offset is None:
            self._events_inode = inode
            self._events_offset = max(0, stat.st_size - 256 * 1024)
            first_read = True
        elif self._events_inode != inode or stat.st_size < self._events_offset:
            self._events_inode = inode
            self._events_offset = 0
        if stat.st_size <= self._events_offset:
            return []
        try:
            with p.open('rb') as fh:
                fh.seek(self._events_offset)
                raw = fh.read(256 * 1024)
        except OSError:
            return []
        end = raw.rfind(b'\n')
        if end < 0:
            return []
        consumed = end + 1
        lines = raw[:consumed].decode('utf-8', errors='replace').splitlines()
        self._events_offset += consumed
        events = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            ts = data.get('ts')
            if not isinstance(ts, (int, float)):
                ts = now_ts
            if first_read and ts < self._started_at - 60:
                continue
            events.append(data)
        return events

    def _handle_event(self, event: dict, now_ts: float) -> dict | None:
        role = str(event.get('role') or '').strip()
        if role not in WATCH_ROLES:
            return None
        ts = event.get('ts')
        ts = float(ts) if isinstance(ts, (int, float)) else now_ts
        ts_ms = int(ts * 1000)
        pid = event.get('pid')
        pid = int(pid) if isinstance(pid, int) or (
            isinstance(pid, str) and pid.isdigit()) else None
        pids = [pid] if pid is not None else []
        evidence = self._build_evidence(
            role, now_ts=now_ts, pids=pids,
            log_tail_override=event.get('logTail'),
            traceback_override=event.get('traceback'),
            message=event.get('message'),
            exit_code=event.get('exitCode'),
            uptime_sec=event.get('uptimeSec'),
            detected_ms=ts_ms,
            sources=[str(event.get('source') or 'crash-event')],
        )
        return self._record_incident(role, evidence, ts_ms, int(now_ts * 1000))

    def _handle_transition(self, role: str, pids: list[int],
                           last_seen_ms: int, now_ms: int) -> dict:
        evidence = self._build_evidence(
            role, now_ts=now_ms / 1000.0, pids=pids,
            last_seen_ms=last_seen_ms, detected_ms=now_ms,
            sources=['monitor-transition'],
        )
        return self._record_incident(role, evidence, now_ms, now_ms)

    def observe(self, snapshot: dict, now: float | None = None) -> list[dict]:
        now_ts = float(self.now() if now is None else now)
        now_ms = int(now_ts * 1000)
        created: list[dict] = []
        for event in self._read_new_crash_events(now_ts):
            incident = self._handle_event(event, now_ts)
            if incident is not None:
                created.append(incident)
        roles = ((snapshot or {}).get('processes') or {}).get('roles') or {}
        first_observe = not self._prev_status
        for role in WATCH_ROLES:
            entry = roles.get(role)
            running = isinstance(entry, dict) and entry.get('status') == 'running'
            pids = []
            if isinstance(entry, dict):
                for pid in (entry.get('pids') or []):
                    try:
                        pids.append(int(pid))
                    except (TypeError, ValueError):
                        continue
            if not first_observe:
                was_running = bool(self._prev_status.get(role, False))
                if was_running and not running:
                    incident = self._handle_transition(
                        role, list(self._prev_pids.get(role, [])),
                        int(self._prev_seen_ms.get(role, now_ms)), now_ms)
                    created.append(incident)
            self._prev_status[role] = running
            self._prev_pids[role] = pids
            if running:
                self._prev_seen_ms[role] = now_ms
        self._push_metrics_history(snapshot or {}, now_ms)
        unique: list[dict] = []
        seen = set()
        for incident in created:
            key = incident.get('id') if incident.get('id') else id(incident)
            if key in seen:
                continue
            seen.add(key)
            unique.append(incident)
        return unique

    def recent(self, limit: int = MAX_RECENT_INCIDENTS) -> list[dict]:
        limit = max(1, min(int(limit), MAX_RECENT_INCIDENTS))
        return list(self._recent[:limit])
