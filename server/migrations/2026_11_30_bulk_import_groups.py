"""多页导入组表（2026-11-30，M2）。

在 M1 的 import_jobs 上增加 group_id/group_seq 与 import_groups 表；DDL 与
主 init_db 共用 db_schema/import_jobs.py 的同一份常量。幂等。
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
