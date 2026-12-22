import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from monitor import env_editor
from monitor.env_editor import (
    EnvEditorError, apply_env_updates, format_env_value, is_secret_key,
    list_env_files, parse_env_text, update_env_file,
)


def _cfg(tmp_path):
    server_env = tmp_path / 'server' / '.env'
    monitor_env = tmp_path / 'monitor' / '.env'
    server_env.parent.mkdir()
    monitor_env.parent.mkdir()
    return SimpleNamespace(
        deploy_root=tmp_path,
        stack_env_file=server_env,
        monitor_env_file=monitor_env,
    )


def _set_mtime_later(path: Path, ms: int = 5000) -> None:
    st = path.stat()
    new_ns = st.st_mtime_ns + ms * 1_000_000
    os.utime(path, ns=(st.st_atime_ns, new_ns))


def test_parse_masks_secrets_and_preserves_order(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.stack_env_file.write_text(
        '# comment\n\nAI_BATCH_CONCURRENCY=3\n'
        'DB_PASSWORD=super-secret\n'
        '  JWT_SECRET="quoted secret"\n'
        'URL=http://x?a=b\n'
        'DB_PASSWORD=last-wins\n'
        'EMPTY=\n',
        encoding='utf-8',
    )
    data = list_env_files(cfg)
    server = next(f for f in data['files'] if f['id'] == 'server')
    monitor = next(f for f in data['files'] if f['id'] == 'monitor')
    assert server['label'] == 'server/.env' and server['exists'] is True
    assert monitor['exists'] is False and monitor['mtime_ms'] == 0
    keys = [e['key'] for e in server['entries']]
    assert keys == ['AI_BATCH_CONCURRENCY', 'DB_PASSWORD', 'JWT_SECRET', 'URL', 'EMPTY']
    by_key = {e['key']: e for e in server['entries']}
    assert by_key['AI_BATCH_CONCURRENCY'] == {
        'key': 'AI_BATCH_CONCURRENCY', 'value': '3', 'secret': False, 'configured': True}
    assert by_key['DB_PASSWORD']['secret'] is True
    assert by_key['DB_PASSWORD']['value'] is None
    assert by_key['DB_PASSWORD']['configured'] is True
    assert by_key['JWT_SECRET']['value'] is None
    assert by_key['URL']['value'] == 'http://x?a=b'
    assert by_key['EMPTY']['configured'] is False
    assert 'super-secret' not in repr(data)
    assert 'last-wins' not in repr(data)


def test_secret_key_detection():
    for key in ('DB_PASSWORD', 'JWT_SECRET', 'MONITOR_TOKEN', 'API_KEY',
                'MCP_CREDENTIAL', 'OAUTH_AUTH', 'lowercase_password'):
        assert is_secret_key(key), key
    for key in ('AI_BATCH_CONCURRENCY', 'PROXY_PORT', 'BACKEND_URL'):
        assert not is_secret_key(key), key


def test_apply_updates_preserves_comments_and_order_with_crlf():
    text = (
        '# header\r\n'
        'A=1\r\n'
        '\r\n'
        '# A comment B=keep\r\n'
        'B=old\r\n'
        'C=same\r\n'
    )
    out = apply_env_updates(text, {'A': 'new value', 'B': 'x#y', 'D': 'a=b'}, ['C'])
    assert out.startswith('# header\r\nA=')
    assert '# A comment B=keep\r\n' in out
    assert 'C=' not in out
    assert out.endswith('D=a=b\r\n')
    parsed = dotenv_values(stream=__import__('io').StringIO(out))
    assert parsed['A'] == 'new value'
    assert parsed['B'] == 'x#y'
    assert parsed['D'] == 'a=b'
    assert 'C' not in parsed
    # 未改动行保持原样（包括 CRLF 与注释）
    assert '\r\n# A comment B=keep\r\n' in out


def test_duplicate_active_lines_updated_and_unset_together():
    text = 'A=1\n# A=2\nA=3\nB=9\n'
    out = apply_env_updates(text, {'A': '5'}, [])
    assert out == 'A=5\n# A=2\nA=5\nB=9\n'
    out2 = apply_env_updates(text, {}, ['A'])
    assert out2 == '# A=2\nB=9\n'


def test_parse_display_handles_quotes_and_no_trailing_newline():
    lines, entries = parse_env_text('A="hello world"\nB=plain')
    assert len(lines) == 2
    assert [(e['key'], e['value']) for e in entries] == [
        ('A', 'hello world'), ('B', 'plain')]
    assert format_env_value('') == ''
    assert format_env_value('simple') == 'simple'
    assert format_env_value('has space').startswith('"')
    assert dotenv_values(stream=__import__('io').StringIO('V=' + format_env_value('a "b" # c')))['V'] == 'a "b" # c'


def test_update_env_file_atomic_create_and_conflict(tmp_path):
    cfg = _cfg(tmp_path)
    path = cfg.stack_env_file
    path.write_text('# h\nA=1\nDB_PASSWORD=old\n', encoding='utf-8')
    before = env_editor.read_env_file(path, 'server')
    res = update_env_file(
        path, 'server', {'A': '2', 'DB_PASSWORD': 'new-secret', 'NEW_SETTING': 'v'},
        ['MISSING'], before['mtime_ms'])
    assert res['entries'] == [
        {'key': 'A', 'value': '2', 'secret': False, 'configured': True},
        {'key': 'DB_PASSWORD', 'value': None, 'secret': True, 'configured': True},
        {'key': 'NEW_SETTING', 'value': 'v', 'secret': False, 'configured': True},
    ]
    text = path.read_text(encoding='utf-8')
    assert text.startswith('# h\n') and 'NEW_SETTING=v\n' in text
    assert 'new-secret' in text  # 真实写入磁盘
    assert 'new-secret' not in repr(res)
    # 使用旧 mtime 再保存 -> 409 ENV_CHANGED
    _set_mtime_later(path)
    with pytest.raises(EnvEditorError) as exc:
        update_env_file(path, 'server', {'A': '3'}, [], before['mtime_ms'])
    assert exc.value.code == 'ENV_CHANGED' and exc.value.status == 409
    assert 'A=2' in path.read_text(encoding='utf-8')
    # 不存在文件 expected=0 时创建
    cfg.monitor_env_file.unlink(missing_ok=True)
    with pytest.raises(EnvEditorError) as exc2:
        update_env_file(cfg.monitor_env_file, 'monitor', {'X': '1'}, [], 123)
    assert exc2.value.code == 'ENV_CHANGED'
    created = update_env_file(cfg.monitor_env_file, 'monitor', {'X': '1'}, [], 0)
    assert created['exists'] is True and created['entries'][0]['key'] == 'X'


def test_validation_errors():
    path_case = [
        ({'bad-key': 'x'}, [], 'ENV_INVALID_KEY'),
        ({'A': 1}, [], 'ENV_INVALID_VALUE'),
        ({'A': 'x\ny'}, [], 'ENV_INVALID_VALUE'),
        ({'A': 'x\0y'}, [], 'ENV_INVALID_VALUE'),
        ({'A': 'x'}, ['A'], 'ENV_INVALID_PARAMS'),
        ({}, [], 'ENV_NO_CHANGES'),
        ([], [], 'ENV_INVALID_PARAMS'),
    ]
    for updates, unset, code in path_case:
        with pytest.raises(EnvEditorError) as exc:
            env_editor.validate_updates(updates, unset)
        assert exc.value.code == code, (updates, unset)
    with pytest.raises(EnvEditorError) as exc:
        env_editor.validate_updates({'A': 'x' * 4001}, [])
    assert exc.value.code == 'ENV_INVALID_VALUE'


def test_symlink_and_atomic_failure_leave_original(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    path = cfg.stack_env_file
    path.write_text('A=1\n', encoding='utf-8')
    mtime = env_editor.read_env_file(path, 'server')['mtime_ms']

    def boom(src, dst):
        raise OSError('disk full')

    monkeypatch.setattr(env_editor.os, 'replace', boom)
    with pytest.raises(EnvEditorError) as exc:
        update_env_file(path, 'server', {'A': '2'}, [], mtime)
    assert exc.value.code == 'ENV_WRITE_FAILED'
    assert path.read_text(encoding='utf-8') == 'A=1\n'
    leftovers = [p.name for p in path.parent.iterdir() if '.tmp-' in p.name]
    assert leftovers == []
    monkeypatch.undo()

    link = path.parent / 'link.env'
    try:
        if hasattr(os, 'symlink'):
            link.symlink_to(path)
    except (OSError, NotImplementedError):
        pytest.skip('当前平台无创建符号链接权限')
    with pytest.raises(EnvEditorError) as exc2:
        env_editor.read_env_file(link, 'server', 'server/.env')
    assert exc2.value.code == 'ENV_SYMLINK'
    with pytest.raises(EnvEditorError) as exc3:
        update_env_file(link, 'server', {'A': '2'}, [], mtime)
    assert exc3.value.code == 'ENV_SYMLINK'
