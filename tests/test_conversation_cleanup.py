"""Tests for conversational routing, prompt cleanup and output sanitization."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.agent.conversation import (
    is_conversational_request,
    is_new_file_request,
    suggested_filename,
)
from vortexcode.environment.vortex_env import EnvironmentConfig, VortexEnv
from vortexcode.formatting import StreamSanitizer, clean_model_text, contains_tool_command
from vortexcode.memory.context_memory import AIMemoryManager


class TestConversationDetection(unittest.TestCase):
    def test_greetings_and_general_questions(self) -> None:
        for text in (
            "привет", "Привет!", "приве", "прив", "здрасте", "как дела?",
            "что ты умеешь", "кто ты", "hello", "what can you do",
            "спасибо", "пока",
        ):
            self.assertTrue(is_conversational_request(text), text)

    def test_sandbox_test_on_directory_does_not_mark_failure(self) -> None:
        env = VortexEnv(EnvironmentConfig(workspace_dir=Path(tempfile.mkdtemp())))
        env.start()
        try:
            workdir = Path(tempfile.mkdtemp())
            out = env.communicate(f'sandbox_test "{workdir}"')
            self.assertIn("каталог", out.lower())
            self.assertTrue(env.last_sandbox_passed)
        finally:
            env.close()

    def test_code_requests_are_not_conversational(self) -> None:
        for text in ("создай script.py", "напиши телеграм бота", "как создать файл?", "исправь код", "что такое python?"):
            self.assertFalse(is_conversational_request(text), text)

    def test_new_file_intent_vs_edit(self) -> None:
        self.assertTrue(is_new_file_request("напиши мне калькулятор на пайтон"))
        self.assertEqual(suggested_filename("напиши мне калькулятор на пайтон"), "calculator.py")
        self.assertTrue(is_new_file_request("создай телеграм бота"))
        self.assertFalse(is_new_file_request("исправь generated_code.py"))
        self.assertFalse(is_new_file_request("напиши функцию add"))


class TestOutputSanitizer(unittest.TestCase):
    def test_removes_service_labels_and_system_rules(self) -> None:
        sample = (
            "DISCUSSION\n"
            "Создаю файл script.py.\n"
            "```\n"
            'write_file "script.py"\n'
            "# готовый рабочий код\n"
            "end_of_file\n"
            "```\n"
            "КОММЕНТАРИЙ:\n"
            "- Пиши полный, готовый к запуску production-код.\n"
            "- Все новые пользовательские файлы сохраняются на Рабочий стол.\n"
            "OBSERVATION:\n"
            "(Open file: /tmp/x)\n"
            "vortex-$\n"
            "Полезный ответ пользователю.\n"
        )
        cleaned = clean_model_text(sample)
        self.assertIn("Полезный ответ пользователю.", cleaned)
        self.assertNotIn("DISCUSSION", cleaned)
        self.assertNotIn("КОММЕНТАРИЙ", cleaned)
        self.assertNotIn("write_file", cleaned)
        self.assertNotIn("OBSERVATION:", cleaned)
        self.assertNotIn("Пиши полный", cleaned)

    def test_contains_tool_command(self) -> None:
        self.assertTrue(contains_tool_command("text\n```\nwrite_file \"x\"\nend_of_file\n```"))
        self.assertFalse(contains_tool_command("text\n```python\nprint(1)\n```"))

    def test_stream_sanitizer(self) -> None:
        sanitizer = StreamSanitizer()
        output = ""
        for line in ("DISCUSSION\n", "Привет!\n", "КОММЕНТАРИЙ:\n", "- правило\n", "Готово.\n"):
            output += sanitizer.feed(line)
        output += sanitizer.finish()
        self.assertNotIn("DISCUSSION", output)
        self.assertNotIn("КОММЕНТАРИЙ", output)
        self.assertIn("Привет!", output)
        self.assertIn("Готово.", output)


class TestPromptsHaveNoTriggerExamples(unittest.TestCase):
    def test_config_prompts_do_not_copy_discussion_or_script_example(self) -> None:
        for name in ("default.yaml", "coder.yaml", "cybersec_enigma.yaml", "vuln_audit.yaml"):
            data = yaml.safe_load((REPO_ROOT / "config" / name).read_text(encoding="utf-8"))
            prompt = data["agent"]["templates"]["system_template"]
            self.assertNotIn("DISCUSSION", prompt, name)
            self.assertNotIn("script.py", prompt, name)
            self.assertNotIn("готовый рабочий код", prompt, name)


class TestAutoChatContextGuard(unittest.TestCase):
    def test_follow_up_stays_in_current_chat(self) -> None:
        memory = AIMemoryManager(Path(tempfile.mkdtemp()))
        memory.set_auto_chat_mode("on")
        memory.add_turn("привет сделал калькулятор на python", "ok")
        memory.rename_chat("калькулятор")
        memory.create_chat(title="телеграм бот")
        memory.add_turn("сделай телеграм бота", "ok")
        calc = next(chat for chat in memory.list_chats() if chat["title"] == "калькулятор")
        memory.switch_chat(calc["id"])
        result = memory.auto_select_chat("так нет не тг бот мне нужен калькулятор на пайтон в отдельном окне")
        self.assertEqual(result["action"], "stay")
        self.assertEqual(result["chat"]["title"], "калькулятор")
        result2 = memory.auto_select_chat("напиши нормальный инференсный калькулятор с ботом")
        self.assertEqual(result2["action"], "stay")

    def test_typo_followups_keep_current_chat_context(self) -> None:
        memory = AIMemoryManager(Path(tempfile.mkdtemp()))
        memory.set_auto_chat_mode("on")
        memory.add_turn("сделай отчёт и восстанови обои", "ok")
        for follow_up in (
            "та кпросто сделай все точ то я тебя просид выше",
            "так теперь создай отчет о проделанной работе и дай мне полный путь",
            "ок теперь верни самые первые обои",
        ):
            result = memory.auto_select_chat(follow_up)
            self.assertEqual(result["action"], "stay", follow_up)
            self.assertEqual(len(memory.conversation_turns), 1)

    def test_new_document_task_gets_clean_chat(self) -> None:
        memory = AIMemoryManager(Path(tempfile.mkdtemp()))
        memory.set_auto_chat_mode("on")
        memory.add_turn("привет как у тебя дела", "напоминалка")
        memory.add_turn("расскажи про дела", "ок")
        result = memory.auto_select_chat("составь ответ в докс формате и сделай zip архив")
        self.assertEqual(result["action"], "created")
        self.assertIn("докс", result["chat"]["title"].lower())


class TestPlaceholderWriteGuard(unittest.TestCase):
    def test_placeholder_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env = VortexEnv(EnvironmentConfig(workspace_dir=workspace))
            env.start()
            out = env.communicate('write_file "script.py"\n# готовый рабочий код\nend_of_file')
            self.assertIn("отклонена", out)
            self.assertFalse((workspace / "script.py").exists())

    def test_template_report_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env = VortexEnv(EnvironmentConfig(workspace_dir=workspace))
            env.start()
            out = env.communicate(
                'make_docx "report.docx"\n# Подробный отчёт\n## Общая информация о документе\n'
                '- Формат: Microsoft Word\n- Сохраняется в папке «Загрузки»\nend_of_docx'
            )
            self.assertIn("Шаблонный отчёт отклонён", out)
            self.assertFalse((workspace / "report.docx").exists())

    def test_real_code_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            env = VortexEnv(EnvironmentConfig(workspace_dir=workspace))
            env.start()
            out = env.communicate('write_file "ok.py"\nprint("hello")\nend_of_file')
            self.assertIn("успешно создан", out)
            self.assertTrue((workspace / "ok.py").exists())


if __name__ == "__main__":
    unittest.main()
