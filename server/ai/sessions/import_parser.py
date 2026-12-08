"""服务端大文件导入的解析器（xlsx / xls / json）。

语义与前端 `src/utils/excelParseCore.ts` 对齐：
* 表头按字段 `label` 或 `fieldName` 匹配（同一字段两个键都认，先到先得）；
* 空行（所有单元格为空）跳过；
* `label_to_value` 的选项映射与多值拆分规则（`、,，`）与前端一致；
* relation / quoteSelect 保持字符串数组，引用解析在引擎里做。

有意的差异（仅新链路）：
* Excel 日期单元格（openpyxl 返回 datetime）按字段类型格式化为
  `YYYY-MM-DD` / `YYYY-MM-DD HH:MM:SS`。旧前端路径用 SheetJS 默认 raw 模式，
  真实日期单元格会读到序列号（既有缺陷）；新链路不复制这个行为。
* 解析是**流式**的（生成器逐行产出），百万行不会把整个文件读进内存。
"""

import datetime as _dt
import json
import os

# 与前端 EXPORTABLE_TYPES 一致：可导入导出的字段类型（不含 file/image）
EXPORTABLE_TYPES = {
    'text', 'textarea', 'number', 'date', 'datetime', 'select', 'multiSelect',
    'radio', 'checkbox', 'relation', 'reference', 'autoTimestamp',
    'autoSequence', 'quoteSelect', 'richText', 'compositeText',
}

_MULTI_VALUE_TYPES = {'multiSelect', 'checkbox', 'relation', 'quoteSelect'}
_SPLIT_RE = None  # 延迟初始化，避免 re 在模块导入期做无谓工作


def _split_multi(label: str):
    global _SPLIT_RE
    if _SPLIT_RE is None:
        import re
        _SPLIT_RE = re.compile(r'[、,，]')
    return [s.strip() for s in _SPLIT_RE.split(label) if s.strip()]


def get_exportable_fields(fields):
    """筛选可导入字段并按 order 排序（与前端 getExportableFields 等价）。"""
    picked = [
        f for f in (fields or [])
        if f.get('controlType') in EXPORTABLE_TYPES and not f.get('hidden')
    ]
    return sorted(picked, key=lambda f: f.get('order') or 0)


def build_header_to_field(fields):
    """表头（label 或 fieldName）→ 字段配置。与前端 buildHeaderToField 等价：
    先按 order 排序，label 命中优先；fieldName 只在该键尚未出现时补充。"""
    header_to_field = {}
    for f in get_exportable_fields(fields):
        header_to_field[f.get('label')] = f
        fn = f.get('fieldName')
        if fn and fn not in header_to_field:
            header_to_field[fn] = f
    return header_to_field


def label_to_value(label, field):
    """显示标签 → 存储值。逐条对应前端 labelToValue 的分支。"""
    if not label:
        if field.get('controlType') in _MULTI_VALUE_TYPES:
            return []
        return ''

    ct = field.get('controlType')
    options = field.get('options') or []

    if ct in ('select', 'radio'):
        for opt in options:
            if opt.get('label') == label or opt.get('value') == label:
                return opt.get('value') or label
        return label

    if ct in ('multiSelect', 'checkbox'):
        out = []
        for part in _split_multi(label):
            hit = None
            for opt in options:
                if opt.get('label') == part or opt.get('value') == part:
                    hit = opt.get('value') or part
                    break
            out.append(hit if hit is not None else part)
        return out

    if ct in ('relation', 'quoteSelect'):
        return _split_multi(label)

    if ct in ('autoTimestamp', 'autoSequence', 'compositeText'):
        return None

    return label


def _cell_to_text(value, field):
    """Excel 单元格 → 文本。日期按字段类型格式化；整数值浮点去掉 `.0`。"""
    if isinstance(value, _dt.datetime):
        if field.get('controlType') == 'date':
            return value.strftime('%Y-%m-%d')
        return value.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(value, _dt.date):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _is_blank(value):
    return value is None or (isinstance(value, str) and value == '')


def _iter_xlsx(path, fields):
    from openpyxl import load_workbook

    header_to_field = build_header_to_field(fields)
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        if not wb.worksheets:
            raise ValueError('文件中没有工作表')
        ws = wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        try:
            header = next(rows)
        except StopIteration:
            return
        col_map = [header_to_field.get(str(h)) if h is not None else None for h in header]

        for row in rows:
            if row is None or all(_is_blank(c) for c in row):
                continue
            record = {}
            has_data = False
            for idx, field in enumerate(col_map):
                if field is None or idx >= len(row):
                    continue
                cell = row[idx]
                if _is_blank(cell):
                    continue
                record[field['fieldName']] = label_to_value(_cell_to_text(cell, field), field)
                has_data = True
            if has_data:
                yield record
    finally:
        wb.close()


def _iter_xls(path, fields):
    import xlrd

    header_to_field = build_header_to_field(fields)
    book = xlrd.open_workbook(path)
    if book.nsheets == 0:
        raise ValueError('文件中没有工作表')
    sheet = book.sheet_by_index(0)
    if sheet.nrows == 0:
        return

    header = sheet.row_values(0)
    col_map = [header_to_field.get(str(h)) if h != '' else None for h in header]

    for r in range(1, sheet.nrows):
        record = {}
        has_data = False
        for idx, field in enumerate(col_map):
            if field is None or idx >= sheet.ncols:
                continue
            cell = sheet.cell(r, idx)
            if cell.ctype == xlrd.XL_CELL_EMPTY or _is_blank(cell.value):
                continue
            if cell.ctype == xlrd.XL_CELL_DATE:
                value = xlrd.xldate_as_datetime(cell.value, book.datemode)
                text = _cell_to_text(value, field)
            elif cell.ctype == xlrd.XL_CELL_NUMBER:
                text = _cell_to_text(cell.value, field)
            else:
                text = str(cell.value)
            record[field['fieldName']] = label_to_value(text, field)
            has_data = True
        if has_data:
            yield record


def _iter_json(path, fields):
    """JSON 数组导入。完全解析是整体操作（与前端 JSON.parse 一致）；调用方
    对大文件做了体积上限保护，超限应提示拆分文件。"""
    header_to_field = build_header_to_field(fields)
    with open(path, 'r', encoding='utf-8-sig') as fh:
        parsed = json.load(fh)
    if not isinstance(parsed, list):
        raise ValueError('JSON 文件内容必须是数组')

    for obj in parsed:
        if not isinstance(obj, dict):
            continue
        record = {}
        has_data = False
        for key, value in obj.items():
            field = header_to_field.get(key)
            if field is None or value is None or value == '':
                continue
            ct = field.get('controlType')
            if isinstance(value, list) and ct in _MULTI_VALUE_TYPES:
                if ct in ('multiSelect', 'checkbox'):
                    mapped = []
                    for item in value:
                        text = str(item)
                        hit = None
                        for opt in (field.get('options') or []):
                            if opt.get('label') == text or opt.get('value') == text:
                                hit = opt.get('value') or text
                                break
                        mapped.append(hit if hit is not None else text)
                    record[field['fieldName']] = mapped
                else:
                    record[field['fieldName']] = [str(x) for x in value]
                has_data = True
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and ct == 'number':
                record[field['fieldName']] = value
                has_data = True
            else:
                text = _cell_to_text(value, field) if not isinstance(value, str) else value
                record[field['fieldName']] = label_to_value(text, field)
                has_data = True
        if has_data:
            yield record


SUPPORTED_EXTENSIONS = {'xlsx', 'xls', 'json'}


def file_extension(filename: str) -> str:
    base = os.path.basename(filename or '')
    return base.rsplit('.', 1)[-1].lower() if '.' in base else ''


def iter_file_records(path, filename, fields):
    """按扩展名分派，逐条产出记录（dict，键为 fieldName）。"""
    ext = file_extension(filename)
    if ext == 'xlsx':
        yield from _iter_xlsx(path, fields)
    elif ext == 'xls':
        yield from _iter_xls(path, fields)
    elif ext == 'json':
        yield from _iter_json(path, fields)
    else:
        raise ValueError(f'不支持的文件格式: {ext or "(无扩展名)"}')
