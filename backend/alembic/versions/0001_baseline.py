"""Baseline schema creation (idempotent for pre-Alembic databases)."""

import app.models  # noqa: F401
from alembic import op
from app.db import Base

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing pre-Alembic SQLite tables are left in place; create_all(checkfirst)
    # only fills in missing tables. Revision 0002 adds post-baseline columns.
    Base.metadata.create_all(op.get_bind(), checkfirst=True)


def downgrade() -> None:
    raise RuntimeError("Downgrading a TraceMend baseline is not supported")
