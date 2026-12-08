"""轻量本地记忆后端（记忆双轨并行的 'local' 实现，2026-11-29）。

零外部依赖的长期记忆：PG 表 ai_local_memories 存 verbatim 文本，检索用关键词
命中计分 + recency 排序——不调任何 AI 端点（mem0 需要 LLM 提炼 + embeddings，
生产网关缺 /embeddings 或拒 dimensions 参数时整体不可用，本模块即为此场景）。

契约与 utils/memory.py（mem0 侧）完全对齐，调用方经 utils/memory_registry
分发，感知不到后端差异：
- search/list 返回 mem0 同形 dict（{'id','memory',...}），render_memory_block
  与管理页表格直接消费；
- 全操作 try/except fail-open，失败返回空/False，聊天绝不因记忆层报错；
- 写入 = verbatim（本后端无 LLM，infer 语义上恒为原样保存）。
"""
import logging
import re
import secrets
import threading

from db import get_db

logger = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 2000
_MAX_SCAN_ROWS = 500          # 检索扫描上限（按 updated_at 取最近 N 条打分）

# 「记住」启发式：用户消息里显式让 AI 记住的内容整句捕获（纯规则，零 LLM）。
# 捕获段 = 关键词之后的整行（到换行为止），与说话人意图直接对应。
_REMEMBER_RE = re.compile(
    r'(?:请?记住|记一下|记着|别忘了|remember(?:\s+that)?)[：:]?\s*(.+)', re.IGNORECASE)

_lock = threading.Lock()


def _row_to_memory(r) -> dict:
    """行 → mem0 同形 dict（render_memory_block/管理页消费 'memory'/'id'）。"""
    return {
        'id': r[0],
        'memory': r[1],
        'source': r[2],
        'created_at': r[3].isoformat() if r[3] else None,
        'updated_at': r[4].isoformat() if r[4] else None,
        'hit_count': r[5],
    }


_COLS = "id, content, source, created_at, updated_at, hit_count"


def add_memory_text(user_id, text, infer=True, source='manual') -> bool:
    """原样写入一条记忆。本后端无 LLM，infer 恒为原样保存（参数仅为契约兼容）。"""
    if not user_id or not text or not text.strip():
        return False
    content = text.strip()[:MAX_CONTENT_CHARS]
    mid = 'mem_' + secrets.token_hex(8)
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO ai_local_memories (id, user_id, content, source) "
                "VALUES (%s, %s, %s, %s)",
                (mid, user_id, content, (source or 'manual')[:16]))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning('local memory add failed: %s', e)
        return False


def add_memory(user_id, messages, source='conversation'):
    """mem0 形态的多消息写入：取各消息 text 拼接为一条 verbatim 记忆。"""
    try:
        texts = []
        for m in (messages or []):
            if isinstance(m, dict) and m.get('content'):
                texts.append(str(m['content']).strip())
        joined = ' | '.join(t for t in texts if t)
        if joined:
            add_memory_text(user_id, joined[:MAX_CONTENT_CHARS], source=source)
    except Exception as e:  # noqa: BLE001
        logger.warning('local memory add(messages) failed: %s', e)


def _terms(query: str):
    """检索词：中英数字分段 + 整串兜底（短查询整串最准，长查询分段扩召回）。"""
    q = (query or '').strip().lower()
    if not q:
        return []
    parts = [p for p in re.split(r'[^\w\u4e00-\u9fff]+', q) if p]
    if q not in parts:
        parts.append(q)
    return parts[:8]


# 高频疑问/功能词 bigram：作为匹配桥毫无信息量，会把「今天天气怎么样」这类
# 日常问句误桥到无关记忆上，匹配前剔除。
_STOP_BIGRAMS = {
    '什么', '是什', '么样', '怎么', '如何', '为何', '为什', '可以', '能不', '不能',
    '我的', '你的', '他的', '她的', '一个', '这个', '那个', '一下', '现在', '就是',
    '还是', '不是', '没有', '知道', '告诉', '记得', '之前', '的话', '了吗', '了吧',
}


def _ngrams(text: str, n: int) -> set:
    """字符 n-gram 集合（去空白、小写）。中文无空格分词时，自然问句与记忆
    之间的语义共现靠 n-gram 重叠捕捉——纯子串匹配对付不了「我刚才说的口令
    是什么」vs「跨会话口令是PURPLE-42」这类换序/换措辞。"""
    t = re.sub(r'\s+', '', (text or '').lower())
    if len(t) < n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def search_memory(user_id, query, limit=5):
    """三档打分：整串命中(强) > 分段子串命中 > 字符 n-gram 重叠（自然问句兜底）。

    历史教训（2026-11-29）：只用分段子串匹配时，「我之前告诉过你一个口令是
    什么」对「跨会话口令是PURPLE-42，请确认」零命中——注入层长期静默失效，
    只因 agent 主动调 memory_search 工具才被掩盖。n-gram 重叠 ≥2 即计候选。"""
    if not user_id or not query or not query.strip():
        return []
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT {_COLS} FROM ai_local_memories WHERE user_id = %s "
                "ORDER BY updated_at DESC LIMIT %s",
                (user_id, _MAX_SCAN_ROWS))
            rows = cur.fetchall()
        terms = _terms(query)
        q_low = query.lower().strip()
        q2 = _ngrams(query, 2) - _STOP_BIGRAMS
        q3 = _ngrams(query, 3)
        scored = []
        for r in rows:
            content = (r[1] or '').lower()
            word = sum(1 for t in terms if t in content)
            full = 1 if q_low in content else 0
            shared = q2 & _ngrams(r[1], 2)
            shared3 = q3 & _ngrams(r[1], 3)
            if word or full or shared or shared3:
                scored.append((full * 100 + word * 10 + len(shared) + 2 * len(shared3), r))
        if not scored:
            return []
        scored.sort(key=lambda x: x[0], reverse=True)   # 稳定排序：同分保 recency
        top = scored[:max(1, limit)]
        hit_ids = [r[0] for _, r in top]
        _bump_hits(hit_ids)
        return [_row_to_memory(r) for _, r in top]
    except Exception as e:  # noqa: BLE001
        logger.warning('local memory search failed: %s', e)
        return []


def _bump_hits(ids):
    """命中计数（best-effort：失败不影响检索结果）。"""
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE ai_local_memories SET hit_count = hit_count + 1, "
                "last_hit_at = NOW() WHERE id = ANY(%s)", (ids,))
    except Exception as e:  # noqa: BLE001
        logger.debug('local memory hit bump failed: %s', e)


def list_memories(user_id):
    if not user_id:
        return []
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT {_COLS} FROM ai_local_memories WHERE user_id = %s "
                "ORDER BY updated_at DESC LIMIT 200",
                (user_id,))
            return [_row_to_memory(r) for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        logger.warning('local memory list failed: %s', e)
        return []


def delete_memory(memory_id):
    """按 id 删除。与 mem0 同语义（不做归属过滤）——用户/对外删除路由必须
    沿用现有 owned-guard（先 list_memories 建 id 集合再删）。"""
    if not memory_id:
        return
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM ai_local_memories WHERE id = %s", (memory_id,))
    except Exception as e:  # noqa: BLE001
        logger.warning('local memory delete failed: %s', e)


def status() -> dict:
    """管理面状态卡：本地后端恒可用（零外部依赖），报条数。"""
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM ai_local_memories")
            return {'ready': True, 'count': int(cur.fetchone()[0])}
    except Exception as e:  # noqa: BLE001
        logger.warning('local memory status failed: %s', e)
        return {'ready': False, 'count': 0}


def extract_from_turn(session_id, state, _sync=False):
    """回合收敛启发式捕获（local 后端的"自动提取"替代）：
    用户消息里显式说「记住：xxx / 请记住 xxx / remember: xxx」时，把该句
    存为 verbatim 记忆。纯规则零 LLM；仅真人交互会话（batch/scan 跳过，
    与 mem0 侧口径一致）；后台线程执行，绝不抛出。"""
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT user_id, batch_id, scan_task_id FROM ai_chat_sessions "
                        "WHERE id=%s", (session_id,))
            row = cur.fetchone()
        if not row:
            return
        user_id, batch_id, scan_task_id = row[0], row[1], row[2]
        if not user_id or batch_id or scan_task_id:
            return
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT content FROM ai_chat_messages WHERE session_id=%s "
                        "AND role='user' ORDER BY created_at DESC, id DESC LIMIT 1",
                        (session_id,))
            r = cur.fetchone()
        user_text = ''
        if r:
            from ai.sessions.memory import _extract_user_text
            user_text = _extract_user_text(r[0])
        captured = []
        for line in (user_text or '').splitlines():
            m = _REMEMBER_RE.search(line)
            if m:
                captured.append(m.group(1).strip())
        if not captured:
            return

        def _run():
            for c in captured[:5]:
                add_memory_text(user_id, c[:MAX_CONTENT_CHARS], source='heuristic')

        if _sync:
            _run()
        else:
            threading.Thread(target=_run, daemon=True).start()
    except Exception as e:  # noqa: BLE001
        logger.warning('local extract_from_turn failed: %s', e)
