"""Web 化 .env 配置读取/修改：保留注释与顺序，敏感值永不回显。"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
from pathlib import Path

from monitor.config import monitor_env_path

KEY_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
SECRET_RE = re.compile(r'(PASSWORD|SECRET|TOKEN|KEY|CREDENTIAL|AUTH)', re.IGNORECASE)
_ACTIVE_LINE_RE = re.compile(r'^(?P<indent>[ \t]*)(?P<key>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=(?P<value>.*)$')
_SAFE_RAW_RE = re.compile(r'^[A-Za-z0-9_./:@%+,=\-]+$')
MAX_KEY_LEN = 128
MAX_VALUE_LEN = 4000
ENV_FILE_IDS = ('server', 'monitor')
ENV_LABELS = {'server': 'server/.env', 'monitor': 'monitor/.env'}


class EnvEditorError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def is_secret_key(key: str) -> bool:
    return bool(SECRET_RE.search(str(key or '')))


def _split_ending(raw: str) -> tuple[str, str]:
    if raw.endswith('\r\n'):
        return raw[:-2], '\r\n'
    if raw.endswith('\n'):
        return raw[:-1], '\n'
    if raw.endswith('\r'):
        return raw[:-1], '\r'
    return raw, ''


def _detect_newline(text: str) -> str:
    if '\r\n' in text:
        return '\r\n'
    return '\n'


def parse_display_value(raw_value: str) -> str:
    value = raw_value.strip()
    if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
        inner = value[1:-1]
        if value[0] == '"':
            try:
                decoded = json.loads(value)
                if isinstance(decoded, str):
                    return decoded
            except json.JSONDecodeError:
                return inner
        return inner
    return value


def format_env_value(value: str) -> str:
    if value == '':
        return ''
    if _SAFE_RAW_RE.match(value) and value == value.strip() and '#' not in value:
        return value
    # JSON 双引号字符串与 python-dotenv 的双引号解码兼容（值内禁止换行）
    return json.dumps(value, ensure_ascii=False)


def validate_key(key) -> str:
    if not isinstance(key, str) or not key or len(key) > MAX_KEY_LEN or not KEY_RE.match(key):
        raise EnvEditorError('ENV_INVALID_KEY', f'非法配置键: {key!r}')
    return key


def validate_value(value) -> str:
    if not isinstance(value, str):
        raise EnvEditorError('ENV_INVALID_VALUE', '配置值必须是字符串')
    if len(value) > MAX_VALUE_LEN:
        raise EnvEditorError('ENV_INVALID_VALUE', f'配置值过长（最多 {MAX_VALUE_LEN} 字符）')
    if '\r' in value or '\n' in value or '\0' in value:
        raise EnvEditorError('ENV_INVALID_VALUE', '配置值不能包含换行或 NUL 字符')
    return value


def parse_env_text(text: str) -> tuple[list[str], list[dict]]:
    """返回 (原始行列表, 生效条目列表)。条目按首次出现顺序，重复键取最后一条的值。"""
    lines = text.splitlines(keepends=True)
    order: list[str] = []
    by_key: dict[str, dict] = {}
    for idx, raw in enumerate(lines):
        content, _ending = _split_ending(raw)
        stripped = content.lstrip(' \t')
        if not stripped or stripped.startswith('#'):
            continue
        match = _ACTIVE_LINE_RE.match(content)
        if not match:
            continue
        key = match.group('key')
        value = parse_display_value(match.group('value'))
        if key not in by_key:
            order.append(key)
            by_key[key] = {'key': key, 'value': value, 'line_indexes': []}
        by_key[key]['value'] = value
        by_key[key]['line_indexes'].append(idx)
    return lines, [by_key[key] for key in order]


def apply_env_updates(text: str, updates: dict[str, str], unset: list[str]) -> str:
    """只改写受影响的生效行；注释、空行、其它行原样保留，新键追加到末尾。"""
    newline = _detect_newline(text)
    lines = text.splitlines(keepends=True)
    unset_set = set(unset)
    existing_keys: set[str] = set()
    out: list[str] = []
    for raw in lines:
        content, ending = _split_ending(raw)
        stripped = content.lstrip(' \t')
        match = None
        if stripped and not stripped.startswith('#'):
            match = _ACTIVE_LINE_RE.match(content)
        if match:
            key = match.group('key')
            existing_keys.add(key)
            if key in unset_set:
                continue
            if key in updates:
                indent = match.group('indent')
                out.append(f'{indent}{key}={format_env_value(updates[key])}{ending}')
                continue
        out.append(raw)
    for key, value in updates.items():
        if key in existing_keys:
            continue
        if out and not out[-1].endswith(('\n', '\r')):
            out[-1] += newline
        out.append(f'{key}={format_env_value(value)}{newline}')
    return ''.join(out)


def _mtime_ms(st: os.stat_result) -> int:
    return int(st.st_mtime * 1000)


def _entry_view(entry: dict) -> dict:
    secret = is_secret_key(entry['key'])
    value = entry['value']
    return {
        'key': entry['key'],
        'value': None if secret else value,
        'secret': secret,
        'configured': value != '',
    }


def read_env_file(path: Path, file_id: str, label: str | None = None) -> dict:
    path = Path(path)
    label = label or ENV_LABELS.get(file_id, file_id)
    if path.is_symlink():
        raise EnvEditorError('ENV_SYMLINK', f'{label} 是符号链接，拒绝读取/修改')
    if not path.exists():
        return {'id': file_id, 'label': label, 'exists': False, 'mtime_ms': 0, 'entries': []}
    if not path.is_file():
        raise EnvEditorError('ENV_NOT_FILE', f'{label} 不是普通文件')
    try:
        st = path.stat()
        text = path.read_bytes().decode('utf-8')
    except UnicodeDecodeError:
        raise EnvEditorError('ENV_ENCODING', f'{label} 不是合法 UTF-8 文本')
    except OSError as exc:
        raise EnvEditorError('ENV_READ_FAILED', f'读取 {label} 失败: {exc.strerror or exc}', 500)
    _lines, entries = parse_env_text(text)
    return {
        'id': file_id,
        'label': label,
        'exists': True,
        'mtime_ms': _mtime_ms(st),
        'entries': [_entry_view(e) for e in entries],
    }


def env_file_target(cfg, file_id: str) -> tuple[Path, str]:
    if file_id == 'server':
        return Path(cfg.stack_env_file), ENV_LABELS['server']
    if file_id == 'monitor':
        return monitor_env_path(cfg), ENV_LABELS['monitor']
    raise EnvEditorError('ENV_INVALID_FILE', "file 只支持 server / monitor")


def list_env_files(cfg) -> dict:
    files = []
    for file_id in ENV_FILE_IDS:
        path, label = env_file_target(cfg, file_id)
        files.append(read_env_file(path, file_id, label))
    return {'files': files}


def validate_updates(updates, unset) -> tuple[dict[str, str], list[str]]:
    if not isinstance(updates, dict):
        raise EnvEditorError('ENV_INVALID_PARAMS', 'updates 必须是对象')
    if not isinstance(unset, list):
        raise EnvEditorError('ENV_INVALID_PARAMS', 'unset 必须是数组')
    clean_updates: dict[str, str] = {}
    for key, value in updates.items():
        clean_key = validate_key(key)
        clean_updates[clean_key] = validate_value(value)
    clean_unset: list[str] = []
    for key in unset:
        clean_key = validate_key(key)
        if clean_key not in clean_unset:
            clean_unset.append(clean_key)
    overlap = set(clean_updates) & set(clean_unset)
    if overlap:
        raise EnvEditorError('ENV_INVALID_PARAMS', f'同一键不能同时更新和删除: {sorted(overlap)[0]}')
    if not clean_updates and not clean_unset:
        raise EnvEditorError('ENV_NO_CHANGES', '没有需要保存的修改')
    return clean_updates, clean_unset


def _atomic_write(path: Path, text: str) -> None:
    parent = path.parent
    if not parent.is_dir():
        raise EnvEditorError('ENV_WRITE_FAILED', f'目录不存在: {parent}', 500)
    old_mode = None
    if path.exists():
        try:
            old_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            old_mode = None
    tmp = parent / f'.{path.name}.tmp-{secrets.token_hex(6)}'
    try:
        tmp.write_text(text, encoding='utf-8', newline='')
        if old_mode is not None:
            try:
                os.chmod(tmp, old_mode)
            except OSError:
                pass
        os.replace(tmp, path)
    except EnvEditorError:
        raise
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise EnvEditorError('ENV_WRITE_FAILED', f'写入配置失败: {exc.strerror or exc}', 500)


def update_env_file(path: Path, file_id: str, updates, unset, expected_mtime_ms,
                    label: str | None = None) -> dict:
    label = label or ENV_LABELS.get(file_id, file_id)
    clean_updates, clean_unset = validate_updates(updates, unset)
    if not isinstance(expected_mtime_ms, int) or isinstance(expected_mtime_ms, bool):
        raise EnvEditorError('ENV_INVALID_PARAMS', 'expected_mtime_ms 必须是整数')
    path = Path(path)
    if path.is_symlink():
        raise EnvEditorError('ENV_SYMLINK', f'{label} 是符号链接，拒绝修改')
    exists = path.exists()
    if exists and not path.is_file():
        raise EnvEditorError('ENV_NOT_FILE', f'{label} 不是普通文件')
    if exists:
        try:
            st = path.stat()
        except OSError as exc:
            raise EnvEditorError('ENV_READ_FAILED', f'读取 {label} 失败: {exc.strerror or exc}', 500)
        if expected_mtime_ms != _mtime_ms(st):
            raise EnvEditorError('ENV_CHANGED', f'{label} 已被外部修改，请刷新后重试', 409)
        try:
            text = path.read_bytes().decode('utf-8')
        except UnicodeDecodeError:
            raise EnvEditorError('ENV_ENCODING', f'{label} 不是合法 UTF-8 文本')
        except OSError as exc:
            raise EnvEditorError('ENV_READ_FAILED', f'读取 {label} 失败: {exc.strerror or exc}', 500)
    else:
        if expected_mtime_ms not in (0, None):
            raise EnvEditorError('ENV_CHANGED', f'{label} 不存在，请刷新后重试', 409)
        text = ''
    new_text = apply_env_updates(text, clean_updates, clean_unset)
    _atomic_write(path, new_text)
    return read_env_file(path, file_id, label)
