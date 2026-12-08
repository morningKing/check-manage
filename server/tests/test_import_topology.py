"""跨页依赖排序单元测试（与前端 referenceTopoSort.ts 同规则）。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ai.sessions.import_topology import build_page_order  # noqa: E402


def _ref(target, ct='reference'):
    return {'controlType': ct, 'referenceConfig': {'targetCollection': target}}


def _quote(target):
    return {'controlType': 'quoteSelect', 'quoteConfig': {'targetCollection': target}}


def test_target_page_comes_first():
    pages = [
        ('page-orders', [_ref('products')]),
        ('page-products', [{'controlType': 'text'}]),
    ]
    order, cycles = build_page_order(pages)
    assert order == ['page-products', 'page-orders']
    assert cycles == []


def test_quote_select_also_creates_edge():
    pages = [
        ('page-a', [_quote('b')]),
        ('page-b', []),
    ]
    order, _ = build_page_order(pages)
    assert order == ['page-b', 'page-a']


def test_relation_and_external_targets_are_ignored():
    relation = {'controlType': 'relation',
                'relationConfig': {'targetCollection': 'other'}}
    external = {'controlType': 'reference',
                'referenceConfig': {'targetCollection': 'not-in-set'}}
    pages = [
        ('page-a', [relation, external]),
        ('page-b', []),
    ]
    order, cycles = build_page_order(pages)
    assert order == ['page-a', 'page-b']      # 输入顺序保持
    assert cycles == []


def test_self_reference_ignored():
    pages = [('page-a', [_ref('a')])]
    order, cycles = build_page_order(pages)
    assert order == ['page-a']
    assert cycles == []


def test_cycle_appended_in_input_order():
    pages = [
        ('page-a', [_ref('b')]),
        ('page-b', [_ref('a')]),
        ('page-c', []),
    ]
    order, cycles = build_page_order(pages)
    assert order[0] == 'page-c'                # 无环的页先出
    assert set(order[1:]) == {'page-a', 'page-b'}
    assert cycles == [['page-a', 'page-b']]    # 环按输入顺序追加


def test_stable_order_among_independent_pages():
    pages = [('page-x', []), ('page-y', []), ('page-z', [])]
    order, _ = build_page_order(pages)
    assert order == ['page-x', 'page-y', 'page-z']
