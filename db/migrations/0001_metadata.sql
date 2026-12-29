-- 0001: dataset versioning metadata.
-- Each ingested GTFS ZIP becomes one immutable dataset_version, identified by SHA-256.

CREATE SCHEMA IF NOT EXISTS railmind;

CREATE TABLE railmind.dataset_version (
    dataset_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sha256              char(64)    NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    source_filename     text        NOT NULL,
    file_size_bytes     bigint      NOT NULL CHECK (file_size_bytes > 0),
    feed_version        text,
    feed_publisher_name text,
    validity_start      date,        -- derived: min(service_day.service_date)
    validity_end        date,        -- derived: max(service_day.service_date)
    status              text        NOT NULL DEFAULT 'published' CHECK (status IN ('published')),
    row_counts          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    quality_summary     jsonb       NOT NULL DEFAULT '{}'::jsonb,
    ingester_version    text        NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    CHECK (validity_start IS NULL OR validity_end IS NULL OR validity_start <= validity_end)
);

-- Single-row pointer to the dataset version that consumers use by default.
CREATE TABLE railmind.active_dataset (
    singleton    boolean     PRIMARY KEY DEFAULT true CHECK (singleton),
    dataset_id   bigint      NOT NULL REFERENCES railmind.dataset_version (dataset_id),
    activated_at timestamptz NOT NULL DEFAULT now()
);

-- Audit log of every ingestion attempt. Written on a separate autocommit
-- connection, so failed (rolled back) attempts remain visible.
CREATE TABLE railmind.ingestion_run (
    run_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sha256          char(64)    NOT NULL,
    source_filename text        NOT NULL,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    outcome         text        NOT NULL DEFAULT 'running'
                    CHECK (outcome IN ('running', 'published', 'already_ingested', 'failed')),
    dataset_id      bigint,     -- no FK: the run log must survive dataset deletion
    error           text,
    notes           jsonb       NOT NULL DEFAULT '{}'::jsonb,
    duration_ms     bigint
);
CREATE INDEX ingestion_run_sha256_idx ON railmind.ingestion_run (sha256);
