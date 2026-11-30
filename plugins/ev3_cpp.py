"""
Плагин VortexCode: сборка и развёртывание C++-проектов под LEGO EV3.

Пайплайн (оригинальная прошивка EV3, без перепрошивки на ev3dev):
  1. ``vortex ev3 new <name>``   — скелет проекта (main.cpp + Makefile + CMakeLists.txt)
  2. ``vortex ev3 build <name>`` — кросс-компиляция arm-linux-gnueabi-g++ + EV3-API
                                   (libev3api.a) → build/<name>.elf и .rbf
  3. ``vortex ev3 deploy <name> [--run]`` — заливка .elf + .rbf через ev3duder
                                   (USB / Wi-Fi / serial) и опциональный запуск
  4. ``vortex ev3 run <name>``   — запустить уже залитый .rbf на роботе
  5. ``vortex ev3 list``         — список проектов и собранных артефактов
  6. ``vortex ev3 clean <name>`` — удалить build/
  7. ``vortex ev3 setup``        — диагностика тулчейна, EV3-API и ev3duder

В интерактивной оболочке команды доступны через ``!ev3 ...``.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from vortexcode.plugin_system import (
    VortexPlugin,
    get_plugin_workspace,
    get_root_plugin_manager,
)

DEFAULT_REMOTE_DIR = "/home/root/lms2012/prjs/BrkProg_SAVE"
DEFAULT_EV3_API_ROOT = "/opt/c4ev3"
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_EV3_KEYWORDS = ("ev3", "mindstorms", "lego", "робот", "mindstorm")

_SYSTEM_INSTRUCTION = (
    "Ты пишешь C++ для LEGO EV3 (оригинальная прошивка, библиотека c4ev3 / EV3-API). "
    "Подключай только <ev3.h>. Используй int main(), InitEV3()/FreeEV3(), "
    "RotateMotor(OUT_B, speed, degrees), Wait(ms), сенсоры ReadEV3*Sensor*. "
    "Не используй ev3api.h, main_task, tslp_tsk, ext_tsk, ev3_motor_rotate — "
    "это API другой среды. Собирай и заливай командами "
    "vortex ev3 build <name> и vortex ev3 deploy <name> [--run]."
)


def _is_ev3_prompt(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in _EV3_KEYWORDS)


def _on_prompt(messages: list[dict]) -> list[dict]:
    """Добавить системную инструкцию про EV3, если тема запроса — EV3/робот."""
    joined = " ".join(str(m.get("content", "")) for m in messages)
    if not _is_ev3_prompt(joined):
        return messages
    already = any(
        m.get("role") == "system" and "LEGO EV3" in str(m.get("content", ""))
        for m in messages
    )
    if already:
        return messages
    messages.insert(0, {"role": "system", "content": _SYSTEM_INSTRUCTION})
    return messages


# ---------------------------------------------------------------------------
# Пути, тулчейн и EV3-API
# ---------------------------------------------------------------------------


def _safe_project(value: str) -> tuple[Path, str]:
    """Разрешить относительный путь проекта внутри папки вывода.

    Возвращает (абсолютный путь проекта, короткое имя для артефактов).
    Запрещает абсолютные пути, '..' и выход за пределы рабочего каталога.
    """
    raw = (value or "").strip().replace("\\", "/")
    if not raw:
        raise ValueError("пустое имя проекта")
    if Path(raw).is_absolute():
        raise ValueError("абсолютный путь запрещён — укажите имя проекта")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("путь проекта не должен выходить за пределы рабочего каталога")
    for part in parts:
        if not PROJECT_NAME_RE.match(part):
            raise ValueError(
                "имя проекта может содержать только буквы, цифры, '_', '-', '.' "
                "(и относительные подкаталоги)"
            )
    base = get_plugin_workspace().resolve()
    proj = (base / raw).resolve()
    if not proj.is_relative_to(base):
        raise ValueError(f"путь проекта выходит за пределы {base}")
    return proj, parts[-1]


def _compiler_note(cxx: str) -> str:
    try:
        res = _run([cxx, "-dumpmachine"], timeout=10)
    except Exception:
        return ""
    triple = (res.stdout or "").strip().lower()
    if "gnueabihf" in triple or triple.startswith(("armv7", "armv8")):
        return (
            f" (внимание: {triple}; похоже на hard-float ABI — для стоковой "
            "прошивки EV3 нужен soft-float toolchain c4ev3)"
        )
    return f" ({triple})" if triple else ""


def _find_cxx() -> tuple[str | None, str]:
    """Найти ARM cross-compiler для EV3 (soft-float gnueabi / c4ev3 toolchain)."""
    explicit = os.environ.get("EV3_CXX", "").strip()
    candidates = [
        explicit,
        "arm-linux-gnueabi-g++",
        "arm-none-linux-gnueabi-g++",
        "arm-c4ev3-linux-gnueabi-g++",
        "arm-c4ev3-linux-uclibceabi-g++",
        "arm-c4ev3-g++",
        "arm-linux-gnu-g++",
        "arm-linux-gnueabihf-g++",
    ]
    for cand in candidates:
        if not cand:
            continue
        found = shutil.which(cand)
        if found:
            return found, _compiler_note(found)
    return None, ""


def _api_roots() -> list[Path]:
    roots: list[Path] = []
    for env_name in ("EV3_API_ROOT", "C4EV3_ROOT", "EV3API_ROOT"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            roots.append(Path(raw).expanduser())
    roots.extend(
        [
            Path(DEFAULT_EV3_API_ROOT),
            Path("/opt/ev3-api"),
            Path("/usr/local"),
            Path.home() / "c4ev3",
            Path.home() / "EV3-API",
            Path.home() / "ev3-api",
        ]
    )
    return roots


def _find_ev3_api() -> tuple[Path | None, Path | None, list[str]]:
    """Найти include-каталог с ev3.h и каталог с libev3api.a."""
    hints: list[str] = []
    for root in _api_roots():
        if not root.is_dir():
            continue
        include = libdir = None
        for inc in (
            root / "include",
            root / "installed" / "include",
            root / "installed" / "include" / "ev3api",
            root,
        ):
            if (inc / "ev3.h").is_file():
                include = inc
                break
        for lib in (
            root / "lib",
            root / "installed" / "lib",
            root,
        ):
            if (lib / "libev3api.a").is_file():
                libdir = lib
                break
        if include and libdir:
            return include, libdir, hints
        if include or libdir:
            hints.append(
                f"{root}: найден {'include' if include else 'lib'}, "
                f"но не хватает {'libev3api.a' if include else 'ev3.h'}"
            )
    return None, None, hints


def _pkg_config_flags() -> list[str] | None:
    pkg = shutil.which("pkg-config")
    if not pkg:
        return None
    try:
        proc = subprocess.run(
            [pkg, "--cflags", "--libs", "ev3api"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except Exception:
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    return shlex.split(proc.stdout.strip())


def _remote_dir(args: list[str]) -> str:
    for i, arg in enumerate(args):
        if arg.startswith("--remote-dir="):
            return arg.split("=", 1)[1]
        if arg == "--remote-dir" and i + 1 < len(args):
            return args[i + 1]
    return os.environ.get("EV3_REMOTE_DIR", "").strip() or DEFAULT_REMOTE_DIR


def _connection_args(args: list[str]) -> list[str]:
    """Выбрать транспорт ev3duder: --usb, --tcp[=ip], --serial[=dev]."""
    for arg in args:
        if arg in ("--usb", "--tcp", "--serial"):
            return [arg]
        if arg.startswith(("--tcp=", "--usb=", "--serial=")):
            return [arg]
        if arg.startswith("--ip="):
            return [f"--tcp={arg.split('=', 1)[1]}"]
    env_conn = os.environ.get("EV3_CONN", "").strip().lower()
    env_ip = os.environ.get("EV3_IP", "").strip()
    env_serial = os.environ.get("EV3_SERIAL", "").strip()
    if env_ip:
        return [f"--tcp={env_ip}"]
    if env_conn == "tcp":
        return ["--tcp"]
    if env_conn == "serial":
        return [f"--serial={env_serial}"] if env_serial else ["--serial"]
    if env_conn == "usb":
        return ["--usb"]
    if env_serial:
        return [f"--serial={env_serial}"]
    return ["--usb"]


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _tail(text: str, limit: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _remote_paths(name: str, remote_dir: str) -> tuple[str, str]:
    base = remote_dir.rstrip("/")
    return f"{base}/{name}.elf", f"{base}/{name}.rbf"


def _create_rbf(proj: Path, name: str, remote_dir: str) -> tuple[Path | None, str]:
    """Сгенерировать .rbf-лаунчер, исполняющий залитый ELF (офлайн, через ev3duder)."""
    ev3duder = shutil.which("ev3duder")
    if not ev3duder:
        return None, "ev3duder не найден — .rbf не создан"
    remote_elf, _ = _remote_paths(name, remote_dir)
    launch_cmd = f"chmod +x {shlex.quote(remote_elf)} 2>/dev/null; {shlex.quote(remote_elf)}"
    rbf_out = proj / "build" / f"{name}.rbf"
    rbf_out.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = _run([ev3duder, "mkrbf", launch_cmd, str(rbf_out)], cwd=proj, timeout=30)
    except Exception as exc:
        return None, f"ошибка запуска ev3duder mkrbf: {exc}"
    if res.returncode != 0 or not rbf_out.exists():
        return None, _tail(res.stderr or res.stdout or "mkrbf завершился с ошибкой")
    return rbf_out, f"{rbf_out} ({rbf_out.stat().st_size} байт)"


# ---------------------------------------------------------------------------
# Скелет проекта
# ---------------------------------------------------------------------------


def _skeleton_main_cpp() -> str:
    return """// Программа для LEGO EV3 на C++ (c4ev3 / EV3-API, стоковая прошивка).
// Мотор на порту B: вперёд 3 оборота, пауза, назад.

#include <ev3.h>

static const uint8_t MOTOR_PORT = OUT_B;
static const int ROTATIONS = 3;
static const int SPEED = 50;

int main() {
    InitEV3();

    RotateMotor(MOTOR_PORT, SPEED, ROTATIONS * 360);
    Wait(1000);
    RotateMotor(MOTOR_PORT, SPEED, -ROTATIONS * 360);

    FreeEV3();
    return 0;
}
"""


def _skeleton_makefile(name: str) -> str:
    return f"""# Сборка EV3-проекта {name} (c4ev3 / EV3-API).
# Требуется arm-linux-gnueabi-g++ и EV3-API (ev3.h + libev3api.a).

CROSS_COMPILE ?= arm-linux-gnueabi-
CXX ?= $(CROSS_COMPILE)g++
EV3_API_ROOT ?= {DEFAULT_EV3_API_ROOT}

CXXFLAGS ?= -Os -std=c++17 -march=armv5te -mtune=arm926ej-s \\
            -static-libstdc++ -static-libgcc -I$(EV3_API_ROOT)/include
LDFLAGS ?= -L$(EV3_API_ROOT)/lib -lev3api

TARGET := build/{name}.elf

all: $(TARGET)

$(TARGET): main.cpp
\tmkdir -p build
\t$(CXX) $(CXXFLAGS) $< $(LDFLAGS) -o $@

clean:
\trm -rf build

.PHONY: all clean
"""


def _skeleton_cmake(name: str) -> str:
    return f"""cmake_minimum_required(VERSION 3.10)
project({name} CXX)

set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_CXX_COMPILER arm-linux-gnueabi-g++)

if(DEFINED ENV{{EV3_API_ROOT}})
    set(EV3_API_ROOT "$ENV{{EV3_API_ROOT}}")
else()
    set(EV3_API_ROOT "{DEFAULT_EV3_API_ROOT}")
endif()

add_executable({name} main.cpp)
target_include_directories({name} PRIVATE "${{EV3_API_ROOT}}/include")
target_link_directories({name} PRIVATE "${{EV3_API_ROOT}}/lib")
target_link_libraries({name} PRIVATE ev3api)
target_compile_options({name} PRIVATE
    -Os -march=armv5te -mtune=arm926ej-s -static-libstdc++ -static-libgcc)
"""


# ---------------------------------------------------------------------------
# Команды плагина
# ---------------------------------------------------------------------------


def _cmd_new(args: list[str]) -> str:
    if not args:
        return "Использование: vortex ev3 new <имя_проекта>"
    raw_name = args[0].strip()
    try:
        proj, name = _safe_project(raw_name)
    except ValueError as exc:
        return f"❌ {exc}"
    if proj.exists():
        return f"Папка '{proj}' уже существует."
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "main.cpp").write_text(_skeleton_main_cpp(), encoding="utf-8")
    (proj / "Makefile").write_text(_skeleton_makefile(name), encoding="utf-8")
    (proj / "CMakeLists.txt").write_text(_skeleton_cmake(name), encoding="utf-8")
    return (
        f"✅ Проект '{raw_name}' создан:\n"
        f"  {proj / 'main.cpp'}\n"
        f"  {proj / 'Makefile'}\n"
        f"  {proj / 'CMakeLists.txt'}\n"
        f"Далее: vortex ev3 build {raw_name}"
    )


def _cmd_build(args: list[str]) -> str:
    if not args:
        return "Использование: vortex ev3 build <имя_проекта> [--clean]"
    raw_name = args[0].strip()
    try:
        proj, name = _safe_project(raw_name)
    except ValueError as exc:
        return f"❌ {exc}"
    if not proj.is_dir():
        return f"Проект '{raw_name}' не найден. Сначала создайте: vortex ev3 new {raw_name}"
    main_cpp = proj / "main.cpp"
    if not main_cpp.is_file():
        return f"❌ В проекте '{raw_name}' не найден main.cpp."
    sources = sorted(proj.glob("*.cpp"))
    if main_cpp not in sources:
        sources.insert(0, main_cpp)

    build_dir = proj / "build"
    if "--clean" in args and build_dir.is_dir():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)
    elf_out = build_dir / f"{name}.elf"

    cxx, cxx_note = _find_cxx()
    if not cxx:
        return (
            "❌ ARM cross-compiler не найден.\n"
            "Установите soft-float toolchain:\n"
            "  Debian/Ubuntu: sudo apt install g++-arm-linux-gnueabi\n"
            "  c4ev3 (рекомендуется): https://github.com/c4ev3/C4EV3.Toolchain/releases\n"
            "    скачайте arm-c4ev3-linux-*-gcc-*_linux-amd64.tar.xz и добавьте bin/ в PATH\n"
            "  Fedora: sudo dnf install arm-linux-gnu-gcc-c++ (проверьте soft-float ABI)\n"
            "Или укажите компилятор: export EV3_CXX=/путь/arm-linux-gnueabi-g++"
        )

    include_dir, lib_dir, hints = _find_ev3_api()
    extra_flags: list[str] = []
    if include_dir and lib_dir:
        extra_flags = [f"-I{include_dir}", f"-L{lib_dir}", "-lev3api"]
    else:
        pc_flags = _pkg_config_flags()
        if pc_flags:
            extra_flags = pc_flags
        else:
            hint_text = ("\n" + "\n".join(f"  {h}" for h in hints)) if hints else ""
            return (
                "❌ EV3-API (c4ev3) не найден: нужны ev3.h и libev3api.a.\n"
                "Соберите https://github.com/c4ev3/EV3-API (make) и укажите корень:\n"
                "  export EV3_API_ROOT=/путь/к/EV3-API\n"
                "Ожидаются EV3_API_ROOT/include/ev3.h и EV3_API_ROOT/lib/libev3api.a."
                f"{hint_text}"
            )

    cmd = [
        cxx,
        "-Os",
        "-std=c++17",
        "-march=armv5te",
        "-mtune=arm926ej-s",
        "-static-libstdc++",
        "-static-libgcc",
        f"-I{proj}",
        *extra_flags,
        *[str(src) for src in sources],
        "-o",
        str(elf_out),
    ]
    try:
        res = _run(cmd, cwd=proj, timeout=180)
    except Exception as exc:
        return f"❌ Не удалось запустить компилятор: {exc}"
    if res.returncode != 0:
        return f"❌ Ошибка сборки:\n{_tail(res.stderr or res.stdout)}"
    if not elf_out.exists():
        return f"❌ Компилятор отработал, но {elf_out} не создан."

    lines = [f"✅ Собран ELF: {elf_out} ({elf_out.stat().st_size} байт)"]
    if cxx_note:
        lines.append(f"ℹ️  Компилятор:{cxx_note}")
    rbf_out, rbf_msg = _create_rbf(proj, name, _remote_dir(args))
    if rbf_out is not None:
        lines.append(f"✅ Собран RBF-лаунчер: {rbf_msg}")
    else:
        lines.append(f"⚠️  RBF не создан: {rbf_msg}")
    lines.append(f"Залить на робота: vortex ev3 deploy {raw_name} [--run]")
    return "\n".join(lines)


def _cmd_deploy(args: list[str]) -> str:
    if not args:
        return (
            "Использование: vortex ev3 deploy <имя_проекта> [--run] "
            "[--usb | --tcp[=IP] | --serial[=DEV]] [--remote-dir=ПУТЬ]"
        )
    raw_name = args[0].strip()
    try:
        proj, name = _safe_project(raw_name)
    except ValueError as exc:
        return f"❌ {exc}"
    elf = proj / "build" / f"{name}.elf"
    if not elf.is_file():
        return f"❌ ELF не найден: {elf}. Сначала соберите: vortex ev3 build {raw_name}"

    ev3duder = shutil.which("ev3duder")
    if not ev3duder:
        return (
            "❌ ev3duder не установлен.\n"
            "Соберите https://github.com/c4ev3/ev3duder (make && sudo make install)\n"
            "или добавьте бинарник в PATH."
        )

    remote_dir = _remote_dir(args)
    rbf, rbf_msg = _create_rbf(proj, name, remote_dir)
    if rbf is None:
        return f"❌ Не удалось создать RBF-лаунчер:\n{rbf_msg}"

    selector = _connection_args(args)
    remote_elf, remote_rbf = _remote_paths(name, remote_dir)
    steps: list[str] = []

    for label, local, remote in (
        ("ELF", elf, remote_elf),
        ("RBF", rbf, remote_rbf),
    ):
        try:
            res = _run([ev3duder, *selector, "up", str(local), remote], cwd=proj, timeout=120)
        except Exception as exc:
            return "\n".join(steps + [f"❌ Ошибка заливки {label}: {exc}"])
        if res.returncode != 0:
            return "\n".join(
                steps
                + [f"❌ Ошибка заливки {label} ({' '.join(selector)}):\n{_tail(res.stderr or res.stdout)}"]
            )
        steps.append(f"✅ {label}: {local.name} → {remote}")

    if "--run" in args:
        try:
            res = _run([ev3duder, *selector, "run", remote_rbf], cwd=proj, timeout=60)
        except Exception as exc:
            return "\n".join(steps + [f"❌ Ошибка запуска: {exc}"])
        if res.returncode != 0:
            return "\n".join(steps + [f"❌ Ошибка запуска:\n{_tail(res.stderr or res.stdout)}"])
        steps.append(f"▶️  Запущен на роботе: {remote_rbf}")

    steps.append("Готово. Запуск вручную: vortex ev3 run " + name)
    return "\n".join(steps)


def _cmd_run(args: list[str]) -> str:
    if not args:
        return (
            "Использование: vortex ev3 run <имя_проекта> "
            "[--usb | --tcp[=IP] | --serial[=DEV]] [--remote-dir=ПУТЬ]"
        )
    raw_name = args[0].strip()
    try:
        _, name = _safe_project(raw_name)
    except ValueError as exc:
        return f"❌ {exc}"
    ev3duder = shutil.which("ev3duder")
    if not ev3duder:
        return "❌ ev3duder не установлен (см. vortex ev3 setup)."
    remote_dir = _remote_dir(args)
    _, remote_rbf = _remote_paths(name, remote_dir)
    selector = _connection_args(args)
    try:
        res = _run([ev3duder, *selector, "run", remote_rbf], timeout=60)
    except Exception as exc:
        return f"❌ Ошибка запуска: {exc}"
    if res.returncode != 0:
        return f"❌ Ошибка запуска ({' '.join(selector)}):\n{_tail(res.stderr or res.stdout)}"
    return f"▶️  Запущен на роботе: {remote_rbf}"


def _cmd_list(args: list[str]) -> str:
    base = get_plugin_workspace().resolve()
    if args:
        try:
            base = _safe_project(args[0])[0]
        except ValueError as exc:
            return f"❌ {exc}"
    rows: list[str] = []
    candidates = [base] if base.is_dir() else []
    if base.is_dir():
        candidates += sorted(child for child in base.iterdir() if child.is_dir())
    for proj in candidates:
        if not (proj / "main.cpp").is_file():
            continue
        name = proj.name
        elf = proj / "build" / f"{name}.elf"
        rbf = proj / "build" / f"{name}.rbf"
        elf_s = f"{elf.stat().st_size} Б" if elf.is_file() else "—"
        rbf_s = f"{rbf.stat().st_size} Б" if rbf.is_file() else "—"
        rows.append(f"  {name:<24} ELF: {elf_s:<12} RBF: {rbf_s}")
    if not rows:
        return f"EV3-проекты не найдены в {base}."
    return "EV3-проекты:\n" + "\n".join(rows)


def _cmd_clean(args: list[str]) -> str:
    if not args:
        return "Использование: vortex ev3 clean <имя_проекта>"
    try:
        proj, _ = _safe_project(args[0])
    except ValueError as exc:
        return f"❌ {exc}"
    build_dir = proj / "build"
    if not build_dir.is_dir():
        return f"Нечего удалять: {build_dir} не существует."
    shutil.rmtree(build_dir)
    return f"🧹 Удалено: {build_dir}"


def _cmd_setup(args: list[str]) -> str:
    """Диагностика и однокомандная настройка плагина."""
    get_root_plugin_manager().set_enabled("ev3_cpp", True)
    lines = ["✅ Плагин ev3_cpp включён."]
    ok_all = True

    cxx, cxx_note = _find_cxx()
    if cxx:
        lines.append(f"✅ ARM compiler: {cxx}{cxx_note}")
    else:
        ok_all = False
        lines.append(
            "❌ ARM compiler не найден (нужен soft-float arm-linux-gnueabi).\n"
            "   Debian/Ubuntu: sudo apt install g++-arm-linux-gnueabi\n"
            "   c4ev3 (рекомендуется): https://github.com/c4ev3/C4EV3.Toolchain/releases\n"
            "   Либо: export EV3_CXX=/путь/к/arm-linux-gnueabi-g++"
        )

    include_dir, lib_dir, hints = _find_ev3_api()
    if include_dir and lib_dir:
        lines.append(f"✅ EV3-API: include={include_dir}, lib={lib_dir}")
    else:
        pc_flags = _pkg_config_flags()
        if pc_flags:
            lines.append(f"✅ EV3-API через pkg-config: {' '.join(pc_flags)}")
        else:
            ok_all = False
            lines.append(
                "❌ EV3-API не найден (ev3.h + libev3api.a).\n"
                "   git clone https://github.com/c4ev3/EV3-API && cd EV3-API && make\n"
                "   export EV3_API_ROOT=$PWD"
            )
            lines.extend(f"   {h}" for h in hints)

    ev3duder = shutil.which("ev3duder")
    if ev3duder:
        lines.append(f"✅ ev3duder: {ev3duder}")
    else:
        ok_all = False
        lines.append(
            "❌ ev3duder не найден.\n"
            "   git clone --recursive https://github.com/c4ev3/ev3duder && cd ev3duder && make\n"
            "   sudo make install (Linux, нужен libudev-dev)"
        )

    selector = _connection_args(args)
    lines.append(f"🔌 Транспорт по умолчанию: {' '.join(selector)}")
    lines.append(
        "   USB: --usb | Wi-Fi: EV3_IP=192.168.1.100 или --tcp=IP | "
        "serial: EV3_SERIAL=/dev/rfcomm0"
    )
    lines.append(f"📁 Удалённый каталог: {_remote_dir(args)} (EV3_REMOTE_DIR или --remote-dir=...)")

    projects = _cmd_list([])
    lines.append("")
    lines.append(projects)

    lines.append("")
    if ok_all:
        lines.append("✅ Всё готово. Быстрый старт:")
    else:
        lines.append("⚠️  Установите недостающие компоненты. Быстрый старт после установки:")
    lines.append("  vortex ev3 new robot")
    lines.append("  vortex ev3 build robot")
    lines.append("  export EV3_IP=192.168.1.100   # или подключите USB")
    lines.append("  vortex ev3 deploy robot --run")
    return "\n".join(lines)


class EV3CppPlugin(VortexPlugin):
    """Плагин сборки C++ под LEGO EV3 (EV3-API → ELF/.rbf → ev3duder)."""

    name = "ev3_cpp"
    description = "Сборка и развёртывание C++ под LEGO EV3 (EV3-API/c4ev3, .elf/.rbf, ev3duder)"
    version = "1.2.0"
    enabled = True

    commands = {
        "ev3.new": _cmd_new,
        "ev3.build": _cmd_build,
        "ev3.deploy": _cmd_deploy,
        "ev3.run": _cmd_run,
        "ev3.list": _cmd_list,
        "ev3.clean": _cmd_clean,
        "ev3.setup": _cmd_setup,
    }

    hooks = {
        "on_prompt": _on_prompt,
    }

    def setup(self, config: dict) -> None:
        self.config = dict(config or {})


plugin = EV3CppPlugin()
