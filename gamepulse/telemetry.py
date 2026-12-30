"""Universal live telemetry sampler for CPU, RAM, any GPU (NVIDIA/AMD/Intel/ARM), and processes."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import platform
import shutil
import struct
import subprocess
import threading
import time

if os.name == "nt":
    import winreg
else:  # pragma: no cover
    winreg = None

from .fans import FanTelemetryMonitor
from .network import NetworkMonitor
from .win_api import (
    CREATE_NO_WINDOW,
    IS_WINDOWS,
    get_memory_status,
    get_power_status,
    list_processes,
    sample_cpu_counters,
)

DISPLAY_CLASS_REG = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"

_PDH_FMT_DOUBLE = 0x00000200
_PDH_FMT_LARGE = 0x00000400

_VIRTUAL_GPU_KEYWORDS = (
    "microsoft basic",
    "microsoft remote",
    "mirror",
    "parsec",
    "iddsample",
    "virtual",
    "citrix",
    "teamviewer",
    "spacedesk",
    "vmware",
    "vbox",
    "hyper-v",
)


def _read_cpu_info() -> dict:
    name = "Unknown CPU"
    mhz = 0
    if IS_WINDOWS and winreg is not None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as k:
                try:
                    raw_name = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
                    if raw_name:
                        name = raw_name
                except OSError:
                    pass
                try:
                    mhz = int(winreg.QueryValueEx(k, "~MHz")[0])
                except (OSError, ValueError, TypeError):
                    mhz = 0
        except OSError:
            pass
    if name == "Unknown CPU":
        fallback = platform.processor() or os.environ.get("PROCESSOR_IDENTIFIER") or ""
        if fallback.strip():
            name = fallback.strip()
    return {
        "name": name,
        "base_mhz": mhz,
        "logical_cores": os.cpu_count() or 1,
        "arch": platform.machine() or "unknown",
    }


def classify_gpu_vendor(name: str, provider: str = "") -> str:
    combined = f"{name} {provider}".lower()
    if any(k in combined for k in ("nvidia", "geforce", "quadro", "tesla", "rtx", "gtx")):
        return "nvidia"
    if any(k in combined for k in ("amd", "radeon", "ati ")):
        return "amd"
    if any(k in combined for k in ("intel", "arc", "iris", "uhd")):
        return "intel"
    if any(k in combined for k in ("qualcomm", "adreno")):
        return "qualcomm"
    return "other"


def is_discrete_gpu(name: str, vendor: str) -> bool:
    low = (name or "").lower()
    if vendor == "nvidia":
        return True
    if vendor == "amd":
        return any(k in low for k in (" rx ", "rx ", "r9 ", "r7 ", "r5 ", "pro ", "radeon vii", "firepro", "vega 56", "vega 64", "frontier"))
    if vendor == "intel":
        return "arc" in low
    return False


def _decode_vram_bytes(qw_val: object, ms_val: object) -> int:
    """Safely decode 64-bit qwMemorySize or legacy int/bytes MemorySize from registry."""
    if isinstance(qw_val, int) and qw_val > 0:
        return qw_val
    if isinstance(ms_val, int) and ms_val > 0:
        return ms_val
    if isinstance(ms_val, (bytes, bytearray)):
        if len(ms_val) >= 8:
            val = struct.unpack_from("<Q", ms_val, 0)[0]
            if val > 0:
                return int(val)
        elif len(ms_val) >= 4:
            val = struct.unpack_from("<I", ms_val, 0)[0]
            if val > 0:
                return int(val)
    return 0


def _decode_adapter_name(raw_desc: object, raw_adapter_str: object) -> str:
    if isinstance(raw_desc, str) and raw_desc.strip():
        return raw_desc.strip()
    if isinstance(raw_adapter_str, str) and raw_adapter_str.strip():
        return raw_adapter_str.strip()
    if isinstance(raw_adapter_str, (bytes, bytearray)) and raw_adapter_str:
        try:
            return raw_adapter_str.decode("utf-16-le", errors="ignore").split("\x00", 1)[0].strip()
        except Exception:
            pass
    return ""


def rank_gpus(gpus: list[dict]) -> list[dict]:
    """Sort physical GPUs with discrete high-VRAM adapters first."""
    return sorted(
        gpus,
        key=lambda g: (
            0 if g.get("is_virtual") else 1,
            1 if g.get("is_discrete") else 0,
            float(g.get("vram_total_mb") or 0.0),
        ),
        reverse=True,
    )


def discover_gpus() -> list[dict]:
    """Enumerate display adapters straight from the Windows Display class registry (fast, 64-bit VRAM)."""
    if not IS_WINDOWS or winreg is None:
        return []
    found: list[dict] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DISPLAY_CLASS_REG) as k:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, idx)
                    idx += 1
                except OSError:
                    break
                if len(sub) != 4 or not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(k, sub) as sk:
                        def _gv(val_name: str) -> object:
                            try:
                                return winreg.QueryValueEx(sk, val_name)[0]
                            except OSError:
                                return None

                        name = _decode_adapter_name(_gv("DriverDesc"), _gv("HardwareInformation.AdapterString"))
                        if not name:
                            continue
                        provider = str(_gv("ProviderName") or "").strip()
                        driver_ver = str(_gv("DriverVersion") or "").strip() or None
                        vram_bytes = _decode_vram_bytes(
                            _gv("HardwareInformation.qwMemorySize"),
                            _gv("HardwareInformation.MemorySize"),
                        )
                        vendor = classify_gpu_vendor(name, provider)
                        low_name = name.lower()
                        is_virtual = any(v in low_name for v in _VIRTUAL_GPU_KEYWORDS)
                        discrete = (not is_virtual) and is_discrete_gpu(name, vendor)
                        found.append(
                            {
                                "name": name,
                                "vendor": vendor,
                                "provider": provider,
                                "driver_version": driver_ver,
                                "vram_total_mb": round(vram_bytes / (1024 * 1024), 1) if (vram_bytes > 0 and discrete) else (
                                    round(vram_bytes / (1024 * 1024), 1) if (vram_bytes > 0 and not is_virtual) else None
                                ),
                                "is_discrete": discrete,
                                "is_virtual": is_virtual,
                            }
                        )
                except OSError:
                    continue
    except OSError:
        return []

    ranked = rank_gpus(found)
    non_virtual = [g for g in ranked if not g.get("is_virtual")]
    return non_virtual or ranked


def _find_nvidia_smi() -> str | None:
    path = shutil.which("nvidia-smi")
    if path:
        return path
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    prog_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
    for cand in (
        os.path.join(sys_root, "System32", "nvidia-smi.exe"),
        os.path.join(prog_files, "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe"),
    ):
        if os.path.isfile(cand):
            return cand
    return None


def _parse_float(val: str) -> float | None:
    s = (val or "").strip()
    if not s or s.upper() in ("[N/A]", "N/A", "[NOT SUPPORTED]", "UNKNOWN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_nvidia_csv(line: str) -> dict | None:
    parts = [p.strip() for p in (line or "").strip().split(",")]
    if len(parts) < 13:
        return None
    fan_pct = _parse_float(parts[13]) if len(parts) >= 14 else None
    return {
        "name": parts[0],
        "vendor": "nvidia",
        "is_discrete": True,
        "temp_c": _parse_float(parts[1]),
        "util_pct": _parse_float(parts[2]),
        "mem_util_pct": _parse_float(parts[3]),
        "vram_used_mb": _parse_float(parts[4]),
        "vram_total_mb": _parse_float(parts[5]),
        "vram_shared_mb": None,
        "power_draw_w": _parse_float(parts[6]),
        "power_limit_w": _parse_float(parts[7]),
        "clock_mhz": _parse_float(parts[8]),
        "clock_max_mhz": _parse_float(parts[9]),
        "mem_clock_mhz": _parse_float(parts[10]),
        "mem_clock_max_mhz": _parse_float(parts[11]),
        "pstate": parts[12] or None,
        "fan_pct": fan_pct,
        "source": "nvidia-smi",
    }


def parse_nvidia_csv_multi(output: str) -> dict | None:
    """Parse one or more NVIDIA GPUs and select the primary (highest VRAM, then util)."""
    gpus = [g for ln in (output or "").splitlines() if ln.strip() and (g := parse_nvidia_csv(ln)) is not None]
    if not gpus:
        return None
    gpus.sort(key=lambda g: (float(g.get("vram_total_mb") or 0.0), float(g.get("util_pct") or 0.0)), reverse=True)
    return gpus[0]


def query_nvidia_gpu(smi_path: str | None) -> dict | None:
    if not IS_WINDOWS or not smi_path:
        return None
    query = (
        "name,temperature.gpu,utilization.gpu,utilization.memory,"
        "memory.used,memory.total,power.draw,power.limit,"
        "clocks.current.graphics,clocks.max.graphics,"
        "clocks.current.memory,clocks.max.memory,pstate,fan.speed"
    )
    try:
        out = subprocess.check_output(
            [smi_path, f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            text=True,
            errors="ignore",
            timeout=3,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None
    return parse_nvidia_csv_multi(out)


class _PdhFmtDoubleVal(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _PdhFmtDoubleItemW(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _PdhFmtDoubleVal)]


class _PdhFmtLargeVal(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("largeValue", ctypes.c_int64)]


class _PdhFmtLargeItemW(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _PdhFmtLargeVal)]


class _PdhGpuMonitor:
    """Language-independent Windows PDH monitor for AMD, Intel, Qualcomm, and fallback GPUs."""

    def __init__(self) -> None:
        self._available = False
        self._query = wt.HANDLE()
        self._c_engine = wt.HANDLE()
        self._c_ded = wt.HANDLE()
        self._c_shr = wt.HANDLE()
        self._pdh = None
        if not IS_WINDOWS:
            return
        try:
            pdh = ctypes.windll.pdh
            q = wt.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
                return
            c_eng = wt.HANDLE()
            c_ded = wt.HANDLE()
            c_shr = wt.HANDLE()
            ok_eng = pdh.PdhAddEnglishCounterW(q, r"\GPU Engine(*engtype_3D)\Utilization Percentage", 0, ctypes.byref(c_eng)) == 0
            ok_ded = pdh.PdhAddEnglishCounterW(q, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, ctypes.byref(c_ded)) == 0
            ok_shr = pdh.PdhAddEnglishCounterW(q, r"\GPU Adapter Memory(*)\Shared Usage", 0, ctypes.byref(c_shr)) == 0
            if not (ok_eng or ok_ded or ok_shr):
                pdh.PdhCloseQuery(q)
                return
            self._pdh = pdh
            self._query = q
            self._c_engine = c_eng if ok_eng else wt.HANDLE()
            self._c_ded = c_ded if ok_ded else wt.HANDLE()
            self._c_shr = c_shr if ok_shr else wt.HANDLE()
            pdh.PdhCollectQueryData(q)
            self._available = True
        except Exception:
            self._available = False

    @staticmethod
    def _extract_luid(instance_name: str) -> str:
        s = instance_name or ""
        if "luid_" in s:
            tail = s.split("luid_", 1)[1]
            return tail.split("_phys_", 1)[0]
        return s

    def _read_double_by_luid(self, counter: wt.HANDLE) -> dict[str, float]:
        if not counter or not self._pdh:
            return {}
        buf_sz = wt.DWORD(0)
        count = wt.DWORD(0)
        self._pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(count), None)
        if buf_sz.value == 0:
            return {}
        buf = ctypes.create_string_buffer(buf_sz.value)
        st = self._pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(count), buf)
        if st != 0:
            return {}
        arr = ctypes.cast(buf, ctypes.POINTER(_PdhFmtDoubleItemW))
        totals: dict[str, float] = {}
        for i in range(count.value):
            if arr[i].FmtValue.CStatus in (0, 1):
                luid = self._extract_luid(arr[i].szName)
                totals[luid] = totals.get(luid, 0.0) + max(0.0, float(arr[i].FmtValue.doubleValue))
        return totals

    def _read_large_by_luid(self, counter: wt.HANDLE) -> dict[str, int]:
        if not counter or not self._pdh:
            return {}
        buf_sz = wt.DWORD(0)
        count = wt.DWORD(0)
        self._pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_LARGE, ctypes.byref(buf_sz), ctypes.byref(count), None)
        if buf_sz.value == 0:
            return {}
        buf = ctypes.create_string_buffer(buf_sz.value)
        st = self._pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_LARGE, ctypes.byref(buf_sz), ctypes.byref(count), buf)
        if st != 0:
            return {}
        arr = ctypes.cast(buf, ctypes.POINTER(_PdhFmtLargeItemW))
        totals: dict[str, int] = {}
        for i in range(count.value):
            if arr[i].FmtValue.CStatus in (0, 1):
                luid = self._extract_luid(arr[i].szName)
                totals[luid] = totals.get(luid, 0) + max(0, int(arr[i].FmtValue.largeValue))
        return totals

    def sample(self, primary_gpu: dict | None) -> dict | None:
        if not self._available or not self._pdh:
            return None
        try:
            st = self._pdh.PdhCollectQueryData(self._query)
            if st != 0:
                return None
            engines = self._read_double_by_luid(self._c_engine)
            ded = self._read_large_by_luid(self._c_ded)
            shr = self._read_large_by_luid(self._c_shr)
        except Exception:
            return None

        luids = set(engines) | set(ded) | set(shr)
        if not luids:
            return None
        is_disc = bool(primary_gpu and primary_gpu.get("is_discrete"))
        if is_disc and any(ded.get(l, 0) > 0 for l in luids):
            chosen = max(luids, key=lambda l: (ded.get(l, 0), engines.get(l, 0.0)))
        else:
            chosen = max(luids, key=lambda l: (engines.get(l, 0.0), ded.get(l, 0), shr.get(l, 0)))

        util = min(100.0, max(0.0, engines.get(chosen, 0.0)))
        ded_mb = round(ded.get(chosen, 0) / (1024 * 1024), 1)
        shr_mb = round(shr.get(chosen, 0) / (1024 * 1024), 1)
        return {
            "util_pct": round(util, 1),
            "vram_used_mb": ded_mb if (is_disc or ded_mb > 0) else 0.0,
            "vram_shared_mb": shr_mb,
            "source": "Windows GPU Engine",
        }

    def close(self) -> None:
        if self._available and self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._available = False


class TelemetrySampler:
    """Computes live CPU deltas, memory breakdown, universal GPU metrics, and top apps."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cpu_info = _read_cpu_info()
        self._gpus = discover_gpus()
        self._primary_gpu = self._gpus[0] if self._gpus else None
        self._smi_path = _find_nvidia_smi()
        self._pdh_gpu: _PdhGpuMonitor | None = None
        if not self._smi_path:
            self._pdh_gpu = _PdhGpuMonitor()
        self._prev_counters = sample_cpu_counters()
        self._last_gpu: dict | None = None
        self._last_gpu_ts = 0.0
        self._last_procs_ts = 0.0
        self._last_top_procs: list[dict] = []
        self._fan_monitor = FanTelemetryMonitor(start_worker=True)
        self._net_monitor = NetworkMonitor(start_worker=True)

    def get_system_summary(self) -> dict:
        pwr = get_power_status()
        primary = self._primary_gpu
        return {
            "os_name": f"{platform.system()} {platform.release()}",
            "os_version": platform.version(),
            "arch": self._cpu_info.get("arch", "unknown"),
            "has_battery": bool(pwr.get("has_battery")),
            "all_gpus": self._gpus,
            "primary_vendor": primary["vendor"] if primary else "other",
            "has_dgpu": any(g.get("is_discrete") for g in self._gpus),
        }

    def _compute_cpu_loads(self) -> tuple[float, list[float]]:
        curr = sample_cpu_counters()
        if not curr:
            return 0.0, []
        with self._lock:
            prev = self._prev_counters
            self._prev_counters = curr
        if not prev or len(prev) != len(curr):
            return 0.0, [0.0 for _ in curr]
        loads: list[float] = []
        total_busy = 0
        total_all = 0
        for (pi, pk, pu), (ci, ck, cu) in zip(prev, curr):
            di = max(0, ci - pi)
            dk = max(0, ck - pk)
            du = max(0, cu - pu)
            dt = dk + du
            busy = max(0, dt - di)
            if dt > 0:
                pct = min(100.0, max(0.0, (busy / dt) * 100.0))
                total_busy += busy
                total_all += dt
            else:
                pct = 0.0
            loads.append(round(pct, 1))
        total_pct = round(min(100.0, max(0.0, (total_busy / total_all) * 100.0)), 1) if total_all > 0 else 0.0
        return total_pct, loads

    def _sample_gpu(self) -> dict | None:
        gpu = query_nvidia_gpu(self._smi_path) if self._smi_path else None
        if gpu is not None:
            gpu["driver_version"] = next(
                (g.get("driver_version") for g in self._gpus if g.get("vendor") == "nvidia"),
                None,
            )
            gpu["all_gpus"] = self._gpus
            return gpu

        # Lazy-init universal Windows PDH monitor if nvidia-smi is absent or fails
        if self._pdh_gpu is None:
            self._pdh_gpu = _PdhGpuMonitor()
        pdh_data = self._pdh_gpu.sample(self._primary_gpu)
        base = self._primary_gpu
        if base is None and pdh_data is None:
            return None
        return {
            "name": base["name"] if base else "System GPU",
            "vendor": base["vendor"] if base else "other",
            "is_discrete": bool(base.get("is_discrete")) if base else False,
            "driver_version": base.get("driver_version") if base else None,
            "temp_c": None,
            "util_pct": pdh_data["util_pct"] if pdh_data else None,
            "mem_util_pct": None,
            "vram_used_mb": pdh_data["vram_used_mb"] if pdh_data else None,
            "vram_total_mb": base.get("vram_total_mb") if (base and base.get("is_discrete")) else None,
            "vram_shared_mb": pdh_data["vram_shared_mb"] if pdh_data else None,
            "power_draw_w": None,
            "power_limit_w": None,
            "clock_mhz": None,
            "clock_max_mhz": None,
            "mem_clock_mhz": None,
            "mem_clock_max_mhz": None,
            "pstate": None,
            "source": pdh_data["source"] if pdh_data else "Display Adapter",
            "all_gpus": self._gpus,
        }

    def sample(self, force_processes: bool = False) -> dict:
        now = time.time()
        cpu_total, cpu_cores = self._compute_cpu_loads()
        mem = get_memory_status()
        pwr = get_power_status()

        if (now - self._last_gpu_ts) >= 1.5 or self._last_gpu is None:
            self._last_gpu = self._sample_gpu()
            self._last_gpu_ts = now

        if force_processes or (now - self._last_procs_ts) >= 3.5:
            procs = list_processes(include_paths=False)
            grouped: dict[str, dict] = {}
            for p in procs:
                if p["pid"] <= 4:
                    continue
                key = p["name_lower"]
                g = grouped.get(key)
                if g is None:
                    grouped[key] = {
                        "name": p["name"],
                        "name_lower": key,
                        "ram_bytes": p["ram_bytes"],
                        "count": 1,
                        "protected": p["protected"],
                        "anti_cheat": p["anti_cheat"],
                        "priority": p["priority"],
                    }
                else:
                    g["ram_bytes"] += p["ram_bytes"]
                    g["count"] += 1
                    g["protected"] = g["protected"] or p["protected"]
                    g["anti_cheat"] = g["anti_cheat"] or p["anti_cheat"]
            self._last_top_procs = sorted(grouped.values(), key=lambda x: x["ram_bytes"], reverse=True)[:18]
            self._last_procs_ts = now

        gpu_temp = self._last_gpu.get("temp_c") if self._last_gpu else None
        gpu_fan_pct = self._last_gpu.get("fan_pct") if self._last_gpu else None
        fans = self._fan_monitor.sample(gpu_temp_c=gpu_temp, gpu_fan_pct=gpu_fan_pct)
        net = self._net_monitor.sample_summary()

        return {
            "timestamp": now,
            "cpu": {
                **self._cpu_info,
                "total_pct": cpu_total,
                "cores_pct": cpu_cores,
            },
            "memory": mem,
            "power": pwr,
            "gpu": self._last_gpu,
            "fans": fans,
            "network": net,
            "top_apps": self._last_top_procs,
        }

    def get_network_state(self) -> dict:
        return self._net_monitor.get_full_state()

    def set_ping_host(self, host: str) -> tuple[bool, str]:
        return self._net_monitor.set_ping_host(host)

    def close(self) -> None:
        if self._pdh_gpu is not None:
            self._pdh_gpu.close()
        self._fan_monitor.close()
        self._net_monitor.close()
