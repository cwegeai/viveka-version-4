"""Neon (PostgreSQL) connection and the two PRISM coding tracking tables.

Plain psycopg - the same library the login code (auth_repository.py) uses. No ORM, no extra package.

prism_coding_runs         : one row per uploaded file (who uploaded it, file details, tokens, cost, time, result)
prism_coding_gemini_calls : one row per request sent to Gemini (tokens, latency, errors) - includes retries

The tables are created by ensure_tables(), which runs by itself on the first upload.
The same SQL is written out in prism_tracking.sql.
"""
import logging
import threading

import psycopg

from .config import DATABASE_URL

logger = logging.getLogger("database")

RUNS_TABLE = "prism_coding_runs"
CALLS_TABLE = "prism_coding_gemini_calls"

# --------------------------------------------------------------------- the tables
TABLES_SQL = """
CREATE TABLE IF NOT EXISTS prism_coding_runs (
    id                      UUID PRIMARY KEY,
    status                  VARCHAR(20)  NOT NULL,        -- running | completed | failed | cancelled
    endpoint                VARCHAR(20)  NOT NULL,        -- stream | xlsx | docx | both
    error_message           TEXT,

    -- the uploaded file
    file_name               TEXT         NOT NULL,
    file_extension          VARCHAR(10)  NOT NULL,        -- csv | xlsx | xlsm | docx
    file_content_type       VARCHAR(150),                 -- MIME type sent by the browser
    file_size_bytes         BIGINT       NOT NULL,
    file_size_mb            NUMERIC(10, 3) NOT NULL,
    file_sha256             VARCHAR(64)  NOT NULL,        -- same file uploaded twice = same hash

    -- what was in the file / how it was split
    total_rows              INTEGER,
    total_segments          INTEGER,
    total_batches           INTEGER,
    max_parallel            INTEGER,
    batch_char_limit        INTEGER,

    -- model and the prices used (prices change, so they are saved with the run)
    model                   VARCHAR(100) NOT NULL,
    input_price_per_m       NUMERIC(10, 4) NOT NULL,
    output_price_per_m      NUMERIC(10, 4) NOT NULL,
    usd_to_inr              NUMERIC(10, 4) NOT NULL,

    -- tokens and cost (totals of all Gemini requests, retries included)
    gemini_requests         INTEGER      NOT NULL,
    gemini_failed_requests  INTEGER      NOT NULL,
    input_tokens            BIGINT       NOT NULL,
    output_tokens           BIGINT       NOT NULL,
    thinking_tokens         BIGINT       NOT NULL,
    total_tokens            BIGINT       NOT NULL,
    cost_usd                NUMERIC(14, 6) NOT NULL,
    cost_inr                NUMERIC(14, 4) NOT NULL,

    -- result
    output_rows             INTEGER,                      -- rows in the Excel (one per code)
    segments_with_code      INTEGER,
    segments_without_code   INTEGER,

    -- time
    started_at              TIMESTAMPTZ  NOT NULL,
    finished_at             TIMESTAMPTZ,
    file_read_ms            INTEGER,                      -- parsing the uploaded file
    gemini_ms               INTEGER,                      -- all Gemini batches, start to end
    report_build_ms         INTEGER,                      -- making Excel + Word
    total_latency_ms        INTEGER,                      -- upload received -> files ready

    -- who uploaded it: app_users.id (empty when nobody was logged in)
    user_id                 TEXT
);

CREATE TABLE IF NOT EXISTS prism_coding_gemini_calls (
    id                BIGSERIAL PRIMARY KEY,
    run_id            UUID         NOT NULL REFERENCES prism_coding_runs (id) ON DELETE CASCADE,
    batch_number      INTEGER      NOT NULL,              -- which part of the file
    call_label        VARCHAR(20)  NOT NULL,              -- 3 = first try, 3a / 3b = a part that was split
    attempt           INTEGER      NOT NULL,              -- 1 = first try, 2 = retry
    segments_count    INTEGER      NOT NULL,
    chars_count       INTEGER      NOT NULL,
    started_at        TIMESTAMPTZ  NOT NULL,
    latency_ms        INTEGER,                            -- time Gemini took to answer
    http_status       INTEGER,
    success           BOOLEAN      NOT NULL,
    error_type        VARCHAR(30),                        -- invalid_json | http_error | network | timeout | empty_reply
    error_message     TEXT,
    finish_reason     VARCHAR(40),                        -- STOP | MAX_TOKENS | ...
    input_tokens      INTEGER      NOT NULL,
    output_tokens     INTEGER      NOT NULL,
    thinking_tokens   INTEGER      NOT NULL,
    total_tokens      INTEGER      NOT NULL,
    cost_usd          NUMERIC(12, 6) NOT NULL
);
"""

# Older tables (made before user_id existed) get the column here. Does nothing when it is already there.
UPGRADE_SQL = "ALTER TABLE prism_coding_runs ADD COLUMN IF NOT EXISTS user_id TEXT;"

# Indexes come after the upgrade because one of them uses user_id.
INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS ix_prism_coding_runs_file_name ON prism_coding_runs (file_name);
CREATE INDEX IF NOT EXISTS ix_prism_coding_runs_file_sha256 ON prism_coding_runs (file_sha256);
CREATE INDEX IF NOT EXISTS ix_prism_coding_runs_started_at ON prism_coding_runs (started_at);
CREATE INDEX IF NOT EXISTS ix_prism_coding_runs_status ON prism_coding_runs (status);
CREATE INDEX IF NOT EXISTS ix_prism_coding_runs_user_id ON prism_coding_runs (user_id, started_at);
CREATE INDEX IF NOT EXISTS ix_prism_coding_gemini_calls_run_id ON prism_coding_gemini_calls (run_id, batch_number);
"""

# Link user_id to the users table - only when app_users exists. Deleting a user keeps their runs and clears user_id.
LINK_USERS_SQL = """
DO $$
BEGIN
    IF to_regclass('app_users') IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_prism_coding_runs_user') THEN
        ALTER TABLE prism_coding_runs
            ADD CONSTRAINT fk_prism_coding_runs_user
            FOREIGN KEY (user_id) REFERENCES app_users (id) ON DELETE SET NULL;
    END IF;
END $$;
"""

# Values can only be saved into these columns (the SQL is built from them).
RUN_COLUMNS = frozenset(
    """id status endpoint error_message file_name file_extension file_content_type file_size_bytes file_size_mb
    file_sha256 total_rows total_segments total_batches max_parallel batch_char_limit model input_price_per_m
    output_price_per_m usd_to_inr gemini_requests gemini_failed_requests input_tokens output_tokens thinking_tokens
    total_tokens cost_usd cost_inr output_rows segments_with_code segments_without_code started_at finished_at
    file_read_ms gemini_ms report_build_ms total_latency_ms user_id""".split()
)
CALL_COLUMNS = frozenset(
    """run_id batch_number call_label attempt segments_count chars_count started_at latency_ms http_status success
    error_type error_message finish_reason input_tokens output_tokens thinking_tokens total_tokens cost_usd""".split()
)


# --------------------------------------------------------------------- connection
def connect() -> psycopg.Connection:
    """A new connection to Neon. autocommit: every statement is saved at once."""
    return psycopg.connect(
        DATABASE_URL,
        autocommit=True,
        connect_timeout=6,
        prepare_threshold=None,  # None = safe with Neon's pooler
    )


_schema_lock = threading.Lock()
_schema_ready = False


def ensure_tables() -> None:
    """Create or upgrade the two PRISM tables (safe to call many times). Never touches other tables."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with connect() as connection:
            connection.execute(TABLES_SQL)
            connection.execute(UPGRADE_SQL)
            connection.execute(INDEXES_SQL)
            try:
                connection.execute(LINK_USERS_SQL)
            except Exception:
                logger.warning(
                    "Could not link prism_coding_runs.user_id to app_users (tracking still works).", exc_info=True
                )
        _schema_ready = True
        logger.info("Tracking tables are ready.")