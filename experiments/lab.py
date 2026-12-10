"""Shared toolkit for the experiments in this folder.

Every experiment runs against a FRESH, isolated environment so its numbers are
reproducible and never depend on leftover data:

* ``Infra``: new Postgres 16 + Redis 7 containers (random password, random free
  ports), migrated to the current schema, removed afterwards.
* ``AppProcess``: real ``worker`` / ``scheduler`` / API processes started from
  this repo's code, with per-experiment settings, logging to ``.logs/``.
* ``Stack``: the Docker Compose stack in a production-like setup (gunicorn
  API), for the load and pool experiments.
* ``Report``: PASS/FAIL checks plus the measured numbers, saved as
  ``results/<experiment>.json`` (timestamp, git commit, machine, settings).

No secrets are stored: passwords and JWT keys are generated per run.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "app"
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
LOGS = HERE / ".logs"


# ----------------------------------------------------------------- helpers
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(pred: Callable[[], Any], timeout: float, interval: float = 0.2) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with contextlib.suppress(Exception):
            if pred():
                return True
        time.sleep(interval)
    with contextlib.suppress(Exception):
        return bool(pred())
    return False


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    # Fixed argv lists built in this folder (docker/python/git); never a shell, never user input.
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)  # nosec B603


def metric(text: str, name: str, labels: str = "") -> float | None:
    """Value of one Prometheus sample, e.g. metric(t, "db_pool_capacity", '{pool="async",service="api"}')."""
    for line in text.splitlines():
        m = re.match(rf"^{re.escape(name)}(\{{[^}}]*\}})? (\S+)$", line)
        if m and (m.group(1) or "") == labels:
            return float(m.group(2))
    return None


def metrics_at(port: int) -> str:
    import urllib.request
    url = f"http://127.0.0.1:{port}/metrics"  # always plain http to localhost
    return urllib.request.urlopen(url, timeout=3).read().decode()  # nosec B310


def git_commit() -> str:
    r = run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO)
    dirty = run(["git", "status", "--porcelain", "--", "app"], cwd=REPO).stdout.strip()
    return (r.stdout.strip() or "unknown") + ("+uncommitted-app-changes" if dirty else "")


def machine() -> dict:
    info = {"os": platform.platform(), "python": platform.python_version(),
            "cpu": platform.processor() or platform.machine(), "logical_cpus": os.cpu_count()}
    d = run(["docker", "info", "--format", "{{.ServerVersion}}|{{.NCPU}}|{{.MemTotal}}"])
    if d.returncode == 0 and "|" in d.stdout:
        ver, ncpu, mem = d.stdout.strip().split("|")
        info["docker"] = {"version": ver, "cpus": int(ncpu), "memory_gb": round(int(mem) / 2**30, 1)}
    return info


# ----------------------------------------------------------------- report
class Report:
    """Collects checks and measured numbers; prints them and saves JSON."""

    def __init__(self, name: str, proves: str):
        self.name, self.proves = name, proves
        self.checks: list[dict] = []
        self.numbers: dict[str, dict] = {}
        self.settings: dict[str, Any] = {}
        self.started = datetime.now(UTC)
        print(f"\n=== {name}: {proves}", flush=True)

    def check(self, name: str, ok: bool, info: str = "") -> bool:
        ok = bool(ok)
        self.checks.append({"check": name, "pass": ok, "info": info})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({info})" if info else ""), flush=True)
        return ok

    def number(self, key: str, value: Any, unit: str = "", note: str = "") -> None:
        self.numbers[key] = {"value": value, "unit": unit, "note": note}
        print(f"[NUM ] {key} = {value}{(' ' + unit) if unit else ''}" + (f"  - {note}" if note else ""), flush=True)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c["pass"] for c in self.checks)

    def save(self) -> Path:
        RESULTS.mkdir(exist_ok=True)
        out = RESULTS / f"{self.name}.json"
        out.write_text(json.dumps({
            "experiment": self.name, "proves": self.proves, "passed": self.ok,
            "checks_passed": sum(c["pass"] for c in self.checks), "checks_total": len(self.checks),
            "started_utc": self.started.isoformat(timespec="seconds"),
            "duration_s": round((datetime.now(UTC) - self.started).total_seconds(), 1),
            "git_commit": git_commit(), "machine": machine(), "settings": self.settings,
            "numbers": self.numbers, "checks": self.checks,
        }, indent=2) + "\n", encoding="utf-8")
        verdict = "PASSED" if self.ok else "FAILED"
        print(f"=== {self.name} {verdict}: {sum(c['pass'] for c in self.checks)}/{len(self.checks)} checks"
              f" -> {out.relative_to(REPO)}", flush=True)
        return out

    def exit(self) -> None:
        self.save()
        sys.exit(0 if self.ok else 1)


# ----------------------------------------------------------------- infra
class Infra:
    """Fresh Postgres + Redis containers, migrated; removed on exit."""

    def __init__(self, tag: str):
        rid = uuid.uuid4().hex[:6]
        self.pg_name, self.redis_name = f"jsexp-{tag}-pg-{rid}", f"jsexp-{tag}-redis-{rid}"
        self.pg_port, self.redis_port = free_port(), free_port()
        self.password = secrets.token_hex(12)
        self.db = "job_scheduler"

    @property
    def database_url(self) -> str:
        return f"postgresql+asyncpg://postgres:{self.password}@127.0.0.1:{self.pg_port}/{self.db}"

    @property
    def redis_url(self) -> str:
        return f"redis://127.0.0.1:{self.redis_port}/0"

    def __enter__(self) -> Infra:
        r1 = run(["docker", "run", "-d", "--rm", "--name", self.pg_name, "-e", f"POSTGRES_PASSWORD={self.password}",
                  "-e", f"POSTGRES_DB={self.db}", "-p", f"127.0.0.1:{self.pg_port}:5432", "postgres:16-alpine"])
        r2 = run(["docker", "run", "-d", "--rm", "--name", self.redis_name,
                  "-p", f"127.0.0.1:{self.redis_port}:6379", "redis:7-alpine"])
        if r1.returncode or r2.returncode:
            self.__exit__(None, None, None)
            raise RuntimeError(f"could not start containers: {r1.stderr or r2.stderr}")
        ready = wait_for(lambda: run(["docker", "exec", self.pg_name, "pg_isready", "-U", "postgres", "-d", self.db])
                         .returncode == 0 and self._sql_ok(), 60, 0.5)
        if not ready:
            raise RuntimeError("postgres did not become ready")
        mig = run([sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"], cwd=REPO,
                  env={**os.environ, "DATABASE_URL": self.database_url, "PYTHONPATH": str(APP)})
        if mig.returncode:
            raise RuntimeError("migrations failed:\n" + mig.stderr[-2000:])
        import psycopg2
        import redis
        self.conn = psycopg2.connect(host="127.0.0.1", port=self.pg_port, user="postgres",
                                     password=self.password, dbname=self.db)
        self.conn.autocommit = True
        self.redis = redis.Redis(host="127.0.0.1", port=self.redis_port, decode_responses=True)
        return self

    def _sql_ok(self) -> bool:
        return run(["docker", "exec", self.pg_name, "psql", "-U", "postgres", "-d", self.db, "-tAc",
                    "select 1"]).stdout.strip() == "1"

    def __exit__(self, *exc) -> None:
        with contextlib.suppress(Exception):
            self.conn.close()
        run(["docker", "unpause", self.redis_name])
        run(["docker", "rm", "-f", self.pg_name, self.redis_name])

    # -- data helpers (direct SQL: bypasses the API on purpose, e.g. for
    #    rows the API would refuse or that simulate a crashed worker)
    def sql(self, query: str, params: tuple = ()) -> list[tuple]:
        with self.conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else []

    def one(self, query: str, params: tuple = ()) -> Any:
        rows = self.sql(query, params)
        return rows[0][0] if rows and len(rows[0]) == 1 else (rows[0] if rows else None)

    def user(self, name: str | None = None, role: str = "USER") -> int:
        name = name or "u" + uuid.uuid4().hex[:8]
        return self.one("INSERT INTO users (username, email, hashed_password, role) VALUES (%s, %s, 'x', %s) "
                        "RETURNING id", (name, f"{name}@example.com", role))

    def job(self, user_id: int, payload: dict, task_type: str = "api_call", name: str = "job",
            priority: str = "MEDIUM", webhook_url: str | None = None) -> int:
        return self.one("INSERT INTO jobs (user_id, name, task_type, payload, priority, rate_limit_per_min, "
                        "is_active, webhook_url) VALUES (%s, %s, %s, %s, %s, 60, true, %s) RETURNING id",
                        (user_id, name, task_type, json.dumps(payload), priority, webhook_url))

    def enqueue(self, job_id: int, execution_id: str | None = None, priority: str = "medium",
                push: bool = True) -> str:
        execution_id = execution_id or f"exp-{uuid.uuid4().hex[:10]}"
        self.sql("INSERT INTO executions (job_id, execution_id, trace_id, status, attempt) "
                 "VALUES (%s, %s, %s, 'PENDING', 1)", (job_id, execution_id, execution_id))
        if push:
            self.redis.lpush(f"queue:ready:{priority}",
                             json.dumps({"execution_id": execution_id, "job_id": job_id, "trace_id": execution_id}))
        return execution_id

    def status(self, execution_id: str) -> tuple:
        return self.one("SELECT status, attempt, worker_id FROM executions WHERE execution_id=%s", (execution_id,))

    def events(self, execution_id: str) -> list[str]:
        return [r[0] for r in self.sql("SELECT event_type FROM execution_events WHERE execution_id=%s ORDER BY id",
                                       (execution_id,))]

    def pause_redis(self) -> None:
        run(["docker", "pause", self.redis_name])

    def unpause_redis(self) -> None:
        run(["docker", "unpause", self.redis_name])


# ----------------------------------------------------------------- processes
class AppProcess:
    """A real worker / scheduler / API process from this repo, logging to .logs/."""

    def __init__(self, label: str, argv: list[str], env: dict[str, str], experiment: str):
        LOGS.mkdir(exist_ok=True)
        self.label = label
        self.log_path = LOGS / f"{experiment}-{label}.log"
        self._log = open(self.log_path, "w", encoding="utf-8", errors="replace")  # noqa: SIM115
        # Repo modules (Bandit B603 reviewed).
        self.proc = subprocess.Popen([sys.executable, *argv], cwd=APP, env=env,  # nosec B603
                                     stdout=self._log, stderr=subprocess.STDOUT)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        """Hard kill: no graceful shutdown (simulates a crash / OOM kill)."""
        self.proc.kill()
        self.proc.wait()

    def stop(self) -> None:
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._log.close()

    def logs(self) -> str:
        if not self._log.closed:
            self._log.flush()
        return self.log_path.read_text(encoding="utf-8", errors="replace")


class Lab:
    """Starts app processes against an Infra; stops them all on exit."""

    def __init__(self, infra: Infra, experiment: str, **settings: Any):
        self.infra, self.experiment = infra, experiment
        self.procs: list[AppProcess] = []
        self.base_env = {
            **os.environ,
            "DATABASE_URL": infra.database_url, "REDIS_URL": infra.redis_url,
            "JWT_SECRET_KEY": secrets.token_hex(32), "PYTHONUNBUFFERED": "1",
            "CANARY_INTERVAL_SECONDS": "3600",
            # The experiments' job target is a local HTTP server; allow ONLY that
            # address through the SSRF guard (the SSRF experiment overrides this).
            "OUTBOUND_ALLOWED_HOSTS": "127.0.0.1",
            **{k: str(v) for k, v in settings.items()},
        }

    def _start(self, label: str, argv: list[str], **env: Any) -> AppProcess:
        p = AppProcess(label, argv, {**self.base_env, **{k: str(v) for k, v in env.items()}}, self.experiment)
        self.procs.append(p)
        return p

    def worker(self, label: str = "worker", **env: Any) -> tuple[AppProcess, int]:
        port = free_port()
        return self._start(label, ["-m", "worker.main"], METRICS_PORT=port, SERVICE_NAME="worker", **env), port

    def scheduler(self, label: str = "scheduler", **env: Any) -> tuple[AppProcess, int]:
        port = free_port()
        return self._start(label, ["-m", "scheduler.main"], METRICS_PORT=port, SERVICE_NAME="scheduler", **env), port

    def api(self, label: str = "api", **env: Any) -> tuple[AppProcess, str]:
        port = free_port()
        p = self._start(label, ["-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
                        SERVICE_NAME="api", **env)
        base = f"http://127.0.0.1:{port}"
        import httpx
        if not wait_for(lambda: httpx.get(f"{base}/health", timeout=2).status_code < 500, 60, 0.5):
            raise RuntimeError(f"API did not start; see {p.log_path}")
        return p, base

    def all_logs(self) -> str:
        return "\n".join(p.logs() for p in self.procs)

    def __enter__(self) -> Lab:
        return self

    def __exit__(self, *exc) -> None:
        for p in self.procs:
            p.stop()


def no_tracebacks(report: Report, lab: Lab) -> None:
    logs = lab.all_logs()
    first = next((ln for ln in logs.splitlines() if "Traceback" in ln), "")
    report.check("no tracebacks in any process log", "Traceback" not in logs, first)


# ----------------------------------------------------------------- target server
class TargetServer:
    """Local HTTP server used as a job / webhook target.

    ``behaviour(path, hit_number) -> (status, delay_seconds)`` decides each reply.
    """

    def __init__(self, behaviour: Callable[[str, int], tuple[int, float]]):
        self.hits: dict[str, int] = {}
        self.times: dict[str, list[float]] = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _serve(self):
                key = self.path.strip("/").split("/")[0]
                with lock:
                    outer.hits[key] = outer.hits.get(key, 0) + 1
                    outer.times.setdefault(key, []).append(time.time())
                    n = outer.hits[key]
                status, delay = behaviour(self.path, n)
                time.sleep(delay)
                with contextlib.suppress(OSError):  # the caller may have died meanwhile
                    self.send_response(status)
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')

            do_GET = do_POST = _serve  # noqa: N815

            def log_message(self, *a):
                pass

        lock = threading.Lock()
        self.port = free_port()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}/{path.lstrip('/')}"

    def __enter__(self) -> TargetServer:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()


# ----------------------------------------------------------------- compose stack
class Stack:
    """Docker Compose stack in a production-like setup (gunicorn API).

    Settings go to a temporary env file OUTSIDE the repo; nothing secret is
    written into the repository. Everything is removed on exit.
    """

    SERVICES = ("postgres", "redis", "migrate", "api", "worker", "scheduler")

    def __init__(self, tag: str, *, frontend: bool = False, **settings: Any):
        self.project = f"jsexp-{tag}-{uuid.uuid4().hex[:6]}"
        self.api_port, self.worker_metrics, self.scheduler_metrics = free_port(), free_port(), free_port()
        self.frontend_port = free_port()
        self.services = [*self.SERVICES, *(["frontend"] if frontend else [])]
        self.password = secrets.token_hex(12)
        self.tmp = Path(tempfile.mkdtemp(prefix="jsexp-"))
        example = (REPO / ".env.docker.example").read_text(encoding="utf-8")
        env = re.sub(r"postgres:postgres@", f"postgres:{self.password}@", example)
        env = re.sub(r"(?m)^JWT_SECRET_KEY=.*$", f"JWT_SECRET_KEY={secrets.token_hex(32)}", env)
        for k, v in settings.items():
            env = re.sub(rf"(?m)^{k}=.*\n?", "", env)
            env += f"\n{k}={v}"
        self.env_file = self.tmp / "experiment.env"
        self.env_file.write_text(env + "\n", encoding="utf-8")
        override = (HERE / "compose.experiments.yml").read_text(encoding="utf-8")
        override = override.replace("${EXP_ENV_FILE}", self.env_file.as_posix())
        self.override = self.tmp / "compose.override.yml"
        self.override.write_text(override, encoding="utf-8")
        self.compose = ["docker", "compose", "-p", self.project, "-f", str(REPO / "docker-compose.yml"),
                        "-f", str(self.override)]
        self.env = {**os.environ, "POSTGRES_PASSWORD": self.password, "EXP_API_PORT": str(self.api_port),
                    "EXP_WORKER_METRICS": str(self.worker_metrics),
                    "EXP_SCHEDULER_METRICS": str(self.scheduler_metrics),
                    "EXP_FRONTEND_PORT": str(self.frontend_port)}

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.api_port}"

    @property
    def frontend(self) -> str:
        return f"http://127.0.0.1:{self.frontend_port}"

    def psql(self, sql: str) -> str:
        """Run SQL inside the stack's Postgres container."""
        return self.dc("exec", "-T", "postgres", "psql", "-U", "postgres", "-d", "job_scheduler",
                       "-tAc", sql).stdout.strip()

    def dc(self, *args: str, timeout: float = 900) -> subprocess.CompletedProcess:
        return run([*self.compose, *args], cwd=REPO, env=self.env, timeout=timeout)

    def __enter__(self) -> Stack:
        up = self.dc("up", "-d", "--build", *self.services)
        if up.returncode:
            self.__exit__(None, None, None)
            raise RuntimeError("compose up failed:\n" + up.stderr[-3000:])
        import httpx
        if not wait_for(lambda: httpx.get(f"{self.base}/health", timeout=3).json()["status"] == "healthy", 180, 1):
            raise RuntimeError("stack did not become healthy:\n" + self.dc("logs", "--tail", "80").stdout[-3000:])
        return self

    def container(self, service: str) -> str:
        return self.dc("ps", "-q", service).stdout.strip()

    def __exit__(self, *exc) -> None:
        self.dc("down", "-v", "--rmi", "local", timeout=300)
        shutil.rmtree(self.tmp, ignore_errors=True)
