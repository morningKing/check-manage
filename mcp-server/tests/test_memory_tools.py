import sys, os
from unittest.mock import patch
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from context import ToolContext
from tools import memory as memtool

CTX = ToolContext(session_id='s', user_id='alice', role='developer')

def test_search_scopes_to_user():
    with patch('tools.memory.memory_client.search', return_value=[{'id': '1', 'memory': '喜欢 Python'}]) as s:
        out = memtool.handle_search({'query': '技术', 'limit': 3}, CTX)
    s.assert_called_once_with('alice', '技术', 3)
    assert '喜欢 Python' in out

def test_delete():
    with patch('tools.memory.memory_client.delete') as d:
        memtool.handle_delete({'memoryId': 'm1'}, CTX)
    d.assert_called_once_with('m1')


def test_memory_add_tool_removed():
    """2026-12-16：记忆暂时只能由人主动追加——agent 侧 memory_add 写入工具已移除。"""
    assert not hasattr(memtool, 'ADD')
    assert not hasattr(memtool, 'handle_add')


KEFU_CTX = ToolContext(session_id='s', user_id='kefu-bot', role='kefu-guest')


def test_memory_search_blocked_for_kefu():
    import pytest
    with pytest.raises(PermissionError):
        memtool.handle_search({'query': 'x'}, KEFU_CTX)


def test_memory_delete_blocked_for_kefu():
    import pytest
    with pytest.raises(PermissionError):
        memtool.handle_delete({'memoryId': 'm1'}, KEFU_CTX)
