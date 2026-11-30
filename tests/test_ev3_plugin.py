"""Тесты пользовательского плагина EV3: команды, проекты, безопасность путей."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from vortexcode.plugin_system import get_root_plugin_manager, load_root_plugins


@pytest.fixture()
def ev3_manager():
    load_root_plugins()
    manager = get_root_plugin_manager()
    assert manager.get("ev3_cpp") is not None
    return manager


def test_ev3_new_creates_project(ev3_manager, tmp_path: Path) -> None:
    out = ev3_manager.dispatch_command("ev3", ["new", "demo"], workspace=tmp_path)
    assert "создан" in out
    project = tmp_path / "demo"
    assert (project / "main.cpp").is_file()
    assert (project / "Makefile").is_file()
    assert (project / "CMakeLists.txt").is_file()
    main_cpp = (project / "main.cpp").read_text(encoding="utf-8")
    assert "#include <ev3.h>" in main_cpp
    assert "RotateMotor" in main_cpp
    assert "main_task" not in main_cpp


def test_ev3_list_shows_projects(ev3_manager, tmp_path: Path) -> None:
    ev3_manager.dispatch_command("ev3", ["new", "robot"], workspace=tmp_path)
    out = ev3_manager.dispatch_command("ev3", ["list"], workspace=tmp_path)
    assert "robot" in out
    assert "ELF" in out


def test_ev3_clean_removes_build(ev3_manager, tmp_path: Path) -> None:
    ev3_manager.dispatch_command("ev3", ["new", "robot"], workspace=tmp_path)
    build_dir = tmp_path / "robot" / "build"
    build_dir.mkdir()
    out = ev3_manager.dispatch_command("ev3", ["clean", "robot"], workspace=tmp_path)
    assert "Удалено" in out
    assert not build_dir.exists()


def test_ev3_rejects_path_traversal(ev3_manager, tmp_path: Path) -> None:
    out = ev3_manager.dispatch_command("ev3", ["new", "../evil"], workspace=tmp_path)
    assert "❌" in out
    assert not (tmp_path.parent / "evil").exists()


def test_ev3_rejects_absolute_path(ev3_manager, tmp_path: Path) -> None:
    target = tmp_path / "evil_abs"
    out = ev3_manager.dispatch_command("ev3", ["new", str(target)], workspace=tmp_path)
    assert "❌" in out
    assert not target.exists()


def test_root_plugin_dispatch_unknown(ev3_manager, tmp_path: Path) -> None:
    assert ev3_manager.dispatch_command("ev3", ["unknown"], workspace=tmp_path) is None
