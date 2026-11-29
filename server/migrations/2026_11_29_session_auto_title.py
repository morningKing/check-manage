"""回填普通会话标题（2026-11-29）：标题仍是默认「新会话」的交互会话，
取首条用户消息文本作为标题（单行化、截断 500，与 send_message 的自动命名
同一口径）。

- 只处理普通会话（batch_id/scan_task_id 为空、kind=chat）；用户已改过标题
  （title 非默认）的会话不动。
- 幂等：重复执行时已回填的行不再命中 title 默认值条件。
- 首次之后的新会话由 send_message 在首条消息落库时即时命名，无需依赖本迁移。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import get_db  # noqa: E402


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            WITH first_user AS (
                SELECT DISTINCT ON (m.session_id)
                       m.session_id,
                       (SELECT string_agg(part->>'text', ' ')
                        FROM jsonb_array_elements(m.content) part
                        WHERE part->>'type' = 'text'
                          AND COALESCE(part->>'text', '') <> '') AS text
                FROM ai_chat_messages m
                WHERE m.role = 'user'
                ORDER BY m.session_id, m.created_at ASC NULLS LAST, m.seq ASC
            )
            UPDATE ai_chat_sessions s
            SET title = left(regexp_replace(btrim(f.text), '\\s+', ' ', 'g'), 500)
            FROM first_user f
            WHERE s.id = f.session_id
              AND s.batch_id IS NULL
              AND s.scan_task_id IS NULL
              AND COALESCE(s.kind, 'chat') = 'chat'
              AND (s.title IS NULL OR btrim(s.title) = '' OR s.title = '新会话')
              AND f.text IS NOT NULL AND btrim(f.text) <> ''
            """
        )
        conn.commit()


if __name__ == '__main__':
    run()
