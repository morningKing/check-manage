"""服务端大文件导入表（2026-11-29）。

幂等：DDL 全为 IF NOT EXISTS，重复执行无副作用。真正的定义在
`db_schema/import_jobs.py`（主 init_db 与测试库迁移共用同一份常量）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import get_db  # noqa: E402
from db_schema.import_jobs import IMPORT_JOBS_DDL  # noqa: E402


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(IMPORT_JOBS_DDL)
        conn.commit()


if __name__ == '__main__':
    run()
