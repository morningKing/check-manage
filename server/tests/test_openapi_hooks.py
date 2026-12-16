"""utils/openapi_hooks.py：对外 Open API 的应用级钩子（请求体门 + JSON gzip）。

钩子从 app.py 原样搬出，行为必须一致——主后端（回退时仍承载 /v1）与
openapi_app.py 共用这一份实现。"""
import gzip
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# 模块级导入 app：与全量运行一致，让路由模块在收集阶段就把 get_db 绑到真函数。
# 否则 app.py 若在本文件的 app 夹具 patch 窗口内才首次导入，同一子集里后面
# 不用夹具的真实库测试（如 test_gzip.py）会拿到假的 get_db（既有脆弱点，非本文件引入）。
from app import app  # noqa: F401,E402
from utils import openapi_hooks


def test_main_app_registers_the_shared_hooks(app):
    assert openapi_hooks._ai_open_api_body_limit in app.before_request_funcs[None]
    assert openapi_hooks._gzip_json_response in app.after_request_funcs[None]


def test_body_limit_hook_rejects_oversized_json_before_auth(client, monkeypatch):
    # 不带 X-API-Key：门没生效会是 401，生效则先于鉴权回 413
    monkeypatch.setattr('utils.upload_limits.body_limit_for_path', lambda path: 16)
    resp = client.post('/v1/ai-batches', json={'name': 'x' * 40})
    assert resp.status_code == 413
    assert resp.get_json()['code'] == 'PAYLOAD_TOO_LARGE'


def test_body_limit_hook_ignores_paths_without_limit(client, monkeypatch):
    monkeypatch.setattr('utils.upload_limits.body_limit_for_path',
                        lambda path: 16 if path.startswith('/v1/') else None)
    assert client.post('/auth/login', json={'n': 'x' * 40}).status_code != 413


def test_register_on_fresh_app_gzips_large_json_only_when_accepted():
    from flask import Flask, jsonify

    app = Flask('_openapi_hooks_test')
    openapi_hooks.register_openapi_hooks(app)

    @app.get('/big')
    def big():
        return jsonify({'pad': 'x' * 4096})

    @app.get('/small')
    def small():
        return jsonify({'ok': True})

    c = app.test_client()
    zipped = c.get('/big', headers={'Accept-Encoding': 'gzip'})
    assert zipped.headers['Content-Encoding'] == 'gzip'
    assert b'"pad"' in gzip.decompress(zipped.data)
    assert 'Content-Encoding' not in c.get('/big').headers             # 没声明 gzip 不压
    assert 'Content-Encoding' not in c.get(
        '/small', headers={'Accept-Encoding': 'gzip'}).headers         # 小于门槛不压
