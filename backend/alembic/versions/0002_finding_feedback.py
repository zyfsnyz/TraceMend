"""Add persisted finding feedback columns and covering lookup indexes."""

import sqlalchemy as sa
from sqlalchemy import inspect, text

from alembic import op

revision = "0002_finding_feedback"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    table_names = set(inspector.get_table_names())
    if "findings" in table_names:
        columns = {column["name"] for column in inspector.get_columns("findings")}
        if "feedback" not in columns:
            op.add_column("findings", sa.Column("feedback", sa.String(), nullable=True))
        if "feedback_note" not in columns:
            op.add_column("findings", sa.Column("feedback_note", sa.Text(), nullable=True))
        indexes = {index["name"] for index in inspect(bind).get_indexes("findings")}
        if "ix_findings_feedback" not in indexes:
            op.create_index("ix_findings_feedback", "findings", ["feedback"])
    if bind.dialect.name == "sqlite":
        if "spans" in table_names:
            bind.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_spans_budget_usage "
                    "ON spans (kind, started_at, total_tokens, trace_id)"
                )
            )
        if "traces" in table_names:
            bind.execute(
                text("CREATE INDEX IF NOT EXISTS ix_traces_started_at ON traces (started_at)")
            )


def downgrade() -> None:
    op.drop_index("ix_findings_feedback", table_name="findings")
    with op.batch_alter_table("findings") as batch:
        batch.drop_column("feedback_note")
        batch.drop_column("feedback")
