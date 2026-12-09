"""Equation solving from plain ``.txt`` files (MATH-LEAN mode helper).

The module is deliberately self-contained (standard library only) because the
runtime may not ship ``sympy``. It supports:

- linear and quadratic equations (exact rational / surd answers);
- rational equations with denominator exclusions (ОДЗ);
- higher-degree polynomials via the rational root theorem (partial if the
  remaining factor is not degree <= 2);
- systems of linear equations separated by ``;``;
- an optional Lean 4 snippet with root-substitution checks.

Non-polynomial constructs (``sqrt``, ``sin``, ...) are reported explicitly as
unsupported instead of producing wrong answers.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from vortexcode.formatting import format_math_text

Poly = dict[tuple[tuple[str, int], ...], Fraction]

_FUNCTION_NAMES = {"sqrt", "sin", "cos", "tan", "log", "ln", "exp", "abs"}
_UNICODE = str.maketrans(
    {
        "−": "-",
        "–": "-",
        "—": "-",
        "×": "*",
        "·": "*",
        "÷": "/",
        "²": "^2",
        "³": "^3",
        "⁴": "^4",
    }
)
_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?|[A-Za-z_][A-Za-z_0-9]*|[+\-*/^()]")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


class EquationError(ValueError):
    """Raised for malformed input."""


class UnsupportedEquation(EquationError):
    """Raised for constructs the built-in solver does not handle."""


# ---------------------------------------------------------------------------
# Polynomial helpers
# ---------------------------------------------------------------------------
def _const(value: Fraction) -> Poly:
    return {(): value} if value else {}


def _var(name: str) -> Poly:
    return {((name, 1),): Fraction(1)}


def _is_zero(poly: Poly) -> bool:
    return not any(poly.values())


def _add(left: Poly, right: Poly) -> Poly:
    result = dict(left)
    for key, value in right.items():
        result[key] = result.get(key, Fraction(0)) + value
    return {key: value for key, value in result.items() if value}


def _neg(poly: Poly) -> Poly:
    return {key: -value for key, value in poly.items()}


def _sub(left: Poly, right: Poly) -> Poly:
    return _add(left, _neg(right))


def _scale(poly: Poly, factor: Fraction) -> Poly:
    if factor == 0:
        return {}
    return {key: value * factor for key, value in poly.items() if value * factor}


def _mul(left: Poly, right: Poly) -> Poly:
    result: Poly = {}
    for lkey, lvalue in left.items():
        for rkey, rvalue in right.items():
            merged: dict[str, int] = dict(lkey)
            for name, exp in rkey:
                merged[name] = merged.get(name, 0) + exp
            key = tuple(sorted((name, exp) for name, exp in merged.items() if exp))
            result[key] = result.get(key, Fraction(0)) + lvalue * rvalue
    return {key: value for key, value in result.items() if value}


def _pow(poly: Poly, exponent: int) -> Poly:
    if exponent < 0:
        raise UnsupportedEquation("отрицательная степень в многочлене")
    result = _const(Fraction(1))
    base = poly
    power = exponent
    while power:
        if power & 1:
            result = _mul(result, base)
        power >>= 1
        if power:
            base = _mul(base, base)
    return result


def _vars_of(poly: Poly) -> set[str]:
    names: set[str] = set()
    for key in poly:
        for name, _exp in key:
            names.add(name)
    return names


def _eval_poly(poly: Poly, values: dict[str, Fraction]) -> Fraction:
    total = Fraction(0)
    for key, coeff in poly.items():
        term = coeff
        for name, exp in key:
            term *= values.get(name, Fraction(0)) ** exp
        total += term
    return total


def _degree_in(poly: Poly, var: str) -> int:
    degree = 0
    for key in poly:
        exp = 0
        for name, power in key:
            if name != var:
                return -1
            exp += power
        degree = max(degree, exp)
    return degree


# ---------------------------------------------------------------------------
# Parser: expression text -> AST
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _Num:
    value: Fraction


@dataclass(frozen=True)
class _Var:
    name: str


@dataclass(frozen=True)
class _Neg:
    value: object


@dataclass(frozen=True)
class _Bin:
    op: str
    left: object
    right: object


def _normalize(text: str) -> str:
    text = text.translate(_UNICODE)
    text = text.replace("**", "^")
    text = re.sub(r"(?<=\d)(?=[A-Za-z_(])", "*", text)
    text = re.sub(r"(?<=\))(?=[A-Za-z_0-9(])", "*", text)
    text = re.sub(r"(?<=[A-Za-z_])(?=\()", "*", text)
    return text


def _tokenize(text: str) -> list[str]:
    text = _normalize(text)
    tokens: list[str] = []
    pos = 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        match = _TOKEN_RE.match(text, pos)
        if not match:
            raise EquationError(f"недопустимый символ: {text[pos]!r}")
        tokens.append(match.group(0))
        pos = match.end()
    return tokens


class _Parser:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.pos = 0

    def _peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _next(self) -> str:
        if self.pos >= len(self.tokens):
            raise EquationError("неожиданный конец выражения")
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def parse(self) -> object:
        node = self._expr()
        if self.pos != len(self.tokens):
            raise EquationError(f"лишний токен: {self._peek()!r}")
        return node

    def _expr(self) -> object:
        node = self._term()
        while self._peek() in ("+", "-"):
            op = self._next()
            node = _Bin(op, node, self._term())
        return node

    def _term(self) -> object:
        node = self._unary()
        while self._peek() in ("*", "/"):
            op = self._next()
            node = _Bin(op, node, self._unary())
        return node

    def _unary(self) -> object:
        token = self._peek()
        if token == "-":
            self._next()
            return _Neg(self._unary())
        if token == "+":
            self._next()
            return self._unary()
        return self._power()

    def _power(self) -> object:
        node = self._atom()
        if self._peek() == "^":
            self._next()
            node = _Bin("^", node, self._unary())
        return node

    def _atom(self) -> object:
        token = self._next()
        if re.fullmatch(r"\d+(?:\.\d+)?", token):
            return _Num(Fraction(token))
        if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", token):
            if token.lower() in _FUNCTION_NAMES:
                raise UnsupportedEquation(
                    f"функция '{token}' пока не поддерживается (только многочлены)"
                )
            return _Var(token)
        if token == "(":
            node = self._expr()
            if self._next() != ")":
                raise EquationError("незакрытая скобка")
            return node
        raise EquationError(f"неожиданный токен: {token!r}")


# ---------------------------------------------------------------------------
# AST -> rational polynomial (num / den)
# ---------------------------------------------------------------------------
@dataclass
class _Rational:
    num: Poly = field(default_factory=dict)
    den: Poly = field(default_factory=lambda: _const(Fraction(1)))


def _const_value(node: object) -> Fraction | None:
    if isinstance(node, _Num):
        return node.value
    if isinstance(node, _Neg):
        inner = _const_value(node.value)
        return -inner if inner is not None else None
    if isinstance(node, _Bin):
        left = _const_value(node.left)
        right = _const_value(node.right)
        if left is None or right is None:
            return None
        if node.op == "+":
            return left + right
        if node.op == "-":
            return left - right
        if node.op == "*":
            return left * right
        if node.op == "/":
            if right == 0:
                raise EquationError("деление на ноль")
            return left / right
        if node.op == "^":
            if right.denominator != 1:
                raise UnsupportedEquation("дробная степень не поддерживается")
            exponent = int(right)
            if exponent < 0 and left == 0:
                raise EquationError("ноль в отрицательной степени")
            return left**exponent
    return None


def _to_rational(node: object) -> _Rational:
    if isinstance(node, _Num):
        return _Rational(_const(node.value))
    if isinstance(node, _Var):
        return _Rational(_var(node.name))
    if isinstance(node, _Neg):
        inner = _to_rational(node.value)
        return _Rational(_neg(inner.num), inner.den)
    if isinstance(node, _Bin):
        left = _to_rational(node.left)
        right = _to_rational(node.right)
        if node.op == "+":
            num = _add(_mul(left.num, right.den), _mul(right.num, left.den))
            return _Rational(num, _mul(left.den, right.den))
        if node.op == "-":
            num = _sub(_mul(left.num, right.den), _mul(right.num, left.den))
            return _Rational(num, _mul(left.den, right.den))
        if node.op == "*":
            return _Rational(_mul(left.num, right.num), _mul(left.den, right.den))
        if node.op == "/":
            if _is_zero(right.num):
                raise EquationError("деление на ноль")
            return _Rational(_mul(left.num, right.den), _mul(left.den, right.num))
        if node.op == "^":
            exponent = _const_value(node.right)
            if exponent is None or exponent.denominator != 1:
                raise UnsupportedEquation(
                    "показатель степени должен быть целым числом"
                )
            power = int(exponent)
            if power >= 0:
                return _Rational(_pow(left.num, power), _pow(left.den, power))
            if _is_zero(left.num):
                raise EquationError("ноль в отрицательной степени")
            return _Rational(_pow(left.den, -power), _pow(left.num, -power))
    raise EquationError("не удалось разобрать выражение")


def _rational_difference(text: str) -> tuple[_Rational, str, str]:
    if text.count("=") != 1:
        raise EquationError("нужно ровно одно '='")
    lhs_raw, rhs_raw = text.split("=", 1)
    if not lhs_raw.strip() or not rhs_raw.strip():
        raise EquationError("пустая левая или правая часть")
    left = _to_rational(_Parser(_tokenize(lhs_raw)).parse())
    right = _to_rational(_Parser(_tokenize(rhs_raw)).parse())
    num = _sub(_mul(left.num, right.den), _mul(right.num, left.den))
    den = _mul(left.den, right.den)
    return _Rational(num, den), lhs_raw.strip(), rhs_raw.strip()


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def _fmt(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def _fmt_with_approx(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator} ({float(value):.6g})"


def _format_term(value: Fraction, degree: int, var: str) -> str:
    if degree == 0:
        return _fmt(value)
    magnitude = "" if abs(value) == 1 else f"{_fmt(abs(value))}·"
    power = var if degree == 1 else f"{var}^{degree}"
    return f"{magnitude}{power}"


def _format_poly(coeffs: dict[int, Fraction], var: str) -> str:
    parts: list[str] = []
    for index, degree in enumerate(sorted(coeffs, reverse=True)):
        value = coeffs[degree]
        negative = value < 0
        term = _format_term(-value if negative else value, degree, var)
        if index == 0:
            parts.append(("−" if negative else "") + term)
        else:
            parts.append(("− " if negative else "+ ") + term)
    return " ".join(parts)


def _sqrt_simplify(value: Fraction) -> tuple[Fraction, int]:
    """Return ``(outside, inside)`` so that ``sqrt(value) = outside*sqrt(inside)``."""

    if value < 0:
        raise EquationError("корень из отрицательного числа")
    numerator = value.numerator
    denominator = value.denominator
    radicand = numerator * denominator
    outside = 1
    inside = radicand
    for candidate in range(math.isqrt(radicand), 0, -1):
        if radicand % (candidate * candidate) == 0:
            outside = candidate
            inside = radicand // (candidate * candidate)
            break
    return Fraction(outside, denominator), inside


def _fmt_surd(real: Fraction, coef: Fraction, inside: int, imag: bool = False) -> str:
    """Format ``real + coef*sqrt(inside)[i]`` with a clean sign."""

    suffix = "i" if imag else ""
    if inside == 1:
        if imag:
            magnitude = _fmt(abs(coef))
            if magnitude == "1":
                magnitude = ""
            term = f"{magnitude}{suffix}"
            if real == 0:
                return ("−" if coef < 0 else "") + term
            sign = "+" if coef >= 0 else "−"
            return f"{_fmt(real)} {sign} {term}"
        return _fmt(real + coef)
    magnitude = _fmt(abs(coef))
    radical = "√" + str(inside) if abs(coef) == 1 else f"{magnitude}√{inside}"
    radical += suffix
    sign = "+" if coef >= 0 else "−"
    if real == 0:
        return ("−" if coef < 0 else "") + radical
    return f"{_fmt(real)} {sign} {radical}"


def _coefficients(poly: Poly, var: str) -> dict[int, Fraction]:
    coeffs: dict[int, Fraction] = {}
    for key, value in poly.items():
        degree = 0
        for name, exp in key:
            if name != var:
                raise UnsupportedEquation(
                    "в уравнении больше одной переменной; используйте систему через ';'"
                )
            degree += exp
        coeffs[degree] = coeffs.get(degree, Fraction(0)) + value
    return {degree: value for degree, value in coeffs.items() if value}


def _eval_coeffs(coeffs: dict[int, Fraction], value: Fraction) -> Fraction:
    return sum((coeff * value**degree for degree, coeff in coeffs.items()), Fraction(0))


def _divisors(number: int) -> list[int]:
    number = abs(number)
    if number == 0:
        return []
    result = set()
    for candidate in range(1, math.isqrt(number) + 1):
        if number % candidate == 0:
            result.add(candidate)
            result.add(number // candidate)
    return sorted(result)


def _integer_coeffs(coeffs: dict[int, Fraction]) -> dict[int, int]:
    lcm = 1
    for value in coeffs.values():
        lcm = lcm * value.denominator // math.gcd(lcm, value.denominator)
    ints = {degree: int(value * lcm) for degree, value in coeffs.items()}
    common = 0
    for value in ints.values():
        common = math.gcd(common, abs(value))
    if common > 1:
        ints = {degree: value // common for degree, value in ints.items()}
    return ints


def _deflate(coeffs: dict[int, Fraction], root: Fraction) -> dict[int, Fraction] | None:
    degree = max(coeffs)
    values = [coeffs.get(index, Fraction(0)) for index in range(degree + 1)]
    quotient = [Fraction(0)] * degree
    quotient[degree - 1] = values[degree]
    for index in range(degree - 1, 0, -1):
        quotient[index - 1] = values[index] + root * quotient[index]
    remainder = values[0] + root * quotient[0]
    if remainder != 0:
        return None
    return {
        index: value
        for index, value in enumerate(quotient)
        if value
    }


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
@dataclass
class Root:
    text: str
    value: Fraction | None = None
    exact: bool = True
    multiplicity: int = 1
    note: str = ""


@dataclass
class EquationResult:
    equation: str
    kind: str = "unknown"
    variable: str = ""
    status: str = "error"
    roots: list[Root] = field(default_factory=list)
    system_solution: dict[str, str] = field(default_factory=dict)
    steps: list[str] = field(default_factory=list)
    domain: list[str] = field(default_factory=list)
    message: str = ""
    lean: str = ""

    @property
    def solved(self) -> bool:
        return self.status in ("solved", "system", "identity", "no_solution")


def _quadratic_roots(
    a: Fraction, b: Fraction, c: Fraction
) -> tuple[list[Root], str]:
    discriminant = b * b - 4 * a * c
    info = f"D = b² − 4ac = ({_fmt(b)})² − 4·({_fmt(a)})·({_fmt(c)}) = {_fmt(discriminant)}"
    roots: list[Root] = []
    if discriminant == 0:
        root = -b / (2 * a)
        roots.append(Root(_fmt(root), root))
        return roots, info
    if discriminant > 0:
        outside, inside = _sqrt_simplify(discriminant)
        if inside == 1:
            base = outside
            for value in ((-b + base) / (2 * a), (-b - base) / (2 * a)):
                roots.append(Root(_fmt(value), value))
        else:
            real = -b / (2 * a)
            coef = outside / (2 * a)
            roots.append(Root(_fmt_surd(real, coef, inside), None, exact=False))
            roots.append(Root(_fmt_surd(real, -coef, inside), None, exact=False))
        return roots, info
    outside, inside = _sqrt_simplify(-discriminant)
    real = -b / (2 * a)
    coef = outside / (2 * a)
    roots.append(Root(_fmt_surd(real, coef, inside, imag=True), None, exact=False))
    roots.append(Root(_fmt_surd(real, -coef, inside, imag=True), None, exact=False))
    return roots, info


def _rational_roots(coeffs: dict[int, Fraction]) -> tuple[list[Fraction], dict[int, Fraction]]:
    roots: list[Fraction] = []
    remaining = dict(coeffs)
    guard = 0
    while remaining and max(remaining) >= 1 and guard <= max(coeffs):
        guard += 1
        if remaining.get(0, Fraction(0)) == 0:
            roots.append(Fraction(0))
            remaining = _deflate(remaining, Fraction(0)) or {}
            continue
        ints = _integer_coeffs(remaining)
        degree = max(ints)
        leading = ints[degree]
        constant = ints[0]
        candidates: set[Fraction] = set()
        for p in _divisors(constant):
            for q in _divisors(leading):
                candidates.add(Fraction(p, q))
                candidates.add(Fraction(-p, q))
        found = None
        for candidate in sorted(candidates):
            if _eval_coeffs(remaining, candidate) == 0:
                found = candidate
                break
        if found is None:
            break
        roots.append(found)
        remaining = _deflate(remaining, found) or {}
    return roots, remaining


def _surds_for_remaining(
    remaining: dict[int, Fraction]
) -> tuple[list[Root], str]:
    if not remaining:
        return [], ""
    degree = max(remaining)
    if degree == 1:
        root = -remaining.get(0, Fraction(0)) / remaining[1]
        return [Root(_fmt(root), root)], "Остаток свёрнут в линейный множитель."
    if degree == 2:
        roots, info = _quadratic_roots(
            remaining[2], remaining.get(1, Fraction(0)), remaining.get(0, Fraction(0))
        )
        return roots, info
    return [], "Остаток степени > 2 не раскладывается рациональными корнями."


# ---------------------------------------------------------------------------
# Single equation
# ---------------------------------------------------------------------------
def _domain_roots(den: Poly, var: str) -> list[Fraction]:
    if not _vars_of(den):
        return []
    try:
        coeffs = _coefficients(den, var)
    except UnsupportedEquation:
        return []
    if not coeffs:
        return []
    degree = max(coeffs)
    if degree <= 0:
        return []
    if degree == 1:
        return [-coeffs.get(0, Fraction(0)) / coeffs[1]]
    if degree == 2:
        roots, _ = _quadratic_roots(
            coeffs[2], coeffs.get(1, Fraction(0)), coeffs.get(0, Fraction(0))
        )
        return [root.value for root in roots if root.value is not None]
    rational, remaining = _rational_roots(coeffs)
    surd_roots, _ = _surds_for_remaining(remaining)
    return [*rational, *(root.value for root in surd_roots if root.value is not None)]


def _solve_single(rational: _Rational, lhs: str, rhs: str) -> EquationResult:
    variables = _vars_of(rational.num) | _vars_of(rational.den)
    result = EquationResult(equation=f"{lhs} = {rhs}")
    if not variables:
        value = rational.num.get((), Fraction(0))
        if value == 0:
            result.kind = "тождество"
            result.status = "identity"
            result.message = "Уравнение верно при любом значении переменной."
        else:
            result.kind = "противоречие"
            result.status = "no_solution"
            result.message = f"Получено {_fmt(value)} = 0 — решений нет."
        return result
    if len(variables) > 1:
        raise UnsupportedEquation(
            "несколько переменных в одном уравнении; используйте систему через ';'"
        )

    var = next(iter(variables))
    result.variable = var
    coeffs = _coefficients(rational.num, var)
    degree = max(coeffs) if coeffs else 0
    result.kind = {1: "линейное", 2: "квадратное", 3: "кубическое"}.get(
        degree, f"многочлен степени {degree}" if degree else "тождество"
    )
    result.steps.append(
        f"Переносим всё в левую часть: f({var}) = {lhs} − ({rhs}) = 0"
    )
    if coeffs:
        result.steps.append(f"f({var}) = {_format_poly(coeffs, var)}")

    excluded = _domain_roots(rational.den, var)
    if _vars_of(rational.den):
        result.domain.append(f"{var} ≠ " + ", ".join(_fmt(root) for root in excluded))

    if not coeffs:
        result.status = "identity"
        result.message = "После сокращения уравнение обратилось в 0 = 0."
        return result

    if degree == 1:
        a = coeffs[1]
        b = coeffs.get(0, Fraction(0))
        root = -b / a
        result.steps.append(f"{_format_poly(coeffs, var)} = 0")
        result.steps.append(f"{var} = −b/a = −({_fmt(b)})/({_fmt(a)}) = {_fmt(root)}")
        result.roots.append(Root(_fmt(root), root))
    elif degree == 2:
        a = coeffs[2]
        b = coeffs.get(1, Fraction(0))
        c = coeffs.get(0, Fraction(0))
        roots, info = _quadratic_roots(a, b, c)
        result.steps.append(info)
        result.steps.append(f"{var} = (−b ± √D)/(2a)")
        result.roots.extend(roots)
    else:
        rational_roots, remaining = _rational_roots(coeffs)
        for root in rational_roots:
            result.roots.append(Root(_fmt(root), root))
        result.steps.append(
            "Ищем рациональные корни по теореме о рациональных корнях"
            + (f": {', '.join(_fmt(root) for root in rational_roots)}" if rational_roots else " — не найдены")
        )
        surd_roots, surd_info = _surds_for_remaining(remaining)
        if surd_info:
            result.steps.append(surd_info)
        result.roots.extend(surd_roots)
        if remaining and max(remaining) > 2:
            result.message = (
                "Корни найдены частично: остаток степени "
                f"{max(remaining)} требует численных методов или sympy."
            )

    if excluded:
        filtered: list[Root] = []
        removed: list[str] = []
        for root in result.roots:
            if root.value is not None and root.value in excluded:
                removed.append(_fmt(root.value))
            else:
                filtered.append(root)
        result.roots = filtered
        if removed:
            result.steps.append(
                "Исключены по ОДЗ (знаменатель = 0): " + ", ".join(removed)
            )

    if result.message:
        result.status = "partial"
    elif result.roots:
        result.status = "solved"
    else:
        result.status = "no_solution"
        result.message = "Действительных рациональных корней не найдено."

    result.steps.extend(_verification_steps(result, coeffs, var))
    result.lean = _lean_for_single(lhs, rhs, var, result.roots)
    return result


def _verification_steps(
    result: EquationResult, coeffs: dict[int, Fraction], var: str
) -> list[str]:
    lines: list[str] = []
    for root in result.roots:
        if root.value is not None:
            check = _eval_coeffs(coeffs, root.value)
            lines.append(
                f"Проверка {var} = {_fmt(root.value)}: f({var}) = {_fmt(check)}"
                + (" ✓" if check == 0 else " ✗")
            )
        else:
            lines.append(
                f"Проверка {var} = {root.text}: подстановка даёт иррациональное/комплексное "
                "выражение; корень получен по формуле, проверьте приближённо."
            )
    return lines


# ---------------------------------------------------------------------------
# Linear systems
# ---------------------------------------------------------------------------
def _solve_system(equations: list[tuple[str, str]]) -> EquationResult:
    parsed = [_rational_difference(f"{lhs} = {rhs}") for lhs, rhs in equations]
    joined = "; ".join(f"{lhs} = {rhs}" for lhs, rhs in equations)
    result = EquationResult(equation=joined, kind="система линейных уравнений")
    all_vars: set[str] = set()
    for rational, _lhs, _rhs in parsed:
        all_vars |= _vars_of(rational.num) | _vars_of(rational.den)
    variables = sorted(all_vars)
    result.variable = ", ".join(variables)
    if not variables:
        raise UnsupportedEquation("в системе нет переменных")

    rows: list[tuple[list[Fraction], Fraction]] = []
    for rational, _lhs, _rhs in parsed:
        if _vars_of(rational.den):
            raise UnsupportedEquation(
                "системы с переменной в знаменателе не поддерживаются"
            )
        den_value = rational.den.get((), Fraction(1))
        if den_value == 0:
            raise EquationError("нулевой знаменатель")
        num = _scale(rational.num, Fraction(1, 1) / den_value)
        coeffs = {name: Fraction(0) for name in variables}
        constant = Fraction(0)
        for key, value in num.items():
            if not key:
                constant += value
                continue
            if len(key) != 1 or key[0][1] != 1:
                raise UnsupportedEquation("система нелинейна")
            coeffs[key[0][0]] += value
        rows.append(([coeffs[name] for name in variables], -constant))

    result.steps.append(
        "Матрица системы (" + ", ".join(variables) + "): "
        + "; ".join(
            "[" + ", ".join(_fmt(value) for value in row) + f" | {_fmt(rhs)}]"
            for row, rhs in rows
        )
    )
    matrix = [row[:] + [rhs] for row, rhs in rows]
    row_count = len(matrix)
    col_count = len(variables)
    rank = 0
    pivots: list[int] = []
    for col in range(col_count):
        pivot = next(
            (row for row in range(rank, row_count) if matrix[row][col] != 0), None
        )
        if pivot is None:
            continue
        matrix[rank], matrix[pivot] = matrix[pivot], matrix[rank]
        divisor = matrix[rank][col]
        matrix[rank] = [value / divisor for value in matrix[rank]]
        for row in range(row_count):
            if row != rank and matrix[row][col] != 0:
                factor = matrix[row][col]
                matrix[row] = [
                    current - factor * base
                    for current, base in zip(matrix[row], matrix[rank])
                ]
        pivots.append(col)
        rank += 1

    for row in range(rank, row_count):
        if all(value == 0 for value in matrix[row][:col_count]) and matrix[row][col_count] != 0:
            result.status = "no_solution"
            result.message = "Система несовместна (противоречивое уравнение)."
            return result

    if rank < col_count:
        free = [variables[col] for col in range(col_count) if col not in pivots]
        result.status = "partial"
        result.message = "Система недоопределена, свободные переменные: " + ", ".join(free)
        return result

    solution = {variables[pivots[row]]: matrix[row][col_count] for row in range(rank)}
    result.system_solution = {name: _fmt(value) for name, value in solution.items()}
    result.status = "system"
    result.steps.append(
        "Решение: " + ", ".join(f"{name} = {_fmt(value)}" for name, value in solution.items())
    )
    result.lean = _lean_for_system(equations, solution)
    return result


# ---------------------------------------------------------------------------
# Lean snippets
# ---------------------------------------------------------------------------
def _lean_real(value: Fraction) -> str:
    if value.denominator == 1:
        return f"({value.numerator} : ℝ)"
    return f"(({value.numerator}/{value.denominator}) : ℝ)"


def _lean_substitute(expression: str, assignment: dict[str, Fraction]) -> str:
    normalized = _normalize(expression)

    def replace(match: re.Match[str]) -> str:
        name = match.group(0)
        if name in assignment:
            return _lean_real(assignment[name])
        return name

    return _IDENT_RE.sub(replace, normalized)


def _lean_for_single(
    lhs: str, rhs: str, var: str, roots: list[Root]
) -> str:
    rational_roots = [root for root in roots if root.value is not None]
    lines = ["import Mathlib", ""]
    if rational_roots:
        for root in rational_roots:
            left = _lean_substitute(lhs, {var: root.value})
            right = _lean_substitute(rhs, {var: root.value})
            lines.append(f"example : {left} = {right} := by norm_num")
        lines.append("")
    lines.append(
        "-- Полное доказательство эквивалентности преобразований требует ручных лемм."
    )
    lines.append("-- theorem solution_set_complete : True := by")
    lines.append("--   sorry")
    return "\n".join(lines)


def _lean_for_system(
    equations: list[tuple[str, str]], solution: dict[str, Fraction]
) -> str:
    lines = ["import Mathlib", ""]
    for lhs, rhs in equations:
        left = _lean_substitute(lhs, solution)
        right = _lean_substitute(rhs, solution)
        lines.append(f"example : {left} = {right} := by norm_num")
    lines.append("")
    lines.append("-- Полное доказательство единственности решения требует ручных лемм.")
    lines.append("-- theorem solution_unique : True := by")
    lines.append("--   sorry")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def _split_statements(line: str) -> list[str]:
    if ";" in line:
        parts = [part.strip() for part in line.split(";") if part.strip()]
        if len(parts) >= 2 and all("=" in part for part in parts):
            return parts
    return [line.strip()]


def solve_text(text: str, *, include_lean: bool = False) -> list[EquationResult]:
    results: list[EquationResult] = []
    for raw_line in text.splitlines():
        line = re.split(r"(?://|#)", raw_line, maxsplit=1)[0].strip()
        if not line:
            continue
        statements = _split_statements(line)
        try:
            if len(statements) > 1:
                pairs = []
                for statement in statements:
                    if statement.count("=") != 1:
                        raise EquationError("в системе у каждого уравнения должен быть один '='")
                    lhs, rhs = statement.split("=", 1)
                    pairs.append((lhs.strip(), rhs.strip()))
                results.append(_solve_system(pairs))
            else:
                rational, lhs, rhs = _rational_difference(line)
                results.append(_solve_single(rational, lhs, rhs))
        except (EquationError, ZeroDivisionError) as exc:
            results.append(
                EquationResult(
                    equation=line,
                    status="error",
                    message=str(exc),
                )
            )
    return results


def solve_file(path: Path, *, include_lean: bool = False) -> list[EquationResult]:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise EquationError(f"не удалось определить кодировку файла {path}")
    return solve_text(text, include_lean=include_lean)


@dataclass
class LeanCheck:
    available: bool
    command: str
    ok: bool
    output: str
    status: str

    def format(self) -> str:
        lines = [f"Проверка Lean: {self.status}"]
        if self.command:
            lines.append(f"Команда: {self.command}")
        if self.output:
            lines.append("Вывод компилятора:")
            lines.extend(f"  {line}" for line in self.output.splitlines()[:60])
        return "\n".join(lines)


def run_lean_check(snippet: str, *, timeout: int = 30) -> LeanCheck:
    """Run Lean 4 on the generated snippet, honestly reporting unavailable tooling."""

    lean = shutil.which("lean")
    lake = shutil.which("lake")
    if not lean and not lake:
        return LeanCheck(
            False,
            "",
            False,
            "",
            "Lean/lake не установлены — проверка не выполнялась.",
        )
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "VortexCheck.lean"
        source.write_text(snippet, encoding="utf-8")
        command = (
            [lean, str(source)]
            if lean
            else [lake, "env", "lean", str(source)]
        )
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return LeanCheck(
                True,
                " ".join(command),
                False,
                "",
                f"TIMEOUT > {timeout}s",
            )
        except OSError as exc:
            return LeanCheck(True, " ".join(command), False, "", f"ERROR: {exc}")
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        status = "OK" if result.returncode == 0 else f"FAILED (exit {result.returncode})"
        return LeanCheck(
            True,
            " ".join(command),
            result.returncode == 0,
            output,
            status,
        )


def format_result(result: EquationResult, *, include_lean: bool = False) -> str:
    lines = ["=" * 64, f"Уравнение: {result.equation}"]
    if result.kind != "unknown":
        lines.append(f"Тип: {result.kind}")
    if result.variable:
        lines.append(f"Переменная: {result.variable}")
    if result.domain:
        lines.append("ОДЗ: " + "; ".join(result.domain))
    if result.steps:
        lines.append("Шаги:")
        lines.extend(f"  {index}. {step}" for index, step in enumerate(result.steps, 1))
    if result.system_solution:
        lines.append(
            "Ответ: " + ", ".join(f"{name} = {value}" for name, value in result.system_solution.items())
        )
    elif result.roots:
        lines.append("Ответ: " + ", ".join(root.text for root in result.roots))
    if result.message:
        lines.append(f"Комментарий: {result.message}")
    if include_lean and result.lean:
        lines.append("Lean 4:")
        lines.append("```lean")
        lines.extend(result.lean.splitlines())
        lines.append("```")
        check = run_lean_check(result.lean)
        lines.append("Проверка Lean:")
        lines.append("```text")
        lines.extend(check.format().splitlines())
        lines.append("```")
    return "\n".join(lines)


def format_report(results: list[EquationResult], *, include_lean: bool = False) -> str:
    if not results:
        return "В файле не найдено ни одного уравнения."
    blocks = [format_result(result, include_lean=include_lean) for result in results]
    total = len(results)
    solved = sum(1 for result in results if result.status in ("solved", "system", "identity"))
    failed = sum(1 for result in results if result.status == "error")
    header = f"Обработано уравнений: {total} | решено: {solved} | ошибок: {failed}"
    return format_math_text("\n\n".join([header, *blocks]))
