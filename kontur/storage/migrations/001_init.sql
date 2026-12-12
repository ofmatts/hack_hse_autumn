-- Целевой DDL. Проверять в отдельной БД PostgreSQL 16+.
BEGIN;
CREATE SCHEMA kontur;

CREATE TABLE kontur.plans (
    id uuid PRIMARY KEY,
    goal text NOT NULL CHECK (char_length(btrim(goal)) BETWEEN 1 AND 128000),
    research jsonb,
    mode text NOT NULL CHECK (mode IN ('live','demo')),
    planning_trace_id uuid NOT NULL UNIQUE,
    current_version integer NOT NULL DEFAULT 1 CHECK (current_version >= 1),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE kontur.documents (
    id uuid PRIMARY KEY,
    plan_id uuid NOT NULL REFERENCES kontur.plans(id),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    content bytea NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 8388608),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (plan_id, sha256)
);

CREATE TABLE kontur.revisions (
    plan_id uuid NOT NULL REFERENCES kontur.plans(id),
    version integer NOT NULL CHECK (version > 0),
    nodes jsonb NOT NULL CHECK (jsonb_typeof(nodes) = 'array'
        AND jsonb_array_length(nodes) BETWEEN 1 AND 8),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (plan_id, version)
);

ALTER TABLE kontur.plans ADD CONSTRAINT current_revision_fk
    FOREIGN KEY (id, current_version) REFERENCES kontur.revisions(plan_id, version)
    DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE kontur.runs (
    id uuid PRIMARY KEY,
    plan_id uuid NOT NULL,
    version integer NOT NULL,
    trace_id uuid NOT NULL UNIQUE,
    approved_by text NOT NULL CHECK (btrim(approved_by) <> ''),
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    status text NOT NULL DEFAULT 'QUEUED'
        CHECK (status IN ('QUEUED','RUNNING','PAUSING','PAUSED','SUCCEEDED','FAILED','CANCELLED')),
    started_at timestamptz,
    finished_at timestamptz,
    peak_parallel smallint NOT NULL DEFAULT 0 CHECK (peak_parallel BETWEEN 0 AND 8),
    result text,
    error_code text,
    FOREIGN KEY (plan_id, version) REFERENCES kontur.revisions(plan_id, version),
    UNIQUE (id, trace_id),
    CHECK (status NOT IN ('RUNNING','PAUSING','SUCCEEDED','FAILED') OR started_at IS NOT NULL),
    CHECK ((status IN ('SUCCEEDED','FAILED','CANCELLED')) = (finished_at IS NOT NULL)),
    CHECK ((status = 'SUCCEEDED') = (result IS NOT NULL)),
    CHECK ((status = 'FAILED') = (error_code IS NOT NULL)),
    CHECK (result IS NULL OR char_length(result) BETWEEN 1 AND 150000)
);
CREATE INDEX queued_runs_idx ON kontur.runs(approved_at, id) WHERE status = 'QUEUED';
CREATE UNIQUE INDEX one_active_run_per_plan ON kontur.runs(plan_id)
    WHERE status IN ('QUEUED','RUNNING','PAUSING','PAUSED');
CREATE INDEX latest_run_per_plan ON kontur.runs(plan_id, approved_at DESC, id DESC);

CREATE TABLE kontur.runtime_settings (
    key text PRIMARY KEY CHECK (key = 'max_parallel'),
    value smallint NOT NULL CHECK (value BETWEEN 1 AND 8)
);

CREATE TABLE kontur.steps (
    run_id uuid NOT NULL REFERENCES kontur.runs(id),
    node_id text NOT NULL CHECK (node_id ~ '^[a-z][a-z0-9_]{0,31}$'),
    status text NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','RUNNING','SUCCEEDED','FAILED','SKIPPED')),
    started_ms bigint CHECK (started_ms >= 0),
    finished_ms bigint CHECK (finished_ms >= started_ms),
    report jsonb CHECK (jsonb_typeof(report) = 'object'
        AND report ?& ARRAY['text','claims','gaps','sources']),
    error_code text,
    PRIMARY KEY (run_id, node_id),
    CHECK ((status IN ('RUNNING','SUCCEEDED','FAILED')) = (started_ms IS NOT NULL)),
    CHECK ((status IN ('SUCCEEDED','FAILED')) = (finished_ms IS NOT NULL)),
    CHECK ((status = 'SUCCEEDED') = (report IS NOT NULL)),
    CHECK ((status IN ('FAILED','SKIPPED')) = (error_code IS NOT NULL))
);

-- События планирования могут появиться до создания плана.
CREATE TABLE kontur.events (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    trace_id uuid NOT NULL,
    span_id uuid NOT NULL,
    parent_span_id uuid,
    plan_id uuid REFERENCES kontur.plans(id),
    run_id uuid,
    node_id text,
    attempt smallint NOT NULL DEFAULT 1 CHECK (attempt > 0),
    name text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_.]{0,63}$'),
    level text NOT NULL CHECK (level IN ('INFO','WARN','ERROR')),
    fields jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(fields) = 'object' AND octet_length(fields::text) <= 8192),
    CHECK (parent_span_id IS DISTINCT FROM span_id),
    CHECK (node_id IS NULL OR run_id IS NOT NULL),
    CHECK (run_id IS NULL OR plan_id IS NOT NULL),
    FOREIGN KEY (run_id, trace_id) REFERENCES kontur.runs(id, trace_id),
    FOREIGN KEY (run_id, node_id) REFERENCES kontur.steps(run_id, node_id)
);
CREATE INDEX trace_events_idx ON kontur.events(trace_id, seq);
CREATE INDEX run_events_idx ON kontur.events(run_id, seq) WHERE run_id IS NOT NULL;
CREATE INDEX node_events_idx ON kontur.events(run_id, node_id, seq) WHERE node_id IS NOT NULL;
CREATE INDEX events_retention_idx ON kontur.events(at);
COMMIT;
