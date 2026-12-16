"""utils/openapi_split.py：对外 Open API 进程拆分的路由分类。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# 模块级导入 app：对账用例要用主应用的 url_map；在收集阶段导入与全量运行一致
# （避免 app.py 在 app 夹具的 patch 窗口内才首次导入——conftest 既有脆弱点）。
from app import app  # noqa: F401,E402
from utils import openapi_split as osplit


def test_classify_matrix():
    assert osplit.classify('/v1/ai-batches') == osplit.OPENAPI
    assert osplit.classify('/v1/ai-batches/abc/events?afterSeq=3') == osplit.OPENAPI
    assert osplit.classify('/v1/ai-sessions/s1/cancel') == osplit.OPENAPI
    assert osplit.classify('/v1/ai-orchestrations/runs/r1/events') == osplit.OPENAPI
    assert osplit.classify('/v1/prompt-templates/t1') == osplit.OPENAPI
    assert osplit.classify('/v1/memories') == osplit.MAIN
    assert osplit.classify('/v1/ai-scan-tasks/t1/run-now') == osplit.MAIN
    assert osplit.classify('/v1/collections/devices/123') == osplit.MAIN
    assert osplit.classify('/v1/files/f1/download') == osplit.MAIN
    assert osplit.classify('/v1/ai-approvals') == osplit.MAIN
    assert osplit.classify('/v1/artifacts/a1') == osplit.MAIN
    assert osplit.classify('/ai/chat/sessions') == osplit.MAIN
    assert osplit.classify('/v1/brand-new-family') == osplit.UNCLASSIFIED


def test_prefix_match_is_on_path_segment_boundary():
    assert osplit.classify('/v1/ai-sessions-extra') == osplit.UNCLASSIFIED
    assert osplit.classify('/v1/collectionsx') == osplit.UNCLASSIFIED


def test_proxy_prefixes_carry_the_api_prefix():
    assert osplit.PROXY_PATH_PREFIXES == (
        '/api/v1/ai-batches', '/api/v1/ai-sessions',
        '/api/v1/ai-orchestrations', '/api/v1/prompt-templates')


def test_every_v1_rule_in_main_app_is_classified(app):
    """对账：主应用里 /v1 下的每条路由都必须已归类。新增 /v1 蓝图时这里会红。"""
    rules = sorted({r.rule for r in app.url_map.iter_rules()
                    if r.rule == '/v1' or r.rule.startswith('/v1/')})
    assert rules, '主应用应注册 /v1 蓝图'
    unclassified = [r for r in rules if osplit.classify(r) == osplit.UNCLASSIFIED]
    assert unclassified == [], (
        f'/v1 下出现未归类前缀 {unclassified}：请在 utils/openapi_split.py 明确它归独立'
        '进程（API_PREFIXES）还是主后端（MAIN_ONLY_V1_PREFIXES）')
