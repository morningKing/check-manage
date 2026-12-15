"""对外 Open API 进程拆分的路由分类——单一事实源。

proxy.py（按路径选上游）、openapi_app.py（注册哪些蓝图）、对账测试三处共用。
新增 /v1 蓝图时必须在这里归类，否则 tests/test_openapi_split.py 的「未归类前缀」
用例会红。

v1 归入独立进程的只有 AI 任务类接口（轮询型、纯 DB 读写）。刻意留在主后端的：
- /v1/memories        mem0/Chroma 是单写者，主进程已持有实例（utils/memory.py）
- /v1/ai-scan-tasks   run-now 在请求线程同步跑整轮扫描，完成回写依赖主进程 worker
- /v1/collections|branches|files（含行操作）
                      数据 API：写保护 import_lock 读的是主进程的进程内状态，
                      且有上传/导出类长请求
- /v1/ai-approvals|/v1/artifacts   内部界面用的 JWT 接口，不是对外接口
"""

API_PREFIXES = ('/v1/ai-batches', '/v1/ai-sessions',
                '/v1/ai-orchestrations', '/v1/prompt-templates')
PROXY_PATH_PREFIXES = tuple('/api' + p for p in API_PREFIXES)
MAIN_ONLY_V1_PREFIXES = ('/v1/memories', '/v1/ai-scan-tasks', '/v1/collections',
                         '/v1/branches', '/v1/files', '/v1/ai-approvals',
                         '/v1/artifacts')

OPENAPI = 'openapi'
MAIN = 'main'
UNCLASSIFIED = 'unclassified'


def _matches(path: str, prefix: str) -> bool:
    """前缀命中以路径段为界：/v1/ai-sessions 不命中 /v1/ai-sessions-extra。"""
    return path == prefix or path.startswith(prefix + '/')


def classify(path: str) -> str:
    """path 为应用内路径（不带 /api 前缀，可带 query）。"""
    p = path.split('?', 1)[0]
    if not _matches(p, '/v1') and not p.startswith('/v1/'):
        return MAIN
    if any(_matches(p, pre) for pre in API_PREFIXES):
        return OPENAPI
    if any(_matches(p, pre) for pre in MAIN_ONLY_V1_PREFIXES):
        return MAIN
    return UNCLASSIFIED
