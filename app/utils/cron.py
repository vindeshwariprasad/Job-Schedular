"""Cron expression validation with precise, user-facing error messages.

croniter is permissive (it accepts a 6th "seconds" field, out-of-range steps
like ``*/90`` and Quartz extensions) and its errors are not meant for end
users. This module enforces the subset we support - standard 5-field Unix
cron plus the common ``@`` shortcuts - and reports *which* field is wrong,
the offending value and the allowed range.

Supported per field: ``*``, ``*/n``, ``a``, ``a-b``, ``a-b/n``, ``a/n`` and
comma-separated lists of these; month and weekday names (``jan``-``dec``,
``sun``-``sat``, any case). Weekday ``7`` means Sunday.

Every expression that passes is also checked with croniter, which catches
schedules that are well-formed but never fire (e.g. ``0 0 30 2 *``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from croniter import CroniterBadDateError, croniter

MAX_CRON_LENGTH = 100  # matches schedules.cron_expression VARCHAR(100)
MAX_PREVIEW_COUNT = 10
# Bounds how far croniter searches for the next match, so pathological
# expressions fail fast instead of scanning decades of dates.
_MAX_YEARS_BETWEEN_MATCHES = 5

_FIELD_ORDER = "minute hour day-of-month month day-of-week"

MACROS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_MONTH_NAMES = {
    name: i + 1
    for i, name in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])
}
_DOW_NAMES = {name: i for i, name in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}

# base[/step] where base is "*", "value" or "value-value"
_TOKEN_RE = re.compile(r"^(?P<base>\*|[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)?)(?:/(?P<step>[^/]*))?$")


@dataclass(frozen=True)
class _FieldSpec:
    name: str
    low: int
    high: int
    names: dict[str, int]

    @property
    def max_step(self) -> int:
        # A step >= the range size fires only once per cycle: almost
        # certainly a mistake (the classic one is "*/90" minutes).
        return self.high - self.low


_FIELDS: tuple[_FieldSpec, ...] = (
    _FieldSpec("minute", 0, 59, {}),
    _FieldSpec("hour", 0, 23, {}),
    _FieldSpec("day-of-month", 1, 31, {}),
    _FieldSpec("month", 1, 12, _MONTH_NAMES),
    _FieldSpec("day-of-week", 0, 7, _DOW_NAMES),
)


class CronValidationError(ValueError):
    """Raised for an unsupported or invalid cron expression.

    ``field`` / ``position`` (1-based) / ``value`` identify the offending part
    when the error is specific to one field; they are ``None`` otherwise.
    """

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        position: int | None = None,
        value: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.position = position
        self.value = value

    def details(self) -> dict[str, str | int]:
        """Extra keys for the API error body (only the ones that are set)."""
        out: dict[str, str | int] = {}
        if self.field is not None:
            out["field"] = self.field
        if self.position is not None:
            out["position"] = self.position
        if self.value is not None:
            out["value"] = self.value
        return out


@dataclass(frozen=True)
class CronSchedule:
    expression: str  # normalized 5-field form, safe to store
    next_runs: list[datetime]  # timezone-aware UTC


def normalize_cron(expression: str) -> str:
    """Validate *expression* and return its normalized 5-field form.

    Macros are expanded, names are lower-cased and whitespace is collapsed,
    so every stored schedule has the same shape. Raises
    :class:`CronValidationError` with a precise message on any problem.
    """
    if not isinstance(expression, str):
        raise CronValidationError("cron expression must be a string")

    expr = expression.strip()
    if not expr:
        raise CronValidationError("cron expression is empty")
    if len(expr) > MAX_CRON_LENGTH:
        raise CronValidationError(f"cron expression is longer than {MAX_CRON_LENGTH} characters")
    if not expr.isascii():
        raise CronValidationError("cron expression may only contain ASCII characters")

    if expr.startswith("@"):
        macro = expr.lower()
        if macro == "@reboot":
            raise CronValidationError("@reboot is not supported: schedules must run at specific times")
        if macro not in MACROS:
            supported = ", ".join(sorted(MACROS))
            raise CronValidationError(f"unknown shortcut '{expr}'; supported: {supported}")
        expr = MACROS[macro]

    parts = expr.split()
    if len(parts) == 6:
        raise CronValidationError(
            f"the seconds field is not supported; use 5 fields: {_FIELD_ORDER}",
        )
    if len(parts) != 5:
        raise CronValidationError(
            f"expected 5 fields ({_FIELD_ORDER}) but found {len(parts)}",
        )

    # Errors quote the user's original text; the stored form is lower-case.
    for position, (part, spec) in enumerate(zip(parts, _FIELDS, strict=True), start=1):
        _validate_field(part, spec, position)

    return " ".join(parts).lower()


def next_run_times(expression: str, count: int = 1, start: datetime | None = None) -> list[datetime]:
    """Return the next *count* UTC run times for an already-normalized expression.

    Raises :class:`CronValidationError` if the schedule never fires.
    """
    if not 1 <= count <= MAX_PREVIEW_COUNT:
        raise ValueError(f"count must be between 1 and {MAX_PREVIEW_COUNT}")
    start = start or datetime.now(UTC)
    try:
        it = croniter(expression, start, max_years_between_matches=_MAX_YEARS_BETWEEN_MATCHES)
        runs = [it.get_next(datetime) for _ in range(count)]
    except CroniterBadDateError:
        raise CronValidationError(
            "this schedule never fires (for example, a day that does not exist in the chosen months)",
        ) from None
    except (ValueError, KeyError) as e:  # defensive: our grammar should already exclude these
        raise CronValidationError(f"invalid cron expression: {e}") from None
    return [r if r.tzinfo else r.replace(tzinfo=UTC) for r in runs]


def validate_cron(expression: str, count: int = 1, start: datetime | None = None) -> CronSchedule:
    """Full validation: syntax, ranges, and that the schedule actually fires."""
    normalized = normalize_cron(expression)
    return CronSchedule(normalized, next_run_times(normalized, count, start))


# ─── Internal helpers ─────────────────────────────────


def _validate_field(part: str, spec: _FieldSpec, position: int) -> None:
    """Validate one field exactly as the user typed it (names are matched case-insensitively)."""

    def fail(message: str) -> CronValidationError:
        return CronValidationError(message, field=spec.name, position=position, value=part)

    for item in part.split(","):
        if not item:
            raise fail(f"{spec.name} has an empty list item in '{part}'")
        match = _TOKEN_RE.match(item)
        if not match:
            raise fail(
                f"{spec.name} value '{item}' is not valid; use *, a number, a range like 1-5, "
                "a step like */15, or a comma list",
            )

        base, step = match.group("base"), match.group("step")

        if base != "*":
            if "-" in base:
                lo_text, hi_text = base.split("-", 1)
                lo = _parse_value(lo_text, spec, fail)
                hi = _parse_value(hi_text, spec, fail)
                if lo > hi:
                    raise fail(f"{spec.name} range '{base}' starts after it ends")
            else:
                _parse_value(base, spec, fail)

        if step is not None:
            if not step.isdigit():
                raise fail(f"{spec.name} step '{step}' must be a whole number")
            step_value = int(step)
            if not 1 <= step_value <= spec.max_step:
                raise fail(f"{spec.name} step '{step}' must be between 1 and {spec.max_step}")


def _parse_value(text: str, spec: _FieldSpec, fail) -> int:
    if text.isdigit():
        value = int(text)
    elif text.lower() in spec.names:
        value = spec.names[text.lower()]
    else:
        if spec.names:
            hint = "a number or a name like " + ("jan" if spec.name == "month" else "mon")
        else:
            hint = "a number"
        raise fail(f"{spec.name} value '{text}' is not {hint}")
    if not spec.low <= value <= spec.high:
        raise fail(f"{spec.name} value '{text}' is out of range {spec.low}-{spec.high}")
    return value
