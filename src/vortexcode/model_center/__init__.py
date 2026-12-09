"""VortexCode AI Model Center.

Unified control plane for local GGUF models, free cloud APIs, Google Colab
autopilot sessions and user Jupyter notebooks.
"""

from .center import AIModelCenter, get_center, reset_center_for_tests
from .catalog import LOCAL_MODEL_CATALOG, LocalModelSpec, ModelVariant, get_model
from .downloader import DownloadManager, DownloadTask
from .hardware import HardwareAnalyzer, HardwareProfile, analyze_hardware
from .providers import AIModelProvider, APIKeyManager, CloudProviderManager
from .registry import ModelRegistry, RegisteredModel
from .settings import CenterSettings, SettingsStore

__all__ = [
    "AIModelCenter",
    "AIModelProvider",
    "APIKeyManager",
    "CenterSettings",
    "CloudProviderManager",
    "DownloadManager",
    "DownloadTask",
    "HardwareAnalyzer",
    "HardwareProfile",
    "LOCAL_MODEL_CATALOG",
    "LocalModelSpec",
    "ModelRegistry",
    "ModelVariant",
    "RegisteredModel",
    "SettingsStore",
    "analyze_hardware",
    "get_center",
    "get_model",
    "reset_center_for_tests",
]
