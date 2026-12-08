"""记忆后端双轨分发器（2026-11-29，照抄 utils/runtime/registry.py 的工厂纪律）。

ai_settings.memory_backend（'mem0'|'local'，DB 管理页切换）决定记忆操作落哪套
后端。fail-closed 原则：DB 异常/非法值一律回落 'mem0'（存量行为逐字节等价），
与 config.MEMORY_BACKEND（env 兜底默认）双保险。

- mem0 → utils/memory.py（语义记忆，依赖 AI 端点；不可用时返回空/False）
- local → utils/memory_local.py（轻量本地关键词记忆，零外部依赖）

两后端契约严格对齐（同形返回、fail-open），调用方零感知；render_memory_block
仍从 utils.memory 导出（后端无关的输出格式）。本文件刻意不做重试/回落——
切换是管理员的显式动作（见 AiMemoryAdmin.vue），静默回落会掩盖配置错误。
"""
import logging

logger = logging.getLogger(__name__)

_KINDS = ('mem0', 'local')


def _sanitize(kind) -> str:
    return kind if kind in _KINDS else 'mem0'


def active_backend() -> str:
    """当前生效的记忆后端。DB 读取失败/值非法 → env 默认兜底 → 'mem0'。"""
    try:
        from ai.sessions.ai_query import get_ai_settings
        cfg = get_ai_settings()
        return _sanitize((cfg.get('memoryBackend') or '').strip().lower())
    except Exception as e:  # noqa: BLE001
        logger.warning('memory_backend lookup failed, fallback to env: %s', e)
        try:
            from config import MEMORY_BACKEND
            return MEMORY_BACKEND if MEMORY_BACKEND in _KINDS else 'mem0'
        except Exception:  # noqa: BLE001
            return 'mem0'


def _local():
    from ai.sessions import memory_local
    return memory_local


def search_memory(user_id, query, limit=5):
    if active_backend() == 'local':
        return _local().search_memory(user_id, query, limit)
    from ai.sessions.memory import search_memory as _mem0_search
    return _mem0_search(user_id, query, limit)


def add_memory(user_id, messages, source='conversation'):
    if active_backend() == 'local':
        return _local().add_memory(user_id, messages, source=source)
    from ai.sessions.memory import add_memory as _mem0_add
    return _mem0_add(user_id, messages, source=source)


def add_memory_text(user_id, text, infer=True, source='manual') -> bool:
    if active_backend() == 'local':
        # local 无 LLM：infer 语义上恒为 verbatim（后端注释口径）
        return _local().add_memory_text(user_id, text, source=source)
    from ai.sessions.memory import add_memory_text as _mem0_add_text
    return _mem0_add_text(user_id, text, infer=infer, source=source)


def list_memories(user_id):
    if active_backend() == 'local':
        return _local().list_memories(user_id)
    from ai.sessions.memory import list_memories as _mem0_list
    return _mem0_list(user_id)


def delete_memory(memory_id):
    if active_backend() == 'local':
        return _local().delete_memory(memory_id)
    from ai.sessions.memory import delete_memory as _mem0_delete
    return _mem0_delete(memory_id)


def extract_from_turn(session_id, state, _sync=False):
    if active_backend() == 'local':
        return _local().extract_from_turn(session_id, state, _sync=_sync)
    from ai.sessions.memory import extract_from_turn as _mem0_extract
    return _mem0_extract(session_id, state, _sync=_sync)


def backend_status() -> dict:
    """管理面状态：当前后端 + 两套各自的就绪态（mem0 懒初始化探测，local 恒可用）。"""
    backend = active_backend()
    mem0_ready = None
    if backend == 'mem0':
        from ai.sessions.memory import get_memory
        mem0_ready = get_memory() is not None
    local = _local().status()
    return {'backend': backend, 'mem0Ready': mem0_ready, 'local': local}


def unavailable_reason() -> str | None:
    """当前后端不可用时返回用户可读原因；local 恒可用（零外部依赖）返回 None。
    管理面/自助路由的 409 MEMORY_UNAVAILABLE 判定统一走这里。"""
    if active_backend() == 'local':
        return None
    from ai.sessions.memory import get_memory
    if get_memory() is None:
        return '记忆功能未配置（缺少 API Key 或未启用底层）'
    return None


def reset_all():
    """配置保存后重置：mem0 单例丢弃重建；local 无进程态（PG 直读）无需处理。"""
    from ai.sessions.memory import reset_memory_singleton
    reset_memory_singleton()
