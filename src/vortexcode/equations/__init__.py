"""Equation solving helpers for the VortexCode MATH-LEAN mode."""

from .solver import (
    EquationError,
    EquationResult,
    Root,
    UnsupportedEquation,
    format_report,
    format_result,
    solve_file,
    solve_text,
)

__all__ = [
    "EquationError",
    "EquationResult",
    "Root",
    "UnsupportedEquation",
    "format_report",
    "format_result",
    "solve_file",
    "solve_text",
]
