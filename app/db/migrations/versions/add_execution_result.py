"""add executions.result (what a successful job returned)

* result  JSON  nullable; only SUCCESS rows get a value, bounded by
  RESULT_MAX_BYTES (bigger results are stored as a truncated preview)

Online-safe: a nullable column with no default is a metadata-only change in
Postgres (no table rewrite), and old code simply ignores it, so a rolling
deploy is safe. Executions that finished before this migration keep NULL.

Revision ID: m3n4o5p6q7r8
Revises: l2m3n4o5p6q7
Create Date: 2026-12-10 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "m3n4o5p6q7r8"
down_revision: str | Sequence[str] = "l2m3n4o5p6q7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("executions", sa.Column("result", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("executions", "result")
