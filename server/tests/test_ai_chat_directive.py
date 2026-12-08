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


def test_agent_directive_instructs_memory_tools():
    """2026-11-29：长期记忆只有显式写入通道（启发式/agent 工具/手动），
    directive 必须引导 agent 主动调用 memory_add / memory_search，
    否则普通对话永远攒不下记忆、跨会话注入也无从谈起。"""
    from routes.ai_chat import _AGENT_DIRECTIVE
    assert 'memory_add' in _AGENT_DIRECTIVE
    assert 'memory_search' in _AGENT_DIRECTIVE
