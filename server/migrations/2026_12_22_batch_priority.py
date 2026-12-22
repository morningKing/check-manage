# -*- coding: utf-8 -*-
"""幂等迁移：批任务优先级——ai_chat_batches 增加 priority 列。

数值越大越优先（默认 0）；同优先级按 created_at / batch_seq 先进先出。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from db import get_db


def run():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "ALTER TABLE ai_chat_batches "
            "ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    print("batch priority migration ready.")


if __name__ == "__main__":
    run()
