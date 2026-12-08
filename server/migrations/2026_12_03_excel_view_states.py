# -*- coding: utf-8 -*-
"""数据页 Excel 视图的按用户格式状态表（2026-12-03）。

只存客户端提取的「格式叠加层」（单元格样式/列宽行高/冻结/合并/筛选），
不存数据值——进入视图时用最新数据重建 workbook 再叠加格式，避免旧快照
把数据值一起带旧。init_db 的 dated migrations 扫描与 app.py 启动注册
共用本文件的 run()，幂等可重跑。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import get_db  # noqa: E402


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS excel_view_states (
                id              SERIAL PRIMARY KEY,
                user_id         VARCHAR(100) NOT NULL
                    REFERENCES users(id) ON DELETE CASCADE,
                collection_id   VARCHAR(100) NOT NULL,
                state           JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at      TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(user_id, collection_id)
            )
        """)
        cur.execute(
            'CREATE INDEX IF NOT EXISTS idx_excel_view_states_collection '
            'ON excel_view_states(collection_id)'
        )
        conn.commit()


if __name__ == '__main__':
    run()
