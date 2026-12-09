import ipaddress
import re
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ALLOWED_TASK_TYPES = {"api_call", "string_manipulation", "math"}
ALLOWED_METHODS = {"GET", "POST", "PUT", "DELETE"}
ALLOWED_PRIORITIES = {"HIGH", "MEDIUM", "LOW"}
_SAFE_STRING_RE = re.compile(r"^[a-zA-Z\s]+$")
_SAFE_MATH_RE = re.compile(r"^[\d\s\+\-\*/\(\)\.]+$")

# Private/reserved hostnames to block for SSRF protection
_SSRF_BLOCKED_HOSTNAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}  # noqa: S104


class JobCreate(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "example": {
            "name": "Fetch Weather",
            "task_type": "api_call",
            "payload": {"url": "https://api.example.com/weather", "method": "GET"},
            "priority": "HIGH",
            "rate_limit_per_min": 30,
            "depends_on_job_ids": [],
            "webhook_url": "https://hooks.example.com/notify",
        }
    })

    name: str = Field(..., min_length=1)
    task_type: str = Field(..., examples=["api_call", "string_manipulation", "math"])
    payload: dict
    priority: str = Field(default="MEDIUM", examples=["HIGH", "MEDIUM", "LOW"])
    rate_limit_per_min: int = Field(default=60, ge=1)
    depends_on_job_ids: list[int] = Field(default_factory=list, max_length=3)
    webhook_url: str | None = Field(default=None, max_length=2048)

    @field_validator("webhook_url")
    @classmethod
    def validate_webhook_url(cls, v: str | None) -> str | None:
        if v is None:
            return None

        v = v.strip()
        if not v:
            return None

        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("Webhook URL must use http or https scheme")
        if not parsed.netloc:
            raise ValueError("Webhook URL must have a valid host")

        hostname = parsed.hostname or ""

        # Block known private/loopback hostnames
        if hostname.lower() in _SSRF_BLOCKED_HOSTNAMES:
            raise ValueError("Webhook URL must not point to a private/loopback address")

        # Check if hostname is an IP address and block private ranges
        try:
            addr = ipaddress.ip_address(hostname)
            if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
                raise ValueError("Webhook URL must not point to a private/loopback address")
        except ValueError as e:
            if "private" in str(e) or "loopback" in str(e):
                raise
            # Not an IP — hostname is fine (DNS resolution not checked here)

        return v

    @model_validator(mode="after")
    def validate_payload_for_task_type(self):
        if self.priority not in ALLOWED_PRIORITIES:
            raise ValueError(
                f"Invalid priority '{self.priority}'. Must be one of: {', '.join(sorted(ALLOWED_PRIORITIES))}"
            )

        if self.task_type not in ALLOWED_TASK_TYPES:
            raise ValueError(
                f"Invalid task_type '{self.task_type}'. Must be one of: {', '.join(sorted(ALLOWED_TASK_TYPES))}"
            )

        if self.task_type == "api_call":
            url = self.payload.get("url", "")
            if not isinstance(url, str) or not url.strip():
                raise ValueError("api_call payload must contain a non-empty 'url' string")
            method = self.payload.get("method", "GET").upper()
            if method not in ALLOWED_METHODS:
                raise ValueError(f"Invalid HTTP method '{method}'. Must be one of: {', '.join(sorted(ALLOWED_METHODS))}")

        elif self.task_type == "string_manipulation":
            text = self.payload.get("input", "")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("string_manipulation payload must contain a non-empty 'input' string")
            if not _SAFE_STRING_RE.match(text):
                raise ValueError("Invalid input: only letters (a-z, A-Z) and spaces are allowed")

        elif self.task_type == "math":
            expression = self.payload.get("expression", "")
            if not isinstance(expression, str) or not expression.strip():
                raise ValueError("math payload must contain a non-empty 'expression' string")
            if not _SAFE_MATH_RE.match(expression):
                raise ValueError(
                    "Invalid math expression: only numbers and + - * / ( ) . are allowed"
                )
            try:
                eval(expression, {"__builtins__": {}}, {})  # noqa: S307
            except Exception:
                raise ValueError(
                    f"Invalid math expression: '{expression}' cannot be evaluated"
                ) from None

        return self


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    task_type: str
    payload: dict
    priority: str
    rate_limit_per_min: int
    is_active: bool
    webhook_url: str | None = None
    depends_on_job_ids: list[int] = Field(default_factory=list)
    depends_on_jobs: list[dict] = Field(default_factory=list)


class JobDependentResponse(BaseModel):
    id: int
    name: str
