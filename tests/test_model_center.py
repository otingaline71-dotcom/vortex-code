"""Tests for the VortexCode AI Model Center (no external network required)."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.agent.models import RegistryModelConfig, get_model
from vortexcode.bridge.free_llm_router import get_free_router
from vortexcode.model_center.catalog import LOCAL_MODEL_CATALOG, get_model as catalog_model
from vortexcode.model_center.center import AIModelCenter, validate_endpoint_url
from vortexcode.model_center.colab import (
    ColabCLI,
    ColabKernelProvider,
    ColabManager,
    generate_notebook,
    save_notebook,
)
from vortexcode.model_center.compatibility import choose_quant, recommend_models
from vortexcode.model_center.custom_providers import CustomProviderManager
from vortexcode.model_center.downloader import DownloadManager, validate_download_url
from vortexcode.model_center.hardware import GpuInfo, HardwareAnalyzer, HardwareProfile, analyze_hardware
from vortexcode.model_center.local_runtime import LocalRuntimeManager
from vortexcode.model_center.notebooks import NotebookManager, NotebookSecurityAnalyzer
from vortexcode.model_center.providers import (
    APIKeyManager,
    CloudProviderManager,
    CloudAPIProvider,
    SecureKeyStore,
    build_provider,
)
from vortexcode.model_center.registry import ModelRegistry, RegisteredModel
from vortexcode.model_center.settings import CenterSettings, SettingsStore
from vortexcode.model_center.testing import ModelTestingSystem
from vortexcode.tools.tools import ToolConfig


def _gguf_payload(size: int = 2 * 1024 * 1024 + 137) -> bytes:
    return b"GGUF" + b"A" * (size - 4)


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    payload = _gguf_payload()
    sha256 = hashlib.sha256(payload).hexdigest()
    ranges: list[int] = []

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Linked-Etag", self.sha256)
        self.end_headers()

    def do_GET(self):
        raw = self.headers.get("Range", "")
        start = 0
        if raw.startswith("bytes="):
            start = int(raw.split("=", 1)[1].split("-", 1)[0])
            self.ranges.append(start)
        body = self.payload[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Linked-Etag", self.sha256)
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(self.payload) - 1}/{len(self.payload)}")
        self.end_headers()
        self.wfile.write(body)


class _ChatHandler(http.server.BaseHTTPRequestHandler):
    requests_count = 0
    seen_auth = []

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _json(self, payload: dict, status: int = 200):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._json({"data": [{"id": "fake"}]})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        _ChatHandler.requests_count += 1
        _ChatHandler.seen_auth.append(self.headers.get("Authorization", ""))
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for chunk in ("Hel", "lo"):
                self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'content': chunk}}]})}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self._json(
            {
                "model": body.get("model", "fake"),
                "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            }
        )


class _ServerMixin:
    def start_server(self, handler):
        server = socketserver.TCPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(thread.join, 2)
        return server, server.server_address[1]


class TestCatalogAndHardware(unittest.TestCase):
    def test_catalog_is_real_and_complete(self):
        self.assertGreaterEqual(len(LOCAL_MODEL_CATALOG), 10)
        for spec in LOCAL_MODEL_CATALOG:
            self.assertTrue(spec.name)
            self.assertTrue(spec.description)
            self.assertTrue(spec.license)
            self.assertTrue(spec.license_url.startswith("https://"))
            self.assertTrue(spec.source_url.startswith("https://"))
            self.assertGreaterEqual(spec.context_window, 8192)
            self.assertTrue(spec.variants)
            for variant in spec.variants:
                self.assertTrue(variant.url.startswith("https://huggingface.co/"))
                self.assertGreater(variant.size_bytes, 100 * 1024 * 1024)
                self.assertIn(variant.quant, variant.filename)
            self.assertIsNotNone(spec.variant(spec.default_variant().quant))

    def test_catalog_lookup(self):
        spec = catalog_model("qwen2.5-coder-7b")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.family, "Qwen2.5-Coder")
        self.assertIsNone(catalog_model("does-not-exist"))

    def test_hardware_analyzer(self):
        profile = analyze_hardware(REPO_ROOT)
        self.assertTrue(profile.os_label)
        self.assertTrue(profile.architecture)
        self.assertGreater(profile.ram_total_gb, 0)
        self.assertGreaterEqual(profile.cpu_threads, 1)
        self.assertIsInstance(profile.gpus, list)
        self.assertGreater(profile.detected_at, 0)
        analyzer = HardwareAnalyzer(REPO_ROOT)
        first = analyzer.get()
        second = analyzer.get()
        self.assertIs(first, second)
        self.assertTrue(analyzer.to_json(refresh=True)["os_label"])

    def test_compatibility_cpu_only_and_t4(self):
        cpu = HardwareProfile(ram_total_gb=16, ram_available_gb=12, cpu_threads=8, disk_free_gb=200)
        spec = catalog_model("qwen2.5-coder-1.5b")
        variant, compat = choose_quant(spec, cpu, "Q4_K_M", context=4096)
        self.assertTrue(compat.usable)
        self.assertAlmostEqual(compat.kv_cache_gb, spec.kv_cache_gb(compat.context), places=2)
        big = catalog_model("llama-3.3-70b")
        _v, big_compat = choose_quant(big, cpu, "Q4_K_M", context=8192)
        self.assertFalse(big_compat.usable)
        t4 = HardwareProfile(
            ram_total_gb=12.7,
            ram_available_gb=11,
            cpu_threads=2,
            disk_free_gb=90,
            gpus=[GpuInfo(index=0, name="Tesla T4", vendor="NVIDIA", vram_total_gb=15.0, vram_free_gb=14.0)],
            cuda_available=True,
            gpu_total_vram_gb=15.0,
            gpu_free_vram_gb=14.0,
        )
        seven = catalog_model("qwen2.5-coder-7b")
        variant7, compat7 = choose_quant(seven, t4, "Q4_K_M", context=8192)
        self.assertTrue(compat7.usable, compat7.reason)
        self.assertGreater(compat7.gpu_layers, 0)
        self.assertLessEqual(variant7.size_gb, 14)

    def test_recommendations_cover_categories(self):
        profile = HardwareProfile(ram_total_gb=32, ram_available_gb=24, cpu_threads=16, disk_free_gb=500)
        result = recommend_models(profile)
        for key in ("best_coding", "fastest", "most_compact", "best_quality", "long_context", "universal"):
            self.assertIn(key, result["categories"])
            entry = result["categories"][key]
            self.assertTrue(entry["model_id"])
            self.assertTrue(entry["reason"])


class TestSettingsAndRegistry(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_settings_roundtrip_and_preserve_unknown(self):
        store = SettingsStore(self.tmp / "settings.json")
        settings = store.load()
        self.assertGreater(settings.generation.num_ctx, 0)
        store.save(CenterSettings(models_dir=str(self.tmp / "models"), extra={"custom": 42}))
        store2 = SettingsStore(self.tmp / "settings.json")
        loaded = store2.load()
        self.assertEqual(loaded.extra.get("custom"), 42)
        updated = store2.update({"generation": {"temperature": 0.55}, "preferred_quant": "Q5_K_M"})
        self.assertEqual(updated.generation.temperature, 0.55)
        self.assertEqual(SettingsStore(self.tmp / "settings.json").load().preferred_quant, "Q5_K_M")

    def test_reasoning_level_setting(self):
        store = SettingsStore(self.tmp / "settings.json")
        updated = store.update({"generation": {"reasoning_level": "high"}})
        self.assertEqual(updated.generation.reasoning_level, "high")
        self.assertEqual(SettingsStore(self.tmp / "settings.json").load().generation.reasoning_level, "high")
        invalid = store.update({"generation": {"reasoning_level": "bogus"}})
        self.assertEqual(invalid.generation.reasoning_level, "medium")

    def test_reasoning_directive(self):
        messages = [{"role": "system", "content": "base"}, {"role": "user", "content": "hi"}]
        high = AIModelCenter._apply_reasoning_level(messages, "high")
        self.assertIn("HIGH", high[0]["content"])
        self.assertEqual(AIModelCenter._apply_reasoning_level(messages, "off"), messages)

    def test_registry_lifecycle(self):
        registry = ModelRegistry(self.tmp / "registry.json")
        model = RegisteredModel(id="local:demo:Q4_K_M", name="Demo", source="local", status="downloaded")
        registry.add(model)
        self.assertEqual(registry.get(model.id).name, "Demo")
        self.assertIsNone(registry.set_active("missing"))
        self.assertEqual(registry.set_active(model.id).id, model.id)
        self.assertEqual(registry.get_active().id, model.id)
        registry.update_status(model.id, "running", availability="available", error="", last_test={"ok": True})
        self.assertTrue(registry.get(model.id).ready)
        registry2 = ModelRegistry(self.tmp / "registry.json")
        self.assertEqual(registry2.get_active().id, model.id)
        self.assertEqual(registry2.get(model.id).status, "running")
        self.assertTrue(registry2.remove(model.id))
        self.assertIsNone(registry2.get_active())

    def test_secure_key_store_fallback(self):
        store = SecureKeyStore(self.tmp / "secrets.json")
        store._backend = "file"
        store.set("groq", "gsk-super-secret-key-123")
        self.assertEqual(store.get("groq"), "gsk-super-secret-key-123")
        raw = (self.tmp / "secrets.json").read_text(encoding="utf-8")
        self.assertNotIn("gsk-super-secret-key-123", raw)
        mode = (self.tmp / "secrets.json").stat().st_mode
        self.assertEqual(mode & 0o077, 0)
        manager = APIKeyManager(store)
        self.assertTrue(manager.has_key("groq"))
        self.assertIn("...", manager.list_masked()["groq"]["masked"])
        self.assertTrue(manager.delete_key("groq"))
        self.assertFalse(manager.has_key("groq"))

    def test_endpoint_ssrf_validation(self):
        self.assertEqual(validate_endpoint_url("http://127.0.0.1:8000/v1"), "http://127.0.0.1:8000/v1")
        self.assertEqual(validate_endpoint_url("http://localhost:9000"), "http://localhost:9000")
        with self.assertRaises(ValueError):
            validate_endpoint_url("ftp://example.com")
        with self.assertRaises(ValueError):
            validate_endpoint_url("http://169.254.169.254/latest/meta-data")
        with self.assertRaises(ValueError):
            validate_endpoint_url("http://10.0.0.5:8080")


class TestDownloader(_ServerMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _RangeHandler.ranges = []
        os.environ["VORTEX_MODEL_CENTER_DIR"] = str(self.tmp / "state")
        os.environ["VORTEX_MODELS_DIR"] = str(self.tmp / "models")

    def tearDown(self):
        os.environ.pop("VORTEX_MODEL_CENTER_DIR", None)
        os.environ.pop("VORTEX_MODELS_DIR", None)

    def _manager(self):
        return DownloadManager(
            models_dir=self.tmp / "models",
            state_file=self.tmp / "state" / "downloads.json",
            allowed_hosts=("127.0.0.1",),
            allow_http=True,
            allow_private=True,
        )

    def test_resume_and_verify(self):
        server, port = self.start_server(_RangeHandler)
        dest_dir = self.tmp / "models" / "demo"
        dest_dir.mkdir(parents=True)
        (dest_dir / "model.gguf.part").write_bytes(_RangeHandler.payload[:1_000_000])
        manager = self._manager()
        task = manager.start(
            "demo",
            "Demo",
            "Q4_K_M",
            "model.gguf",
            f"http://127.0.0.1:{port}/model.gguf",
            len(_RangeHandler.payload),
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            current = manager.get(task.id)
            if current.status in ("completed", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(current.status, "completed", current.error)
        self.assertEqual(current.sha256, _RangeHandler.sha256)
        self.assertEqual(current.sha256_expected, _RangeHandler.sha256)
        self.assertTrue((dest_dir / "model.gguf").exists())
        self.assertTrue(any(start > 0 for start in _RangeHandler.ranges))
        self.assertFalse((dest_dir / "model.gguf.part").exists())

    def test_reject_non_gguf(self):
        payload = b"NOPE" + b"B" * 4096
        server = socketserver.TCPServer(
            ("127.0.0.1", 0),
            type(
                "BadHandler",
                (http.server.BaseHTTPRequestHandler,),
                {
                    "do_HEAD": lambda self: (
                        self.send_response(200),
                        self.send_header("Content-Length", str(len(payload))),
                        self.end_headers(),
                    )[-1],
                    "do_GET": lambda self: (
                        self.send_response(200),
                        self.send_header("Content-Length", str(len(payload))),
                        self.end_headers(),
                        self.wfile.write(payload),
                    )[-1],
                    "log_message": lambda self, *a: None,
                },
            ),
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        manager = self._manager()
        task = manager.start("bad", "Bad", "Q4_K_M", "bad.gguf", f"http://127.0.0.1:{port}/bad.gguf", len(payload))
        deadline = time.time() + 10
        while time.time() < deadline:
            current = manager.get(task.id)
            if current.status in ("completed", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(current.status, "failed")
        self.assertIn("GGUF", current.error)

    def test_url_validation(self):
        with self.assertRaises(Exception):
            validate_download_url("http://huggingface.co/x", allow_http=False)
        with self.assertRaises(Exception):
            validate_download_url("https://evil.example.com/model.gguf")
        self.assertTrue(
            validate_download_url("https://huggingface.co/bartowski/model/resolve/main/x.gguf")
        )


class TestProviders(_ServerMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = SecureKeyStore(self.tmp / "secrets.json")
        self.keys = APIKeyManager(self.store)
        self._groq_env = os.environ.get("GROQ_API_KEY")
        _ChatHandler.requests_count = 0
        _ChatHandler.seen_auth = []

    def tearDown(self):
        if self._groq_env is None:
            os.environ.pop("GROQ_API_KEY", None)
        else:
            os.environ["GROQ_API_KEY"] = self._groq_env

    def test_cloud_provider_chat_stream_and_auth(self):
        server, port = self.start_server(_ChatHandler)
        endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
        provider = CloudAPIProvider(
            "cloud:test",
            "Test",
            endpoint=endpoint,
            model_name="fake",
            api_key="test-key-123",
        )
        result = provider.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "OK")
        self.assertEqual(result.usage["prompt_tokens"], 4)
        self.assertEqual(_ChatHandler.seen_auth[-1], "Bearer test-key-123")
        self.assertTrue(provider.is_available()[0])
        probe = provider.probe()
        self.assertTrue(probe["ok"])
        chunks = list(provider.stream_chat([{"role": "user", "content": "hi"}]))
        self.assertEqual("".join(chunks), "Hello")

    def test_cloud_manager_uses_stored_key_and_reports_quota(self):
        server, port = self.start_server(_ChatHandler)
        self.keys.set_key("groq", "test-key-123")
        node = get_free_router().resolve_node("groq:llama-3.3-70b")
        self.assertIsNotNone(node)
        manager = CloudProviderManager(self.keys)
        providers = manager.providers()
        self.assertTrue(providers)
        groq = next(p for p in providers if p["provider"] == "Groq")
        self.assertTrue(groq["has_key"])
        self.assertGreater(groq["models_count"], 0)
        self.assertIn("квота", groq["free_quota"].lower())

    def test_build_provider_sources(self):
        cloud = RegisteredModel(
            id="cloud:x",
            name="X",
            source="cloud",
            model_name="x",
            config={"endpoint": "https://example.com/v1", "api_key": "k", "auth_optional": True},
        )
        provider = build_provider(cloud, key_manager=self.keys)
        self.assertEqual(provider.source, "cloud")
        free = build_provider(RegisteredModel(id="free-router:auto", name="Free", source="free-router", model_name="auto"), key_manager=self.keys)
        self.assertEqual(free.source, "free-router")


class TestCustomProviders(_ServerMixin, unittest.TestCase):
    def test_add_test_and_build_provider(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        keys = APIKeyManager(SecureKeyStore(tmp / "secrets.json"))
        manager = CustomProviderManager(keys, state_file=tmp / "custom.json")
        server, port = self.start_server(_ChatHandler)
        provider = manager.add(
            "Fake Provider",
            f"http://127.0.0.1:{port}/v1",
            "fake",
            "test-key-123",
            context_window=16384,
        )
        self.assertTrue(provider.has_key)
        self.assertEqual(provider.endpoint, f"http://127.0.0.1:{port}/v1/chat/completions")
        test = manager.test(provider.id)
        self.assertTrue(test["ok"], test)
        rows = manager.list()
        self.assertEqual(rows[0]["name"], "Fake Provider")
        self.assertTrue(rows[0]["has_key"])
        registered = manager.to_registered(provider)
        built = build_provider(registered, key_manager=keys)
        result = built.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "OK")
        manager.set_key(provider.id, "test-key-456")
        self.assertTrue(manager.list()[0]["has_key"])
        self.assertTrue(manager.remove(provider.id))
        self.assertFalse(manager.list())

    def test_reject_bad_base_url(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        manager = CustomProviderManager(APIKeyManager(SecureKeyStore(tmp / "s.json")), state_file=tmp / "c.json")
        with self.assertRaises(ValueError):
            manager.add("bad", "ftp://example.com", "m")
        with self.assertRaises(ValueError):
            manager.add("bad", "http://example.com/v1", "m")


class TestNotebooks(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.manager = NotebookManager(self.tmp / "notebooks")

    def test_analyzer_flags_dangerous_code(self):
        notebook = {
            "cells": [
                {
                    "cell_type": "code",
                    "source": "!pip install evil\nimport os\nos.system('rm -rf /')\nimport requests\nrequests.get('https://example.com')\n",
                }
            ],
            "metadata": {},
        }
        report = NotebookSecurityAnalyzer().analyze(notebook)
        categories = {finding["category"] for finding in report["findings"]}
        self.assertIn("shell", categories)
        self.assertIn("destructive", categories)
        self.assertIn("network", categories)
        self.assertTrue(report["requires_confirmation"])
        self.assertIn(report["risk_level"], ("high", "critical"))

    def test_import_keeps_original_and_blocks_untrusted_execution(self):
        source = self.tmp / "user.ipynb"
        source.write_text(
            json.dumps(
                {
                    "cells": [{"cell_type": "code", "source": "import requests\nrequests.get('https://example.com')\n"}],
                    "metadata": {},
                    "nbformat": 4,
                    "nbformat_minor": 5,
                }
            ),
            encoding="utf-8",
        )
        before = source.read_bytes()
        record = self.manager.import_notebook(source)
        self.assertEqual(source.read_bytes(), before)
        self.assertNotEqual(Path(record.work_path), source)
        self.assertTrue(Path(record.original_path).exists())
        with self.assertRaises(PermissionError):
            self.manager.launch(record.id)
        with self.assertRaises(PermissionError):
            self.manager.launch(record.id, confirmation="wrong")
        self.assertTrue(self.manager.rename(record.id, "Renamed").name == "Renamed")
        duplicate = self.manager.duplicate(record.id)
        self.assertNotEqual(duplicate.id, record.id)
        self.assertTrue(self.manager.remove(record.id))

    def test_generated_vortex_notebook_is_trusted(self):
        spec = catalog_model("qwen2.5-coder-1.5b")
        notebook = generate_notebook(spec, spec.default_variant())
        self.assertTrue(notebook["metadata"]["vortex"]["generated"])
        self.assertEqual(len(notebook["cells"]), 10)
        path = save_notebook(notebook, self.tmp / "generated.ipynb")
        record = self.manager.import_notebook(path)
        self.assertTrue(record.trusted)
        self.assertFalse(record.security["requires_confirmation"])


class TestColabIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "args.log"
        script = self.tmp / "colab"
        script.write_text(
            f"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open({str(self.log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
help_text = '''Usage: colab <command>
Commands:
  new --name NAME --gpu TYPE --detach
  sessions
  exec --session SESSION --file FILE
  upload --session SESSION LOCAL REMOTE
  download --session SESSION REMOTE LOCAL
  install --session SESSION PACKAGE
  log --session SESSION
  usage
  restart-kernel --session SESSION
  stop --session SESSION
  logout
'''
if args[:1] == ["--help"] or not args or "--help" in args:
    print(help_text)
    raise SystemExit(0)
if args[:1] == ["--version"]:
    print("colab 9.9.9")
    raise SystemExit(0)
if args[0] == "new":
    name = args[args.index("--name") + 1] if "--name" in args else "default"
    print("Created session", name)
    raise SystemExit(0)
if args[0] == "sessions":
    print("No active sessions (authenticated)")
    raise SystemExit(0)
raise SystemExit(0)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)
        self.cli = ColabCLI(binary=str(script))
        self.manager = ColabManager(self.cli)

    def test_cli_probe_and_session_creation(self):
        self.assertTrue(self.cli.installed)
        self.assertEqual(self.cli.version(), "colab 9.9.9")
        commands = self.cli.commands()
        for command in ("new", "sessions", "exec", "upload", "download", "stop"):
            self.assertIn(command, commands)
        result = self.manager.create_session("vortex-test", device="gpu")
        self.assertTrue(result["ok"])
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        new_calls = [call for call in calls if call and call[0] == "new" and "--help" not in call]
        self.assertTrue(new_calls)
        self.assertIn("--name", new_calls[-1])
        self.assertIn("--gpu", new_calls[-1])
        auth = self.manager.auth_status()
        self.assertTrue(auth["authenticated"])

    def test_exec_builds_supported_flags(self):
        self.manager._sessions["vortex-test"] = __import__(
            "vortexcode.model_center.colab", fromlist=["ColabSessionRecord"]
        ).ColabSessionRecord(name="vortex-test")
        result = self.manager.exec_python("vortex-test", code="print(123)")
        self.assertTrue(result["ok"])
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        exec_calls = [call for call in calls if call and call[0] == "exec" and "--help" not in call]
        self.assertTrue(exec_calls)
        self.assertIn("--session", exec_calls[-1])
        self.assertIn("--file", exec_calls[-1])

    def test_colab_kernel_provider_uses_json_payload(self):
        manager = mock.Mock()
        manager.cli.installed = True
        manager._sessions = {}
        manager.upload.return_value = {"ok": True}
        manager.exec_python.return_value = {"ok": True, "output": "VORTEX_RESULT_READY"}
        captured: dict[str, object] = {}

        def fake_download(session, remote, local):
            captured["remote"] = remote
            Path(local).write_text(json.dumps({"content": "remote-ok", "usage": {"completion_tokens": 2}, "latency_ms": 12.5}), encoding="utf-8")
            return {"ok": True}

        manager.download.side_effect = fake_download
        provider = ColabKernelProvider("colab:x", "Colab X", config={"manager": manager, "session": "s"})
        result = provider.chat([{"role": "user", "content": "secret text shouldn't be in code"}])
        self.assertEqual(result.content, "remote-ok")
        self.assertTrue(captured["remote"].endswith(".result.json"))
        script_arg = manager.exec_python.call_args.kwargs.get("code", "")
        self.assertNotIn("secret text", script_arg)
        self.assertIn("vortex_kernel", script_arg)

    def test_generate_notebook_cells(self):
        spec = catalog_model("qwen2.5-coder-7b")
        notebook = generate_notebook(spec, spec.default_variant())
        self.assertEqual(len(notebook["cells"]), 10)
        text = "\n".join("".join(cell["source"]) for cell in notebook["cells"])
        self.assertIn("[VORTEX_STAGE] hardware", text)
        self.assertIn("[VORTEX_STAGE] dependencies", text)
        self.assertIn("[VORTEX_STAGE] download", text)
        self.assertIn("[VORTEX_STAGE] ready", text)
        self.assertNotIn("%r", text)
        self.assertNotIn("%d", text)


class TestCenterAndApi(_ServerMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        os.environ["VORTEX_MODEL_CENTER_DIR"] = str(self.tmp / "state")
        os.environ["VORTEX_MODELS_DIR"] = str(self.tmp / "models")
        self.store = SettingsStore(self.tmp / "state" / "settings.json")
        self.registry = ModelRegistry(self.tmp / "state" / "registry.json")
        self.downloader = DownloadManager(models_dir=self.tmp / "models", state_file=self.tmp / "state" / "downloads.json")
        self.keys = APIKeyManager(SecureKeyStore(self.tmp / "state" / "secrets.json"))
        self.center = AIModelCenter(
            settings_store=self.store,
            hardware=HardwareAnalyzer(models_dir=self.tmp / "models"),
            registry=self.registry,
            downloader=self.downloader,
            runtime=LocalRuntimeManager(models_dir=self.tmp / "models", settings_store=self.store),
            key_manager=self.keys,
            cloud=CloudProviderManager(self.keys),
            colab=ColabManager(ColabCLI(binary=str(self.tmp / "missing-colab"))),
            notebooks=NotebookManager(self.tmp / "notebooks"),
        )

    def tearDown(self):
        self.center.shutdown()
        from vortexcode.model_center import reset_center_for_tests

        reset_center_for_tests()
        if getattr(self, "_groq_env", None) is None:
            os.environ.pop("GROQ_API_KEY", None)
        else:
            os.environ["GROQ_API_KEY"] = self._groq_env
        os.environ.pop("VORTEX_MODEL_CENTER_DIR", None)
        os.environ.pop("VORTEX_MODELS_DIR", None)

    def test_state_structure(self):
        state = self.center.state()
        for key in ("hardware", "recommendations", "catalog", "downloads", "registry", "cloud", "colab", "colab_catalog", "notebooks", "settings", "events"):
            self.assertIn(key, state)
        self.assertGreaterEqual(len(state["catalog"]), 10)
        self.assertGreaterEqual(len(state["cloud"]["providers"]), 10)
        self.assertTrue(state["recommendations"]["categories"])

    def test_registry_chat_with_fake_cloud_model(self):
        server, port = self.start_server(_ChatHandler)
        self.center.registry.add(
            RegisteredModel(
                id="cloud:fake",
                name="Fake Cloud",
                source="cloud",
                provider="Fake",
                model_name="fake",
                status="ready",
                availability="available",
                config={"endpoint": f"http://127.0.0.1:{port}/v1/chat/completions", "auth_optional": True},
            )
        )
        self.center.set_active_model("cloud:fake")
        model = get_model(RegistryModelConfig(model_id="cloud:fake"), ToolConfig())
        response = model.query([{"role": "user", "content": "hi"}])
        self.assertIn(response["message"], ("OK", "Hello"))

    def test_cloud_key_save_requires_verification(self):
        response = mock.Mock(status_code=200, headers={}, text="{}")
        with mock.patch("vortexcode.model_center.providers.requests.get", return_value=response):
            result = self.center.save_cloud_key("groq", "test-key-123")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["stored"])
        self.assertTrue(self.keys.has_key("groq"))

    def test_api_router_end_to_end(self):
        import requests
        import uvicorn
        from fastapi import FastAPI

        from vortexcode.model_center.api import create_model_center_router

        self.center.registry.add(
            RegisteredModel(id="cloud:fake", name="Fake Cloud", source="cloud", status="ready", availability="available", config={"endpoint": "http://127.0.0.1:1/v1", "auth_optional": True})
        )
        app = FastAPI()
        app.include_router(create_model_center_router(self.center))
        sock = socketserver.TCPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        port = sock.server_address[1]
        sock.server_close()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10
            while not server.started and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(server.started)
            base = f"http://127.0.0.1:{port}/api/model-center"
            state = requests.get(f"{base}/state", timeout=60)
            self.assertEqual(state.status_code, 200)
            self.assertEqual(state.json()["app"], "VortexCode AI Model Center")
            settings = requests.put(f"{base}/settings", json={"settings": {"preferred_quant": "Q5_K_M"}}, timeout=30)
            self.assertEqual(settings.status_code, 200)
            self.assertEqual(settings.json()["settings"]["preferred_quant"], "Q5_K_M")
            generated = generate_notebook(catalog_model("qwen2.5-coder-1.5b"), catalog_model("qwen2.5-coder-1.5b").default_variant())
            encoded = base64.b64encode(json.dumps(generated).encode()).decode()
            imported = requests.post(
                f"{base}/notebooks/import",
                json={"content_base64": encoded, "filename": "x.ipynb", "run_mode": "local"},
                timeout=30,
            )
            self.assertEqual(imported.status_code, 200, imported.text)
            self.assertTrue(imported.json()["id"].startswith("nb-"))
            self.assertEqual(requests.get(f"{base}/notebooks", timeout=30).status_code, 200)
            from urllib.parse import quote

            activated = requests.post(f"{base}/models/{quote('cloud:fake', safe='')}/activate", timeout=30)
            self.assertEqual(activated.status_code, 200, activated.text)
            self.assertEqual(activated.json()["active_model_id"], "cloud:fake")
            selectable = requests.get(f"{base}/models/selectable", timeout=30)
            self.assertEqual(selectable.status_code, 200, selectable.text)
            self.assertTrue(any(m["id"] == "cloud:fake" for m in selectable.json()["models"]))
            current = requests.get(f"{base}/models/current", timeout=30)
            self.assertEqual(current.json()["active_model_id"], "cloud:fake")
            selected = requests.post(f"{base}/models/select", json={"model_id": "free-router:auto"}, timeout=30)
            self.assertEqual(selected.status_code, 200, selected.text)
            self.assertEqual(selected.json()["active_model_id"], "free-router:auto")
            requests.post(f"{base}/models/select", json={"model_id": "cloud:fake"}, timeout=30)
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    def test_registry_override_for_chat(self):
        from vortexcode.agent.agents import DefaultAgentConfig
        from vortexcode.model_center.integration import apply_registry_override

        self.center.registry.add(
            RegisteredModel(id="cloud:fake", name="Fake Cloud", source="cloud", status="ready", availability="available", config={"endpoint": "http://127.0.0.1:1/v1", "auth_optional": True})
        )
        self.center.registry.set_active("cloud:fake")
        import yaml

        raw = yaml.safe_load((REPO_ROOT / "config" / "default.yaml").read_text(encoding="utf-8"))
        cfg = DefaultAgentConfig.model_validate(raw.get("agent", raw))
        cfg = apply_registry_override(cfg)
        self.assertEqual(cfg.model.type, "registry")
        self.assertEqual(cfg.model.model_id, "cloud:fake")


class TestTestingSystem(unittest.TestCase):
    def test_local_missing_file_fails(self):
        tmp = Path(tempfile.mkdtemp())
        os.environ["VORTEX_MODEL_CENTER_DIR"] = str(tmp / "state")
        self.addCleanup(os.environ.pop, "VORTEX_MODEL_CENTER_DIR", None)
        registry = ModelRegistry(tmp / "registry.json")
        model = RegisteredModel(id="local:x:Q4", name="X", source="local", path=str(tmp / "missing.gguf"), status="downloaded")
        registry.add(model)
        center = mock.Mock()
        center.registry = registry
        center.add_event = mock.Mock()
        center.provider_for = mock.Mock(return_value=(None, "runtime", True))
        tester = ModelTestingSystem(center)
        result = tester.test(model.id)
        self.assertFalse(result["ok"])
        self.assertEqual(registry.get(model.id).status, "error")


if __name__ == "__main__":
    unittest.main()
