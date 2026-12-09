"""Security guardrails tests: redaction, destructive confirmation, backups."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.agent.agents import DefaultAgentConfig
from vortexcode.agent.mode_prompts import apply_mode_overrides
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
from vortexcode.memory.persistent_store import redact_sensitive
from vortexcode.security import (
    assess_command,
    backup_before_overwrite,
    redact_secrets,
    security_policy,
)


class TestRedaction(unittest.TestCase):
    def test_keys_env_and_private_key(self) -> None:
        text = (
            "OPENAI_API_KEY=sk-proj-abcdefghijklmnop\n"
            "password=hunter2\n"
            "url=postgres://user:pass@host/db\n"
            "Authorization: Bearer abcdefghijklmnop\n"
            "token=eyJhbGciOiJIUzI1NiJ9.payload.signature\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEsecret\n-----END RSA PRIVATE KEY-----"
        )
        cleaned = redact_secrets(text)
        self.assertNotIn("abcdefghijklmnop", cleaned)
        self.assertNotIn("hunter2", cleaned)
        self.assertNotIn("user:pass", cleaned)
        self.assertNotIn("MIIEsecret", cleaned)
        self.assertIn("REDACTED", cleaned)
        self.assertIn("OPENAI_API_KEY=", cleaned)

    def test_normal_code_is_not_redacted(self) -> None:
        text = "def login(user_id):\n    return user_id\n"
        self.assertEqual(redact_secrets(text), text)

    def test_persistent_store_uses_shared_redaction(self) -> None:
        cleaned = redact_sensitive('password="secret1234"')
        self.assertNotIn("secret1234", cleaned)
        self.assertIn("REDACTED", cleaned)


class TestDestructiveGuardrails(unittest.TestCase):
    def test_safe_normal_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertTrue(assess_command("python app.py", ws).allowed)
            self.assertTrue(assess_command("pytest -q", ws).allowed)
            self.assertTrue(assess_command("git status", ws).allowed)
            self.assertTrue(
                assess_command("python -c \"print('rm -rf /')\"", ws).allowed
            )
            self.assertTrue(assess_command("echo 'rm -rf /'", ws).allowed)

    def test_hard_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertTrue(assess_command("rm -rf /", ws).blocked)
            self.assertTrue(assess_command("rm -rf /etc", ws).blocked)
            self.assertTrue(assess_command("shutdown now", ws).blocked)
            self.assertTrue(assess_command("mkfs.ext4 /dev/sda1", ws).blocked)
            self.assertTrue(assess_command("echo x > /etc/passwd", ws).blocked)

    def test_confirmation_required_inside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            decision = assess_command("rm -rf src", ws)
            self.assertFalse(decision.blocked)
            self.assertTrue(decision.requires_confirmation)
            self.assertTrue(decision.token)
            perms = assess_command("chmod -R 777 .", ws)
            self.assertTrue(perms.requires_confirmation)
            service = assess_command("systemctl stop nginx", ws)
            self.assertTrue(service.requires_confirmation)

    def test_safe_cache_cleanup_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertTrue(assess_command("rm -rf __pycache__", ws).allowed)
            self.assertTrue(assess_command("rm -rf build", ws).allowed)
            self.assertTrue(assess_command("rm -rf node_modules", ws).allowed)

    def test_write_like_action_not_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            action = 'write_file "x.py"\nprint("rm -rf /")\nend_of_file'
            self.assertTrue(assess_command(action, ws).allowed)

    def test_backup_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.md"
            target.write_text("v1", encoding="utf-8")
            backup = backup_before_overwrite(target)
            self.assertIsNotNone(backup)
            assert backup is not None
            self.assertEqual(backup.read_text(encoding="utf-8"), "v1")
            target.write_text("v2", encoding="utf-8")
            self.assertEqual(backup.read_text(encoding="utf-8"), "v1")


class TestEnvSecurityWrapper(unittest.TestCase):
    def test_confirmation_then_execution_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                blocked = env.communicate("rm -rf src")
                self.assertIn("SECURITY: требуется подтверждение", blocked)
                pending = env.pending_confirmation
                self.assertIsNotNone(pending)
                token = pending.token
                self.assertTrue(env.approve_destructive(token))
                retry = env.communicate("rm -rf src")
                self.assertNotIn("SECURITY: требуется подтверждение", retry)

                redacted = env.communicate("echo api_key=supersecret123")
                self.assertNotIn("supersecret123", redacted)
                self.assertIn("REDACTED", redacted)
            finally:
                env.close()


    def test_python_destructive_literal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                out = env.communicate(
                    'write_file "bad.py"\n'
                    "import shutil\n"
                    'shutil.rmtree("/")\n'
                    "end_of_file"
                )
                self.assertIn("SecurityError", out)
                self.assertFalse((ws / "bad.py").exists())
                out2 = env.communicate(
                    'write_file "bad2.py"\n'
                    "import os\n"
                    'os.system("rm -rf /")\n'
                    "end_of_file"
                )
                self.assertIn("SecurityError", out2)
                self.assertFalse((ws / "bad2.py").exists())
            finally:
                env.close()


    def test_write_file_rejects_binary_document_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            env = VortexEnv(EnvironmentConfig(workspace_dir=ws))
            env.start()
            try:
                out = env.communicate(
                    'write_file "fake.xlsx"\nprint("code")\nend_of_file'
                )
                self.assertIn("бинарный документ", out)
                self.assertFalse((ws / "fake.xlsx").exists())
                out2 = env.communicate(
                    'write_file "fake.docx"\nprint("code")\nend_of_file'
                )
                self.assertIn("бинарный документ", out2)
                self.assertFalse((ws / "fake.docx").exists())
            finally:
                env.close()

    def test_policy_is_strict(self) -> None:
        policy = security_policy()
        self.assertEqual(str(policy.get("mode", "")).lower(), "strict")
        self.assertTrue(policy.get("require_confirmation_for_destructive"))
        self.assertTrue(policy.get("backup_before_overwrite"))


class TestSecurityPrompt(unittest.TestCase):
    def test_rules_added_to_all_modes(self) -> None:
        for mode in ("hybrid", "docs", "math-lean"):
            config = DefaultAgentConfig()
            config.templates.system_template = "BASE"
            apply_mode_overrides(config, mode)
            self.assertIn(
                "БЕЗОПАСНОСТЬ (STRICT)", config.templates.system_template
            )


if __name__ == "__main__":
    unittest.main()
