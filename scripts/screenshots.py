"""Capture the README screenshots from a real, freshly started stack.

What it does:
1. Starts the Docker Compose stack (incl. the frontend) in a throwaway project
   with random secrets (see experiments/lab.py: Stack). Nothing is written to
   the repo except the images.
2. Creates demo data THROUGH THE REAL API as a demo user (example.com only):
   scheduled math / string / HTTP jobs, a job whose HTTP target can't resolve
   (so it retries and lands in the dead letter queue), a dependent job.
   For the timeline shot it plants what a CRASHED worker leaves behind (a
   RUNNING execution whose heartbeat stopped 5 minutes ago); the real watchdog
   then recovers it and a real worker finishes it - the same technique as
   experiments/backpressure.py.
3. Waits for the scheduler and worker to really run them.
4. Logs in through the UI with Playwright (headless Chromium) and saves fixed-
   size screenshots to docs/images/.

Re-run whenever the UI changes, so screenshots never go stale:
    pip install playwright && python -m playwright install chromium   # dev-only, once
    python scripts/screenshots.py

Requires Docker. Takes ~6 minutes (image build + waiting for real job runs).
"""

from __future__ import annotations

import secrets
import sys
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "experiments"))

import httpx  # noqa: E402
from lab import Stack, wait_for  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

OUT = REPO / "docs" / "images"
VIEWPORT = {"width": 1440, "height": 900}


def create_demo_data(api: str) -> dict:
    password = "Demo" + secrets.token_hex(8) + "A1"
    c = httpx.Client(base_url=f"{api}/api/v1", timeout=30)
    r = c.post("/auth/register", json={"username": "demo", "email": "demo@example.com", "password": password})
    r.raise_for_status()
    c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"

    def job(name, task_type, payload, priority="MEDIUM", cron=None, max_runs=None, **extra):
        j = c.post("/jobs", json={"name": name, "task_type": task_type, "payload": payload,
                                  "priority": priority, **extra})
        j.raise_for_status()
        jid = j.json()["id"]
        if cron:
            body = {"cron_expression": cron, **({"max_runs": max_runs} if max_runs else {})}
            c.post(f"/jobs/{jid}/schedule", json=body).raise_for_status()
        return jid

    ids = {
        "revenue": job("Daily revenue rollup", "math", {"expression": "1250 * 12 + 480"}, "HIGH",
                       "* * * * *", 3),
        "names": job("Normalize customer names", "string_manipulation", {"input": "ada lovelace"}, "MEDIUM",
                     "* * * * *", 3),
        "health": job("Status page health check", "api_call", {"url": "https://example.com/", "method": "GET"},
                      "LOW", "* * * * *", 1),
        "partner": job("Sync partner inventory", "api_call",
                       {"url": "https://partner-api.example.invalid/inventory", "method": "GET"}, "HIGH",
                       "* * * * *", 1),
        "weekly": job("Weekly cleanup report", "math", {"expression": "7 * 24"}, "MEDIUM", "0 9 * * mon"),
        "business": job("Business-hours sync", "string_manipulation", {"input": "sync window"}, "LOW"),
    }
    ids["publish"] = job("Publish dashboard", "math", {"expression": "100 / 4"}, "MEDIUM",
                         depends_on_job_ids=[ids["revenue"]])
    ids["invoice"] = job("Nightly invoice export", "math", {"expression": "3 * 41 + 9"}, "HIGH")
    return {"password": password, "ids": ids}


def plant_crashed_run(stack: Stack, job_id: int) -> str:
    """Leave the state a worker that died mid-job leaves: RUNNING, heartbeat stale."""
    # Every value below is generated here (int id, fresh UUIDs), never user input.
    job_id, ex, trace, lease = int(job_id), str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    stack.psql(
        "INSERT INTO executions (job_id, execution_id, trace_id, status, attempt, started_at, worker_id, "  # nosec B608
        f"heartbeat_at, lease_token) VALUES ({job_id}, '{ex}', '{trace}', 'RUNNING', 1, "
        f"now() - interval '5 min', 'worker-7f3a:1:a1b2', now() - interval '5 min', '{lease}');"
        "INSERT INTO execution_events (execution_id, event_type, metadata_json, created_at) VALUES "
        f"('{ex}', 'CREATED', '{{\"job_id\": {job_id}}}', now() - interval '301 seconds'), "
        f"('{ex}', 'STARTED', '{{\"job_id\": {job_id}, \"attempt\": 1}}', now() - interval '300 seconds');")
    return ex


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with Stack("shots", frontend=True, AUTH_RATE_LIMIT=1000) as stack:
        data = create_demo_data(stack.base)
        stack.psql("UPDATE users SET role='ADMIN' WHERE username='demo'")  # all dashboard widgets visible
        crashed = plant_crashed_run(stack, data["ids"]["invoice"])
        print("demo data created; waiting for real runs (scheduled at the next minute)...", flush=True)
        ok = wait_for(lambda: int(stack.psql("SELECT count(*) FROM executions WHERE status='SUCCESS'") or 0) >= 7
                      and int(stack.psql("SELECT count(*) FROM dead_letter_jobs") or 0) >= 1
                      # crashed is a UUID generated by plant_crashed_run
                      and stack.psql(f"SELECT status FROM executions WHERE execution_id='{crashed}'")  # nosec B608
                      == "SUCCESS",
                      300, 3)
        print("runs finished" if ok else "WARNING: not all runs finished in time", flush=True)
        if not wait_for(lambda: httpx.get(f"{stack.frontend}/", timeout=3).status_code == 200, 60, 1):
            raise RuntimeError("frontend did not come up")

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            # UTC + en-US: images never reveal the capturing machine's time zone or locale.
            page = browser.new_page(viewport=VIEWPORT, color_scheme="light", timezone_id="UTC", locale="en-US")

            def shot(name: str) -> None:
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(800)  # let charts finish animating
                page.screenshot(path=str(OUT / f"{name}.png"))
                print(f"saved docs/images/{name}.png", flush=True)

            page.goto(f"{stack.frontend}/login")
            page.get_by_placeholder("Enter your username").fill("demo")
            page.get_by_placeholder("Enter your password").fill(data["password"])
            page.locator("button[type=submit]").click()
            page.wait_for_url("**/dashboard")
            page.get_by_text("Welcome back!").wait_for(state="hidden", timeout=15000)  # login toast
            page.get_by_text("Total Executions").wait_for(timeout=30000)  # real data, not loading skeletons
            page.get_by_text("SUCCESS").first.wait_for(timeout=30000)
            shot("dashboard")

            page.goto(f"{stack.frontend}/jobs")
            shot("jobs")

            page.goto(f"{stack.frontend}/jobs/{data['ids']['business']}")
            page.get_by_label("Custom cron expression").check()
            page.get_by_role("textbox", name="Cron expression").fill("*/15 9-17 * * mon-fri")
            page.wait_for_timeout(1200)  # debounced live preview
            shot("job-detail-cron-preview")

            page.goto(f"{stack.frontend}/executions")
            page.wait_for_load_state("networkidle")
            result = page.get_by_title("Show full result").filter(has_text="1250 * 12 + 480").first
            if result.count():
                result.click()
            shot("executions-result")

            page.get_by_role("button", name=f"Show timeline for {crashed}").click()
            page.get_by_text("Recovered (worker lost)").wait_for(timeout=15000)
            page.get_by_text("Recovered (worker lost)").scroll_into_view_if_needed()
            shot("execution-timeline")

            page.goto(f"{stack.frontend}/dlq")
            page.get_by_text("Replay").first.wait_for(timeout=15000)  # the list really loaded
            shot("dlq")
            browser.close()
    print(f"done: {len(list(OUT.glob('*.png')))} images in docs/images/")


if __name__ == "__main__":
    main()
