"""Safe, reversible optimizers for RAM, CPU/Power, GPU/Shaders, and Game Boost."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

if os.name == "nt":
    import winreg
else:  # pragma: no cover
    winreg = None

from .state import (
    append_history,
    load_settings,
    load_snapshot,
    save_snapshot,
)
from .win_api import (
    CREATE_NO_WINDOW,
    IS_WINDOWS,
    MEM_CMD_EMPTY_WORKING_SETS,
    MEM_CMD_FLUSH_MODIFIED,
    MEM_CMD_PURGE_LOW_STANDBY,
    MEM_CMD_PURGE_STANDBY,
    empty_process_working_set,
    get_memory_status,
    get_power_status,
    get_process_priority,
    is_admin,
    is_anti_cheat,
    is_protected_process,
    is_reparse_point_stat,
    clear_readonly,
    launch_exe,
    list_fixed_drives,
    list_processes,
    nt_memory_list_command,
    set_process_priority,
    terminate_process_tree,
)

# Standard Windows Processor Power Management GUIDs
SUB_PROCESSOR = "54533251-82be-4824-96c1-47b60b740d00"
POWER_SETTINGS_META = [
    {
        "alias": "PROCTHROTTLEMIN",
        "guid": "893dee8e-2bef-41e0-89c6-b55d0929964c",
        "label": "Min Processor State",
        "unit": "%",
        "min": 0,
        "max": 100,
        "desc": "Keep low (5%) on Balanced so idle/battery runs cool; raise only if needed on AC.",
    },
    {
        "alias": "PROCTHROTTLEMAX",
        "guid": "bc5038f7-23e0-4960-96da-33abaf5935ec",
        "label": "Max Processor State",
        "unit": "%",
        "min": 50,
        "max": 100,
        "desc": "100% allows full boost clocks; 99% caps turbo boost to lower heat and fan noise.",
    },
    {
        "alias": "CPMINCORES",
        "guid": "0cc5b647-c1df-4637-891a-dec35c318583",
        "label": "Core Parking Min (Class 0)",
        "unit": "%",
        "min": 0,
        "max": 100,
        "desc": "Minimum unparked base/efficiency cores. 100% keeps cores awake for lower latency.",
    },
    {
        "alias": "CPMINCORES1",
        "guid": "0cc5b647-c1df-4637-891a-dec35c318584",
        "label": "Core Parking Min (Class 1)",
        "unit": "%",
        "min": 0,
        "max": 100,
        "desc": "Minimum unparked Performance cores on hybrid CPUs (shown when supported).",
    },
    {
        "alias": "PERFEPP",
        "guid": "36687f9e-e3a5-4dbf-b1dc-15eb381c6863",
        "label": "Energy Perf Preference (EPP)",
        "unit": "%",
        "min": 0,
        "max": 100,
        "desc": "0 = max speed, 50 = balanced, 80+ = quiet/battery (works on Intel & AMD CPPC).",
    },
    {
        "alias": "PERFBOOSTMODE",
        "guid": "be337238-0d82-4146-a960-4f3749d470c7",
        "label": "Processor Boost Mode",
        "unit": "mode",
        "min": 0,
        "max": 6,
        "desc": "0 Disabled, 1 Enabled, 2 Aggressive, 3 Efficient Enabled, 4 Efficient Aggressive.",
    },
]

BOOST_MODE_LABELS = {
    0: "Disabled",
    1: "Enabled",
    2: "Aggressive",
    3: "Efficient Enabled",
    4: "Efficient Aggressive",
    5: "Aggressive At Guaranteed",
    6: "Efficient Aggressive At Guaranteed",
}

POWER_PRESETS = {
    "balanced": {
        "label": "Balanced (Idle / Everyday)",
        "description": "Cool idle clocks with full boost on demand for Intel, AMD, and hybrid CPUs.",
        "ac": {"PROCTHROTTLEMIN": 5, "PROCTHROTTLEMAX": 100, "CPMINCORES": 10, "CPMINCORES1": 10, "PERFEPP": 45, "PERFBOOSTMODE": 2},
        "dc": {"PROCTHROTTLEMIN": 5, "PROCTHROTTLEMAX": 100, "CPMINCORES": 10, "CPMINCORES1": 0, "PERFEPP": 60, "PERFBOOSTMODE": 2},
    },
    "gaming": {
        "label": "Gaming Performance (AC)",
        "description": "Unparked cores and responsive boost on AC without pinning battery at 100%.",
        "ac": {"PROCTHROTTLEMIN": 5, "PROCTHROTTLEMAX": 100, "CPMINCORES": 100, "CPMINCORES1": 100, "PERFEPP": 10, "PERFBOOSTMODE": 2},
        "dc": {"PROCTHROTTLEMIN": 5, "PROCTHROTTLEMAX": 100, "CPMINCORES": 20, "CPMINCORES1": 0, "PERFEPP": 55, "PERFBOOSTMODE": 2},
    },
    "quiet": {
        "label": "Cool / Quiet (Battery)",
        "description": "Lower thermals, fan noise, and power draw while browsing or working.",
        "ac": {"PROCTHROTTLEMIN": 5, "PROCTHROTTLEMAX": 99, "CPMINCORES": 10, "CPMINCORES1": 0, "PERFEPP": 75, "PERFBOOSTMODE": 0},
        "dc": {"PROCTHROTTLEMIN": 5, "PROCTHROTTLEMAX": 99, "CPMINCORES": 5, "CPMINCORES1": 0, "PERFEPP": 85, "PERFBOOSTMODE": 0},
    },
}

BALANCED_GUID = "381b4222-f694-41f0-9685-ff5bb260df2e"

GPU_PREF_KEY = r"Software\Microsoft\DirectX\UserGpuPreferences"
GAME_BAR_KEY = r"Software\Microsoft\GameBar"
HAGS_KEY = r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers"


# ---------------------------------------------------------------------------
# RAM Optimizer (MemReduct-style, safe defaults)
# ---------------------------------------------------------------------------

def optimize_ram(
    trim_working_sets: bool = True,
    flush_modified: bool = False,
    purge_standby: bool = True,
    low_priority_only: bool = False,
    system_empty_working_sets: bool = False,
    exclude_names: set[str] | None = None,
    record_history: bool = True,
    reason: str = "manual",
) -> dict:
    """Safely free RAM and report exact physical available delta."""
    started = time.time()
    before = get_memory_status()
    excluded = {n.lower() for n in (exclude_names or set())}
    admin = is_admin()
    actions: list[str] = []
    warnings: list[str] = []
    trimmed_count = 0

    if trim_working_sets:
        if system_empty_working_sets and admin:
            ok, code = nt_memory_list_command(MEM_CMD_EMPTY_WORKING_SETS)
            if ok:
                actions.append("Emptied working sets (system-wide)")
            else:
                warnings.append(f"System working-set trim failed (NTSTATUS {code:#x})")
        else:
            procs = list_processes(include_paths=False)
            for p in procs:
                if p["protected"] or p["anti_cheat"] or p["name_lower"] in excluded:
                    continue
                if p["ram_bytes"] < 4 * 1024 * 1024:
                    continue
                if empty_process_working_set(p["pid"]):
                    trimmed_count += 1
            actions.append(f"Trimmed {trimmed_count} background app working sets")

    if flush_modified:
        if admin:
            ok, code = nt_memory_list_command(MEM_CMD_FLUSH_MODIFIED)
            if ok:
                actions.append("Flushed modified page list")
            else:
                warnings.append(f"Modified list flush failed (NTSTATUS {code:#x})")
        else:
            warnings.append("Admin required to flush modified page list.")

    if purge_standby:
        if admin:
            cmd = MEM_CMD_PURGE_LOW_STANDBY if low_priority_only else MEM_CMD_PURGE_STANDBY
            ok, code = nt_memory_list_command(cmd)
            if ok:
                actions.append("Purged low-priority standby list" if low_priority_only else "Purged standby cache list")
            else:
                warnings.append(f"Standby purge failed (NTSTATUS {code:#x})")
        else:
            warnings.append("Admin required to purge Windows Standby List (working-set trim still ran).")

    time.sleep(0.25)
    after = get_memory_status()
    freed = max(0, int(after["available_bytes"]) - int(before["available_bytes"]))
    summary = {
        "kind": "ram_clean",
        "reason": reason,
        "duration_ms": int((time.time() - started) * 1000),
        "is_admin": admin,
        "before_available_bytes": before["available_bytes"],
        "after_available_bytes": after["available_bytes"],
        "before_load_pct": before["load_pct"],
        "after_load_pct": after["load_pct"],
        "ram_freed_bytes": freed,
        "trimmed_processes": trimmed_count,
        "actions": actions,
        "warnings": warnings,
    }
    if record_history:
        append_history(summary)
    return summary


# ---------------------------------------------------------------------------
# CPU & Power Tuner (QuickCPU-style via powercfg)
# ---------------------------------------------------------------------------

_GUID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")
_HEX_VAL_RE = re.compile(r":\s*0x([0-9a-fA-F]+)\s*$")
_ALIAS_MAP = {m["guid"].lower(): m["alias"] for m in POWER_SETTINGS_META}


def parse_power_schemes(output: str) -> list[dict]:
    """Parse `powercfg /list` in any Windows display language."""
    schemes: list[dict] = []
    pat = re.compile(
        r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s*\((.+?)\)\s*(\*)?\s*$"
    )
    for line in (output or "").splitlines():
        m = pat.search(line)
        if m:
            schemes.append(
                {
                    "guid": m.group(1).lower(),
                    "name": m.group(2).strip(),
                    "active": bool(m.group(3)),
                }
            )
    return schemes


def parse_processor_settings(output: str) -> dict[str, dict]:
    """Parse `powercfg /qh <scheme> SUB_PROCESSOR` in any Windows display language."""
    by_guid: dict[str, dict] = {}
    current_guid = ""
    current_alias = ""
    current_ac: int | None = None
    current_dc: int | None = None
    block_hex_vals: list[int] = []

    def _flush() -> None:
        if current_guid:
            gl = current_guid.lower()
            ac = current_ac
            dc = current_dc
            # Locale-agnostic fallback: in every Windows language, AC and DC current
            # indices are the final two 0x... lines of each setting block.
            if ac is None and dc is None and len(block_hex_vals) >= 2:
                ac, dc = block_hex_vals[-2], block_hex_vals[-1]
            alias = (current_alias or _ALIAS_MAP.get(gl, "")).upper()
            rec = {"guid": gl, "alias": alias, "ac": ac, "dc": dc}
            by_guid[gl] = rec
            if alias:
                by_guid[alias] = rec

    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m_guid = _GUID_RE.search(line)
        # Skip subgroup GUID lines and scheme header lines (which end with "(name)" on column 0).
        if m_guid and (raw.startswith("    ") or "Power Setting GUID:" in line):
            found_guid = m_guid.group(1).lower()
            if found_guid != SUB_PROCESSOR.lower():
                _flush()
                current_guid = found_guid
                current_alias = ""
                current_ac = None
                current_dc = None
                block_hex_vals = []
                continue
        if m_guid and found_guid_is_header(raw, line, m_guid.group(1)):
            continue
        if not current_guid:
            continue
        m_alias = re.match(r"GUID Alias:\s*([A-Za-z0-9_]+)", line)
        if m_alias:
            current_alias = m_alias.group(1)
            continue
        m_ac = re.match(r"Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)", line)
        if m_ac:
            current_ac = int(m_ac.group(1), 16)
            continue
        m_dc = re.match(r"Current DC Power Setting Index:\s*0x([0-9a-fA-F]+)", line)
        if m_dc:
            current_dc = int(m_dc.group(1), 16)
            continue
        m_hex = _HEX_VAL_RE.search(line)
        if m_hex:
            block_hex_vals.append(int(m_hex.group(1), 16))
    _flush()
    return by_guid


def found_guid_is_header(raw: str, stripped: str, guid: str) -> bool:
    return guid.lower() == SUB_PROCESSOR.lower() or not raw.startswith(" ")


def _run_powercfg(args: list[str]) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Windows only"
    try:
        res = subprocess.run(
            ["powercfg", *args],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        return res.returncode == 0, (res.stdout or "") + (res.stderr or "")
    except Exception as exc:
        return False, str(exc)


def list_power_schemes() -> list[dict]:
    ok, out = _run_powercfg(["/list"])
    return parse_power_schemes(out) if ok else []


def get_active_power_scheme() -> dict | None:
    schemes = list_power_schemes()
    for s in schemes:
        if s["active"]:
            return s
    return schemes[0] if schemes else None


def get_power_state() -> dict:
    schemes = list_power_schemes()
    active = next((s for s in schemes if s["active"]), None)
    ok, out = _run_powercfg(["/qh", "SCHEME_CURRENT", SUB_PROCESSOR])
    parsed = parse_processor_settings(out) if ok else {}
    pwr_hw = get_power_status()

    settings_out: list[dict] = []
    for meta in POWER_SETTINGS_META:
        found = parsed.get(meta["alias"]) or parsed.get(meta["guid"].lower())
        item = {
            **meta,
            "supported": found is not None,
            "ac": found["ac"] if found else None,
            "dc": found["dc"] if found else None,
        }
        if meta["alias"] == "PERFBOOSTMODE":
            item["choices"] = [{"value": k, "label": v} for k, v in BOOST_MODE_LABELS.items()]
        settings_out.append(item)

    warnings: list[str] = []
    if pwr_hw.get("has_battery") and active:
        min_s = next((x for x in settings_out if x["alias"] == "PROCTHROTTLEMIN"), None)
        if min_s and (min_s["dc"] or 0) >= 80:
            warnings.append(
                f"{active['name']} pins Min Processor State to {min_s['dc']}% on battery — switch to Balanced when not gaming."
            )

    presets = [
        {"id": pid, "label": p["label"], "description": p["description"], "ac": p["ac"], "dc": p["dc"]}
        for pid, p in POWER_PRESETS.items()
    ]
    return {
        "schemes": schemes,
        "active_scheme": active,
        "settings": settings_out,
        "presets": presets,
        "warnings": warnings,
    }


def set_active_power_scheme(guid: str) -> tuple[bool, str]:
    clean = (guid or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", clean):
        return False, "Invalid power scheme GUID"
    ok, out = _run_powercfg(["/setactive", clean])
    return ok, out.strip() or ("Switched power plan." if ok else "powercfg failed")


def ensure_gamepulse_scheme() -> tuple[str | None, str | None]:
    """Ensure a dedicated GamePulse Performance scheme exists without breaking Balanced."""
    schemes = list_power_schemes()
    existing = next((s for s in schemes if "gamepulse" in s["name"].lower()), None)
    if existing:
        return existing["guid"], None
    ok, out = _run_powercfg(["/duplicatescheme", BALANCED_GUID])
    if not ok:
        # Try duplicating current active scheme as fallback
        active = next((s for s in schemes if s["active"]), None)
        if not active:
            return None, "Could not duplicate a base power scheme."
        ok, out = _run_powercfg(["/duplicatescheme", active["guid"]])
        if not ok:
            return None, out.strip() or "Failed to duplicate scheme."
    m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", out)
    if not m:
        return None, "Created power scheme, but could not parse GUID."
    new_guid = m.group(1).lower()
    _run_powercfg(["/changename", new_guid, "GamePulse Performance", "Managed by GamePulse for gaming AC workloads."])
    return new_guid, None


def apply_cpu_setting(alias_or_guid: str, ac_val: int | None = None, dc_val: int | None = None, scheme_guid: str = "SCHEME_CURRENT") -> tuple[bool, str]:
    meta = next(
        (m for m in POWER_SETTINGS_META if m["alias"].lower() == alias_or_guid.lower() or m["guid"].lower() == alias_or_guid.lower()),
        None,
    )
    if not meta:
        return False, f"Unknown setting: {alias_or_guid}"
    msgs: list[str] = []
    if ac_val is not None:
        v = max(meta["min"], min(meta["max"], int(ac_val)))
        ok, out = _run_powercfg(["/setacvalueindex", scheme_guid, SUB_PROCESSOR, meta["guid"], str(v)])
        if not ok:
            return False, out.strip() or f"Failed to set AC {meta['alias']}"
        msgs.append(f"AC={v}")
    if dc_val is not None:
        v = max(meta["min"], min(meta["max"], int(dc_val)))
        ok, out = _run_powercfg(["/setdcvalueindex", scheme_guid, SUB_PROCESSOR, meta["guid"], str(v)])
        if not ok:
            return False, out.strip() or f"Failed to set DC {meta['alias']}"
        msgs.append(f"DC={v}")
    ok_act, out_act = _run_powercfg(["/setactive", scheme_guid])
    if not ok_act:
        return False, out_act.strip() or "Failed to re-apply scheme"
    return True, f"{meta['label']} updated ({', '.join(msgs)})."


def apply_power_preset(preset_id: str) -> dict:
    if preset_id not in POWER_PRESETS:
        return {"ok": False, "error": f"Unknown preset: {preset_id}"}
    preset = POWER_PRESETS[preset_id]
    if preset_id == "balanced":
        schemes = list_power_schemes()
        bal = next(
            (s for s in schemes if s["guid"] == BALANCED_GUID or "balanced" in s["name"].lower()),
            None,
        )
        target_guid = bal["guid"] if bal else BALANCED_GUID
        ok, msg = set_active_power_scheme(target_guid)
        if not ok:
            return {"ok": False, "error": msg}
        return {"ok": True, "preset": preset_id, "scheme_guid": target_guid, "message": "Switched to Windows Balanced power plan.", "state": get_power_state()}

    scheme_guid, err = ensure_gamepulse_scheme()
    used_fallback = False
    if not scheme_guid:
        # Modern Standby / OEM-locked Windows laptops may refuse scheme duplication;
        # fall back gracefully to tuning the active scheme directly.
        active = get_active_power_scheme()
        if not active:
            return {"ok": False, "error": err or "Could not prepare GamePulse scheme."}
        scheme_guid = active["guid"]
        used_fallback = True
    applied: list[str] = []
    skipped: list[str] = []
    for meta in POWER_SETTINGS_META:
        alias = meta["alias"]
        ac_v = preset["ac"].get(alias)
        dc_v = preset["dc"].get(alias)
        if ac_v is None and dc_v is None:
            continue
        ok, _ = apply_cpu_setting(alias, ac_val=ac_v, dc_val=dc_v, scheme_guid=scheme_guid)
        if ok:
            applied.append(alias)
        else:
            skipped.append(alias)
    set_active_power_scheme(scheme_guid)
    target_name = "active power plan" if used_fallback else "GamePulse Performance plan"
    return {
        "ok": True,
        "preset": preset_id,
        "scheme_guid": scheme_guid,
        "applied": applied,
        "skipped": skipped,
        "message": f"Applied {preset['label']} to {target_name}.",
        "state": get_power_state(),
    }


# ---------------------------------------------------------------------------
# GPU, Shader Caches, Windows Gaming Flags & Universal Game Auto-Discovery
# ---------------------------------------------------------------------------

def shader_cache_specs() -> list[dict]:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    local_low = str(Path.home() / "AppData" / "LocalLow")
    return [
        {
            "id": "nvidia_dxcache",
            "vendor": "nvidia",
            "name": "NVIDIA DXCache",
            "paths": [
                os.path.join(local, "NVIDIA", "DXCache"),
                os.path.join(local_low, "NVIDIA", "PerDriverVersion", "DXCache"),
            ],
            "description": "Compiled DirectX shader cache from the NVIDIA driver.",
        },
        {
            "id": "nvidia_glcache",
            "vendor": "nvidia",
            "name": "NVIDIA GLCache",
            "paths": [os.path.join(local, "NVIDIA", "GLCache")],
            "description": "Compiled OpenGL / Vulkan shader cache from the NVIDIA driver.",
        },
        {
            "id": "nvidia_legacy_cache",
            "vendor": "nvidia",
            "name": "NVIDIA Legacy Cache (NV_Cache)",
            "paths": [os.path.join(local, "NVIDIA Corporation", "NV_Cache")],
            "description": "Legacy NVIDIA driver compiled shader cache.",
        },
        {
            "id": "amd_dxcache",
            "vendor": "amd",
            "name": "AMD DirectX Cache",
            "paths": [
                os.path.join(local, "AMD", "DxCache"),
                os.path.join(local, "AMD", "DxcCache"),
            ],
            "description": "Compiled DirectX shader cache from AMD Adrenalin.",
        },
        {
            "id": "amd_glvkcache",
            "vendor": "amd",
            "name": "AMD OpenGL / Vulkan Cache",
            "paths": [
                os.path.join(local, "AMD", "GLCache"),
                os.path.join(local, "AMD", "OglCache"),
                os.path.join(local, "AMD", "VkCache"),
            ],
            "description": "Compiled OpenGL and Vulkan shader caches from AMD Adrenalin.",
        },
        {
            "id": "dx_cache",
            "vendor": "shared",
            "name": "DirectX Shader Cache (D3DSCache)",
            "paths": [
                os.path.join(local, "D3DSCache"),
                os.path.join(local, "Microsoft", "DirectX Shader Cache"),
            ],
            "description": "Windows shared Direct3D compiled shader cache.",
        },
        {
            "id": "intel_cache",
            "vendor": "intel",
            "name": "Intel Shader Cache",
            "paths": [
                os.path.join(local, "Intel", "ShaderCache"),
                os.path.join(local_low, "Intel", "ShaderCache"),
            ],
            "description": "Intel Arc / Iris / UHD compiled shader cache.",
        },
    ]


def _scan_dir_safe(root: str) -> tuple[int, int, int]:
    total = 0
    files = 0
    locked = 0
    if not os.path.isdir(root):
        return 0, 0, 0
    try:
        root_st = os.lstat(root)
        if is_reparse_point_stat(root_st):
            return 0, 0, 0
    except OSError:
        return 0, 0, 0

    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except OSError:
            locked += 1
            continue
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    locked += 1
                    continue
                if is_reparse_point_stat(st):
                    continue
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                else:
                    total += int(st.st_size)
                    files += 1
    return total, files, locked


def _is_strictly_inside_root(target: str, root: str) -> bool:
    try:
        rr = os.path.normcase(os.path.realpath(root))
        rt = os.path.normcase(os.path.realpath(target))
        return os.path.commonpath([rr, rt]) == rr and rt != rr
    except (ValueError, OSError):
        return False


def clear_shader_dir_safe(root: str) -> dict:
    """Delete files strictly inside a shader cache root without following links."""
    freed = 0
    deleted = 0
    skipped = 0
    norm_root = os.path.normpath(root)
    if not os.path.isdir(norm_root):
        return {"bytes_freed": 0, "files_deleted": 0, "files_skipped": 0}
    try:
        if is_reparse_point_stat(os.lstat(norm_root)):
            return {"bytes_freed": 0, "files_deleted": 0, "files_skipped": 0}
    except OSError:
        return {"bytes_freed": 0, "files_deleted": 0, "files_skipped": 0}

    for dirpath, _dirnames, filenames in os.walk(norm_root, topdown=False, followlinks=False):
        try:
            if is_reparse_point_stat(os.lstat(dirpath)):
                continue
        except OSError:
            continue
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            if not _is_strictly_inside_root(fpath, norm_root):
                skipped += 1
                continue
            try:
                st = os.lstat(fpath)
                if is_reparse_point_stat(st):
                    skipped += 1
                    continue
                sz = int(st.st_size)
                clear_readonly(fpath)
                os.unlink(fpath)
                freed += sz
                deleted += 1
            except OSError:
                skipped += 1
    return {"bytes_freed": freed, "files_deleted": deleted, "files_skipped": skipped}


def scan_shader_caches() -> dict:
    items: list[dict] = []
    grand = 0
    for spec in shader_cache_specs():
        sz = 0
        cnt = 0
        lck = 0
        exists = False
        for p in spec["paths"]:
            if os.path.isdir(p):
                exists = True
                s, c, l = _scan_dir_safe(p)
                sz += s
                cnt += c
                lck += l
        grand += sz
        items.append({**spec, "exists": exists, "total_bytes": sz, "file_count": cnt, "locked_count": lck})
    return {"total_bytes": grand, "items": items}


def clear_shader_caches(cache_ids: list[str], record_history: bool = True) -> dict:
    specs = {s["id"]: s for s in shader_cache_specs()}
    total_freed = 0
    total_deleted = 0
    total_skipped = 0
    per_item: list[dict] = []
    for cid in cache_ids:
        spec = specs.get(cid)
        if not spec:
            continue
        f = d = s = 0
        for p in spec["paths"]:
            r = clear_shader_dir_safe(p)
            f += r["bytes_freed"]
            d += r["files_deleted"]
            s += r["files_skipped"]
        total_freed += f
        total_deleted += d
        total_skipped += s
        per_item.append({"id": cid, "name": spec["name"], "bytes_freed": f, "files_deleted": d, "files_skipped": s})
    summary = {
        "kind": "shader_clean",
        "shader_freed_bytes": total_freed,
        "files_deleted": total_deleted,
        "files_skipped": total_skipped,
        "items": per_item,
        "caches": scan_shader_caches(),
    }
    if record_history and total_deleted > 0:
        append_history(summary)
    return summary


def parse_dx_tokens(raw: str) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for part in (raw or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                tokens[k] = v.strip()
    return tokens


def format_dx_tokens(tokens: dict[str, str]) -> str:
    return "".join(f"{k}={v};" for k, v in tokens.items())


def get_gaming_flags() -> dict:
    flags = {
        "game_mode": None,
        "hags": None,
        "windowed_optimizations": None,
        "hags_needs_admin": not is_admin(),
    }
    if not IS_WINDOWS:
        return flags
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GAME_BAR_KEY) as k:
            val, _ = winreg.QueryValueEx(k, "AutoGameModeEnabled")
            flags["game_mode"] = bool(int(val))
    except OSError:
        flags["game_mode"] = True  # Windows 11 default
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, HAGS_KEY) as k:
            val, _ = winreg.QueryValueEx(k, "HwSchMode")
            flags["hags"] = (int(val) == 2)
    except OSError:
        flags["hags"] = None  # Default / driver-managed
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
            raw, _ = winreg.QueryValueEx(k, "DirectXUserGlobalSettings")
            tokens = parse_dx_tokens(str(raw))
            if "SwapEffectUpgradeEnable" in tokens:
                flags["windowed_optimizations"] = (tokens["SwapEffectUpgradeEnable"] == "1")
            else:
                flags["windowed_optimizations"] = True  # Windows 11 default
    except OSError:
        flags["windowed_optimizations"] = True
    return flags


def set_gaming_flag(flag: str, enabled: bool) -> tuple[bool, str]:
    if not IS_WINDOWS:
        return False, "Windows only"
    try:
        if flag == "game_mode":
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, GAME_BAR_KEY) as k:
                winreg.SetValueEx(k, "AutoGameModeEnabled", 0, winreg.REG_DWORD, 1 if enabled else 0)
                winreg.SetValueEx(k, "AllowAutoGameMode", 0, winreg.REG_DWORD, 1 if enabled else 0)
            return True, f"Windows Game Mode turned {'ON' if enabled else 'OFF'}."
        if flag == "windowed_optimizations":
            tokens: dict[str, str] = {}
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
                    raw, _ = winreg.QueryValueEx(k, "DirectXUserGlobalSettings")
                    tokens = parse_dx_tokens(str(raw))
            except OSError:
                pass
            tokens["SwapEffectUpgradeEnable"] = "1" if enabled else "0"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
                winreg.SetValueEx(k, "DirectXUserGlobalSettings", 0, winreg.REG_SZ, format_dx_tokens(tokens))
            return True, f"Windowed Game Optimizations turned {'ON' if enabled else 'OFF'}."
        if flag == "hags":
            if not is_admin():
                return False, "Admin rights required to change Hardware-Accelerated GPU Scheduling (HAGS)."
            with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, HAGS_KEY) as k:
                winreg.SetValueEx(k, "HwSchMode", 0, winreg.REG_DWORD, 2 if enabled else 1)
            return True, f"HAGS set to {'ON' if enabled else 'OFF'}. Restart Windows to apply."
        return False, f"Unknown flag: {flag}"
    except OSError as exc:
        return False, str(exc)


def get_exe_gpu_pref(exe_path: str) -> int | None:
    if not IS_WINDOWS:
        return None
    norm = os.path.normpath(exe_path)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
            val, _ = winreg.QueryValueEx(k, norm)
            tokens = parse_dx_tokens(str(val))
            if "GpuPreference" in tokens:
                return int(tokens["GpuPreference"])
    except (OSError, ValueError):
        pass
    return None


def set_exe_gpu_pref(exe_path: str, pref: int) -> tuple[bool, str]:
    """pref: 0=Auto, 1=Power saving (iGPU), 2=High performance (dGPU / RTX 5060)."""
    if not IS_WINDOWS:
        return False, "Windows only"
    if pref not in (0, 1, 2):
        return False, "Invalid GPU preference."
    norm = os.path.normpath(exe_path)
    try:
        tokens: dict[str, str] = {}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
                val, _ = winreg.QueryValueEx(k, norm)
                tokens = parse_dx_tokens(str(val))
        except OSError:
            pass
        tokens["GpuPreference"] = str(pref)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
            winreg.SetValueEx(k, norm, 0, winreg.REG_SZ, format_dx_tokens(tokens))
        label = {0: "Windows Auto", 1: "Power Saving (iGPU)", 2: "High Performance (dGPU)"}[pref]
        return True, f"Set {os.path.basename(norm)} to {label}."
    except OSError as exc:
        return False, str(exc)


def parse_steam_library_folders(vdf_text: str) -> list[str]:
    """Extract all Steam library root paths from libraryfolders.vdf (old or new format)."""
    paths: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r'"path"\s+"([^"]+)"', vdf_text or "", flags=re.IGNORECASE):
        raw = m.group(1).replace("\\\\", "\\").strip()
        if raw:
            norm = os.path.normpath(raw)
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                paths.append(norm)
    return paths


def parse_steam_appmanifest(acf_text: str) -> tuple[str | None, str | None, str | None]:
    """Return (appid, friendly_name, installdir) from a Steam appmanifest_*.acf file."""
    appid = re.search(r'"appid"\s+"([^"]+)"', acf_text or "", flags=re.IGNORECASE)
    name = re.search(r'"name"\s+"([^"]+)"', acf_text or "", flags=re.IGNORECASE)
    inst = re.search(r'"installdir"\s+"([^"]+)"', acf_text or "", flags=re.IGNORECASE)
    return (
        appid.group(1).strip() if appid else None,
        name.group(1).strip() if name else None,
        inst.group(1).strip() if inst else None,
    )


def parse_epic_manifest(data: dict) -> dict | None:
    """Extract name and executable path from an Epic Games Launcher .item manifest dict."""
    if not isinstance(data, dict):
        return None
    install_loc = str(data.get("InstallLocation") or "").strip()
    launch_exe = str(data.get("LaunchExecutable") or "").strip()
    display_name = str(data.get("DisplayName") or "").strip()
    if not install_loc or not launch_exe:
        return None
    if not launch_exe.lower().endswith(".exe"):
        return None
    full = os.path.normpath(os.path.join(install_loc, launch_exe))
    return {"name": display_name or Path(full).stem, "exe_path": full}


def _find_main_exe(game_dir: Path, skip_words: tuple[str, ...]) -> Path | None:
    candidates: list[Path] = []
    try:
        for root_p, dirs, files in os.walk(game_dir):
            depth = len(Path(root_p).relative_to(game_dir).parts)
            if depth > 4:
                dirs[:] = []
                continue
            for fn in files:
                low = fn.lower()
                if not low.endswith(".exe"):
                    continue
                if any(w in low for w in skip_words):
                    continue
                fp = Path(root_p) / fn
                try:
                    sz = fp.stat().st_size
                except OSError:
                    continue
                if sz >= 1024 * 1024:
                    candidates.append(fp)
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(
        key=lambda p: (1 if "shipping" in p.name.lower() else 0, p.stat().st_size),
        reverse=True,
    )
    return candidates[0]


def _steam_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        if not p:
            return
        norm = os.path.normpath(p.replace("/", "\\"))
        key = os.path.normcase(norm)
        if key not in seen and os.path.isdir(norm):
            seen.add(key)
            roots.append(Path(norm))

    if IS_WINDOWS and winreg is not None:
        for hive, sub, val in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    _add(str(winreg.QueryValueEx(k, val)[0]))
            except OSError:
                continue

    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            _add(os.path.join(base, "Steam"))

    # Expand all libraries listed in libraryfolders.vdf
    for root in list(roots):
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                txt = vdf.read_text(encoding="utf-8", errors="ignore")
                for lib in parse_steam_library_folders(txt):
                    _add(lib)
            except OSError:
                continue
    return roots


_GAME_SKIP_WORDS = (
    "crash", "unins", "setup", "redist", "vc_redist", "updater", "bootstrap",
    "launcher_helper", "dxsetup", "anticheat", "easyanticheat", "battleye",
    "beclient", "webview", "cefprocess", "dotnet", "physx", "unitycrash",
    "riotclient", "ubisoftconnect", "upc.exe", "eadesktop", "ealauncher",
    "eadestage", "origin.exe", "battle.net", "steamwebhelper", "steamerrorreporter",
    "epicgameslauncher", "epicwebhelper", "galaxyclient", "xboxpcapp",
    "gameservices", "prereq", "bugsplat", "errorhandler",
)

_GAME_DIR_MARKERS = (
    ("\\steamapps\\common\\", "steam"),
    ("\\epic games\\", "epic"),
    ("\\gog galaxy\\games\\", "gog"),
    ("\\xboxgames\\", "xbox"),
    ("\\riot games\\", "riot"),
    ("\\ubisoft game launcher\\games\\", "ubisoft"),
    ("\\ea games\\", "ea"),
    ("\\origin games\\", "ea"),
    ("\\battle.net\\", "bnet"),
)


def parse_riot_installs(data: dict) -> list[str]:
    """Extract Riot game root directories from RiotClientInstalls.json."""
    if not isinstance(data, dict):
        return []
    roots: list[str] = []
    associated = data.get("associated_client")
    if isinstance(associated, dict):
        for k in associated:
            p = str(k or "").strip()
            if p:
                roots.append(os.path.normpath(p))
    return roots


def _scan_generic_game_folder(folder: Path, source: str, skip_words: tuple[str, ...], discovered: dict[str, dict]) -> None:
    if not folder.is_dir():
        return
    skip_dirs = ("common", "support", "cache", "logs", "temp", "riot client", "ubisoft connect", "launcher", "installer")
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return
    for gdir in entries:
        if not gdir.is_dir():
            continue
        if gdir.name.lower() in skip_dirs:
            continue
        chosen_path = _find_main_exe(gdir / "Content" if (gdir / "Content").is_dir() else gdir, skip_words)
        if chosen_path is None:
            continue
        chosen = os.path.normpath(str(chosen_path))
        key = os.path.normcase(chosen)
        if key not in discovered:
            discovered[key] = {
                "name": gdir.name,
                "exe_path": chosen,
                "exe_name": chosen_path.name.lower(),
                "source": source,
                "gpu_pref": get_exe_gpu_pref(chosen),
            }


def merge_discovered_games(
    existing_games: list[dict],
    discovered_games: list[dict],
    removed_paths: list[str] | None = None,
) -> tuple[list[dict], int]:
    """Auto-merge newly discovered games into saved list without re-adding removed games."""
    removed_set = {os.path.normcase(os.path.normpath(p)) for p in (removed_paths or []) if p}
    merged: list[dict] = []
    seen_paths: set[str] = set()
    for g in existing_games or []:
        ep = str(g.get("exe_path") or "").strip()
        if not ep:
            continue
        key = os.path.normcase(os.path.normpath(ep))
        if key not in seen_paths:
            seen_paths.add(key)
            merged.append(g)

    added = 0
    for d in discovered_games or []:
        ep = str(d.get("exe_path") or "").strip()
        if not ep:
            continue
        norm = os.path.normpath(ep)
        key = os.path.normcase(norm)
        if key in seen_paths or key in removed_set:
            continue
        seen_paths.add(key)
        merged.append(
            {
                "name": str(d.get("name") or Path(norm).stem),
                "exe_path": norm,
                "exe_name": os.path.basename(norm).lower(),
                "source": str(d.get("source") or "auto"),
                "auto_boost": True,
                "prefer_dgpu": True,
            }
        )
        added += 1
    return merged, added


def _name_from_game_path(exe_path: str) -> tuple[str, str] | None:
    low_norm = os.path.normpath(exe_path).lower()
    for marker, source in _GAME_DIR_MARKERS:
        idx = low_norm.find(marker)
        if idx >= 0:
            after = os.path.normpath(exe_path)[idx + len(marker):]
            parts = [p for p in after.split("\\") if p]
            if parts:
                return parts[0], source
    return None


def detect_running_game(
    procs: list[dict],
    saved_games: list[dict],
    discovered_games: list[dict] | None = None,
) -> dict | None:
    """Detect a running game automatically from saved list, discovered list, or library folder path."""
    saved_map: dict[str, dict] = {}
    for g in saved_games or []:
        en = str(g.get("exe_name") or "").strip().lower()
        if en:
            saved_map[en] = g

    disc_map: dict[str, dict] = {}
    for d in discovered_games or []:
        en = str(d.get("exe_name") or "").strip().lower()
        if en and en not in saved_map:
            disc_map[en] = d

    # 1. Exact saved game match (highest priority)
    for p in procs:
        low = p["name_lower"]
        if low in saved_map:
            g = saved_map[low]
            return {
                "name": g["name"],
                "exe_name": low,
                "exe_path": g.get("exe_path") or p.get("exe_path") or "",
                "source": g.get("source") or "saved",
                "saved": True,
                "auto_boost": bool(g.get("auto_boost", True)),
            }

    # 2. Discovered installed game match
    for p in procs:
        low = p["name_lower"]
        if low in disc_map:
            d = disc_map[low]
            return {
                "name": d["name"],
                "exe_name": low,
                "exe_path": d.get("exe_path") or p.get("exe_path") or "",
                "source": d.get("source") or "auto",
                "saved": False,
                "auto_boost": False,
            }

    # 3. Live path heuristic for games launched straight from any major game library
    for p in procs:
        if p.get("protected") or p.get("anti_cheat"):
            continue
        low = p["name_lower"]
        if any(w in low for w in _GAME_SKIP_WORDS):
            continue
        ep = str(p.get("exe_path") or "").strip()
        if not ep:
            continue
        hit = _name_from_game_path(ep)
        if hit is not None:
            game_name, source = hit
            return {
                "name": game_name,
                "exe_name": low,
                "exe_path": ep,
                "source": source,
                "saved": False,
                "auto_boost": False,
            }
    return None


def discover_installed_games() -> list[dict]:
    """Discover installed games across DirectX, Steam, Epic, GOG, Xbox, Ubisoft, EA, Battle.net, and Riot."""
    discovered: dict[str, dict] = {}
    skip_words = _GAME_SKIP_WORDS
    skip_steam_dirs = ("steamworks shared", "steam controller configs", "steamlinuxruntime", "proton ")

    # 1. DirectX UserGpuPreferences (covers any launcher or manually configured game)
    if IS_WINDOWS and winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY) as k:
                idx = 0
                while True:
                    try:
                        name, data, _ = winreg.EnumValue(k, idx)
                        idx += 1
                    except OSError:
                        break
                    if name == "DirectXUserGlobalSettings":
                        continue
                    norm = os.path.normpath(name)
                    if not norm.lower().endswith(".exe") or not os.path.isfile(norm):
                        continue
                    low_base = os.path.basename(norm).lower()
                    if any(w in low_base for w in skip_words):
                        continue
                    tokens = parse_dx_tokens(str(data))
                    gpu_pref = int(tokens["GpuPreference"]) if tokens.get("GpuPreference", "").isdigit() else None
                    m_steam = re.search(r"steamapps[\\/]+common[\\/]+([^\\/]+)", norm, flags=re.IGNORECASE)
                    if m_steam:
                        stem = m_steam.group(1)
                    else:
                        stem = Path(norm).parent.name if "binaries" not in norm.lower() else Path(norm).parents[2].name
                        if stem.lower() in ("bin", "windows", "x64", "win64"):
                            stem = Path(norm).stem
                    key = os.path.normcase(norm)
                    discovered[key] = {
                        "name": stem,
                        "exe_path": norm,
                        "exe_name": low_base,
                        "source": "steam" if "steamapps" in norm.lower() else "windows",
                        "gpu_pref": gpu_pref,
                    }
        except OSError:
            pass

    # 2. Steam libraries across every drive (with real game titles from appmanifest_*.acf)
    for steam_root in _steam_roots():
        steamapps = steam_root / "steamapps"
        common_dir = steamapps / "common"
        friendly_by_dir: dict[str, str] = {}
        if steamapps.is_dir():
            for acf in steamapps.glob("appmanifest_*.acf"):
                try:
                    appid, nm, inst = parse_steam_appmanifest(acf.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    continue
                if appid == "228980" or not inst:
                    continue
                if nm and ("redistributable" in nm.lower() or "steamworks" in nm.lower()):
                    continue
                friendly_by_dir[inst.lower()] = nm or inst

        if not common_dir.is_dir():
            continue
        for game_dir in sorted(common_dir.iterdir()):
            if not game_dir.is_dir():
                continue
            dl = game_dir.name.lower()
            if any(dl.startswith(s) or dl == s for s in skip_steam_dirs):
                continue
            chosen_path = _find_main_exe(game_dir, skip_words)
            if chosen_path is None:
                continue
            chosen = os.path.normpath(str(chosen_path))
            key = os.path.normcase(chosen)
            friendly = friendly_by_dir.get(dl, game_dir.name)
            if key not in discovered:
                discovered[key] = {
                    "name": friendly,
                    "exe_path": chosen,
                    "exe_name": chosen_path.name.lower(),
                    "source": "steam",
                    "gpu_pref": get_exe_gpu_pref(chosen),
                }
            elif discovered[key]["name"].lower() == dl and friendly != game_dir.name:
                discovered[key]["name"] = friendly

    # 3. Epic Games Launcher manifests
    prog_data = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    epic_dir = Path(prog_data) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
    if epic_dir.is_dir():
        for item_file in sorted(epic_dir.glob("*.item")):
            try:
                parsed = parse_epic_manifest(json.loads(item_file.read_text(encoding="utf-8", errors="ignore")))
            except (OSError, json.JSONDecodeError):
                continue
            if not parsed or not os.path.isfile(parsed["exe_path"]):
                continue
            key = os.path.normcase(parsed["exe_path"])
            if key not in discovered:
                discovered[key] = {
                    "name": parsed["name"],
                    "exe_path": parsed["exe_path"],
                    "exe_name": os.path.basename(parsed["exe_path"]).lower(),
                    "source": "epic",
                    "gpu_pref": get_exe_gpu_pref(parsed["exe_path"]),
                }

    # 4. GOG Galaxy registry entries
    if IS_WINDOWS and winreg is not None:
        for gog_key in (r"SOFTWARE\WOW6432Node\GOG.com\Games", r"SOFTWARE\GOG.com\Games"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, gog_key) as rk:
                    idx = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(rk, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(rk, sub) as gk:
                                gname = str(winreg.QueryValueEx(gk, "gameName")[0]).strip()
                                exe = str(winreg.QueryValueEx(gk, "exe")[0]).strip()
                        except OSError:
                            continue
                        norm = os.path.normpath(exe)
                        if not norm.lower().endswith(".exe") or not os.path.isfile(norm):
                            continue
                        key = os.path.normcase(norm)
                        if key not in discovered:
                            discovered[key] = {
                                "name": gname or Path(norm).stem,
                                "exe_path": norm,
                                "exe_name": os.path.basename(norm).lower(),
                                "source": "gog",
                                "gpu_pref": get_exe_gpu_pref(norm),
                            }
            except OSError:
                continue

    # 5. Xbox / PC Game Pass + Ubisoft, EA, Riot, Battle.net across fixed drives
    pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    for drive in list_fixed_drives():
        _scan_generic_game_folder(Path(drive) / "XboxGames", "xbox", skip_words, discovered)
        _scan_generic_game_folder(Path(drive) / "Riot Games", "riot", skip_words, discovered)
        _scan_generic_game_folder(Path(drive) / "EA Games", "ea", skip_words, discovered)
        _scan_generic_game_folder(Path(drive) / "Origin Games", "ea", skip_words, discovered)

    _scan_generic_game_folder(Path(pf86) / "Ubisoft" / "Ubisoft Game Launcher" / "games", "ubisoft", skip_words, discovered)
    _scan_generic_game_folder(Path(pf) / "Ubisoft" / "Ubisoft Game Launcher" / "games", "ubisoft", skip_words, discovered)
    _scan_generic_game_folder(Path(pf) / "EA Games", "ea", skip_words, discovered)
    _scan_generic_game_folder(Path(pf86) / "Origin Games", "ea", skip_words, discovered)

    # 6. Riot Client installs manifest (handles custom drives/paths)
    riot_json = Path(prog_data) / "Riot Games" / "RiotClientInstalls.json"
    if riot_json.is_file():
        try:
            riot_data = json.loads(riot_json.read_text(encoding="utf-8", errors="ignore"))
            for r_path in parse_riot_installs(riot_data):
                rp = Path(r_path)
                if rp.is_dir():
                    _scan_generic_game_folder(rp.parent, "riot", skip_words, discovered)
        except (OSError, json.JSONDecodeError):
            pass

    # 7. Battle.net / Blizzard Uninstall registry entries
    if IS_WINDOWS and winreg is not None:
        for uninst_key in (
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, uninst_key) as rk:
                    idx = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(rk, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(rk, sub) as gk:
                                pub = str(winreg.QueryValueEx(gk, "Publisher")[0]).lower()
                                if "blizzard" not in pub and "activision" not in pub:
                                    continue
                                dname = str(winreg.QueryValueEx(gk, "DisplayName")[0]).strip()
                                loc = str(winreg.QueryValueEx(gk, "InstallLocation")[0]).strip()
                        except OSError:
                            continue
                        if not loc or "battle.net" in dname.lower():
                            continue
                        lp = Path(loc)
                        if lp.is_dir():
                            chosen_path = _find_main_exe(lp, skip_words)
                            if chosen_path is not None:
                                chosen = os.path.normpath(str(chosen_path))
                                key = os.path.normcase(chosen)
                                if key not in discovered:
                                    discovered[key] = {
                                        "name": dname or lp.name,
                                        "exe_path": chosen,
                                        "exe_name": chosen_path.name.lower(),
                                        "source": "bnet",
                                        "gpu_pref": get_exe_gpu_pref(chosen),
                                    }
            except OSError:
                continue

    return sorted(discovered.values(), key=lambda g: g["name"].lower())


# ---------------------------------------------------------------------------
# Reversible Boost Session (Razer Cortex-style)
# ---------------------------------------------------------------------------

def boost_now(trigger: str = "manual", game_exe_names: list[str] | None = None) -> dict:
    """Apply safe gaming boost and save a restore snapshot first."""
    existing = load_snapshot()
    if existing and existing.get("active"):
        return {"ok": False, "error": "Boost is already active. Restore first to re-snapshot.", "snapshot": existing}

    settings = load_settings()
    active_scheme = get_active_power_scheme()
    game_names = {n.lower() for n in (game_exe_names or [])}
    for g in settings.get("games", []):
        if g.get("exe_name"):
            game_names.add(str(g["exe_name"]).lower())

    closed_apps: list[dict] = []
    lowered_procs: list[dict] = []
    boosted_games: list[dict] = []
    actions: list[str] = []
    warnings: list[str] = []
    ram_freed = 0

    snapshot = {
        "active": True,
        "started_at": time.time(),
        "trigger": trigger,
        "previous_scheme_guid": active_scheme["guid"] if active_scheme else None,
        "previous_scheme_name": active_scheme["name"] if active_scheme else None,
        "closed_apps": closed_apps,
        "lowered_procs": lowered_procs,
        "boosted_games": boosted_games,
        "game_exe_names": sorted(game_names),
        "network_boost_keys": [],
        "ram_freed_bytes": 0,
    }

    procs = list_processes(include_paths=True)
    close_list = {n.lower() for n in settings.get("close_app_list", [])}

    # 1. Close allowlisted background apps (never protected/anti-cheat/running games)
    if settings.get("boost_close_apps", False) and close_list:
        seen_relaunch: set[str] = set()
        for p in procs:
            low = p["name_lower"]
            if low not in close_list or p["protected"] or p["anti_cheat"] or low in game_names:
                continue
            if terminate_process_tree(p["pid"]):
                if p["exe_path"] and os.path.normcase(p["exe_path"]) not in seen_relaunch:
                    seen_relaunch.add(os.path.normcase(p["exe_path"]))
                    closed_apps.append({"name": p["name"], "exe_path": p["exe_path"]})
        if closed_apps:
            actions.append(f"Closed {len(closed_apps)} allowlisted background app(s)")

    # 2. Lower priority of large non-game user apps (never protected/anti-cheat)
    if settings.get("boost_lower_priority", True):
        for p in procs:
            low = p["name_lower"]
            if p["protected"] or p["anti_cheat"] or low in game_names:
                continue
            if p["ram_bytes"] < 40 * 1024 * 1024:
                continue
            if p["priority"] in ("normal", "above_normal"):
                ok, _ = set_process_priority(p["pid"], "below_normal")
                if ok:
                    lowered_procs.append({"pid": p["pid"], "name": p["name"], "prev_priority": p["priority"]})
        if lowered_procs:
            actions.append(f"Lowered priority on {len(lowered_procs)} background process(es)")

    # 3. Gently raise priority of active saved games (capped at High; default AboveNormal)
    target_prio = str(settings.get("boost_game_priority", "above_normal"))
    if target_prio != "normal" and game_names:
        for p in procs:
            if p["name_lower"] in game_names and not p["protected"] and not p["anti_cheat"]:
                prev = get_process_priority(p["pid"]) or p["priority"]
                if prev != target_prio:
                    ok, _ = set_process_priority(p["pid"], target_prio)
                    if ok:
                        boosted_games.append({"pid": p["pid"], "name": p["name"], "prev_priority": prev})
        if boosted_games:
            actions.append(f"Set {len(boosted_games)} game process(es) to {target_prio.replace('_', ' ')} priority")

    # 4. Switch power plan preset
    if settings.get("boost_switch_power", True):
        preset_id = str(settings.get("boost_power_preset", "gaming"))
        res = apply_power_preset(preset_id)
        if res.get("ok"):
            actions.append(f"Power plan → {POWER_PRESETS[preset_id]['label']}")
        else:
            warnings.append(res.get("error") or "Failed to switch power plan.")

    # 5. Trim RAM (working sets + optional standby list purge if Admin)
    if settings.get("boost_trim_ram", True):
        ram_res = optimize_ram(
            trim_working_sets=True,
            purge_standby=bool(settings.get("boost_purge_standby", True)),
            exclude_names=game_names,
            record_history=False,
            reason=f"boost:{trigger}",
        )
        ram_freed = int(ram_res["ram_freed_bytes"])
        snapshot["ram_freed_bytes"] = ram_freed
        actions.extend(ram_res["actions"])
        warnings.extend(ram_res["warnings"])

    # 6. Optional gaming network optimization (flush DNS + safe reversible MMCSS/P2P tweaks)
    if settings.get("boost_optimize_network", False):
        from .network import apply_network_tweak, flush_dns_cache, get_active_adapter, get_tweaks_state

        flush_res = flush_dns_cache()
        if flush_res.get("ok"):
            actions.append("Flushed DNS cache")
        else:
            warnings.append(flush_res.get("message") or "DNS flush failed.")
        if is_admin():
            ad = get_active_adapter()
            cur_map = {t["key"]: bool(t["enabled"]) for t in get_tweaks_state(ad["guid"] if ad else None)}
            applied_net_keys: list[str] = []
            for nk in ("mmcss_throttle", "system_responsiveness", "delivery_opt_p2p"):
                if not cur_map.get(nk, False):
                    ok, msg = apply_network_tweak(nk, True, adapter=ad)
                    if ok:
                        applied_net_keys.append(nk)
                    else:
                        warnings.append(msg)
            snapshot["network_boost_keys"] = applied_net_keys
            if applied_net_keys:
                actions.append(f"Applied {len(applied_net_keys)} gaming network tweak(s)")
        else:
            warnings.append("Admin rights needed for MMCSS network throttling and P2P tweaks.")

    save_snapshot(snapshot)
    summary = {
        "kind": "boost",
        "trigger": trigger,
        "ram_freed_bytes": ram_freed,
        "closed_count": len(closed_apps),
        "lowered_count": len(lowered_procs),
        "boosted_games_count": len(boosted_games),
        "actions": actions,
        "warnings": warnings,
        "snapshot": snapshot,
    }
    append_history(summary)
    return {"ok": True, **summary}


def restore_boost(reason: str = "manual") -> dict:
    """Restore power plan, background process priorities, and closed apps from snapshot."""
    snap = load_snapshot()
    if not snap or not snap.get("active"):
        return {"ok": False, "error": "No active boost snapshot to restore."}

    actions: list[str] = []
    warnings: list[str] = []

    # 1. Restore previous power plan
    prev_guid = snap.get("previous_scheme_guid")
    if prev_guid:
        ok, msg = set_active_power_scheme(prev_guid)
        if ok:
            actions.append(f"Restored power plan → {snap.get('previous_scheme_name') or prev_guid}")
        else:
            warnings.append(f"Could not restore power plan: {msg}")

    # 2. Restore process priorities
    restored_prios = 0
    for item in snap.get("lowered_procs", []):
        if set_process_priority(int(item["pid"]), item.get("prev_priority") or "normal")[0]:
            restored_prios += 1
    for item in snap.get("boosted_games", []):
        if set_process_priority(int(item["pid"]), item.get("prev_priority") or "normal")[0]:
            restored_prios += 1
    if restored_prios:
        actions.append(f"Restored priority on {restored_prios} process(es)")

    # 3. Relaunch apps that GamePulse closed
    relaunched = 0
    for app in snap.get("closed_apps", []):
        ep = app.get("exe_path")
        if ep and os.path.isfile(ep):
            ok, _ = launch_exe(ep)
            if ok:
                relaunched += 1
    if relaunched:
        actions.append(f"Relaunched {relaunched} closed background app(s)")

    # 4. Restore only the network tweaks that Boost itself turned on
    net_keys = list(snap.get("network_boost_keys") or [])
    if net_keys:
        if is_admin():
            from .network import apply_network_tweak

            restored_net = 0
            for nk in net_keys:
                ok, msg = apply_network_tweak(str(nk), False)
                if ok:
                    restored_net += 1
                else:
                    warnings.append(f"Could not restore {nk}: {msg}")
            if restored_net:
                actions.append(f"Restored {restored_net} network tweak(s)")
        else:
            warnings.append("Admin rights needed to restore gaming network tweaks.")

    save_snapshot(None)
    summary = {
        "kind": "restore",
        "reason": reason,
        "actions": actions,
        "warnings": warnings,
    }
    append_history(summary)
    return {"ok": True, **summary}
