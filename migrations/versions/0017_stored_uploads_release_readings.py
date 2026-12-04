"""A stored upload deleted leaves its readings to their own hours

Until now a whole stored upload deleted (swept after its unused hours, or by
hand) took the spreadsheet readings no other file holds with it, as a
document does (migration 0016). An Evaluator who left a reading longer than
those hours before saving then paid the AI again for the same file. Now the
readings no file holds any more start their own hours again
(`PRISM_SPREADSHEET_UNLINKED_READING_HOURS`, §22.7): their `created_at` is set
to the moment the last upload holding them went, and the reading sweep
deletes them after those hours, unless the file is sent again. A TRUNCATE of
stored uploads leaves every reading to its own hours as it stands.

Documents, OE Historis and Drive files still take their readings with them.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-04 18:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FORGET = "forget_spreadsheet_readings"
FORGET_UNHELD = "forget_unheld_spreadsheet_readings"
RELEASE = "release_spreadsheet_readings"
ROW_TRIGGER = "stored_uploads_forget_spreadsheet_readings"
TRUNCATE_TRIGGER = "stored_uploads_truncate_forgets_spreadsheet_readings"
RELEASE_TRIGGER = "stored_uploads_release_spreadsheet_readings"
# What holds a reading, by the file's `sha256`, as migration 0016 lists them.
HOLDERS = (
    ("documents", ""),
    ("historical_oe_documents", ""),
    ("drive_files", ""),
    ("stored_uploads", " AND status = 'COMPLETE'"),
)


def _unheld(sha256: str) -> str:
    return "\n      AND ".join(
        f"NOT EXISTS (SELECT 1 FROM {table} WHERE sha256 = {sha256}{condition})"
        for table, condition in HOLDERS
    )


def upgrade() -> None:
    op.execute(f"DROP TRIGGER {ROW_TRIGGER} ON stored_uploads")
    op.execute(f"DROP TRIGGER {TRUNCATE_TRIGGER} ON stored_uploads")
    # Row triggers fire once the statement is done, so a sweep of several
    # uploads of one file sees none of them left.
    op.execute(
        f"""
        CREATE FUNCTION {RELEASE}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          UPDATE spreadsheet_readings
          SET created_at = clock_timestamp()
          WHERE sha256 = OLD.sha256
            AND {_unheld("OLD.sha256")};
          RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {RELEASE_TRIGGER} "
        "AFTER DELETE ON stored_uploads FOR EACH ROW "
        f"WHEN (OLD.status = 'COMPLETE') EXECUTE FUNCTION {RELEASE}()"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER {RELEASE_TRIGGER} ON stored_uploads")
    op.execute(f"DROP FUNCTION {RELEASE}()")
    op.execute(
        f"CREATE TRIGGER {ROW_TRIGGER} "
        "AFTER DELETE ON stored_uploads FOR EACH ROW "
        f"WHEN (OLD.status = 'COMPLETE') EXECUTE FUNCTION {FORGET}()"
    )
    op.execute(
        f"CREATE TRIGGER {TRUNCATE_TRIGGER} "
        "AFTER TRUNCATE ON stored_uploads FOR EACH STATEMENT "
        f"EXECUTE FUNCTION {FORGET_UNHELD}()"
    )
