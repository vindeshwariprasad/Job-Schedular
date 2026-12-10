from urllib.parse import urlparse

import httpx
from db.models.job import Job
from logging_config import get_logger
from queues.redis_client import redis_client
from utils.feature_flags import is_feature_enabled
from utils.outbound import safe_request
from utils.safe_math import evaluate_expression
from worker.circuit_breaker import CircuitBreaker

logger = get_logger("worker.executor")


def execute_job(job: Job) -> dict:
    """Route execution to the appropriate handler based on task_type."""
    logger.info(
        "Executing job, task_type=%s", job.task_type,
        extra={"job_id": job.id},
    )

    if job.task_type == "api_call":
        return _execute_api_call(job)
    elif job.task_type == "string_manipulation":
        return _execute_string(job)
    elif job.task_type == "math":
        return _execute_math(job)
    else:
        raise ValueError(f"Unknown task_type: {job.task_type}")


def _execute_api_call(job: Job) -> dict:
    """Execute an HTTP API call based on job payload.

    Expected payload:
        {
            "url": "https://httpbin.org/get",
            "method": "GET" | "POST" | "PUT" | "DELETE",
            "headers": {"Authorization": "Bearer ..."},  # optional
            "body": {"key": "value"},                     # optional
            "timeout": 30                                 # optional, seconds
        }
    """
    payload = job.payload
    url = payload.get("url", "")
    method = payload.get("method", "GET").upper()
    headers = payload.get("headers", {})
    body = payload.get("body")
    timeout = payload.get("timeout", 30)

    if not url:
        raise ValueError("api_call payload must contain a non-empty 'url' field")

    # Extract domain for circuit breaker
    parsed = urlparse(url)
    endpoint = parsed.netloc or url

    cb_enabled = is_feature_enabled("CIRCUIT_BREAKER_ENABLED", redis_client)
    circuit: CircuitBreaker | None = None
    if cb_enabled:
        # Circuit breaker check (raises CircuitOpenError if open)
        circuit = CircuitBreaker(endpoint, redis_client)
        circuit.check()

    logger.info(
        "Executing %s %s", method, url,
        extra={"job_id": job.id},
    )

    # Default headers
    request_headers = {
        "Content-Type": "application/json",
        "User-Agent": "JobScheduler/1.0",
    }
    request_headers.update(headers)

    # For POST/PUT, provide a sample body if none given
    if method in ("POST", "PUT") and not body:
        body = {"title": f"Job {job.id} execution", "userId": 1}

    try:
        # Refuses private/internal destinations (BlockedDestinationError,
        # permanent - not a circuit-breaker failure) and pins the vetted IP.
        response = safe_request(
            method, url,
            source="job",
            timeout=timeout,
            headers=request_headers,
            json=body if body else None,
        )
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        if circuit:
            circuit.record_failure()
        raise RuntimeError(f"Connection failed for {url}: {e}") from e

    logger.info(
        "API call completed, status=%d", response.status_code,
        extra={"job_id": job.id},
    )

    if response.status_code >= 500:
        # Server error — record as circuit breaker failure
        if circuit:
            circuit.record_failure()
        raise RuntimeError(
            f"API call failed: {response.status_code} {response.text[:500]}"
        )

    if response.status_code >= 400:
        # Client error (4xx) — NOT a circuit breaker failure
        raise RuntimeError(
            f"API call failed: {response.status_code} {response.text[:500]}"
        )

    # Success — reset circuit breaker
    if circuit:
        circuit.record_success()
    return {"status_code": response.status_code, "body": response.text[:1000]}


def _execute_string(job: Job) -> dict:
    """Return the uppercase version of the input string.

    Expected payload:
        {
            "input": "hello world"
        }
    """
    payload = job.payload
    text = payload.get("input", "")

    if not isinstance(text, str) or not text.strip():
        raise ValueError("Payload must contain a non-empty 'input' string")

    result = text.upper()

    logger.info(
        "String manipulation completed, input_len=%d",
        len(text),
        extra={"job_id": job.id},
    )

    return {"input": text, "output": result}


def _execute_math(job: Job) -> dict:
    """Evaluate a safe math expression and return the result.

    Uses utils.safe_math for sandboxed, size-bounded evaluation. Supports:
        Operators:  + - * / // ** %
        Functions:  abs, round, min, max, int, float

    Expected payload:
        {
            "expression": "2 + 3 * (4 - 1)"
        }
    """
    payload = job.payload
    expression = payload.get("expression", "")

    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("Payload must contain a non-empty 'expression' string")

    result = evaluate_expression(expression)

    logger.info(
        "Math evaluation completed: %s = %s",
        expression, result,
        extra={"job_id": job.id},
    )

    return {"expression": expression, "result": result}
