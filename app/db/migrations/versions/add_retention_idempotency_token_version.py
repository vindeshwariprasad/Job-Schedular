"""retention index, durable idempotency keys, token revocation

* executions: partial index on finished_at for terminal rows, so the
  retention job finds old SUCCESS/FAILED executions without a table scan.
* dead_letter_jobs: indexes on failed_at (DLQ retention) and execution_id
  (retention keeps executions the DLQ still points to).
* jobs.idempotency_key / idempotency_hash + unique (user_id, idempotency_key)
  where the key is set: "same key -> same job" is now guaranteed by Postgres,
  even if Redis (the fast path) lost the key in a restart.
* users.token_version: bumped to revoke all of a user's tokens (logout,
  admin revoke); tokens carry the version they were issued with.

Online-safe: new columns are nullable or have a constant default (a metadata
-only change in Postgres 11+); indexes are built CONCURRENTLY. Old code
ignores the new columns, so a rolling deploy is safe. Tokens issued before
this migration carry no version and are treated as version 0, so nobody is
logged out by the deploy.

Revision ID: n4o5p6q7r8s9
Revises: m3n4o5p6q7r8
Create Date: 2026-12-11 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "n4o5p6q7r8s9"
down_revision: str | Sequence[str] = "m3n4o5p6q7r8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("idempotency_key", sa.String(256), nullable=True))
    op.add_column("jobs", sa.Column("idempotency_hash", sa.String(64), nullable=True))
    op.add_column("users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"))
    with op.get_context().autocommit_block():
        op.create_index(
            "uq_jobs_user_idempotency_key", "jobs", ["user_id", "idempotency_key"], unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"), postgresql_concurrently=True,
        )
        op.create_index(
            "ix_executions_finished_terminal", "executions", ["finished_at"],
            postgresql_where=sa.text("status IN ('SUCCESS', 'FAILED')"), postgresql_concurrently=True,
        )
        op.create_index(
            "ix_dead_letter_jobs_failed_at", "dead_letter_jobs", ["failed_at"], postgresql_concurrently=True,
        )
        op.create_index(
            "ix_dead_letter_jobs_execution_id", "dead_letter_jobs", ["execution_id"], postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index("ix_dead_letter_jobs_execution_id", table_name="dead_letter_jobs", postgresql_concurrently=True)
        op.drop_index("ix_dead_letter_jobs_failed_at", table_name="dead_letter_jobs", postgresql_concurrently=True)
        op.drop_index("ix_executions_finished_terminal", table_name="executions", postgresql_concurrently=True)
        op.drop_index("uq_jobs_user_idempotency_key", table_name="jobs", postgresql_concurrently=True)
    op.drop_column("users", "token_version")
    op.drop_column("jobs", "idempotency_hash")
    op.drop_column("jobs", "idempotency_key")
