"""Add replay reservation ownership token for safe lease reclaim."""

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision = "0003_replay_owner_token"
down_revision = "0002_finding_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {c["name"] for c in inspect(bind).get_columns("replay_reservations")}
    if "owner_token" not in columns:
        op.add_column("replay_reservations", sa.Column("owner_token", sa.String(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    columns = {c["name"] for c in inspect(bind).get_columns("replay_reservations")}
    if "owner_token" in columns:
        op.drop_column("replay_reservations", "owner_token")
