"""Test that the AI chat agent directive instructs emission of diagram fences."""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def test_agent_directive_mentions_diagram_fences():
    """Verify the directive instructs mermaid and echarts fence emission."""
    from routes.ai_chat import _AGENT_DIRECTIVE
    assert 'mermaid' in _AGENT_DIRECTIVE
    assert 'echarts' in _AGENT_DIRECTIVE


def test_agent_directive_mentions_query_collection():
    from routes.ai_chat import _AGENT_DIRECTIVE
    assert 'query_collection' in _AGENT_DIRECTIVE


def test_agent_directive_says_results_render_as_table():
    """Agent should not re-state query data as text; results render as a table."""
    from routes.ai_chat import _AGENT_DIRECTIVE
    assert '表格呈现' in _AGENT_DIRECTIVE


def test_agent_directive_does_not_instruct_memory_add():
    """2026-12-16：记忆暂时只允许人工主动追加——directive 不再引导 agent 写入记忆
    （memory_add 工具与内部 add 通道已移除），但仍可检索已手动添加的记忆。"""
    from routes.ai_chat import _AGENT_DIRECTIVE
    assert 'memory_add' not in _AGENT_DIRECTIVE
    assert '不要自行写入记忆' in _AGENT_DIRECTIVE
    assert 'memory_search' in _AGENT_DIRECTIVE
