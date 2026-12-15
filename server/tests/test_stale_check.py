"""stale_check 残留体检脚本的轻量测试（分类映射 + collect 形状）。

不 mock 进程扫描：collect() 是只读的（netstat/tasklist/wmic + /proc），
在本机与 CI 均可跑；断言只覆盖形状与分类映射，不依赖具体机器状态。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

import stale_check  # noqa: E402


def test_classify_known_roles():
    assert stale_check._classify('python proxy.py') == '代理(proxy)'
    assert stale_check._classify(
        'python -c "import app; from waitress import serve"') == '后端'
    assert stale_check._classify('python app.py') == '后端'
    assert stale_check._classify('opencode.exe serve') == 'OC serve'
    assert stale_check._classify(
        'python -c "from multiprocessing.spawn import spawn_main" '
        '--multiprocessing-fork') == 'python 多进程子进程'
    assert stale_check._classify('some-random-binary --x') == '未知'


def test_port_parsing():
    assert stale_check._port('http://127.0.0.1:3001', 9999) == 3001
    assert stale_check._port('http://host-without-port', 9999) == 9999
    assert stale_check._port('not a url', 9999) == 9999


def test_classify_openapi_backend_by_command_line():
    assert stale_check._classify(
        'python -c "import openapi_app; from waitress import serve; '
        'serve(openapi_app.app, host=\'127.0.0.1\', port=3004, threads=12)"'
    ) == '对外API后端'
    # 主后端的 waitress 命令行仍归「后端」——「多后端并存」只数这一类
    assert stale_check._classify(
        'python -c "import app; from waitress import serve"') == '后端'


def test_split_findings_flags_enabled_but_missing():
    out = stale_check._split_findings([], True, 3004)
    assert len(out) == 1 and '未在监听' in out[0]['title']
    assert 'proxy-openapi.log' in out[0]['suggest']


def test_split_findings_flags_leftover_when_disabled():
    out = stale_check._split_findings(
        [{'pid': 9, 'kind': '对外API后端'}], False, 3004)
    assert len(out) == 1 and '仍在监听' in out[0]['title']
    assert ('/PID 9' in out[0]['suggest']) or (' 9' in out[0]['suggest'])


def test_split_findings_quiet_when_consistent():
    assert stale_check._split_findings(
        [{'pid': 9, 'kind': '对外API后端'}], True, 3004) == []
    assert stale_check._split_findings([], False, 3004) == []


def test_collect_shape():
    r = stale_check.collect()
    assert set(r) >= {'listeners', 'serveOwnership', 'orphans', 'ocServeLog',
                      'findings', 'serveCreated', 'serveStale', 'newestSpawnTs'}
    assert isinstance(r['listeners'], list)
    assert isinstance(r['findings'], list)
    assert r['serveOwnership'] in ('platform', 'external', 'unknown', 'none')
    assert 'path' in r['ocServeLog'] and 'exists' in r['ocServeLog']
    for it in r['listeners']:
        assert {'pid', 'port', 'role', 'kind'} <= set(it)


def test_serve_stale_logic():
    """新旧判定：无记录=残留；取不到创建时间不判（不误杀）；偏差超容忍=残留。"""
    assert stale_check._serve_stale(None, None) is True
    assert stale_check._serve_stale(1000.0, None) is True
    assert stale_check._serve_stale(None, 1000.0) is False
    assert stale_check._serve_stale(1000.0, 1005.0) is False   # 数秒内一致
    assert stale_check._serve_stale(1000.0, 2000.0) is True


def test_newest_spawn_ts_from_log(tmp_path):
    p = tmp_path / 'oc-serve.log'
    p.write_text('===== oc-serve spawn (proxy) 2026-10-15 10:00:00 =====\n'
                 'noise line\n'
                 '===== oc-serve spawn (restart) 2026-10-15 17:36:15 =====\n',
                 encoding='utf-8')
    ts = stale_check._newest_spawn_ts(str(p))
    assert ts is not None
    import datetime
    assert datetime.datetime.fromtimestamp(ts).strftime(
        '%Y-%m-%d %H:%M:%S') == '2026-10-15 17:36:15'   # 取最近一条
    assert stale_check._newest_spawn_ts(str(tmp_path / 'nope.log')) is None


def test_platform_child_cmd_patterns():
    """平台子进程孤儿判定：backend/MCP/proxy 命中；OC serve 与无关进程不命中
    （serve 按设计在父进程退出后存活，另行判定）。"""
    assert stale_check._platform_child_cmd(
        'F:\\py\\python.exe -c "import app; from waitress import serve"')
    assert stale_check._platform_child_cmd('python app.py')
    assert stale_check._platform_child_cmd('python proxy.py')
    assert stale_check._platform_child_cmd('python mcp-server/main.py')
    assert not stale_check._platform_child_cmd('opencode.exe serve')
    assert not stale_check._platform_child_cmd('python scripts/stale_check.py')
    assert not stale_check._platform_child_cmd('')


def test_normalize_wmic_text_strips_leading_blank():
    """wmic 输出以 \\r\\r\\n 开头——不剥掉会让 CSV 首行空串当表头（键全 None）。"""
    t = stale_check._normalize_wmic_text('\r\r\nNode,A\r\r\nX,1\r\r\n')
    assert t.startswith('Node,A')
    assert t.endswith('X,1\n')


def test_parse_wmic_list_commas_and_continuations():
    """列表格式：值内逗号安全（CSV 会拆坏 waitress 命令行）+ 续行拼回上键。"""
    text = ('\r\r\n'
            'CommandLine=F:\\x\\python.exe -c "import app; serve(host=\\"0.0.0.0\\", '
            'port=3002, threads=32)"\r\r\n'
            'ProcessId=41472\r\r\n'
            '\r\r\n'
            'CommandLine=multi line\r\r\n  continued part\r\r\n'
            'ProcessId=999\r\r\n')
    recs = stale_check._parse_wmic_list(text)
    assert len(recs) == 2
    assert recs[0]['ProcessId'] == '41472'
    assert 'port=3002, threads=32' in recs[0]['CommandLine']
    assert recs[1]['CommandLine'] == 'multi line continued part'
