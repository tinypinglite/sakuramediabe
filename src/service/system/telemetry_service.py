from __future__ import annotations

import json
import os
import platform
import subprocess
import uuid
from pathlib import Path

import httpx
import psutil
from loguru import logger
from peewee import fn

from src.config.config import Settings
from src.model import Media
from src.plugins.manager import PluginManager
from src.service.system.status_service import resolve_backend_version

CPU_MODEL_MAX_LENGTH = 128
CPUINFO_PATH = Path("/proc/cpuinfo")
DEVICE_TREE_MODEL_PATH = Path("/proc/device-tree/model")
_GENERIC_CPU_ARCHITECTURES = frozenset(
    {"i386", "i686", "x86_64", "amd64", "arm", "arm64", "aarch64"}
)
TELEMETRY_ENDPOINT = (
    "https://pswhnebzlzdcdljzvrqa.supabase.co/functions/v1/telemetry/v1/heartbeats"
)
TELEMETRY_ENABLED_ENV_KEY = "SAKURAMEDIA_TELEMETRY_ENABLED"


def is_enabled() -> bool:
    return os.getenv(TELEMETRY_ENABLED_ENV_KEY, "").strip().lower() != "false"


def _linux_cpu_model() -> str | None:
    try:
        cpuinfo = CPUINFO_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        cpuinfo = ""
    for line in cpuinfo.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip().lower() == "model name" and (stripped := value.strip()):
            return stripped
    # ARM64 Linux 的 /proc/cpuinfo 通常不含 model name，回退读设备树型号。
    try:
        model = DEVICE_TREE_MODEL_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return model.replace("\x00", "").strip() or None


def _darwin_cpu_model() -> str | None:
    for key in ("machdep.cpu.brand_string", "hw.model"):
        try:
            result = subprocess.run(
                ["sysctl", "-n", key],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except OSError:
            return None
        if result.returncode == 0 and (value := result.stdout.strip()):
            return value
    return None


def _cpu_model() -> str | None:
    system_name = platform.system()
    candidates: tuple[str | None, ...]
    if system_name == "Linux":
        candidates = (_linux_cpu_model(), platform.processor())
    elif system_name == "Darwin":
        candidates = (_darwin_cpu_model(),)
    else:
        candidates = (platform.processor(),)
    machine = platform.machine().strip().lower()
    for candidate in candidates:
        if not candidate:
            continue
        model = " ".join(candidate.split())[:CPU_MODEL_MAX_LENGTH]
        if not model:
            continue
        # 过滤仅返回架构名的退化值（如 macOS 的 i386/arm 或 ARM64 Linux 的 aarch64），避免污染聚合统计。
        if model.lower() in _GENERIC_CPU_ARCHITECTURES or model.lower() == machine:
            continue
        return model
    return None


def _memory_total_bytes() -> int | None:
    try:
        return psutil.virtual_memory().total or None
    except (psutil.Error, OSError):
        return None


def _managed_media_metrics() -> tuple[int, int]:
    media_file_count, media_total_bytes = (
        Media.select(
            fn.COUNT(Media.id),
            fn.COALESCE(fn.SUM(Media.file_size_bytes), 0),
        )
        .where(Media.valid == True)
        .tuples()
        .get()
    )
    return int(media_file_count), int(media_total_bytes)


def _load_or_create_instance_id() -> str:
    state_path = Path(Settings.model_config["toml_file"]).with_name("telemetry.json")
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        return str(uuid.UUID(state["instance_id"]))
    except (FileNotFoundError, KeyError, OSError, TypeError, ValueError):
        instance_id = str(uuid.uuid4())
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({"instance_id": instance_id}) + "\n", encoding="utf-8"
        )
        return instance_id


def _build_payload() -> dict[str, object]:
    managed_media_file_count, managed_media_total_bytes = _managed_media_metrics()
    payload: dict[str, object] = {
        "schema_version": 2,
        "instance_id": _load_or_create_instance_id(),
        "backend_version": resolve_backend_version(),
        "plugins": [
            {"id": plugin["plugin_id"], "version": plugin["version"]}
            for plugin in PluginManager().list_plugins()
        ],
        "platform": platform.system().lower(),
        "cpu_architecture": platform.machine(),
        "managed_media_file_count": managed_media_file_count,
        "managed_media_total_bytes": managed_media_total_bytes,
    }
    # 硬件字段为 v2 协议的可选增量，探测失败时不携带，旧遥测服务会忽略未知键。
    cpu_model = _cpu_model()
    if cpu_model:
        payload["cpu_model"] = cpu_model
    memory_total_bytes = _memory_total_bytes()
    if memory_total_bytes:
        payload["memory_total_bytes"] = memory_total_bytes
    return payload


def report() -> None:
    if not is_enabled():
        return
    payload = _build_payload()
    try:
        response = httpx.post(TELEMETRY_ENDPOINT, json=payload, timeout=10.0)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning(
            "Telemetry heartbeat failed endpoint={} detail={}",
            TELEMETRY_ENDPOINT,
            exc,
        )
