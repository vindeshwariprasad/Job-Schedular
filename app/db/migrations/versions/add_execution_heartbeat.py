"""add heartbeat / lease columns to executions

Supports worker liveness (heartbeat watchdog) and lease fencing:

* worker_id     VARCHAR(100)  which worker process is running the job
* heartbeat_at  TIMESTAMPTZ   last heartbeat, written with the DB clock
* lease_token   VARCHAR(36)   unique per run; stale workers can't record results
* ix_executions_running_heartbeat  partial index (status = 'RUNNING') for the
  watchdog's "stale heartbeat" scan

Online-safe: the columns are nullable with no default, so Postgres adds them
without rewriting the table, and the index is built CONCURRENTLY (no write
lock). Existing RUNNING rows simply have NULL heartbeat_at; the watchdog
treats those by started_at instead, so a rolling deploy is safe.

Revision ID: l2m3n4o5p6q7
Revises: k1l2m3n4o5p6
Create Date: 2026-12-10 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "l2m3n4o5p6q7"
down_revision: str | Sequence[str] = "k1l2m3n4o5p6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("executions", sa.Column("worker_id", sa.String(100), nullable=True))
    op.add_column("executions", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("executions", sa.Column("lease_token", sa.String(36), nullable=True))
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_executions_running_heartbeat",
            "executions",
            ["heartbeat_at"],
            postgresql_where=sa.text("status = 'RUNNING'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index("ix_executions_running_heartbeat", table_name="executions", postgresql_concurrently=True)
    op.drop_column("executions", "lease_token")
    op.drop_column("executions", "heartbeat_at")
    op.drop_column("executions", "worker_id")
