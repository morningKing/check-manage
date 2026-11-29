"""轻量本地记忆表（记忆双轨并行的 'local' 后端存储，2026-11-29）。

与 mem0 的 chroma 目录互不相干：mem0 向量存 ~/.check-manage/mem0，本表存
verbatim 关键词记忆（零外部依赖，生产 AI 端点不可用时可用）。归属按 user_id，
检索关键词命中计分 + recency 排序，见 utils/memory_local.py。
"""

AI_LOCAL_MEMORIES_DDL = """
CREATE TABLE IF NOT EXISTS ai_local_memories (
    id          VARCHAR(24) PRIMARY KEY,
    user_id     VARCHAR(64) NOT NULL,
    content     TEXT NOT NULL,
    source      VARCHAR(16) NOT NULL DEFAULT 'manual',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    hit_count   INTEGER NOT NULL DEFAULT 0,
    last_hit_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_local_memories_user
    ON ai_local_memories (user_id, updated_at DESC);
"""
