"""服务端导入解析器 / 记录 ID 的单元测试（不需要数据库）。

ID 哈希的期望值来自跑真实 JS 实现（node）的输出——这是跨链路一致性的唯一
硬保证：同一主键值在前端导入与后端导入必须得到同一个 id。
"""
import datetime
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ai.sessions.import_ids import (  # noqa: E402
    cyrb53, to_base36, make_stable_import_id, derive_record_id,
)
from ai.sessions.import_parser import (  # noqa: E402
    label_to_value, build_header_to_field, iter_file_records,
)

FIELDS = [
    {'fieldName': 'name', 'label': '名称', 'controlType': 'text', 'order': 1},
    {'fieldName': 'qty', 'label': '数量', 'controlType': 'number', 'order': 2},
    {'fieldName': 'kind', 'label': '类别', 'controlType': 'select', 'order': 3,
     'options': [{'label': '甲', 'value': 'A'}, {'label': '乙', 'value': 'B'}]},
    {'fieldName': 'tags', 'label': '标签', 'controlType': 'multiSelect', 'order': 4,
     'options': [{'label': '红', 'value': 'red'}]},
    {'fieldName': 'links', 'label': '关联', 'controlType': 'relation', 'order': 5},
    {'fieldName': 'day', 'label': '日期', 'controlType': 'date', 'order': 6},
    {'fieldName': 'ignored', 'label': '隐藏', 'controlType': 'text', 'order': 7, 'hidden': True},
]


@pytest.mark.parametrize('text,expected', [
    ('case', 5611875410584095),
    ('IC-001', 2454686145331898),
    ('产品A', 6624351126760332),
    ('😀', 4725715722941614),          # 代理对：必须按 UTF-16 code unit 迭代
    ('a b', 2104027047068430),
    ('', 3338908027751811),
])
def test_cyrb53_matches_frontend(text, expected):
    assert cyrb53(text) == expected


def test_to_base36_and_stable_id():
    assert to_base36(0) == '0'
    assert to_base36(5611875410584095) == '1j98rz14rof'
    # 前端：`${collection}-pk-${cyrb53(key).toString(36)}`，分隔符是空格
    assert make_stable_import_id('cases', ['IC-001', 'x']) == \
        'cases-pk-' + to_base36(cyrb53('IC-001 x'))


def test_derive_record_id_prefers_stable_id_when_pk_complete():
    fields = ['code']
    assert derive_record_id('c', {'code': 'A-1'}, fields, 0) == \
        make_stable_import_id('c', ['A-1'])
    # 主键缺失 → 保序行 id（12 位零填充 + 随机后缀）
    row_id = derive_record_id('c', {'code': ''}, fields, 7)
    assert row_id.startswith('c-000000000007-')


def test_label_to_value_semantics():
    kind = FIELDS[2]
    tags = FIELDS[3]
    links = FIELDS[4]
    assert label_to_value('甲', kind) == 'A'
    assert label_to_value('未配置的值', kind) == '未配置的值'
    assert label_to_value('红、蓝', tags) == ['red', '蓝']
    assert label_to_value('IC-001，IC-002', links) == ['IC-001', 'IC-002']
    assert label_to_value('', links) == []
    assert label_to_value('x', FIELDS[6]) == 'x'   # 非导出类型不在表头映射里


def test_header_map_accepts_label_and_field_name_and_skips_hidden():
    mapping = build_header_to_field(FIELDS)
    assert mapping['名称']['fieldName'] == 'name'
    assert mapping['name']['fieldName'] == 'name'
    assert '隐藏' not in mapping


def test_parse_xlsx_streams_rows_and_formats_dates(tmp_path):
    from openpyxl import Workbook

    path = os.path.join(tmp_path, 't.xlsx')
    wb = Workbook()
    ws = wb.active
    ws.append(['名称', '数量', '类别', '标签', '关联', '日期'])
    ws.append(['甲货', 3, '甲', '红、绿', 'IC-001、IC-002',
               datetime.date(2024, 1, 2)])
    ws.append([None, None, None, None, None, None])   # 空行跳过
    ws.append(['乙货', 2.5, '乙', '蓝', 'IC-003',
               datetime.datetime(2024, 5, 6, 7, 8, 9)])
    wb.save(path)

    rows = list(iter_file_records(path, 't.xlsx', FIELDS))
    assert len(rows) == 2
    assert rows[0] == {
        'name': '甲货', 'qty': '3', 'kind': 'A',
        'tags': ['red', '绿'], 'links': ['IC-001', 'IC-002'], 'day': '2024-01-02',
    }
    assert rows[1]['qty'] == '2.5'
    # 字段类型是 date：datetime 单元格只取日期部分
    assert rows[1]['day'] == '2024-05-06'


def test_parse_json_keeps_numbers_and_arrays(tmp_path):
    path = os.path.join(tmp_path, 't.json')
    with open(path, 'w', encoding='utf-8') as fh:
        json.dump([
            {'name': '甲', 'qty': 12, 'kind': '甲', 'tags': ['红', '绿'],
             'links': ['IC-001'], 'day': '2024-01-02'},
            {'name': '乙', 'qty': '3', 'kind': '乙', 'tags': [], 'links': 'IC-002'},
            'not-an-object',
        ], fh, ensure_ascii=False)

    rows = list(iter_file_records(path, 't.json', FIELDS))
    assert len(rows) == 2
    assert rows[0]['qty'] == 12
    assert rows[0]['tags'] == ['red', '绿']
    assert rows[1]['links'] == ['IC-002']


def test_unknown_extension_raises(tmp_path):
    path = os.path.join(tmp_path, 't.csv')
    open(path, 'w').close()
    with pytest.raises(ValueError):
        list(iter_file_records(path, 't.csv', FIELDS))
