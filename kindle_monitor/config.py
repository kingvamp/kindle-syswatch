# 服务与仪表盘配置加载模块；读取 config.toml 并提供校验后的 Settings 对象，供 server.py 与 render.py 使用。
from __future__ import annotations

import socket
import shutil
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from .i18n import normalize_language


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SUPPORTED_AI_MONITORS: tuple[str, ...] = ("codex", "antigravity")


def default_ryzen_master_cli() -> Path:
    """返回 AMD Ryzen Master CLI 的默认安装路径。"""
    sdk_root = Path(r"C:\Program Files\AMD\RyzenMasterSDK")
    return sdk_root / "AMDRyzenMasterCLI" / "bin-prebuilt" / "AMDRyzenMasterCLI.exe"


def default_codex_binary() -> Path:
    """返回 Codex CLI 可执行文件的默认探测路径。"""
    discovered = shutil.which("codex.exe") or shutil.which("codex")
    if discovered:
        return Path(discovered).resolve()
    return PROJECT_ROOT.parent / "work" / "codex.exe"


def default_agy_binary() -> Path:
    """返回 Antigravity CLI (agy) 可执行文件的默认探测路径。"""
    discovered = shutil.which("agy.exe") or shutil.which("agy")
    if discovered:
        return Path(discovered).resolve()
    return Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"


def normalize_ai_monitor(monitor: str) -> str:
    """规范化并校验 AI 配额监控来源配置，非法值直接报错。"""
    if not isinstance(monitor, str):
        supported = ", ".join(SUPPORTED_AI_MONITORS)
        raise ValueError(f"dashboard.ai_monitor must be a string in ({supported}), got {monitor!r}")
    normalized = monitor.strip().lower()
    if normalized not in SUPPORTED_AI_MONITORS:
        supported = ", ".join(SUPPORTED_AI_MONITORS)
        raise ValueError(f"dashboard.ai_monitor must be one of ({supported}), got {monitor!r}")
    return normalized


def _resolve_path(raw_path: str) -> Path:
    """将配置中的相对或绝对路径规范化为绝对 Path 对象。"""
    configured = Path(raw_path)
    return configured if configured.is_absolute() else (PROJECT_ROOT / configured).resolve()


@dataclass(frozen=True)
class Settings:
    bind_host: str = "127.0.0.1"
    port: int = 8765
    auth_token: str = ""
    sample_interval_seconds: float = 2.0
    codex_interval_seconds: float = 60.0
    antigravity_interval_seconds: float = 120.0
    amd_sample_interval_seconds: float = 10.0
    language: str = "en"
    ai_monitor: str = "codex"
    machine_name: str = socket.gethostname().upper()
    screen_width: int = 1072
    screen_height: int = 1448
    cpu_name: str = "INTEL CORE I5-12490F"
    cpu_code: str = "A0"
    gpu_name: str = "AMD RADEON RX 6600 XT"
    gpu_code: str = "B1"
    sensor_bridge: Path = PROJECT_ROOT / "vendor" / "librehardwaremonitor" / "KindleMonitor.SensorBridge.exe"
    ryzen_master_cli: Path = default_ryzen_master_cli()
    codex_binary: Path = default_codex_binary()
    agy_binary: Path = default_agy_binary()
    mono_font: Path = Path("C:/Windows/Fonts/consola.ttf")
    mono_bold_font: Path = Path("C:/Windows/Fonts/consolab.ttf")
    cjk_font: Path = Path("C:/Windows/Fonts/msyh.ttc")
    cjk_bold_font: Path = Path("C:/Windows/Fonts/msyhbd.ttc")
    runtime_dir: Path = PROJECT_ROOT / "runtime"


def load_settings(path: Path | None = None) -> Settings:
    """加载并校验 config.toml 配置，缺失文件时返回默认设置。"""
    settings = Settings()
    config_path = path or PROJECT_ROOT / "config.toml"
    if not config_path.exists():
        return settings

    with config_path.open("rb") as config_file:
        raw = tomllib.load(config_file)

    server = raw.get("server", {})
    dashboard = raw.get("dashboard", {})
    paths = raw.get("paths", {})

    updates: dict[str, object] = {}
    mapping = {
        "bind_host": server.get("bind_host"),
        "port": server.get("port"),
        "auth_token": server.get("auth_token"),
        "sample_interval_seconds": server.get("sample_interval_seconds"),
        "codex_interval_seconds": server.get("codex_interval_seconds"),
        "antigravity_interval_seconds": server.get("antigravity_interval_seconds"),
        "amd_sample_interval_seconds": server.get("amd_sample_interval_seconds"),
        "language": dashboard.get("language"),
        "ai_monitor": dashboard.get("ai_monitor"),
        "machine_name": dashboard.get("machine_name"),
        "cpu_name": dashboard.get("cpu_name"),
        "cpu_code": dashboard.get("cpu_code"),
        "gpu_name": dashboard.get("gpu_name"),
        "gpu_code": dashboard.get("gpu_code"),
    }
    for key, value in mapping.items():
        if value is None:
            continue
        updates[key] = value

    for path_key in (
        "sensor_bridge",
        "codex_binary",
        "agy_binary",
        "ryzen_master_cli",
        "mono_font",
        "mono_bold_font",
        "cjk_font",
        "cjk_bold_font",
    ):
        if paths.get(path_key):
            updates[path_key] = _resolve_path(paths[path_key])

    result = replace(settings, **updates)
    normalized_language = normalize_language(result.language)
    normalized_ai_monitor = normalize_ai_monitor(result.ai_monitor)
    if normalized_language != result.language or normalized_ai_monitor != result.ai_monitor:
        result = replace(result, language=normalized_language, ai_monitor=normalized_ai_monitor)

    if not 1 <= int(result.port) <= 65535:
        raise ValueError("server.port must be between 1 and 65535")
    if result.bind_host != "127.0.0.1" and len(result.auth_token) < 24:
        raise ValueError("a token of at least 24 characters is required for network access")
    if float(result.sample_interval_seconds) < 1:
        raise ValueError("sample interval must be at least one second")
    if float(result.antigravity_interval_seconds) < 30:
        raise ValueError("antigravity_interval_seconds must be at least 30 seconds")
    if float(result.amd_sample_interval_seconds) < 5:
        raise ValueError("AMD sample interval must be at least five seconds")

    # 启动时提前校验必需字体是否存在，避免渲染阶段静默降级或出现乱码。
    required_fonts: list[tuple[str, Path]] = [
        ("paths.mono_font", result.mono_font),
        ("paths.mono_bold_font", result.mono_bold_font),
    ]
    if result.language == "zh":
        required_fonts.extend(
            [
                ("paths.cjk_font", result.cjk_font),
                ("paths.cjk_bold_font", result.cjk_bold_font),
            ]
        )
    for config_key, font_path in required_fonts:
        if not font_path.is_file():
            raise FileNotFoundError(f"{config_key} not found: {font_path}")

    return result
