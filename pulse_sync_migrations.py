"""Idempotent schema patches for PulseSync PDF roadmap."""

from sqlalchemy import create_engine, text

from config import DATABASE_URL


def run_pulse_sync_migrations() -> None:
    engine = create_engine(DATABASE_URL)
    statements = [
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS review_status VARCHAR(32) DEFAULT 'pending';",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP WITHOUT TIME ZONE;",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(255);",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS client_submission_id VARCHAR(64);",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_survey_responses_client_submission_id "
        "ON survey.survey_responses (client_submission_id) WHERE client_submission_id IS NOT NULL;",
        "ALTER TABLE survey.survey_users ADD COLUMN IF NOT EXISTS admin_role VARCHAR(32) DEFAULT 'assembly_admin';",
        """
        CREATE TABLE IF NOT EXISTS survey.survey_admin_assembly_scopes (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES survey.survey_users(id) ON DELETE CASCADE,
            assembly_no INTEGER NOT NULL,
            UNIQUE (user_id, assembly_no)
        );
        """,
        "ALTER TABLE assembly ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;",
        "ALTER TABLE wards ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;",
        "ALTER TABLE booths ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;",
        """
        INSERT INTO survey.survey_admin_assembly_scopes (user_id, assembly_no)
        SELECT id, assembly_scope_no
        FROM survey.survey_users
        WHERE is_responses_admin IS TRUE
          AND assembly_scope_no IS NOT NULL
        ON CONFLICT (user_id, assembly_no) DO NOTHING;
        """,
    ]
    try:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))
    except Exception as exc:
        print(f"[pulse_sync_migrations] warning: {exc}")