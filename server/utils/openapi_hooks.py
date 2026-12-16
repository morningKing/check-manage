"""对外 Open API 的应用级钩子——app.py 与 openapi_app.py 共用同一份实现。

两个钩子原本直接写在 app.py 里。对外 AI 接口拆出独立进程后，主后端（回退时
仍承载 /v1）和独立进程都必须挂着同样的钩子，各抄一份必然漂移，所以收敛到这里、
两边各调一次 register_openapi_hooks()（Flask 不对钩子去重，一个 app 只调一次）。
"""
import gzip

from flask import jsonify, request


def _ai_open_api_body_limit():
    """AI 对外 JSON 端点的请求体门（utils/upload_limits.body_limit_for_path 的
    Flask 侧执行点之二）。

    open_api_batches 蓝图有自己的 before_request（语义相同）；这里补上其余
    AI 对外家族（/v1/ai-sessions、/v1/memories、/v1/prompt-templates、
    /v1/ai-scan-tasks、行操作 run）——此前这些端点只有生产代理 proxy.py 会
    拦，直连后端 / 经 Vite 开发代理的超大 JSON 会完整进入 Flask。函数对
    限度之外的路径（含备份还原、/v1/collections 数据接口）一律放行，详见
    upload_limits 模块注释。"""
    from utils.upload_limits import body_limit_for_path
    limit = body_limit_for_path(request.path)
    if limit is None:
        return None
    length = request.content_length
    if length is None:
        if 'chunked' in (request.headers.get('Transfer-Encoding') or '').lower():
            return jsonify({'error': '请求必须携带 Content-Length，不支持分块传输',
                            'code': 'INVALID_ARGUMENT'}), 411
        return None
    if length > limit:
        return jsonify({'error': f'请求体超过 {limit // 1024 // 1024} MB 的上限',
                        'code': 'PAYLOAD_TOO_LARGE'}), 413
    return None


# JSON 响应 gzip 压缩门槛（无第三方依赖，stdlib）：
GZIP_MIN_SIZE = 1024        # 小于 1KB 的响应不值得压（CPU 换不来几字节）
GZIP_COMPRESS_LEVEL = 1     # 速度优先：文本 JSON 下 level 1 与 level 9 体积差 <15%，
                            # 而大响应（消息列表数 MB）压 10MB 级别 5 要 ~150ms CPU，
                            # level 1 只需几十 ms——waitress 线程池是稀缺资源。


def _gzip_json_response(response):
    """对 2xx 的 application/json 响应做 gzip（浏览器 Accept-Encoding 声明时）。

    AI 会话消息列表（GET /ai/chat/sessions/<sid>/messages）等端点的 content
    JSONB 含工具 input/result 全文且无截断，单响应可达数 MB——压缩后传输体积
    与前端等待时间同比例下降（文本 JSON 通常 5~10x）。

    只压 2xx JSON：
    - 错误响应体量小（不值得 CPU），也让生产代理 proxy.py 的 HTTPError 转发
      路径（只透传 Content-Type/Content-Length）天然无风险；
    - SSE（text/event-stream）按 content-type 天然跳过；
    - 文件流（direct_passthrough）不碰。
    代理侧配套（proxy.py）：请求透传 Accept-Encoding，响应转发
    Content-Encoding/Vary——否则浏览器声明了 gzip 也压不了 / 压了没头。
    """
    if response.status_code >= 300 or response.direct_passthrough:
        return response
    if not (response.headers.get('Content-Type') or '').startswith('application/json'):
        return response
    if 'gzip' not in (request.headers.get('Accept-Encoding') or '').lower():
        return response
    if response.headers.get('Content-Encoding'):
        return response
    data = response.get_data()
    if len(data) < GZIP_MIN_SIZE:
        return response
    compressed = gzip.compress(data, compresslevel=GZIP_COMPRESS_LEVEL)
    response.set_data(compressed)
    response.headers['Content-Encoding'] = 'gzip'
    response.headers['Content-Length'] = str(len(compressed))
    response.headers.add('Vary', 'Accept-Encoding')
    return response


def register_openapi_hooks(app) -> None:
    """把两个应用级钩子挂到 app 上。"""
    app.before_request(_ai_open_api_body_limit)
    app.after_request(_gzip_json_response)
