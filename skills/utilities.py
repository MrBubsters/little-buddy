"""Utilities skill: exact arithmetic, so the model doesn't have to do math in its head."""
import ast
import math
import operator
import re
from typing import Annotated

from core.tools import tool

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
_NAMES = {k: getattr(math, k) for k in ("pi", "e", "tau")}
_FUNCS = {k: getattr(math, k) for k in ("sqrt", "log", "log10", "log2", "exp", "sin", "cos", "tan", "asin",
                                         "acos", "atan", "floor", "ceil", "factorial", "radians", "degrees")}
_FUNCS.update(abs=abs, round=round, min=min, max=max)


# Bounds that keep one expression from stalling the event loop or eating memory. Everyday maths (tips,
# budgets, 2**64, factorial(20), even 999**999) stays far below them.
_MAX_EXPRESSION_CHARS = 1000
_MAX_DEPTH = 200            # nested operations and calls
_MAX_INT_BITS = 10_000      # about 3,000 digits
_MAX_ROUND_DIGITS = 1000


def _bounded(value):
    if isinstance(value, int) and value.bit_length() > _MAX_INT_BITS:
        raise ValueError("number too large")
    return value


def _power(base, exponent):
    if abs(exponent) > 1000:
        raise ValueError("exponent too large")
    if isinstance(base, int) and isinstance(exponent, int) and exponent > 0 and abs(base) > 1 \
            and exponent * math.log2(abs(base)) > _MAX_INT_BITS:
        raise ValueError("number too large")
    return base ** exponent


def _call(name, args):
    if name == "factorial" and len(args) == 1 and isinstance(args[0], int) and args[0] > 1 \
            and math.lgamma(args[0] + 1) / math.log(2) > _MAX_INT_BITS:
        raise ValueError("number too large")
    if name == "round" and len(args) == 2 and isinstance(args[1], int) and abs(args[1]) > _MAX_ROUND_DIGITS:
        raise ValueError("too many digits to round to")
    return _FUNCS[name](*args)


def _eval(node, depth=0):
    if depth > _MAX_DEPTH:
        raise ValueError("expression too deeply nested")
    depth += 1
    if isinstance(node, ast.Expression):
        return _eval(node.body, depth)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return _bounded(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        left, right = _eval(node.left, depth), _eval(node.right, depth)
        if isinstance(node.op, ast.Pow):
            return _bounded(_power(left, right))
        return _bounded(_OPS[type(node.op)](left, right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval(node.operand, depth))
    if isinstance(node, ast.Name) and node.id in _NAMES:
        return _NAMES[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS:
        return _bounded(_call(node.func.id, [_eval(a, depth) for a in node.args]))
    raise ValueError(f"unsupported expression: {ast.dump(node)[:60]}")


@tool(owner_only=False)
def calculate(expression: Annotated[str, "Python-style math, e.g. '(1250 * 0.15) / 12' or 'sqrt(2) * pi'."]) -> str:
    """Evaluate a math expression exactly (tips, budgets, unit conversions, percentages...)."""
    if len(expression) > _MAX_EXPRESSION_CHARS:
        raise ValueError(f"expression too long (max {_MAX_EXPRESSION_CHARS} characters)")
    expr = re.sub(r"(?<=\d),(?=\d{3}\b)", "", expression.replace("^", "**").replace("×", "*"))  # 1,250 → 1250
    try:
        result = _eval(ast.parse(expr, mode="eval"))
    except OverflowError:
        raise ValueError("number too large") from None
    if isinstance(result, float) and result.is_integer() and abs(result) < 1e15:
        result = int(result)
    return f"{expression} = {result:,}" if isinstance(result, int) else f"{expression} = {result:.10g}"
