BEGIN;
CREATE TABLE IF NOT EXISTS kontur.schema_migrations (version integer PRIMARY KEY);
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM kontur.schema_migrations WHERE version=2) THEN
        ALTER TABLE kontur.plans ADD COLUMN IF NOT EXISTS research jsonb;
        ALTER TABLE kontur.plans DROP CONSTRAINT IF EXISTS plans_goal_check;
        ALTER TABLE kontur.plans ADD CONSTRAINT plans_goal_check
            CHECK (char_length(btrim(goal)) BETWEEN 1 AND 128000);
        ALTER TABLE kontur.runs DROP CONSTRAINT IF EXISTS runs_result_check;
        ALTER TABLE kontur.runs ADD CONSTRAINT runs_result_check
            CHECK (result IS NULL OR char_length(result) BETWEEN 1 AND 150000);
        INSERT INTO kontur.schema_migrations VALUES (2);
    END IF;
END $$;
COMMIT;
