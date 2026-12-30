"""Pure-stdlib Windows 10/11 native APIs (ctypes + winreg) and universal safety guards."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable

IS_WINDOWS = sys.platform == "win32"

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SET_QUOTA = 0x0100
PROCESS_SET_INFORMATION = 0x0200
PROCESS_TERMINATE = 0x0001
PROCESS_VM_READ = 0x0010

TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_QUERY = 0x0008
SE_PRIVILEGE_ENABLED = 0x00000002

SYSTEM_MEMORY_LIST_INFORMATION = 80
SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION_CLASS = 8

MEM_CMD_EMPTY_WORKING_SETS = 2
MEM_CMD_FLUSH_MODIFIED = 3
MEM_CMD_PURGE_STANDBY = 4
MEM_CMD_PURGE_LOW_STANDBY = 5

IDLE_PRIORITY_CLASS = 0x00000040
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
HIGH_PRIORITY_CLASS = 0x00000080

PRIORITY_NAME_TO_CLASS = {
    "idle": IDLE_PRIORITY_CLASS,
    "below_normal": BELOW_NORMAL_PRIORITY_CLASS,
    "normal": NORMAL_PRIORITY_CLASS,
    "above_normal": ABOVE_NORMAL_PRIORITY_CLASS,
    "high": HIGH_PRIORITY_CLASS,
}
CLASS_TO_PRIORITY_NAME = {v: k for k, v in PRIORITY_NAME_TO_CLASS.items()}

TH32CS_SNAPPROCESS = 0x00000002
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_READONLY = 0x1
CREATE_NO_WINDOW = 0x08000000
SPI_GETWORKAREA = 0x0030
DRIVE_FIXED = 3

# Extra host process names protected dynamically (e.g., Chrome/Brave if hosting UI)
_EXTRA_PROTECTED_NAMES: set[str] = set()

PROTECTED_PROCESS_NAMES = {
    "",
    "system",
    "system idle process",
    "registry",
    "memcompression",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "lsaiso.exe",
    "svchost.exe",
    "dwm.exe",
    "explorer.exe",
    "sihost.exe",
    "fontdrvhost.exe",
    "ctfmon.exe",
    "taskhostw.exe",
    "conhost.exe",
    "audiodg.exe",
    "spoolsv.exe",
    "wudfhost.exe",
    "dashost.exe",
    "dllhost.exe",
    "runtimebroker.exe",
    "searchhost.exe",
    "searchindexer.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "textinputhost.exe",
    "applicationframehost.exe",
    "widgetservice.exe",
    "wmiprvse.exe",
    "tiworker.exe",
    "trustedinstaller.exe",
    "taskmgr.exe",
    "shellhost.exe",
    "crossdeviceservice.exe",
    # Security / Defender / common AV
    "msmpeng.exe",
    "mpdefendercoreservice.exe",
    "nissrv.exe",
    "securityhealthservice.exe",
    "securityhealthsystray.exe",
    "smartscreen.exe",
    # NVIDIA drivers & services
    "nvcontainer.exe",
    "nvdisplay.container.exe",
    "nvidia overlay.exe",
    "nvidia share.exe",
    "nvidia app.exe",
    "nvsphelper64.exe",
    "nvtelemetrycontainer.exe",
    # AMD drivers & services
    "amdfendrsr.exe",
    "amdow.exe",
    "amdrsserv.exe",
    "radeonsoftware.exe",
    "cncmd.exe",
    "atiesrxx.exe",
    "atieclxx.exe",
    "amddvr.exe",
    # Intel drivers & services
    "igfxem.exe",
    "igfxcuiservice.exe",
    "intelcphecisvc.exe",
    "intelgraphicssoftware.exe",
    "arc_control.exe",
    "dsaservice.exe",
    "oneapp.igcc.winservice.exe",
    "ipf_uf.exe",
    "ipf_helper.exe",
    # Audio services across vendors
    "rtkauduservice64.exe",
    "ravbg64.exe",
    "rltkngui64.exe",
    "nahimicservice.exe",
    "dolbydax2api.exe",
    "dtsapo4service.exe",
    "wavessvc64.exe",
    # OEM thermal / fan / control utilities (HP, ASUS, Lenovo, Dell, MSI, Acer, Gigabyte, Razer)
    "omencommandcenter.exe",
    "omeninstallmonitor.exe",
    "omenoverlay.exe",
    "lightningservice.exe",
    "awcc.exe",
    "dell.core.services.exe",
    "supportassistagent.exe",
    "cc_engine_x64.exe",
    "psagent.exe",
    "nsagent.exe",
    "gcc.exe",
    "easyengine.exe",
    "razer central.exe",
    "razerappengine.exe",
    "rzsdkservice.exe",
    # Anti-cheat (never touch!)
    "vgk.exe",
    "vgc.exe",
    "easyanticheat.exe",
    "easyanticheat_eos.exe",
    "easyanticheat_eos_setup.exe",
    "beservice.exe",
    "battleye.exe",
    "beclient.exe",
    "beclient_x64.exe",
    "faceitclient.exe",
    "faceitservice.exe",
    "eaanticheat.gameservice.exe",
    "eaanticheat.gameservicelauncher.exe",
    "sguard64.exe",
    "pnkbstra.exe",
    "pnkbstrb.exe",
    "eseaclient.exe",
    "esrv.exe",
    # Host / GamePulse itself
    "msedge.exe",
    "python.exe",
    "pythonw.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "windowsterminal.exe",
}

PROTECTED_PROCESS_PREFIXES = (
    "gamepulse",
    "sysmain",
    "ricochet",
    "nvfvsdk",
    "omen",
    "hpapp",
    "hpsupport",
    "hptouchpoint",
    "hpsysinfo",
    "hponesupport",
    "armourycrate",
    "asusoptimization",
    "asussystemanalysis",
    "lenovovantage",
    "imcontroller",
    "litssvc",
    "msicenter",
    "lightkeeper",
    "predatorsense",
    "nitrosense",
    "razer synapse",
    "amdryzenmaster",
    "voicemeeter",
    "waves",
    "easyanticheat",
    "eaanticheat",
    "ace-guard",
    "mhyprot",
    "hoyokprotect",
    "xhunter",
    "equ8",
)

ANTI_CHEAT_NAMES = {
    "vgk.exe",
    "vgc.exe",
    "easyanticheat.exe",
    "easyanticheat_eos.exe",
    "easyanticheat_eos_setup.exe",
    "beservice.exe",
    "battleye.exe",
    "beclient.exe",
    "beclient_x64.exe",
    "faceitclient.exe",
    "faceitservice.exe",
    "eaanticheat.gameservice.exe",
    "eaanticheat.gameservicelauncher.exe",
    "sguard64.exe",
    "pnkbstra.exe",
    "pnkbstrb.exe",
    "eseaclient.exe",
}

ANTI_CHEAT_PREFIXES = (
    "ricochet",
    "easyanticheat",
    "eaanticheat",
    "beclient",
    "ace-guard",
    "mhyprot",
    "hoyokprotect",
    "xhunter",
    "equ8",
)


def set_extra_protected_process(name: str) -> None:
    """Dynamically protect an additional executable name (e.g., host browser)."""
    low = (name or "").strip().lower()
    if low:
        _EXTRA_PROTECTED_NAMES.add(low)


def is_protected_process(name: str, pid: int = 0) -> bool:
    """Return True if a process must never be killed, trimmed, or reprioritized."""
    if pid in (0, 4, os.getpid()):
        return True
    low = (name or "").strip().lower()
    if low in PROTECTED_PROCESS_NAMES or low in _EXTRA_PROTECTED_NAMES:
        return True
    return any(low.startswith(p) for p in PROTECTED_PROCESS_PREFIXES)


def is_anti_cheat(name: str) -> bool:
    low = (name or "").strip().lower()
    return low in ANTI_CHEAT_NAMES or any(low.startswith(p) for p in ANTI_CHEAT_PREFIXES)


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", wt.DWORD),
        ("ProcessCount", wt.DWORD),
        ("ThreadCount", wt.DWORD),
    ]


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wt.DWORD),
        ("BatteryFullLifeTime", wt.DWORD),
    ]


class _SYS_PROC_PERF_INFO(ctypes.Structure):
    _fields_ = [
        ("IdleTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("DpcTime", ctypes.c_int64),
        ("InterruptTime", ctypes.c_int64),
        ("InterruptCount", wt.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", ctypes.c_long)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", wt.DWORD)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wt.DWORD), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


def is_admin() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def relaunch_as_admin(script_path: str, extra_args: Iterable[str] = ()) -> tuple[bool, int]:
    """Trigger Windows UAC prompt to relaunch elevated. Code 5/1223 = cancelled."""
    if not IS_WINDOWS:
        return False, -1
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = subprocess.list2cmdline(list(extra_args))
        cwd = str(Path(exe).resolve().parent)
    else:
        exe = sys.executable
        if exe.lower().endswith("python.exe"):
            pw = Path(exe).with_name("pythonw.exe")
            if pw.exists():
                exe = str(pw)
        params = subprocess.list2cmdline([script_path, *extra_args])
        cwd = str(Path(script_path).resolve().parent)
    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.argtypes = [
        wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    result = int(shell32.ShellExecuteW(None, "runas", exe, params, cwd, 1) or 0)
    return result > 32, result


def terminate_process_tree(pid: int) -> bool:
    if not IS_WINDOWS or pid <= 0:
        return False
    try:
        res = subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        return res.returncode == 0
    except Exception:
        return False


def get_memory_status() -> dict:
    if not IS_WINDOWS:
        return {
            "total_bytes": 0, "available_bytes": 0, "used_bytes": 0,
            "load_pct": 0, "cache_bytes": 0, "commit_total_bytes": 0,
            "commit_limit_bytes": 0, "kernel_paged_bytes": 0,
            "kernel_nonpaged_bytes": 0, "process_count": 0, "thread_count": 0,
        }
    ms = _MEMORYSTATUSEX(dwLength=ctypes.sizeof(_MEMORYSTATUSEX))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))

    pi = _PERFORMANCE_INFORMATION(cb=ctypes.sizeof(_PERFORMANCE_INFORMATION))
    cache_bytes = 0
    commit_total = 0
    commit_limit = int(ms.ullTotalPageFile)
    kernel_paged = 0
    kernel_nonpaged = 0
    proc_count = 0
    thread_count = 0
    if ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
        ps = int(pi.PageSize)
        cache_bytes = int(pi.SystemCache) * ps
        commit_total = int(pi.CommitTotal) * ps
        commit_limit = int(pi.CommitLimit) * ps
        kernel_paged = int(pi.KernelPaged) * ps
        kernel_nonpaged = int(pi.KernelNonpaged) * ps
        proc_count = int(pi.ProcessCount)
        thread_count = int(pi.ThreadCount)

    total = int(ms.ullTotalPhys)
    avail = int(ms.ullAvailPhys)
    used = max(0, total - avail)
    return {
        "total_bytes": total,
        "available_bytes": avail,
        "used_bytes": used,
        "load_pct": int(ms.dwMemoryLoad),
        "cache_bytes": cache_bytes,
        "commit_total_bytes": commit_total,
        "commit_limit_bytes": commit_limit,
        "kernel_paged_bytes": kernel_paged,
        "kernel_nonpaged_bytes": kernel_nonpaged,
        "process_count": proc_count,
        "thread_count": thread_count,
    }


def get_power_status() -> dict:
    if not IS_WINDOWS:
        return {"ac_online": True, "battery_pct": None, "has_battery": False, "energy_saver": False}
    ps = _SYSTEM_POWER_STATUS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
        return {"ac_online": None, "battery_pct": None, "has_battery": False, "energy_saver": False}
    bflag = int(ps.BatteryFlag) & 0xFF
    has_battery = (bflag != 255) and not bool(bflag & 128)
    ac = None if ps.ACLineStatus == 255 else (ps.ACLineStatus == 1)
    if not has_battery and ac is None:
        ac = True
    pct = None if (not has_battery or ps.BatteryLifePercent == 255) else int(ps.BatteryLifePercent)
    return {
        "ac_online": ac,
        "battery_pct": pct,
        "has_battery": has_battery,
        "energy_saver": bool(ps.SystemStatusFlag == 1),
    }


def list_fixed_drives() -> list[str]:
    """Return mounted local fixed drive roots like ['C:\\', 'D:\\'] without probing removable/network media."""
    if not IS_WINDOWS:
        return []
    kernel32 = ctypes.windll.kernel32
    mask = int(kernel32.GetLogicalDrives())
    drives: list[str] = []
    for i in range(26):
        if mask & (1 << i):
            root = f"{chr(ord('A') + i)}:\\"
            if int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))) == DRIVE_FIXED:
                drives.append(root)
    return drives


def get_work_area_size() -> tuple[int, int]:
    """Return primary display usable work area (width, height) excluding taskbar."""
    if not IS_WINDOWS:
        return 1280, 820
    try:
        rect = wt.RECT()
        ok = ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
        if ok:
            w = max(640, int(rect.right - rect.left))
            h = max(480, int(rect.bottom - rect.top))
            return w, h
    except Exception:
        pass
    return 1280, 820


def sample_cpu_counters() -> list[tuple[int, int, int]] | None:
    """Return per-logical-core (idle, kernel, user) raw counters via NTAPI."""
    if not IS_WINDOWS:
        return None
    count = max(os.cpu_count() or 1, 64)
    arr_type = _SYS_PROC_PERF_INFO * count
    buf = arr_type()
    ret_len = wt.ULONG(0)
    status = ctypes.windll.ntdll.NtQuerySystemInformation(
        SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION_CLASS,
        ctypes.byref(buf),
        ctypes.sizeof(buf),
        ctypes.byref(ret_len),
    )
    if status != 0:
        return None
    n = min(count, ret_len.value // ctypes.sizeof(_SYS_PROC_PERF_INFO))
    return [(int(buf[i].IdleTime), int(buf[i].KernelTime), int(buf[i].UserTime)) for i in range(n)]


def enable_privilege(priv_name: str) -> bool:
    if not IS_WINDOWS:
        return False
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    token = wt.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(token)
    ):
        return False
    try:
        luid = _LUID()
        if not advapi32.LookupPrivilegeValueW(None, priv_name, ctypes.byref(luid)):
            return False
        tp = _TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        ok = bool(advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None))
        err = kernel32.GetLastError()
        return ok and err == 0
    finally:
        kernel32.CloseHandle(token)


def nt_memory_list_command(cmd_value: int) -> tuple[bool, int]:
    """Invoke NtSetSystemInformation(SystemMemoryListInformation). Requires Admin."""
    if not IS_WINDOWS:
        return False, -1
    if not is_admin():
        return False, 5
    enable_privilege("SeProfileSingleProcessPrivilege")
    enable_privilege("SeIncreaseQuotaPrivilege")
    cmd = ctypes.c_int(int(cmd_value))
    status = ctypes.windll.ntdll.NtSetSystemInformation(
        SYSTEM_MEMORY_LIST_INFORMATION, ctypes.byref(cmd), ctypes.sizeof(cmd)
    )
    return status == 0, int(status)


def list_processes(include_paths: bool = True) -> list[dict]:
    """Enumerate running processes with working set RAM, optional exe path & priority."""
    if not IS_WINDOWS:
        return []
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == wt.HANDLE(-1).value or snap == -1:
        return []
    out: list[dict] = []
    entry = _PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
    try:
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            name = entry.szExeFile
            mem_bytes = 0
            exe_path = ""
            priority = "normal"
            if pid > 4:
                h = kernel32.OpenProcess(
                    PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
                )
                if not h:
                    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if h:
                    try:
                        pmc = _PROCESS_MEMORY_COUNTERS(cb=ctypes.sizeof(_PROCESS_MEMORY_COUNTERS))
                        if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                            mem_bytes = int(pmc.WorkingSetSize)
                        if include_paths:
                            size = wt.DWORD(1024)
                            buf = ctypes.create_unicode_buffer(1024)
                            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                                exe_path = buf.value
                        pcls = int(kernel32.GetPriorityClass(h))
                        if pcls in CLASS_TO_PRIORITY_NAME:
                            priority = CLASS_TO_PRIORITY_NAME[pcls]
                    finally:
                        kernel32.CloseHandle(h)
            out.append(
                {
                    "pid": pid,
                    "name": name,
                    "name_lower": name.lower(),
                    "ram_bytes": mem_bytes,
                    "exe_path": exe_path,
                    "priority": priority,
                    "protected": is_protected_process(name, pid),
                    "anti_cheat": is_anti_cheat(name),
                }
            )
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return out


def empty_process_working_set(pid: int) -> bool:
    if not IS_WINDOWS or pid <= 4 or pid == os.getpid():
        return False
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_QUOTA, False, int(pid))
    if not h:
        return False
    try:
        return bool(ctypes.windll.psapi.EmptyWorkingSet(h))
    finally:
        kernel32.CloseHandle(h)


def set_process_priority(pid: int, priority_name: str) -> tuple[bool, str | None]:
    """Safely set process priority (never Realtime)."""
    if not IS_WINDOWS:
        return False, "Windows only"
    if priority_name not in PRIORITY_NAME_TO_CLASS:
        return False, f"Disallowed priority: {priority_name}"
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False, "Access denied"
    try:
        ok = bool(kernel32.SetPriorityClass(h, PRIORITY_NAME_TO_CLASS[priority_name]))
        return ok, None if ok else "SetPriorityClass failed"
    finally:
        kernel32.CloseHandle(h)


def get_process_priority(pid: int) -> str | None:
    if not IS_WINDOWS:
        return None
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return None
    try:
        pcls = int(kernel32.GetPriorityClass(h))
        return CLASS_TO_PRIORITY_NAME.get(pcls)
    finally:
        kernel32.CloseHandle(h)


def is_reparse_point_stat(stat_result: os.stat_result) -> bool:
    return bool(int(getattr(stat_result, "st_file_attributes", 0) or 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def clear_readonly(path: str) -> None:
    if not IS_WINDOWS:
        return
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(ctypes.c_wchar_p(path))
        if attrs != 0xFFFFFFFF and (attrs & FILE_ATTRIBUTE_READONLY):
            ctypes.windll.kernel32.SetFileAttributesW(
                ctypes.c_wchar_p(path), attrs & ~FILE_ATTRIBUTE_READONLY
            )
    except OSError:
        pass


def open_in_explorer(path: str) -> tuple[bool, str | None]:
    if not IS_WINDOWS:
        return False, "Windows only"
    norm = os.path.normpath(path)
    if not os.path.exists(norm):
        return False, "Path no longer exists"
    try:
        if os.path.isdir(norm):
            subprocess.Popen(["explorer.exe", norm])
        else:
            subprocess.Popen(["explorer.exe", f"/select,{norm}"])
        return True, None
    except OSError as exc:
        return False, str(exc)


def launch_exe(exe_path: str) -> tuple[bool, str | None]:
    if not IS_WINDOWS:
        return False, "Windows only"
    norm = os.path.normpath(exe_path)
    if not os.path.isfile(norm):
        return False, "Executable not found"
    try:
        subprocess.Popen([norm], cwd=os.path.dirname(norm))
        return True, None
    except OSError as exc:
        return False, str(exc)


def resolve_desktop_dir() -> Path | None:
    """Resolve Desktop folder including OneDrive-redirected / custom locations."""
    if IS_WINDOWS:
        try:
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=CREATE_NO_WINDOW,
            )
            raw = (res.stdout or "").strip()
            if raw and os.path.isdir(raw):
                return Path(raw)
        except Exception:
            pass
    for cand in (
        Path(os.path.expanduser("~")) / "Desktop",
        Path(os.environ.get("OneDrive", "")) / "Desktop" if os.environ.get("OneDrive") else None,
    ):
        if cand is not None and cand.is_dir():
            return cand
    return None


def create_desktop_shortcut(script_path: str, icon_path: str | None = None) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Windows only"
    desktop = resolve_desktop_dir()
    if desktop is None:
        return False, "Could not locate your Desktop folder."
    shortcut = desktop / "GamePulse.lnk"
    if getattr(sys, "frozen", False):
        exe = sys.executable
        args_str = ""
        target_dir = str(Path(exe).resolve().parent)
        icon_loc = f"{exe},0"
    else:
        exe = sys.executable
        if exe.lower().endswith("python.exe"):
            pw = Path(exe).with_name("pythonw.exe")
            if pw.exists():
                exe = str(pw)
        args_str = '"' + str(Path(script_path).resolve()) + '"'
        target_dir = str(Path(script_path).resolve().parent)
        icon_loc = f"{icon_path},0" if (icon_path and os.path.exists(icon_path)) else ""

    def _ps_quote(val: str) -> str:
        return "'" + val.replace("'", "''") + "'"

    lines = [
        "$ws = New-Object -ComObject WScript.Shell",
        f"$s = $ws.CreateShortcut({_ps_quote(str(shortcut))})",
        f"$s.TargetPath = {_ps_quote(exe)}",
        f"$s.Arguments = {_ps_quote(args_str)}",
        f"$s.WorkingDirectory = {_ps_quote(target_dir)}",
        "$s.Description = 'GamePulse - Lightweight Windows game optimizer'",
    ]
    if icon_loc:
        lines.append(f"$s.IconLocation = {_ps_quote(icon_loc)}")
    lines.append("$s.Save()")
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", "; ".join(lines)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        # Set MS-SHLLINK SLDF_RUNAS_USER (0x2000) so the Desktop shortcut launches as Admin by default.
        raw = bytearray(shortcut.read_bytes())
        if len(raw) >= 24 and raw[0] == 0x4C:
            raw[0x15] |= 0x20
            shortcut.write_bytes(bytes(raw))
        return True, str(shortcut)
    except Exception as exc:
        return False, str(exc)


def pick_exe_dialog(initial_dir: str | None = None) -> str | None:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askopenfilename(
            parent=root,
            title="Select game executable (.exe)",
            initialdir=initial_dir or os.path.expanduser("~"),
            filetypes=[("Executables", "*.exe"), ("All files", "*.*")],
        )
        root.destroy()
        return path or None
    except Exception:
        return None
