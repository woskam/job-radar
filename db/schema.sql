CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    source TEXT,
    external_id TEXT,
    title TEXT,
    company TEXT,
    location TEXT,
    url TEXT,
    description TEXT,
    scraped_at TIMESTAMP,
    relevance_score REAL,
    status TEXT DEFAULT 'new',  -- new / scored / pending_approval / approved / letter_drafted / reviewed / sent / interview / rejected
    UNIQUE (source, external_id)  -- external_id is only unique per source, not globally
    -- rejected_at / rejected_stage / rejected_reason are added via
    -- db/migrations.py (ensure_columns), not here -- see that file
);

CREATE TABLE IF NOT EXISTS letters (
    id INTEGER PRIMARY KEY,
    job_id INTEGER REFERENCES jobs(id),
    draft TEXT,
    generated_at TIMESTAMP,
    edited BOOLEAN DEFAULT 0,
    final_text TEXT
);

-- One row per generated interview-prep briefing (never overwritten, same
-- history-preserving pattern as `letters`) -- see letters/interview_prep.py.
CREATE TABLE IF NOT EXISTS interview_preps (
    id INTEGER PRIMARY KEY,
    job_id INTEGER REFERENCES jobs(id),
    content TEXT,
    generated_at TIMESTAMP
);

-- Small key/value table for lightweight app state, such as the last-processed
-- Telegram update_id (keeps old Approve/Reject clicks from being fetched and
-- processed again on every run).
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- One row per scheduler.py / approval_worker.py run, for the dashboard's
-- Health page (see db/runs.py). A row whose finished_at stays NULL is a run
-- that crashed (or is still going). Pruned to the most recent runs per kind.
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- 'scrape' / 'approvals'
    started_at TEXT NOT NULL,        -- UTC ISO timestamps
    finished_at TEXT,
    summary TEXT,                    -- JSON: the counts the run printed
    failures TEXT,                   -- JSON: [{"source", "error"}], one per failed call
    hub TEXT                         -- the hub push's outcome, scrape runs only
);
CREATE INDEX IF NOT EXISTS idx_runs_kind ON runs (kind, id);
