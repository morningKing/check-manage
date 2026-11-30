"""服务端大文件导入（设置中心「大文件导入」）的幂等 DDL。

单独成模块而不是塞进 core.DDL：测试库引导只重跑 `migrations/` 下的幂等迁移，
不会重跑主 DDL；两边共用这一份常量，避免"新表只在全新库里存在"的经典漂移。
"""

IMPORT_JOBS_DDL = """
-- ==================== 服务端大文件导入（admin.bulk_import） ====================
-- 与现有「浏览器解析 + batch-create」导入链路完全独立：本套表只服务于设置中心
-- 「大文件导入」页，旧链路不读不写（唯一交叉点是任务完成后向 import_runs 追加
-- 一条汇总行，让旧「导入历史」弹窗也能看到结果）。

CREATE TABLE IF NOT EXISTS import_jobs (
    id                  VARCHAR(100) PRIMARY KEY,
    page_id             VARCHAR(100) NOT NULL,
    collection          VARCHAR(200) NOT NULL,
    branch_id           VARCHAR(100) NOT NULL DEFAULT 'main',
    -- uploading → pending → parsing → importing → finalizing
    --   → completed | partial | failed | cancelled
    status              VARCHAR(20)  NOT NULL DEFAULT 'uploading',
    options             JSONB NOT NULL DEFAULT '{}'::jsonb,
    total_files         INTEGER NOT NULL DEFAULT 0,
    total_rows          INTEGER NOT NULL DEFAULT 0,
    parsed_rows         INTEGER NOT NULL DEFAULT 0,
    imported_rows       INTEGER NOT NULL DEFAULT 0,
    created_count       INTEGER NOT NULL DEFAULT 0,
    updated_count       INTEGER NOT NULL DEFAULT 0,
    failed_count        INTEGER NOT NULL DEFAULT 0,
    error               TEXT,
    cancel_requested    BOOLEAN NOT NULL DEFAULT FALSE,
    import_run_id       VARCHAR(100),
    created_by          VARCHAR(100),
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    started_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_import_jobs_status ON import_jobs(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_import_jobs_created ON import_jobs(created_at DESC);
-- 活动任务 = 对该 collection 的写锁。写入口的检查走这条部分索引，命中即 423。
CREATE INDEX IF NOT EXISTS idx_import_jobs_active
    ON import_jobs(collection)
    WHERE status IN ('parsing', 'importing', 'finalizing');

CREATE TABLE IF NOT EXISTS import_job_files (
    id              VARCHAR(100) PRIMARY KEY,
    job_id          VARCHAR(100) NOT NULL REFERENCES import_jobs(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    file_name       VARCHAR(500) NOT NULL,
    stored_path     TEXT NOT NULL,
    file_bytes      BIGINT NOT NULL DEFAULT 0,
    chunks_total    INTEGER NOT NULL DEFAULT 0,
    -- uploading → ready → parsing → parsed → failed
    status          VARCHAR(20) NOT NULL DEFAULT 'uploading',
    total_rows      INTEGER NOT NULL DEFAULT 0,
    imported_rows   INTEGER NOT NULL DEFAULT 0,
    created_count   INTEGER NOT NULL DEFAULT 0,
    updated_count   INTEGER NOT NULL DEFAULT 0,
    failed_count    INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_import_job_files_job ON import_job_files(job_id, seq);

-- 解析产物 + 行级状态：断点续跑的锚点，也是「服务端重试失败行」的数据源。
-- UNLOGGED：大批量写入不需要 WAL，崩溃丢失可接受（文件还在，重解析即可）。
CREATE UNLOGGED TABLE IF NOT EXISTS import_job_rows (
    job_id      VARCHAR(100) NOT NULL,
    file_id     VARCHAR(100) NOT NULL,
    seq         INTEGER NOT NULL,
    record_id   VARCHAR(200) NOT NULL,
    payload     JSONB NOT NULL,
    -- raw → imported | failed
    status      VARCHAR(20) NOT NULL DEFAULT 'raw',
    error       TEXT,
    PRIMARY KEY (job_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_import_job_rows_status
    ON import_job_rows(job_id, status, seq);

-- ==================== 多页导入组（M2） ====================
-- 一个组 = 一次「多页导入」：每个目标数据页一个普通 import_jobs 子任务
-- （group_id 指向本表），worker 按 reference/quoteSelect 拓扑序依次执行。
-- 这样单页导入的全部机制（分片、staging、依赖解析、写锁、续跑）原样复用，
-- 组只负责排序、聚合状态与取消传播。

CREATE TABLE IF NOT EXISTS import_groups (
    id                  VARCHAR(100) PRIMARY KEY,
    -- uploading → pending → running → completed | partial | failed | cancelled
    status              VARCHAR(20) NOT NULL DEFAULT 'uploading',
    total_jobs          INTEGER NOT NULL DEFAULT 0,
    done_jobs           INTEGER NOT NULL DEFAULT 0,
    cancel_requested    BOOLEAN NOT NULL DEFAULT FALSE,
    error               TEXT,
    created_by          VARCHAR(100),
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    started_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_import_groups_status
    ON import_groups(status, created_at DESC);

ALTER TABLE import_jobs ADD COLUMN IF NOT EXISTS group_id VARCHAR(100)
    REFERENCES import_groups(id) ON DELETE CASCADE;
ALTER TABLE import_jobs ADD COLUMN IF NOT EXISTS group_seq INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_import_jobs_group ON import_jobs(group_id, group_seq);
"""
