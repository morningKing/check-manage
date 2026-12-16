"""Tests for batch workspace provisioning (clone agent/skill repo into .opencode-provision/)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def _make_repo(path):
    """A throwaway git repo laid out like an OpenCode config dir."""
    root = Path(path)
    (root / 'agent').mkdir(parents=True)
    (root / 'agent' / 'my-agent.md').write_text(
        '---\ndescription: my project agent\nmode: primary\n---\n'
        '# my project agent\n', encoding='utf-8')
    (root / 'skill' / 'my-skill').mkdir(parents=True)
    (root / 'skill' / 'my-skill' / 'SKILL.md').write_text('# my skill', encoding='utf-8')
    subprocess.run(['git', 'init', '-q', path], check=True, capture_output=True)
    subprocess.run(['git', '-C', path, 'add', '-A'], check=True, capture_output=True)
    subprocess.run(['git', '-C', path, '-c', 'user.name=t', '-c', 'user.email=t@t',
                    'commit', '-q', '-m', 'init'], check=True, capture_output=True)


def test_provision_clones_repo_and_merges_opencode_config(tmp_path):
    from utils.batch_engine import BatchWorker
    src = str(tmp_path / 'src')
    _make_repo(src)
    ws = str(tmp_path / 'ws')
    os.makedirs(ws)
    # 已有工作区配置（MCP/permission）必须被合并保留
    (Path(ws) / 'opencode.json').write_text(json.dumps({
        'mcp': {'check-manage': {'type': 'remote'}},
        'permission': {'external_directory': 'allow'}}), encoding='utf-8')
    warn = BatchWorker._provision_workspace(ws, src, '')
    assert warn is None
    # repo root contents land under .opencode-provision/；关键：不创建 .opencode/（否则触发 OC bootstrap）
    assert os.path.isfile(os.path.join(ws, '.opencode-provision', 'agent', 'my-agent.md'))
    assert os.path.isfile(os.path.join(ws, '.opencode-provision', 'skill', 'my-skill', 'SKILL.md'))
    assert not os.path.exists(os.path.join(ws, '.opencode'))
    # cloned .git is stripped
    assert not os.path.isdir(os.path.join(ws, '.opencode-provision', '.git'))
    cfg = json.loads((Path(ws) / 'opencode.json').read_text(encoding='utf-8'))
    assert cfg['mcp'] == {'check-manage': {'type': 'remote'}}
    assert cfg['permission'] == {'external_directory': 'allow'}
    agent = cfg['agent']['my-agent']
    assert agent['description'] == 'my project agent'
    assert agent['mode'] == 'primary'
    assert '# my project agent' in agent['prompt']
    skill_dir = os.path.abspath(os.path.join(ws, '.opencode-provision', 'skill'))
    assert skill_dir in cfg['skills']['paths']
    # 重试幂等：第二次调用覆盖旧克隆且不报「已存在」
    warn2 = BatchWorker._provision_workspace(ws, src, '')
    assert warn2 is None
    assert os.path.isfile(os.path.join(ws, '.opencode-provision', 'skill', 'my-skill', 'SKILL.md'))
    cfg2 = json.loads((Path(ws) / 'opencode.json').read_text(encoding='utf-8'))
    assert cfg2['skills']['paths'] == [skill_dir]


def test_provision_empty_repo_is_noop(tmp_path):
    from utils.batch_engine import BatchWorker
    ws = str(tmp_path / 'ws')
    os.makedirs(ws)
    assert BatchWorker._provision_workspace(ws, '', '') is None
    assert BatchWorker._provision_workspace(ws, None, None) is None
    assert not os.path.exists(os.path.join(ws, '.opencode'))
    assert not os.path.exists(os.path.join(ws, '.opencode-provision'))


def test_check_agent_validates_primary_subagent_unknown(monkeypatch):
    """Fail fast on an unusable batch agent: empty→ok, primary→ok, subagent and
    unknown→clear error (the silent-3min-stall bug)."""
    import utils.batch_engine as eng
    from utils.batch_engine import BatchWorker
    from unittest.mock import MagicMock
    fake = MagicMock()
    fake.list_agents.return_value = [
        {'name': 'build', 'mode': 'primary'},
        {'name': 'plan', 'mode': 'primary'},
        {'name': 'explore', 'mode': 'subagent'},
    ]
    monkeypatch.setattr(eng, 'opencode_client', fake)
    assert BatchWorker._check_agent('', 'd') is None          # default
    assert BatchWorker._check_agent('build', 'd') is None      # primary
    sub = BatchWorker._check_agent('explore', 'd')
    assert sub and 'subagent' in sub
    unknown = BatchWorker._check_agent('nope', 'd')
    assert unknown and '不存在' in unknown


def test_check_agent_degrades_when_opencode_unavailable(monkeypatch):
    """If OpenCode can't be queried, don't block the run (create_session will
    surface the real connectivity error)."""
    import utils.batch_engine as eng
    from utils.batch_engine import BatchWorker
    from unittest.mock import MagicMock
    fake = MagicMock()
    fake.list_agents.side_effect = RuntimeError('opencode down')
    monkeypatch.setattr(eng, 'opencode_client', fake)
    assert BatchWorker._check_agent('build', 'd') is None


def test_provision_bad_repo_returns_warning_not_raises(tmp_path):
    """Degrade gracefully: a clone failure returns a warning string (the run
    continues with global agents/skills) instead of raising."""
    from utils.batch_engine import BatchWorker
    ws = str(tmp_path / 'ws')
    os.makedirs(ws)
    warn = BatchWorker._provision_workspace(ws, str(tmp_path / 'nope-does-not-exist'), '')
    assert isinstance(warn, str) and '克隆失败' in warn
