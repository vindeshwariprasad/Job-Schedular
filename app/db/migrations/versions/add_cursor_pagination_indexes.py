"""add (filter, id) indexes for cursor pagination

Every list endpoint now pages with ``WHERE <filter> AND id < :cursor
ORDER BY id DESC LIMIT n``. A composite (filter_column, id) index lets
Postgres answer that with an index range scan of exactly n rows, no
matter how deep the page or how large the table.

* jobs(user_id, id)                  - GET /jobs (user's jobs)
* executions(job_id, id)             - GET /admin/dlq/executions; also the
                                       first index on executions.job_id,
                                       which joins and cascades need too
* dead_letter_jobs(job_id, id)       - GET /admin/dlq
* webhook_deliveries(job_id, id)     - GET /jobs/{id}/webhook-deliveries;
                                       replaces ix_webhook_deliveries_job_id
                                       (a prefix of the new index)
* audit_logs needs nothing new: its primary key serves ORDER BY id.

Indexes are built CONCURRENTLY so production writes are not blocked while
they build (a plain CREATE INDEX locks the table against writes).
CONCURRENTLY cannot run inside a transaction, hence autocommit_block().

Recovery: if a concurrent build is interrupted, Postgres leaves an INVALID
index behind. Drop it (DROP INDEX CONCURRENTLY <name>) and re-run upgrade.

Revision ID: k1l2m3n4o5p6
Revises: j0k1l2m3n4o5
Create Date: 2026-12-10 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "k1l2m3n4o5p6"
down_revision: str | Sequence[str] = "j0k1l2m3n4o5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_INDEXES = [
    ("ix_jobs_user_id_id", "jobs", ["user_id", "id"]),
    ("ix_executions_job_id_id", "executions", ["job_id", "id"]),
    ("ix_dead_letter_jobs_job_id_id", "dead_letter_jobs", ["job_id", "id"]),
    ("ix_webhook_deliveries_job_id_id", "webhook_deliveries", ["job_id", "id"]),
]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, columns in NEW_INDEXES:
            op.create_index(name, table, columns, postgresql_concurrently=True)
        # Superseded: (job_id, id) also serves lookups by job_id alone.
        op.drop_index("ix_webhook_deliveries_job_id", table_name="webhook_deliveries",
                      postgresql_concurrently=True)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index("ix_webhook_deliveries_job_id", "webhook_deliveries", ["job_id"],
                        postgresql_concurrently=True)
        for name, table, _ in reversed(NEW_INDEXES):
            op.drop_index(name, table_name=table, postgresql_concurrently=True)
