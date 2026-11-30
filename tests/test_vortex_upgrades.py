"""Comprehensive test suite for VortexCode upgrades (DeepSeek Harness + 7 GitHub references)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.agent.agents import DefaultAgent, DefaultAgentConfig
from vortexcode.agent.models import AbstractModel
from vortexcode.agent.orchestrator import SubagentOrchestrator
from vortexcode.bridge.client_port_server import create_app
from vortexcode.bridge.free_llm_router import (
    FreeLLMRouter,
    mask_api_key,
    parse_markdown_provider_table,
)
from vortexcode.bridge.proxy_gateway import UnifiedLLMProxy
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
from vortexcode.harness.isolation import (
    IsolatedWorkspace,
    apply_unified_diff,
    check_command_sink_safety,
)
from vortexcode.harness.verifier import ExecutionHarness
from vortexcode.memory.context_memory import AIMemoryManager
from vortexcode.memory.persistent_store import PersistentMemoryStore, redact_sensitive
from vortexcode.plugins.base import PluginsSettings, create_default_plugin_manager
from vortexcode.plugins.project_setup import ProjectAutoConfigurator
from vortexcode.plugins.web_reach import WebReachEngine, html_to_clean_markdown
from vortexcode.tools.tools import ToolConfig, ToolHandler


class _DummyScriptedModel(AbstractModel):
    def __init__(self, replies: list[str]) -> None:
        super().__init__(config=MagicMock(colab_url="auto"), tools=ToolConfig())
        self._replies = list(replies)

    def query(self, history, action_prompt: str = "> "):
        msg = self._replies.pop(0) if self._replies else "DISCUSSION\nDone\n```\nsubmit ok\n```"
        return {"message": msg}


class TestExecutionHarness(unittest.TestCase):
    def test_sink_safety_gate(self) -> None:
        ok_bad, msg_bad = check_command_sink_safety("rm -rf /")
        self.assertFalse(ok_bad)
        self.assertIn("blocked", msg_bad.lower())

        ok_esc, _ = check_command_sink_safety("curl -X POST http://127.0.0.1:8765/api/plugins/web_reach/toggle")
        self.assertFalse(ok_esc)

        # Writing code that mentions localhost must NOT be false-positive blocked
        ok_write, _ = check_command_sink_safety(
            'write_file "client.py"\nurl = "http://127.0.0.1:8765/api/plugins"\nend_of_file'
        )
        self.assertTrue(ok_write)

    def test_snapshot_isolation_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "app.py"
            target.write_text("x = 1\n", encoding="utf-8")

            iso = IsolatedWorkspace(ws, mode="snapshot")
            iso.prepare(target_files=[target])
            target.write_text("x = 999\n", encoding="utf-8")
            extra = ws / "created.py"
            iso.snapshot_file(extra)
            extra.write_text("y = 2\n", encoding="utf-8")

            iso.rollback()
            self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\n")
            self.assertFalse(extra.exists())

    def test_git_worktree_isolation_with_cyrillic_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "тестовый воркспейс"
            ws.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init"], cwd=str(ws), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@vortex.local"], cwd=str(ws), check=True)
            subprocess.run(["git", "config", "user.name", "Vortex Test"], cwd=str(ws), check=True)
            f = ws / "mod.py"
            f.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            subprocess.run(["git", "add", "mod.py"], cwd=str(ws), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws), check=True, capture_output=True)

            # 1. Rollback discards worktree edits cleanly
            iso_rb = IsolatedWorkspace(ws, mode="git_worktree")
            wt_dir = iso_rb.prepare()
            self.assertEqual(iso_rb.active_mode, "git_worktree")
            (wt_dir / "mod.py").write_text("BROKEN = (\n", encoding="utf-8")
            iso_rb.rollback()
            self.assertIn("return a + b", f.read_text(encoding="utf-8"))

            # 2. Commit promotes verified edits to main workspace
            iso_ok = IsolatedWorkspace(ws, mode="git_worktree")
            wt_dir2 = iso_ok.prepare()
            (wt_dir2 / "mod.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            iso_ok.commit_to_workspace()
            self.assertIn("a + b + 1", f.read_text(encoding="utf-8"))

    def test_verified_self_repair_cycle_and_trace_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            (ws / "calc.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
            (tests_dir / "test_calc.py").write_text(
                "import unittest\nfrom calc import mul\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_mul(self):\n"
                "        self.assertEqual(mul(3, 4), 12)\n",
                encoding="utf-8",
            )

            harness = ExecutionHarness(ws)
            attempts_seen: list[tuple[int, str]] = []

            def generator(attempt: int, error_log: str):
                attempts_seen.append((attempt, error_log))
                if attempt == 1:
                    return {"calc.py": "def mul(a, b):\n    return a + b  # still wrong\n"}
                return {"calc.py": "def mul(a, b):\n    return a * b\n"}

            report = harness.run_verified_cycle(
                generator,
                target_files=[ws / "calc.py"],
                custom_test_cmd=f'"{sys.executable}" -m unittest discover -s tests -v',
                isolation_mode="snapshot",
                max_repair_attempts=3,
            )
            self.assertTrue(report.passed)
            self.assertEqual(report.attempts, 2)
            self.assertIn("AssertionError", attempts_seen[1][1])

            tl_path = ws / ".vortex_verify" / report.run_id / "timeline.jsonl"
            frag_path = ws / ".vortex_verify" / report.run_id / "fragments.jsonl"
            self.assertTrue(tl_path.exists())
            self.assertTrue(frag_path.exists())
            phases = [json.loads(ln)["phase"] for ln in tl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertIn("generate", phases)
            self.assertIn("apply_diff", phases)
            self.assertIn("self_repair", phases)
            self.assertIn("test", phases)

    def test_apply_unified_diff_python_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            f = ws / "hello.py"
            f.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            diff = (
                "--- a/hello.py\n"
                "+++ b/hello.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def greet():\n"
                "-    return 'hi'\n"
                "+    return 'hello'\n"
            )
            changed = apply_unified_diff(ws, diff)
            self.assertEqual(len(changed), 1)
            self.assertIn("'hello'", f.read_text(encoding="utf-8"))


class TestFreeLLMRouterAndProxy(unittest.TestCase):
    def test_key_obfuscation_masking_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            router = FreeLLMRouter(state_file=state_path)
            router.set_api_key("groq", "gsk_first_secret_123456")
            router.add_api_key("groq", "gsk_second_secret_789012")

            raw_disk = state_path.read_text(encoding="utf-8")
            self.assertNotIn("gsk_first_secret_123456", raw_disk)
            self.assertIn("enc:v1:", raw_disk)
            self.assertEqual(mask_api_key("gsk_first_secret_123456"), "gsk_...3456")

            router2 = FreeLLMRouter(state_file=state_path)
            self.assertEqual(router2._get_api_key("GROQ_API_KEY"), "gsk_first_secret_123456")
            self.assertTrue(router2._rotate_api_key("GROQ_API_KEY"))
            self.assertEqual(router2._get_api_key("GROQ_API_KEY"), "gsk_second_secret_789012")

    def test_circuit_breaker_strategies_and_markdown_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = FreeLLMRouter(state_file=Path(tmp) / "state.json", circuit_breaker_threshold=2)
            router._mark_cooldown("ovh:qwen3.8-27b", 30, "HTTP 429")
            self.assertEqual(router._get_circuit_state("ovh:qwen3.8-27b"), "closed")
            router._mark_cooldown("ovh:qwen3.8-27b", 30, "HTTP 429")
            self.assertEqual(router._get_circuit_state("ovh:qwen3.8-27b"), "open")
            router.clear_cooldowns()
            self.assertEqual(router._get_circuit_state("ovh:qwen3.8-27b"), "closed")

            for strat in ("priority", "latency_weighted", "least_used", "round_robin"):
                router.set_strategy(strat)
                order = router._build_candidate_order()
                self.assertTrue(len(order) > 0)

            md = (
                "| Provider | Model | Endpoint | Auth |\n"
                "| --- | --- | --- | --- |\n"
                "| DemoProvider | demo-coder-7b | https://demo.example.com/v1/chat/completions | none |\n"
            )
            parsed = parse_markdown_provider_table(md)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0].provider, "DemoProvider")
            self.assertEqual(parsed[0].auth_mode, "none")

    def test_proxy_gateway_failover_and_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            router = FreeLLMRouter(state_file=Path(tmp) / "state.json")
            proxy = UnifiedLLMProxy(router=router)
            models_resp = proxy.list_models()
            self.assertEqual(models_resp["object"], "list")
            self.assertTrue(len(models_resp["data"]) >= 10)

            resp_429 = MagicMock(status_code=429, text="rate limit", headers={}, content=b"rate limit")
            ok_payload = {
                "choices": [{"message": {"role": "assistant", "content": "ok-from-fallback"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5},
            }
            resp_200 = MagicMock(
                status_code=200,
                text=json.dumps(ok_payload),
                content=json.dumps(ok_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )

            with patch("vortexcode.bridge.free_llm_router._HTTP_SESSION.post", side_effect=[resp_429, resp_200]):
                res = proxy.chat_completions({"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(res["choices"][0]["message"]["content"], "ok-from-fallback")


class TestPersistentMemory(unittest.TestCase):
    def test_fts5_redaction_compression_and_file_graph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "utils.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
            (ws / "main_app.py").write_text("import utils\n\ndef run():\n    return utils.helper()\n", encoding="utf-8")

            redacted = redact_sensitive("hello <private>secret_note</private> key=gsk_1234567890abcdef")
            self.assertNotIn("secret_note", redacted)
            self.assertNotIn("gsk_1234567890abcdef", redacted)

            mem = AIMemoryManager(ws)
            try:
                mem.record_observation("Fix bug in main_app.py", "Resolved import issue in main_app.py:4", kind="bugfix")
                mem.record_decision("Use SQLite WAL", "Improves concurrency", files=["main_app.py"])
                mem.record_file_change(ws / "utils.py", action="edited", summary="updated helper")
                mem.record_file_change(ws / "main_app.py", action="edited", summary="called helper")
                mem.add_turn("Исправь main_app.py", "Исправлено")

                # Punctuation in FTS query must be sanitized safely
                hits = mem.search_memory("main_app.py:4")
                self.assertTrue(len(hits) >= 1)

                graph = mem.get_file_change_graph()
                edges = {(e["source"], e["target"], e["relation"]) for e in graph["edges"]}
                self.assertIn(("main_app.py", "utils.py", "imports"), edges)

                summary = mem.compress_session()
                self.assertIn("Сессия", summary)
                prompt_ctx = mem.render_for_prompt("main_app")
                self.assertIn("persistent_memory", prompt_ctx)
            finally:
                mem.store.close()


class TestWebReach(unittest.TestCase):
    def test_html_to_clean_markdown_and_fallbacks(self) -> None:
        html = (
            "<html><head><title>Doc Page</title><script>bad()</script></head>"
            "<body><nav>menu</nav><main><h1>Guide</h1><p>Use <a href='/docs'>docs</a>.</p>"
            "<pre><code>print(42)</code></pre></main><footer>copyright</footer></body></html>"
        )
        title, md = html_to_clean_markdown(html, base_url="https://example.com")
        self.assertEqual(title, "Doc Page")
        self.assertIn("# Guide", md)
        self.assertIn("https://example.com/docs", md)
        self.assertNotIn("bad()", md)
        self.assertNotIn("copyright", md)

        with tempfile.TemporaryDirectory() as tmp:
            eng = WebReachEngine(Path(tmp))
            with patch.object(eng._session, "get") as mock_get:
                r_fail = MagicMock(status_code=503, text="unavailable")
                r_ok = MagicMock(
                    status_code=200,
                    text=html,
                    headers={"Content-Type": "text/html"},
                )
                r_ok.raise_for_status = MagicMock()
                mock_get.side_effect = [r_fail, r_ok]
                res = eng.read_url("https://example.com/guide", use_cache=False)
                self.assertEqual(res["backend"], "direct_http")
                self.assertIn("# Guide", res["markdown"])

            with patch.object(eng._session, "get") as mock_gh:
                r_issue = MagicMock(
                    status_code=200,
                    json=lambda: {
                        "title": "Sample bug",
                        "state": "open",
                        "body": "Steps to reproduce",
                        "labels": [{"name": "bug"}],
                        "html_url": "https://github.com/org/repo/issues/7",
                    },
                )
                r_comments = MagicMock(status_code=200, json=lambda: [{"user": {"login": "dev"}, "body": "Confirmed"}])
                mock_gh.side_effect = [r_issue, r_comments]
                issue_res = eng.fetch_github_issue("org/repo#7")
                self.assertIn("Sample bug", issue_res["markdown"])
                self.assertIn("Confirmed", issue_res["markdown"])

            doc = eng.doctor(probe_network=False)
            self.assertEqual(doc["status"], "ok")


class TestPluginsProjectSetupAndOrchestrator(unittest.TestCase):
    def test_plugins_toggle_and_project_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "pyproject.toml").write_text('dependencies = ["fastapi", "pydantic"]\n', encoding="utf-8")
            (ws / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

            cfg = ProjectAutoConfigurator()
            res = cfg.apply_setup(ws)
            self.assertTrue((ws / ".vortex_project.yaml").exists())
            self.assertTrue((ws / ".vortex_memory" / "PROJECT_RULES.md").exists())
            self.assertIn("Python", res["profile"]["languages"])
            self.assertIn("FastAPI", res["profile"]["frameworks"])

            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            try:
                self.assertTrue(env.plugin_manager.set_enabled("web_reach", False))
                out = env.communicate("reach_doctor")
                self.assertIn("disabled in config", out)
                self.assertTrue(env.plugin_manager.set_enabled("web_reach", True))
                out2 = env.communicate("reach_doctor")
                self.assertIn("Agent-Reach Doctor", out2)
            finally:
                env.memory.store.close()
                env.close()

    def test_subagents_permissions_and_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "sample.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            try:
                orch = SubagentOrchestrator()
                pipe_res = orch.run_pipeline("feature", "Inspect sample module", env)
                self.assertEqual(pipe_res["pipeline"], "feature")
                self.assertTrue(len(pipe_res["stages"]) == 3)

                audit_res = orch.run_pipeline("security_audit", "Audit code", env)
                self.assertEqual(audit_res["pipeline"], "security_audit")

                # Enforce read-only allowed_tools guard on architect role
                model = _DummyScriptedModel(
                    [
                        'DISCUSSION\nTrying disallowed write\n```\nwrite_file "evil.py"\nx = 1\nend_of_file\n```',
                        'DISCUSSION\nSubmit\n```\nsubmit done\n```',
                    ]
                )
                agent = DefaultAgent(
                    templates=DefaultAgentConfig().templates,
                    tools=ToolHandler(ToolConfig()),
                    history_processors=[],
                    model=model,
                    role="architect",
                    allowed_tools=["open", "find_file", "submit"],
                )
                run_res = agent.run(env=env, problem_statement="Inspect", output_dir=ws / "traj")
                self.assertFalse((ws / "evil.py").exists())
                self.assertIn("not permitted", run_res.trajectory[0]["observation"])
            finally:
                env.memory.store.close()
                env.close()


class TestConfigsAndWebInspectorApp(unittest.TestCase):
    def test_all_yaml_configs_validate(self) -> None:
        for cfg_name in ("default.yaml", "coder.yaml", "cybersec_enigma.yaml", "vuln_audit.yaml"):
            cfg_path = REPO_ROOT / "config" / cfg_name
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            cfg = DefaultAgentConfig.model_validate(raw.get("agent", raw))
            self.assertTrue(cfg.plugins.execution_harness.enabled)

    def test_fastapi_routes_and_backward_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(workspace_dir=Path(tmp), port=8765)
            route_paths = {getattr(r, "path", "") for r in app.routes}
            expected = {
                "/health",
                "/api/colab/status",
                "/api/colab/register",
                "/v1/models",
                "/v1/chat/completions",
                "/api/harness/status",
                "/api/harness/live",
                "/api/harness/verify",
                "/api/harness/lineage",
                "/api/harness/inherit_repair",
                "/api/harness/inherit_rollback",
                "/api/router/status",
                "/api/memory/state",
                "/api/orchestrator/status",
                "/api/plugins",
                "/api/project/profile",
                "/api/reach/doctor",
                "/",
                "/app.js",
                "/style.css",
            }
            self.assertTrue(expected.issubset(route_paths), f"Missing routes: {expected - route_paths}")

            # Invoke route endpoints directly without external ASGI client dependencies
            ep_map = {getattr(r, "path", ""): getattr(r, "endpoint", None) for r in app.routes}
            health_data = ep_map["/health"]()
            self.assertEqual(health_data["status"], "ok")
            colab_data = ep_map["/api/colab/status"]()
            self.assertIn("connected", colab_data)
            self.assertIn("colab_tunnel_url", colab_data)
            plugins_data = ep_map["/api/plugins"]()
            self.assertEqual(len(plugins_data["plugins"]), 7)

            app.state.vortex.env.memory.store.close()
            app.state.vortex.env.close()


class TestCodeInheritanceAndSelfRepair(unittest.TestCase):
    def test_write_file_auto_inheritance_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            worker = ws / "worker.py"
            worker.write_text(
                "import math\n\n"
                "CONST = 10\n\n"
                "def helper(v):\n"
                "    return v + CONST\n\n"
                "class Engine:\n"
                "    def start(self):\n"
                "        return 'started'\n\n"
                "    def stop(self):\n"
                "        return 'stopped'\n\n"
                "    def compute(self, x):\n"
                "        return math.sqrt(x)\n",
                encoding="utf-8",
            )
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            try:
                # Partial override via write_file (drops import, CONST, helper, start, stop)
                out = env.communicate(
                    'write_file "worker.py"\n'
                    "class Engine:\n"
                    "    def compute(self, x):\n"
                    "        return math.sqrt(x) + helper(1)\n"
                    "end_of_file"
                )
                self.assertIn("🧬 Наследование кода", out)
                merged = worker.read_text(encoding="utf-8")
                self.assertIn("import math", merged)
                self.assertIn("CONST = 10", merged)
                self.assertIn("def helper(v):", merged)
                self.assertIn("def start(self):", merged)
                self.assertIn("def stop(self):", merged)
                self.assertIn("helper(1)", merged)
                self.assertEqual(len(env.inheritance.get_lineage(worker)), 2)

                # Explicit --overwrite bypasses inheritance
                out_ow = env.communicate(
                    'write_file --overwrite "worker.py"\n'
                    "VALUE = 42\n"
                    "end_of_file"
                )
                self.assertNotIn("🧬 Наследование кода", out_ow)
                self.assertEqual(worker.read_text(encoding="utf-8").strip(), "VALUE = 42")
            finally:
                env.memory.store.close()
                env.close()

    def test_explicit_subclass_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "engines.py"
            target.write_text(
                "class Engine:\n"
                "    def compute(self, x):\n"
                "        return x * 2\n",
                encoding="utf-8",
            )
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            try:
                out = env.communicate(
                    'inherit_subclass "engines.py" Engine SmartEngine\n'
                    "def compute(self, x):\n"
                    "    return super().compute(x) + 5\n"
                    "end_of_file"
                )
                self.assertIn("🧬 Наследование кода", out)
                txt = target.read_text(encoding="utf-8")
                self.assertIn("class Engine:", txt)
                self.assertIn("class SmartEngine(Engine):", txt)
                self.assertIn("super().compute(x) + 5", txt)

                ns: dict = {}
                exec(compile(txt, str(target), "exec"), ns)
                self.assertEqual(ns["Engine"]().compute(3), 6)
                self.assertEqual(ns["SmartEngine"]().compute(3), 11)
            finally:
                env.memory.store.close()
                env.close()

    def test_deterministic_and_iterative_self_repair_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tests_dir = ws / "tests"
            tests_dir.mkdir()
            mod = ws / "job.py"
            # Healthy parent first
            mod.write_text(
                "import math\n\n"
                "class Job:\n"
                "    def score(self, n):\n"
                "        return int(math.sqrt(n))\n",
                encoding="utf-8",
            )
            (tests_dir / "test_job.py").write_text(
                "import unittest\nfrom job import Job\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_score(self):\n"
                "        self.assertEqual(Job().score(16), 8)\n",
                encoding="utf-8",
            )

            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            try:
                # Record healthy parent baseline
                env.inheritance.inherit_and_repair(
                    "", mod.read_text(encoding="utf-8"), file_path=mod, auto_inherit=False, auto_repair=False
                )
                # Write code with missing imports (`time`, `math`), duplicate method, and logic bug
                mod.write_text(
                    "class Job:\n"
                    "    def score(self, n):\n"
                    "        return 0\n\n"
                    "    def score(self, n):\n"
                    "        time.sleep(0.001)\n"
                    "        return int(math.sqrt(n))\n",
                    encoding="utf-8",
                )

                seen_logs: list[str] = []

                def repair_cb(attempt: int, cur_code: str, err_log: str) -> str:
                    seen_logs.append(err_log)
                    return (
                        "class Job:\n"
                        "    def score(self, n):\n"
                        "        return int(math.sqrt(n)) * 2\n"
                    )

                res = env.inheritance.self_repair_file(
                    mod,
                    repair_callback=repair_cb,
                    custom_test_cmd=f'"{sys.executable}" -m unittest discover -s tests -v',
                    harness=env.harness,
                )
                self.assertTrue(res["passed"])
                self.assertIn("added `import time`", res["repairs_applied"])
                self.assertIn("added `import math`", res["repairs_applied"])
                self.assertTrue(any("duplicate method" in r for r in res["repairs_applied"]))
                self.assertEqual(res["attempts"], 1)
                self.assertIn("AssertionError", seen_logs[0])

                # Now test rollback to last healthy parent if repairs keep failing
                mod.write_text(
                    "class Job:\n"
                    "    def score(self, n):\n"
                    "        return -1\n",
                    encoding="utf-8",
                )
                res_fail = env.inheritance.self_repair_file(
                    mod,
                    repair_callback=lambda a, c, e: "class Job:\n    def score(self, n):\n        return -999\n",
                    custom_test_cmd=f'"{sys.executable}" -m unittest discover -s tests -v',
                    max_rounds=2,
                    harness=env.harness,
                )
                self.assertFalse(res_fail["passed"])
                self.assertTrue(res_fail["rolled_back"])
                self.assertIn("int(math.sqrt(n)) * 2", mod.read_text(encoding="utf-8"))
            finally:
                env.memory.store.close()
                env.close()

    def test_code_inheritance_plugin_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            try:
                self.assertTrue(env.plugin_manager.set_enabled("code_inheritance", False))
                out = env.communicate('inherit_apply "a.py"\ny = 2\nend_of_file')
                self.assertIn("[Plugin 'code_inheritance' disabled in config]", out)
            finally:
                env.memory.store.close()
                env.close()


if __name__ == "__main__":
    unittest.main()
