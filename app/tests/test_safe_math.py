"""Tests for the shared bounded math evaluator used by the API and the worker."""

import time

import pytest
from utils.safe_math import MAX_EXPRESSION_LENGTH, MAX_RESULT_DIGITS, evaluate_expression


class TestValidExpressions:
    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("2 + 3 * 4", 14),
            ("(2 + 3) * 4", 20),
            ("10 / 4", 2.5),
            ("10 // 4", 2),
            ("17 % 5", 2),
            ("2 ** 10", 1024),
            ("-5 + +3", -2),
            ("2 ** -1", 0.5),
            ("abs(min(-3, -1, -2))", 3),
            ("round(3.14159, 2)", 3.14),
        ],
    )
    def test_evaluates(self, expression, expected):
        assert evaluate_expression(expression) == expected

    def test_result_at_digit_cap_allowed(self):
        assert len(str(evaluate_expression(f"10 ** {MAX_RESULT_DIGITS - 1}"))) == MAX_RESULT_DIGITS

    def test_product_at_digit_cap_allowed(self):
        half = MAX_RESULT_DIGITS // 2
        result = evaluate_expression(f"10 ** {half - 1} * 10 ** {half}")
        assert len(str(result)) == MAX_RESULT_DIGITS


class TestResourceExhaustionBlocked:
    """Each of these previously hung or took seconds; all must fail fast."""

    @pytest.mark.parametrize(
        "expression",
        [
            "9**9**9**9",
            "9**3999999",
            "(9**999)**999",
            f"10 ** {MAX_RESULT_DIGITS}",
            "9**3000 * 9**3000",
            "(10**2000) * (10**2000) * (10**2000)",
        ],
    )
    def test_rejected_quickly(self, expression):
        start = time.perf_counter()
        with pytest.raises(ValueError, match="too large"):
            evaluate_expression(expression)
        # Generous bound: the rejection itself takes microseconds; this only
        # guards against actually computing the value (seconds to forever),
        # and must not flake on a busy CI runner.
        assert time.perf_counter() - start < 2

    def test_float_overflow_rejected(self):
        with pytest.raises(ValueError, match="too large|invalid result"):
            evaluate_expression("10.0 ** 400")

    def test_infinity_rejected(self):
        with pytest.raises(ValueError, match="invalid result"):
            evaluate_expression("1e308 * 10")

    def test_length_limit(self):
        with pytest.raises(ValueError, match="maximum length"):
            evaluate_expression("1+" * (MAX_EXPRESSION_LENGTH // 2 + 1))


class TestDisallowedOperations:
    @pytest.mark.parametrize(
        "expression",
        ["1 << 999999999", "8 >> 1", "1 | 2", "1 & 3", "1 ^ 3", "~1", "1 < 2", "1 == 1", "not 1"],
    )
    def test_non_arithmetic_operators_blocked(self, expression):
        with pytest.raises(ValueError):
            evaluate_expression(expression)

    @pytest.mark.parametrize(
        "expression",
        [
            "__import__('os').system('echo hi')",
            "eval('1+1')",
            "().__class__.__bases__",
            "''.__class__.__mro__",
            "open('/etc/passwd')",
        ],
    )
    def test_code_execution_blocked(self, expression):
        with pytest.raises(ValueError):
            evaluate_expression(expression)

    def test_division_by_zero(self):
        with pytest.raises(ValueError, match="Division by zero"):
            evaluate_expression("1 / 0")

    def test_syntax_error(self):
        with pytest.raises(ValueError, match="cannot be evaluated"):
            evaluate_expression("2 +")
