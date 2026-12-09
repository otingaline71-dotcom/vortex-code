"""Hardware analysis for the VortexCode AI Model Center.

The analyzer probes the real machine (CPU, RAM, GPUs, VRAM, CUDA/Vulkan/ROCm,
disk space, OS and architecture) without requiring heavy optional packages.
``psutil`` and ``torch`` are used when present; otherwise Linux procfs,
Windows CIM/PowerShell and macOS ``sysctl`` fallbacks are used.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

GIB = 1024**3


@dataclass
class GpuInfo:
    index: int = 0
    name: str = ""
    vendor: str = ""
    vram_total_gb: float = 0.0
    vram_free_gb: float = 0.0
    driver: str = ""
    compute: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HardwareProfile:
    os_label: str = ""
    os_version: str = ""
    architecture: str = ""
    cpu_model: str = ""
    cpu_cores: int = 0
    cpu_threads: int = 0
    cpu_frequency_mhz: float = 0.0
    ram_total_gb: float = 0.0
    ram_available_gb: float = 0.0
    swap_total_gb: float = 0.0
    disk_total_gb: float = 0.0
    disk_free_gb: float = 0.0
    models_dir_free_gb: float = 0.0
    gpus: list[GpuInfo] = field(default_factory=list)
    cuda_available: bool = False
    cuda_version: str = ""
    vulkan_available: bool = False
    vulkan_version: str = ""
    rocm_available: bool = False
    rocm_version: str = ""
    metal_available: bool = False
    unified_memory: bool = False
    gpu_total_vram_gb: float = 0.0
    gpu_free_vram_gb: float = 0.0
    detected_at: float = 0.0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["gpus"] = [gpu.to_dict() for gpu in self.gpus]
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HardwareProfile":
        data = dict(raw or {})
        gpus = [GpuInfo(**g) for g in data.pop("gpus", []) if isinstance(g, dict)]
        notes = list(data.pop("notes", []) or [])
        profile = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        profile.gpus = gpus
        profile.notes = notes
        return profile

    @property
    def primary_gpu(self) -> GpuInfo | None:
        for gpu in self.gpus:
            if gpu.vram_total_gb > 0:
                return gpu
        return self.gpus[0] if self.gpus else None

    @property
    def effective_ram_gb(self) -> float:
        return self.ram_total_gb if self.ram_total_gb > 0 else self.ram_available_gb

    @property
    def effective_vram_gb(self) -> float:
        return self.gpu_total_vram_gb

    def topology_label(self) -> str:
        if self.gpu_total_vram_gb > 0:
            gpu = self.primary_gpu
            return f"{gpu.name if gpu else 'GPU'} · {self.gpu_total_vram_gb:.1f} GB VRAM"
        if self.metal_available:
            return "Apple Metal (unified memory)"
        return "CPU-only inference"


def _run(command: list[str], timeout: float = 6.0, env: dict[str, str] | None = None) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    output = (result.stdout or "") + ("\n" + result.stderr if result.returncode != 0 else "")
    return output.strip()


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _linux_os_label() -> tuple[str, str]:
    pretty = ""
    version = ""
    for path in (Path("/etc/os-release"), Path("/usr/lib/os-release")):
        text = _read_text(path)
        if not text:
            continue
        values: dict[str, str] = {}
        for line in text.splitlines():
            if "=" in line:
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip().strip('"')
        pretty = values.get("PRETTY_NAME") or values.get("NAME", "")
        version = values.get("VERSION_ID", "")
        if pretty:
            break
    if not pretty:
        pretty = platform.platform()
    return pretty, version


def _os_info() -> tuple[str, str]:
    if sys.platform.startswith("linux"):
        label, version = _linux_os_label()
        return label, version or platform.release()
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]}", platform.release()
    if os.name == "nt":
        label = platform.system()
        version = platform.version()
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
            ) as key:
                product = winreg.QueryValueEx(key, "ProductName")[0]
                build = winreg.QueryValueEx(key, "CurrentBuild")[0]
                label = f"{product} (build {build})"
        except Exception:
            pass
        return label, version
    return platform.platform(), platform.release()


def _cpu_info() -> tuple[str, int, int, float]:
    model = platform.processor() or ""
    cores = os.cpu_count() or 0
    threads = cores
    freq = 0.0
    if sys.platform.startswith("linux"):
        text = _read_text(Path("/proc/cpuinfo"))
        if text:
            models = []
            core_ids: set[tuple[str, str]] = set()
            physical_ids: set[str] = set()
            current_physical = "0"
            for line in text.splitlines():
                key, _, value = line.partition(":")
                key = key.strip().lower()
                value = value.strip()
                if key == "model name" and value and value not in models:
                    models.append(value)
                elif key == "physical id":
                    current_physical = value
                    physical_ids.add(value)
                elif key == "core id":
                    core_ids.add((current_physical, value))
                elif key == "cpu mhz" and not freq:
                    try:
                        freq = float(value)
                    except ValueError:
                        pass
            if models:
                model = models[0]
            if core_ids:
                cores = len(core_ids)
            elif physical_ids:
                cores = max(1, threads // max(1, len(physical_ids)) * len(physical_ids))
    elif sys.platform == "darwin":
        model = _first_line(_run(["sysctl", "-n", "machdep.cpu.brand_string"])) or model
        try:
            cores = int(_run(["sysctl", "-n", "hw.physicalcpu"]) or cores)
            threads = int(_run(["sysctl", "-n", "hw.logicalcpu"]) or threads)
        except ValueError:
            pass
    elif os.name == "nt":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                model = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip() or model
        except Exception:
            pass
    return model or f"{platform.machine()} CPU", max(1, cores), max(1, threads), freq


def _memory_info() -> tuple[float, float, float]:
    total = available = swap = 0.0
    try:
        import psutil  # type: ignore[import-not-found]

        mem = psutil.virtual_memory()
        total = mem.total / GIB
        available = mem.available / GIB
        swap = psutil.swap_memory().total / GIB
        return total, available, swap
    except Exception:
        pass
    if sys.platform.startswith("linux"):
        text = _read_text(Path("/proc/meminfo"))
        values: dict[str, float] = {}
        for line in text.splitlines():
            match = re.match(r"^(\w+):\s+(\d+)", line)
            if match:
                values[match.group(1)] = float(match.group(2)) / 1024**2
        total = values.get("MemTotal", 0.0)
        available = values.get("MemAvailable", values.get("MemFree", 0.0))
        swap = values.get("SwapTotal", 0.0)
    elif sys.platform == "darwin":
        try:
            total = int(_run(["sysctl", "-n", "hw.memsize"]) or 0) / GIB
        except ValueError:
            total = 0.0
        try:
            available = total * 0.4
        except Exception:
            available = 0.0
    elif os.name == "nt":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
                total = status.ullTotalPhys / GIB
                available = status.ullAvailPhys / GIB
        except Exception:
            pass
    return total, available, swap


def _nvidia_gpus() -> list[GpuInfo]:
    if not shutil.which("nvidia-smi"):
        return []
    output = _run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,memory.total,memory.free,driver_version,compute_cap",
            "--format=csv,noheader,nounits",
        ],
        timeout=10.0,
    )
    gpus: list[GpuInfo] = []
    for line in output.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            index = int(parts[0])
            total_mb = float(parts[2])
            free_mb = float(parts[3])
        except ValueError:
            continue
        gpus.append(
            GpuInfo(
                index=index,
                name=parts[1],
                vendor="NVIDIA",
                vram_total_gb=round(total_mb / 1024, 2),
                vram_free_gb=round(free_mb / 1024, 2),
                driver=parts[4],
                compute=parts[5] if len(parts) > 5 else "",
            )
        )
    return gpus


def _other_gpus() -> list[GpuInfo]:
    gpus: list[GpuInfo] = []
    if sys.platform.startswith("linux") and shutil.which("lspci"):
        output = _run(["lspci"], timeout=5.0)
        for line in output.splitlines():
            low = line.lower()
            if "vga compatible controller" in low or "3d controller" in low or "display controller" in low:
                name = line.split(":", 2)[-1].strip()
                vendor = "AMD" if ("amd" in low or "ati" in low) else "Intel" if "intel" in low else "Unknown"
                if "nvidia" in low and not any(g.vendor == "NVIDIA" for g in gpus):
                    vendor = "NVIDIA"
                gpus.append(GpuInfo(index=len(gpus), name=name, vendor=vendor))
    elif sys.platform == "darwin":
        output = _run(["system_profiler", "SPDisplaysDataType"], timeout=12.0)
        if output:
            name = _first_line(_run(["system_profiler", "SPDisplaysDataType", "-detailLevel", "mini"], timeout=10.0))
            for line in output.splitlines():
                if "Chipset Model" in line:
                    name = line.split(":", 1)[-1].strip()
                if "VRAM" in line and "Total" in line:
                    pass
            gpus.append(GpuInfo(index=0, name=name or "Apple GPU", vendor="Apple"))
    return gpus


def _cuda_info(gpus: list[GpuInfo]) -> tuple[bool, str]:
    nvcc = shutil.which("nvcc")
    if nvcc:
        out = _run([nvcc, "--version"], timeout=8.0)
        match = re.search(r"release\s+([\d.]+)", out)
        if match:
            return True, match.group(1)
    if shutil.which("nvidia-smi"):
        out = _run(["nvidia-smi"], timeout=8.0)
        match = re.search(r"CUDA Version:\s*([\d.]+)", out)
        if match:
            return True, match.group(1)
        return bool(gpus), ""
    return bool(gpus), ""


def _vulkan_info() -> tuple[bool, str]:
    exe = shutil.which("vulkaninfo")
    if exe:
        out = _run([exe, "--summary"], timeout=10.0) or _run([exe], timeout=10.0)
        if out and "ERROR" not in out.upper()[:400]:
            match = re.search(r"Vulkan Instance Version:\s*([\d.]+)", out)
            return True, match.group(1) if match else ""
    for path in (
        Path("/usr/share/vulkan/icd.d"),
        Path("/etc/vulkan/icd.d"),
    ):
        if path.is_dir() and any(path.glob("*.json")):
            return True, ""
    return False, ""


def _rocm_info() -> tuple[bool, str]:
    exe = shutil.which("rocminfo")
    if exe:
        out = _run([exe], timeout=10.0)
        if "Agent" in out and "Name:" in out:
            version = _first_line(_run([shutil.which("hipcc") or "hipcc", "--version"], timeout=8.0))
            return True, version
    rocm_path = Path("/opt/rocm")
    if rocm_path.exists():
        version = ""
        version_file = rocm_path / ".info" / "version"
        if version_file.exists():
            version = _read_text(version_file).strip()
        return True, version
    return False, ""


def _is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}


def analyze_hardware(models_dir: Path | None = None) -> HardwareProfile:
    """Probe the current machine and return a complete hardware profile."""

    os_label, os_version = _os_info()
    cpu_model, cores, threads, freq = _cpu_info()
    ram_total, ram_available, swap_total = _memory_info()
    gpus = _nvidia_gpus()
    if not gpus:
        gpus = _other_gpus()
    cuda_ok, cuda_version = _cuda_info(gpus)
    vulkan_ok, vulkan_version = _vulkan_info()
    rocm_ok, rocm_version = _rocm_info()
    metal = _is_apple_silicon()
    root = Path(models_dir) if models_dir else Path.home()
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        try:
            usage = shutil.disk_usage(Path.home())
        except OSError:
            usage = None
    notes: list[str] = []
    if not gpus:
        notes.append("GPU не обнаружен: локальные модели будут работать на CPU.")
        if cuda_ok:
            notes.append("CUDA toolkit установлен, но NVIDIA GPU не найден — CUDA-инференс недоступен.")
    if metal:
        notes.append("Apple Silicon: память общая для CPU/GPU, VRAM = доступная RAM.")
    profile = HardwareProfile(
        os_label=os_label,
        os_version=os_version,
        architecture=platform.machine(),
        cpu_model=cpu_model,
        cpu_cores=cores,
        cpu_threads=threads,
        cpu_frequency_mhz=freq,
        ram_total_gb=round(ram_total, 2),
        ram_available_gb=round(ram_available, 2),
        swap_total_gb=round(swap_total, 2),
        disk_total_gb=round(usage.total / GIB, 1) if usage else 0.0,
        disk_free_gb=round(usage.free / GIB, 1) if usage else 0.0,
        models_dir_free_gb=round(usage.free / GIB, 1) if usage else 0.0,
        gpus=gpus,
        cuda_available=cuda_ok,
        cuda_version=cuda_version,
        vulkan_available=vulkan_ok,
        vulkan_version=vulkan_version,
        rocm_available=rocm_ok,
        rocm_version=rocm_version,
        metal_available=metal,
        unified_memory=metal,
        gpu_total_vram_gb=round(sum(g.vram_total_gb for g in gpus), 2),
        gpu_free_vram_gb=round(sum(g.vram_free_gb for g in gpus), 2),
        detected_at=time.time(),
        notes=notes,
    )
    if metal:
        profile.gpu_total_vram_gb = round(min(profile.ram_total_gb * 0.7, profile.ram_available_gb), 2)
        profile.gpu_free_vram_gb = profile.gpu_total_vram_gb
        if not profile.gpus:
            profile.gpus = [GpuInfo(index=0, name="Apple Silicon GPU", vendor="Apple", vram_total_gb=profile.gpu_total_vram_gb, vram_free_gb=profile.gpu_free_vram_gb)]
    return profile


class HardwareAnalyzer:
    """Cached hardware analyzer with explicit refresh."""

    def __init__(self, models_dir: Path | None = None, cache_seconds: float = 60.0) -> None:
        self.models_dir = models_dir
        self.cache_seconds = max(0.0, cache_seconds)
        self._profile: HardwareProfile | None = None
        self._at = 0.0

    def get(self, refresh: bool = False) -> HardwareProfile:
        now = time.time()
        if not refresh and self._profile is not None and (now - self._at) < self.cache_seconds:
            return self._profile
        self._profile = analyze_hardware(models_dir=self.models_dir)
        self._at = now
        return self._profile

    def to_json(self, refresh: bool = False) -> dict[str, Any]:
        return self.get(refresh=refresh).to_dict()

    def save(self, path: Path) -> None:
        profile = self.get()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(profile.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
