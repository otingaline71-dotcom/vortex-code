"""
Persistent SQLite + FTS5 Contextual Memory, Session Compression & File Change Graph (`claude-mem` pattern).

Features:
- SQLite FTS5 indexed observations (`observations`, `observations_fts`)
- Architectural & bugfix decisions (`decisions`)
- Automatic session context compression (`sessions`)
- File change log + dependency/co-edit graph (`file_changes`, `file_graph_edges`)
- Privacy & secret redaction (`<private>...</private>`, API keys/tokens)
- Modular `PersistentMemoryPlugin` and `MemoryCaptureHook`
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from vortexcode.agent.hooks.abstract import AbstractAgentHook
from vortexcode.plugins.base import MemoryPluginConfig, VortexPlugin
from vortexcode.types import AgentInfo, StepOutput, Trajectory

_PRIVATE_TAG_RE = re.compile(r"<private>[\s\S]*?</private>", re.IGNORECASE)
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:sk|pk|gsk|xai|hf|ghp|gho|ghu|github_pat)_[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/=]{16,}"),
    re.compile(r"(?i)((?:api_key|secret_key|password|token)\s*[:=]\s*['\"])([^'\"]{8,})(['\"])"),
]


def redact_sensitive(text: str, enabled: bool = True) -> str:
    """Strip `<private>` blocks and mask secret tokens before persisting memory."""
    if not text or not enabled:
        return text or ""
    cleaned = _PRIVATE_TAG_RE.sub("[REDACTED_PRIVATE]", text)
    for pat in _SECRET_PATTERNS:
        if pat.groups == 3:
            cleaned = pat.sub(r"\1[REDACTED_SECRET]\3", cleaned)
        elif pat.groups == 1:
            cleaned = pat.sub(r"\1[REDACTED_SECRET]", cleaned)
        else:
            cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    return cleaned


def _extract_python_ast_info(path: Path) -> tuple[list[str], list[str]]:
    """Extract imported modules and top-level symbols from a Python file safely."""
    if path.suffix.lower() != ".py" or not path.exists() or not path.is_file():
        return [], []
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except Exception:
        return [], []

    imports: list[str] = []
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.append(node.module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append(node.name)
    return list(dict.fromkeys(imports))[:30], list(dict.fromkeys(symbols))[:30]


class PersistentMemoryStore:
    """Thread-safe SQLite + FTS5 long-term project memory store."""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        db_path: Path | None = None,
        redact_private: bool = True,
        track_file_graph: bool = True,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.mem_dir = self.workspace_dir / ".vortex_memory"
        self.mem_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or (self.mem_dir / "vortex_mem.db")
        self.redact_private = redact_private
        self.track_file_graph = track_file_graph
        self._lock = threading.Lock()
        self._fts_enabled = True
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    title TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    compressed_turns INTEGER DEFAULT 0,
                    created_at REAL,
                    updated_at REAL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT DEFAULT 'chat_1',
                    kind TEXT DEFAULT 'observation',
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    files_json TEXT DEFAULT '[]',
                    tags_json TEXT DEFAULT '[]',
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT DEFAULT 'chat_1',
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    files_json TEXT DEFAULT '[]',
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS file_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    action TEXT DEFAULT 'edited',
                    summary TEXT DEFAULT '',
                    imports_json TEXT DEFAULT '[]',
                    symbols_json TEXT DEFAULT '[]',
                    session_id TEXT DEFAULT 'chat_1',
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS file_graph_edges (
                    source_path TEXT NOT NULL,
                    target_path TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    weight INTEGER DEFAULT 1,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (source_path, target_path, relation)
                )
                """
            )
            try:
                cur.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts
                    USING fts5(obs_id UNINDEXED, title, content, files_text, kind)
                    """
                )
            except sqlite3.OperationalError:
                self._fts_enabled = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _clean(self, text: str) -> str:
        return redact_sensitive(text, enabled=self.redact_private)

    def _norm_rel(self, file_path: str | Path) -> str:
        p = Path(str(file_path))
        if not p.is_absolute():
            return str(p).replace("\\", "/")
        try:
            return str(p.resolve().relative_to(self.workspace_dir)).replace("\\", "/")
        except ValueError:
            return str(p.resolve()).replace("\\", "/")

    def record_observation(
        self,
        *,
        session_id: str = "chat_1",
        kind: str = "observation",
        title: str,
        content: str,
        files: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> int:
        now = time.time()
        clean_title = self._clean(title)[:240]
        clean_content = self._clean(content)[:4000]
        norm_files = [self._norm_rel(f) for f in (files or []) if f]
        files_json = json.dumps(norm_files, ensure_ascii=False)
        tags_json = json.dumps(list(tags or []), ensure_ascii=False)

        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO observations (session_id, kind, title, content, files_json, tags_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, kind, clean_title, clean_content, files_json, tags_json, now),
            )
            obs_id = int(cur.lastrowid or 0)
            if self._fts_enabled and obs_id:
                try:
                    cur.execute(
                        "INSERT INTO observations_fts (obs_id, title, content, files_text, kind) VALUES (?, ?, ?, ?, ?)",
                        (obs_id, clean_title, clean_content, " ".join(norm_files), kind),
                    )
                except sqlite3.OperationalError:
                    pass
            self._conn.commit()
            return obs_id

    def record_decision(
        self,
        *,
        session_id: str = "chat_1",
        title: str,
        rationale: str,
        files: list[str] | None = None,
    ) -> int:
        now = time.time()
        clean_title = self._clean(title)[:240]
        clean_rat = self._clean(rationale)[:2000]
        norm_files = [self._norm_rel(f) for f in (files or []) if f]
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "INSERT INTO decisions (session_id, title, rationale, files_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, clean_title, clean_rat, json.dumps(norm_files, ensure_ascii=False), now),
            )
            dec_id = int(cur.lastrowid or 0)
            if self._fts_enabled:
                try:
                    cur.execute(
                        "INSERT INTO observations_fts (obs_id, title, content, files_text, kind) VALUES (?, ?, ?, ?, ?)",
                        (-dec_id, clean_title, clean_rat, " ".join(norm_files), "decision"),
                    )
                except sqlite3.OperationalError:
                    pass
            self._conn.commit()
            return dec_id

    def record_file_change(
        self,
        *,
        file_path: str | Path,
        action: str = "edited",
        summary: str = "",
        session_id: str = "chat_1",
    ) -> None:
        p = Path(str(file_path))
        if not p.is_absolute():
            p = (self.workspace_dir / p).resolve()
        rel = self._norm_rel(p)
        imports, symbols = _extract_python_ast_info(p)
        now = time.time()
        clean_sum = self._clean(summary)[:500]

        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO file_changes (path, action, summary, imports_json, symbols_json, session_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rel,
                    action,
                    clean_sum,
                    json.dumps(imports, ensure_ascii=False),
                    json.dumps(symbols, ensure_ascii=False),
                    session_id,
                    now,
                ),
            )
            if self.track_file_graph:
                # 1. Dependency edges from local Python imports
                for mod in imports:
                    mod_rel_py = mod.replace(".", "/") + ".py"
                    mod_rel_pkg = mod.replace(".", "/") + "/__init__.py"
                    target_rel = None
                    if (self.workspace_dir / mod_rel_py).exists():
                        target_rel = mod_rel_py
                    elif (self.workspace_dir / mod_rel_pkg).exists():
                        target_rel = mod_rel_pkg
                    if target_rel and target_rel != rel:
                        self._upsert_edge(cur, rel, target_rel, "imports", now)

                # 2. Co-edit edges with recent files edited in the same session
                rows = cur.execute(
                    "SELECT DISTINCT path FROM file_changes WHERE session_id = ? AND path != ? ORDER BY id DESC LIMIT 4",
                    (session_id, rel),
                ).fetchall()
                for r in rows:
                    other = str(r["path"])
                    a, b = sorted((rel, other))
                    self._upsert_edge(cur, a, b, "co_edited", now)
            self._conn.commit()

    @staticmethod
    def _upsert_edge(cur: sqlite3.Cursor, src: str, dst: str, relation: str, ts: float) -> None:
        cur.execute(
            """
            INSERT INTO file_graph_edges (source_path, target_path, relation, weight, updated_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(source_path, target_path, relation)
            DO UPDATE SET weight = weight + 1, updated_at = excluded.updated_at
            """,
            (src, dst, relation, ts),
        )

    @staticmethod
    def _sanitize_fts_query(query: str) -> str:
        tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9_]{2,}", query or "")
        if not tokens:
            return ""
        # Quote every token so dots, dashes, and keywords never trigger FTS5 syntax errors
        return " OR ".join(f'"{t}"' for t in tokens[:10])

    def search(self, query: str, *, kind: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        q_clean = (query or "").strip()
        if not q_clean:
            return self.get_recent_observations(kind=kind, limit=limit)

        results: list[dict[str, Any]] = []
        fts_q = self._sanitize_fts_query(q_clean)
        with self._lock:
            cur = self._conn.cursor()
            if self._fts_enabled and fts_q:
                try:
                    sql = (
                        "SELECT obs_id, title, content, files_text, kind, bm25(observations_fts) AS rank "
                        "FROM observations_fts WHERE observations_fts MATCH ? "
                    )
                    params: list[Any] = [fts_q]
                    if kind:
                        sql += "AND kind = ? "
                        params.append(kind)
                    sql += "ORDER BY rank LIMIT ?"
                    params.append(limit)
                    for row in cur.execute(sql, params).fetchall():
                        results.append(
                            {
                                "id": row["obs_id"],
                                "kind": row["kind"],
                                "title": row["title"],
                                "content": row["content"],
                                "files": row["files_text"].split() if row["files_text"] else [],
                                "score": round(-float(row["rank"]), 3),
                            }
                        )
                except sqlite3.OperationalError:
                    pass

            if not results:
                like_pat = f"%{q_clean}%"
                sql = (
                    "SELECT id, kind, title, content, files_json, created_at FROM observations "
                    "WHERE (title LIKE ? OR content LIKE ? OR files_json LIKE ?) "
                )
                params2: list[Any] = [like_pat, like_pat, like_pat]
                if kind:
                    sql += "AND kind = ? "
                    params2.append(kind)
                sql += "ORDER BY id DESC LIMIT ?"
                params2.append(limit)
                for row in cur.execute(sql, params2).fetchall():
                    results.append(
                        {
                            "id": row["id"],
                            "kind": row["kind"],
                            "title": row["title"],
                            "content": row["content"],
                            "files": json.loads(row["files_json"] or "[]"),
                            "score": 1.0,
                        }
                    )
        return results

    def get_recent_observations(self, *, kind: str | None = None, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            if kind:
                rows = cur.execute(
                    "SELECT id, session_id, kind, title, content, files_json, created_at "
                    "FROM observations WHERE kind = ? ORDER BY id DESC LIMIT ?",
                    (kind, limit),
                ).fetchall()
            else:
                rows = cur.execute(
                    "SELECT id, session_id, kind, title, content, files_json, created_at "
                    "FROM observations ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "kind": r["kind"],
                "title": r["title"],
                "content": r["content"],
                "files": json.loads(r["files_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_recent_decisions(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.cursor().execute(
                "SELECT id, session_id, title, rationale, files_json, created_at "
                "FROM decisions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "title": r["title"],
                "rationale": r["rationale"],
                "files": json.loads(r["files_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def compress_session_context(
        self,
        session_id: str,
        turns: list[dict[str, str]],
        *,
        title: str = "",
        max_chars: int = 1500,
    ) -> str:
        """
        Deterministically compress a session's conversation turns, decisions, and edited files
        into a compact cross-session summary stored in SQLite (`claude-mem` pattern).
        """
        now = time.time()
        with self._lock:
            cur = self._conn.cursor()
            dec_rows = cur.execute(
                "SELECT title, rationale FROM decisions WHERE session_id = ? ORDER BY id DESC LIMIT 4",
                (session_id,),
            ).fetchall()
            file_rows = cur.execute(
                "SELECT path, action FROM file_changes WHERE session_id = ? ORDER BY id DESC LIMIT 12",
                (session_id,),
            ).fetchall()
            obs_rows = cur.execute(
                "SELECT kind, title FROM observations WHERE session_id = ? ORDER BY id DESC LIMIT 6",
                (session_id,),
            ).fetchall()

        parts: list[str] = [f"Сессия `{title or session_id}` ({len(turns)} ходов):"]
        if file_rows:
            unique_files: list[str] = []
            for r in file_rows:
                entry = f"{r['path']} ({r['action']})"
                if entry not in unique_files:
                    unique_files.append(entry)
            parts.append("Файлы: " + ", ".join(unique_files[:8]))
        if dec_rows:
            parts.append("Решения: " + " | ".join(f"{r['title']}: {r['rationale'][:90]}" for r in dec_rows))
        if obs_rows:
            parts.append("Наблюдения: " + " | ".join(f"[{r['kind']}] {r['title'][:80]}" for r in obs_rows))
        if turns:
            turn_snippets: list[str] = []
            for t in turns[-6:]:
                u = self._clean(str(t.get("user") or "")).replace("\n", " ")[:90]
                a = self._clean(str(t.get("ai") or "")).replace("\n", " ")[:110]
                if u:
                    turn_snippets.append(f"• {u} -> {a}")
            if turn_snippets:
                parts.append("Ключевые шаги:\n" + "\n".join(turn_snippets))

        summary = "\n".join(parts)[:max_chars]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (session_id, title, summary, compressed_turns, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    title = excluded.title,
                    summary = excluded.summary,
                    compressed_turns = excluded.compressed_turns,
                    updated_at = excluded.updated_at
                """,
                (session_id, title or session_id, summary, len(turns), now, now),
            )
            self._conn.commit()
        return summary

    def get_file_graph(self, limit_nodes: int = 40, limit_edges: int = 80) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.cursor()
            file_rows = cur.execute(
                """
                SELECT path, COUNT(*) AS changes, MAX(action) AS last_action,
                       MAX(symbols_json) AS symbols_json, MAX(created_at) AS last_ts
                FROM file_changes
                GROUP BY path
                ORDER BY last_ts DESC
                LIMIT ?
                """,
                (limit_nodes,),
            ).fetchall()
            edge_rows = cur.execute(
                """
                SELECT source_path, target_path, relation, weight
                FROM file_graph_edges
                ORDER BY weight DESC, updated_at DESC
                LIMIT ?
                """,
                (limit_edges,),
            ).fetchall()

        nodes = [
            {
                "id": r["path"],
                "path": r["path"],
                "changes": int(r["changes"]),
                "last_action": r["last_action"],
                "symbols": json.loads(r["symbols_json"] or "[]")[:8],
            }
            for r in file_rows
        ]
        edges = [
            {
                "source": r["source_path"],
                "target": r["target_path"],
                "relation": r["relation"],
                "weight": int(r["weight"]),
            }
            for r in edge_rows
        ]
        return {"nodes": nodes, "edges": edges}

    def get_relevant_context_block(
        self,
        query: str = "",
        *,
        session_id: str | None = None,
        max_chars: int = 1400,
    ) -> str:
        sections: list[str] = []
        if session_id:
            with self._lock:
                row = self._conn.execute(
                    "SELECT summary FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            if row and row["summary"]:
                sections.append("СЖАТАЯ ПАМЯТЬ СЕССИИ:\n" + str(row["summary"])[:550])

        decisions = self.get_recent_decisions(limit=4)
        if decisions:
            dec_lines = [f"- {d['title']}: {d['rationale'][:120]}" for d in decisions]
            sections.append("АРХИТЕКТУРНЫЕ РЕШЕНИЯ:\n" + "\n".join(dec_lines))

        if query.strip():
            hits = self.search(query, limit=4)
            if hits:
                hit_lines = [f"- [{h['kind']}] {h['title']}: {h['content'][:130]}" for h in hits]
                sections.append("РЕЛЕВАНТНЫЕ НАБЛЮДЕНИЯ (FTS5):\n" + "\n".join(hit_lines))
        else:
            recent_obs = self.get_recent_observations(limit=3)
            if recent_obs:
                obs_lines = [f"- [{o['kind']}] {o['title']}" for o in recent_obs]
                sections.append("НЕДАВНИЕ НАБЛЮДЕНИЯ:\n" + "\n".join(obs_lines))

        if not sections:
            return ""
        text = "<persistent_memory>\n" + "\n\n".join(sections) + "\n</persistent_memory>"
        return text[:max_chars]

    def get_dashboard_snapshot(self) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.cursor()
            obs_cnt = int(cur.execute("SELECT COUNT(*) FROM observations").fetchone()[0])
            dec_cnt = int(cur.execute("SELECT COUNT(*) FROM decisions").fetchone()[0])
            fc_cnt = int(cur.execute("SELECT COUNT(*) FROM file_changes").fetchone()[0])
            edge_cnt = int(cur.execute("SELECT COUNT(*) FROM file_graph_edges").fetchone()[0])
            sess_cnt = int(cur.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            sess_rows = cur.execute(
                "SELECT session_id, title, summary, compressed_turns, updated_at FROM sessions ORDER BY updated_at DESC LIMIT 8"
            ).fetchall()

        return {
            "db_path": str(self.db_path),
            "fts5_enabled": self._fts_enabled,
            "counts": {
                "observations": obs_cnt,
                "decisions": dec_cnt,
                "file_changes": fc_cnt,
                "graph_edges": edge_cnt,
                "sessions": sess_cnt,
            },
            "recent_observations": self.get_recent_observations(limit=12),
            "recent_decisions": self.get_recent_decisions(limit=8),
            "sessions": [dict(r) for r in sess_rows],
            "file_graph": self.get_file_graph(limit_nodes=30, limit_edges=50),
        }


class MemoryCaptureHook(AbstractAgentHook):
    """Automatically records observations, file changes, and session compressions (`claude-mem`)."""

    def __init__(self) -> None:
        self.agent: Any = None

    def on_init(self, *, agent: Any) -> None:
        self.agent = agent

    def on_action_executed(self, *, step: StepOutput) -> None:
        env = getattr(self.agent, "env", None)
        memory = getattr(env, "memory", None)
        if env is None or memory is None or not hasattr(memory, "store"):
            return
        cmd_line = (step.action or "").splitlines()[0].strip() if step.action else ""
        cmd = cmd_line.split()[0].lower() if cmd_line.split() else ""
        obs = (step.observation or "").strip()
        open_f = str(getattr(env, "open_file", "") or "")

        if cmd in ("write_file", "create_file", "save_file", "edit", "insert", "str_replace_editor", "create"):
            if open_f:
                memory.record_file_change(
                    file_path=open_f,
                    action="created" if cmd in ("write_file", "create", "create_file") else "edited",
                    summary=step.thought or cmd_line,
                )
        elif cmd in ("sandbox_test", "test_file", "verify", "harness_verify", "run_tests", "vuln_scan"):
            kind = "bugfix" if ("❌" in obs or "FAIL" in obs or "ПЕСОЧНИЦА ОБНАРУЖИЛА ОШИБКУ" in obs) else "verification"
            memory.record_observation(
                kind=kind,
                title=f"{cmd}: {Path(open_f).name if open_f else 'workspace'}",
                content=obs[:1200],
                files=[open_f] if open_f else [],
            )

    def on_run_done(self, *, trajectory: Trajectory, info: AgentInfo) -> None:
        env = getattr(self.agent, "env", None)
        memory = getattr(env, "memory", None)
        if env is None or memory is None or not hasattr(memory, "store"):
            return
        cfg = getattr(env, "plugins_settings", None)
        auto_comp = getattr(getattr(cfg, "persistent_memory", None), "auto_compress", True)
        threshold = int(getattr(getattr(cfg, "persistent_memory", None), "compress_after_turns", 8) or 8)
        if auto_comp and len(getattr(memory, "conversation_turns", [])) >= threshold:
            try:
                memory.compress_session()
            except Exception:
                pass


class PersistentMemoryPlugin(VortexPlugin):
    """Modular SQLite + FTS5 Long-Term Memory plugin (`claude-mem` pattern)."""

    name = "persistent_memory"
    title = "Persistent Memory & File Graph"
    version = "1.0.0"
    source_reference = "thedotmack/claude-mem"
    description = "SQLite FTS5 индексация наблюдений и решений, авто-компрессия сессий, граф изменений файлов."

    def __init__(self, config: MemoryPluginConfig | None = None) -> None:
        self.config = config or MemoryPluginConfig()
        super().__init__(enabled=self.config.enabled)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        self.config.enabled = bool(enabled)

    def get_hooks(self, env: Any) -> list[AbstractAgentHook]:
        return [MemoryCaptureHook()]

    def get_commands(self) -> dict[str, Any]:
        return {
            "mem_search": self._cmd_mem_search,
            "mem_decision": self._cmd_mem_decision,
            "mem_graph": self._cmd_mem_graph,
            "mem_compress": self._cmd_mem_compress,
        }

    @staticmethod
    def _cmd_mem_search(args: list[str], raw_action: str, env: Any) -> str:
        q = raw_action[len("mem_search") :].strip()
        hits = env.memory.search_memory(q, limit=8)
        if not hits:
            return f"По запросу `{q}` совпадений в долговременной памяти не найдено."
        lines = [f"=== 🧠 Memory Search (`{q}`) ==="]
        for h in hits:
            lines.append(f"- [{h['kind']}] {h['title']}: {h['content'][:200]}")
        return "\n".join(lines)

    @staticmethod
    def _cmd_mem_decision(args: list[str], raw_action: str, env: Any) -> str:
        body = raw_action[len("mem_decision") :].strip()
        if not body:
            return "Usage: mem_decision <title> | <rationale>"
        if "|" in body:
            title, rat = body.split("|", 1)
        else:
            title, rat = body[:80], body
        open_f = [str(env.open_file)] if getattr(env, "open_file", None) else []
        did = env.memory.record_decision(title.strip(), rat.strip(), files=open_f)
        return f"✅ Решение #{did} сохранено в долговременную память: {title.strip()}"

    @staticmethod
    def _cmd_mem_graph(args: list[str], raw_action: str, env: Any) -> str:
        graph = env.memory.get_file_change_graph()
        nodes = graph.get("nodes", [])
        edges = graph.get("edges", [])
        if not nodes:
            return "Граф изменений файлов пока пуст."
        lines = [f"=== 🕸️ File Change Graph ({len(nodes)} nodes, {len(edges)} edges) ==="]
        for n in nodes[:15]:
            syms = ", ".join(n.get("symbols") or [])
            lines.append(f"  • {n['path']} (changes={n['changes']}, last={n['last_action']})" + (f" [{syms}]" if syms else ""))
        for e in edges[:15]:
            lines.append(f"  ↳ {e['source']} --[{e['relation']} x{e['weight']}]--> {e['target']}")
        return "\n".join(lines)

    @staticmethod
    def _cmd_mem_compress(args: list[str], raw_action: str, env: Any) -> str:
        summary = env.memory.compress_session()
        return f"=== 🗜️ Compressed Session Memory ===\n{summary}"
