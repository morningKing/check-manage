import sys, os
from unittest.mock import MagicMock, patch
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import utils.memory as mem

def setup_function():
    mem.reset_memory_singleton()

def test_mem0_ops_run_on_dedicated_thread():
    """Regression: mem0 native calls must run on the dedicated single thread
    (chromadb/onnxruntime segfault otherwise under the app's many threads)."""
    import threading
    fake = MagicMock()
    seen = {}
    def rec(**kw):
        seen['thread'] = threading.current_thread().name
        return {'results': []}
    fake.search.side_effect = rec
    with patch.object(mem, 'get_memory', return_value=fake):
        mem.search_memory('u', 'q')
    assert seen.get('thread', '').startswith('mem0'), seen


def test_get_memory_none_when_disabled():
    with patch.object(mem, 'get_ai_settings', return_value={'mem0Enabled': False, 'apiKey': 'sk'}):
        assert mem.get_memory() is None

def test_search_empty_when_disabled():
    with patch.object(mem, 'get_ai_settings', return_value={'mem0Enabled': False, 'apiKey': 'sk'}):
        assert mem.search_memory('u', 'q') == []

def test_search_scopes_by_user_and_unwraps_results():
    fake = MagicMock()
    fake.search.return_value = {'results': [{'id': '1', 'memory': '喜欢 Python'}]}
    with patch.object(mem, 'get_memory', return_value=fake):
        out = mem.search_memory('alice', '技术', limit=3)
    fake.search.assert_called_once_with(query='技术', filters={'user_id': 'alice'}, limit=3)
    assert out == [{'id': '1', 'memory': '喜欢 Python'}]

def test_render_memory_block_formats_lines():
    block = mem.render_memory_block([{'memory': '喜欢 Python'}, {'memory': '在用 PostgreSQL'}, {'memory': ''}])
    assert '喜欢 Python' in block and '在用 PostgreSQL' in block
    assert block.startswith('[关于当前用户的长期记忆')
    assert block.endswith('\n\n')

def test_render_memory_block_empty_returns_empty():
    assert mem.render_memory_block([]) == ''

def test_auto_memory_write_apis_removed():
    """2026-12-16：记忆暂时只允许人工主动追加——自动抽取/批任务归档写入 API 均已移除。"""
    import utils.memory as memory
    import utils.memory_local as memory_local
    import utils.memory_registry as registry
    for mod in (memory, memory_local, registry):
        assert not hasattr(mod, 'extract_from_turn')
        assert not hasattr(mod, 'add_memory')
    assert hasattr(memory, 'add_memory_text')
    assert hasattr(registry, 'add_memory_text')
