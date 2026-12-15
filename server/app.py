import logging
import sys
import os
import gzip
sys.path.insert(0, os.path.dirname(__file__))

from flask import Flask, jsonify, request
from flask_cors import CORS
from config import (FLASK_PORT, FLASK_DEBUG, CORS_ALLOWED_ORIGINS,
                    JWT_SECRET_IS_DEFAULT)
from routes.menus import menus_bp
from routes.page_configs import page_configs_bp
from routes.relations import relations_bp
from routes.dynamic import dynamic_bp
from routes.auth import auth_bp
from routes.users import users_bp
from routes.operation_logs import operation_logs_bp
from routes.backups import backups_bp
from routes.export_scripts import export_scripts_bp
from routes.api_keys import api_keys_bp
from routes.open_api import open_api_bp
from routes.open_api_batches import open_api_batches_bp
from routes.open_api_row_actions import open_api_row_actions_bp
from routes.open_api_scan_tasks import open_api_scan_tasks_bp
from routes.open_api_prompt_templates import open_api_prompt_templates_bp
from routes.open_api_memories import open_api_memories_bp
from routes.open_api_orchestrations import open_api_orchestrations_bp
from routes.open_api_ai_sessions import open_api_ai_sessions_bp
from routes.external_takeover import external_takeover_bp
from routes.validation_scripts import validation_scripts_bp
from routes.etl_tasks import etl_tasks_bp
from routes.relation_graph import relation_graph_bp
from routes.query import query_bp
from routes.comments import comments_bp
from routes.timeline import timeline_bp
from routes.dashboards import dashboards_bp
from routes.notifications import notifications_bp
from routes.trigger_rules import trigger_rules_bp
from routes.ai import ai_bp
from routes.project_versions import project_versions_bp
from routes.cross_project_dependencies import cross_project_deps_bp
from routes.webhooks import webhook_bp
from routes.menu_export import menu_export_bp
from routes.system_config import system_config_bp
from routes.home_widgets import home_widgets_bp
from routes.column_views import column_views_bp
from routes.excel_view_states import excel_view_states_bp
from routes.ai_chat import ai_chat_bp
from routes.ai_chat_prompt_templates import ai_chat_prompt_templates_bp
from routes.ai_chat_batches import ai_chat_batches_bp
from routes.ai_batch_admin import ai_batch_admin_bp
from routes.ai_memory_admin import ai_memory_admin_bp
from routes.ai_session_admin import ai_session_admin_bp, ai_execution_admin_bp
from routes.ai_task_metrics import ai_task_metrics_bp
from routes.metrics import metrics_bp
from routes.ai_skills import ai_skills_bp
from routes.ai_opencode_admin import ai_opencode_admin_bp
from routes.ai_scan_tasks import ai_scan_tasks_bp
from routes.ai_memory_internal import ai_memory_internal_bp
from routes.ai_gate_internal import ai_gate_internal_bp, token_fingerprint
from routes.ai_gate_policies import ai_gate_policies_bp
from routes.ai_logs import ai_logs_bp
from routes.ai_data_internal import ai_data_internal_bp
from routes.ai_dashboard_internal import ai_dashboard_internal_bp
from routes.ai_automation_internal import ai_automation_internal_bp
from routes.ai_admin_internal import ai_admin_internal_bp
from routes.ai_subagent_internal import ai_subagent_internal_bp
from routes.ai_orchestrations import ai_orchestrations_bp
from routes.ai_approvals import ai_approvals_bp
from routes.artifacts import artifacts_bp
from routes.data_files import data_files_bp
from routes.roles import roles_bp
from routes.workflows import workflows_bp
from routes.import_runs import import_runs_bp
from routes.import_jobs import import_jobs_bp
from routes.import_groups import import_groups_bp
from routes.kefu_admin import kefu_admin_bp
from routes.kefu_public import kefu_public_bp
from routes.suggest_editor import suggest_editor_bp
from routes.plugins_admin import plugins_bp
from utils.logging_setup import setup_logging

# Configure logging (console + rotating file) before anything logs. Skip the
# file handler under pytest so test runs don't spew ai-chat.log.
setup_logging(to_file='pytest' not in sys.modules)

# 未设置 JWT_SECRET 时，登录令牌是用一个**仓库里公开可见的常量**签的 —— 任何读过
# 源码的人都能伪造管理员 token。config.py 已经保证默认值长度合法（否则新版 PyJWT
# 会拒签），所以它不会再以报错的形式暴露出来，只能靠这里喊一嗓子。
if JWT_SECRET_IS_DEFAULT and 'pytest' not in sys.modules:
    logging.getLogger(__name__).warning(
        '安全警告：未设置 JWT_SECRET，正在使用源码里的公开默认值签发登录令牌。'
        '任何人都可据此伪造任意用户（含管理员）的身份。'
        '生产环境务必设置：python -c "import secrets;print(secrets.token_urlsafe(48))" '
        '并写入 server/.env 的 JWT_SECRET=')

app = Flask(__name__)
if CORS_ALLOWED_ORIGINS:
    CORS(app, origins=CORS_ALLOWED_ORIGINS)
elif FLASK_DEBUG:
    CORS(app)

# Register blueprints - auth first, then static routes, then catch-all dynamic routes
app.register_blueprint(auth_bp)
app.register_blueprint(users_bp)
app.register_blueprint(menus_bp)
app.register_blueprint(page_configs_bp)
app.register_blueprint(relations_bp)
app.register_blueprint(operation_logs_bp)
app.register_blueprint(backups_bp)
app.register_blueprint(export_scripts_bp)
app.register_blueprint(api_keys_bp)
app.register_blueprint(open_api_bp)
app.register_blueprint(open_api_batches_bp)
app.register_blueprint(open_api_row_actions_bp)
app.register_blueprint(open_api_scan_tasks_bp)
app.register_blueprint(open_api_prompt_templates_bp)
app.register_blueprint(open_api_memories_bp)
app.register_blueprint(open_api_orchestrations_bp)
app.register_blueprint(open_api_ai_sessions_bp)
app.register_blueprint(external_takeover_bp)
app.register_blueprint(validation_scripts_bp)
app.register_blueprint(etl_tasks_bp)
app.register_blueprint(relation_graph_bp)
app.register_blueprint(query_bp)
app.register_blueprint(comments_bp)
app.register_blueprint(timeline_bp)
app.register_blueprint(dashboards_bp)
app.register_blueprint(notifications_bp)
app.register_blueprint(trigger_rules_bp)
app.register_blueprint(ai_bp)
app.register_blueprint(project_versions_bp)
app.register_blueprint(cross_project_deps_bp)
app.register_blueprint(webhook_bp)
app.register_blueprint(import_runs_bp)
app.register_blueprint(import_jobs_bp)
app.register_blueprint(import_groups_bp)
app.register_blueprint(menu_export_bp)
app.register_blueprint(system_config_bp)
app.register_blueprint(home_widgets_bp)
app.register_blueprint(column_views_bp)
app.register_blueprint(excel_view_states_bp)
app.register_blueprint(ai_chat_bp)
app.register_blueprint(ai_chat_prompt_templates_bp)
app.register_blueprint(ai_chat_batches_bp)
app.register_blueprint(ai_batch_admin_bp)
app.register_blueprint(ai_memory_admin_bp)
app.register_blueprint(ai_session_admin_bp)
app.register_blueprint(ai_execution_admin_bp)
# 仪表盘内置区「AI 任务指标」（权限 admin.ai_chat_admin）
app.register_blueprint(ai_task_metrics_bp)
# 监控端点必须在 catch-all dynamic_bp 之前注册（P1-B3）
app.register_blueprint(metrics_bp)


@app.before_request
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


@app.after_request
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

# 执行审计表/回填随启动幂等执行（execution-audit §17）：旧分析会话
# （标题前缀）自动补 kind=trace_analysis，无需手动跑迁移。
try:
    import importlib.util as _ilu
    _mp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       'migrations', '2026_09_17_execution_audit_tables.py')
    _spec = _ilu.spec_from_file_location('_exec_audit_migration_boot', _mp)
    _m = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_m)
    _m.run()
except Exception as _e:
    logging.warning('execution audit migration on boot failed: %s', _e)

# SkillOpt P2：运行时插件自动安装（skill load/invoke 事件上报 → invoked
# confirmed）与审计事件保留策略（明文 30 天/行 180 天）
try:
    import os as _os
    from utils.opencode_global import OPENCODE_GLOBAL_DIR as _OGD  # noqa
except Exception:
    _OGD = None
try:
    from utils import skillopt as _sk
    # 插件运行在 OpenCode 宿主进程内，直连 Flask 网关最短路径；端口跟随
    # FLASK_PORT，路径必须与 routes/ai_memory_internal.py 的实际路由一致。
    from config import FLASK_PORT as _FPORT
    _ep = f'http://127.0.0.1:{_FPORT}/ai/memory/internal/runtime-events'
    # PreToolUse 门禁校验端点（P3-C3）：与 skill 上报同一插件进程、同一 token
    _gate_ep = f'http://127.0.0.1:{_FPORT}/ai/gate/internal/pre-check'
    # checkpoint after 时机 post-check 端点：after 钩子非阻断追加注入
    _gate_post_ep = f'http://127.0.0.1:{_FPORT}/ai/gate/internal/post-check'
    _sk.ensure_runtime_plugin(_OGD, _ep,
                              _os.getenv('MCP_INTERNAL_TOKEN', ''),
                              gate_endpoint=_gate_ep,
                              gate_post_endpoint=_gate_post_ep)
    # 内部通道 token 留痕（2026-10-15 生产排查）：配置值指纹随启动打印——
    # 与插件加载日志的 fingerprint、403 日志的 server=/got= 三处对照，
    # token 错位无需再猜。未配置时全部内部端点一律 403（消费方 fail-open
    # 静默降级，见 docs/ops/mcp-internal-token-403-修复.md）。
    _tok = _os.getenv('MCP_INTERNAL_TOKEN', '')
    if not _tok:
        logging.warning(
            'MCP_INTERNAL_TOKEN 未配置：所有内部端点（门禁/记忆/轨迹上报/data）'
            '一律 403，消费方全部 fail-open 静默降级')
    else:
        logging.info('MCP_INTERNAL_TOKEN configured fingerprint=%s',
                     token_fingerprint(_tok))
    _ret = _sk.apply_retention()
    # 运营日志表保留（大数据量优化 §2.2/2.3/2.4）：operation_logs /
    # agent_tool_calls / webhook_logs 分批清理过期行
    try:
        from utils.log_retention import apply_log_retention
        _lr = apply_log_retention()
        logging.info('log retention applied: %s', _lr)
    except Exception as _e_lr:
        logging.warning('log retention failed: %s', _e_lr)
    logging.info('SkillOpt: runtime plugin ensured at %s; retention %s',
                 _OGD, _ret)

    # 子代理会话复用插件（tool.execute.before 强制注入 task_id）：与 SkillOpt
    # 插件同目录部署；OC serve 启动时加载——部署后需重启 serve 生效。
    try:
        from utils.subagent_reuse_plugin import (ensure_subagent_reuse_plugin,
                                                 ensure_subagent_reuse_plugin_v2)
        _sru_ep = f'http://127.0.0.1:{_FPORT}/ai/subagent-internal'
        ensure_subagent_reuse_plugin(_OGD, _sru_ep,
                                     _os.getenv('MCP_INTERNAL_TOKEN', ''))
    except Exception as e3:
        logging.warning('subagent reuse plugin deploy failed: %s', e3)

    # 判官 agent（动作门禁 verifier 的 OpenCode 子代理定义）：与上述插件同
    # 目录部署；OC serve 启动时加载——部署后需重启 serve 生效。
    try:
        from utils.verifier import ensure_verifier_agent
        ensure_verifier_agent(_OGD)
    except Exception as e5:
        logging.warning('verifier agent deploy failed: %s', e5)  # 判官 agent 部署失败不阻断启动（与插件同口径）；核对期走 fail-closed

    # 内置工具超时门限插件（tool.execute.before 挂看门狗，超时 abort 会话）：
    # 补齐交互侧门限——OC 内置工具仅 bash/webfetch 自带超时，其余无门限。
    # serve 启动时加载——部署后需重启 serve 生效。
    try:
        from utils.tool_timeout_plugin import (ensure_tool_timeout_plugin,
                                               ensure_tool_timeout_plugin_v2,
                                               DEFAULT_EXEMPT, DEFAULT_TIMEOUT_MS)
        _tt_ms = int(_os.getenv('OPENCODE_TOOL_TIMEOUT_MS', '') or DEFAULT_TIMEOUT_MS)
        _tt_exempt = (_os.getenv('OPENCODE_TOOL_TIMEOUT_EXEMPT', '') or DEFAULT_EXEMPT)
        ensure_tool_timeout_plugin(_OGD, _tt_ms, _tt_exempt)
    except Exception as e4:
        logging.warning('tool timeout plugin deploy failed: %s', e4)

    # OC2 启动自检护栏：灰度翻 v2 但 V2 serve 缺位/误指 → 启动即失败
    # （报错早于任何 v2 会话创建，杜绝运行时拒连窗口）。默认 'v1' 下本段
    # 零触发——纯 V1 部署不受影响。
    _oc2_xdg = (_os.getenv('OPENCODE2_XDG_ROOT', '') or '').strip()
    if _oc2_xdg:
        from utils.opencode_launch import oc2_xdg_root
        _v2_plugins_root = os.path.join(oc2_xdg_root(), 'config',
                                        'opencode', 'plugins')
        try:
            from utils.skillopt import ensure_runtime_plugin_v2
            ensure_runtime_plugin_v2(
                _v2_plugins_root,
                f'http://127.0.0.1:{_FPORT}/ai/memory/internal/runtime-events',
                _os.getenv('MCP_INTERNAL_TOKEN', ''),
                f'http://127.0.0.1:{_FPORT}/ai/gate/internal/pre-check',
                f'http://127.0.0.1:{_FPORT}/ai/gate/internal/post-check')
        except Exception as e6:
            logging.warning('baize-trace plugin (v2) deploy failed: %s', e6)
        try:
            from utils.subagent_reuse_plugin import ensure_subagent_reuse_plugin_v2
            ensure_subagent_reuse_plugin_v2(
                _v2_plugins_root,
                f'http://127.0.0.1:{_FPORT}/ai/subagent-internal',
                _os.getenv('MCP_INTERNAL_TOKEN', ''))
        except Exception as e7:
            logging.warning('subagent reuse plugin (v2) deploy failed: %s', e7)
        try:
            from utils.tool_timeout_plugin import ensure_tool_timeout_plugin_v2
            ensure_tool_timeout_plugin_v2(
                _v2_plugins_root, _tt_ms, _tt_exempt)
        except Exception as e8:
            logging.warning('tool timeout plugin (v2) deploy failed: %s', e8)
    if (_os.getenv('AI_OC_RUNTIME_DEFAULT', '') or '').strip().lower() == 'v2':
        from utils.opencode_launch import oc2_serve_health
        _oc2h = oc2_serve_health()
        if not _oc2h.get('ok'):
            raise RuntimeError(
                'AI_OC_RUNTIME_DEFAULT=v2 但 V2 serve 不可用: %s'
                '（启动阻止——先拉起 V2 serve（utils.opencode_launch.'
                'spawn_oc2_serve）或将 AI_OC_RUNTIME_DEFAULT 回退 v1）'
                % _oc2h.get('error'))

    def _audit_retention_daily():
        try:
            r = _sk.apply_retention()
            logging.info('SkillOpt retention: %s', r)
        except Exception as e2:
            logging.warning('SkillOpt retention failed: %s', e2)
        # 运营日志表保留（与执行事件 retention 同一每日作业）
        try:
            from utils.log_retention import apply_log_retention
            lr = apply_log_retention()
            logging.info('log retention: %s', lr)
        except Exception as e2:
            logging.warning('log retention failed: %s', e2)

    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        _sched = BackgroundScheduler(timezone='Asia/Shanghai')
        _sched.add_job(_audit_retention_daily, 'cron', hour=3, minute=17,
                       id='execution-audit-retention', replace_existing=True)
        # P1 §9.3/§7.3：workspace 回收 + ai_batch_events 保留（同一每日作业）
        def _workspace_and_events_retention_daily():
            try:
                from utils.workspace import reclaim_expired_workspaces
                logging.info('workspace retention: reclaimed %s',
                             reclaim_expired_workspaces())
            except Exception as e3:
                logging.warning('workspace retention failed: %s', e3)
            try:
                from utils.artifact_store import purge_expired
                logging.info('artifact retention: purged %s', purge_expired())
            except Exception as e3:
                logging.warning('artifact retention failed: %s', e3)
            try:
                from config import AI_BATCH_EVENT_RETENTION_DAYS as _d
                from db import get_db as _gdb
                with _gdb() as _conn:
                    with _conn.cursor() as _cur:
                        _cur.execute(
                            "DELETE FROM ai_batch_events "
                            "WHERE created_at < NOW() - (%s || ' days')::interval",
                            (str(_d),))
                        _n = _cur.rowcount
                    _conn.commit()
                if _n:
                    logging.info('batch events retention: pruned %s', _n)
            except Exception as e3:
                logging.warning('batch events retention failed: %s', e3)

        _sched.add_job(_workspace_and_events_retention_daily, 'cron',
                       hour=3, minute=41,
                       id='workspace-events-retention', replace_existing=True)
        # P2-B2：统一租约框架——audit retention（03:17 每日作业，含 SkillOpt
        # retention + 运营日志 retention）抢 audit_retention scheduler 租约，
        # 抢不到不在本进程启动（多实例部署只跑一份；本批不做后台重试）。
        from utils import execution_lease
        _ar_ok, _ = execution_lease.acquire(
            'audit_retention', execution_lease.owner_id(),
            lease_kind='scheduler')
        if not _ar_ok:
            logging.warning('audit retention scheduler lease NOT acquired; '
                            'disabled in this process')
        else:
            _sched.start()
            logging.info('SkillOpt retention scheduler started (03:17 daily)')
    except Exception as e2:
        logging.warning('SkillOpt retention scheduler failed: %s', e2)
except Exception as _e:
    logging.warning('SkillOpt boot failed (non-fatal): %s', _e)

# 会话自定义分组表（2026-09-18）：同样随启动幂等执行
try:
    _mp2 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_18_session_groups.py')
    _spec2 = _ilu.spec_from_file_location('_session_groups_migration_boot', _mp2)
    _m2 = _ilu.module_from_spec(_spec2)
    _spec2.loader.exec_module(_m2)
    _m2.run()
except Exception as _e:
    logging.warning('session groups migration on boot failed: %s', _e)

# 分组图标列（2026-09-18）：随启动幂等执行
try:
    _mp4 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_18_session_group_icon.py')
    _spec4 = _ilu.spec_from_file_location('_session_group_icon_boot', _mp4)
    _m4 = _ilu.module_from_spec(_spec4)
    _spec4.loader.exec_module(_m4)
    _m4.run()
except Exception as _e:
    logging.warning('session group icon migration on boot failed: %s', _e)

# AI 会话撤销/重做（2026-11-10 undo-redo spec §2.1）：随启动幂等执行
try:
    _mp_undo = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'migrations', '2026_11_10_ai_chat_undo_redo.py')
    _spec_undo = _ilu.spec_from_file_location('_undo_redo_migration_boot', _mp_undo)
    _m_undo = _ilu.module_from_spec(_spec_undo)
    _spec_undo.loader.exec_module(_m_undo)
    _m_undo.run()
except Exception as _e:
    logging.warning('undo/redo migration on boot failed: %s', _e)

# AI 会话分叉（2026-12-01 fork design §2.1）：作业/血缘表 + 崩溃残留收口
try:
    _mp_fork = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'migrations', '2026_12_01_ai_chat_session_fork.py')
    _spec_fork = _ilu.spec_from_file_location('_session_fork_boot', _mp_fork)
    _m_fork = _ilu.module_from_spec(_spec_fork)
    _spec_fork.loader.exec_module(_m_fork)
    _m_fork.run()
    # 进程崩溃留下的 running 作业：超 30 分钟置 failed（best-effort）。
    # 部分唯一索引 uq_forks_running 会挡住同源新分叉，不先收口会永久 409。
    from utils.session_fork import mark_stale_running
    _stale = mark_stale_running(30)
    if _stale:
        logging.info('session fork stale jobs marked failed: %d', _stale)
except Exception as _e:
    logging.warning('session fork migration/stale hook on boot failed: %s', _e)

# 会话置顶列（2026-09-19）：随启动幂等执行
try:
    _mp5 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_19_session_pin.py')
    _spec5 = _ilu.spec_from_file_location('_session_pin_boot', _mp5)
    _m5 = _ilu.module_from_spec(_spec5)
    _spec5.loader.exec_module(_m5)
    _m5.run()
except Exception as _e:
    logging.warning('session pin migration on boot failed: %s', _e)

# 扫描任务产出文件字段（2026-09-18）：随启动幂等执行
try:
    _mp3 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_18_scan_output_field.py')
    _spec3 = _ilu.spec_from_file_location('_scan_output_field_boot', _mp3)
    _m3 = _ilu.module_from_spec(_spec3)
    _spec3.loader.exec_module(_m3)
    _m3.run()
except Exception as _e:
    logging.warning('scan output field migration on boot failed: %s', _e)

# Agent 动作账本与到位门禁（2026-09-20）：随启动幂等执行
try:
    _mp6 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_20_agent_action_gate.py')
    _spec6 = _ilu.spec_from_file_location('_agent_action_gate_boot', _mp6)
    _m6 = _ilu.module_from_spec(_spec6)
    _spec6.loader.exec_module(_m6)
    _m6.run()
except Exception as _e:
    logging.warning('agent action gate migration on boot failed: %s', _e)

# SkillOpt P2：ai_skill_invocations / ai_suggestion_feedback（2026-09-18）。
# 此前该迁移从未注册进启动钩子——依赖它的表在生产等只靠部署启动建表的环境
# 永远不会创建，AI 技能优化页直接报"关系 ai_skill_invocations 不存在"。
# 依赖执行审计表（09_17 钩子在前），顺序不可提前。
try:
    _mp7 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_18_skillopt_p2.py')
    _spec7 = _ilu.spec_from_file_location('_skillopt_p2_boot', _mp7)
    _m7 = _ilu.module_from_spec(_spec7)
    _spec7.loader.exec_module(_m7)
    _m7.run()
except Exception as _e:
    logging.warning('skillopt p2 migration on boot failed: %s', _e)

# 批子任务软删除列（2026-09-21）：随启动幂等执行
try:
    _mp8 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_21_batch_child_soft_delete.py')
    _spec8 = _ilu.spec_from_file_location('_batch_child_soft_delete_boot', _mp8)
    _m8 = _ilu.module_from_spec(_spec8)
    _spec8.loader.exec_module(_m8)
    _m8.run()
except Exception as _e:
    logging.warning('batch child soft-delete migration on boot failed: %s', _e)

# AI Harness P0 执行安全基线（2026-09-23）：ai_chat_turns / execution_generation /
# gate 列 / worker 租约表 / batch_seq 唯一约束。随启动幂等执行。
try:
    _mp9 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'migrations', '2026_09_23_harness_p0_execution_safety.py')
    _spec9 = _ilu.spec_from_file_location('_harness_p0_boot', _mp9)
    _m9 = _ilu.module_from_spec(_spec9)
    _spec9.loader.exec_module(_m9)
    _m9.run()
except Exception as _e:
    logging.warning('harness p0 migration on boot failed: %s', _e)

# AI Harness P1 持久化执行（2026-09-23）：执行租约列 / attempt 列与唯一索引 /
# checkpoints / effects / commands / batch_events / delivery_outbox / budgets /
# usage。随启动幂等执行。
try:
    _mp10 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_23_harness_p1_durable_execution.py')
    _spec10 = _ilu.spec_from_file_location('_harness_p1_boot', _mp10)
    _m10 = _ilu.module_from_spec(_spec10)
    _spec10.loader.exec_module(_m10)
    _m10.run()
except Exception as _e:
    logging.warning('harness p1 migration on boot failed: %s', _e)

# AI Harness P2 编排（2026-09-23）：orchestration 定义/run/step、审批、产物、
# runtime manifest、会话关联列。随启动幂等执行。
try:
    _mp11 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_23_harness_p2_orchestration.py')
    _spec11 = _ilu.spec_from_file_location('_harness_p2_boot', _mp11)
    _m11 = _ilu.module_from_spec(_spec11)
    _spec11.loader.exec_module(_m11)
    _m11.run()
except Exception as _e:
    logging.warning('harness p2 migration on boot failed: %s', _e)

# 子代理会话复用（2026-09-24）：批级 subagent_reuse 配置列 / 复用锚定表
# ai_subagent_pins / 子代理任务段 turn_segments。随启动幂等执行。
try:
    _mp12 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_24_subagent_session_reuse.py')
    _spec12 = _ilu.spec_from_file_location('_subagent_reuse_boot', _mp12)
    _m12 = _ilu.module_from_spec(_spec12)
    _spec12.loader.exec_module(_m12)
    _m12.run()
except Exception as _e:
    logging.warning('subagent reuse migration on boot failed: %s', _e)

# M9/M12 回修（2026-09-25）：artifact 去重按 owner 隔离 + outbox sending
# 回收索引。随启动幂等执行。
try:
    _mp13 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_25_artifact_owner_scope.py')
    _spec13 = _ilu.spec_from_file_location('_artifact_owner_boot', _mp13)
    _m13 = _ilu.module_from_spec(_spec13)
    _spec13.loader.exec_module(_m13)
    _m13.run()
except Exception as _e:
    logging.warning('artifact owner scope migration on boot failed: %s', _e)

# 会话内容搜索物化（2026-09-28 大数据量优化 §1.2）：ai_chat_messages.search_text
# 触发器维护 + trgm 索引 + 存量回填。随启动幂等执行。
# 注意 exec_module 不可省：缺了它模块代码从未执行，run() 报
# "module '_msg_search_boot' has no attribute 'run'"（被 except 吞成 warning，
# 重启路径上该迁移静默永不执行——2026-10-27 生产启动实测）。
try:
    _mp14 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_28_message_search_text.py')
    _spec14 = _ilu.spec_from_file_location('_msg_search_boot', _mp14)
    _m14 = _ilu.module_from_spec(_spec14)
    _spec14.loader.exec_module(_m14)
    _m14.run()
except Exception as _e:
    logging.warning('message search_text migration on boot failed: %s', _e)

# 存量会话工具调用回填（2026-09-29）：老会话消息里的 tool_use 片段补录进
# agent_tool_calls 账本（「工具调用」面板数据源）。幂等可重跑，重跑只补增量。
try:
    _mp15 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_29_tool_calls_backfill.py')
    _spec15 = _ilu.spec_from_file_location('_toolcalls_backfill_boot', _mp15)
    _m15 = _ilu.module_from_spec(_spec15)
    _spec15.loader.exec_module(_m15)
    _m15.run()
except Exception as _e:
    logging.warning('tool calls backfill migration on boot failed: %s', _e)

# mem0 嵌入模型提供方列（2026-09-29）：embedding_provider/ollama_url/dims。
# 随启动幂等执行。
try:
    _mp16 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_29_embedding_provider.py')
    _spec16 = _ilu.spec_from_file_location('_embed_provider_boot', _mp16)
    _m16 = _ilu.module_from_spec(_spec16)
    _spec16.loader.exec_module(_m16)
    _m16.main()
except Exception as _e:
    logging.warning('embedding provider migration on boot failed: %s', _e)

# PG LISTEN/NOTIFY 触发器（2026-09-26 P3-C1）：子会话入队（status→pending）
# 时 pg_notify('batch_claim_ready')，batch dispatcher 的专用 LISTEN 连接
# select 唤醒立即 claim（替代等待下一轮 2s poll）。随启动幂等执行。
try:
    _mp17 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_26_batch_notify_trigger.py')
    _spec17 = _ilu.spec_from_file_location('_batch_notify_boot', _mp17)
    _m17 = _ilu.module_from_spec(_spec17)
    _spec17.loader.exec_module(_m17)
    _m17.run()
except Exception as _e:
    logging.warning('batch notify trigger migration on boot failed: %s', _e)

# action gate mode 列（2026-09-26 P3-C3）：'post'=终态核对（既有）/
# 'pre'=PreToolUse 拦截（deny list）。随启动幂等执行，必须先于任何
# pre-check 查询（列缺失会让核对 SQL 报错 → 全部 inconclusive）。
try:
    _mp18 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_09_26_action_gate_mode.py')
    _spec18 = _ilu.spec_from_file_location('_gate_mode_boot', _mp18)
    _m18 = _ilu.module_from_spec(_spec18)
    _spec18.loader.exec_module(_m18)
    _m18.run()
except Exception as _e:
    logging.warning('action gate mode migration on boot failed: %s', _e)

# 动作门禁过程检查 + 策略库（2026-10-11）：checkpoint 承载列 / gate_policies /
# 批引用列。随启动幂等执行；漏注册会让 pre/post-check 查询报列不存在 → 全部
# fail-open 放行（过程检查静默失效）。
try:
    _mp19 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_10_11_gate_checkpoint_policy.py')
    _spec19 = _ilu.spec_from_file_location('_gate_checkpoint_boot', _mp19)
    _m19 = _ilu.module_from_spec(_spec19)
    _spec19.loader.exec_module(_m19)
    _m19.run()
except Exception as _e:
    logging.warning('gate checkpoint/policy migration on boot failed: %s', _e)

# SkillOpt 任务拟合表（2026-10-01）：ai_skill_fit_results / ai_skill_def_versions
# / ai_skill_invocations.subtask_id。随启动幂等执行。漏注册事故第二例（2026-10-08
# 生产任务拟合页全空）——init_db 自动扫描只覆盖全新库，生产「拉代码+重启」
# 路径只认这里的显式注册；护栏测试 tests/test_migration_boot_registration.py
# 防再犯。
try:
    _mp18b = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_01_skill_fit_tables.py')
    _spec18b = _ilu.spec_from_file_location('_skill_fit_tables_boot', _mp18b)
    _m18b = _ilu.module_from_spec(_spec18b)
    _spec18b.loader.exec_module(_m18b)
    _m18b.run()
except Exception as _e:
    logging.warning('skill fit tables migration on boot failed: %s', _e)

# 定义版本正文归档列（2026-10-05）：ai_skill_def_versions 加
# content/content_captured_at（SkillOpt 版本归档与对比）。随启动幂等执行；
# init_db 的 _run_dated_migrations 自动扫描不覆盖生产「拉代码+重启」路径，
# 新迁移必须在此显式注册（2026_09_18_skillopt_p2 漏注册事故同因）。
try:
    _mp19 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_10_05_def_version_content_archive.py')
    _spec19 = _ilu.spec_from_file_location('_def_version_content_boot', _mp19)
    _m19 = _ilu.module_from_spec(_spec19)
    _spec19.loader.exec_module(_m19)
    _m19.run()
except Exception as _e:
    logging.warning('def version content archive migration on boot failed: %s', _e)

# O1 统一运行诊断表（2026-10-27）：ai_run_diagnoses。随启动幂等执行；
# 漏注册会让 run_diagnosis 聚合器建行报「表不存在」→ 批 finalize 后
# 诊断静默缺失（best-effort 吞掉），必须在此显式注册。
try:
    _mp21 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_10_27_run_diagnoses.py')
    _spec21 = _ilu.spec_from_file_location('_run_diag_boot', _mp21)
    _m21 = _ilu.module_from_spec(_spec21)
    _spec21.loader.exec_module(_m21)
    _m21.run()
except Exception as _e:
    logging.warning('run diagnoses migration on boot failed: %s', _e)

# O2 技能进化候选区表（2026-10-27）：ai_skill_candidates。随启动幂等执行；
# 漏注册会让候选创建/列表端点 500。
try:
    _mp22 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_10_27_skill_candidates.py')
    _spec22 = _ilu.spec_from_file_location('_skill_cand_boot', _mp22)
    _m22 = _ilu.module_from_spec(_spec22)
    _spec22.loader.exec_module(_m22)
    _m22.run()
except Exception as _e:
    logging.warning('skill candidates migration on boot failed: %s', _e)

# run diagnoses FK 补 CASCADE（2026-11-28）：ai_run_diagnoses.attempt_id 建表时
# 漏了 ON DELETE CASCADE（同库其余 attempts 引用表均有），删批任务级联删
# attempts 时被诊断行挡住报 FK violation，批删不掉。漏注册则该库删批持续报错。
try:
    _mp23 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_11_28_run_diagnoses_fk_cascade.py')
    _spec23 = _ilu.spec_from_file_location('_run_diag_fk_boot', _mp23)
    _m23 = _ilu.module_from_spec(_spec23)
    _spec23.loader.exec_module(_m23)
    _m23.run()
except Exception as _e:
    logging.warning('run diagnoses fk cascade migration on boot failed: %s', _e)

# 记忆后端双轨并行（2026-11-29）：ai_settings.memory_backend 列 + 轻量本地
# 记忆表 ai_local_memories。随启动幂等执行。
try:
    _mp24 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_11_29_memory_backend.py')
    _spec24 = _ilu.spec_from_file_location('_memory_backend_boot', _mp24)
    _m24 = _ilu.module_from_spec(_spec24)
    _spec24.loader.exec_module(_m24)
    _m24.run()
except Exception as _e:
    logging.warning('memory backend migration on boot failed: %s', _e)

# 普通会话默认标题回填（2026-11-29）：标题仍为「新会话」的交互会话取首条
# 用户输入作为标题。随启动幂等执行（已命名的行不再命中）。
try:
    _mp25 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_11_29_session_auto_title.py')
    _spec25 = _ilu.spec_from_file_location('_session_auto_title_boot', _mp25)
    _m25 = _ilu.module_from_spec(_spec25)
    _spec25.loader.exec_module(_m25)
    _m25.run()
except Exception as _e:
    logging.warning('session auto title migration on boot failed: %s', _e)

# 服务端大文件导入（2026-11-29/30，M1+M2）：import_jobs / import_groups。
# 漏注册则存量库（含生产「拉代码+重启」路径）缺表，导入端点 500、worker
# 每 tick 报 UndefinedTable。DDL 与主 init_db 共用 db_schema/import_jobs.py，
# 幂等。两个迁移同一份 DDL，重复执行无副作用。
try:
    _mp26 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_11_29_bulk_import.py')
    _spec26 = _ilu.spec_from_file_location('_bulk_import_boot', _mp26)
    _m26 = _ilu.module_from_spec(_spec26)
    _spec26.loader.exec_module(_m26)
    _m26.run()
except Exception as _e:
    logging.warning('bulk import migration on boot failed: %s', _e)

try:
    _mp27 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_11_30_bulk_import_groups.py')
    _spec27 = _ilu.spec_from_file_location('_bulk_import_groups_boot', _mp27)
    _m27 = _ilu.module_from_spec(_spec27)
    _spec27.loader.exec_module(_m27)
    _m27.run()
except Exception as _e:
    logging.warning('bulk import groups migration on boot failed: %s', _e)

# 工具级耗时采集列（2026-10-10）：agent_tool_calls 加 started_at/duration_ms
# + root/manifest 聚合索引（SkillOpt 性能分析二期，spec §7）。随启动幂等执行。
try:
    _mp20 = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'migrations', '2026_10_10_tool_call_duration.py')
    _spec20 = _ilu.spec_from_file_location('_tool_duration_boot', _mp20)
    _m20 = _ilu.module_from_spec(_spec20)
    _spec20.loader.exec_module(_m20)
    _m20.run()
except Exception as _e:
    logging.warning('tool call duration migration on boot failed: %s', _e)

# 智能写作三张表 + 内置模板/菜单 seed（2026-10-18）。随启动幂等执行；
# 新迁移必须在此显式注册（init_db 自动扫描只覆盖全新库，见护栏测试）。
try:
    _mp_se = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_18_suggest_editor_tables.py')
    _spec_se = _ilu.spec_from_file_location('_suggest_editor_tables_boot', _mp_se)
    _m_se = _ilu.module_from_spec(_spec_se)
    _spec_se.loader.exec_module(_m_se)
    _m_se.run()
except Exception as _e:
    logging.warning('suggest editor migration on boot failed: %s', _e)

# 智能写作附件表 + 导入种子列（2026-10-21）。幂等；同样必须显式注册。
try:
    _mp_se_att = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'migrations', '2026_10_21_suggest_editor_attachments.py')
    _spec_se_att = _ilu.spec_from_file_location('_suggest_editor_attachments_boot', _mp_se_att)
    _m_se_att = _ilu.module_from_spec(_spec_se_att)
    _spec_se_att.loader.exec_module(_m_se_att)
    _m_se_att.run()
except Exception as _e:
    logging.warning('suggest editor attachments migration on boot failed: %s', _e)

# 批任务接管令牌表 + continue_repark 列（对外接管页，2026-10-25 spec）
try:
    import importlib.util as _ilu_bt
    _mp_bt = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_25_batch_takeover.py')
    _spec_bt = _ilu_bt.spec_from_file_location('_batch_takeover_boot', _mp_bt)
    _m_bt = _ilu_bt.module_from_spec(_spec_bt)
    _spec_bt.loader.exec_module(_m_bt)
    _m_bt.run()
except Exception as _e:
    logging.warning('batch takeover migration on boot failed: %s', _e)

# 第一方插件开关表 + 注册表种子（2026-10-25 插件架构）。幂等；种子 ON
# CONFLICT DO NOTHING 不覆盖管理员选择；同样必须显式注册（护栏测试）。
try:
    import importlib.util as _ilu_pp
    _mp_pp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_25b_platform_plugins.py')
    _spec_pp = _ilu_pp.spec_from_file_location('_platform_plugins_boot', _mp_pp)
    _m_pp = _ilu_pp.module_from_spec(_spec_pp)
    _spec_pp.loader.exec_module(_m_pp)
    _m_pp.run()
except Exception as _e:
    logging.warning('platform plugins migration on boot failed: %s', _e)

# 内置 MCP 工具治理两表（2026-10-25 工具治理 spec）。幂等建表；矩阵默认行
# 由 mcp-server 启动同步播种（工具清单真相源在 mcp-server manifest）。
try:
    import importlib.util as _ilu_mtg
    _mp_mtg = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'migrations', '2026_10_25c_mcp_tool_governance.py')
    _spec_mtg = _ilu_mtg.spec_from_file_location('_mcp_tool_governance_boot', _mp_mtg)
    _m_mtg = _ilu_mtg.module_from_spec(_spec_mtg)
    _spec_mtg.loader.exec_module(_m_mtg)
    _m_mtg.run()
except Exception as _e:
    logging.warning('mcp tool governance migration on boot failed: %s', _e)

# 批任务多模型分配列（2026-10-27）。幂等；新迁移必须在此显式注册
# （init_db 自动扫描只覆盖全新库，见护栏测试）。
try:
    import importlib.util as _ilu_mm
    _mp_mm = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_27_batch_multi_model.py')
    _spec_mm = _ilu_mm.spec_from_file_location('_batch_multi_model_boot', _mp_mm)
    _m_mm = _ilu_mm.module_from_spec(_spec_mm)
    _spec_mm.loader.exec_module(_m_mm)
    _m_mm.run()
except Exception as _e:
    logging.warning('batch multi-model migration on boot failed: %s', _e)

# 消息反馈表（2026-10-30 第一档 Feature A）：点赞/点踩独立小表。随启动幂等执行。
try:
    import importlib.util as _ilu_mf
    _mp_mf = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_30_message_feedback.py')
    _spec_mf = _ilu_mf.spec_from_file_location('_msg_feedback_boot', _mp_mf)
    _m_mf = _ilu_mf.module_from_spec(_spec_mf)
    _spec_mf.loader.exec_module(_m_mf)
    _m_mf.run()
except Exception as _e:
    logging.warning('message feedback migration on boot failed: %s', _e)

# 会话绑定 OC 栈列（OC2 适配阶段一）。幂等加列；新迁移必须在此显式注册
# （init_db 自动扫描只覆盖全新库，见护栏测试）。
try:
    import importlib.util as _ilu_ocrt
    _mp_ocrt = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'migrations', '2026_11_11_session_oc_runtime.py')
    _spec_ocrt = _ilu_ocrt.spec_from_file_location('_session_oc_runtime_boot', _mp_ocrt)
    _m_ocrt = _ilu_ocrt.module_from_spec(_spec_ocrt)
    _spec_ocrt.loader.exec_module(_m_ocrt)
    _m_ocrt.run()
except Exception as _e:
    logging.warning('session oc_runtime migration on boot failed: %s', _e)

# 会话级权限模式列（2026-10-31 bypass spec §2.1）。幂等加列；新迁移必须在此
# 显式注册（init_db 自动扫描只覆盖全新库，见护栏测试）。
try:
    import importlib.util as _ilu_pm
    _mp_pm = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_10_31_session_permission_mode.py')
    _spec_pm = _ilu_pm.spec_from_file_location('_session_permission_mode_boot', _mp_pm)
    _m_pm = _ilu_pm.module_from_spec(_spec_pm)
    _spec_pm.loader.exec_module(_m_pm)
    _m_pm.run()
except Exception as _e:
    logging.warning('session permission_mode migration on boot failed: %s', _e)

# 继续对话附件列（2026-11-20 open API continue files）。幂等加列；新迁移必须
# 在此显式注册（init_db 自动扫描只覆盖全新库，见护栏测试）。
try:
    import importlib.util as _ilu_cf
    _mp_cf = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_11_20_batch_continue_files.py')
    _spec_cf = _ilu_cf.spec_from_file_location('_batch_continue_files_boot', _mp_cf)
    _m_cf = _ilu_cf.module_from_spec(_spec_cf)
    _spec_cf.loader.exec_module(_m_cf)
    _m_cf.run()
except Exception as _e:
    logging.warning('batch continue_files migration on boot failed: %s', _e)

# 数据页 Excel 视图按用户格式状态表（2026-12-03，格式叠加层）。新迁移必须
# 在此显式注册（init_db 自动扫描只覆盖全新库，见护栏测试）。
try:
    import importlib.util as _ilu_evs
    _mp_evs = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'migrations', '2026_12_03_excel_view_states.py')
    _spec_evs = _ilu_evs.spec_from_file_location('_excel_view_states_boot', _mp_evs)
    _m_evs = _ilu_evs.module_from_spec(_spec_evs)
    _spec_evs.loader.exec_module(_m_evs)
    _m_evs.run()
except Exception as _e:
    logging.warning('excel_view_states migration on boot failed: %s', _e)

# 外部 MCP 请求头凭据托管配置列（2026-12-15）：ai_mcp_servers.credential。同样
# 必须在此显式注册——生产升级走「拉代码 + 重启」，不经过 init_db 自动扫描。
try:
    import importlib.util as _ilu_mc
    _mp_mc = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations', '2026_12_15_mcp_server_credential.py')
    _spec_mc = _ilu_mc.spec_from_file_location('_mcp_server_credential_boot', _mp_mc)
    _m_mc = _ilu_mc.module_from_spec(_spec_mc)
    _spec_mc.loader.exec_module(_m_mc)
    _m_mc.run()
except Exception as _e:
    logging.warning('mcp_server_credential migration on boot failed: %s', _e)

# 内置技能种子(仓库 skills/ → 全局技能,只插缺不覆盖):部署拉代码重启即自带
try:
    from utils.global_skills import ensure_builtin_skills
    _builtin = ensure_builtin_skills()
    if _builtin:
        logging.info('builtin skills installed: %s', ', '.join(_builtin))
except Exception as _e:
    logging.warning('builtin skills seed on boot failed: %s', _e)
app.register_blueprint(ai_skills_bp)
app.register_blueprint(ai_opencode_admin_bp)
app.register_blueprint(ai_scan_tasks_bp)
app.register_blueprint(ai_memory_internal_bp)
app.register_blueprint(ai_gate_internal_bp)
app.register_blueprint(ai_gate_policies_bp)
app.register_blueprint(ai_logs_bp)
app.register_blueprint(ai_subagent_internal_bp)
app.register_blueprint(ai_data_internal_bp)
app.register_blueprint(ai_dashboard_internal_bp)
app.register_blueprint(ai_automation_internal_bp)
app.register_blueprint(ai_admin_internal_bp)
app.register_blueprint(ai_orchestrations_bp)
app.register_blueprint(ai_approvals_bp)
app.register_blueprint(artifacts_bp)
app.register_blueprint(data_files_bp)
app.register_blueprint(roles_bp)
app.register_blueprint(workflows_bp)
app.register_blueprint(kefu_admin_bp)
app.register_blueprint(kefu_public_bp)
# 智能写作（suggest-editor）必须在 catch-all dynamic_bp 之前注册
# 第一方插件门（plugin-architecture spec §5）：必须在 register 之前挂——
# Flask 蓝图首次注册后 setup 锁定，之后再 before_request 会 AssertionError。
# smart-writing 禁用即全蓝图 41 端点 404 PLUGIN_DISABLED（gate 内含
# url_prefix 一致性启动校验）。
from utils.plugin_registry import gate_plugin  # noqa: E402
gate_plugin(suggest_editor_bp, 'smart-writing')
app.register_blueprint(suggest_editor_bp)
# 第一方插件管理 API（plugin-architecture spec §4）——同样先于 catch-all
app.register_blueprint(plugins_bp)
app.register_blueprint(dynamic_bp)

# Start backup scheduler (only in the reloader child process to avoid double-start).
# Also skip background workers when pytest is driving the process — otherwise the
# batch worker steals pending rows the route tests just inserted.
_RUNNING_UNDER_PYTEST = 'pytest' in sys.modules
if (not FLASK_DEBUG or os.environ.get('WERKZEUG_RUN_MAIN') == 'true') \
        and not _RUNNING_UNDER_PYTEST:
    from utils.backup import start_backup_scheduler
    start_backup_scheduler(app)

    # Start dependency validation scheduler
    from utils.dependency_scheduler import start_dependency_scheduler
    start_dependency_scheduler(app)

    # Start in-process batch worker (drives child sessions via OpenCode HTTP API)
    from utils.batch_engine import get_worker
    get_worker().start()

    # Start scheduled AI row-processor scheduler
    from utils.ai_scan_scheduler import start_scan_scheduler
    start_scan_scheduler(app)

    # 外部 MCP 请求头凭据的定时兜底（每分钟 tick + scheduler 租约，多实例只跑一份）
    from utils.mcp_credential_scheduler import start_mcp_credential_scheduler
    start_mcp_credential_scheduler(app)

    # Start statusBadge timeout fallback scheduler
    from utils.status_badge_timeout_scheduler import start_status_badge_timeout_scheduler
    start_status_badge_timeout_scheduler(app)

    # Start field-index build/drop worker (async CREATE/DROP INDEX CONCURRENTLY)
    from utils.field_index_scheduler import start_field_index_scheduler
    start_field_index_scheduler(app)

    # OpenCode serve 崩溃看门狗（连续不可达自动拉起；多进程租约互斥）
    try:
        from utils.oc_watchdog import start as _start_oc_watchdog
        _start_oc_watchdog(app)
    except Exception as _e5:
        logging.warning('oc-watchdog start failed: %s', _e5)

    # Start ETL background scheduler (async run of large imports, see utils/etl_scheduler.py)
    from utils.etl_scheduler import start_etl_scheduler
    start_etl_scheduler(app)

    # 服务端大文件导入 worker（设置中心「大文件导入」，见 utils/import_worker.py）
    from utils.import_worker import start_import_worker
    start_import_worker(app)

    # P1：outbox 投递器（持 delivery 租约；AI_DELIVERY_OUTBOX_ENABLED=0 时回退
    # 旧直接 POST 回调路径，见 utils/delivery_outbox.py）
    from utils.delivery_outbox import start_delivery_loop
    start_delivery_loop()

    # P2：编排调度器（持 scheduler 租约：DAG 推进 + 审批超时）
    from utils.orchestration_engine import start_scheduler
    start_scheduler()

# F12（ai-harness-p0 spec §9）：审计 retention 任务此前注册了两次（SkillOpt
# 启动块内一个 scheduler + 下面 _start_audit_retention_job 又一个 scheduler），
# replace_existing 只在同一 scheduler 内去重，两个实例互不可见——apply_retention
# 每天 03:17 跑两遍。只保留 SkillOpt 块内那一处注册，这里不再重复建。

if __name__ == '__main__':
    # threaded=True: serve requests concurrently (one thread per request) so a
    # slow outbound call (AI query, webhook, ETL) no longer blocks the whole
    # backend. The DB layer already uses a thread-safe ThreadedConnectionPool.
    app.run(host='0.0.0.0', port=FLASK_PORT, debug=FLASK_DEBUG, threaded=True,
            exclude_patterns=['*/backups/*'])
