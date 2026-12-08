"""记忆后端双轨并行（2026-11-29）：
- ai_settings.memory_backend：'mem0'（语义记忆，依赖 AI 端点）| 'local'
  （轻量本地关键词记忆，零外部依赖）。管理页「记忆管理」切换。
- ai_local_memories：轻量本地记忆的 PG 存储（与 mem0 的 chroma 目录互不相干，
  两套数据各自保留、不迁移）。
幂等：重复执行无副作用（IF NOT EXISTS）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import get_db  # noqa: E402


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "ALTER TABLE ai_settings "
            "ADD COLUMN IF NOT EXISTS memory_backend VARCHAR(10) "
            "NOT NULL DEFAULT 'mem0'")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS ai_local_memories ("
            " id          VARCHAR(24) PRIMARY KEY,"
            " user_id     VARCHAR(64) NOT NULL,"
            " content     TEXT NOT NULL,"
            " source      VARCHAR(16) NOT NULL DEFAULT 'manual',"
            " created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
            " updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
            " hit_count   INTEGER NOT NULL DEFAULT 0,"
            " last_hit_at TIMESTAMPTZ)")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_local_memories_user "
            "ON ai_local_memories (user_id, updated_at DESC)")
        conn.commit()


if __name__ == '__main__':
    run()
