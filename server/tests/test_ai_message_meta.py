"""Tests for ai.sessions.ai_message_meta (timing / tokens / cost extraction)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ai.sessions.ai_message_meta import (
    meta_from_info, aggregate_metas, public_meta, tool_duration_ms,
    generation_ms_from_parts)


def test_generation_ms_sums_text_and_reasoning_windows_only():
    """token 速度分母 = 文本/推理 part 生成窗口之和（工具间隙不计）。

    2026-12-05 报障：此前用 info.time 的毛时长（含工具/排队）当分母，速度被
    严重压低。"""
    parts = [
        {'type': 'reasoning', 'time': {'start': 1000, 'end': 1500}},
        {'type': 'tool', 'state': {'time': {'start': 1500, 'end': 6500}}},
        {'type': 'text', 'time': {'start': 7000, 'end': 9000}},
        {'type': 'text', 'text': 'no time'},                 # 无窗口 → 跳过
    ]
    assert generation_ms_from_parts(parts) == 2500
    assert generation_ms_from_parts([{'type': 'tool'}]) is None
    assert generation_ms_from_parts([]) is None
    assert generation_ms_from_parts(None) is None


def test_meta_from_info_with_parts_adds_generation_ms():
    info = {'time': {'created': 1000, 'completed': 10000},
            'tokens': {'input': 100, 'output': 50}, 'cost': 0}
    parts = [{'type': 'text', 'time': {'start': 2000, 'end': 4000}}]
    m = meta_from_info(info, parts)
    assert m['durationMs'] == 9000
    assert m['generationMs'] == 2000
    # 无 part 时间（旧数据）→ 不带 generationMs，绝不拿毛时长冒充
    assert 'generationMs' not in meta_from_info(info)


def test_aggregate_sums_generation_windows():
    m1 = meta_from_info({'time': {'created': 1000, 'completed': 3000},
                         'tokens': {'input': 100, 'output': 20}, 'cost': 0},
                        [{'type': 'text', 'time': {'start': 1200, 'end': 2200}}])
    m2 = meta_from_info({'time': {'created': 3010, 'completed': 6000},
                         'tokens': {'input': 250, 'output': 35}, 'cost': 0},
                        [{'type': 'text', 'time': {'start': 4000, 'end': 5000}}])
    agg = aggregate_metas([m1, m2])
    assert agg['durationMs'] == 5000
    assert agg['generationMs'] == 2000
    assert public_meta(agg)['generationMs'] == 2000
    # 都没有窗口 → 聚合也不带该键
    assert 'generationMs' not in aggregate_metas([
        meta_from_info({'time': {'created': 1, 'completed': 2},
                        'tokens': {'input': 1, 'output': 1}, 'cost': 0})])


def test_meta_from_info_basic():
    info = {
        'role': 'assistant',
        'time': {'created': 1000, 'completed': 5400},
        'tokens': {'input': 18886, 'output': 159, 'reasoning': 56},
        'cost': 0.0021,
    }
    m = meta_from_info(info)
    assert m['durationMs'] == 4400
    assert m['tokensInput'] == 18886
    assert m['tokensOutput'] == 159
    assert m['cost'] == 0.0021
    assert m['_created'] == 1000 and m['_completed'] == 5400


def test_meta_from_info_incomplete_returns_none():
    assert meta_from_info({'time': {'created': 1000}}) is None   # no completed
    assert meta_from_info({}) is None
    assert meta_from_info(None) is None


def test_public_meta_strips_internals():
    m = meta_from_info({'time': {'created': 1, 'completed': 2},
                        'tokens': {'input': 3, 'output': 4}, 'cost': 0})
    pub = public_meta(m)
    assert set(pub.keys()) == {'durationMs', 'tokensInput', 'tokensOutput', 'cost'}
    assert public_meta(None) is None


def test_public_meta_with_anchor_surfaces_started_at():
    """with_anchor：窗口锚点 startedAt（ISO UTC，来自消息自身 _created）——
    性能分解的轮次/子代理窗口起点不能用落库时刻（批路径滞后一整轮）。"""
    m = meta_from_info({'time': {'created': 1_791_800_001_000,
                                 'completed': 1_791_800_008_500},
                        'tokens': {'input': 3, 'output': 4}, 'cost': 0})
    pub = public_meta(m, with_anchor=True)
    assert pub['startedAt'] == '2026-10-12T10:13:21+00:00'
    assert '_created' not in pub


def test_aggregate_spans_and_sums():
    metas = [
        meta_from_info({'time': {'created': 1000, 'completed': 3000},
                        'tokens': {'input': 100, 'output': 20}, 'cost': 0.001}),
        meta_from_info({'time': {'created': 3010, 'completed': 6000},
                        'tokens': {'input': 250, 'output': 35}, 'cost': 0.002}),
    ]
    agg = aggregate_metas(metas)
    assert agg['durationMs'] == 5000            # 6000 - 1000
    assert agg['tokensInput'] == 250            # max (cumulative), not 350
    assert agg['tokensOutput'] == 55            # summed
    assert agg['cost'] == 0.003                 # summed
    # 聚合跨度端点随结果带出（窗口锚点）：public_meta 缺省剥离、with_anchor 转
    assert agg['_created'] == 1000 and agg['_completed'] == 6000
    assert '_created' not in public_meta(agg)
    assert public_meta(agg, with_anchor=True)['startedAt'].startswith('1970-01-01')


def test_aggregate_none_when_empty():
    assert aggregate_metas([]) is None
    assert aggregate_metas([None, None]) is None


def test_tool_duration():
    assert tool_duration_ms({'time': {'start': 1782397501502, 'end': 1782397501507}}) == 5
    assert tool_duration_ms({'time': {'start': 100}}) is None    # no end
    assert tool_duration_ms({}) is None
    assert tool_duration_ms(None) is None
