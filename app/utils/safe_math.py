"""Bounded math evaluation shared by job validation (API) and job execution (worker)."""

import ast
import math
import operator

from simpleeval import (
    FeatureNotAvailable,
    NumberTooHigh,
    OperatorNotDefined,
    SimpleEval,
    safe_add,
    safe_mult,
    safe_power,
)

MAX_EXPRESSION_LENGTH = 500
# Python refuses int-to-text conversion above 4300 digits, and results are stored as JSON.
MAX_RESULT_DIGITS = 4000

_FUNCTIONS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "int": int,
    "float": float,
}


def _digits(n: int) -> float:
    """log10(|n|); the integer part + 1 is the digit count. Cheap even for huge ints."""
    return math.log10(abs(n)) if n else 0.0


def _bounded_power(base, exponent):
    # Estimate the result size before computing it, so huge powers cost nothing.
    if isinstance(base, int) and isinstance(exponent, int) and exponent > 0:
        if _digits(base) * exponent >= MAX_RESULT_DIGITS:
            raise NumberTooHigh(f"Power result would exceed {MAX_RESULT_DIGITS} digits")
    return safe_power(base, exponent)


def _bounded_mult(left, right):
    if isinstance(left, int) and isinstance(right, int):
        if _digits(left) + _digits(right) >= MAX_RESULT_DIGITS:
            raise NumberTooHigh(f"Product would exceed {MAX_RESULT_DIGITS} digits")
    return safe_mult(left, right)


_OPERATORS = {
    ast.Add: safe_add,
    ast.Sub: operator.sub,
    ast.Mult: _bounded_mult,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: _bounded_power,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def evaluate_expression(expression: str) -> int | float:
    """Evaluate a math expression with bounded CPU and memory cost.

    Raises ValueError with a user-facing message on any invalid or unsafe input.
    """
    if len(expression) > MAX_EXPRESSION_LENGTH:
        raise ValueError(f"Expression exceeds maximum length of {MAX_EXPRESSION_LENGTH} characters")

    evaluator = SimpleEval(operators=_OPERATORS, functions=_FUNCTIONS)
    try:
        result = evaluator.eval(expression)
    except ZeroDivisionError:
        raise ValueError("Division by zero is not allowed") from None
    except (FeatureNotAvailable, OperatorNotDefined):
        raise ValueError("Operation not permitted in math expressions") from None
    except (NumberTooHigh, OverflowError):
        raise ValueError("Result too large to compute") from None
    except Exception as e:
        raise ValueError(f"'{expression}' cannot be evaluated: {e}") from e

    if isinstance(result, float) and (math.isinf(result) or math.isnan(result)):
        raise ValueError("Expression produced an invalid result (infinity or NaN)")

    return result
