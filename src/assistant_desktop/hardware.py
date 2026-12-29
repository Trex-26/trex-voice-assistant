"""Hardware detection and conservative local-model fit estimator."""

from __future__ import annotations

import ctypes
import platform
import re
import subprocess
import sys
from dataclasses import dataclass

_PARAM_BILLIONS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b\b", re.IGNORECASE)
_E_PARAM_RE = re.compile(r"\be(\d+(?:\.\d+)?)b\b", re.IGNORECASE)


@dataclass(frozen=True)
class HardwareProfile:
    os_name: str
    ram_gb: float
    vram_gb: float
    gpu_name: str = "Unknown"


def _detect_windows_ram_gb() -> float:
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
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return round(status.ullTotalPhys / (1024**3), 1)
    return 8.0


def _detect_windows_gpu() -> tuple[str, float]:
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return "Unknown", 0.0
        import json

        data = json.loads(proc.stdout.strip())
        entries = data if isinstance(data, list) else [data]
        best_name = "Unknown"
        best_bytes = 0
        for item in entries:
            ram_val = int(item.get("AdapterRAM") or 0)
            if ram_val > best_bytes:
                best_bytes = ram_val
                best_name = str(item.get("Name") or "Unknown")
        # Note: WMI AdapterRAM caps at ~4 GiB for >4 GB GPUs on some drivers, which is accurate for <=4 GB.
        return best_name, round(best_bytes / (1024**3), 1)
    except Exception:
        return "Unknown", 0.0


def detect_hardware() -> HardwareProfile:
    """Detect OS, total system RAM, and primary GPU VRAM (fast, cached by callers)."""
    os_name = f"{platform.system()} {platform.release()}"
    if sys.platform == "win32":
        winver = sys.getwindowsversion()
        if winver.major == 10 and winver.build >= 22000:
            os_name = f"Windows 11 (build {winver.build})"
        ram_gb = _detect_windows_ram_gb()
        gpu_name, vram_gb = _detect_windows_gpu()
        return HardwareProfile(os_name=os_name, ram_gb=ram_gb, vram_gb=vram_gb, gpu_name=gpu_name)
    return HardwareProfile(os_name=os_name, ram_gb=16.0, vram_gb=0.0, gpu_name="CPU")


def estimate_local_gb(
    *,
    model_name: str = "",
    param_size_str: str = "",
    file_size_bytes: int | None = None,
    context_overhead_gb: float = 1.0,
) -> float | None:
    """Estimate practical RAM/VRAM footprint at 8K context."""
    if file_size_bytes and file_size_bytes > 0:
        return round(file_size_bytes / (1024**3) + context_overhead_gb, 1)

    for source in (param_size_str, model_name):
        e_match = _E_PARAM_RE.search(source)
        if e_match:
            # Effective-parameter PLE models like Gemma 4 E4B use ~8B stored weights (~5.4 GB Q4).
            effective_b = float(e_match.group(1))
            if effective_b <= 2.5:
                return round(2.5 + context_overhead_gb, 1)
            return round(5.4 + context_overhead_gb, 1)
        m = _PARAM_BILLIONS_RE.search(source)
        if m:
            billions = float(m.group(1))
            return round(billions * 0.72 + context_overhead_gb, 1)
    return None


def assess_model_fit(
    *,
    is_local: bool,
    hardware: HardwareProfile,
    model_name: str = "",
    param_size_str: str = "",
    file_size_bytes: int | None = None,
    target_device: str = "desktop",
    phone_ram_gb: float = 8.0,
) -> tuple[bool, str, str]:
    """Return (fits, short_badge, explanation)."""
    if not is_local:
        return True, "Fits (Cloud)", "Runs remotely on the cloud provider."

    est_gb = estimate_local_gb(
        model_name=model_name,
        param_size_str=param_size_str,
        file_size_bytes=file_size_bytes,
    )
    if target_device == "phone":
        if est_gb is None:
            return True, "Fits (Phone)", f"Curated for {phone_ram_gb:.0f} GB Android phone."
        usable_phone = phone_ram_gb - 3.0  # Reserve ~3 GB for Android OS & apps
        if est_gb <= usable_phone:
            return True, f"Fits phone (~{est_gb:.1f} GB)", f"Estimated ~{est_gb:.1f} GB fits {phone_ram_gb:.0f} GB phone RAM."
        return False, f"Too large (~{est_gb:.1f} GB)", f"Estimated ~{est_gb:.1f} GB exceeds usable {usable_phone:.1f} GB on {phone_ram_gb:.0f} GB phone."

    if est_gb is None:
        return True, "Fit unknown", "Could not determine local size; run Test to verify."

    # Reserve ~3.5 GB for Windows OS + browser + PySide6 UI.
    usable_ram = max(2.0, hardware.ram_gb - 3.5)
    if hardware.vram_gb > 0 and est_gb <= hardware.vram_gb - 0.3:
        return True, f"Fits GPU (~{est_gb:.1f} GB)", f"Fits inside {hardware.vram_gb:.1f} GB VRAM."
    if est_gb <= usable_ram:
        return (
            True,
            f"Fits RAM offload (~{est_gb:.1f} GB)",
            f"Larger than {hardware.vram_gb:.1f} GB VRAM; will partially offload into {hardware.ram_gb:.1f} GB RAM (slower).",
        )
    return (
        False,
        f"Too large (~{est_gb:.1f} GB)",
        f"Estimated ~{est_gb:.1f} GB exceeds usable {usable_ram:.1f} GB RAM on this device.",
    )
