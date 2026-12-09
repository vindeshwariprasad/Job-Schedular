"""Seed the database with sample data for development.

Usage:
    PYTHONPATH=app python seed.py

Requires DATABASE_URL to be set (via .env or environment variable).
Uses the sync engine (psycopg2) since this is a standalone script.
"""

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta

from auth import hash_password
from db.models.audit_log import AuditLog
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution
from db.models.execution_event import ExecutionEvent
from db.models.job import Job
from db.models.job_dependency import JobDependency
from db.models.retry_policy import RetryPolicy
from db.models.schedule import Schedule, ScheduleStatus
from db.models.user import User, UserRole
from db.models.webhook_delivery import WebhookDelivery
from db.session import SessionLocal


def seed():
    db = SessionLocal()
    try:
        # Check if already seeded
        existing = db.query(User).filter(User.username == "admin").first()
        if existing:
            print("Database already seeded (admin user exists). Skipping.")
            sys.exit(0)

        now = datetime.now(UTC)

        # ── 1. Users ──
        admin = User(
            username="admin",
            email="admin@example.com",
            hashed_password=hash_password("Admin123!"),
            role=UserRole.ADMIN.value,
        )
        alice = User(
            username="alice",
            email="alice@example.com",
            hashed_password=hash_password("Alice123!"),
            role=UserRole.USER.value,
        )
        db.add_all([admin, alice])
        db.flush()
        print(f"  Created users: admin (id={admin.id}), alice (id={alice.id})")

        # ── 2. Jobs ──
        jobs_data = [
            {
                "user_id": admin.id,
                "name": "Fetch Weather API",
                "task_type": "api_call",
                "payload": {"url": "https://api.example.com/weather", "method": "GET"},
                "priority": "HIGH",
                "rate_limit_per_min": 30,
                "webhook_url": "https://hooks.example.com/weather",
            },
            {
                "user_id": admin.id,
                "name": "Process Report Data",
                "task_type": "string_manipulation",
                "payload": {"input": "Hello World"},
                "priority": "MEDIUM",
                "rate_limit_per_min": 60,
            },
            {
                "user_id": alice.id,
                "name": "Calculate Metrics",
                "task_type": "math",
                "payload": {"expression": "2 + 2 * 10"},
                "priority": "LOW",
                "rate_limit_per_min": 120,
            },
            {
                "user_id": alice.id,
                "name": "Sync External Data",
                "task_type": "api_call",
                "payload": {"url": "https://api.example.com/sync", "method": "POST"},
                "priority": "HIGH",
                "rate_limit_per_min": 10,
                "webhook_url": "https://hooks.example.com/sync",
            },
            {
                "user_id": alice.id,
                "name": "Nightly Cleanup",
                "task_type": "string_manipulation",
                "payload": {"input": "cleanup task"},
                "priority": "LOW",
                "rate_limit_per_min": 60,
            },
        ]
        jobs = []
        for jd in jobs_data:
            job = Job(**jd)
            db.add(job)
            jobs.append(job)
        db.flush()
        print(f"  Created {len(jobs)} jobs")

        # ── 3. Retry Policies ──
        for job in jobs[:3]:
            db.add(RetryPolicy(job_id=job.id, max_retries=3, base_delay_seconds=30))

        # ── 4. Job Dependencies ──
        db.add(JobDependency(job_id=jobs[1].id, depends_on_job_id=jobs[0].id))
        db.add(JobDependency(job_id=jobs[4].id, depends_on_job_id=jobs[2].id))
        db.flush()
        print("  Created retry policies and job dependencies")

        # ── 5. Schedules ──
        schedules = [
            Schedule(
                job_id=jobs[0].id,
                cron_expression="*/5 * * * *",
                next_run_at=now + timedelta(minutes=5),
                status=ScheduleStatus.ACTIVE,
                max_runs=None,
                run_count=12,
            ),
            Schedule(
                job_id=jobs[2].id,
                cron_expression="0 */6 * * *",
                next_run_at=None,
                status=ScheduleStatus.PAUSED,
                max_runs=100,
                run_count=45,
            ),
            Schedule(
                job_id=jobs[4].id,
                cron_expression="0 2 * * *",
                next_run_at=None,
                status=ScheduleStatus.COMPLETED,
                max_runs=30,
                run_count=30,
            ),
        ]
        db.add_all(schedules)
        db.flush()
        print("  Created 3 schedules (active, paused, completed)")

        # ── 6. Executions ──
        statuses = (
            ["SUCCESS"] * 10
            + ["FAILED"] * 5
            + ["RUNNING"] * 2
            + ["PENDING"] * 2
            + ["BLOCKED"] * 1
        )
        executions = []
        for i, status in enumerate(statuses):
            job = jobs[i % len(jobs)]
            exec_id = str(uuid.uuid4())
            trace_id = str(uuid.uuid4())
            started = now - timedelta(hours=20 - i)
            finished = (
                started + timedelta(seconds=i * 3 + 1)
                if status in ("SUCCESS", "FAILED")
                else None
            )
            error_msg = (
                f"Connection timeout after {i + 1} retries"
                if status == "FAILED"
                else None
            )

            execution = Execution(
                job_id=job.id,
                execution_id=exec_id,
                trace_id=trace_id,
                status=status,
                attempt=1 if status != "FAILED" else min(i, 3),
                schedule_delay_seconds=round(0.5 * i, 2) if status == "SUCCESS" else None,
                started_at=started if status not in ("PENDING", "BLOCKED") else None,
                finished_at=finished,
                error=error_msg,
            )
            db.add(execution)
            executions.append((execution, exec_id))
        db.flush()
        print(f"  Created {len(executions)} executions")

        # ── 7. Execution Events ──
        event_count = 0
        for execution, exec_id in executions:
            db.add(ExecutionEvent(
                execution_id=exec_id,
                event_type="CREATED",
                metadata_json=json.dumps({"job_id": execution.job_id}),
            ))
            event_count += 1

            if execution.status in ("RUNNING", "SUCCESS", "FAILED"):
                db.add(ExecutionEvent(
                    execution_id=exec_id,
                    event_type="STARTED",
                    metadata_json=json.dumps({"attempt": execution.attempt}),
                ))
                event_count += 1

            if execution.status == "SUCCESS":
                db.add(ExecutionEvent(
                    execution_id=exec_id,
                    event_type="SUCCEEDED",
                ))
                event_count += 1

            if execution.status == "FAILED":
                db.add(ExecutionEvent(
                    execution_id=exec_id,
                    event_type="FAILED",
                    metadata_json=json.dumps({"error": execution.error}),
                ))
                db.add(ExecutionEvent(
                    execution_id=exec_id,
                    event_type="DLQ",
                    metadata_json=json.dumps({"reason": "max retries exceeded"}),
                ))
                event_count += 2

            if execution.status == "BLOCKED":
                db.add(ExecutionEvent(
                    execution_id=exec_id,
                    event_type="BLOCKED",
                    metadata_json=json.dumps({"reason": "dependency not met"}),
                ))
                event_count += 1

        print(f"  Created {event_count} execution events")

        # ── 8. Dead Letter Queue ──
        failed_execs = [(e, eid) for e, eid in executions if e.status == "FAILED"]
        for execution, exec_id in failed_execs[:5]:
            db.add(DeadLetterJob(
                job_id=execution.job_id,
                execution_id=exec_id,
                payload={"original": "payload", "attempt": execution.attempt},
                error=execution.error,
            ))
        print("  Created 5 DLQ entries")

        # ── 9. Audit Log ──
        audit_entries = [
            AuditLog(
                user_id=admin.id,
                action="CREATE_JOB",
                resource_type="job",
                resource_id=str(jobs[0].id),
                detail=f"Created job '{jobs[0].name}'",
                ip_address="127.0.0.1",
            ),
            AuditLog(
                user_id=admin.id,
                action="CREATE_SCHEDULE",
                resource_type="schedule",
                resource_id=str(jobs[0].id),
                detail=f"Created schedule for job {jobs[0].id}",
                ip_address="127.0.0.1",
            ),
            AuditLog(
                user_id=alice.id,
                action="CREATE_JOB",
                resource_type="job",
                resource_id=str(jobs[2].id),
                detail=f"Created job '{jobs[2].name}'",
                ip_address="192.168.1.100",
            ),
            AuditLog(
                user_id=admin.id,
                action="CHANGE_USER_ROLE",
                resource_type="user",
                resource_id=str(alice.id),
                detail=f"Changed user {alice.id} role: USER -> USER",
                ip_address="127.0.0.1",
            ),
            AuditLog(
                user_id=admin.id,
                action="TOGGLE_FEATURE",
                resource_type="feature_flag",
                resource_id="circuit_breaker",
                detail="Changed circuit_breaker: true -> false",
                ip_address="127.0.0.1",
            ),
        ]
        db.add_all(audit_entries)
        print(f"  Created {len(audit_entries)} audit log entries")

        # ── 10. Webhook Deliveries ──
        webhook_jobs = [j for j in jobs if j.webhook_url]
        success_execs = [(e, eid) for e, eid in executions if e.status == "SUCCESS"][:3]
        for i, (execution, exec_id) in enumerate(success_execs):
            wh_job = webhook_jobs[i % len(webhook_jobs)]
            db.add(WebhookDelivery(
                job_id=wh_job.id,
                execution_id=exec_id,
                webhook_url=wh_job.webhook_url,
                payload=json.dumps({"execution_id": exec_id, "status": "SUCCESS"}),
                status="DELIVERED" if i < 2 else "FAILED",
                attempt=1 if i < 2 else 3,
                max_attempts=5,
                delivered_at=now if i < 2 else None,
                last_error=None if i < 2 else "Connection refused",
                http_status_code=200 if i < 2 else None,
            ))
        print("  Created webhook delivery records")

        db.commit()
        print("\nSeed completed successfully!")

    except Exception as e:
        db.rollback()
        print(f"\nSeed failed: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed()
