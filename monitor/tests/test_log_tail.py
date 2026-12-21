from monitor.log_tail import read_tail


def _write(path, data: bytes) -> None:
    path.write_bytes(data)


def test_initial_tail_window_and_offset(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'line1\nline2\nline3\n')
    r = read_tail(str(p), offset=-1, limit=2)
    assert r == {'offset': len(b'line1\nline2\nline3\n'), 'size': 18,
                 'rotated': False, 'truncated': False, 'missing': False,
                 'lines': ['line2', 'line3']}


def test_incremental_read_keeps_partial_line_for_next_poll(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'one\n')
    r1 = read_tail(str(p), offset=-1, limit=10)
    assert r1['lines'] == ['one']
    with p.open('ab') as f:
        f.write(b'two\npart')
    r2 = read_tail(str(p), offset=r1['offset'], limit=10)
    assert r2['lines'] == ['two']
    assert r2['offset'] == len(b'one\ntwo\n')
    r3 = read_tail(str(p), offset=r2['offset'], limit=10)
    assert r3['lines'] == []
    with p.open('ab') as f:
        f.write(b'ial\n')
    r4 = read_tail(str(p), offset=r2['offset'], limit=10)
    assert r4['lines'] == ['partial']


def test_rotation_detected_when_offset_exceeds_size(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'first line\nsecond line\n')
    r = read_tail(str(p), offset=100, limit=10)
    assert r['rotated'] is True
    assert r['lines'] == ['first line', 'second line']


def test_truncated_and_missing(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'a\n' * 10)
    r = read_tail(str(p), offset=0, limit=3)
    assert r['lines'] == ['a', 'a', 'a'] and r['truncated'] is True
    missing = read_tail(str(tmp_path / 'none.log'), offset=-1)
    assert missing['missing'] is True and missing['lines'] == []


def test_long_line_truncated_and_skip_marker(tmp_path):
    p = tmp_path / 'a.log'
    p.write_bytes(b'x' * 4500 + b'\n')
    r = read_tail(str(p), offset=-1, limit=10)
    assert r['lines'][0].endswith(' …[已截断]')
    assert len(r['lines'][0]) == 4000 + len(' …[已截断]')
    p2 = tmp_path / 'b.log'
    p2.write_bytes(b'y' * (256 * 1024))
    r2 = read_tail(str(p2), offset=0, limit=10)
    assert r2['lines'] == ['…[超长行已跳过 262144 字节]']
    # 精确口径：跳过标记仅 1 行、未达 limit 且已读到 EOF，truncated=False（对齐旧契约）
    assert r2['truncated'] is False
