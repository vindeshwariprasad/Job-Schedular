"""add trace_id to executions

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-01 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | Sequence[str] = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "executions",
        sa.Column("trace_id", sa.String(length=36), nullable=True),
    )
    op.create_index("ix_executions_trace_id", "executions", ["trace_id"])


def downgrade() -> None:
    op.drop_index("ix_executions_trace_id", table_name="executions")
    op.drop_column("executions", "trace_id")
