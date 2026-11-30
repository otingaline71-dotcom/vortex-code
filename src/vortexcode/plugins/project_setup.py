"""
Project Auto-Configurator & Stack Scanner (`claude-code-setup` pattern).

Inspects a target repository (read-only) to detect languages, frameworks,
package managers, linters, test runners, CI/Docker setup, and generates:
- `.vortex_project.yaml` (modular plugin settings + check commands)
- `.vortex_memory/PROJECT_RULES.md` (tailored conventions loaded into agent prompts)
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from vortexcode.plugins.base import ProjectSetupPluginConfig, VortexPlugin

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".vortex_verify",
    ".vortex_memory",
    ".vortex_attachments",
    "trajectories",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
}

_EXT_LANG_MAP = {
    ".py": "Python",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".jsx": "JavaScript/React",
    ".ts": "TypeScript",
    ".tsx": "TypeScript/React",
    ".go": "Go",
    ".rs": "Rust",
    ".c": "C",
    ".cpp": "C++",
    ".cc": "C++",
    ".h": "C/C++",
    ".java": "Java",
    ".sh": "Shell",
    ".html": "HTML",
    ".css": "CSS",
    ".sql": "SQL",
}


class ProjectProfile(BaseModel):
    project_name: str
    workspace: str
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    test_runners: list[str] = Field(default_factory=list)
    linters: list[str] = Field(default_factory=list)
    has_git: bool = False
    has_docker: bool = False
    has_ci: bool = False
    file_count: int = 0
    key_files: list[str] = Field(default_factory=list)
    recommended_plugins: list[str] = Field(default_factory=list)
    recommended_subagents: list[str] = Field(default_factory=list)
    recommended_hooks: list[dict[str, str]] = Field(default_factory=list)
    recommended_skills: list[str] = Field(default_factory=list)
    recommended_test_commands: list[str] = Field(default_factory=list)
    recommended_lint_commands: list[str] = Field(default_factory=list)


class ProjectAutoConfigurator:
    """Scans a repository stack and builds VortexCode project rules & plugin config."""

    def scan(self, workspace_dir: Path) -> ProjectProfile:
        ws = Path(workspace_dir).resolve()
        lang_counts: dict[str, int] = {}
        key_files: list[str] = []
        file_count = 0
        has_tests_dir = (ws / "tests").is_dir() or (ws / "test").is_dir()

        for root, dirs, files in os.walk(ws):
            cur = Path(root)
            try:
                depth = len(cur.relative_to(ws).parts)
            except ValueError:
                depth = 0
            if depth >= 4:
                dirs[:] = []
            else:
                dirs[:] = [d for d in sorted(dirs) if d not in _SKIP_DIRS]
            for fn in sorted(files):
                file_count += 1
                p = cur / fn
                ext = p.suffix.lower()
                if ext in _EXT_LANG_MAP:
                    lang = _EXT_LANG_MAP[ext]
                    lang_counts[lang] = lang_counts.get(lang, 0) + 1
                if depth <= 1 and fn in (
                    "pyproject.toml",
                    "requirements.txt",
                    "setup.py",
                    "package.json",
                    "Cargo.toml",
                    "go.mod",
                    "Dockerfile",
                    "docker-compose.yml",
                    "Makefile",
                    "README.md",
                    "main.py",
                ):
                    try:
                        key_files.append(str(p.relative_to(ws)))
                    except ValueError:
                        key_files.append(fn)
                if file_count >= 1200:
                    break

        languages = [k for k, _ in sorted(lang_counts.items(), key=lambda kv: -kv[1])]
        frameworks: list[str] = []
        package_managers: list[str] = []
        test_runners: list[str] = []
        linters: list[str] = []
        rec_tests: list[str] = []
        rec_lints: list[str] = []

        # Inspect Python manifests
        py_manifest_text = ""
        for fname in ("pyproject.toml", "requirements.txt", "setup.py"):
            fp = ws / fname
            if fp.exists() and fp.is_file():
                package_managers.append(fname)
                try:
                    py_manifest_text += "\n" + fp.read_text(encoding="utf-8", errors="replace").lower()
                except Exception:
                    pass

        for fw in ("fastapi", "django", "flask", "pydantic", "uvicorn", "rich", "sqlalchemy", "pytest", "ruff"):
            if fw in py_manifest_text:
                if fw in ("pytest",):
                    test_runners.append("pytest")
                elif fw in ("ruff",):
                    linters.append("ruff")
                else:
                    frameworks.append(fw.capitalize() if fw != "fastapi" else "FastAPI")

        if "Python" in languages:
            linters.append("python-ast")
            if shutil.which("ruff") and "ruff" not in linters:
                linters.append("ruff")
            if has_tests_dir or "pytest" in py_manifest_text:
                if "pytest" not in test_runners and shutil.which("pytest"):
                    test_runners.append("pytest")
                if "unittest" not in test_runners:
                    test_runners.append("unittest")

        # Inspect Node/JS/TS manifests
        pkg_json = ws / "package.json"
        if pkg_json.exists() and pkg_json.is_file():
            package_managers.append("npm/package.json")
            try:
                pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                for fw in ("react", "next", "vue", "express", "vite", "typescript"):
                    if fw in deps:
                        frameworks.append(fw.capitalize())
                if "eslint" in deps:
                    linters.append("eslint")
                if "jest" in deps or "vitest" in deps:
                    test_runners.append("jest/vitest")
                scripts = pkg.get("scripts") or {}
                if scripts.get("test") and "no test specified" not in str(scripts["test"]).lower():
                    rec_tests.append("npm test --silent")
            except Exception:
                pass
        if shutil.which("node") and any(l in languages for l in ("JavaScript", "TypeScript")):
            linters.append("node --check")

        if (ws / "go.mod").exists():
            package_managers.append("go.mod")
            test_runners.append("go test")
            rec_tests.append("go test ./...")
        if (ws / "Cargo.toml").exists():
            package_managers.append("Cargo.toml")
            test_runners.append("cargo test")
            rec_tests.append("cargo test")

        has_git = (ws / ".git").exists()
        has_docker = (ws / "Dockerfile").exists() or (ws / "docker-compose.yml").exists()
        has_ci = (ws / ".github" / "workflows").exists() or (ws / ".gitlab-ci.yml").exists()

        rec_plugins = ["execution_harness", "persistent_memory", "llm_router", "subagents", "web_reach", "project_autoconfig"]
        rec_subagents = ["architect", "reviewer", "debugger", "tester"]
        if any(l in languages for l in ("Python", "JavaScript", "TypeScript", "C", "C++")) or has_docker:
            rec_subagents.append("security")

        rec_hooks = [
            {"event": "pre_tool", "pattern": r"rm\s+-rf|mkfs|dd\s+if=", "action": "block", "message": "Destructive command blocked"},
            {"event": "post_tool", "pattern": r"^(write_file|edit|apply_patch)", "action": "log", "message": "Auto-verify after code change"},
        ]
        rec_skills = ["tdd-verification", "ast-code-review", "context-memory-compaction"]
        if "FastAPI" in frameworks or "HTML" in languages:
            rec_skills.append("api-security-audit")

        return ProjectProfile(
            project_name=ws.name,
            workspace=str(ws),
            languages=languages,
            frameworks=list(dict.fromkeys(frameworks)),
            package_managers=list(dict.fromkeys(package_managers)),
            test_runners=list(dict.fromkeys(test_runners)),
            linters=list(dict.fromkeys(linters)),
            has_git=has_git,
            has_docker=has_docker,
            has_ci=has_ci,
            file_count=file_count,
            key_files=key_files[:15],
            recommended_plugins=rec_plugins,
            recommended_subagents=rec_subagents,
            recommended_hooks=rec_hooks,
            recommended_skills=rec_skills,
            recommended_test_commands=rec_tests,
            recommended_lint_commands=rec_lints,
        )

    @staticmethod
    def generate_rules_markdown(profile: ProjectProfile) -> str:
        langs = ", ".join(profile.languages) or "Unknown"
        fws = ", ".join(profile.frameworks) or "None detected"
        tests = ", ".join(profile.test_runners) or "Built-in AST / sandbox"
        lints = ", ".join(profile.linters) or "Built-in AST"
        roles = ", ".join(profile.recommended_subagents)
        lines = [
            f"# Project Rules — {profile.project_name}",
            "",
            "## Detected Stack",
            f"- **Languages**: {langs}",
            f"- **Frameworks**: {fws}",
            f"- **Package Managers**: {', '.join(profile.package_managers) or 'None'}",
            f"- **Test Runners**: {tests}",
            f"- **Linters**: {lints}",
            f"- **Git**: {'Yes' if profile.has_git else 'No'} | **Docker**: {'Yes' if profile.has_docker else 'No'} | **CI**: {'Yes' if profile.has_ci else 'No'}",
            "",
            "## Engineering & Verification Rules",
            "1. Always verify edits through `ExecutionHarness` (`sandbox_test` / `harness_verify` / `run_tests`) before final submission.",
            "2. Keep changes minimal, idiomatic, and backward compatible with existing CLI and API entrypoints.",
            "3. Record non-obvious architectural decisions via `mem_decision` so future sessions retain rationale.",
            f"4. Recommended Subagent Roles: `{roles}`.",
            "",
            "## Key Repository Files",
        ]
        for kf in profile.key_files[:10]:
            lines.append(f"- `{kf}`")
        return "\n".join(lines) + "\n"

    @staticmethod
    def generate_project_yaml(profile: ProjectProfile) -> dict[str, Any]:
        iso_mode = "git_worktree" if profile.has_git else "snapshot"
        return {
            "version": 1,
            "project": {
                "name": profile.project_name,
                "languages": profile.languages,
                "frameworks": profile.frameworks,
                "test_runners": profile.test_runners,
                "linters": profile.linters,
            },
            "plugins": {
                "execution_harness": {
                    "enabled": True,
                    "isolation_mode": iso_mode,
                    "auto_lint": True,
                    "auto_test": True,
                    "max_repair_attempts": 3,
                    "rollback_on_failure": True,
                    "lint_commands": profile.recommended_lint_commands,
                    "test_commands": profile.recommended_test_commands,
                },
                "llm_router": {
                    "enabled": True,
                    "strategy": "priority",
                    "expose_openai_proxy": True,
                },
                "persistent_memory": {
                    "enabled": True,
                    "sqlite_fts": True,
                    "auto_compress": True,
                    "track_file_graph": True,
                },
                "web_reach": {
                    "enabled": True,
                },
                "subagents": {
                    "enabled": True,
                    "enabled_roles": profile.recommended_subagents,
                },
                "project_autoconfig": {
                    "enabled": True,
                    "auto_load_project_rules": True,
                },
            },
        }

    def apply_setup(self, workspace_dir: Path, overwrite: bool = False) -> dict[str, Any]:
        ws = Path(workspace_dir).resolve()
        profile = self.scan(ws)
        cfg_path = ws / ".vortex_project.yaml"
        rules_path = ws / ".vortex_memory" / "PROJECT_RULES.md"
        rules_path.parent.mkdir(parents=True, exist_ok=True)

        written: list[str] = []
        skipped: list[str] = []

        if overwrite or not cfg_path.exists():
            cfg_data = self.generate_project_yaml(profile)
            cfg_path.write_text(
                yaml.safe_dump(cfg_data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            written.append(str(cfg_path))
        else:
            skipped.append(str(cfg_path))

        if overwrite or not rules_path.exists():
            rules_md = self.generate_rules_markdown(profile)
            rules_path.write_text(rules_md, encoding="utf-8")
            written.append(str(rules_path))
        else:
            skipped.append(str(rules_path))

        return {
            "profile": profile.model_dump(),
            "written": written,
            "skipped": skipped,
            "config_path": str(cfg_path),
            "rules_path": str(rules_path),
        }

    @staticmethod
    def load_project_rules(workspace_dir: Path, rules_rel_path: str = ".vortex_memory/PROJECT_RULES.md") -> str:
        ws = Path(workspace_dir).resolve()
        rp = Path(rules_rel_path)
        if not rp.is_absolute():
            rp = ws / rp
        if not rp.exists() or not rp.is_file():
            return ""
        try:
            txt = rp.read_text(encoding="utf-8", errors="replace").strip()
            if not txt:
                return ""
            return f"<project_rules>\n{txt[:1200]}\n</project_rules>"
        except Exception:
            return ""


class ProjectSetupPlugin(VortexPlugin):
    """Modular `claude-code-setup` Project Auto-Configurator plugin."""

    name = "project_autoconfig"
    title = "Project Auto-Configurator"
    version = "1.0.0"
    source_reference = "anthropics/claude-plugins-official (claude-code-setup)"
    description = "Сканирует стек репозитория, рекомендует плагины/хуки и генерирует `.vortex_project.yaml` и `PROJECT_RULES.md`."

    def __init__(self, config: ProjectSetupPluginConfig | None = None) -> None:
        self.config = config or ProjectSetupPluginConfig()
        super().__init__(enabled=self.config.enabled)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        self.config.enabled = bool(enabled)

    def get_commands(self) -> dict[str, Any]:
        return {
            "project_scan": self._cmd_project_scan,
            "project_setup": self._cmd_project_setup,
        }

    @staticmethod
    def _cmd_project_scan(args: list[str], raw_action: str, env: Any) -> str:
        ws = Path(getattr(env, "workspace_dir", Path.cwd())).resolve()
        prof = ProjectAutoConfigurator().scan(ws)
        return (
            f"=== 🧭 Project Scan: {prof.project_name} ===\n"
            f"Languages : {', '.join(prof.languages) or 'none'}\n"
            f"Frameworks: {', '.join(prof.frameworks) or 'none'}\n"
            f"Tests     : {', '.join(prof.test_runners) or 'none'}\n"
            f"Linters   : {', '.join(prof.linters) or 'none'}\n"
            f"Git/Docker/CI: {prof.has_git}/{prof.has_docker}/{prof.has_ci}\n"
            f"Recommended Roles: {', '.join(prof.recommended_subagents)}"
        )

    @staticmethod
    def _cmd_project_setup(args: list[str], raw_action: str, env: Any) -> str:
        ws = Path(getattr(env, "workspace_dir", Path.cwd())).resolve()
        overwrite = "--force" in args or "overwrite" in args
        res = ProjectAutoConfigurator().apply_setup(ws, overwrite=overwrite)
        return (
            f"✅ Project Auto-Setup complete for `{ws.name}`\n"
            f"Written: {res['written']}\n"
            f"Skipped: {res['skipped']}"
        )
