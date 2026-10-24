-- 只保存共享下载任务与实际文件，不保存 Agent 会话和用户需求。
CREATE SCHEMA IF NOT EXISTS bookfinder;

CREATE TABLE IF NOT EXISTS bookfinder.file_assets (
    id uuid PRIMARY KEY,
    sha256 char(64) NOT NULL UNIQUE CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    size_bytes bigint NOT NULL CHECK (size_bytes > 0),
    format text NOT NULL CHECK (format IN ('pdf', 'epub')),
    storage_status text NOT NULL CHECK (storage_status IN ('AVAILABLE', 'UNAVAILABLE', 'DELETING')),
    book_metadata jsonb NOT NULL CHECK (jsonb_typeof(book_metadata) = 'object'),
    review_status text NOT NULL CHECK (review_status IN ('PENDING', 'ACCEPTED', 'REJECTED')),
    review jsonb NOT NULL CHECK (jsonb_typeof(review) = 'object'),
    source_provenance jsonb NOT NULL CHECK (jsonb_typeof(source_provenance) = 'object'),
    last_accessed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS bookfinder.download_jobs (
    id uuid PRIMARY KEY,
    resource_key text NOT NULL CHECK (length(resource_key) BETWEEN 1 AND 400),
    retry_of_job_id uuid UNIQUE REFERENCES bookfinder.download_jobs(id),
    source jsonb NOT NULL CHECK (
        jsonb_typeof(source) = 'object'
        AND source ?& ARRAY['provider', 'adapter', 'record_id', 'mode', 'hints']
    ),
    state text NOT NULL CHECK (state IN (
        'QUEUED', 'RUNNING', 'WAITING_RETRY', 'NEEDS_REVIEW', 'SUCCEEDED', 'FAILED', 'CANCELLED'
    )),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_run_at timestamptz,
    deadline_at timestamptz NOT NULL,
    lease_token uuid,
    lease_expires_at timestamptz,
    file_asset_id uuid REFERENCES bookfinder.file_assets(id),
    last_error jsonb CHECK (last_error IS NULL OR jsonb_typeof(last_error) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (retry_of_job_id IS DISTINCT FROM id),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((state = 'RUNNING') = (lease_token IS NOT NULL)),
    CHECK (state <> 'SUCCEEDED' OR file_asset_id IS NOT NULL),
    CHECK (state <> 'NEEDS_REVIEW' OR file_asset_id IS NOT NULL),
    CHECK (state <> 'WAITING_RETRY' OR next_run_at IS NOT NULL)
);

-- 同时进行的同一资源只允许一个任务；终态保留历史记录。
CREATE UNIQUE INDEX IF NOT EXISTS download_jobs_one_active_resource
ON bookfinder.download_jobs (resource_key)
WHERE state IN ('QUEUED', 'RUNNING', 'WAITING_RETRY', 'NEEDS_REVIEW');

CREATE INDEX IF NOT EXISTS download_jobs_resource_history
ON bookfinder.download_jobs (resource_key, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS download_jobs_claimable
ON bookfinder.download_jobs (created_at, id)
WHERE state IN ('QUEUED', 'WAITING_RETRY', 'RUNNING');

CREATE INDEX IF NOT EXISTS download_jobs_file_asset ON bookfinder.download_jobs (file_asset_id)
WHERE file_asset_id IS NOT NULL;
