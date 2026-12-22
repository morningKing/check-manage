"""OPENCODE_PORT 配置生效链路（config.py 与 opencode_launch 对齐）。

背景：OPENCODE_BASE_URL 可配但 `opencode serve` 启动命令未带 --port，
改端口后平台访问、健康探测与自动拉起进程不在同一端口。这里锁定：
  1. 只设置 OPENCODE_PORT 时，config.OPENCODE_BASE_URL 自动采用该端口；
  2. 只改 OPENCODE_BASE_URL 端口时，OPENCODE_PORT/启动命令跟随 URL 端口；
  3. 两者都设置时 OPENCODE_PORT 优先覆盖 URL 端口，主机/路径保留。
"""
import importlib
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def _reload_config(monkeypatch, *, port=None, base_url=None):
    for name, value in (('OPENCODE_PORT', port), ('OPENCODE_BASE_URL', base_url)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(value))
    monkeypatch.setattr('dotenv.load_dotenv', lambda *a, **kw: False)
    import config
    return importlib.reload(config)


@pytest.fixture(autouse=True)
def _restore_config():
    yield
    import config
    importlib.reload(config)


def test_open_code_port_only_overrides_default_base_url(monkeypatch):
    cfg = _reload_config(monkeypatch, port=4512)
    assert cfg.OPENCODE_PORT == 4512
    assert cfg.OPENCODE_BASE_URL == 'http://127.0.0.1:4512'


def test_open_code_base_url_port_is_used_when_port_unset(monkeypatch):
    cfg = _reload_config(monkeypatch, base_url='http://127.0.0.1:4513')
    assert cfg.OPENCODE_PORT == 4513
    assert cfg.OPENCODE_BASE_URL == 'http://127.0.0.1:4513'


def test_open_code_port_wins_over_base_url_port(monkeypatch):
    cfg = _reload_config(
        monkeypatch, port=4514, base_url='http://192.0.2.10:4096/oc')
    assert cfg.OPENCODE_PORT == 4514
    assert cfg.OPENCODE_BASE_URL == 'http://192.0.2.10:4514/oc'
