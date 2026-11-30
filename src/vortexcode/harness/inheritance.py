"""
Code Inheritance & Deterministic Self-Repair Engine for VortexCode.

Instead of destructively overwriting existing working code with incomplete drafts,
`CodeInheritanceEngine`:
1. Structurally inherits existing imports, constants, functions, classes, and methods
   from the parent file via Python AST, overlaying only overridden or newly added symbols.
2. Supports explicit OOP subclass generation (`class Child(Base):`) while preserving
   the base class 100% intact.
3. Performs deterministic AST self-repair (missing stdlib imports, duplicate definitions,
   accidentally dropped `self.<method>()` helpers recovered from parent code).
4. Persists generation lineage under `.vortex_verify/lineage/` with instant rollback
   to any healthy parent generation if verification fails.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import textwrap
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from vortexcode.environment.sandbox import SandboxVerifier
from vortexcode.harness.telemetry import HarnessTracer
from vortexcode.plugins.base import InheritancePluginConfig, VortexPlugin

_REPAIRABLE_STDLIB_MODULES = {
    "asyncio",
    "base64",
    "collections",
    "csv",
    "datetime",
    "functools",
    "hashlib",
    "http",
    "itertools",
    "json",
    "math",
    "os",
    "pathlib",
    "random",
    "re",
    "shutil",
    "sqlite3",
    "subprocess",
    "sys",
    "tempfile",
    "threading",
    "time",
    "typing",
    "unittest",
    "urllib",
}


@dataclass
class InheritanceResult:
    file_path: str
    generation: int
    code: str
    inherited_symbols: list[str] = field(default_factory=list)
    overridden_symbols: list[str] = field(default_factory=list)
    added_symbols: list[str] = field(default_factory=list)
    inherited_imports: list[str] = field(default_factory=list)
    repairs_applied: list[str] = field(default_factory=list)
    passed: bool = True
    syntax_error: str | None = None
    parent_hash: str = ""
    child_hash: str = ""
    lineage_file: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def format_summary(self) -> str:
        if not self.passed and self.syntax_error:
            return f"❌ Наследование отклонено (SyntaxError): {self.syntax_error}"
        parts = [f"🧬 Наследование кода (gen #{self.generation}):"]
        if self.inherited_symbols:
            parts.append(f"унаследовано={len(self.inherited_symbols)} ({', '.join(self.inherited_symbols[:6])})")
        if self.overridden_symbols:
            parts.append(f"переопределено={len(self.overridden_symbols)} ({', '.join(self.overridden_symbols[:6])})")
        if self.added_symbols:
            parts.append(f"добавлено={len(self.added_symbols)} ({', '.join(self.added_symbols[:6])})")
        if self.inherited_imports:
            parts.append(f"импорты=+{len(self.inherited_imports)}")
        if self.repairs_applied:
            parts.append(f"авто-исправления={'; '.join(self.repairs_applied[:4])}")
        return " | ".join(parts)


def _sha256_short(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def _extract_node_source(lines: list[str], node: ast.AST) -> str:
    decs = getattr(node, "decorator_list", None) or []
    start_ln = min([getattr(node, "lineno", 1)] + [getattr(d, "lineno", 1) for d in decs])
    end_ln = getattr(node, "end_lineno", start_ln) or start_ln
    return "\n".join(lines[max(0, start_ln - 1) : end_ln])


def _strip_indent_prefix(block: str, indent_cols: int) -> str:
    if indent_cols <= 0:
        return block
    prefix = " " * indent_cols
    out: list[str] = []
    for ln in block.splitlines():
        if ln.startswith(prefix):
            out.append(ln[indent_cols:])
        elif ln.strip() == "":
            out.append("")
        else:
            out.append(ln.lstrip(" "))
    return "\n".join(out)


def _indent_block(block: str, prefix: str = "    ") -> str:
    out: list[str] = []
    for ln in block.splitlines():
        out.append(f"{prefix}{ln}" if ln.strip() else "")
    return "\n".join(out)


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, ast.Compare) and len(test.comparators) == 1:
        left, right = test.left, test.comparators[0]
        names = [
            left.id if isinstance(left, ast.Name) else None,
            right.id if isinstance(right, ast.Name) else None,
        ]
        consts = [
            left.value if isinstance(left, ast.Constant) else None,
            right.value if isinstance(right, ast.Constant) else None,
        ]
        return "__name__" in names and "__main__" in consts
    return False


def _assign_target_names(node: ast.stmt) -> list[str]:
    names: list[str] = []
    if isinstance(node, ast.Assign):
        for tgt in node.targets:
            for sub in ast.walk(tgt):
                if isinstance(sub, ast.Name):
                    names.append(sub.id)
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        names.append(node.target.id)
    return names


def _method_key(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, str]:
    for dec in node.decorator_list:
        dec_txt = ast.unparse(dec) if hasattr(ast, "unparse") else ""
        if dec_txt.endswith(".setter"):
            return (node.name, "setter")
        if dec_txt.endswith(".deleter"):
            return (node.name, "deleter")
    return (node.name, "")


def _is_docstring_expr(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _collect_import_bound_names(body: list[ast.stmt]) -> set[str]:
    bound: set[str] = set()
    for node in body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound.add(alias.asname or alias.name)
    return bound


def _render_missing_import(node: ast.Import | ast.ImportFrom, already_bound: set[str]) -> tuple[str | None, list[str]]:
    added_names: list[str] = []
    if isinstance(node, ast.Import):
        kept: list[str] = []
        for alias in node.names:
            bname = alias.asname or alias.name.split(".")[0]
            if bname not in already_bound:
                kept.append(f"{alias.name} as {alias.asname}" if alias.asname else alias.name)
                added_names.append(bname)
        if not kept:
            return None, []
        return f"import {', '.join(kept)}", added_names

    if isinstance(node, ast.ImportFrom):
        if node.module == "__future__":
            return None, []
        kept = []
        for alias in node.names:
            bname = alias.asname or alias.name
            if bname not in already_bound or alias.name == "*":
                kept.append(f"{alias.name} as {alias.asname}" if alias.asname else alias.name)
                added_names.append(bname)
        if not kept:
            return None, []
        dots = "." * (node.level or 0)
        mod = node.module or ""
        return f"from {dots}{mod} import {', '.join(kept)}", added_names
    return None, []


class CodeInheritanceEngine:
    """AST-based structural inheritance, subclass creation, deterministic repair, and lineage store."""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        tracer: HarnessTracer | None = None,
        config: InheritancePluginConfig | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.tracer = tracer
        self.config = config or InheritancePluginConfig()
        self.lineage_root = self.workspace_dir / ".vortex_verify" / "lineage"
        self.lineage_root.mkdir(parents=True, exist_ok=True)
        self.sandbox_verifier = SandboxVerifier()

    def _file_lineage_dir(self, file_path: Path) -> Path:
        p = Path(file_path).resolve()
        try:
            rel = str(p.relative_to(self.workspace_dir))
        except ValueError:
            rel = str(p)
        safe = re.sub(r"[^A-Za-z0-9_.\-]+", "_", rel).strip("_") or "module"
        digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:8]
        d = self.lineage_root / f"{safe[:48]}_{digest}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _read_lineage_index(self, lineage_dir: Path) -> list[dict[str, Any]]:
        idx_path = lineage_dir / "lineage_index.json"
        if not idx_path.exists():
            return []
        try:
            data = json.loads(idx_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _write_lineage_index(self, lineage_dir: Path, entries: list[dict[str, Any]]) -> None:
        idx_path = lineage_dir / "lineage_index.json"
        idx_path.write_text(json.dumps(entries[-40:], indent=2, ensure_ascii=False), encoding="utf-8")

    def _save_generation(
        self,
        file_path: Path,
        code: str,
        *,
        parent_hash: str,
        meta: dict[str, Any],
    ) -> tuple[int, Path]:
        lineage_dir = self._file_lineage_dir(file_path)
        entries = self._read_lineage_index(lineage_dir)
        next_gen = (max((int(e.get("generation") or 0) for e in entries), default=0) + 1)
        gen_file = lineage_dir / f"gen_{next_gen:03d}.py"
        gen_file.write_text(code, encoding="utf-8")
        record = {
            "generation": next_gen,
            "file_path": str(Path(file_path).resolve()),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "parent_hash": parent_hash,
            "child_hash": _sha256_short(code),
            "lineage_file": str(gen_file),
            **meta,
        }
        entries.append(record)
        self._write_lineage_index(lineage_dir, entries)
        return next_gen, gen_file

    def _merge_class_defs(
        self,
        base_cls: ast.ClassDef,
        base_lines: list[str],
        child_cls: ast.ClassDef,
        child_lines: list[str],
        stats: dict[str, list[str]],
    ) -> str:
        """Merge `base_cls` and `child_cls`, inheriting untouched attributes/methods and applying overrides."""
        # Build header (with child decorators, or base decorators if child dropped them)
        child_dec_lines = [_extract_node_source(child_lines, d) for d in child_cls.decorator_list]
        base_dec_lines = [_extract_node_source(base_lines, d) for d in base_cls.decorator_list]
        decs = child_dec_lines or base_dec_lines

        # Header line from class keyword up to ':'
        if not child_cls.bases and base_cls.bases:
            hdr_line = base_lines[base_cls.lineno - 1].lstrip()
        else:
            hdr_line = child_lines[child_cls.lineno - 1].lstrip()

        header_parts = decs + [hdr_line]

        # Extract base members in order
        base_doc = ""
        base_assigns: dict[str, str] = {}
        base_methods: dict[tuple[str, str], str] = {}
        base_method_order: list[tuple[str, str]] = []
        base_other: list[str] = []

        for idx, stmt in enumerate(base_cls.body):
            raw_stmt = _strip_indent_prefix(_extract_node_source(base_lines, stmt), getattr(stmt, "col_offset", 4))
            if idx == 0 and _is_docstring_expr(stmt):
                base_doc = raw_stmt
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = _method_key(stmt)
                base_methods[key] = raw_stmt
                if key not in base_method_order:
                    base_method_order.append(key)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                names = _assign_target_names(stmt)
                key_name = ",".join(names) if names else f"__stmt_{idx}"
                base_assigns[key_name] = raw_stmt
            else:
                base_other.append(raw_stmt)

        # Extract child members (deduplicating repeated methods by keeping last)
        child_doc = ""
        child_assigns: dict[str, str] = {}
        child_methods: dict[tuple[str, str], str] = {}
        child_method_order: list[tuple[str, str]] = []
        child_other: list[str] = []

        for idx, stmt in enumerate(child_cls.body):
            raw_stmt = _strip_indent_prefix(_extract_node_source(child_lines, stmt), getattr(stmt, "col_offset", 4))
            if idx == 0 and _is_docstring_expr(stmt):
                child_doc = raw_stmt
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = _method_key(stmt)
                child_methods[key] = raw_stmt
                if key not in child_method_order:
                    child_method_order.append(key)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                names = _assign_target_names(stmt)
                key_name = ",".join(names) if names else f"__stmt_{idx}"
                child_assigns[key_name] = raw_stmt
            else:
                child_other.append(raw_stmt)

        body_blocks: list[str] = []
        doc = child_doc or base_doc
        if doc:
            body_blocks.append(doc)

        # Class-level assignments (inherited then overridden/added)
        seen_assigns: set[str] = set()
        for k, code in base_assigns.items():
            seen_assigns.add(k)
            if k in child_assigns:
                body_blocks.append(child_assigns[k])
            else:
                body_blocks.append(code)
                stats["inherited_symbols"].append(f"{base_cls.name}.{k}")
        for k, code in child_assigns.items():
            if k not in seen_assigns:
                body_blocks.append(code)

        # Class methods (inherited in original order, overrides in-place, new methods appended)
        seen_methods: set[tuple[str, str]] = set()
        for key in base_method_order:
            seen_methods.add(key)
            m_label = f"{base_cls.name}.{key[0]}"
            if key in child_methods:
                body_blocks.append(child_methods[key])
                stats["overridden_symbols"].append(m_label)
            else:
                body_blocks.append(base_methods[key])
                stats["inherited_symbols"].append(m_label)

        for key in child_method_order:
            if key not in seen_methods:
                body_blocks.append(child_methods[key])
                stats["added_symbols"].append(f"{child_cls.name}.{key[0]}")

        for extra in child_other or base_other:
            if extra.strip() != "pass" or not body_blocks:
                body_blocks.append(extra)

        if not body_blocks:
            body_blocks.append("pass")

        indented_body = "\n\n".join(_indent_block(blk, "    ") for blk in body_blocks)
        return "\n".join(header_parts) + "\n" + indented_body

    def inherit_module_source(
        self,
        base_source: str,
        child_source: str,
    ) -> tuple[str, dict[str, list[str]]]:
        """
        Structurally inherit `base_source` (parent) and overlay `child_source` (new changes).
        Preserves untouched imports, constants, functions, classes, and methods.
        """
        stats: dict[str, list[str]] = {
            "inherited_symbols": [],
            "overridden_symbols": [],
            "added_symbols": [],
            "inherited_imports": [],
        }
        if not (base_source or "").strip():
            return child_source, stats

        base_tree = ast.parse(base_source)
        child_tree = ast.parse(child_source)
        base_lines = base_source.splitlines()
        child_lines = child_source.splitlines()

        # 1. Extract module docstrings and __future__ imports
        base_doc = ""
        child_doc = ""
        future_imports: list[str] = []
        seen_futures: set[str] = set()

        def _collect_preamble(tree: ast.Module, lines: list[str], is_child: bool) -> list[ast.stmt]:
            nonlocal base_doc, child_doc
            rest: list[ast.stmt] = []
            for idx, node in enumerate(tree.body):
                if idx == 0 and _is_docstring_expr(node):
                    src = _extract_node_source(lines, node)
                    if is_child:
                        child_doc = src
                    else:
                        base_doc = src
                    continue
                if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                    src = _extract_node_source(lines, node)
                    if src not in seen_futures:
                        seen_futures.add(src)
                        future_imports.append(src)
                    continue
                rest.append(node)
            return rest

        base_body = _collect_preamble(base_tree, base_lines, is_child=False)
        child_body = _collect_preamble(child_tree, child_lines, is_child=True)

        # 2. Imports: keep child imports + inherit missing base imports
        child_bound_imports = _collect_import_bound_names(child_body)
        import_blocks: list[str] = []
        for node in child_body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                import_blocks.append(_extract_node_source(child_lines, node))

        for node in base_body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imp_str, added = _render_missing_import(node, child_bound_imports)
                if imp_str:
                    import_blocks.append(imp_str)
                    child_bound_imports.update(added)
                    stats["inherited_imports"].extend(added)

        # 3. Partition non-import definitions
        child_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        child_classes: dict[str, ast.ClassDef] = {}
        child_assigns: dict[str, str] = {}
        child_assign_order: list[str] = []
        child_main_guard: str | None = None
        child_other: list[str] = []

        for idx, node in enumerate(child_body):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                child_funcs[node.name] = node
            elif isinstance(node, ast.ClassDef):
                child_classes[node.name] = node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                names = _assign_target_names(node)
                key = ",".join(names) if names else f"__child_stmt_{idx}"
                child_assigns[key] = _extract_node_source(child_lines, node)
                if key not in child_assign_order:
                    child_assign_order.append(key)
            elif _is_main_guard(node):
                child_main_guard = _extract_node_source(child_lines, node)
            else:
                child_other.append(_extract_node_source(child_lines, node))

        child_assigned_names: set[str] = set()
        for node in child_body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                child_assigned_names.update(_assign_target_names(node))

        base_main_guard: str | None = None
        ordered_assign_blocks: list[str] = []
        seen_child_assigns: set[str] = set()

        for idx, node in enumerate(base_body):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                names = _assign_target_names(node)
                if names and all(n in child_assigned_names for n in names):
                    # Overridden in child
                    for ck in child_assign_order:
                        if any(n in ck.split(",") for n in names) and ck not in seen_child_assigns:
                            ordered_assign_blocks.append(child_assigns[ck])
                            seen_child_assigns.add(ck)
                            stats["overridden_symbols"].extend(names)
                else:
                    ordered_assign_blocks.append(_extract_node_source(base_lines, node))
                    stats["inherited_symbols"].extend(names or [f"assign_{idx}"])
            elif _is_main_guard(node):
                base_main_guard = _extract_node_source(base_lines, node)

        for ck in child_assign_order:
            if ck not in seen_child_assigns:
                ordered_assign_blocks.append(child_assigns[ck])
                stats["added_symbols"].extend(ck.split(","))

        # 4. Merge top-level functions and classes preserving base order first, then new child defs
        def_blocks: list[str] = []
        seen_func_names: set[str] = set()
        seen_class_names: set[str] = set()

        for node in base_body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                seen_func_names.add(node.name)
                if node.name in child_funcs:
                    def_blocks.append(_extract_node_source(child_lines, child_funcs[node.name]))
                    stats["overridden_symbols"].append(node.name)
                else:
                    def_blocks.append(_extract_node_source(base_lines, node))
                    stats["inherited_symbols"].append(node.name)
            elif isinstance(node, ast.ClassDef):
                seen_class_names.add(node.name)
                if node.name in child_classes:
                    merged_cls = self._merge_class_defs(
                        node,
                        base_lines,
                        child_classes[node.name],
                        child_lines,
                        stats,
                    )
                    def_blocks.append(merged_cls)
                else:
                    def_blocks.append(_extract_node_source(base_lines, node))
                    stats["inherited_symbols"].append(node.name)

        for node in child_body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in seen_func_names:
                seen_func_names.add(node.name)
                def_blocks.append(_extract_node_source(child_lines, child_funcs[node.name]))
                stats["added_symbols"].append(node.name)
            elif isinstance(node, ast.ClassDef) and node.name not in seen_class_names:
                seen_class_names.add(node.name)
                def_blocks.append(_extract_node_source(child_lines, child_classes[node.name]))
                stats["added_symbols"].append(node.name)

        # Assemble final module cleanly
        sections: list[str] = []
        doc = child_doc or base_doc
        if doc:
            sections.append(doc)
        if future_imports:
            sections.append("\n".join(future_imports))
        if import_blocks:
            sections.append("\n".join(import_blocks))
        if ordered_assign_blocks:
            sections.append("\n".join(ordered_assign_blocks))
        if def_blocks:
            sections.append("\n\n\n".join(def_blocks))
        if child_other:
            sections.append("\n".join(child_other))

        main_block = child_main_guard or base_main_guard
        if main_block:
            if base_main_guard and not child_main_guard:
                stats["inherited_symbols"].append("__main__")
            sections.append(main_block)

        merged_code = "\n\n".join(s for s in sections if s.strip()).rstrip() + "\n"
        return merged_code, stats

    def deterministic_self_repair(
        self,
        source: str,
        file_path: Path,
        base_source: str = "",
    ) -> tuple[str, list[str]]:
        """
        Deterministically fix common generated Python issues without extra LLM calls:
        - Strip leftover markdown fence / EOF markers
        - Collapse duplicate top-level functions or class methods (keep last)
        - Auto-inject missing stdlib imports (`time`, `math`, `json`, `re`, `pathlib.Path`, etc.)
        - Restore missing `self.<method>()` definitions if present in `base_source`
        """
        repairs: list[str] = []
        cur = source or ""

        # 0. Clean stray fence / EOF markers
        lines = cur.splitlines()
        while lines and lines[0].strip().startswith("```"):
            lines.pop(0)
            repairs.append("removed leading markdown fence")
        while lines and lines[-1].strip() in ("```", "end_of_file", "end_of_edit", "EOF"):
            lines.pop()
            repairs.append("removed trailing EOF/fence marker")
        cur = "\n".join(lines) + ("\n" if lines else "")

        try:
            tree = ast.parse(cur, filename=str(file_path))
        except SyntaxError:
            return cur, repairs

        # 1. Remove duplicate top-level functions & duplicate class methods (keep latest)
        cur, dup_repairs = self._remove_duplicate_defs(cur, tree)
        repairs.extend(dup_repairs)

        try:
            tree = ast.parse(cur, filename=str(file_path))
        except SyntaxError:
            return source, []

        # 2. Restore missing `self.<method>()` from `base_source` when available
        if base_source.strip():
            cur, rest_repairs = self._restore_missing_self_methods(cur, tree, base_source)
            repairs.extend(rest_repairs)
            try:
                tree = ast.parse(cur, filename=str(file_path))
            except SyntaxError:
                pass

        # 3. Auto-insert missing stdlib imports
        cur, imp_repairs = self._inject_missing_stdlib_imports(cur, tree)
        repairs.extend(imp_repairs)

        return cur, list(dict.fromkeys(repairs))

    @staticmethod
    def _remove_duplicate_defs(source: str, tree: ast.Module) -> tuple[str, list[str]]:
        lines = source.splitlines()
        ranges_to_drop: list[tuple[int, int]] = []
        repairs: list[str] = []

        # Top-level duplicates
        seen_top: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = [ast.unparse(d) if hasattr(ast, "unparse") else "" for d in node.decorator_list]
                if any(".setter" in d or ".deleter" in d or "overload" in d for d in decs):
                    continue
                if node.name in seen_top:
                    prev = seen_top[node.name]
                    p_decs = getattr(prev, "decorator_list", []) or []
                    s_ln = min([prev.lineno] + [d.lineno for d in p_decs])
                    e_ln = getattr(prev, "end_lineno", prev.lineno) or prev.lineno
                    ranges_to_drop.append((s_ln, e_ln))
                    repairs.append(f"removed duplicate function `{node.name}`")
                seen_top[node.name] = node

        # Per-class duplicate methods
        for cls_node in ast.walk(tree):
            if not isinstance(cls_node, ast.ClassDef):
                continue
            seen_m: dict[tuple[str, str], ast.FunctionDef | ast.AsyncFunctionDef] = {}
            for sub in cls_node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    decs = [ast.unparse(d) if hasattr(ast, "unparse") else "" for d in sub.decorator_list]
                    if any("overload" in d for d in decs):
                        continue
                    key = _method_key(sub)
                    if key in seen_m:
                        prev = seen_m[key]
                        p_decs = getattr(prev, "decorator_list", []) or []
                        s_ln = min([prev.lineno] + [d.lineno for d in p_decs])
                        e_ln = getattr(prev, "end_lineno", prev.lineno) or prev.lineno
                        ranges_to_drop.append((s_ln, e_ln))
                        repairs.append(f"removed duplicate method `{cls_node.name}.{sub.name}`")
                    seen_m[key] = sub

        if not ranges_to_drop:
            return source, repairs

        drop_lines: set[int] = set()
        for s_ln, e_ln in ranges_to_drop:
            for ln in range(s_ln, e_ln + 1):
                drop_lines.add(ln)

        new_lines = [ln for idx, ln in enumerate(lines, 1) if idx not in drop_lines]
        rebuilt = "\n".join(new_lines).rstrip() + "\n"
        try:
            ast.parse(rebuilt)
            return rebuilt, repairs
        except SyntaxError:
            return source, []

    @staticmethod
    def _restore_missing_self_methods(
        source: str,
        tree: ast.Module,
        base_source: str,
    ) -> tuple[str, list[str]]:
        try:
            base_tree = ast.parse(base_source)
        except SyntaxError:
            return source, []

        base_lines = base_source.splitlines()
        base_class_methods: dict[str, dict[str, str]] = {}
        for node in base_tree.body:
            if isinstance(node, ast.ClassDef):
                m_map: dict[str, str] = {}
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        raw_m = _strip_indent_prefix(
                            _extract_node_source(base_lines, sub),
                            getattr(sub, "col_offset", 4),
                        )
                        m_map[sub.name] = raw_m
                base_class_methods[node.name] = m_map

        lines = source.splitlines()
        repairs: list[str] = []
        inserts: list[tuple[int, str]] = []

        for cls_node in tree.body:
            if not isinstance(cls_node, ast.ClassDef) or cls_node.bases:
                continue
            b_methods = base_class_methods.get(cls_node.name)
            if not b_methods:
                continue
            existing_methods = {
                sub.name for sub in cls_node.body if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            existing_attrs: set[str] = set()
            called_self: list[str] = []
            for sub in ast.walk(cls_node):
                if isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                            existing_attrs.add(t.attr)
                elif (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "self"
                ):
                    if sub.func.attr not in called_self:
                        called_self.append(sub.func.attr)

            cls_end = getattr(cls_node, "end_lineno", cls_node.lineno) or cls_node.lineno
            for m_name in called_self:
                if m_name not in existing_methods and m_name not in existing_attrs and m_name in b_methods:
                    inserts.append((cls_end, "\n" + _indent_block(b_methods[m_name], "    ")))
                    existing_methods.add(m_name)
                    repairs.append(f"restored `{cls_node.name}.{m_name}` from parent")

        if not inserts:
            return source, []
        for line_no, block in sorted(inserts, key=lambda x: x[0], reverse=True):
            lines.insert(line_no, block)
        rebuilt = "\n".join(lines).rstrip() + "\n"
        try:
            ast.parse(rebuilt)
            return rebuilt, repairs
        except SyntaxError:
            return source, []

    def _inject_missing_stdlib_imports(self, source: str, tree: ast.Module) -> tuple[str, list[str]]:
        imported_names = _collect_import_bound_names(list(ast.walk(tree)))  # type: ignore[arg-type]
        assigned_names = self.sandbox_verifier._collect_assigned_names(tree.body)
        # Also gather function/method parameter names so local vars named e.g. `time` are not falsely imported
        param_names: set[str] = set()
        for sub in ast.walk(tree):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for a in sub.args.posonlyargs + sub.args.args + sub.args.kwonlyargs:
                    param_names.add(a.arg)

        missing_mods: list[str] = []
        need_path_cls = False

        for sub in ast.walk(tree):
            if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and isinstance(sub.value.ctx, ast.Load):
                base = sub.value.id
                if (
                    base in _REPAIRABLE_STDLIB_MODULES
                    and base not in imported_names
                    and base not in assigned_names
                    and base not in param_names
                    and base not in missing_mods
                ):
                    missing_mods.append(base)
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "Path":
                if "Path" not in imported_names and "Path" not in assigned_names and "Path" not in param_names:
                    need_path_cls = True

        if not missing_mods and not need_path_cls:
            return source, []

        import_lines: list[str] = [f"import {m}" for m in missing_mods]
        if need_path_cls:
            import_lines.append("from pathlib import Path")

        lines = source.splitlines()
        insert_at = 0
        for idx, node in enumerate(tree.body):
            if idx == 0 and _is_docstring_expr(node):
                insert_at = getattr(node, "end_lineno", node.lineno) or node.lineno
                continue
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                insert_at = getattr(node, "end_lineno", node.lineno) or node.lineno
                continue
            break

        new_lines = lines[:insert_at] + import_lines + lines[insert_at:]
        rebuilt = "\n".join(new_lines).rstrip() + "\n"
        try:
            ast.parse(rebuilt)
            repairs = [f"added `import {m}`" for m in missing_mods]
            if need_path_cls:
                repairs.append("added `from pathlib import Path`")
            return rebuilt, repairs
        except SyntaxError:
            return source, []

    def inherit_and_repair(
        self,
        base_source: str,
        child_source: str,
        *,
        file_path: Path,
        auto_inherit: bool | None = None,
        auto_repair: bool | None = None,
        save_lineage: bool | None = None,
        run_id: str | None = None,
    ) -> InheritanceResult:
        """
        Inherit existing `base_source`, apply `child_source` overrides, run deterministic
        AST self-repair, and record generation lineage.
        """
        p = Path(file_path).resolve()
        do_inherit = self.config.auto_inherit_on_write if auto_inherit is None else bool(auto_inherit)
        do_repair = self.config.auto_self_repair if auto_repair is None else bool(auto_repair)
        do_save = self.config.save_lineage_snapshots if save_lineage is None else bool(save_lineage)
        parent_hash = _sha256_short(base_source) if base_source else ""

        # Validate child syntax first so broken drafts never clobber a healthy parent
        cand_clean = (child_source or "").rstrip() + "\n"
        if p.suffix.lower() == ".py":
            try:
                ast.parse(cand_clean, filename=str(p))
            except SyntaxError as exc:
                err_msg = f"Line {exc.lineno}, col {exc.offset}: {exc.msg}"
                return InheritanceResult(
                    file_path=str(p),
                    generation=0,
                    code=base_source if base_source else cand_clean,
                    passed=False,
                    syntax_error=err_msg,
                    parent_hash=parent_hash,
                )

        stats: dict[str, list[str]] = {
            "inherited_symbols": [],
            "overridden_symbols": [],
            "added_symbols": [],
            "inherited_imports": [],
        }

        if p.suffix.lower() == ".py" and do_inherit and (base_source or "").strip():
            # Save initial parent baseline as gen_001 if no lineage exists yet
            if do_save and not self._read_lineage_index(self._file_lineage_dir(p)):
                self._save_generation(
                    p,
                    base_source,
                    parent_hash="",
                    meta={"kind": "parent_baseline", "passed": True},
                )
            merged_code, stats = self.inherit_module_source(base_source, cand_clean)
        else:
            merged_code = cand_clean

        repairs: list[str] = []
        if p.suffix.lower() == ".py" and do_repair:
            merged_code, repairs = self.deterministic_self_repair(merged_code, p, base_source=base_source)

        gen_no = 1
        lineage_file: str | None = None
        if do_save:
            gen_no, lf = self._save_generation(
                p,
                merged_code,
                parent_hash=parent_hash,
                meta={
                    "kind": "inherited" if (base_source or "").strip() else "created",
                    "inherited_symbols": stats["inherited_symbols"],
                    "overridden_symbols": stats["overridden_symbols"],
                    "added_symbols": stats["added_symbols"],
                    "inherited_imports": stats["inherited_imports"],
                    "repairs_applied": repairs,
                    "passed": True,
                },
            )
            lineage_file = str(lf)

        if self.tracer is not None:
            rid = run_id or self.tracer.start_run(mode="inheritance", role="coordinator", prompt=f"Inherit {p.name}")
            self.tracer.record(
                run_id=rid,
                phase="inherit",
                agent_role="coordinator",
                command=f"inherit_apply {p.name}",
                status="ok",
                lint_passed=True,
                diff_files=[p.name],
                detail=(
                    f"gen #{gen_no}: inherited={len(stats['inherited_symbols'])}, "
                    f"overridden={len(stats['overridden_symbols'])}, repairs={len(repairs)}"
                ),
            )
            if repairs:
                self.tracer.record(
                    run_id=rid,
                    phase="self_repair",
                    agent_role="debugger",
                    command=f"self_repair {p.name}",
                    status="ok",
                    lint_passed=True,
                    diff_files=[p.name],
                    detail="; ".join(repairs),
                )

        return InheritanceResult(
            file_path=str(p),
            generation=gen_no,
            code=merged_code,
            inherited_symbols=stats["inherited_symbols"],
            overridden_symbols=stats["overridden_symbols"],
            added_symbols=stats["added_symbols"],
            inherited_imports=stats["inherited_imports"],
            repairs_applied=repairs,
            passed=True,
            parent_hash=parent_hash,
            child_hash=_sha256_short(merged_code),
            lineage_file=lineage_file,
        )

    def create_or_update_subclass(
        self,
        file_path: Path,
        base_class: str,
        child_class: str,
        methods_body: str,
    ) -> InheritanceResult:
        """
        Keep `base_class` completely untouched and generate/update `class <child_class>(<base_class>):`
        in `file_path` with automatic repair and lineage tracking.
        """
        p = Path(file_path).resolve()
        if not p.exists():
            raise FileNotFoundError(f"Файл `{p}` не найден для создания подкласса `{child_class}({base_class})`.")
        base_src = p.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(base_src, filename=str(p))

        has_base = any(isinstance(n, ast.ClassDef) and n.name == base_class for n in tree.body)
        if not has_base:
            raise ValueError(f"Базовый класс `{base_class}` не найден в `{p.name}`.")

        dedented = textwrap.dedent(methods_body or "").strip("\n")
        if re.match(rf"^class\s+{re.escape(child_class)}\b", dedented):
            child_snippet = dedented + "\n"
        else:
            indented = _indent_block(dedented or "pass", "    ")
            child_snippet = f"class {child_class}({base_class}):\n{indented}\n"

        res = self.inherit_and_repair(
            base_src,
            child_snippet,
            file_path=p,
            auto_inherit=True,
            auto_repair=True,
            save_lineage=True,
        )
        if res.passed:
            p.write_text(res.code, encoding="utf-8")
        return res

    def self_repair_file(
        self,
        file_path: Path,
        *,
        repair_callback: Callable[[int, str, str], str] | None = None,
        custom_test_cmd: str | None = None,
        max_rounds: int | None = None,
        harness: Any = None,
    ) -> dict[str, Any]:
        """
        Run deterministic AST self-repair + sandbox/test verification on `file_path`.
        If `repair_callback(attempt, current_code, error_log)` is supplied, iterates using
        code inheritance and rolls back to the last healthy parent generation if all attempts fail.
        """
        p = Path(file_path).resolve()
        if not p.exists():
            return {"passed": False, "error": f"Файл `{p}` не найден."}

        rounds = max(1, int(max_rounds or self.config.max_self_repair_rounds))
        current_code = p.read_text(encoding="utf-8", errors="replace")
        history = self.get_lineage(p)
        healthy_parent_code = ""
        for item in reversed(history):
            if item.get("passed") and item.get("lineage_file") and Path(item["lineage_file"]).exists():
                healthy_parent_code = Path(item["lineage_file"]).read_text(encoding="utf-8", errors="replace")
                break

        # Step 1: Deterministic AST self-repair
        repaired_code, repairs = self.deterministic_self_repair(current_code, p, base_source=healthy_parent_code)
        if repaired_code != current_code:
            p.write_text(repaired_code, encoding="utf-8")
            current_code = repaired_code
            self._save_generation(
                p,
                current_code,
                parent_hash=_sha256_short(healthy_parent_code),
                meta={"kind": "deterministic_repair", "repairs_applied": repairs, "passed": True},
            )

        def _verify_now() -> tuple[bool, str]:
            sb = self.sandbox_verifier.verify_file(p)
            if not sb.passed:
                return False, sb.summary_report
            if harness is not None or custom_test_cmd:
                from vortexcode.harness.verifier import ExecutionHarness

                h = harness or ExecutionHarness(self.workspace_dir, tracer=self.tracer)
                rep = h.verify_workspace(
                    self.workspace_dir,
                    target_files=[p],
                    run_tests=True,
                    custom_test_cmd=custom_test_cmd,
                )
                if not rep.passed:
                    return False, rep.format_report()
            return True, sb.summary_report

        ok, log = _verify_now()
        if ok:
            return {
                "passed": True,
                "file_path": str(p),
                "repairs_applied": repairs,
                "attempts": 0,
                "report": log,
                "rolled_back": False,
            }

        # Step 2: Iterative inheritance + callback repair loop
        if repair_callback is not None:
            for attempt in range(1, rounds + 1):
                candidate = repair_callback(attempt, current_code, log)
                inh = self.inherit_and_repair(
                    current_code,
                    candidate,
                    file_path=p,
                    auto_inherit=True,
                    auto_repair=True,
                    save_lineage=True,
                )
                if not inh.passed:
                    log = f"Syntax error in repair attempt {attempt}: {inh.syntax_error}"
                    continue
                p.write_text(inh.code, encoding="utf-8")
                current_code = inh.code
                repairs.extend(inh.repairs_applied)
                ok, log = _verify_now()
                if ok:
                    return {
                        "passed": True,
                        "file_path": str(p),
                        "repairs_applied": list(dict.fromkeys(repairs)),
                        "attempts": attempt,
                        "generation": inh.generation,
                        "report": log,
                        "rolled_back": False,
                    }

        # Roll back to last healthy parent if present and current fails
        rolled_back = False
        rb_msg = ""
        if healthy_parent_code and healthy_parent_code != current_code:
            p.write_text(healthy_parent_code, encoding="utf-8")
            rolled_back = True
            rb_msg = f"Откат к здоровому родителю ({_sha256_short(healthy_parent_code)})."

        return {
            "passed": False,
            "file_path": str(p),
            "repairs_applied": list(dict.fromkeys(repairs)),
            "attempts": rounds if repair_callback is not None else 0,
            "report": log,
            "rolled_back": rolled_back,
            "rollback_message": rb_msg,
        }

    def get_lineage(self, file_path: Path | None = None) -> list[dict[str, Any]]:
        if file_path is not None:
            return self._read_lineage_index(self._file_lineage_dir(Path(file_path)))
        all_entries: list[dict[str, Any]] = []
        for idx_p in sorted(self.lineage_root.glob("*/lineage_index.json")):
            try:
                rows = json.loads(idx_p.read_text(encoding="utf-8"))
                if isinstance(rows, list):
                    all_entries.extend(rows)
            except Exception:
                continue
        all_entries.sort(key=lambda r: (str(r.get("timestamp") or ""), int(r.get("generation") or 0)), reverse=True)
        return all_entries[:40]

    def rollback_to_generation(self, file_path: Path, generation: int | None = None) -> str:
        p = Path(file_path).resolve()
        entries = self.get_lineage(p)
        if not entries:
            return f"Для `{p.name}` пока нет сохранённых поколений наследования."

        target_entry: dict[str, Any] | None = None
        if generation is not None:
            for e in entries:
                if int(e.get("generation") or 0) == int(generation):
                    target_entry = e
                    break
        else:
            cur_hash = _sha256_short(p.read_text(encoding="utf-8", errors="replace")) if p.exists() else ""
            for e in reversed(entries):
                if e.get("child_hash") != cur_hash and Path(str(e.get("lineage_file") or "")).exists():
                    target_entry = e
                    break
            if target_entry is None:
                target_entry = entries[0]

        if target_entry is None:
            return f"Поколение #{generation} для `{p.name}` не найдено."
        lfile = Path(str(target_entry.get("lineage_file") or ""))
        if not lfile.exists():
            return f"Файл снимка поколения `{lfile}` не найден."

        restored = lfile.read_text(encoding="utf-8", errors="replace")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(restored, encoding="utf-8")
        return f"↩️ Файл `{p.name}` восстановлен к поколению gen #{target_entry['generation']} ({target_entry.get('timestamp')})."


class CodeInheritancePlugin(VortexPlugin):
    """Modular plugin for AST Code Inheritance, Subclassing, Self-Repair & Lineage."""

    name = "code_inheritance"
    title = "Code Inheritance & Self-Repair"
    version = "1.0.0"
    source_reference = "VortexCode Inheritance Engine + DeepSeek Harness"
    description = "Полное AST-наследование старого кода без перезаписи, создание подклассов, авто-ремонт и откат поколений."

    def __init__(self, config: InheritancePluginConfig | None = None) -> None:
        self.config = config or InheritancePluginConfig()
        super().__init__(enabled=self.config.enabled)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        self.config.enabled = bool(enabled)

    def get_commands(self) -> dict[str, Any]:
        return {
            "inherit_apply": self._cmd_inherit_apply,
            "inherit_subclass": self._cmd_inherit_subclass,
            "inherit_repair": self._cmd_inherit_repair,
            "inherit_history": self._cmd_inherit_history,
            "inherit_rollback": self._cmd_inherit_rollback,
        }

    @staticmethod
    def _cmd_inherit_apply(args: list[str], raw_action: str, env: Any) -> str:
        lines = raw_action.splitlines()
        if not args or len(lines) < 2:
            return "Usage: inherit_apply <file_path>\n<code_overrides>\nend_of_file"
        target = env._resolve_path(args[0], for_write=True)
        body = lines[1:]
        while body and body[-1].strip() in ("```", "end_of_file", "end_of_edit", "EOF"):
            body.pop()
        child_code = "\n".join(body) + "\n"
        base_code = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
        res = env.inheritance.inherit_and_repair(
            base_code,
            child_code,
            file_path=target,
            auto_inherit=True,
            auto_repair=True,
            run_id=getattr(env, "active_run_id", None),
        )
        if not res.passed:
            return res.format_summary()
        env._snapshot_before_edit(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(res.code, encoding="utf-8")
        env.open_file = target
        env.edited_files.add(str(target.resolve()))
        sb = env._run_auto_sandbox(target)
        return f"{res.format_summary()}\n{sb.summary_report}"

    @staticmethod
    def _cmd_inherit_subclass(args: list[str], raw_action: str, env: Any) -> str:
        lines = raw_action.splitlines()
        if len(args) < 2 or len(lines) < 2:
            return "Usage: inherit_subclass <file_path> <BaseClass> [<ChildClass>]\n<methods>\nend_of_file"
        target = env._resolve_path(args[0], for_write=True)
        base_cls = args[1]
        child_cls = args[2] if len(args) > 2 else f"{base_cls}V2"
        body = lines[1:]
        while body and body[-1].strip() in ("```", "end_of_file", "end_of_edit", "EOF"):
            body.pop()
        env._snapshot_before_edit(target)
        res = env.inheritance.create_or_update_subclass(target, base_cls, child_cls, "\n".join(body))
        env.open_file = target
        env.edited_files.add(str(target.resolve()))
        sb = env._run_auto_sandbox(target)
        return f"{res.format_summary()}\n{sb.summary_report}"

    @staticmethod
    def _cmd_inherit_repair(args: list[str], raw_action: str, env: Any) -> str:
        target = env._resolve_path(args[0]) if args else getattr(env, "open_file", None)
        if target is None:
            return "Usage: inherit_repair [<file_path>]"
        res = env.inheritance.self_repair_file(Path(target), harness=getattr(env, "harness", None))
        status = "✅ PASSED" if res.get("passed") else "❌ FAILED"
        return (
            f"=== 🔧 Self-Repair ({status}) ===\n"
            f"Repairs: {res.get('repairs_applied') or []}\n"
            f"{res.get('report', '')}"
        )

    @staticmethod
    def _cmd_inherit_history(args: list[str], raw_action: str, env: Any) -> str:
        target = env._resolve_path(args[0]) if args else None
        entries = env.inheritance.get_lineage(target)
        if not entries:
            return "История поколений наследования пока пуста."
        lines = ["=== 🧬 Code Inheritance Lineage ==="]
        for e in entries[:20]:
            lines.append(
                f"  gen #{e.get('generation')} [{e.get('kind')}] {Path(str(e.get('file_path'))).name} "
                f"| {e.get('timestamp')} | inherited={len(e.get('inherited_symbols') or [])} "
                f"overridden={len(e.get('overridden_symbols') or [])} repairs={len(e.get('repairs_applied') or [])}"
            )
        return "\n".join(lines)

    @staticmethod
    def _cmd_inherit_rollback(args: list[str], raw_action: str, env: Any) -> str:
        if not args:
            return "Usage: inherit_rollback <file_path> [<generation>]"
        target = env._resolve_path(args[0], for_write=True)
        gen = int(args[1]) if len(args) > 1 and args[1].isdigit() else None
        return env.inheritance.rollback_to_generation(target, generation=gen)
