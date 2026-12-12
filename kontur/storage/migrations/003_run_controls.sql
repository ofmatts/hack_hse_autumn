-- Upgrade existing installations; retain every run and report.
BEGIN;
ALTER TABLE kontur.runs DROP CONSTRAINT IF EXISTS runs_plan_id_key;
DO $$
DECLARE item record;
BEGIN
    FOR item IN SELECT conname FROM pg_constraint
        WHERE conrelid = 'kontur.runs'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE kontur.runs DROP CONSTRAINT %I', item.conname);
    END LOOP;
END $$;
ALTER TABLE kontur.runs
    ADD CONSTRAINT run_status CHECK
        (status IN ('QUEUED','RUNNING','PAUSING','PAUSED','SUCCEEDED','FAILED','CANCELLED')),
    ADD CONSTRAINT run_started CHECK
        (status NOT IN ('RUNNING','PAUSING','SUCCEEDED','FAILED') OR started_at IS NOT NULL),
    ADD CONSTRAINT run_finished CHECK
        ((status IN ('SUCCEEDED','FAILED','CANCELLED')) = (finished_at IS NOT NULL)),
    ADD CONSTRAINT run_result CHECK ((status = 'SUCCEEDED') = (result IS NOT NULL)),
    ADD CONSTRAINT run_error CHECK ((status = 'FAILED') = (error_code IS NOT NULL));
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run_per_plan ON kontur.runs(plan_id)
    WHERE status IN ('QUEUED','RUNNING','PAUSING','PAUSED');
CREATE INDEX IF NOT EXISTS latest_run_per_plan
    ON kontur.runs(plan_id, approved_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS kontur.runtime_settings (
    key text PRIMARY KEY CHECK (key = 'max_parallel'),
    value smallint NOT NULL CHECK (value BETWEEN 1 AND 8)
);
COMMIT;
