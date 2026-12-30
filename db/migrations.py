import sqlite3

# Small, lightweight column migration instead of a migration framework --
# SQLite's ALTER TABLE ADD COLUMN has no IF NOT EXISTS, so we check
# pragma table_info() ourselves before adding a column.
NEW_JOB_COLUMNS = {
    "rejected_at": "TIMESTAMP",
    "rejected_stage": "TEXT",  # scoring / approval / review (relevance_check: historical, no longer actively written) / applied / interview
    "rejected_reason": "TEXT",
    "telegram_message_id": "INTEGER",
    "sent_at": "TIMESTAMP",
    # last_seen_at/closed_at: added so the Hub's staleness detection has
    # something real to work with -- see scheduler.py::close_missing and
    # push_to_hub. Before this, `jobs` rows were write-once (INSERT OR
    # IGNORE) and every push sent the entire table, so a closed vacancy
    # never actually left the Hub's `active=1` set.
    "last_seen_at": "TIMESTAMP",
    "closed_at": "TIMESTAMP",
    # The date the employer published it, 'YYYY-MM-DD', when the source
    # gives one (scrapers/posting_dates.py); NULL otherwise.
    "posted_at": "TEXT",
}

NEW_LETTER_COLUMNS = {
    "language": "TEXT",  # 'nl' / 'en', detected at generation time -- avoids re-detecting on download
}

# Added after the initial schema.sql shipped -- CREATE TABLE IF NOT EXISTS is
# already idempotent, so no separate existence check is needed here like the
# column migrations above need.
NEW_TABLES = {
    "interview_preps": """
        CREATE TABLE IF NOT EXISTS interview_preps (
            id INTEGER PRIMARY KEY,
            job_id INTEGER REFERENCES jobs(id),
            content TEXT,
            generated_at TIMESTAMP
        )
    """,
    # One row per generated per-job CV variant (never overwritten, same
    # history-preserving pattern as `letters`/`interview_preps`) -- see
    # letters/cv_tailor.py. `data` is the full merged cv_short_data dict,
    # JSON-serialized; `missing_terms` is a JSON-serialized list[str].
    "cv_variants": """
        CREATE TABLE IF NOT EXISTS cv_variants (
            id INTEGER PRIMARY KEY,
            job_id INTEGER REFERENCES jobs(id),
            language TEXT,
            data TEXT,
            missing_terms TEXT,
            generated_at TIMESTAMP
        )
    """,
}


def _ensure_table_columns(conn: sqlite3.Connection, table: str, new_columns: dict[str, str]) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, col_type in new_columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")


def ensure_columns(conn: sqlite3.Connection) -> None:
    # WAL instead of the default rollback journal: now that several processes
    # (scheduler, approval_worker, dashboard) can run against the same db at
    # the same time, a writer would otherwise block readers too.
    conn.execute("PRAGMA journal_mode=WAL")

    _ensure_table_columns(conn, "jobs", NEW_JOB_COLUMNS)
    _ensure_table_columns(conn, "letters", NEW_LETTER_COLUMNS)
    for create_statement in NEW_TABLES.values():
        conn.execute(create_statement)
    # Here rather than in schema.sql: closed_at is one of the added columns.
    # scheduler.close_missing() updates jobs per company; without this index
    # every company meant a scan of the whole table -- ~80s per cycle, all
    # of it holding the write lock (a dashboard click failed meanwhile).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_company ON jobs (company, closed_at)")
    conn.commit()
