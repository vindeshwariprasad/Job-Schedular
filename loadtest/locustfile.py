"""Load test for the Job Scheduler API (Locust).

Simulates a typical user: register, create jobs, schedule them, list jobs and
executions (cursor pagination), preview a cron, read their stats.

Easiest: a fresh production-like stack, results saved to experiments/results/:
    python experiments/load_test.py --profile realistic   # 50 users, 1-2s think time
    python experiments/load_test.py --profile stress      # 150 users, ~no think time

Manual run against a running stack:
    locust -f loadtest/locustfile.py --headless -u 50 -r 10 --run-time 60s \
        --host http://localhost:8000

Notes:
* Every virtual user comes from the same IP, so the per-IP auth rate limit
  (AUTH_RATE_LIMIT, default 20 per 120s) must be raised for the test, or
  registrations get HTTP 429. experiments/load_test.py does this.
* Jobs are `math` / `string_manipulation` only: the test never calls an
  outside website.
* Measured results live in docs/RESULTS.md (never hard-coded here).
"""

import os
import random
import secrets
import string
import uuid

from locust import HttpUser, between, task


def random_string(length: int = 8) -> str:
    return "".join(random.choices(string.ascii_lowercase, k=length))


class JobSchedulerUser(HttpUser):
    # Default 1-2s between requests: a realistic user, and under the per-user
    # API limit (API_RATE_LIMIT, default 100 per 60s). The stress profile sets
    # LOAD_WAIT_MIN/MAX near 0 (and raises API_RATE_LIMIT on the server).
    wait_time = between(float(os.getenv("LOAD_WAIT_MIN", "1.0")), float(os.getenv("LOAD_WAIT_MAX", "2.0")))

    def on_start(self):
        username = f"load_{uuid.uuid4().hex[:12]}"
        password = "Load" + secrets.token_hex(6) + "A1"  # meets the complexity rules
        resp = self.client.post("/api/v1/auth/register", name="POST /auth/register",
                                json={"username": username, "email": f"{username}@example.com",
                                      "password": password})
        token = resp.json().get("access_token", "") if resp.status_code in (200, 201) else ""
        self.headers = {"Authorization": f"Bearer {token}"}
        self.job_ids: list[int] = []

    @task(3)
    def list_jobs(self):
        self.client.get("/api/v1/jobs", params={"size": 20}, headers=self.headers, name="GET /jobs")

    @task(2)
    def create_job(self):
        chosen = random.choice([
            {"task_type": "string_manipulation", "payload": {"input": random_string(20)}},
            {"task_type": "math", "payload": {"expression": f"{random.randint(1, 100)} + {random.randint(1, 100)}"}},
        ])
        resp = self.client.post("/api/v1/jobs", json={"name": f"Load Test Job {random_string(6)}", **chosen},
                                headers=self.headers, name="POST /jobs")
        if resp.status_code in (200, 201) and resp.json().get("id"):
            self.job_ids.append(resp.json()["id"])

    @task(2)
    def get_single_job(self):
        if self.job_ids:
            self.client.get(f"/api/v1/jobs/{random.choice(self.job_ids)}", headers=self.headers,
                            name="GET /jobs/{id}")

    @task(1)
    def create_schedule(self):
        if self.job_ids:
            job_id = self.job_ids.pop(0)  # one schedule per job (a second one is a 409 by design)
            self.client.post(f"/api/v1/jobs/{job_id}/schedule", headers=self.headers,
                             json={"cron_expression": "*/5 * * * *", "max_runs": 3},
                             name="POST /jobs/{id}/schedule")

    @task(1)
    def preview_cron(self):
        self.client.post("/api/v1/schedules/preview", json={"cron_expression": "*/15 9-17 * * mon-fri"},
                         headers=self.headers, name="POST /schedules/preview")

    @task(2)
    def list_executions(self):
        self.client.get("/api/v1/admin/dlq/executions", params={"size": 20}, headers=self.headers,
                        name="GET /admin/dlq/executions")

    @task(2)
    def get_user_stats(self):
        self.client.get("/api/v1/admin/dlq/user-stats", headers=self.headers, name="GET /admin/dlq/user-stats")

    @task(1)
    def health_check(self):
        self.client.get("/health", name="GET /health")
