"""多页导入的跨页依赖排序（M2）。

与前端 `src/utils/referenceTopoSort.ts` 同一套规则：
* 边方向 target → page（被引用的页先导入）；
* 只取 `reference` / `quoteSelect` 的 `targetCollection`（这两类在写入时要求
  目标记录已存在，才能真正解析成内部 id）；
* 只考虑目标也在本次导入集合内的边；自引用与外部引用忽略；
* 有环时按输入顺序把剩余页追加到末尾（尽力而为，环内的前向引用会在导入时
  保留原值，与旧链路一致）。

`relation` / 集合来源的选项字段不进拓扑：它们的目标记录晚到不影响导入本身
（悬空关系行/未命中值按既有语义保留），强行加边反而容易被无关的环拖慢。
"""


def build_page_order(pages):
    """pages: [(page_id, fields), ...]，按用户选择顺序。

    返回 (order, cycles)：order 为 page_id 列表（被引用方在前）；cycles 为
    检测到的环分组（无环时为空列表）。
    """
    page_ids = [p[0] for p in pages]
    page_set = set(page_ids)
    fields_by_page = {p[0]: (p[1] or []) for p in pages}

    dependents = {pid: set() for pid in page_ids}
    indeg = {pid: 0 for pid in page_ids}

    for pid in page_ids:
        for field in fields_by_page[pid]:
            target = None
            ct = field.get('controlType')
            if ct == 'reference':
                target = (field.get('referenceConfig') or {}).get('targetCollection')
            elif ct == 'quoteSelect':
                target = (field.get('quoteConfig') or {}).get('targetCollection')
            if not target:
                continue
            target_page = f'page-{target}'
            if target_page == pid or target_page not in page_set:
                continue
            if pid not in dependents[target_page]:
                dependents[target_page].add(pid)
                indeg[pid] += 1

    # 稳定顺序：同层按输入顺序出队（set 在 Python 里无序，显式排序）
    order_index = {pid: i for i, pid in enumerate(page_ids)}
    queue = [pid for pid in page_ids if indeg[pid] == 0]
    order = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        for dep in sorted(dependents[node], key=lambda p: order_index[p]):
            indeg[dep] -= 1
            if indeg[dep] == 0:
                queue.append(dep)

    cycles = []
    if len(order) < len(page_ids):
        ordered = set(order)
        remaining = [pid for pid in page_ids if pid not in ordered]
        cycles.append(remaining)
        order.extend(remaining)
    return order, cycles


def order_page_ids(cur, page_ids):
    """从库读 page_configs 后排序。缺失配置的页按输入顺序追加到末尾。"""
    page_ids = list(dict.fromkeys(page_ids))
    if not page_ids:
        return [], []
    cur.execute('SELECT id, fields FROM page_configs WHERE id = ANY(%s)', (page_ids,))
    configs = {r[0]: r[1] for r in cur.fetchall()}
    known = [(pid, configs.get(pid) or []) for pid in page_ids if pid in configs]
    order, cycles = build_page_order(known)
    missing = [pid for pid in page_ids if pid not in configs]
    return order + missing, cycles
