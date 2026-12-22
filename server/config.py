import os
from pathlib import Path

from dotenv import load_dotenv

from utils import opencode_launch

# Load the per-deployment .env that sits next to this file (i.e. `server/.env`).
# `override=False` keeps real environment variables (set by the shell, CI, or
# docker-compose) winning over file contents — useful so prod can layer secrets
# on top of the dev-friendly defaults checked into .env.example.
load_dotenv(dotenv_path=Path(__file__).resolve().parent / '.env', override=False)


def _to_bool(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _to_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _split_csv(value):
    if not value:
        return []
    return [item.strip() for item in str(value).split(',') if item.strip()]


DB_CONFIG = {
    'host': os.getenv('DB_HOST', 'localhost'),
    'dbname': os.getenv('DB_NAME', 'casemanage'),
    'user': os.getenv('DB_USER', 'postgres'),
    'password': os.getenv('DB_PASSWORD', 'jay123'),
    'port': _to_int(os.getenv('DB_PORT'), 5432),
}

FLASK_PORT = _to_int(os.getenv('FLASK_PORT'), 3002)
FLASK_DEBUG = _to_bool(os.getenv('FLASK_DEBUG'), False)  # Disabled for now to fix module loading issue

# --- JWT 签名密钥 ------------------------------------------------------------
# HS256 的密钥长度有硬性下界：PyJWT 自 2.10 起按 RFC 7518 §3.2 拒绝短于摘要长度
# （SHA256 = 32 字节）的密钥。requirements.txt 写的是 `PyJWT>=2.8.0` 且无上界，
# 所以同一份代码在旧环境能跑、在新装环境登录即炸，报一句
# "The HMAC key is 18 bytes long..." —— 与真实问题毫不相干的密码学细节。
#
# 旧默认值 'dev-only-change-me' 正好 18 字节，两个毛病叠在一起：
#   1. 新版 PyJWT 下直接不可用；
#   2. 更要命的是，它是**仓库里公开可见的常量**。任何未设 JWT_SECRET 的部署，
#      都在用一把人人可读的钥匙签发身份令牌 —— 谁都能伪造管理员 token。
# 所以这里不能只是"把默认值改长"了事：默认值仅供本地开发，且必须让"正在用默认值"
# 这件事在启动时可被察觉（见 app.py 的启动告警）。
_JWT_MIN_BYTES = 32
_JWT_DEV_DEFAULT = 'dev-only-insecure-jwt-secret-do-not-use-in-production'

_jwt_secret_env = (os.getenv('JWT_SECRET') or '').strip()
JWT_SECRET_IS_DEFAULT = not _jwt_secret_env

if _jwt_secret_env and len(_jwt_secret_env.encode('utf-8')) < _JWT_MIN_BYTES:
    # 显式配了但太短：**启动期**就失败，别拖到第一次登录才炸一句看不懂的话。
    raise RuntimeError(
        f'JWT_SECRET 太短：当前 {len(_jwt_secret_env.encode("utf-8"))} 字节，'
        f'HS256 要求至少 {_JWT_MIN_BYTES} 字节（RFC 7518 §3.2）。\n'
        f'生成一个：python -c "import secrets;print(secrets.token_urlsafe(48))"\n'
        f'然后写进 server/.env 的 JWT_SECRET=。\n'
        f'注意：更换密钥会使所有已签发的登录令牌失效，用户需要重新登录。'
    )

JWT_SECRET = _jwt_secret_env or _JWT_DEV_DEFAULT
JWT_EXPIRY_HOURS = _to_int(os.getenv('JWT_EXPIRY_HOURS'), 24)

CORS_ALLOWED_ORIGINS = _split_csv(os.getenv('CORS_ALLOWED_ORIGINS', ''))
OPEN_API_BRANCH = os.getenv('OPEN_API_BRANCH', 'main').strip() or 'main'

# AI chat / Agent integration
# Workspace root lives OUTSIDE the repo on purpose: OpenCode's built-in file
# tools (read/glob/bash) run from the server's launch cwd (the repo root), so
# keeping session workspaces outside that tree stops the agent from globbing
# into other sessions' uploads. Agents reach uploads only via the read_upload
# MCP tool (session-scoped) or server-side inlining. Override with AI_WORKSPACE_ROOT.
AI_WORKSPACE_ROOT     = os.getenv(
    'AI_WORKSPACE_ROOT',
    os.path.join(os.path.expanduser('~'), '.check-manage', 'ai-workspaces'),
)
OPENCODE_PORT         = opencode_launch.serve_port()
OPENCODE_BASE_URL     = opencode_launch.effective_base_url()
MCP_SERVER_URL        = os.getenv('MCP_SERVER_URL',    'http://127.0.0.1:3003')
AI_SESSION_TTL_HOURS  = _to_int(os.getenv('AI_SESSION_TTL_HOURS'), 24)
# 历史会话自动归档：非置顶会话超过该天数未使用，即归入侧栏「历史会话」系统
# 折叠区（按 last_active_at 动态判定，不写库；重新打开会刷新活跃时间自动回到
# 常用列表）。0/负值视为关闭（换算成约 100 年的超长阈值）。
AI_SESSION_HISTORY_IDLE_DAYS = _to_int(
    os.getenv('AI_SESSION_HISTORY_IDLE_DAYS'), 7)
# MCP token 有效期（小时）——独立于 AI_SESSION_TTL_HOURS：后者 0 的语义是
# 「会话/工作区永不回收」（编排回收器按 <=0 跳过），但对 token 却是
# 「签发即过期」——2026-10-27 生产实锤：TTL=0 时批子会话的平台 MCP 工具
# 整体 401（token 签出即失效，无人值守无续租可救）。0/负值钳制回默认，
# 两条语义从此解耦。
_MCP_TOKEN_TTL_RAW = _to_int(os.getenv('AI_MCP_TOKEN_TTL_HOURS'), 24)
AI_MCP_TOKEN_TTL_HOURS = _MCP_TOKEN_TTL_RAW if _MCP_TOKEN_TTL_RAW > 0 else 24
# P0 §10.3 执行所有权严格模式的降级开关（默认开启严格模式）：
# 设为 0/False 时，非终态批子会话的普通发送不再被 409 拒绝（渐进迁移用）。
AI_BATCH_STRICT_OWNERSHIP = (os.getenv('AI_BATCH_STRICT_OWNERSHIP', '1')
                            or '1').strip() not in ('0', 'false', 'no')
# 工作区配额（MB）：0 = 不启用（默认）。**单会话口径**——限制单个会话
# 工作区的大小，在 worker 回合收口刷新用量时判定（超限告警，不硬中断）；
# 不影响新会话创建（2026-09-27/28：用户合计口径曾在生产阻断全部新任务，
# 且 rglob 遍历在请求路径内造成分钟级阻塞——均已移除）。
AI_WORKSPACE_QUOTA_MB = _to_int(os.getenv('AI_WORKSPACE_QUOTA_MB'), 0)
# P1 §9.3：终态批次工作区保留天数（scheduler 每日回收）；ai_batch_events 保留天数
AI_WORKSPACE_RETENTION_DAYS = _to_int(os.getenv('AI_WORKSPACE_RETENTION_DAYS'), 30)
AI_BATCH_EVENT_RETENTION_DAYS = _to_int(os.getenv('AI_BATCH_EVENT_RETENTION_DAYS'), 180)
# 后台子代理（OpenCode 1.19.3 实验能力）：task(background=true) + task_id 追加。
# 全局部署级开关，默认关闭。关闭时批任务完成判定/abort/对账走原路径，行为与
# 历史版本一致；开启后仅对真的出现 background task part 的批 child 启用完成门
# （未使用 background 的 child 只多一次内存标记扫描，不新增 REST 调用）。
AI_BACKGROUND_SUBAGENTS = _to_bool(os.getenv('AI_BACKGROUND_SUBAGENTS'), False)
# 后台 job 总等待上限（秒）：超时 abort 父会话 + pending 子会话，走可重试失败。
AI_BATCH_BACKGROUND_WAIT_SEC = max(
    1, _to_int(os.getenv('AI_BATCH_BACKGROUND_WAIT_SEC'), 900))
# 对账器判定「后台 job 已丢失」的无进展窗口（秒）。
AI_BATCH_BACKGROUND_LOST_SEC = max(
    1, _to_int(os.getenv('AI_BATCH_BACKGROUND_LOST_SEC'), 300))
# Long-turn in-app notification (F9): when an interactive agent turn runs at
# least this many seconds, the session owner gets a notification-center entry
# on completion (even if the tab was closed). 0 disables.
AI_CHAT_NOTIFY_MIN_SECONDS = _to_int(os.getenv('AI_CHAT_NOTIFY_MIN_SECONDS'), 30)
# undo/redo 文件还原的快照时效上限（天）：OC 快照对象 gc --prune=7.days，
# 更早轮次的文件还原不可靠 → 撤销自动降级 rebuild（undo-redo spec E10）。
AI_UNDO_FILE_SNAPSHOT_MAX_AGE_DAYS = _to_int(
    os.getenv('AI_UNDO_FILE_SNAPSHOT_MAX_AGE_DAYS'), 7)
# Default OpenCode model id, "<providerID>/<modelID>". Used by:
#   - single chat: when the user picks "default" (or doesn't pick anything)
#     in the composer's model dropdown,
#   - batch tasks: always (per spec, batch doesn't expose a per-task picker).
# Leave empty (the default) to let OpenCode pick from the first connected
# provider's default model — that lets the deployment swap providers without
# editing this file. Override via OPENCODE_MODEL env var or `server/.env`.
OPENCODE_MODEL        = os.getenv('OPENCODE_MODEL', '').strip()

# OpenCode global runtime management (admin「OpenCode 运行时」page).
# GLOBAL_DIR is where `opencode serve` loads global `skill/<name>/SKILL.md` and
# `agent/<name>.md` from (verified v1.15.1: `~/.config/opencode` even on
# Windows — NOT `~/.opencode`). Config is loaded ONCE at serve startup and
# never hot-reloaded (verified: file writes and PATCH /global/config are both
# invisible to a running serve), so every change needs a serve restart to take
# effect. The serve command itself lives in utils/opencode_launch.py — one
# source shared with proxy.py's managed startup (OPENCODE_BIN /
# OPENCODE_SERVE_CMD / OPENCODE_SERVE_CWD / OPENCODE_AUTOSTART in server/.env).
# RESTART_POLICY=auto makes every admin save immediately restart serve
# (interrupts running turns); manual (default) only marks entries "pending
# restart" and the admin restarts explicitly.
OPENCODE_GLOBAL_DIR    = os.getenv('OPENCODE_GLOBAL_DIR', '').strip() or os.path.join(
    os.path.expanduser('~'), '.config', 'opencode')
OPENCODE_RESTART_POLICY = os.getenv('OPENCODE_RESTART_POLICY', 'manual').strip().lower()
# Health probe window after a restart before we give up reporting failure.
OPENCODE_RESTART_TIMEOUT_SEC = _to_int(os.getenv('OPENCODE_RESTART_TIMEOUT_SEC'), 60)

# ---- OpenCode 2.x 双栈（OC2 适配阶段一）----
# V2 serve 独立落位：独立端口 + 独立数据根，与 V1 栈并存互不感知。
# 会话经 ai_chat_sessions.oc_runtime 绑定栈（默认 'v1'，路由 fail-closed 回 V1）。
OPENCODE2_BASE_URL = os.getenv('OPENCODE2_BASE_URL', 'http://127.0.0.1:4196')
# V2 全局数据根（XDG 家目录父级）：V2 没有 OPENCODE_GLOBAL_DIR，serve 启动时
# 由 opencode_launch 展开为 XDG_CONFIG/DATA/STATE/CACHE_HOME 四件套整组钉死；
# 只设 config 一项会让 data/state 落到用户家目录默认位置（与手工安装冲突）。
OPENCODE2_XDG_ROOT = os.getenv('OPENCODE2_XDG_ROOT', '').strip()
# 新会话默认落哪套栈：'v1'（默认，行为不变）| 'v2'（灰度开关入口）。
AI_OC_RUNTIME_DEFAULT = (os.getenv('AI_OC_RUNTIME_DEFAULT', 'v1').strip().lower()
                         or 'v1')
if AI_OC_RUNTIME_DEFAULT not in ('v1', 'v2'):
    AI_OC_RUNTIME_DEFAULT = 'v1'

# 记忆后端双轨并行（2026-11-29）：'mem0'=mem0 语义记忆（依赖 AI 端点的
# chat/completions + embeddings），'local'=轻量本地关键词记忆（零外部依赖）。
# 仅作 DB（ai_settings.memory_backend）读取失败时的兜底默认——实际生效值以
# 管理页「记忆管理」的 DB 设置为准；非法值由 utils/memory_registry 钳回 mem0。
MEMORY_BACKEND = os.getenv('MEMORY_BACKEND', 'mem0').strip().lower()
if MEMORY_BACKEND not in ('mem0', 'local'):
    MEMORY_BACKEND = 'mem0'


def background_subagents_active() -> bool:
    """平台是否启用后台子代理能力（单一判据）。

    两个入口都认：平台的 ``AI_BACKGROUND_SUBAGENTS``，以及 OpenCode 自身的
    ``OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS``（压测/排障时可能只设了
    后者）。如果只开 OC 门、平台门没开，就会出现「OC 允许 background，但批
    完成判定不认识后台 job」的错位；合并判据避免这种半开状态。
    """
    return bool(AI_BACKGROUND_SUBAGENTS) or _to_bool(
        os.getenv('OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS'), False)


def get_default_chat_model() -> str:
    """Get the default chat model, preferring the database setting over env var.

    Reads from ai_settings.default_chat_model first; falls back to OPENCODE_MODEL
    env var. Returns empty string if neither is set (lets OpenCode pick its default).
    """
    try:
        from db import get_db
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT default_chat_model FROM ai_settings WHERE id = 1")
            row = cur.fetchone()
            if row and row[0]:
                return row[0].strip()
    except Exception:
        pass
    return OPENCODE_MODEL


# Data-page file/image field storage. Files live OUTSIDE the repo (same
# reasoning as ai-workspaces: keeps user-uploaded blobs out of OpenCode's
# file-tool reach and out of git). Override via DATA_FILES_ROOT.
DATA_FILES_ROOT       = os.getenv(
    'DATA_FILES_ROOT',
    os.path.join(os.path.expanduser('~'), '.check-manage', 'data-files'),
)
DATA_FILE_MAX_MB      = _to_int(os.getenv('DATA_FILE_MAX_MB'), 50)

# Shared secret for the MCP server -> Flask internal memory endpoints.
# Empty (default) disables the internal endpoints (returns 403).
MCP_INTERNAL_TOKEN = os.getenv('MCP_INTERNAL_TOKEN', '')

# 智能写作（suggest-editor）：Node 侧 agent 工作区与词表的磁盘根目录。
# 必须与 suggest-editor-server 启动时的 DATA_DIR 一致（默认即其 .data 目录），
# 删除文档时 Flask 用它清理该文档的 agent 工作区（正文/建议本体在数据库）。
SE_DATA_DIR = os.getenv(
    'SE_DATA_DIR',
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 'suggest-editor-server', '.data'),
)
