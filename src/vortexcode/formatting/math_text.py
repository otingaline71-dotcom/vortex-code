"""Convert common TeX/LaTeX math into readable terminal Unicode.

The formatter is intentionally conservative: fenced code blocks and inline code
are preserved verbatim (so Lean/Python snippets are never rewritten). It is meant
as a safety net for LLM answers, not a full LaTeX engine.
"""

from __future__ import annotations

import re
from collections.abc import Callable

_CODE_RE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]+`)", re.DOTALL)

_SUPERSCRIPT = {
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵",
    "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹", "+": "⁺", "-": "⁻",
    "=": "⁼", "(": "⁽", ")": "⁾", "n": "ⁿ", "i": "ⁱ",
    "a": "ᵃ", "b": "ᵇ", "c": "ᶜ", "d": "ᵈ", "e": "ᵉ", "f": "ᶠ",
    "g": "ᵍ", "h": "ʰ", "j": "ʲ", "k": "ᵏ", "l": "ˡ", "m": "ᵐ",
    "o": "ᵒ", "p": "ᵖ", "r": "ʳ", "s": "ˢ", "t": "ᵗ", "u": "ᵘ",
    "v": "ᵛ", "w": "ʷ", "x": "ˣ", "y": "ʸ", "z": "ᶻ",
    "A": "ᴬ", "B": "ᴮ", "D": "ᴰ", "E": "ᴱ", "G": "ᴳ", "H": "ᴴ",
    "I": "ᴵ", "J": "ᴶ", "K": "ᴷ", "L": "ᴸ", "M": "ᴹ", "N": "ᴺ",
    "O": "ᴼ", "P": "ᴾ", "R": "ᴿ", "T": "ᵀ", "U": "ᵁ", "V": "ⱽ",
    "W": "ᵂ",
}
_SUBSCRIPT = {
    "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄", "5": "₅",
    "6": "₆", "7": "₇", "8": "₈", "9": "₉", "+": "₊", "-": "₋",
    "=": "₌", "(": "₍", ")": "₎", "a": "ₐ", "e": "ₑ", "h": "ₕ",
    "i": "ᵢ", "j": "ⱼ", "k": "ₖ", "l": "ₗ", "m": "ₘ", "n": "ₙ",
    "o": "ₒ", "p": "ₚ", "r": "ᵣ", "s": "ₛ", "t": "ₜ", "u": "ᵤ",
    "v": "ᵥ", "x": "ₓ",
}
_SYMBOLS = {
    "leftrightarrow": "⇔",
    "Leftrightarrow": "⇔",
    "iff": "⇔",
    "rightarrow": "→",
    "to": "→",
    "Rightarrow": "⇒",
    "implies": "⇒",
    "leftarrow": "←",
    "Leftarrow": "⇐",
    "mapsto": "↦",
    "quad": "  ",
    "qquad": "    ",
    "cdot": "·",
    "times": "×",
    "pm": "±",
    "mp": "∓",
    "neq": "≠",
    "ne": "≠",
    "leq": "≤",
    "le": "≤",
    "geq": "≥",
    "ge": "≥",
    "in": "∈",
    "notin": "∉",
    "subset": "⊂",
    "subseteq": "⊆",
    "supset": "⊃",
    "supseteq": "⊇",
    "cup": "∪",
    "cap": "∩",
    "emptyset": "∅",
    "varnothing": "∅",
    "infty": "∞",
    "approx": "≈",
    "equiv": "≡",
    "sim": "∼",
    "propto": "∝",
    "forall": "∀",
    "exists": "∃",
    "neg": "¬",
    "land": "∧",
    "lor": "∨",
    "wedge": "∧",
    "vee": "∨",
    "sum": "Σ",
    "prod": "Π",
    "int": "∫",
    "oint": "∮",
    "partial": "∂",
    "nabla": "∇",
    "degree": "°",
    "ldots": "…",
    "dots": "…",
    "cdots": "⋯",
    "ln": "ln",
    "log": "log",
    "sin": "sin",
    "cos": "cos",
    "tan": "tan",
    "cot": "cot",
    "sec": "sec",
    "csc": "csc",
    "exp": "exp",
    "lim": "lim",
    "max": "max",
    "min": "min",
    "sup": "sup",
    "inf": "inf",
    "det": "det",
    "gcd": "gcd",
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ε",
    "varepsilon": "ε",
    "zeta": "ζ",
    "eta": "η",
    "theta": "θ",
    "vartheta": "ϑ",
    "iota": "ι",
    "kappa": "κ",
    "lambda": "λ",
    "mu": "μ",
    "nu": "ν",
    "xi": "ξ",
    "omicron": "ο",
    "pi": "π",
    "varpi": "ϖ",
    "rho": "ρ",
    "sigma": "σ",
    "varsigma": "ς",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "φ",
    "varphi": "φ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Upsilon": "Υ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
    "left": "",
    "right": "",
    "big": "",
    "Big": "",
    "bigg": "",
    "Bigg": "",
    "displaystyle": "",
    "textstyle": "",
    "limits": "",
    "nolimits": "",
    "space": " ",
}
_SET_MAP = {"R": "ℝ", "Z": "ℤ", "N": "ℕ", "C": "ℂ", "Q": "ℚ", "P": "ℙ"}
_CMD_RE = re.compile(r"\\([A-Za-z]+)(?![A-Za-z])")
_SUP_BRACED = re.compile(r"(?<![A-Za-z_\"'`])([A-Za-z0-9)\]])\^\{([^{}]+)\}")
_SUP_SIMPLE = re.compile(r"(?<![A-Za-z_\"'`])([A-Za-z0-9)\]])\^([0-9]+|[A-Za-z])")
_SUB_BRACED = re.compile(r"(?<![A-Za-z_\"'`])([A-Za-z0-9)\]])\_\{([^{}]+)\}")
_SUB_SIMPLE = re.compile(r"(?<![A-Za-z_\"'`])([A-Za-z0-9)\]])\_([0-9]+|[A-Za-z])")
_PRIME_RE = re.compile(r"([A-Za-z])('{1,3})(?=[\s,.;:()\[\]=+\-*/]|$)")
_MATH_HINT_RE = re.compile(
    r"\\[A-Za-z]+|\^|_\{|['′]{2}|[=<>]|"
    r"[α-ωΑ-Ωℝℤℕℂ∞≤≥≠⇔→←∫ΣΠ√±×·]"
)
_BRACKET_LINE_RE = re.compile(r"\s*\[\s*(.+?)\s*\]\s*", re.DOTALL)


def _balanced_braces(text: str, start: int) -> tuple[str, int]:
    if start >= len(text) or text[start] != "{":
        return "", start
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1 : index], index + 1
    return text[start + 1 :], len(text)


def _replace_one_arg(text: str, command: str, renderer: Callable[[str], str]) -> str:
    needle = "\\" + command
    out: list[str] = []
    index = 0
    while True:
        found = text.find(needle, index)
        if found == -1:
            break
        after = found + len(needle)
        if after < len(text) and text[after].isalpha():
            out.append(text[index:after])
            index = after
            continue
        cursor = after
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            out.append(text[index:after])
            index = after
            continue
        content, end = _balanced_braces(text, cursor)
        out.append(text[index:found])
        out.append(renderer(content))
        index = end
    out.append(text[index:])
    return "".join(out)


def _replace_frac(text: str) -> str:
    needle = "\\frac"
    out: list[str] = []
    index = 0
    while True:
        found = text.find(needle, index)
        if found == -1:
            break
        after = found + len(needle)
        if after < len(text) and text[after].isalpha():
            out.append(text[index:after])
            index = after
            continue
        cursor = after
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            out.append(text[index:after])
            index = after
            continue
        numerator, end_one = _balanced_braces(text, cursor)
        cursor = end_one
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            out.append(text[index:after])
            index = after
            continue
        denominator, end_two = _balanced_braces(text, cursor)
        num = _format_math(numerator).strip()
        den = _format_math(denominator).strip()
        if re.search(r"[+\-=\s]", num) or re.search(r"[+\-=\s]", den):
            rendered = f"({num})/({den})"
        else:
            rendered = f"{num}/{den}"
        out.append(text[index:found])
        out.append(rendered)
        index = end_two
    out.append(text[index:])
    return "".join(out)


def _to_superscript(content: str) -> str | None:
    converted = "".join(_SUPERSCRIPT.get(char, "") for char in content)
    return converted if converted else None


def _to_subscript(content: str) -> str | None:
    converted = "".join(_SUBSCRIPT.get(char, "") for char in content)
    return converted if converted else None


def _looks_math(text: str) -> bool:
    return bool(_MATH_HINT_RE.search(text))


def _format_math(text: str) -> str:
    text = text.replace("\\%", "\x00PCT\x00").replace("\\$", "\x00USD\x00")
    text = text.replace("\\&", "\x00AMP\x00").replace("\\#", "\x00HASH\x00")
    text = text.replace("\\_", "\x00UNDER\x00")
    text = text.replace("\\{", "\x00LBRACE\x00").replace("\\}", "\x00RBRACE\x00")
    text = text.replace("\\ ", " ")

    text = re.sub(r"\\\[(.*?)\\\]", lambda m: m.group(1), text, flags=re.DOTALL)
    text = re.sub(r"\\\((.*?)\\\)", lambda m: m.group(1), text, flags=re.DOTALL)
    text = re.sub(r"\$\$(.*?)\$\$", lambda m: m.group(1), text, flags=re.DOTALL)
    text = re.sub(
        r"(?<!\$)\$([^$\n]+?)\$(?!\$)",
        lambda m: m.group(1) if _looks_math(m.group(1)) else m.group(0),
        text,
    )

    text = _replace_frac(text)
    text = _replace_one_arg(text, "sqrt", lambda value: f"√({_format_math(value).strip()})")
    for command in ("boxed", "text", "mathrm", "operatorname", "mathbb"):
        if command == "mathbb":
            text = _replace_one_arg(
                text,
                command,
                lambda value: _SET_MAP.get(value.strip(), value.strip()),
            )
        else:
            text = _replace_one_arg(text, command, lambda value: _format_math(value))
    for command in ("overline", "underline", "hat", "bar", "vec"):
        text = _replace_one_arg(text, command, lambda value: _format_math(value))

    text = re.sub(r"\\begin\{[^}]+\}", "", text)
    text = re.sub(r"\\end\{[^}]+\}", "", text)
    text = text.replace("\\\\", "\n").replace("&", " ")
    text = text.replace("\\,", " ").replace("\\;", " ").replace("\\:", " ")
    text = text.replace("\\!", "")

    def command_repl(match: re.Match[str]) -> str:
        name = match.group(1)
        return _SYMBOLS.get(name, name)

    text = _CMD_RE.sub(command_repl, text)

    def sup_braced(match: re.Match[str]) -> str:
        converted = _to_superscript(match.group(2))
        return f"{match.group(1)}{converted}" if converted else f"{match.group(1)}^({_format_math(match.group(2))})"

    def sup_simple(match: re.Match[str]) -> str:
        converted = _to_superscript(match.group(2))
        return f"{match.group(1)}{converted}" if converted else match.group(0)

    def sub_braced(match: re.Match[str]) -> str:
        converted = _to_subscript(match.group(2))
        return f"{match.group(1)}{converted}" if converted else f"{match.group(1)}_({_format_math(match.group(2))})"

    def sub_simple(match: re.Match[str]) -> str:
        converted = _to_subscript(match.group(2))
        return f"{match.group(1)}{converted}" if converted else match.group(0)

    text = _SUP_BRACED.sub(sup_braced, text)
    text = _SUP_SIMPLE.sub(sup_simple, text)
    text = _SUB_BRACED.sub(sub_braced, text)
    text = _SUB_SIMPLE.sub(sub_simple, text)

    def prime_repl(match: re.Match[str]) -> str:
        primes = {"'": "′", "''": "″", "'''": "‴"}
        return match.group(1) + primes.get(match.group(2), "′")

    text = _PRIME_RE.sub(prime_repl, text)
    text = text.replace("{", "").replace("}", "")
    text = text.replace("\x00PCT\x00", "%").replace("\x00USD\x00", "$")
    text = text.replace("\x00AMP\x00", "&").replace("\x00HASH\x00", "#")
    text = text.replace("\x00UNDER\x00", "_")
    text = text.replace("\x00LBRACE\x00", "{").replace("\x00RBRACE\x00", "}")

    trailing = "\n" if text.endswith("\n") else ""
    lines: list[str] = []
    for line in text.splitlines():
        match = _BRACKET_LINE_RE.fullmatch(line)
        if match and _looks_math(match.group(1)):
            lines.append(match.group(1))
        else:
            lines.append(line)
    return "\n".join(lines) + trailing


def format_math_text(text: str) -> str:
    """Normalize TeX/math symbols outside fenced and inline code blocks."""

    if not text:
        return text
    if not _MATH_HINT_RE.search(text):
        return text
    parts = _CODE_RE.split(text)
    result: list[str] = []
    for part in parts:
        if not part:
            continue
        if _CODE_RE.fullmatch(part):
            result.append(part)
        else:
            result.append(_format_math(part))
    return "".join(result)
