"""Universal, pure-stdlib fan RPM and thermal telemetry monitor for Windows 10/11 PCs.

Reads real sensor values without fabricating RPM numbers:
1. HWiNFO64 shared memory (Global\\HWiNFO_SENS_SM2) — zero subprocesses, any PC
2. LibreHardwareMonitor / OpenHardwareMonitor WMI — any motherboard/laptop
3. HP OMEN / Victus / Spectre BIOS WMI (root\\wmi:hpqBIntM, read-only) — Admin required
4. ASUS ROG / TUF / Zenbook WMI (root\\wmi:AsusAtkWmi_WMNB DSTS, read-only)
5. Standard Windows CIM (Win32_Fan / root\\Hardware:NumericSensor)
6. Windows PDH Thermal Zone temperature (pure ctypes, zero subprocesses, non-admin)
7. GPU fan % merged from nvidia-smi by TelemetrySampler
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import mmap
import os
import struct
import subprocess
import threading
import time

if os.name == "nt":
    import winreg
else:  # pragma: no cover
    winreg = None

from .state import app_data_dir
from .win_api import CREATE_NO_WINDOW, IS_WINDOWS, is_admin

_PDH_FMT_DOUBLE = 0x00000200
_HWINFO_SM_NAME = r"Global\HWiNFO_SENS_SM2"
_HWINFO_SIG = 0x53695748  # "HWiS"
_HWINFO_HDR_FMT = "<IIIqIIIIIII"  # 44 bytes packed
_HWINFO_HDR_SIZE = struct.calcsize(_HWINFO_HDR_FMT)
_HWINFO_READING_FMT = "<III128s128s16sdddd"  # 312 bytes packed
_HWINFO_READING_SIZE = struct.calcsize(_HWINFO_READING_FMT)
_HWINFO_TYPE_TEMP = 1
_HWINFO_TYPE_FAN = 3

_MAX_REASONABLE_RPM = 12000
_MIN_REASONABLE_C = -10.0
_MAX_REASONABLE_C = 135.0


def _read_system_identity() -> tuple[str, str]:
    """Read manufacturer and model from BIOS registry (fast, no WMI/Admin needed)."""
    if not IS_WINDOWS or winreg is None:
        return "", ""
    mfg = ""
    model = ""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\BIOS") as k:
            try:
                mfg = str(winreg.QueryValueEx(k, "SystemManufacturer")[0]).strip()
            except OSError:
                pass
            try:
                model = str(winreg.QueryValueEx(k, "SystemProductName")[0]).strip()
            except OSError:
                pass
    except OSError:
        pass
    return mfg, model


def classify_oem_vendor(manufacturer: str, model: str = "") -> str:
    combined = f"{manufacturer} {model}".lower()
    if any(k in combined for k in ("asus", "rog ", "tuf gaming", "zenbook", "asustek")):
        return "asus"
    if any(k in combined for k in ("hewlett-packard", "hp ", "hp\0", "omen", "victus")) or combined.strip() == "hp":
        return "hp"
    if "dell" in combined or "alienware" in combined:
        return "dell"
    if "lenovo" in combined or "legion" in combined:
        return "lenovo"
    if "msi" in combined or "micro-star" in combined:
        return "msi"
    if "acer" in combined or "predator" in combined or "nitro" in combined:
        return "acer"
    if "gigabyte" in combined or "aorus" in combined:
        return "gigabyte"
    if "razer" in combined:
        return "razer"
    return "generic"


def _fan_role(label: str, idx: int = 0) -> tuple[str, str]:
    low = (label or "").lower()
    if any(k in low for k in ("gpu", "vga", "graphics", "video")):
        return "gpu", label.strip() or "GPU Fan"
    if any(k in low for k in ("cpu", "processor", "pump", "aio")):
        return "cpu", label.strip() or "CPU Fan"
    if any(k in low for k in ("mid", "center", "chassis", "case", "sys", "system", "rear", "front")):
        return f"sys_{idx}", label.strip() or f"System Fan {idx + 1}"
    if idx == 0:
        return "cpu", label.strip() or "CPU Fan"
    if idx == 1:
        return "gpu", label.strip() or "GPU Fan"
    return f"sys_{idx}", label.strip() or f"Fan {idx + 1}"


def _valid_rpm(val: object) -> int | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num < 0 or num > _MAX_REASONABLE_RPM:
        return None
    return int(round(num))


def _valid_temp_c(val: object) -> float | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num < _MIN_REASONABLE_C or num > _MAX_REASONABLE_C:
        return None
    return round(num, 1)


def _decode_cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()


# ---------------------------------------------------------------------------
# Pure Parsers (unit-testable on any OS)
# ---------------------------------------------------------------------------

def parse_hwinfo_buffer(buf: bytes) -> dict | None:
    """Parse raw HWiNFO_SENS_SM2 shared memory bytes into fans + CPU/GPU temps."""
    if not buf or len(buf) < _HWINFO_HDR_SIZE:
        return None
    sig, _ver, _rev, _poll_ts, _s_off, _s_sz, _s_num, r_off, r_sz, r_num, _period = struct.unpack_from(
        _HWINFO_HDR_FMT, buf, 0
    )
    if sig != _HWINFO_SIG:
        return None
    if r_num == 0 or r_sz < _HWINFO_READING_SIZE or r_num > 4096:
        return None
    if r_off + (r_num * r_sz) > len(buf):
        return None

    fans: list[dict] = []
    cpu_temp: float | None = None
    gpu_temp: float | None = None
    for i in range(r_num):
        off = r_off + i * r_sz
        t_reading, _s_idx, _r_id, lbl_orig, lbl_user, unit_b, val, _vmin, _vmax, _vavg = struct.unpack_from(
            _HWINFO_READING_FMT, buf, off
        )
        label = _decode_cstr(lbl_user) or _decode_cstr(lbl_orig)
        unit = _decode_cstr(unit_b).lower()
        low = label.lower()
        if t_reading == _HWINFO_TYPE_FAN or unit == "rpm":
            rpm = _valid_rpm(val)
            if rpm is not None:
                fid, clean_lbl = _fan_role(label, len(fans))
                fans.append(
                    {
                        "id": f"hwinfo_{i}_{fid}",
                        "role": fid,
                        "label": clean_lbl,
                        "rpm": rpm,
                        "pct": None,
                        "max_rpm": max(5000, ((rpm + 999) // 1000) * 1000) if rpm > 5000 else 6000,
                        "source": "HWiNFO64",
                    }
                )
        elif t_reading == _HWINFO_TYPE_TEMP or unit in ("°c", "c", "\xb0c"):
            temp = _valid_temp_c(val)
            if temp is None:
                continue
            if cpu_temp is None and any(k in low for k in ("cpu package", "cpu (tctl", "cpu die", "core average", "cpu temperature")):
                cpu_temp = temp
            elif gpu_temp is None and ("gpu temperature" in low or "gpu core" in low):
                gpu_temp = temp

    if not fans and cpu_temp is None and gpu_temp is None:
        return None
    return {
        "fans": fans[:6],
        "cpu_c": cpu_temp,
        "gpu_c": gpu_temp,
        "source": "HWiNFO64",
    }


def parse_lhm_sensors(rows: list[dict], source_name: str = "LibreHardwareMonitor") -> dict | None:
    """Parse WMI Sensor rows from LibreHardwareMonitor or OpenHardwareMonitor."""
    if not rows:
        return None
    fans: list[dict] = []
    cpu_temp: float | None = None
    gpu_temp: float | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        stype = str(row.get("SensorType") or "").strip().lower()
        name = str(row.get("Name") or "").strip()
        ident = str(row.get("Identifier") or "").strip().lower()
        val = row.get("Value")
        low = name.lower()
        if stype == "fan":
            rpm = _valid_rpm(val)
            if rpm is not None:
                # Include identifier hint so /gpu-nvidia/fan/0 classifies cleanly as GPU
                hint = f"{name} {'gpu' if '/gpu' in ident else ('cpu' if '/cpu' in ident else '')}"
                role, _ = _fan_role(hint, len(fans))
                fans.append(
                    {
                        "id": f"lhm_{len(fans)}_{role}",
                        "role": role,
                        "label": name or ("CPU Fan" if role == "cpu" else "GPU Fan" if role == "gpu" else f"Fan {len(fans) + 1}"),
                        "rpm": rpm,
                        "pct": None,
                        "max_rpm": max(5000, ((rpm + 999) // 1000) * 1000) if rpm > 5000 else 6000,
                        "source": source_name,
                    }
                )
        elif stype == "temperature":
            temp = _valid_temp_c(val)
            if temp is None:
                continue
            if cpu_temp is None and ("/cpu" in ident or "cpu" in low) and any(
                k in low for k in ("package", "tctl", "tdie", "average", "core max", "cpu")
            ):
                cpu_temp = temp
            elif gpu_temp is None and ("/gpu" in ident or "gpu" in low) and ("core" in low or "gpu" in low) and "hotspot" not in low:
                gpu_temp = temp
    if not fans and cpu_temp is None and gpu_temp is None:
        return None
    return {"fans": fans[:6], "cpu_c": cpu_temp, "gpu_c": gpu_temp, "source": source_name}


def parse_hp_omen_fan_bytes(data_bytes: list[int] | tuple[int, ...] | bytes, mode: str) -> list[dict]:
    """Parse read-only HP OMEN / Victus BIOS WMI fan bytes (0x2D Victus-S or 0x11 legacy)."""
    if not data_bytes:
        return []
    vals = [int(b) & 0xFF for b in data_bytes]
    fans: list[dict] = []
    if mode == "0x2D":
        # Command 0x20008, CommandType 0x2D: returns fan speeds in units of 100 RPM ([cpu, gpu, ...])
        if len(vals) >= 1:
            cpu_rpm = _valid_rpm(vals[0] * 100)
            if cpu_rpm is not None and vals[0] <= 120:
                fans.append({"id": "hp_cpu", "role": "cpu", "label": "CPU Fan", "rpm": cpu_rpm, "pct": None, "max_rpm": 6200, "source": "HP OMEN BIOS"})
        if len(vals) >= 2:
            gpu_rpm = _valid_rpm(vals[1] * 100)
            if gpu_rpm is not None and vals[1] <= 120:
                fans.append({"id": "hp_gpu", "role": "gpu", "label": "GPU Fan", "rpm": gpu_rpm, "pct": None, "max_rpm": 6200, "source": "HP OMEN BIOS"})
    elif mode == "0x11":
        # Legacy CommandType 0x11 returns big-endian RPM at bytes [2..3] for the requested fan index.
        if len(vals) >= 4:
            rpm = _valid_rpm((vals[2] << 8) | vals[3])
            if rpm is not None:
                fans.append({"id": "hp_legacy", "role": "cpu", "label": "CPU Fan", "rpm": rpm, "pct": None, "max_rpm": 6200, "source": "HP BIOS"})
    return fans


def parse_asus_dsts_fan(raw_val: int | None, role: str, label: str) -> dict | None:
    """Parse ASUS AsusAtkWmi_WMNB DSTS Spec 8.3 fan status DWORD (low 16 bits * 100 RPM)."""
    if raw_val is None:
        return None
    val = int(raw_val) & 0xFFFFFFFF
    if not (val & 0x10000):
        return None
    rpm = _valid_rpm((val & 0xFFFF) * 100)
    if rpm is None:
        return None
    return {
        "id": f"asus_{role}",
        "role": role,
        "label": label,
        "rpm": rpm,
        "pct": None,
        "max_rpm": 6800,
        "source": "ASUS ATK WMI",
    }


def _normalize_fan_slots(fans: list[dict], gpu_fan_pct: float | None = None) -> list[dict]:
    """Always return clean Armoury Crate-style CPU Fan and GPU Fan slots (+ any extra chassis fans)."""
    cpu_fan = next((f for f in fans if f.get("role") == "cpu"), None)
    gpu_fan = next((f for f in fans if f.get("role") == "gpu"), None)
    extras = [f for f in fans if f is not cpu_fan and f is not gpu_fan]

    if cpu_fan is None:
        cpu_fan = {"id": "cpu_slot", "role": "cpu", "label": "CPU Fan", "rpm": None, "pct": None, "max_rpm": 6000, "source": None}
    if gpu_fan is None:
        gpu_fan = {
            "id": "gpu_slot",
            "role": "gpu",
            "label": "GPU Fan",
            "rpm": None,
            "pct": round(gpu_fan_pct, 0) if gpu_fan_pct is not None else None,
            "max_rpm": 6000,
            "source": "NVIDIA Driver" if gpu_fan_pct is not None else None,
        }
    elif gpu_fan.get("pct") is None and gpu_fan_pct is not None:
        gpu_fan = {**gpu_fan, "pct": round(gpu_fan_pct, 0)}

    return [cpu_fan, gpu_fan, *extras[:4]]


# ---------------------------------------------------------------------------
# Pure-ctypes Windows PDH Thermal Zone (zero subprocesses, non-admin)
# ---------------------------------------------------------------------------

class _PdhTzDoubleVal(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _PdhTzDoubleItemW(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _PdhTzDoubleVal)]


class _PdhThermalMonitor:
    def __init__(self) -> None:
        self._available = False
        self._pdh = None
        self._query = wt.HANDLE()
        self._counter = wt.HANDLE()
        if not IS_WINDOWS:
            return
        try:
            pdh = ctypes.windll.pdh
            q = wt.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
                return
            c = wt.HANDLE()
            if pdh.PdhAddEnglishCounterW(
                q,
                r"\Thermal Zone Information(*)\High Precision Temperature",
                0,
                ctypes.byref(c),
            ) != 0:
                pdh.PdhCloseQuery(q)
                return
            self._pdh = pdh
            self._query = q
            self._counter = c
            pdh.PdhCollectQueryData(q)
            self._available = True
        except Exception:
            self._available = False

    def sample_max_c(self) -> float | None:
        if not self._available or not self._pdh:
            return None
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return None
            buf_sz = wt.DWORD(0)
            count = wt.DWORD(0)
            self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, _PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(count), None
            )
            if buf_sz.value == 0:
                return None
            buf = ctypes.create_string_buffer(buf_sz.value)
            st = self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, _PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(count), buf
            )
            if st != 0:
                return None
            arr = ctypes.cast(buf, ctypes.POINTER(_PdhTzDoubleItemW))
            temps: list[float] = []
            for i in range(count.value):
                if arr[i].FmtValue.CStatus in (0, 1):
                    raw = float(arr[i].FmtValue.doubleValue)
                    # High Precision Temperature is in tenths of Kelvin (e.g. 3332 -> 60.05 C).
                    c_val = (raw / 10.0) - 273.15 if raw > 2000 else raw - 273.15
                    valid = _valid_temp_c(c_val)
                    if valid is not None:
                        temps.append(valid)
            return max(temps) if temps else None
        except Exception:
            return None

    def close(self) -> None:
        if self._available and self._pdh and self._query:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._available = False


# ---------------------------------------------------------------------------
# Active OS Sensor Readers
# ---------------------------------------------------------------------------

def read_hwinfo_shared_memory() -> dict | None:
    if not IS_WINDOWS:
        return None
    try:
        # Read-only open on existing HWiNFO shared memory mapping (fails instantly if HWiNFO isn't open).
        FILE_MAP_READ = 0x0004
        k32 = ctypes.windll.kernel32
        k32.OpenFileMappingW.restype = wt.HANDLE
        k32.OpenFileMappingW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
        h = k32.OpenFileMappingW(FILE_MAP_READ, False, _HWINFO_SM_NAME)
        if not h:
            return None
        try:
            k32.MapViewOfFile.restype = ctypes.c_void_p
            k32.MapViewOfFile.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t]
            ptr = k32.MapViewOfFile(h, FILE_MAP_READ, 0, 0, _HWINFO_HDR_SIZE)
            if not ptr:
                return None
            try:
                hdr_bytes = ctypes.string_at(ptr, _HWINFO_HDR_SIZE)
            finally:
                k32.UnmapViewOfFile(ctypes.c_void_p(ptr))
            if len(hdr_bytes) < _HWINFO_HDR_SIZE:
                return None
            sig, _v, _rv, _t, _so, _ss, _sn, r_off, r_sz, r_num, _per = struct.unpack_from(_HWINFO_HDR_FMT, hdr_bytes, 0)
            if sig != _HWINFO_SIG or r_num == 0 or r_num > 4096 or r_sz < _HWINFO_READING_SIZE:
                return None
            total_sz = r_off + r_num * r_sz
            if total_sz <= 0 or total_sz > 16 * 1024 * 1024:
                return None
            ptr2 = k32.MapViewOfFile(h, FILE_MAP_READ, 0, 0, total_sz)
            if not ptr2:
                return None
            try:
                full = ctypes.string_at(ptr2, total_sz)
            finally:
                k32.UnmapViewOfFile(ctypes.c_void_p(ptr2))
            return parse_hwinfo_buffer(full)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _run_ps_json(script: str, timeout: int = 4) -> dict | list | None:
    if not IS_WINDOWS:
        return None
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        raw = (res.stdout or "").strip()
        if not raw:
            return None
        return json.loads(raw)
    except Exception:
        return None


def _probe_wmi_capabilities(oem_vendor: str) -> dict:
    """One-shot discovery of which WMI fan namespaces exist on this PC."""
    script = r"""
$caps = @{ lhm = $false; ohm = $false; hp_bios = $false; hp_denied = $false; asus_wmi = $false; asus_denied = $false; win32_fan_rpm = $false }
$ns = @(Get-CimInstance -Namespace root -ClassName __NAMESPACE -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
$caps.lhm = ($ns -contains 'LibreHardwareMonitor')
$caps.ohm = ($ns -contains 'OpenHardwareMonitor')
$hpCls = Get-CimClass -Namespace root\wmi -ClassName hpqBIntM -ErrorAction SilentlyContinue
if ($hpCls) {
  try { $null = Get-CimInstance -Namespace root\wmi -ClassName hpqBIntM -ErrorAction Stop; $caps.hp_bios = $true }
  catch { if ($_.Exception.Message -match 'Access denied|0x80041003') { $caps.hp_denied = $true } }
}
$asusCls = Get-CimClass -Namespace root\wmi -ClassName AsusAtkWmi_WMNB -ErrorAction SilentlyContinue
if ($asusCls) {
  try { $null = Get-CimInstance -Namespace root\wmi -ClassName AsusAtkWmi_WMNB -ErrorAction Stop; $caps.asus_wmi = $true }
  catch { if ($_.Exception.Message -match 'Access denied|0x80041003') { $caps.asus_denied = $true } }
}
$wf = @(Get-CimInstance -Namespace root\cimv2 -ClassName Win32_Fan -ErrorAction SilentlyContinue | Where-Object { $null -ne $_.DesiredSpeed -and [double]$_.DesiredSpeed -gt 0 })
if ($wf.Count -gt 0) { $caps.win32_fan_rpm = $true }
$caps | ConvertTo-Json -Compress
"""
    data = _run_ps_json(script, timeout=8)
    if isinstance(data, dict):
        return data
    return {
        "lhm": False,
        "ohm": False,
        "hp_bios": False,
        "hp_denied": oem_vendor == "hp" and not is_admin(),
        "asus_wmi": False,
        "asus_denied": oem_vendor == "asus" and not is_admin(),
        "win32_fan_rpm": False,
    }


def _query_lhm_or_ohm(namespace: str, label: str) -> dict | None:
    script = (
        f"$rows = @(Get-CimInstance -Namespace '{namespace}' -ClassName Sensor -ErrorAction SilentlyContinue "
        "| Where-Object { $_.SensorType -eq 'Fan' -or $_.SensorType -eq 'Temperature' } "
        "| Select-Object Name, Identifier, SensorType, Value); "
        "ConvertTo-Json -InputObject $rows -Compress"
    )
    data = _run_ps_json(script, timeout=4)
    if isinstance(data, list):
        return parse_lhm_sensors(data, source_name=label)
    if isinstance(data, dict):
        return parse_lhm_sensors([data], source_name=label)
    return None


_last_fan_debug_msg = ""


def _log_fan_debug(msg: str) -> None:
    """Append deduplicated fan sensor diagnostics to %LOCALAPPDATA%\\GamePulse\\fan_debug.log."""
    global _last_fan_debug_msg
    clean = (msg or "").strip()
    if not clean or clean == _last_fan_debug_msg:
        return
    _last_fan_debug_msg = clean
    try:
        log_path = app_data_dir() / "fan_debug.log"
        if log_path.exists() and log_path.stat().st_size > 65536:
            tail = log_path.read_text(encoding="utf-8", errors="ignore")[-32768:]
            log_path.write_text(tail, encoding="utf-8")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {clean}\n")
    except OSError:
        pass


def build_hp_omen_fan_script() -> str:
    """Build strictly read-only HP OMEN / Victus WMI script using hpqBDataIn.hpqBData."""
    return r"""
$out = @{ ok = $false; mode = ''; data = @(); rc = $null; raw = @(); err = '' }
try {
  $m = Get-CimInstance -Namespace root\wmi -ClassName hpqBIntM -ErrorAction Stop | Select-Object -First 1
  if (-not $m) { throw 'No hpqBIntM instance' }
  $inCls = Get-CimClass -Namespace root\wmi -ClassName hpqBDataIn -ErrorAction Stop
  $propNames = @($inCls.CimClassProperties | ForEach-Object { $_.Name })
  $dataProp = if ($propNames -contains 'hpqBData') { 'hpqBData' } else { 'Data' }
  $inObj = New-CimInstance -CimClass $inCls -ClientOnly
  $inObj.Sign = [byte[]](0x53,0x45,0x43,0x55)
  $inObj.Command = [uint32]0x20008
  $inObj.CommandType = [uint32]0x2D
  $inObj.Size = [uint32]4
  $inObj.$dataProp = [byte[]](0,0,0,0)
  $res = Invoke-CimMethod -InputObject $m -MethodName hpqBIOSInt128 -Arguments @{ InData = $inObj } -ErrorAction Stop
  if ($res -and $res.OutData) {
    $out.rc = $res.OutData.rwReturnCode
    if ($res.OutData.Data) {
      $bytes = @($res.OutData.Data | ForEach-Object { [int]$_ })
      $out.raw = $bytes[0..([Math]::Min(15, $bytes.Count-1))]
      if ($res.OutData.rwReturnCode -eq 0 -and $bytes.Count -ge 2 -and $bytes[0] -le 120 -and $bytes[1] -le 120 -and ($bytes[0] -gt 0 -or $bytes[1] -gt 0)) {
        $out.ok = $true; $out.mode = '0x2D'; $out.data = $bytes[0..([Math]::Min(3, $bytes.Count-1))]
      }
    }
  }
  if (-not $out.ok) {
    $legacy = @()
    $legAnyNonZero = $false
    foreach ($idx in 0,1) {
      $in2 = New-CimInstance -CimClass $inCls -ClientOnly
      $in2.Sign = [byte[]](0x53,0x45,0x43,0x55)
      $in2.Command = [uint32]0x20008
      $in2.CommandType = [uint32]0x11
      $in2.Size = [uint32]4
      $in2.$dataProp = [byte[]]($idx,0,0,0)
      $r2 = Invoke-CimMethod -InputObject $m -MethodName hpqBIOSInt128 -Arguments @{ InData = $in2 } -ErrorAction Stop
      if ($r2 -and $r2.OutData -and $r2.OutData.rwReturnCode -eq 0 -and $r2.OutData.Data -and $r2.OutData.Data.Count -ge 4) {
        $b4 = @($r2.OutData.Data[0..3] | ForEach-Object { [int]$_ })
        if ($b4[2] -gt 0 -or $b4[3] -gt 0) { $legAnyNonZero = $true }
        $legacy += ,$b4
      }
    }
    if ($legacy.Count -gt 0 -and $legAnyNonZero) {
      $out.ok = $true; $out.mode = '0x11'; $out.data = $legacy
    } elseif ($res -and $res.OutData -and $res.OutData.rwReturnCode -eq 0 -and $res.OutData.Data -and $res.OutData.Data.Count -ge 2) {
      $bytes = @($res.OutData.Data | ForEach-Object { [int]$_ })
      if ($bytes[0] -eq 0 -and $bytes[1] -eq 0) {
        $out.ok = $true; $out.mode = '0x2D'; $out.data = $bytes[0..([Math]::Min(3, $bytes.Count-1))]
      }
    }
  }
} catch { $out.err = $_.Exception.Message }
$out | ConvertTo-Json -Depth 4 -Compress
"""


def _query_hp_omen_fans() -> dict | None:
    """Strictly read-only HP OMEN / Victus fan RPM query via root\\wmi:hpqBIntM."""
    res = _run_ps_json(build_hp_omen_fan_script(), timeout=6)
    if not isinstance(res, dict):
        _log_fan_debug("hp_omen: PowerShell returned empty/invalid JSON")
        return None
    if not res.get("ok"):
        _log_fan_debug(
            f"hp_omen failed: rc={res.get('rc')} raw={res.get('raw')} err={res.get('err')}"
        )
        return None
    mode = str(res.get("mode") or "")
    raw_data = res.get("data") or []
    fans: list[dict] = []
    if mode == "0x2D" and isinstance(raw_data, list):
        fans = parse_hp_omen_fan_bytes(raw_data, "0x2D")
    elif mode == "0x11" and isinstance(raw_data, list):
        for idx, item in enumerate(raw_data):
            if isinstance(item, list):
                parsed = parse_hp_omen_fan_bytes(item, "0x11")
                if parsed:
                    role = "cpu" if idx == 0 else "gpu"
                    fans.append({**parsed[0], "id": f"hp_leg_{idx}", "role": role, "label": "CPU Fan" if idx == 0 else "GPU Fan"})
    if fans:
        _log_fan_debug(
            f"hp_omen ok: mode={mode} rc={res.get('rc')} fans={[(f['role'], f['rpm']) for f in fans]} raw={res.get('raw')}"
        )
        return {"fans": fans, "cpu_c": None, "gpu_c": None, "source": "HP OMEN BIOS"}
    _log_fan_debug(f"hp_omen parsed empty: mode={mode} data={raw_data} raw={res.get('raw')}")
    return None


def _query_asus_fans() -> dict | None:
    """Strictly read-only ASUS Armoury Crate / ATK WMI DSTS fan RPM query."""
    script = r"""
$out = @{ ok = $false; cpu = $null; gpu = $null; mid = $null }
try {
  $m = Get-CimInstance -Namespace root\wmi -ClassName AsusAtkWmi_WMNB -ErrorAction Stop | Select-Object -First 1
  if ($m) {
    $c = Invoke-CimMethod -InputObject $m -MethodName DSTS -Arguments @{ Device_ID = [uint32]0x00110013 } -ErrorAction SilentlyContinue
    if ($c -and $null -ne $c.device_status) { $out.cpu = [uint32]$c.device_status }
    $g = Invoke-CimMethod -InputObject $m -MethodName DSTS -Arguments @{ Device_ID = [uint32]0x00110014 } -ErrorAction SilentlyContinue
    if ($g -and $null -ne $g.device_status) { $out.gpu = [uint32]$g.device_status }
    $md = Invoke-CimMethod -InputObject $m -MethodName DSTS -Arguments @{ Device_ID = [uint32]0x00110032 } -ErrorAction SilentlyContinue
    if ($md -and $null -ne $md.device_status) { $out.mid = [uint32]$md.device_status }
    $out.ok = $true
  }
} catch {}
$out | ConvertTo-Json -Compress
"""
    res = _run_ps_json(script, timeout=5)
    if not isinstance(res, dict) or not res.get("ok"):
        return None
    fans: list[dict] = []
    for key, role, lbl in (("cpu", "cpu", "CPU Fan"), ("gpu", "gpu", "GPU Fan"), ("mid", "sys_0", "System Fan")):
        f = parse_asus_dsts_fan(res.get(key), role, lbl)
        if f:
            fans.append(f)
    return {"fans": fans, "cpu_c": None, "gpu_c": None, "source": "ASUS ATK WMI"} if fans else None


def _query_win32_fans() -> dict | None:
    script = r"""
$rows = @(Get-CimInstance -Namespace root\cimv2 -ClassName Win32_Fan -ErrorAction SilentlyContinue | Where-Object { $null -ne $_.DesiredSpeed -and [double]$_.DesiredSpeed -gt 0 } | Select-Object Name, DesiredSpeed)
ConvertTo-Json -InputObject $rows -Compress
"""
    data = _run_ps_json(script, timeout=4)
    if not isinstance(data, list) or not data:
        return None
    fans: list[dict] = []
    for idx, row in enumerate(data):
        rpm = _valid_rpm(row.get("DesiredSpeed"))
        if rpm is not None:
            role, lbl = _fan_role(str(row.get("Name") or ""), idx)
            fans.append({"id": f"w32_{idx}", "role": role, "label": lbl, "rpm": rpm, "pct": None, "max_rpm": 6000, "source": "Windows WMI"})
    return {"fans": fans, "cpu_c": None, "gpu_c": None, "source": "Windows WMI"} if fans else None


# ---------------------------------------------------------------------------
# Threaded Telemetry Coordinator (never blocks HTTP requests)
# ---------------------------------------------------------------------------

class FanTelemetryMonitor:
    """Samples real fan RPM & thermals across any Windows PC with low overhead."""

    def __init__(self, start_worker: bool = True) -> None:
        self._lock = threading.Lock()
        self._mfg, self._model = _read_system_identity()
        self._oem_vendor = classify_oem_vendor(self._mfg, self._model)
        self._pdh_tz = _PdhThermalMonitor()
        self._caps: dict = {}
        self._last_probe_ts = 0.0
        self._last_wmi_ts = 0.0
        self._cached_wmi: dict | None = None
        self._probed_once = False
        self._stop = threading.Event()
        if start_worker and IS_WINDOWS:
            threading.Thread(target=self._worker_loop, daemon=True).start()

    def _refresh_once(self) -> None:
        now = time.time()
        # Fast zero-subprocess check first (HWiNFO64 shared memory)
        hw = read_hwinfo_shared_memory()
        if hw is not None:
            with self._lock:
                self._cached_wmi = hw
                self._last_wmi_ts = now
            return

        # Re-probe WMI namespaces at most every 30s if no active RPM source is found
        if not self._caps or (self._cached_wmi is None and (now - self._last_probe_ts) >= 30.0):
            caps = _probe_wmi_capabilities(self._oem_vendor)
            with self._lock:
                self._caps = caps
                self._last_probe_ts = now
        else:
            with self._lock:
                caps = dict(self._caps)

        result: dict | None = None
        if caps.get("lhm"):
            result = _query_lhm_or_ohm(r"root\LibreHardwareMonitor", "LibreHardwareMonitor")
        if result is None and caps.get("ohm"):
            result = _query_lhm_or_ohm(r"root\OpenHardwareMonitor", "OpenHardwareMonitor")
        if result is None and caps.get("hp_bios") and is_admin():
            result = _query_hp_omen_fans()
        if result is None and caps.get("asus_wmi"):
            result = _query_asus_fans()
        if result is None and caps.get("win32_fan_rpm"):
            result = _query_win32_fans()

        with self._lock:
            self._cached_wmi = result
            self._last_wmi_ts = now
            self._probed_once = True

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._refresh_once()
            except Exception as exc:
                _log_fan_debug(f"worker error: {exc}")
                with self._lock:
                    self._probed_once = True
            with self._lock:
                has_live_wmi = self._cached_wmi is not None
            # Poll every 2.5s when an active RPM source exists; retry gently every 12s otherwise
            self._stop.wait(2.5 if has_live_wmi else 12.0)

    def probe_now(self) -> None:
        """Run one synchronous sensor discovery/read (used by --snapshot)."""
        if IS_WINDOWS:
            self._refresh_once()

    def sample(self, gpu_temp_c: float | None = None, gpu_fan_pct: float | None = None) -> dict:
        sys_temp_c = self._pdh_tz.sample_max_c()
        # Instant read if HWiNFO64 is live right now
        hw = read_hwinfo_shared_memory()
        with self._lock:
            cached = hw if hw is not None else self._cached_wmi
            caps = dict(self._caps)
            probing = (not self._probed_once) and (hw is None)

        fans_raw = list(cached["fans"]) if cached else []
        source = str(cached["source"]) if cached else None
        cpu_c = cached.get("cpu_c") if cached else None
        gpu_c = gpu_temp_c if gpu_temp_c is not None else (cached.get("gpu_c") if cached else None)

        needs_admin = False
        status_note = ""
        if not fans_raw:
            if probing:
                status_note = "Probing hardware fan RPM & thermal sensors..."
            elif (caps.get("hp_denied") or (self._oem_vendor == "hp" and not is_admin())) and not caps.get("lhm") and not caps.get("ohm"):
                needs_admin = True
                status_note = "HP OMEN fan sensors detected — click Unlock Admin to read real CPU & GPU fan RPM."
            elif caps.get("asus_denied") and not is_admin():
                needs_admin = True
                status_note = "ASUS Armoury WMI fan sensors detected — click Unlock Admin to read real fan RPM."
            elif gpu_fan_pct is not None:
                source = "NVIDIA Driver"
                status_note = "Showing GPU fan %. For CPU & chassis RPM, run LibreHardwareMonitor or HWiNFO64 (Shared Memory)."
            elif sys_temp_c is not None:
                source = "Thermal Zone"
                status_note = "No fan tachometer exposed to Windows directly — run LibreHardwareMonitor or HWiNFO64 (Shared Memory) for RPM."
            else:
                status_note = "No fan RPM sensor exposed yet — click Unlock Admin or run LibreHardwareMonitor / HWiNFO64."

        normalized = _normalize_fan_slots(fans_raw, gpu_fan_pct=gpu_fan_pct)
        available = any(f.get("rpm") is not None or f.get("pct") is not None for f in normalized)
        return {
            "fans": normalized,
            "temperatures": {
                "cpu_c": cpu_c,
                "system_c": sys_temp_c,
                "gpu_c": round(gpu_c, 1) if gpu_c is not None else None,
                "source": (cached["source"] if (cached and cpu_c is not None) else ("Windows Thermal Zone" if sys_temp_c is not None else None)),
            },
            "source": source,
            "vendor_hint": self._oem_vendor,
            "model": self._model or self._mfg or "PC",
            "needs_admin": needs_admin,
            "probing": probing and not available,
            "status_note": status_note,
            "available": available,
        }

    def close(self) -> None:
        self._stop.set()
        self._pdh_tz.close()
