"""由 init_db.py 拆出（2026-09-30 按功能领域重组）。只含 DDL 常量，init_db 汇总执行。"""

from db_schema.core import DDL
from db_schema.data_files import DATA_FILES_DDL
from db_schema.ai_prompt_templates import AI_CHAT_PROMPT_TEMPLATES_DDL
from db_schema.ai_batches import AI_CHAT_BATCHES_DDL, AI_CHAT_SESSIONS_BATCH_COLUMNS_DDL
from db_schema.ai_scan import AI_SCAN_TASKS_DDL
from db_schema.ai_memory import AI_LOCAL_MEMORIES_DDL
from db_schema.global_skills import GLOBAL_SKILLS_DDL
from db_schema.rbac import RBAC_DDL
from db_schema.import_jobs import IMPORT_JOBS_DDL
