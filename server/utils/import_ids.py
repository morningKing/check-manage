"""服务端大文件导入的记录 ID 生成 —— 与前端 importId.ts 逐位对齐。

为什么必须逐位对齐：稳定 id（有主键字段时按主键值哈希）是「删除后重新导入
复用同一 id」的基石。后端导入和前端导入必须为同一主键值算出同一个 id，
否则跨批次/跨链路的引用会指向不同的记录。cyrb53 是前端选定的哈希实现
（53-bit、无依赖），这里按 JS 的 32 位位运算语义原样移植：

* JS 的 `Math.imul` 与 `^` / `>>>` 都在 32 位整数上运算；Python 的 int 是
  任意精度，所以每一步都显式 `& 0xFFFFFFFF`，并用无符号右移（`>>`）等价
  JS 的 `>>>`。位模式一致即可，符号性在后续运算里不重要。
* JS 的 `charCodeAt` 迭代的是 UTF-16 code unit，不是 Unicode code point。
  非 BMP 字符（emoji 等）在 JS 里会拆成代理对，Python 侧必须按 utf-16-le
  拆成 16 位单元，否则主键里带 emoji 时哈希会分叉。
"""

import random
import string

_M32 = 0xFFFFFFFF
_B36 = string.digits + string.ascii_lowercase


def _utf16_units(text: str):
    data = text.encode('utf-16-le')
    for i in range(0, len(data), 2):
        yield data[i] | (data[i + 1] << 8)


def _imul32(a: int, b: int) -> int:
    """JS Math.imul：低 32 位乘法，返回 32 位位模式（这里统一用无符号表示）。"""
    return ((a & _M32) * (b & _M32)) & _M32


def cyrb53(text: str, seed: int = 0) -> int:
    """cyrb53 —— 与 src/utils/importId.ts 的同名函数逐位一致。"""
    h1 = (0xDEADBEEF ^ seed) & _M32
    h2 = (0x41C6CE57 ^ seed) & _M32
    for unit in _utf16_units(text):
        h1 = _imul32(h1 ^ unit, 2654435761)
        h2 = _imul32(h2 ^ unit, 1597334677)
    h1 = _imul32(h1 ^ (h1 >> 16), 2246822507)
    h1 ^= _imul32(h2 ^ (h2 >> 13), 3266489909)
    h2 = _imul32(h2 ^ (h2 >> 16), 2246822507)
    h2 ^= _imul32(h1 ^ (h1 >> 13), 3266489909)
    return 4294967296 * (2097151 & h2) + (h1 & _M32)


def to_base36(n: int) -> str:
    """等价 JS Number.prototype.toString(36)（n 为非负整数）。"""
    if n == 0:
        return '0'
    out = []
    while n > 0:
        n, rem = divmod(n, 36)
        out.append(_B36[rem])
    return ''.join(reversed(out))


def _text(value) -> str:
    return '' if value is None else str(value)


def make_stable_import_id(collection: str, pk_values) -> str:
    """有主键值时的确定性 id。分隔符是一个空格 —— 必须与前端一字不差。

    注意：前端源码注释写的是 NUL 分隔，但实现用的是 `join(' ')`。移植以
    实现为准；改成 NUL 会让同一主键在新旧链路上算出不同 id。
    """
    key = ' '.join(_text(v) for v in pk_values)
    return f'{collection}-pk-{to_base36(cyrb53(key))}'


# 保序行 id 的序号宽度。前端按「文件总行数」决定宽度；服务端解析时还拿不到
# 总数（流式读取），因此固定 12 位（可覆盖 9999 亿行），零填充后字典序 == 行序，
# 效果与前端一致。行 id 只用于展示排序，不参与跨记录引用，不要求跨链路相同。
_ROW_SEQ_WIDTH = 12


def make_import_row_id(collection: str, index: int) -> str:
    seq = str(index).zfill(_ROW_SEQ_WIDTH)
    rand = ''.join(random.choices(string.digits + string.ascii_lowercase, k=6))
    return f'{collection}-{seq}-{rand}'


def derive_record_id(collection: str, record: dict, pk_field_names, index: int) -> str:
    """与前端 importPageRecords 相同的选择：主键字段齐全用稳定 id，否则保序行 id。"""
    if pk_field_names and all(
        record.get(fn) is not None and str(record.get(fn)).strip() != ''
        for fn in pk_field_names
    ):
        return make_stable_import_id(collection, [record.get(fn) for fn in pk_field_names])
    return make_import_row_id(collection, index)
