"""AI 批任务对外 API（/api/v1/ai-batches）。

这是一层**对外契约层**：只调 batch_repo / batch_engine / workspace 的底层函数，
刻意不复用内部 routes/ai_chat_batches.py 的处理器。原因是内部返回体是给前端用的
（含 opencode_session_id / workspace_path 等实现细节），一旦对外就变成公开承诺，
以后为前端改字段会破坏外部集成。这里只吐出约定好的字段。
"""

import os
import time
import uuid
from pathlib import PurePosixPath

from flask import Blueprint, g, jsonify, request

from auth import api_key_required, require_bound_key
from db import get_db
from utils.api_errors import (CONFLICT, INTERNAL_ERROR, INVALID_ARGUMENT, NOT_FOUND,
                              PAYLOAD_TOO_LARGE, UPSTREAM_UNAVAILABLE, err,
                              register_error_handlers)
from utils import openapi_cache
from utils.batch_engine import get_worker
from utils.batch_repo import (append_to_batch, batch_list_stamp, batch_row_stamp,
                              batch_stamp, cancel_batch,
                              create_batch, delete_batch, get_batch_children_summary,
                              get_batch_detail, get_batch_results,
                              get_batch_rows_stamp, get_batch_stamp,
                              get_batch_usage, get_children_progress,
                              get_key_batch_summary, get_max_files_per_batch,
                              get_session_usage, list_batches,
                              reset_failed_to_pending)
from utils.filename import safe_filename
from utils.batch_queue import batch_queue_ahead_count, batch_queue_ahead_counts
from utils.operation_log import log_api_operation
# 请求体上限来自零依赖的共享模块：同一组数字 proxy.py 也要用（它在
# rfile.read() 之前拦截），两处各写一遍必然漂移。见 utils/upload_limits.py。
from utils.upload_limits import (MAX_JSON_BODY_BYTES, MAX_UPLOAD_REQUEST_BYTES,
                                 MAX_UPLOAD_TOTAL_BYTES, body_limit_for_path)
from utils.workspace import (batch_staging_dir, batch_workspace_root,
                             legacy_batch_workspace_root,
                             cleanup_batch_workspaces, safe_resolve,
                             WorkspacePathError)

open_api_batches_bp = Blueprint('open_api_batches', __name__,
                                url_prefix='/v1/ai-batches')
register_error_handlers(open_api_batches_bp)
# 对外查询减压批 ③：本密钥的任何写请求都让它名下的详情/列表缓存作废（见
# utils/openapi_cache.bust_on_mutation）。
open_api_batches_bp.after_request(openapi_cache.bust_on_mutation)

MAX_FILE_BYTES = 20 * 1024 * 1024          # 单个文件 20 MB
STAGING_TTL_SECONDS = 24 * 3600            # 暂存目录保留 24 小时
MAX_PROMPT_CHARS = 20000
TERMINAL_STATUSES = ('completed', 'partial', 'failed')  # 重试/结果读取允许的终态


@open_api_batches_bp.before_request
def _guard_request_body_size():
    """按 Content-Length 在 **Werkzeug 解析 body 之前** 卡住超大请求。

    视图里的 20 MB / 100 MB 判断发生在 `f.read()` 之后 —— 那时整个 multipart
    body 已经被解析（大 body 会落到临时文件），一个 10 GB 的请求体能在解析阶段
    就占满 waitress 的线程池并写爆临时目录，20 MB 那道门一次都跑不到。
    Werkzeug 的表单解析是惰性的（首次访问 request.files/form 才触发），本钩子在
    视图之前跑、且只读请求头，所以超限请求在 body 被解析前就被拒。

    刻意**不设**全应用的 `MAX_CONTENT_LENGTH`：备份还原端点
    (`/backups/upload-restore`) 接收的完整备份 ZIP 现在含 `vector_store/` 与
    `data_files/`，大小本质无上界，任何一个拍脑袋的全局值都会直接打断还原。
    另外 Flask 3.0 的 `request.max_content_length` 是只读属性（没有 setter，
    Flask 3.1 才支持逐请求覆盖），所以逐请求限制只能靠这里读 `content_length`。

    ⚠️ 这道门只覆盖直连后端 / 经 Vite 开发代理的请求。生产入口 `proxy.py` 在
    转发前就把整个 body 读进代理进程内存（`self.rfile.read(content_length)`），
    发生在本钩子之前 —— 所以 `proxy.py` 里有一道**同源**的前置门（共用
    `utils/upload_limits.py` 的数值），两处必须都在。
    """
    limit = body_limit_for_path(request.path) or MAX_JSON_BODY_BYTES
    length = request.content_length
    if length is None:
        # 没有 Content-Length 就无法预判大小。分块传输一律拒绝（生产入口
        # proxy.py 本来也只转发带 Content-Length 的请求体）；其余无 body 的
        # GET/DELETE 正常放行。
        if 'chunked' in (request.headers.get('Transfer-Encoding') or '').lower():
            return err('请求必须携带 Content-Length，不支持分块传输', INVALID_ARGUMENT, 411)
        return None
    if length > limit:
        return err(f'请求体超过 {limit // 1024 // 1024} MB 的上限', PAYLOAD_TOO_LARGE, 413)
    return None


def _current_key() -> dict:
    """当前请求的密钥信息。抽成函数便于测试打桩。"""
    return getattr(g, 'api_key_info', {}) or {}


def _workspace_root() -> str:
    # Unified with config.AI_WORKSPACE_ROOT (see utils.workspace); kept as a
    # function because tests patch it.
    return batch_workspace_root()


def _validate_staged_path(path: str, owner_user_id: str) -> bool:
    """校验 files[].path 确实落在本密钥属主的暂存目录下。

    内部创建接口不做这个校验（它在 JWT 之后，路径由前端从上传响应原样带回）。
    对外必须做：否则调用方可以构造 batch-staging/<别人的userId>/... 或用 ..
    往上跳，把别人工作区的文件塞进自己的批任务让 AI 读出来。
    """
    if not path or not owner_user_id:
        return False
    normalized = str(path).replace('\\', '/')
    if normalized.startswith('/'):
        return False
    parts = PurePosixPath(normalized).parts
    if any(p == '..' for p in parts):
        return False
    if len(parts) < 3:
        return False
    return parts[0] == 'batch-staging' and parts[1] == owner_user_id


def _sweep_stale_staging(root: str, owner_user_id: str) -> None:
    """清理该属主下超过 TTL 未被动过的暂存目录。

    上传后从不创建批任务的话，暂存目录会永久堆积。对外后任何持 key 的人都能
    无限制刷，所以在上传时顺带清 —— 零新增组件，且触发频率与滥用程度天然正相关。

    ⚠️ 两点必须讲清，别照着「已用过的目录不受影响」这种直觉理解：
    1. **创建批任务不会消费掉暂存目录**：create_batch 只写 DB 行（batch_input_file
       存的就是这条暂存路径），真正读取发生在 batch_engine._prepare_workspace，
       用的是 shutil.copy2（复制，不是移动）。所以暂存目录在批任务整个生命周期内
       一直躺在原地，超过 TTL 一样会被这里删掉。已经跑完的批任务不受影响（文件早
       复制进各自工作区了），但**尚未开始跑**的批任务会因此丢掉输入 —— 这正是
       create() 里加文件存在性校验的原因：超期的暂存路径在创建时就被 400 挡下，
       不会留下一个注定空跑的批任务。
    2. **按用户维度扫全目录**：batch-staging/<userId>/ 这棵树是内外共用的（界面
       上传走 routes/ai_chat_batches.py::staging_upload，落的是同一个用户目录），
       所以一次 API 上传会顺带清掉该用户在**界面上**传了超过 TTL 还没用的暂存
       文件。已在对外文档「限制 / 注意事项」里写明。
    """
    import shutil
    base = os.path.join(root, 'batch-staging', owner_user_id)
    if not os.path.isdir(base):
        return
    cutoff = time.time() - STAGING_TTL_SECONDS
    for entry in os.scandir(base):
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            pass


@open_api_batches_bp.post('/uploads')
@api_key_required
@require_bound_key
def upload_files():
    owner = _current_key()['ownerUserId']
    files = request.files.getlist('files')
    if not files:
        return err('请通过 files 字段上传至少一个文件', INVALID_ARGUMENT, 400)

    root = _workspace_root()
    _sweep_stale_staging(root, owner)
    # 统一前上传的暂存目录留在 legacy 树里，同样按 TTL 清掉，避免永久堆积
    legacy = legacy_batch_workspace_root()
    if os.path.abspath(legacy) != os.path.abspath(root):
        _sweep_stale_staging(legacy, owner)

    upload_session_id = uuid.uuid4().hex[:16]
    try:
        staging = batch_staging_dir(root, owner, upload_session_id)
    except WorkspacePathError as e:
        return err(str(e), INVALID_ARGUMENT, 400)

    total = 0
    saved = []
    for f in files:
        name = safe_filename(f.filename or '')
        if not name:
            return err('文件名无效', INVALID_ARGUMENT, 400)
        blob = f.read()
        if len(blob) > MAX_FILE_BYTES:
            return err(f'文件「{name}」超过单个文件 '
                      f'{MAX_FILE_BYTES // 1024 // 1024} MB 的上限',
                      PAYLOAD_TOO_LARGE, 400)
        total += len(blob)
        if total > MAX_UPLOAD_TOTAL_BYTES:
            return err(f'单次上传总大小超过 '
                      f'{MAX_UPLOAD_TOTAL_BYTES // 1024 // 1024} MB 的上限',
                      PAYLOAD_TOO_LARGE, 400)
        dest = staging / name
        dest.write_bytes(blob)
        saved.append({'name': name,
                      'path': dest.relative_to(root).as_posix()})

    return jsonify({'files': saved}), 201


def _validate_files(files: list, owner_user_id: str):
    """校验 files[] 的形状、路径归属与文件是否还在。

    合法返回 None，否则返回可直接 `return` 的 (response, status) 二元组。
    `create` 与 `append` 共用 —— 两处各抄一份必然漂移，而这里每一条都是安全边界：
    漏掉路径归属校验就是横向越权，漏掉存在性校验就会留下一个注定空跑的子任务。
    """
    root = _workspace_root()
    for f in files:
        if not isinstance(f, dict) or not f.get('name') or not f.get('path'):
            return err('每个文件需包含 name 与 path', INVALID_ARGUMENT, 400)
        if not _validate_staged_path(f['path'], owner_user_id):
            return err('文件路径无效', INVALID_ARGUMENT, 400)
        # 形状合法 ≠ 文件还在。暂存目录超过 TTL 会被 _sweep_stale_staging 清掉；
        # 不在这里拦住的话，_prepare_workspace 会抛 FileNotFoundError 把子任务直接
        # 标成失败 —— 与其让调用方事后从结果里发现，不如在提交时就明确拒绝。
        # 统一 root 与旧 root 各找一遍：统一前上传的暂存文件仍在旧树里。
        rel = str(f['path']).replace('\\', '/')
        if not any(os.path.isfile(os.path.join(r, rel)) for r
                   in (root, legacy_batch_workspace_root())):
            return err(f'文件「{f["name"]}」已过期或不存在，'
                      f'请重新调用 /uploads 上传后再提交', INVALID_ARGUMENT, 400)
    return None


def _batch_out(b: dict, queue_ahead_count=None) -> dict:
    """内部批任务行 → 对外契约字段。刻意只吐这几个，内部字段一律不外泄。

    `callbackSecret` 刻意不回显——调用方自己设置的密钥没必要在每次
    list/detail 轮询里明文回传；只回 `callbackUrl` 供确认当前配置。

    `queueAheadCount` 仅在批次 status=pending 时有值：以批内最早的 pending
    子任务计，前面还有多少个当前可被 worker 认领的 pending 任务（与认领顺序
    同口径，见 utils/batch_queue.py）；非排队状态或计算失败为 null。
    """
    # P1 §8.3 状态扩展字段（增量，不破坏既有字段）：generation 取子会话
    # 最大执行代数；queueWaitMs = 首个 running 起点距创建的等待；
    # runningMs = 首个 running 起点至今/至终态；lastProgressAt = 最新子会话
    # 活动时间。子会话行另有 generation/phase（见 _session_out）。
    ext = _batch_progress_ext(b['id'])
    pending = (b.get('status') or '') == 'pending'
    return {
        'batchId': b['id'],
        'name': b.get('name'),
        'status': b.get('status'),
        'total': b.get('total'),
        'done': b.get('done'),
        'failed': b.get('failed'),
        'agent': b.get('agent'),
        'model': b.get('model'),
        'callbackUrl': b.get('callback_url'),
        'createdAt': b['created_at'].isoformat() if b.get('created_at') else None,
        'completedAt': b['completed_at'].isoformat() if b.get('completed_at') else None,
        'usage': get_batch_usage(b['id']),
        'generation': ext.get('generation'),
        'queueWaitMs': ext.get('queueWaitMs'),
        'runningMs': ext.get('runningMs'),
        'lastProgressAt': ext.get('lastProgressAt'),
        'queueAheadCount': queue_ahead_count if pending else None,
        # P1-A1 增量：批次级 paused/eventCursor + per-child 结构化数组。
        # children 为 best-effort（底层失败返回空列表），不影响主契约字段。
        'paused': bool(ext.get('paused', False)),
        'eventCursor': ext.get('eventCursor'),
        'children': get_children_progress(b['id']),
    }


def _batch_queue_ahead(batch_id: str) -> int | None:
    """pending 批次的排队位置（best-effort；失败返回 null 不影响详情）。"""
    try:
        return batch_queue_ahead_count(batch_id)
    except Exception:
        return None


def _batch_queue_ahead_map(rows: list[dict]) -> dict:
    pending_ids = [b['id'] for b in rows if (b.get('status') or '') == 'pending']
    if not pending_ids:
        return {}
    try:
        return batch_queue_ahead_counts(pending_ids)
    except Exception:
        return {}


def _batch_progress_ext(batch_id: str) -> dict:
    """扩展字段计算（best-effort，任何失败返回空 dict 不影响主契约）。"""
    try:
        from utils.batch_repo import get_batch_progress_ext
        return get_batch_progress_ext(batch_id) or {}
    except Exception:
        return {}


def _validate_callback_url(url: str | None):
    """None/空字符串合法（表示不设置回调）。非空必须是 http(s) URL，否则返回
    可直接 `return` 的 (response, status) 二元组；合法返回 None。"""
    if not url:
        return None
    if not (url.startswith('http://') or url.startswith('https://')):
        return err('callbackUrl 必须是 http:// 或 https:// 开头的 URL', INVALID_ARGUMENT, 400)
    return None


@open_api_batches_bp.get('/agents')
@api_key_required
@require_bound_key
def list_agents():
    """列出可用的 OpenCode agent（创建批任务时可指定）。

    返回 primary（可用于批任务 agent 参数）和 subagent（仅供参考）两组。
    过滤掉 OpenCode 内部 agent（compaction/title/summary）。
    """
    from utils.opencode_client import OpenCodeClient
    from config import OPENCODE_BASE_URL
    try:
        raw = OpenCodeClient(OPENCODE_BASE_URL).list_agents()
    except Exception as e:
        return jsonify({'error': f'OpenCode 不可用: {e}', 'code': UPSTREAM_UNAVAILABLE,
                        'agents': [], 'default': None}), 502
    _INTERNAL = {'compaction', 'title', 'summary'}
    agents = [
        {'name': a.get('name'), 'description': a.get('description') or ''}
        for a in (raw or [])
        if a.get('mode') == 'primary' and a.get('name') not in _INTERNAL
    ]
    names = {a['name'] for a in agents}
    default = 'build' if 'build' in names else (agents[0]['name'] if agents else None)
    return jsonify({'agents': agents, 'default': default})


@open_api_batches_bp.get('/models')
@api_key_required
@require_bound_key
def list_models():
    """列出可用的 LLM 模型（创建批任务时可指定 model 参数）。

    只返回已连接的 provider 下的模型。id 格式为 `<providerID>/<modelID>`，
    可直接作为创建批任务时的 model 参数。
    """
    from utils.opencode_client import OpenCodeClient
    from config import OPENCODE_BASE_URL, get_default_chat_model
    try:
        provider_info = OpenCodeClient(OPENCODE_BASE_URL).list_providers()
    except Exception as e:
        return jsonify({'error': f'OpenCode 不可用: {e}', 'code': UPSTREAM_UNAVAILABLE,
                        'models': [], 'default': ''}), 502
    connected = provider_info.get('connected') or {}
    if isinstance(connected, list):
        connected_set = set(connected)
    else:
        connected_set = {pid for pid, ok in connected.items() if ok}
    models = []
    for prov in provider_info.get('all') or []:
        pid = prov.get('id')
        pname = prov.get('name') or pid
        if pid not in connected_set:
            continue
        for mid, mdef in (prov.get('models') or {}).items():
            models.append({
                'id': f'{pid}/{mid}',
                'label': f'{pname} / {mdef.get("name") or mid}',
                'providerID': pid,
                'modelID': mid,
            })
    models.sort(key=lambda m: (m['label'].lower(), m['id']))
    return jsonify({
        'models': models,
        'default': get_default_chat_model() or '',
    })


@open_api_batches_bp.get('/skills')
@api_key_required
@require_bound_key
def list_skills():
    """列出可用的全局 skill（创建批任务时可指定 skills 参数）。

    只返回 enabled 的 skill。
    """
    from utils.global_skills import list_global_skills
    skills = [
        {'name': s['name'], 'description': s.get('description', '')}
        for s in list_global_skills()
        if s.get('enabled')
    ]
    return jsonify({'skills': skills})


@open_api_batches_bp.post('')
@api_key_required
@require_bound_key
def create():
    key = _current_key()
    owner = key['ownerUserId']
    body = request.get_json(silent=True) or {}

    name = (body.get('name') or '').strip()
    prompt = (body.get('prompt') or '').strip()
    files = body.get('files') or []
    callback_url = (body.get('callbackUrl') or '').strip() or None
    callback_secret = (body.get('callbackSecret') or '').strip() or None

    if not name or not prompt:
        return err('name 与 prompt 均为必填', INVALID_ARGUMENT, 400)
    if len(prompt) > MAX_PROMPT_CHARS:
        return err(f'prompt 超过 {MAX_PROMPT_CHARS} 字符的上限', INVALID_ARGUMENT, 400)
    # 0 文件合法:空批壳(后续 append 填充),不再强制至少 1 文件
    max_files = get_max_files_per_batch()
    if len(files) > max_files:
        return err(f'单批最多 {max_files} 个文件', INVALID_ARGUMENT, 400)
    url_err = _validate_callback_url(callback_url)
    if url_err:
        return url_err

    file_err = _validate_files(files, owner)
    if file_err:
        return file_err

    # P0 F4（spec §7.2）：actionChecks 与内部创建接口同一道校验——此前原样
    # 透传入库，非法正则会在登记期望时才炸且被吞，产生"零期望 → passed"的
    # 假门禁。校验失败 400，不带病入库。
    from utils import agent_ledger
    try:
        action_checks = agent_ledger.validate_checks(body.get('actionChecks'))
    except ValueError as e:
        return err({'code': 'ACTION_CHECK_INVALID',
                    'message': f'actionChecks 校验失败: {e}',
                    'retryable': False,
                    'operation': 'create_batch'}, INVALID_ARGUMENT, 400)

    result = create_batch(
        owner,
        name=name, prompt=prompt, template_id=None, files=files,
        agent=(body.get('agent') or '').strip() or None,
        model=(body.get('model') or '').strip() or None,
        action_checks=action_checks or None,
        api_key_id=key['id'],
        callback_url=callback_url,
        callback_secret=callback_secret,
    )
    get_worker().notify()
    b = result['batch']
    log_api_operation('create', 'ai_chat_batch', b['id'], name,
                      f'通过 API Key 创建批任务「{name}」（{len(files)} 个文件）')
    return jsonify({'batchId': b['id'], 'status': b['status'], 'total': b['total']}), 201


def _safe_stamp(take_stamp):
    """指纹只是缓存续用的依据：取不到（DB 抖动等）就当没有、按短窗口重算，
    绝不能让详情/列表接口因为取指纹而失败。"""
    try:
        return take_stamp()
    except Exception:
        return None


def _list_revalidate(entry):
    """列表缓存过期后的复核：页内各批行 + 本密钥名下的批次数 / 最新创建时间。"""
    key = _current_key()
    rows = get_batch_rows_stamp(key['ownerUserId'], key['id'],
                                [row[0] for row in entry.stamp[0]])
    if rows is None:
        return None
    return batch_list_stamp(rows, get_key_batch_summary(key['ownerUserId'], key['id']))


def _detail_revalidate(_entry):
    key = _current_key()
    return get_batch_stamp(key['ownerUserId'], request.view_args['batch_id'], key['id'])


@open_api_batches_bp.get('')
@api_key_required
@require_bound_key
@openapi_cache.cached(revalidate=_list_revalidate)
def list_():
    key = _current_key()
    try:
        page = max(1, int(request.args.get('page', 1)))
        page_size = min(max(1, int(request.args.get('pageSize', 20))), 100)
    except (TypeError, ValueError):
        return err('page 与 pageSize 必须是整数', INVALID_ARGUMENT, 400)

    # 缓存指纹的输入必须**先于**响应体读取（顺序决定正确性，见 utils/batch_repo
    # 「对外查询缓存的复核指纹」）。批次不只由本接口创建——AI 会话里也能创建并
    # 绑定密钥（routes/ai_chat_batches.py），那条路不经过本蓝图的写后失效钩子，
    # 所以「批次数 / 最新创建时间」是列表成员是否可能变过的唯一依据。
    summary = _safe_stamp(lambda: get_key_batch_summary(key['ownerUserId'], key['id']))
    data = list_batches(key['ownerUserId'], page=page, page_size=page_size,
                        api_key_id=key['id'])
    rows = data['items']
    # 整页都是终态批次才允许过期后复核续用；有在跑的批次一律按短窗口重算。
    stamp = None
    if (rows and summary is not None
            and all((b.get('status') or '') in TERMINAL_STATUSES for b in rows)):
        stamp = batch_list_stamp(
            [batch_row_stamp(b['id'], b.get('status'), b.get('completed_at'),
                             b.get('total'), b.get('done'), b.get('failed'))
             for b in rows],
            summary)
    g.openapi_cache_terminal = stamp is not None
    g.openapi_cache_stamp = stamp
    queue_ahead = _batch_queue_ahead_map(rows)
    return jsonify({'items': [_batch_out(b, queue_ahead.get(b['id'])) for b in rows],
                    'total': data['total']})


@open_api_batches_bp.get('/<batch_id>')
@api_key_required
@require_bound_key
@openapi_cache.cached(revalidate=_detail_revalidate)
def detail(batch_id):
    key = _current_key()
    # with_sessions=False：对外详情只用批行（子会话由 _batch_out 里的
    # get_children_progress 另取），不再把查出来就丢的子会话列表过一遍。
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'],
                         with_sessions=False)
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    b = d['batch']
    # 指纹输入先于其余响应数据读取：批行就是上面那次查询读到的，子任务汇总在
    # _batch_out 之前取。只有终态批次允许过期后复核续用。
    stamp = None
    if (b.get('status') or '') in TERMINAL_STATUSES:
        stamp = _safe_stamp(lambda: batch_stamp(
            (b['status'], b.get('completed_at'), b.get('total'),
             b.get('done'), b.get('failed')),
            get_batch_children_summary(batch_id)))
    g.openapi_cache_terminal = stamp is not None
    g.openapi_cache_stamp = stamp
    queue_ahead = _batch_queue_ahead(batch_id) if (b.get('status') or '') == 'pending' else None
    return jsonify(_batch_out(b, queue_ahead))


@open_api_batches_bp.get('/<batch_id>/results')
@api_key_required
@require_bound_key
def results(batch_id):
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    results = get_batch_results(batch_id)
    # P1 §8.2：增量返回 opaque childId（seq 仍可用，双轨兼容）
    by_seq = {s.get('batch_seq'): s['id'] for s in (d.get('sessions') or [])}
    for i, r in enumerate(results):
        r['childId'] = by_seq.get(i)
    return jsonify({
        'batchId': batch_id,
        'status': d['batch']['status'],
        'results': results,
    })


def _child_name(s) -> str:
    """与 /results 的 name 同口径：batch_input_file 的 basename。"""
    return (s.get('batch_input_file') or '').replace('\\', '/').rsplit('/', 1)[-1]


@open_api_batches_bp.get('/<batch_id>/file-records')
@api_key_required
@require_bound_key
def file_records(batch_id):
    """每个子会话被自动记录的新增/修改文件（ai_chat_session_files）。
    `name` 与 /results 同口径，`seq` 是稳定序号——POST /import 用二者定位子会话。"""
    from utils.workspace_changes import get_session_files
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    out = []
    for s in d['sessions']:
        out.append({
            'name': _child_name(s),
            'seq': s.get('batch_seq'),
            'status': s.get('status'),
            'files': get_session_files(s['id']),
        })
    return jsonify({'batchId': batch_id, 'status': d['batch']['status'],
                    'results': out})


@open_api_batches_bp.post('/<batch_id>/import')
@api_key_required
@require_bound_key
def import_files(batch_id):
    """把子会话工作区里被记录过的文件按需导入系统 data_files，返回文件 id。
    body: {'name' 或 'seq'（二选一定位子会话）, 'paths': [...]}。幂等——
    已导入过的路径返回原 id。uploaded_by 为 None（API key 来源）。"""
    from utils.session_file_import import import_recorded_files, MAX_IMPORT_PATHS
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    body = request.get_json(silent=True) or {}
    paths = body.get('paths')
    if not isinstance(paths, list) or not paths:
        return err('paths required', INVALID_ARGUMENT, 400)
    if len(paths) > MAX_IMPORT_PATHS:
        return err(f'单次最多导入 {MAX_IMPORT_PATHS} 个文件', INVALID_ARGUMENT, 400)
    name, seq = body.get('name'), body.get('seq')
    child = None
    if seq is not None:
        child = next((s for s in d['sessions'] if s.get('batch_seq') == seq), None)
    elif name:
        child = next((s for s in d['sessions'] if _child_name(s) == name), None)
    else:
        return err('需提供 name 或 seq 定位子会话', INVALID_ARGUMENT, 400)
    if child is None:
        return err('子会话不存在', NOT_FOUND, 404)
    if not child.get('workspace_path'):
        return err('该子会话没有工作区', INVALID_ARGUMENT, 400)
    results = import_recorded_files(child['id'], child['workspace_path'], paths,
                                    uploaded_by=None)
    log_api_operation('update', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 导入批任务「{d["batch"].get("name")}」子会话产出文件（{len(paths)} 个）')
    return jsonify({'batchId': batch_id, 'name': _child_name(child),
                    'seq': child.get('batch_seq'), 'results': results})


@open_api_batches_bp.delete('/<batch_id>')
@api_key_required
@require_bound_key
def remove(batch_id):
    """删除批任务（P0 spec §7.2 stop-first 收紧，与内部 DELETE 同语义）：

    - 终态批次：直接清理工作区并删除；
    - 非终态、未带 stop=true：409 BATCH_NOT_TERMINAL，不产生任何副作用；
    - 非终态、stop=true：先取消整批，bounded drain（10s）等 running 子任务
      收敛后清理删除；超时 409 BATCH_DRAIN_TIMEOUT，任务与工作区**保留**
      （不删库不拆工作区，调用方可重试或继续观察）。

    这是对外破坏性变更：此前非终态批次可被直接删除，运行中的 OpenCode turn
    继续执行、写回命中已删行（幽灵执行）。
    """
    key = _current_key()
    owner = key['ownerUserId']
    d = get_batch_detail(owner, batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    status = d['batch']['status']
    stop_first = request.args.get('stop', '').lower() in ('1', 'true') \
        or bool((request.get_json(silent=True) or {}).get('stop'))
    if status not in TERMINAL_STATUSES:
        if not stop_first:
            return err({'code': 'BATCH_NOT_TERMINAL',
                        'message': '运行中的批任务不能直接删除，'
                                   '请先取消或使用 stop=true 先停止',
                        'retryable': False,
                        'operation': 'delete_batch'}, CONFLICT, 409)
        try:
            cancel_batch(owner, batch_id, api_key_id=key['id'])
        except ValueError:
            pass  # became terminal concurrently
        get_worker().notify()
        deadline = time.time() + 10
        while time.time() < deadline:
            d = get_batch_detail(owner, batch_id, api_key_id=key['id'])
            if not d or not any(s['status'] == 'running' for s in d['sessions']):
                break
            time.sleep(0.3)
        else:
            return err({'code': 'BATCH_DRAIN_TIMEOUT',
                        'message': '等待运行中子任务停止超时，'
                                   '批任务与工作区已保留，请稍后重试',
                        'retryable': True,
                        'operation': 'delete_batch'}, CONFLICT, 409)
        d = get_batch_detail(owner, batch_id, api_key_id=key['id']) or d
    # Tear down per-child workspaces before the DB delete — same shared helper
    # routes/ai_chat_batches.py::remove uses.
    cleanup_batch_workspaces(_workspace_root(), owner, d['sessions'])
    ok = delete_batch(owner, batch_id, api_key_id=key['id'])
    if not ok:
        return err('批任务不存在', NOT_FOUND, 404)
    log_api_operation('delete', 'ai_chat_batch', batch_id,
                      d['batch'].get('name') if d else None,
                      f'通过 API Key 删除批任务「{d["batch"].get("name") if d else batch_id}」')
    return jsonify({'deleted': True})


@open_api_batches_bp.post('/<batch_id>/cancel')
@api_key_required
@require_bound_key
def cancel(batch_id):
    """请求取消一个批任务：pending 的子任务会在 worker 下一轮直接落 cancelled
    （不占并发槽位），running 的子任务由 worker 协作式打断（调 OpenCode abort +
    提前结束轮询）。已终态的批任务返回 409。"""
    key = _current_key()
    try:
        d = cancel_batch(key['ownerUserId'], batch_id, api_key_id=key['id'])
    except ValueError as e:
        return err(str(e), CONFLICT, 409)
    if d is None:
        return err('批任务不存在', NOT_FOUND, 404)
    log_api_operation('cancel', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 请求取消批任务「{d["batch"].get("name")}」')
    return jsonify(_batch_out(d['batch']))


@open_api_batches_bp.post('/<batch_id>/retry-failed')
@api_key_required
@require_bound_key
def retry_failed(batch_id):
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    if d['batch']['status'] not in TERMINAL_STATUSES:
        return err('该批任务仍在执行中', CONFLICT, 409)

    # 2026-09-29 起与「重新执行」同语义（全新一轮）：reset_failed_to_pending
    # 内部先清工作区再走重排事务，任一工作区重置失败即整体放弃（库未动）。
    try:
        n = reset_failed_to_pending(key['ownerUserId'], batch_id,
                                    api_key_id=key['id'])
    except OSError as e:
        return err(f'工作区重置失败: {e}', INTERNAL_ERROR, 500)
    if n:
        get_worker().notify()
    log_api_operation('update', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 重试批任务「{d["batch"].get("name")}」的失败子任务（{n} 个）')
    return jsonify({'retried': n})


@open_api_batches_bp.post('/<batch_id>/append')
@api_key_required
@require_bound_key
def append(batch_id):
    """向已有批任务追加文件。

    刻意**不限终态**（与 retry-failed 不同）：追加的语义是「这批还没做完，再加几个」，
    对一个已经 completed 的批任务追加是合法用法。追加后批任务重回 running，
    total += N，worker 自动捡起新子任务。已完成的子任务不受影响、不会重跑。
    """
    key = _current_key()
    owner = key['ownerUserId']
    body = request.get_json(silent=True) or {}
    files = body.get('files') or []

    if not isinstance(files, list) or not files:
        return err('请至少提供一个文件', INVALID_ARGUMENT, 400)
    max_files = get_max_files_per_batch()
    if len(files) > max_files:
        return err(f'单次最多追加 {max_files} 个文件', INVALID_ARGUMENT, 400)

    file_err = _validate_files(files, owner)
    if file_err:
        return file_err

    try:
        d = append_to_batch(owner, batch_id, files, api_key_id=key['id'])
    except ValueError as e:
        # 唯一的 ValueError 来源是「追加后超过单批文件数上限」（空 files 已在上面挡掉）。
        return err(str(e), INVALID_ARGUMENT, 400)
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)

    get_worker().notify()
    b = d['batch']
    log_api_operation('update', 'ai_chat_batch', batch_id, b.get('name'),
                      f'通过 API Key 向批任务「{b.get("name")}」追加 {len(files)} 个文件')
    return jsonify({'batchId': b['id'], 'status': b['status'],
                    'total': b['total'], 'appended': len(files)})


# ---------------------------------------------------------------------------
# 子会话级别端点：对话 / 文件 / 继续对话
# ---------------------------------------------------------------------------

def _resolve_child(d: dict, child_id: str):
    """从批任务详情中定位子会话。

    child_id 依次尝试（P1 §8.2 的 opaque childId 兼容）：
      1. 纯数字 → batch_seq；
      2. batch_input_file 的 basename（既有约定）；
      3. 子会话 id 本身（opaque childId，避免同名文件歧义）。
    返回 (child_dict, error_response) 二元组——找到时 error_response 为 None。
    """
    sessions = d.get('sessions') or []
    child = None
    if child_id.isdigit():
        child = next((s for s in sessions if s.get('batch_seq') == int(child_id)), None)
    if child is None:
        child = next((s for s in sessions if _child_name(s) == child_id), None)
    if child is None:
        child = next((s for s in sessions if s.get('id') == child_id), None)
    if child is None:
        return None, err('子会话不存在', NOT_FOUND, 404)
    return child, None


@open_api_batches_bp.get('/<batch_id>/sessions/<child_id>/messages')
@api_key_required
@require_bound_key
def session_messages(batch_id, child_id):
    """获取子会话的完整对话历史。"""
    from utils.batch_repo import get_child_messages
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    messages = get_child_messages(child['id'])
    return jsonify({
        'batchId': batch_id,
        'child': {'name': _child_name(child), 'seq': child.get('batch_seq'),
                   'status': child.get('status')},
        'messages': messages['messages'],
        'total': messages['total'],
        'truncated': messages['truncated'],
    })


@open_api_batches_bp.post('/<batch_id>/sessions/<child_id>/takeover-link')
@api_key_required
@require_bound_key
def create_takeover_link(batch_id, child_id):
    """签发人工接管链接（spec D1）：短时令牌，仅存哈希，可吊销。"""
    from utils import takeover_repo
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    body = request.get_json(silent=True) or {}
    raw_ttl = body.get('ttlHours')
    try:
        # 未传 → None 透传：默认值由仓储按部署级配置（TAKEOVER_TTL_DEFAULT_HOURS）应用
        ttl_hours = None if raw_ttl is None else int(raw_ttl)
    except (TypeError, ValueError):
        return err('ttlHours 不合法', 'INVALID_TTL', 400)
    # 只读模式（2026-11-19）：mode='readonly' 签发只读链接——访客可看会话
    # 与大纲，发送/中断被路由层 403；未传/传 'full' 行为不变。
    mode = body.get('mode') or 'full'
    if mode not in takeover_repo.TAKEOVER_MODES:
        return err('mode 不合法（full|readonly）', 'INVALID_MODE', 400)
    token, expires_at, token_id = takeover_repo.create_takeover_token(
        key['ownerUserId'], batch_id, child['id'], key['id'], ttl_hours=ttl_hours,
        mode=mode)
    log_api_operation('ai.batch_takeover_link_created', 'ai_batch', batch_id,
                      d.get('name') or batch_id,
                      f'签发子任务接管链接 seq={child.get("batch_seq")} mode={mode}')
    # tokenId（2026-11-23 吊销链路补齐）：吊销端点按它定位令牌，签发即回传
    return jsonify({'token': token,
                    'tokenId': token_id,
                    'path': f'/takeover/session?t={token}',
                    'mode': mode,
                    'expiresAt': expires_at.isoformat()}), 201


@open_api_batches_bp.post('/<batch_id>/sessions/<child_id>/takeover-link/revoke')
@api_key_required
@require_bound_key
def revoke_takeover_link(batch_id, child_id):
    """吊销接管令牌：三元组全匹配才生效（他人/他批令牌一律 404）。"""
    from utils import takeover_repo
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    body = request.get_json(silent=True) or {}
    token_id = (body.get('tokenId') or '').strip()
    if not token_id:
        return err('tokenId required', 'INVALID_TOKEN_ID', 400)
    ok = takeover_repo.revoke_takeover_token(
        key['ownerUserId'], batch_id, child['id'], token_id)
    if not ok:
        return err('令牌不存在', NOT_FOUND, 404)
    log_api_operation('ai.batch_takeover_link_revoked', 'ai_batch', batch_id,
                      d.get('name') or batch_id, f'吊销接管令牌 {token_id}')
    return jsonify({'revoked': True})


@open_api_batches_bp.get('/<batch_id>/sessions/<child_id>/files')
@api_key_required
@require_bound_key
def session_files(batch_id, child_id):
    """实时扫描子会话工作区，返回当前文件列表。"""
    from utils.workspace_outputs import list_session_files
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    ws = child.get('workspace_path')
    if not ws:
        return jsonify({
            'batchId': batch_id,
            'child': {'name': _child_name(child), 'seq': child.get('batch_seq'),
                       'status': child.get('status')},
            'files': [],
        })
    files, _truncated = list_session_files(ws)
    return jsonify({
        'batchId': batch_id,
        'child': {'name': _child_name(child), 'seq': child.get('batch_seq'),
                   'status': child.get('status')},
        'files': files,
    })


@open_api_batches_bp.get('/<batch_id>/sessions/<child_id>/files/download')
@api_key_required
@require_bound_key
def session_file_download(batch_id, child_id):
    """下载子会话工作区中的单个文件。"""
    from flask import send_file
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    ws = child.get('workspace_path')
    if not ws:
        return err('该子会话没有工作区', INVALID_ARGUMENT, 400)
    rel_path = request.args.get('path', '').strip()
    if not rel_path:
        return err('path 参数必填', INVALID_ARGUMENT, 400)
    # 安全校验：resolve 后必须仍落在工作区内（原 normpath+commonpath 判定不解析
    # 符号链接，工作区内指向外部的 symlink 可被读出）。
    try:
        abs_path = safe_resolve(ws, rel_path)
    except WorkspacePathError:
        return err('路径非法', INVALID_ARGUMENT, 400)
    if not os.path.isfile(abs_path):
        return err('文件不存在', NOT_FOUND, 404)
    return send_file(abs_path, as_attachment=True)


@open_api_batches_bp.get('/<batch_id>/sessions/<child_id>/files/download-all')
@api_key_required
@require_bound_key
def session_files_download_all(batch_id, child_id):
    """将子会话工作区中所有新增和修改的文件打包为 ZIP 下载。"""
    import io
    import zipfile
    from utils.workspace_changes import get_session_files as get_recorded_files
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    ws = child.get('workspace_path')
    if not ws:
        return err('该子会话没有工作区', INVALID_ARGUMENT, 400)
    # 筛选参数
    include_str = request.args.get('include', 'added,modified')
    include_statuses = {s.strip() for s in include_str.split(',') if s.strip()}
    # 获取变更记录
    records = get_recorded_files(child['id'])
    # 构建 ZIP
    child_name = _child_name(child)
    # 去掉扩展名，截断至 50 字符
    zip_root = os.path.splitext(child_name)[0][:50] or 'session'
    buf = io.BytesIO()
    skipped = []
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for rec in records:
            if rec.get('status') not in include_statuses:
                continue
            rel_path = rec.get('path', '')
            if not rel_path:
                continue
            # 安全校验：与单文件下载一致，resolve 后必须仍落在工作区内
            try:
                abs_path = safe_resolve(ws, rel_path)
            except WorkspacePathError:
                continue
            if not os.path.isfile(abs_path):
                skipped.append(rel_path)
                continue
            # 单文件过大跳过
            try:
                if os.path.getsize(abs_path) > 50 * 1024 * 1024:
                    skipped.append(rel_path)
                    continue
            except OSError:
                skipped.append(rel_path)
                continue
            arc_name = f'{zip_root}/{rel_path}'
            try:
                zf.write(abs_path, arc_name)
            except Exception:
                skipped.append(rel_path)
    buf.seek(0)
    from flask import send_file
    return send_file(
        buf,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f'{zip_root}.zip',
    )


@open_api_batches_bp.post('/<batch_id>/sessions/<child_id>/continue')
@api_key_required
@require_bound_key
def session_continue(batch_id, child_id):
    """在已完成/失败/已取消的子会话上追加一轮对话，保留历史上下文。

    `files` 可选（2026-11-20）：本轮附件，[{"name","path"}]，path 为
    POST /uploads 返回的暂存区相对路径（24h TTL）。worker 在本轮执行前把
    暂存文件复制进子会话既有工作区的 uploads/。省略 = 纯文本续跑，行为与
    旧版逐字节一致。
    """
    from utils.batch_repo import continue_child
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    body = request.get_json(silent=True) or {}
    prompt = (body.get('prompt') or '').strip()
    if not prompt:
        return err('prompt 必填', INVALID_ARGUMENT, 400)
    if len(prompt) > MAX_PROMPT_CHARS:
        return err(f'prompt 超过 {MAX_PROMPT_CHARS} 字符的上限', INVALID_ARGUMENT, 400)
    files = None
    if 'files' in body and body.get('files') is not None:
        files = body.get('files')
        if not isinstance(files, list) or not files:
            return err('files 必须是非空数组', INVALID_ARGUMENT, 400)
        max_files = get_max_files_per_batch()
        if len(files) > max_files:
            return err(f'单次最多附加 {max_files} 个文件', INVALID_ARGUMENT, 400)
        # 与 create/append 同一校验：name+path 形态、暂存路径归属当前 key
        # 的 owner、文件真实存在（24h TTL 清扫后过期会在这里被拦下）。
        file_err = _validate_files(files, key['ownerUserId'])
        if file_err:
            return file_err
    try:
        continue_child(key['ownerUserId'], batch_id, child['id'], prompt,
                       files=files)
    except ValueError as e:
        return err(str(e), CONFLICT, 409)
    get_worker().notify()
    _attach_note = f'，附 {len(files)} 个附件' if files else ''
    log_api_operation('update', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 继续批任务「{d["batch"].get("name")}」'
                      f'子会话「{_child_name(child)}」{_attach_note}')
    return jsonify({
        'batchId': batch_id,
        'child': {'name': _child_name(child), 'seq': child.get('batch_seq')},
        'status': 'running',
    }), 202


@open_api_batches_bp.post('/<batch_id>/sessions/<child_id>/reexecute')
@api_key_required
@require_bound_key
def session_reexecute(batch_id, child_id):
    """重新执行单个子会话（清掉历史，从头开始）。

    与 continue 不同：删除旧对话、新建 OpenCode 会话、用批任务原始 prompt 重跑。
    与 retry-failed 不同：可对已完成的子会话重执行，不限于 failed。
    仅限终态（completed/failed/cancelled）的子会话。
    """
    from utils.batch_repo import reexecute_child
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    try:
        reexecute_child(key['ownerUserId'], batch_id, child['id'])
    except ValueError as e:
        return err(str(e), CONFLICT, 409)
    get_worker().notify()
    log_api_operation('update', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 重新执行批任务「{d["batch"].get("name")}」子会话「{_child_name(child)}」')
    return jsonify({
        'batchId': batch_id,
        'child': {'name': _child_name(child), 'seq': child.get('batch_seq')},
        'status': 'running',
    })


@open_api_batches_bp.patch('/<batch_id>')
@api_key_required
@require_bound_key
def update_config(batch_id):
    """修改批任务的 agent/model/callback 配置。

    整体替换语义，不是局部 patch：省略的字段会被清空为默认值（空字符串同样
    视为清空），所以每次调用都要把想保留的字段一起带上——包括 callbackUrl/
    callbackSecret，只改 agent/model 而不重传它们会把已配置的回调清掉。
    修改在下一次 worker 拾取时生效（retry / reexecute / continue / pending）。
    """
    from utils.batch_repo import update_batch_config
    key = _current_key()
    body = request.get_json(silent=True) or {}
    agent = (body.get('agent') or '').strip() or None
    model = (body.get('model') or '').strip() or None
    callback_url = (body.get('callbackUrl') or '').strip() or None
    callback_secret = (body.get('callbackSecret') or '').strip() or None
    url_err = _validate_callback_url(callback_url)
    if url_err:
        return url_err
    # P0 spec §7.2：actionChecks 显式传入才更新（语义对齐内部 PATCH），
    # 同样先校验再落库。gateRetry 同理（可选）。
    from utils import agent_ledger
    patch_kwargs = {}
    if 'actionChecks' in body:
        try:
            checks = agent_ledger.validate_checks(body.get('actionChecks'))
        except ValueError as e:
            return err({'code': 'ACTION_CHECK_INVALID',
                        'message': f'actionChecks 校验失败: {e}',
                        'retryable': False,
                        'operation': 'update_batch'}, INVALID_ARGUMENT, 400)
        patch_kwargs['action_checks'] = checks or None
    if 'gateRetry' in body:
        patch_kwargs['gate_retry'] = bool(body.get('gateRetry'))
    result = update_batch_config(
        key['ownerUserId'], batch_id,
        agent=agent, model=model,
        api_key_id=key['id'],
        callback_url=callback_url,
        callback_secret=callback_secret,
        **patch_kwargs,
    )
    if result is None:
        return err('批任务不存在', NOT_FOUND, 404)
    if 'actionChecks' in body:
        # 同步集 = 策略 ∪ 批（模板兜底）合并集，与 UI 路径/worker 派发同一
        # 事实源（gate_policy_repo.merged_action_checks）——在 UPDATE 落列
        # 之后现查（action_checks/gate_policy_id 已是最新值）。用裸 actionChecks
        # 会把引用策略的批的策略侧规则从期望行里挤掉（口径分裂）。
        from utils.gate_policy_repo import merged_action_checks
        agent_ledger.sync_batch_expectations(batch_id, merged_action_checks(batch_id))
    log_api_operation('update', 'ai_chat_batch', batch_id, result['batch'].get('name'),
                      f'通过 API Key 修改批任务「{result["batch"].get("name")}」配置')
    return jsonify(_batch_out(result['batch']))


@open_api_batches_bp.post('/query')
@api_key_required
@require_bound_key
def ai_query():
    """自然语言查询翻译：将中文/英文问题转换为 MongoDB 风格的过滤器 JSON。

    不执行查询本身，只返回 filter。调用方可用返回的 filter 调用
    GET /v1/collections/<collection>?q=<filter> 获取实际数据。
    """
    from utils.ai_query import nl_to_mongo_filter
    from utils.mongo_query import translate as mongo_translate, remap_labels, MongoQueryError
    body = request.get_json(force=True)
    collection = (body.get('collection') or '').strip()
    question = (body.get('question') or '').strip()

    if not collection or not question:
        return err('collection 和 question 均为必填', INVALID_ARGUMENT, 400)

    # 获取字段 schema
    page_id = f'page-{collection}'
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT fields FROM page_configs WHERE id = %s', (page_id,))
        row = cur.fetchone()

    if not row or not row[0]:
        return err(f'未找到页面配置: {collection}', NOT_FOUND, 404)

    fields = row[0]

    # 调用 LLM 翻译
    try:
        raw_filter = nl_to_mongo_filter(question, fields, collection)
    except RuntimeError as e:
        status = 503 if 'API Key' in str(e) else 500
        code = UPSTREAM_UNAVAILABLE if status == 503 else INTERNAL_ERROR
        return err(str(e), code, status)

    # 安全回落：修正 LLM 可能使用的中文标签
    safe_filter = remap_labels(raw_filter, fields)

    # 通过 mongo_translate 做语法校验（dry run）
    try:
        mongo_translate(safe_filter)
    except MongoQueryError as e:
        return jsonify({
            'error': f'AI 生成的查询语法无效: {e}',
            'code': INVALID_ARGUMENT,
            'raw_filter': safe_filter,
        }), 422

    return jsonify({'filter': safe_filter})

# ---------------------------------------------------------------------------
# P1 控制面（spec §8.2）：pause / resume / child cancel / commands / events
# ---------------------------------------------------------------------------

@open_api_batches_bp.post('/<batch_id>/pause')
@api_key_required
@require_bound_key
def pause(batch_id):
    """暂停整批排队/运行中的子任务（与内部语义一致，按密钥隔离）。"""
    from utils.batch_repo import pause_batch
    from utils import execution_commands
    key = _current_key()
    cmd = execution_commands.submit_command(
        'pause', batch_id=batch_id, requested_by=key['id'],
        requested_by_kind='api_key')
    try:
        d = pause_batch(key['ownerUserId'], batch_id, api_key_id=key['id'])
    except ValueError as e:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='COMMAND_REJECTED')
        return err(str(e), CONFLICT, 409)
    if d is None:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='NOT_FOUND')
        return err('批任务不存在', NOT_FOUND, 404)
    execution_commands.finish_command(cmd['id'], 'applied',
                                      result_snapshot={'status': d['batch']['status']})
    get_worker().notify()
    log_api_operation('pause', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 暂停批任务「{d["batch"].get("name")}」')
    return jsonify(_batch_out(d['batch']))


@open_api_batches_bp.post('/<batch_id>/resume')
@api_key_required
@require_bound_key
def resume(batch_id):
    """继续执行已暂停/已中断的批任务（与内部语义一致，按密钥隔离）。"""
    from utils.batch_repo import resume_batch
    from utils import execution_commands
    key = _current_key()
    cmd = execution_commands.submit_command(
        'resume', batch_id=batch_id, requested_by=key['id'],
        requested_by_kind='api_key')
    try:
        d = resume_batch(key['ownerUserId'], batch_id, api_key_id=key['id'])
    except ValueError as e:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='COMMAND_REJECTED')
        return err(str(e), CONFLICT, 409)
    if d is None:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='NOT_FOUND')
        return err('批任务不存在', NOT_FOUND, 404)
    execution_commands.finish_command(cmd['id'], 'applied',
                                      result_snapshot={'status': d['batch']['status']})
    get_worker().notify()
    log_api_operation('resume', 'ai_chat_batch', batch_id, d['batch'].get('name'),
                      f'通过 API Key 恢复批任务「{d["batch"].get("name")}」')
    return jsonify(_batch_out(d['batch']))


@open_api_batches_bp.post('/<batch_id>/sessions/<child_id>/cancel')
@api_key_required
@require_bound_key
def session_cancel(batch_id, child_id):
    """取消单个子会话：pending 直接取消、running 协作式中断、paused 同步落
    cancelled（P0 F5 语义）。"""
    from utils.batch_repo import cancel_child
    from utils import execution_commands
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    child, resolve_err = _resolve_child(d, child_id)
    if resolve_err:
        return resolve_err
    cmd = execution_commands.submit_command(
        'cancel', batch_id=batch_id, session_id=child['id'],
        requested_by=key['id'], requested_by_kind='api_key')
    try:
        result = cancel_child(key['ownerUserId'], batch_id, child['id'])
    except ValueError as e:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='COMMAND_REJECTED')
        return err(str(e), CONFLICT, 409)
    if result is None:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='NOT_FOUND')
        return err('子会话不存在', NOT_FOUND, 404)
    execution_commands.finish_command(cmd['id'], 'applied',
                                      result_snapshot={'status': result['status']})
    get_worker().notify()
    return jsonify({'batchId': batch_id, 'childId': child['id'],
                    'name': _child_name(child), 'seq': child.get('batch_seq'),
                    'status': result['status']})


@open_api_batches_bp.post('/<batch_id>/commands')
@api_key_required
@require_bound_key
def submit_command(batch_id):
    """通用命令入口（spec §8.2）：要求 Idempotency-Key 头。
    支持 pause / resume / cancel / retry-failed（retry）。
    命令行落 ai_execution_commands（幂等，重复键返回既有命令 200）。"""
    from utils import execution_commands
    key = _current_key()
    body = request.get_json(silent=True) or {}
    command_type = (body.get('type') or body.get('commandType') or '').strip()
    idem = (request.headers.get('Idempotency-Key') or '').strip()
    if not command_type:
        return err({'code': 'COMMAND_REJECTED',
                    'message': 'type 必填（pause/resume/cancel/retry）',
                    'retryable': False,
                    'operation': 'submit_command'}, INVALID_ARGUMENT, 400)
    if not idem:
        return err({'code': 'COMMAND_REJECTED',
                    'message': '需要 Idempotency-Key 请求头',
                    'retryable': False,
                    'operation': 'submit_command'}, INVALID_ARGUMENT, 400)
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    try:
        cmd = execution_commands.submit_command(
            command_type, batch_id=batch_id, requested_by=key['id'],
            requested_by_kind='api_key', payload=body,
            idempotency_key=idem)
    except ValueError:
        return err({'code': 'COMMAND_REJECTED',
                    'message': f'不支持的命令类型: {command_type}',
                    'retryable': False,
                    'operation': 'submit_command'}, INVALID_ARGUMENT, 400)
    applied = True
    snapshot = None
    try:
        if command_type == 'pause':
            from utils.batch_repo import pause_batch
            dd = pause_batch(key['ownerUserId'], batch_id, api_key_id=key['id'])
            snapshot = dd['batch']['status'] if dd else None
        elif command_type == 'resume':
            from utils.batch_repo import resume_batch
            dd = resume_batch(key['ownerUserId'], batch_id, api_key_id=key['id'])
            snapshot = dd['batch']['status'] if dd else None
        elif command_type == 'cancel':
            from utils.batch_repo import cancel_batch
            cancel_batch(key['ownerUserId'], batch_id, api_key_id=key['id'])
            snapshot = 'cancel_requested'
        elif command_type in ('retry', 'retry-failed'):
            from utils.batch_repo import reset_failed_to_pending
            snapshot = {'retried': reset_failed_to_pending(
                key['ownerUserId'], batch_id, api_key_id=key['id'])}
        elif command_type == 'force_stop':
            from utils.batch_repo import force_stop_batch
            r = force_stop_batch(batch_id, operator=f'api_key:{key["id"]}',
                                 api_key_id=key['id'])
            snapshot = r
        else:
            applied = False
    except ValueError as e:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='COMMAND_REJECTED')
        return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                        'status': 'rejected', 'error': str(e)}), 409
    except OSError as e:
        # retry 会先清工作区（fs 先于库，fail-closed）：重置失败时命令未生效，
        # 账本按 rejected 收口，不留悬挂 pending。
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='WORKSPACE_RESET_FAILED')
        return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                        'status': 'rejected',
                        'error': f'工作区重置失败: {e}'}), 500
    if applied:
        execution_commands.finish_command(cmd['id'], 'applied',
                                          result_snapshot={'result': snapshot})
        get_worker().notify()
    else:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='UNSUPPORTED')
    return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                    'status': 'applied' if applied else 'rejected',
                    'result': snapshot}), (200 if cmd['duplicate'] else 202)


@open_api_batches_bp.get('/<batch_id>/commands/<command_id>')
@api_key_required
@require_bound_key
def get_command(batch_id, command_id):
    from utils import execution_commands
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    cmd = execution_commands.get_command(command_id)
    if not cmd or cmd.get('batchId') != batch_id:
        return err('命令不存在', NOT_FOUND, 404)
    return jsonify(cmd)


@open_api_batches_bp.get('/<batch_id>/events')
@api_key_required
@require_bound_key
def events(batch_id):
    """事件增量读取（spec §7.3）：afterSeq 语义（返回 event_seq > afterSeq），
    客户端按 eventId 幂等合并。只暴露白名单字段。"""
    from utils import batch_events
    key = _current_key()
    d = get_batch_detail(key['ownerUserId'], batch_id, api_key_id=key['id'])
    if not d:
        return err('批任务不存在', NOT_FOUND, 404)
    try:
        after_seq = max(0, int(request.args.get('afterSeq', 0)))
        limit = min(max(1, int(request.args.get('limit', 100))), 500)
    except (TypeError, ValueError):
        return err('afterSeq 与 limit 必须是整数', INVALID_ARGUMENT, 400)
    # P1 §7.3：保留期裁剪后游标过旧 → CURSOR_EXPIRED（ earliest 存留 seq
    # 已越过 afterSeq，中间的帧已按保留策略删除，无法补发）
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT min(event_seq) FROM ai_batch_events "
                        "WHERE batch_id = %s", (batch_id,))
            _row = cur.fetchone()
    min_seq = _row[0] if _row and _row[0] is not None else None
    if after_seq > 0 and min_seq is not None and after_seq < min_seq - 1:
        return err(f'afterSeq 过旧：保留期内的最早事件为 {min_seq}，'
                   '请从该位置重新拉取（earliestSeq=' + str(min_seq) + '）',
                   'CURSOR_EXPIRED', 410)
    rows = batch_events.read_events(batch_id, after_seq=after_seq, limit=limit)
    out = [{'eventId': r['event_id'], 'eventSeq': r['event_seq'],
            'type': r['event_type'], 'at': r.get('createdAt'),
            'data': r.get('payload') or {}} for r in rows]
    return jsonify({'batchId': batch_id, 'events': out,
                    'nextAfterSeq': rows[-1]['event_seq'] if rows else after_seq,
                    'hasMore': len(rows) >= limit})
