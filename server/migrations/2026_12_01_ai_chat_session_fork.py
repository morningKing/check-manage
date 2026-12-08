# -*- coding: utf-8 -*-
"""AI 会话分叉（2026-12-01 fork design §2.1）。

一张表同时承载「异步分叉作业状态」与「会话血缘」：
- status='running' 的作业由后台线程推进，路由返回 202 + jobId，前端轮询；
- status='done' 后 new_session_id 回填，会话列表 LEFT JOIN 出
  parentSessionId/parentTitle/forkedFromMessageId；
- uq_forks_running 部分唯一索引保证同一源会话并发分叉只有一个（跨进程）；
- source 删除时作业行随会话级联删除；fork 出的会话删除不删血缘行
  （new_session_id 无 FK，JOIN 不到即不展示）。

幂等可重跑（init_db 全量扫描 + app.py 启动钩子双注册）。
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_db


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_chat_session_forks (
                id                     VARCHAR(100) PRIMARY KEY,
                source_session_id      VARCHAR(100) NOT NULL
                                       REFERENCES ai_chat_sessions(id) ON DELETE CASCADE,
                user_id                VARCHAR(100) NOT NULL,
                forked_from_message_id VARCHAR(100),
                fork_seq               BIGINT,
                mode                   VARCHAR(20),
                copy_workspace         BOOLEAN NOT NULL DEFAULT TRUE,
                status                 VARCHAR(20) NOT NULL DEFAULT 'running'
                                       CHECK (status IN ('running','done','failed')),
                phase                  VARCHAR(20),
                new_session_id         VARCHAR(100),
                error_code             VARCHAR(50),
                error_message          TEXT,
                created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                completed_at           TIMESTAMPTZ
            )""")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_forks_source "
            "ON ai_chat_session_forks(source_session_id, created_at DESC)")
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_forks_new_session "
            "ON ai_chat_session_forks(new_session_id) "
            "WHERE new_session_id IS NOT NULL")
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_forks_running "
            "ON ai_chat_session_forks(source_session_id) "
            "WHERE status = 'running'")
        conn.commit()
    print("ai_chat_session_forks ready "
          "(fork jobs + lineage; running/new_session unique indexes).")


if __name__ == '__main__':
    run()
