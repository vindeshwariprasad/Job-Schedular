"""Tests for utils.cron: precise cron validation and next-run calculation."""

import time
from datetime import UTC, datetime

import pytest
from utils.cron import (
    MAX_CRON_LENGTH,
    MAX_PREVIEW_COUNT,
    CronValidationError,
    next_run_times,
    normalize_cron,
    validate_cron,
)

START = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)  # a Thursday


def _error(expr: str) -> CronValidationError:
    with pytest.raises(CronValidationError) as exc:
        validate_cron(expr, start=START)
    return exc.value


class TestValidExpressions:
    @pytest.mark.parametrize(
        "expr",
        [
            "* * * * *",
            "*/5 * * * *",
            "0 */2 * * *",
            "0 0 */3 * *",
            "0 9 * * 1-5",
            "0 9 * * mon-fri",
            "0 9 * * MON-FRI",
            "0 0 1 jan,jul *",
            "15,45 8-18/2 * * *",
            "5/15 * * * *",
            "0 0 * * 7",
            "0 0 * * 0",
            "59 23 31 12 *",
            "0 0 29 2 *",  # leap day: fires within 5 years
            "*/59 * * * *",
        ],
    )
    def test_accepted(self, expr):
        result = validate_cron(expr, start=START)
        assert len(result.next_runs) == 1
        assert result.next_runs[0] > START

    @pytest.mark.parametrize(
        ("macro", "expanded"),
        [
            ("@hourly", "0 * * * *"),
            ("@daily", "0 0 * * *"),
            ("@midnight", "0 0 * * *"),
            ("@weekly", "0 0 * * 0"),
            ("@monthly", "0 0 1 * *"),
            ("@yearly", "0 0 1 1 *"),
            ("@annually", "0 0 1 1 *"),
            ("@HOURLY", "0 * * * *"),
        ],
    )
    def test_macros_expand(self, macro, expanded):
        assert normalize_cron(macro) == expanded

    def test_whitespace_normalized(self):
        assert normalize_cron("  */5\t*  *\n* *  ") == "*/5 * * * *"

    def test_names_lowercased(self):
        assert normalize_cron("0 0 * JAN Mon") == "0 0 * jan mon"

    def test_next_runs_are_correct_and_utc(self):
        runs = validate_cron("30 9 * * *", count=3, start=START).next_runs
        assert runs == [
            datetime(2026, 1, 1, 9, 30, tzinfo=UTC),
            datetime(2026, 1, 2, 9, 30, tzinfo=UTC),
            datetime(2026, 1, 3, 9, 30, tzinfo=UTC),
        ]
        assert all(r.tzinfo is not None for r in runs)

    def test_weekday_7_is_sunday(self):
        run = validate_cron("0 0 * * 7", start=START).next_runs[0]
        assert run.weekday() == 6  # Sunday

    def test_length_boundary(self):
        at_limit = "0" + " " * (MAX_CRON_LENGTH - 8) + "* * * *"
        assert len(at_limit) == MAX_CRON_LENGTH
        assert validate_cron(at_limit, start=START).expression == "0 * * * *"
        with pytest.raises(CronValidationError):
            validate_cron("0 " + at_limit, start=START)


class TestFieldErrors:
    @pytest.mark.parametrize(
        ("expr", "field", "position", "value", "fragment"),
        [
            ("75 * * * *", "minute", 1, "75", "out of range 0-59"),
            ("* 24 * * *", "hour", 2, "24", "out of range 0-23"),
            ("* * 0 * *", "day-of-month", 3, "0", "out of range 1-31"),
            ("* * 32 * *", "day-of-month", 3, "32", "out of range 1-31"),
            ("* * * 13 *", "month", 4, "13", "out of range 1-12"),
            ("* * * * 8", "day-of-week", 5, "8", "out of range 0-7"),
            ("*/90 * * * *", "minute", 1, "*/90", "between 1 and 59"),
            ("*/0 * * * *", "minute", 1, "*/0", "between 1 and 59"),
            ("0 */24 * * *", "hour", 2, "*/24", "between 1 and 23"),
            ("* * * * */8", "day-of-week", 5, "*/8", "between 1 and 7"),
            ("*/x * * * *", "minute", 1, "*/x", "whole number"),
            ("5-1 * * * *", "minute", 1, "5-1", "starts after it ends"),
            ("* * * dec-jan *", "month", 4, "dec-jan", "starts after it ends"),
            ("* * * foo *", "month", 4, "foo", "a number or a name like jan"),
            ("* * * * funday", "day-of-week", 5, "funday", "a number or a name like mon"),
            ("abc * * * *", "minute", 1, "abc", "is not a number"),
            ("1,,2 * * * *", "minute", 1, "1,,2", "empty list item"),
            ("? * * * *", "minute", 1, "?", "not valid"),
            ("* * L * *", "day-of-month", 3, "L", "is not a number"),
            ("* * * * 5#3", "day-of-week", 5, "5#3", "not valid"),
            ("1-2-3 * * * *", "minute", 1, "1-2-3", "not valid"),
            ("*/5/2 * * * *", "minute", 1, "*/5/2", "not valid"),
            ("-1 * * * *", "minute", 1, "-1", "not valid"),
            ("* * * jan-dec mon-sun", "day-of-week", 5, "mon-sun", "starts after it ends"),
        ],
    )
    def test_reports_field_value_and_range(self, expr, field, position, value, fragment):
        err = _error(expr)
        assert err.field == field
        assert err.position == position
        assert err.value == value
        assert fragment in err.message
        assert err.details() == {"field": field, "position": position, "value": value}


class TestStructureErrors:
    def test_seconds_field_rejected_with_clear_message(self):
        err = _error("* * * * * *")
        assert "seconds field is not supported" in err.message
        assert err.details() == {}

    @pytest.mark.parametrize("expr", ["* * * *", "*", "* * * * * * *"])
    def test_wrong_field_count(self, expr):
        assert "expected 5 fields" in _error(expr).message

    @pytest.mark.parametrize("expr", ["", "   ", "\t\n"])
    def test_empty(self, expr):
        assert "empty" in _error(expr).message

    def test_too_long(self):
        err = _error("*" + " " * 50 + "*" * 60)
        assert f"longer than {MAX_CRON_LENGTH}" in err.message

    def test_non_ascii_rejected(self):
        # Arabic-Indic digit five looks like a number to str.isdigit()
        assert "ASCII" in _error("٥ * * * *").message

    def test_reboot_rejected(self):
        assert "@reboot is not supported" in _error("@reboot").message

    def test_unknown_macro(self):
        msg = _error("@every5m").message
        assert "unknown shortcut" in msg
        assert "@hourly" in msg

    def test_non_string(self):
        with pytest.raises(CronValidationError):
            normalize_cron(None)  # type: ignore[arg-type]


class TestNeverFires:
    @pytest.mark.parametrize("expr", ["0 0 30 2 *", "0 0 31 4,6,9,11 *", "0 0 31 2 *"])
    def test_impossible_dates_rejected_fast(self, expr):
        started = time.perf_counter()
        err = _error(expr)
        assert time.perf_counter() - started < 2  # bounded search; generous for busy CI
        assert "never fires" in err.message

    def test_day_of_month_or_weekday_semantics(self):
        # Standard cron ORs day-of-month and day-of-week: "the 13th OR any Friday".
        # START is Thursday 2026-01-01, so the next run is Friday the 2nd, not the 13th.
        (run,) = validate_cron("0 0 13 * fri", start=START).next_runs
        assert run == datetime(2026, 1, 2, tzinfo=UTC)

    def test_impossible_day_with_weekday_still_fires_on_the_weekday(self):
        # Standard cron ORs day-of-month and day-of-week, so "Feb 30th OR any
        # Monday in February" fires every Monday in February. (croniter < 7
        # wrongly reported "never fires" here; 7.0 follows the standard.)
        runs = validate_cron("0 0 30 2 mon", start=START, count=3).next_runs
        assert runs == [datetime(2026, 2, d, tzinfo=UTC) for d in (2, 9, 16)]


class TestNextRunTimes:
    def test_count_bounds(self):
        with pytest.raises(ValueError):
            next_run_times("* * * * *", count=0)
        with pytest.raises(ValueError):
            next_run_times("* * * * *", count=MAX_PREVIEW_COUNT + 1)

    def test_default_start_is_now(self):
        before = datetime.now(UTC)
        (run,) = next_run_times("* * * * *")
        assert run > before

    def test_max_count(self):
        runs = next_run_times("*/5 * * * *", count=MAX_PREVIEW_COUNT, start=START)
        assert len(runs) == MAX_PREVIEW_COUNT
        assert runs == sorted(runs)
