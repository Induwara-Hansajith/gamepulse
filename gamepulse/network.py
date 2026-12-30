"""Universal Windows network telemetry (live ping/jitter/throughput) and safe, reversible optimizations."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import socket
import struct
import subprocess
import threading
import time
from collections import deque

if os.name == "nt":
    import winreg
else:  # pragma: no cover
    winreg = None

from .state import (
    append_history,
    load_network_snapshot,
    load_settings,
    save_network_snapshot,
)
from .win_api import CREATE_NO_WINDOW, IS_WINDOWS, is_admin

MMCSS_PROFILE_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
TCPIP_IFACES_KEY = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces"
DO_POLICY_KEY = r"SOFTWARE\Policies\Microsoft\Windows\DeliveryOptimization"

DNS_PRESETS: dict[str, dict] = {
    "auto": {
        "id": "auto",
        "label": "Default (DHCP / Auto)",
        "servers": [],
        "description": "Use your router or ISP's automatic DNS servers.",
    },
    "cloudflare": {
        "id": "cloudflare",
        "label": "Cloudflare",
        "servers": ["1.1.1.1", "1.0.0.1"],
        "description": "Fast privacy-first global anycast DNS.",
    },
    "google": {
        "id": "google",
        "label": "Google Public DNS",
        "servers": ["8.8.8.8", "8.8.4.4"],
        "description": "Reliable low-latency global DNS.",
    },
    "quad9": {
        "id": "quad9",
        "label": "Quad9",
        "servers": ["9.9.9.9", "149.112.112.112"],
        "description": "Fast DNS with malicious-domain blocking.",
    },
}

PING_HOST_PRESETS = [
    {"host": "1.1.1.1", "label": "Cloudflare (1.1.1.1)"},
    {"host": "8.8.8.8", "label": "Google (8.8.8.8)"},
    {"host": "9.9.9.9", "label": "Quad9 (9.9.9.9)"},
]

NETWORK_TWEAKS_META = [
    {
        "key": "mmcss_throttle",
        "label": "Disable Multimedia Network Throttling",
        "description": "Sets NetworkThrottlingIndex to disabled (0xFFFFFFFF) so audio/video playback stops capping non-multimedia packet rate to 10/ms.",
        "needs_admin": True,
        "recommended": True,
    },
    {
        "key": "system_responsiveness",
        "label": "Gaming System Responsiveness",
        "description": "Lowers MMCSS SystemResponsiveness to 10% reserved background budget so foreground game & network threads stay responsive.",
        "needs_admin": True,
        "recommended": True,
    },
    {
        "key": "nagle_off",
        "label": "Disable Nagle's Algorithm (TCPNoDelay)",
        "description": "Sets TCPNoDelay=1 and TcpAckFrequency=1 on the active adapter to send small TCP packets immediately (helps MMOs/TCP games; minimal effect on UDP).",
        "needs_admin": True,
        "recommended": False,
    },
    {
        "key": "delivery_opt_p2p",
        "label": "Disable Windows Update P2P Seeding",
        "description": "Sets Delivery Optimization DODownloadMode=0 so Windows stops uploading updates to other PCs in the background while you play.",
        "needs_admin": True,
        "recommended": True,
    },
]

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,126}[A-Za-z0-9])?$")
_GUID_RE = re.compile(r"^\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}$")


# ---------------------------------------------------------------------------
# Pure helper functions (cross-platform & unit-testable)
# ---------------------------------------------------------------------------

def is_valid_ping_host(host: str) -> bool:
    s = (host or "").strip()
    if not s or len(s) > 128 or ".." in s:
        return False
    return bool(_HOST_RE.match(s))


def classify_adapter_kind(if_type: int, physical_medium: int) -> str:
    """Classify Windows MIB_IF_ROW2 Type/PhysicalMediumType into a simple adapter kind."""
    if if_type == 71 or physical_medium in (1, 9):
        return "wifi"
    if physical_medium in (8, 10, 11) or if_type in (243, 244):
        return "cellular"
    if if_type == 6 or physical_medium in (0, 14):
        return "ethernet"
    return "other"


def compute_ping_stats(samples: list[dict]) -> dict:
    """Compute current/avg/min/max RTT, RFC-style mean jitter, and packet loss %."""
    if not samples:
        return {
            "current_ms": None,
            "avg_ms": None,
            "min_ms": None,
            "max_ms": None,
            "jitter_ms": None,
            "loss_pct": 0.0,
            "count": 0,
        }
    total = len(samples)
    ok_rtts = [float(s["rtt_ms"]) for s in samples if s.get("ok") and s.get("rtt_ms") is not None]
    lost = total - len(ok_rtts)
    loss_pct = round((lost / total) * 100.0, 1) if total > 0 else 0.0
    last = samples[-1]
    current = float(last["rtt_ms"]) if (last.get("ok") and last.get("rtt_ms") is not None) else None
    if not ok_rtts:
        return {
            "current_ms": None,
            "avg_ms": None,
            "min_ms": None,
            "max_ms": None,
            "jitter_ms": None,
            "loss_pct": loss_pct,
            "count": total,
        }
    jitter = None
    if len(ok_rtts) >= 2:
        diffs = [abs(ok_rtts[i] - ok_rtts[i - 1]) for i in range(1, len(ok_rtts))]
        jitter = round(sum(diffs) / len(diffs), 1)
    return {
        "current_ms": round(current, 1) if current is not None else None,
        "avg_ms": round(sum(ok_rtts) / len(ok_rtts), 1),
        "min_ms": round(min(ok_rtts), 1),
        "max_ms": round(max(ok_rtts), 1),
        "jitter_ms": jitter,
        "loss_pct": loss_pct,
        "count": total,
    }


def build_dns_ps_command(if_index: int, preset_id: str) -> list[str] | None:
    """Build a safe PowerShell command array to change or reset DNS on one interface."""
    if not isinstance(if_index, int) or if_index <= 0:
        return None
    preset = DNS_PRESETS.get(preset_id)
    if preset is None:
        return None
    if preset_id == "auto":
        script = f"Set-DnsClientServerAddress -InterfaceIndex {if_index} -ResetServerAddresses -ErrorAction Stop"
    else:
        servers = [s for s in preset["servers"] if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", s)]
        if not servers:
            return None
        quoted = ",".join(f"'{s}'" for s in servers)
        script = f"Set-DnsClientServerAddress -InterfaceIndex {if_index} -ServerAddresses @({quoted}) -ErrorAction Stop"
    return ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]


def detect_active_dns_preset(static_servers: list[str]) -> str:
    if not static_servers:
        return "auto"
    norm = [s.strip() for s in static_servers if s.strip()]
    for pid, preset in DNS_PRESETS.items():
        if pid == "auto":
            continue
        if norm[:2] == preset["servers"][:2] or (norm and norm[0] == preset["servers"][0]):
            return pid
    return "custom"


def _parse_server_list(raw: object) -> list[str]:
    if not raw:
        return []
    return [p.strip() for p in re.split(r"[\s,;]+", str(raw)) if p.strip()]


# ---------------------------------------------------------------------------
# Win32 ctypes structures (zero-subprocess ping + adapter throughput)
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    class _IP_OPTION_INFO(ctypes.Structure):
        _fields_ = [
            ("Ttl", ctypes.c_ubyte),
            ("Tos", ctypes.c_ubyte),
            ("Flags", ctypes.c_ubyte),
            ("OptionsSize", ctypes.c_ubyte),
            ("OptionsData", ctypes.c_void_p),
        ]

    class _ICMP_ECHO_REPLY(ctypes.Structure):
        _fields_ = [
            ("Address", wt.DWORD),
            ("Status", wt.DWORD),
            ("RoundTripTime", wt.DWORD),
            ("DataSize", wt.WORD),
            ("Reserved", wt.WORD),
            ("Data", ctypes.c_void_p),
            ("Options", _IP_OPTION_INFO),
        ]

    class _NET_GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wt.DWORD),
            ("Data2", wt.WORD),
            ("Data3", wt.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _MIB_IF_ROW2(ctypes.Structure):
        _fields_ = [
            ("InterfaceLuid", ctypes.c_uint64),
            ("InterfaceIndex", wt.DWORD),
            ("InterfaceGuid", _NET_GUID),
            ("Alias", ctypes.c_wchar * 257),
            ("Description", ctypes.c_wchar * 257),
            ("PhysicalAddressLength", wt.DWORD),
            ("PhysicalAddress", ctypes.c_ubyte * 32),
            ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
            ("Mtu", wt.DWORD),
            ("Type", wt.DWORD),
            ("TunnelType", wt.DWORD),
            ("MediaType", wt.DWORD),
            ("PhysicalMediumType", wt.DWORD),
            ("AccessType", wt.DWORD),
            ("DirectionType", wt.DWORD),
            ("InterfaceAndOperStatusFlags", ctypes.c_ubyte),
            ("OperStatus", wt.DWORD),
            ("AdminStatus", wt.DWORD),
            ("MediaConnectState", wt.DWORD),
            ("NetworkGuid", _NET_GUID),
            ("ConnectionType", wt.DWORD),
            ("TransmitLinkSpeed", ctypes.c_uint64),
            ("ReceiveLinkSpeed", ctypes.c_uint64),
            ("InOctets", ctypes.c_uint64),
            ("InUcastPkts", ctypes.c_uint64),
            ("InNUcastPkts", ctypes.c_uint64),
            ("InDiscards", ctypes.c_uint64),
            ("InErrors", ctypes.c_uint64),
            ("InUnknownProtos", ctypes.c_uint64),
            ("InUcastOctets", ctypes.c_uint64),
            ("InMulticastOctets", ctypes.c_uint64),
            ("InBroadcastOctets", ctypes.c_uint64),
            ("OutOctets", ctypes.c_uint64),
            ("OutUcastPkts", ctypes.c_uint64),
            ("OutNUcastPkts", ctypes.c_uint64),
            ("OutDiscards", ctypes.c_uint64),
            ("OutErrors", ctypes.c_uint64),
            ("OutUcastOctets", ctypes.c_uint64),
            ("OutMulticastOctets", ctypes.c_uint64),
            ("OutBroadcastOctets", ctypes.c_uint64),
            ("OutQLen", ctypes.c_uint64),
        ]


def _resolve_ipv4(host: str) -> str | None:
    try:
        if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host):
            socket.inet_aton(host)
            return host
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)
        if infos:
            return str(infos[0][4][0])
    except OSError:
        return None
    return None


def icmp_ping_once(host: str, timeout_ms: int = 1200) -> float | None:
    """Send one pure-Win32 ICMP echo request and return RTT in ms, or None on loss/error."""
    if not IS_WINDOWS or not is_valid_ping_host(host):
        return None
    ip_str = _resolve_ipv4(host)
    if not ip_str:
        return None
    try:
        dest = struct.unpack("<I", socket.inet_aton(ip_str))[0]
        iphlpapi = ctypes.windll.iphlpapi
        ic_create = iphlpapi.IcmpCreateFile
        ic_create.restype = wt.HANDLE
        ic_close = iphlpapi.IcmpCloseHandle
        ic_close.argtypes = [wt.HANDLE]
        ic_send = iphlpapi.IcmpSendEcho
        ic_send.argtypes = [
            wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.WORD,
            ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, wt.DWORD,
        ]
        ic_send.restype = wt.DWORD

        h = ic_create()
        if not h or h == ctypes.c_void_p(-1).value:
            return None
        try:
            payload = b"gamepulse-net-latency-probe-0001"
            buf_sz = ctypes.sizeof(_ICMP_ECHO_REPLY) + len(payload) + 16
            buf = ctypes.create_string_buffer(buf_sz)
            t0 = time.perf_counter()
            cnt = ic_send(h, dest, payload, len(payload), None, buf, buf_sz, int(timeout_ms))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if cnt == 0:
                return None
            reply = _ICMP_ECHO_REPLY.from_buffer_copy(buf)
            if reply.Status != 0:
                return None
            # Prefer high-res timer for sub-ms replies while capping obvious scheduling spikes to kernel RTT
            kernel_rtt = float(reply.RoundTripTime)
            if kernel_rtt == 0.0 and 0.0 < elapsed_ms < 5.0:
                return round(elapsed_ms, 1)
            return round(kernel_rtt, 1)
        finally:
            ic_close(h)
    except Exception:
        return None


def get_active_adapter(target_ip: str = "1.1.1.1") -> dict | None:
    """Return active default-route adapter metadata and live byte counters via iphlpapi."""
    if not IS_WINDOWS:
        return None
    try:
        ip_str = _resolve_ipv4(target_ip) or "1.1.1.1"
        dest = struct.unpack("<I", socket.inet_aton(ip_str))[0]
        iphlpapi = ctypes.windll.iphlpapi
        if_idx = wt.DWORD(0)
        if iphlpapi.GetBestInterface(dest, ctypes.byref(if_idx)) != 0 or if_idx.value == 0:
            return None
        row = _MIB_IF_ROW2()
        row.InterfaceIndex = if_idx.value
        if iphlpapi.GetIfEntry2(ctypes.byref(row)) != 0:
            return None
        g = row.InterfaceGuid
        guid_str = "{%08X-%04X-%04X-%02X%02X-%02X%02X%02X%02X%02X%02X}" % (
            g.Data1, g.Data2, g.Data3,
            g.Data4[0], g.Data4[1], g.Data4[2], g.Data4[3],
            g.Data4[4], g.Data4[5], g.Data4[6], g.Data4[7],
        )
        kind = classify_adapter_kind(int(row.Type), int(row.PhysicalMediumType))
        rx_link_mbps = round(float(row.ReceiveLinkSpeed) / 1_000_000.0, 1) if row.ReceiveLinkSpeed else None
        tx_link_mbps = round(float(row.TransmitLinkSpeed) / 1_000_000.0, 1) if row.TransmitLinkSpeed else None
        return {
            "index": int(row.InterfaceIndex),
            "guid": guid_str,
            "alias": str(row.Alias).strip() or "Network Adapter",
            "description": str(row.Description).strip() or "Unknown Adapter",
            "kind": kind,
            "rx_link_mbps": rx_link_mbps,
            "tx_link_mbps": tx_link_mbps,
            "in_octets": int(row.InOctets),
            "out_octets": int(row.OutOctets),
            "in_errors": int(row.InErrors) + int(row.InDiscards),
            "out_errors": int(row.OutErrors) + int(row.OutDiscards),
            "mtu": int(row.Mtu) if row.Mtu else None,
        }
    except Exception:
        return None


def flush_dns_cache() -> dict:
    """Flush the Windows DNS Resolver Cache via dnsapi.dll (no Admin required)."""
    if not IS_WINDOWS:
        return {"ok": False, "message": "Windows only"}
    try:
        fn = ctypes.windll.dnsapi.DnsFlushResolverCache
        fn.restype = wt.BOOL
        if fn():
            append_history({"kind": "network_dns_flush"})
            return {"ok": True, "message": "Windows DNS resolver cache flushed."}
    except Exception:
        pass
    try:
        res = subprocess.run(
            ["ipconfig", "/flushdns"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode == 0:
            append_history({"kind": "network_dns_flush"})
            return {"ok": True, "message": "Windows DNS resolver cache flushed."}
        return {"ok": False, "message": (res.stderr or res.stdout or "ipconfig /flushdns failed").strip()}
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


# ---------------------------------------------------------------------------
# Registry state inspection & safe reversible tweaks
# ---------------------------------------------------------------------------

def _reg_read(hive: int, subkey: str, value_name: str) -> dict:
    if not IS_WINDOWS or winreg is None:
        return {"exists": False, "value": None, "type": None}
    try:
        with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as k:
            val, typ = winreg.QueryValueEx(k, value_name)
            return {"exists": True, "value": val, "type": typ}
    except OSError:
        return {"exists": False, "value": None, "type": None}


def _reg_write(hive: int, subkey: str, value_name: str, val: object, reg_type: int) -> None:
    with winreg.CreateKeyEx(hive, subkey, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, value_name, 0, reg_type, val)


def _reg_restore(hive: int, subkey: str, value_name: str, entry: dict) -> None:
    if entry.get("exists"):
        _reg_write(hive, subkey, value_name, entry.get("value"), int(entry.get("type") or winreg.REG_DWORD))
    else:
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, value_name)
        except OSError:
            pass


def read_adapter_dns_state(if_guid: str | None) -> dict:
    if not IS_WINDOWS or not if_guid or not _GUID_RE.match(if_guid):
        return {"static_servers": [], "dhcp_servers": [], "active_servers": [], "preset": "auto", "enable_dhcp": True}
    subkey = rf"{TCPIP_IFACES_KEY}\{if_guid}"
    ns = _reg_read(winreg.HKEY_LOCAL_MACHINE, subkey, "NameServer")
    dhcp_ns = _reg_read(winreg.HKEY_LOCAL_MACHINE, subkey, "DhcpNameServer")
    dhcp_flag = _reg_read(winreg.HKEY_LOCAL_MACHINE, subkey, "EnableDHCP")
    static_servers = _parse_server_list(ns.get("value"))
    dhcp_servers = _parse_server_list(dhcp_ns.get("value"))
    active_servers = static_servers or dhcp_servers
    return {
        "static_servers": static_servers,
        "dhcp_servers": dhcp_servers,
        "active_servers": active_servers,
        "preset": detect_active_dns_preset(static_servers),
        "enable_dhcp": bool(dhcp_flag.get("value", 1)) if dhcp_flag.get("exists") else True,
    }


def _read_tweak_values(if_guid: str | None) -> dict:
    mm_thr = _reg_read(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "NetworkThrottlingIndex")
    sys_resp = _reg_read(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "SystemResponsiveness")
    do_mode = _reg_read(winreg.HKEY_LOCAL_MACHINE, DO_POLICY_KEY, "DODownloadMode")

    nagle_on = False
    nagle_raw: dict = {}
    if if_guid and _GUID_RE.match(if_guid):
        sub = rf"{TCPIP_IFACES_KEY}\{if_guid}"
        tcp_nd = _reg_read(winreg.HKEY_LOCAL_MACHINE, sub, "TCPNoDelay")
        tcp_ack = _reg_read(winreg.HKEY_LOCAL_MACHINE, sub, "TcpAckFrequency")
        nagle_raw = {"TCPNoDelay": tcp_nd, "TcpAckFrequency": tcp_ack}
        nagle_on = bool(
            tcp_nd.get("exists") and int(tcp_nd.get("value") or 0) == 1
            and tcp_ack.get("exists") and int(tcp_ack.get("value") or 0) == 1
        )

    return {
        "mmcss_throttle": {
            "enabled": bool(mm_thr.get("exists") and (int(mm_thr.get("value") or 0) & 0xFFFFFFFF) == 0xFFFFFFFF),
            "raw": mm_thr,
        },
        "system_responsiveness": {
            "enabled": bool(sys_resp.get("exists") and int(sys_resp.get("value") or 99) <= 10),
            "raw": sys_resp,
        },
        "nagle_off": {
            "enabled": nagle_on,
            "raw": nagle_raw,
        },
        "delivery_opt_p2p": {
            "enabled": bool(do_mode.get("exists") and int(do_mode.get("value") or 99) == 0),
            "raw": do_mode,
        },
    }


def get_tweaks_state(if_guid: str | None) -> list[dict]:
    vals = _read_tweak_values(if_guid)
    out = []
    for meta in NETWORK_TWEAKS_META:
        k = meta["key"]
        raw = vals[k]["raw"]
        current_text = ""
        if k == "mmcss_throttle" and raw.get("exists"):
            v = int(raw["value"]) & 0xFFFFFFFF
            current_text = "Disabled" if v == 0xFFFFFFFF else f"Index {v}"
        elif k == "system_responsiveness" and raw.get("exists"):
            current_text = f"{int(raw['value'])}%"
        elif k == "delivery_opt_p2p":
            current_text = f"Mode {int(raw['value'])}" if raw.get("exists") else "Windows Default"
        elif k == "nagle_off":
            current_text = "Disabled (Low TCP delay)" if vals[k]["enabled"] else "Windows Default"
        out.append({
            **meta,
            "enabled": bool(vals[k]["enabled"]),
            "current_value": current_text,
        })
    return out


def _ensure_snapshot_entry(snap: dict, key: str, if_guid: str | None) -> dict:
    """Save the untouched original value for a tweak once before modifying it."""
    entries = snap.setdefault("tweaks", {})
    if key in entries:
        return snap
    vals = _read_tweak_values(if_guid)
    if key == "nagle_off":
        entries[key] = {"if_guid": if_guid, "values": vals[key]["raw"]}
    else:
        entries[key] = {"values": vals[key]["raw"]}
    return snap


def apply_network_tweak(key: str, enabled: bool, adapter: dict | None = None) -> tuple[bool, str]:
    """Toggle one safe, reversible Windows network optimization."""
    if not IS_WINDOWS or winreg is None:
        return False, "Windows only"
    if not is_admin():
        return False, "Admin rights required for Windows network registry settings."
    valid_keys = {m["key"] for m in NETWORK_TWEAKS_META}
    if key not in valid_keys:
        return False, f"Unknown network setting: {key}"

    ad = adapter or get_active_adapter()
    if_guid = ad["guid"] if ad else None

    snap = load_network_snapshot() or {}
    snap = _ensure_snapshot_entry(snap, key, if_guid)

    try:
        if enabled:
            save_network_snapshot(snap)
            if key == "mmcss_throttle":
                _reg_write(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "NetworkThrottlingIndex", 0xFFFFFFFF, winreg.REG_DWORD)
                return True, "Multimedia Network Throttling disabled for gaming."
            if key == "system_responsiveness":
                _reg_write(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "SystemResponsiveness", 10, winreg.REG_DWORD)
                return True, "System Responsiveness set to 10% (gaming priority)."
            if key == "delivery_opt_p2p":
                _reg_write(winreg.HKEY_LOCAL_MACHINE, DO_POLICY_KEY, "DODownloadMode", 0, winreg.REG_DWORD)
                return True, "Windows Update P2P seeding disabled (HTTP only)."
            if key == "nagle_off":
                if not if_guid or not _GUID_RE.match(if_guid):
                    return False, "No active physical network adapter GUID found."
                sub = rf"{TCPIP_IFACES_KEY}\{if_guid}"
                _reg_write(winreg.HKEY_LOCAL_MACHINE, sub, "TCPNoDelay", 1, winreg.REG_DWORD)
                _reg_write(winreg.HKEY_LOCAL_MACHINE, sub, "TcpAckFrequency", 1, winreg.REG_DWORD)
                return True, f"Nagle's Algorithm disabled on {ad['alias']} (reconnect game if running)."
        else:
            saved = (snap.get("tweaks") or {}).get(key)
            if saved:
                if key == "mmcss_throttle":
                    _reg_restore(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "NetworkThrottlingIndex", saved["values"])
                elif key == "system_responsiveness":
                    _reg_restore(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "SystemResponsiveness", saved["values"])
                elif key == "delivery_opt_p2p":
                    _reg_restore(winreg.HKEY_LOCAL_MACHINE, DO_POLICY_KEY, "DODownloadMode", saved["values"])
                elif key == "nagle_off":
                    g = saved.get("if_guid") or if_guid
                    if g and _GUID_RE.match(g):
                        sub = rf"{TCPIP_IFACES_KEY}\{g}"
                        for vn, ent in (saved.get("values") or {}).items():
                            _reg_restore(winreg.HKEY_LOCAL_MACHINE, sub, vn, ent)
                snap["tweaks"].pop(key, None)
                save_network_snapshot(snap if (snap.get("tweaks") or snap.get("dns")) else None)
            else:
                # No snapshot yet: restore documented Windows defaults safely
                if key == "mmcss_throttle":
                    _reg_write(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "NetworkThrottlingIndex", 10, winreg.REG_DWORD)
                elif key == "system_responsiveness":
                    _reg_write(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "SystemResponsiveness", 20, winreg.REG_DWORD)
                elif key == "delivery_opt_p2p":
                    _reg_restore(winreg.HKEY_LOCAL_MACHINE, DO_POLICY_KEY, "DODownloadMode", {"exists": False})
                elif key == "nagle_off" and if_guid and _GUID_RE.match(if_guid):
                    sub = rf"{TCPIP_IFACES_KEY}\{if_guid}"
                    _reg_restore(winreg.HKEY_LOCAL_MACHINE, sub, "TCPNoDelay", {"exists": False})
                    _reg_restore(winreg.HKEY_LOCAL_MACHINE, sub, "TcpAckFrequency", {"exists": False})
            return True, f"Restored {key} to previous / default value."
    except OSError as exc:
        return False, str(exc)
    return False, "No change made."


def apply_dns_preset(preset_id: str, adapter: dict | None = None) -> tuple[bool, str]:
    """Safely switch active adapter IPv4 DNS and record original DNS for restore."""
    if not IS_WINDOWS:
        return False, "Windows only"
    if not is_admin():
        return False, "Admin rights required to change adapter DNS servers."
    if preset_id not in DNS_PRESETS:
        return False, f"Unknown DNS preset: {preset_id}"
    ad = adapter or get_active_adapter()
    if not ad:
        return False, "No active network adapter detected."
    cmd = build_dns_ps_command(ad["index"], preset_id)
    if not cmd:
        return False, "Invalid DNS preset or interface index."

    snap = load_network_snapshot() or {}
    if "dns" not in snap:
        cur_dns = read_adapter_dns_state(ad["guid"])
        snap["dns"] = {
            "if_index": ad["index"],
            "if_guid": ad["guid"],
            "alias": ad["alias"],
            "static_servers": cur_dns["static_servers"],
        }
        save_network_snapshot(snap)

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=12, creationflags=CREATE_NO_WINDOW)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Set-DnsClientServerAddress failed").strip()
            return False, err[:240]
        flush_dns_cache()
        if preset_id == "auto":
            snap.pop("dns", None)
            save_network_snapshot(snap if (snap.get("tweaks") or snap.get("dns")) else None)
        label = DNS_PRESETS[preset_id]["label"]
        append_history({"kind": "network_dns_change", "preset": preset_id, "adapter": ad["alias"]})
        return True, f"DNS on {ad['alias']} set to {label} and resolver cache flushed."
    except Exception as exc:
        return False, str(exc)


def apply_gaming_network_profile(include_nagle: bool = False) -> dict:
    """Apply safe gaming network optimizations (flushes DNS + MMCSS + Responsiveness + DO P2P)."""
    actions: list[str] = []
    warnings: list[str] = []
    flush_res = flush_dns_cache()
    if flush_res.get("ok"):
        actions.append("Flushed DNS cache")
    else:
        warnings.append(flush_res.get("message") or "DNS flush failed")

    if not is_admin():
        warnings.append("Admin rights needed for MMCSS throttling, responsiveness, and P2P settings.")
        return {"ok": True, "actions": actions, "warnings": warnings}

    ad = get_active_adapter()
    keys = ["mmcss_throttle", "system_responsiveness", "delivery_opt_p2p"]
    if include_nagle:
        keys.append("nagle_off")
    for k in keys:
        ok, msg = apply_network_tweak(k, True, adapter=ad)
        if ok:
            actions.append(msg)
        else:
            warnings.append(msg)
    append_history({"kind": "network_profile_apply", "tweaks": keys})
    return {"ok": True, "actions": actions, "warnings": warnings}


def restore_network_defaults() -> dict:
    """Restore every network tweak and DNS setting stored in network_snapshot.json."""
    if not IS_WINDOWS or winreg is None:
        return {"ok": False, "error": "Windows only"}
    if not is_admin():
        return {"ok": False, "error": "Admin rights required to restore Windows network settings."}
    snap = load_network_snapshot()
    if not snap:
        return {"ok": False, "error": "No saved network snapshot to restore."}

    actions: list[str] = []
    warnings: list[str] = []

    tweaks_saved = dict(snap.get("tweaks") or {})
    for key, saved in tweaks_saved.items():
        try:
            if key == "mmcss_throttle":
                _reg_restore(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "NetworkThrottlingIndex", saved["values"])
                actions.append("Restored NetworkThrottlingIndex")
            elif key == "system_responsiveness":
                _reg_restore(winreg.HKEY_LOCAL_MACHINE, MMCSS_PROFILE_KEY, "SystemResponsiveness", saved["values"])
                actions.append("Restored SystemResponsiveness")
            elif key == "delivery_opt_p2p":
                _reg_restore(winreg.HKEY_LOCAL_MACHINE, DO_POLICY_KEY, "DODownloadMode", saved["values"])
                actions.append("Restored Delivery Optimization P2P")
            elif key == "nagle_off":
                g = saved.get("if_guid")
                if g and _GUID_RE.match(g):
                    sub = rf"{TCPIP_IFACES_KEY}\{g}"
                    for vn, ent in (saved.get("values") or {}).items():
                        _reg_restore(winreg.HKEY_LOCAL_MACHINE, sub, vn, ent)
                    actions.append("Restored Nagle TCP settings")
        except OSError as exc:
            warnings.append(f"{key}: {exc}")

    dns_saved = snap.get("dns")
    if isinstance(dns_saved, dict) and dns_saved.get("if_index"):
        idx = int(dns_saved["if_index"])
        prev_servers = [s for s in (dns_saved.get("static_servers") or []) if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", s)]
        if prev_servers:
            quoted = ",".join(f"'{s}'" for s in prev_servers)
            script = f"Set-DnsClientServerAddress -InterfaceIndex {idx} -ServerAddresses @({quoted}) -ErrorAction Stop"
        else:
            script = f"Set-DnsClientServerAddress -InterfaceIndex {idx} -ResetServerAddresses -ErrorAction Stop"
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=12, creationflags=CREATE_NO_WINDOW,
            )
            if res.returncode == 0:
                flush_dns_cache()
                actions.append("Restored original DNS servers")
            else:
                warnings.append((res.stderr or res.stdout or "Could not restore DNS").strip()[:180])
        except Exception as exc:
            warnings.append(f"DNS restore: {exc}")

    save_network_snapshot(None)
    append_history({"kind": "network_restore", "actions": len(actions)})
    return {"ok": True, "actions": actions, "warnings": warnings}


def benchmark_dns(adapter: dict | None = None, probes: int = 3) -> list[dict]:
    """Measure real ICMP RTT/jitter/loss to gaming DNS providers + current DHCP/ISP DNS."""
    ad = adapter or get_active_adapter()
    dns_state = read_adapter_dns_state(ad["guid"] if ad else None)
    targets: list[dict] = [
        {"preset_id": "cloudflare", "label": "Cloudflare", "ip": "1.1.1.1"},
        {"preset_id": "google", "label": "Google Public DNS", "ip": "8.8.8.8"},
        {"preset_id": "quad9", "label": "Quad9", "ip": "9.9.9.9"},
    ]
    isp_servers = dns_state.get("dhcp_servers") or []
    if isp_servers:
        isp_ip = isp_servers[0]
        if isp_ip not in {"1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "9.9.9.9"}:
            targets.append({"preset_id": "auto", "label": f"Current ISP / Router ({isp_ip})", "ip": isp_ip})

    results: list[dict] = []
    for t in targets:
        samples = []
        for _ in range(max(1, min(5, probes))):
            rtt = icmp_ping_once(t["ip"], timeout_ms=1000)
            samples.append({"rtt_ms": rtt, "ok": rtt is not None})
        st = compute_ping_stats(samples)
        results.append({**t, **st})

    results.sort(key=lambda r: (1 if r["avg_ms"] is None else 0, r["loss_pct"], r["avg_ms"] if r["avg_ms"] is not None else 9999.0))
    if results and results[0]["avg_ms"] is not None:
        results[0]["fastest"] = True
    return results


# ---------------------------------------------------------------------------
# Background NetworkMonitor (non-blocking ping ring + instant throughput delta)
# ---------------------------------------------------------------------------

class NetworkMonitor:
    """Continuously samples active adapter throughput and non-blocking ICMP ping/jitter."""

    def __init__(self, start_worker: bool = True) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._samples: deque[dict] = deque(maxlen=40)
        self._host = self._read_configured_host()
        self._last_adapter: dict | None = None
        self._last_octets_ts = 0.0
        self._prev_in = 0
        self._prev_out = 0
        self._prev_if_idx = 0
        self._down_bps = 0.0
        self._up_bps = 0.0
        self._last_adapter_ts = 0.0
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        if start_worker and IS_WINDOWS:
            self._thread = threading.Thread(target=self._ping_loop, daemon=True, name="gp-net-ping")
            self._thread.start()

    @staticmethod
    def _read_configured_host() -> str:
        raw = str(load_settings().get("network_ping_host") or "1.1.1.1").strip()
        return raw if is_valid_ping_host(raw) else "1.1.1.1"

    def set_ping_host(self, host: str) -> tuple[bool, str]:
        cleaned = (host or "").strip()
        if not is_valid_ping_host(cleaned):
            return False, "Enter a valid IPv4 address or hostname (e.g. 1.1.1.1)."
        with self._lock:
            self._host = cleaned
            self._samples.clear()
        self._wake.set()
        return True, cleaned

    def get_ping_host(self) -> str:
        with self._lock:
            return self._host

    def _ping_loop(self) -> None:
        while not self._stop.is_set():
            host = self.get_ping_host()
            rtt = icmp_ping_once(host, timeout_ms=1200)
            now = time.time()
            with self._lock:
                # Discard result if host changed mid-probe
                if self._host == host:
                    self._samples.append({"t": now, "rtt_ms": rtt, "ok": rtt is not None})
            self._wake.wait(timeout=2.5)
            self._wake.clear()

    def sample_summary(self) -> dict:
        """Fast telemetry summary included inside every /api/telemetry tick (zero subprocess)."""
        now = time.time()
        if (now - self._last_adapter_ts) >= 0.8 or self._last_adapter is None:
            ad = get_active_adapter(self.get_ping_host())
            if ad:
                if (
                    self._prev_if_idx == ad["index"]
                    and self._last_octets_ts > 0
                    and (now - self._last_octets_ts) >= 0.2
                    and ad["in_octets"] >= self._prev_in
                    and ad["out_octets"] >= self._prev_out
                ):
                    dt = now - self._last_octets_ts
                    self._down_bps = round(((ad["in_octets"] - self._prev_in) * 8.0) / dt, 0)
                    self._up_bps = round(((ad["out_octets"] - self._prev_out) * 8.0) / dt, 0)
                else:
                    self._down_bps = 0.0
                    self._up_bps = 0.0
                self._prev_if_idx = ad["index"]
                self._prev_in = ad["in_octets"]
                self._prev_out = ad["out_octets"]
                self._last_octets_ts = now
            self._last_adapter = ad
            self._last_adapter_ts = now

        with self._lock:
            hist = list(self._samples)
            host = self._host
        stats = compute_ping_stats(hist)
        ad = self._last_adapter
        return {
            "host": host,
            **stats,
            "down_bps": self._down_bps,
            "up_bps": self._up_bps,
            "adapter_kind": ad["kind"] if ad else None,
            "adapter_alias": ad["alias"] if ad else None,
            "rx_link_mbps": ad["rx_link_mbps"] if ad else None,
            "ping_history": hist,
        }

    def get_full_state(self) -> dict:
        summary = self.sample_summary()
        ad = self._last_adapter
        if_guid = ad["guid"] if ad else None
        dns_state = read_adapter_dns_state(if_guid)
        tweaks = get_tweaks_state(if_guid)
        snap = load_network_snapshot()
        return {
            "adapter": ad,
            "summary": summary,
            "tweaks": tweaks,
            "dns": {
                **dns_state,
                "presets": list(DNS_PRESETS.values()),
            },
            "host_presets": PING_HOST_PRESETS,
            "has_snapshot": bool(snap and (snap.get("tweaks") or snap.get("dns"))),
            "is_admin": is_admin(),
        }

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
