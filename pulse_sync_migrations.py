"""Idempotent schema patches for PulseSync PDF roadmap."""

from sqlalchemy import create_engine, text

from config import DATABASE_URL


def _run_statements(engine, statements: list[str], label: str) -> None:
    for stmt in statements:
        stmt = stmt.strip()
        if not stmt:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(stmt))
        except Exception as exc:
            print(f"[pulse_sync_migrations] {label} skipped: {exc}")


def run_pulse_sync_migrations() -> None:
    engine = create_engine(DATABASE_URL)
    # Run each statement in its own transaction so one failure does not block later patches.
    response_patches = [
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS review_status VARCHAR(32) DEFAULT 'pending';",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP WITHOUT TIME ZONE;",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(255);",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS client_submission_id VARCHAR(64);",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITHOUT TIME ZONE;",
        "ALTER TABLE survey.survey_responses ADD COLUMN IF NOT EXISTS deleted_by VARCHAR(255);",
        "ALTER TABLE survey.survey_questions ADD COLUMN IF NOT EXISTS sort_order INTEGER;",
        "UPDATE survey.survey_questions SET sort_order = id WHERE sort_order IS NULL;",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_survey_responses_client_submission_id "
        "ON survey.survey_responses (client_submission_id) WHERE client_submission_id IS NOT NULL;",
    ]
    auth_patches = [
        "ALTER TABLE survey.survey_users ADD COLUMN IF NOT EXISTS admin_role VARCHAR(32) DEFAULT 'assembly_admin';",
        """
        CREATE TABLE IF NOT EXISTS survey.survey_admin_assembly_scopes (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES survey.survey_users(id) ON DELETE CASCADE,
            assembly_no INTEGER NOT NULL,
            UNIQUE (user_id, assembly_no)
        );
        """,
        """
        INSERT INTO survey.survey_admin_assembly_scopes (user_id, assembly_no)
        SELECT id, assembly_scope_no
        FROM survey.survey_users
        WHERE is_responses_admin IS TRUE
          AND assembly_scope_no IS NOT NULL
        ON CONFLICT (user_id, assembly_no) DO NOTHING;
        """,
    ]
    # Integer column matches SQLAlchemy Integer mappings on Assembly/Ward/Booth.
    catalog_patches = [
        "ALTER TABLE public.assembly ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;",
        "ALTER TABLE public.wards ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;",
        "ALTER TABLE public.booths ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;",
        "ALTER TABLE public.assembly ADD COLUMN IF NOT EXISTS assembly_name_local TEXT;",
        "ALTER TABLE public.wards ADD COLUMN IF NOT EXISTS ward_name_local TEXT;",
        "ALTER TABLE public.booths ADD COLUMN IF NOT EXISTS booth_add_local TEXT;",
        "ALTER TABLE public.wards ADD COLUMN IF NOT EXISTS form_link_enabled INTEGER DEFAULT 1;",
        # Legacy deployments without public schema qualification
        "ALTER TABLE assembly ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;",
        "ALTER TABLE wards ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;",
        "ALTER TABLE booths ADD COLUMN IF NOT EXISTS is_active INTEGER DEFAULT 1;",
        "ALTER TABLE assembly ADD COLUMN IF NOT EXISTS assembly_name_local TEXT;",
        "ALTER TABLE wards ADD COLUMN IF NOT EXISTS ward_name_local TEXT;",
        "ALTER TABLE booths ADD COLUMN IF NOT EXISTS booth_add_local TEXT;",
        "ALTER TABLE wards ADD COLUMN IF NOT EXISTS form_link_enabled INTEGER DEFAULT 1;",
    ]
    _run_statements(engine, response_patches, "survey_responses")
    _run_statements(engine, auth_patches, "auth")
    _run_statements(engine, catalog_patches, "catalog")