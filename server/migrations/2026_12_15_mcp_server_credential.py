# -*- coding: utf-8 -*-
"""外部 MCP 服务的请求头凭据托管配置（2026-12-15）。

ai_mcp_servers.credential 记录：哪个请求头是会过期的凭据、新值怎么取（刷新脚本）、
何时自动刷新，以及平台维护的运行态（版本 / 上次刷新时间）。空对象 = 未启用。
init_db 的 dated migrations 扫描与 app.py 启动注册共用本文件的 run()，幂等可重跑。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import get_db  # noqa: E402


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "ALTER TABLE ai_mcp_servers "
            "ADD COLUMN IF NOT EXISTS credential JSONB NOT NULL DEFAULT '{}'::jsonb")
        conn.commit()


if __name__ == '__main__':
    run()
