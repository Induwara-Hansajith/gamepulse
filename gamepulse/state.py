"""Persistent local settings, games list, active boost snapshot, and history."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_LOCK = threading.Lock()

DEFAULT_SETTINGS: dict = {
    "auto_detect_games": True,
    "auto_watch_games": False,
    "auto_restore_on_exit": True,
    "ram_auto_trim_enabled": False,
    "ram_auto_trim_threshold_pct": 85,
    "ram_trim_during_game": False,
    "boost_trim_ram": True,
    "boost_purge_standby": True,
    "boost_switch_power": True,
    "boost_power_preset": "gaming",
    "boost_close_apps": False,
    "boost_lower_priority": True,
    "boost_game_priority": "above_normal",
    "boost_optimize_network": False,
    "network_ping_host": "1.1.1.1",
    "close_app_list": [
        "discord.exe",
        "spotify.exe",
        "steamwebhelper.exe",
        "epicgameslauncher.exe",
        "onedrive.exe",
        "teams.exe",
        "slack.exe",
    ],
    "games": [],
    "removed_game_paths": [],
}

ALLOWED_PRIORITIES = {"normal", "above_normal", "high"}
ALLOWED_PRESETS = {"balanced", "gaming", "quiet"}


def app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = Path(base) / "GamePulse"
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_file() -> Path:
    return app_data_dir() / "settings.json"


def snapshot_file() -> Path:
    return app_data_dir() / "boost_snapshot.json"


def history_file() -> Path:
    return app_data_dir() / "history.jsonl"


def network_snapshot_file() -> Path:
    return app_data_dir() / "network_snapshot.json"


def _sanitize_game(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    raw_path = str(item.get("exe_path") or "").strip()
    if not raw_path:
        return None
    norm = os.path.normpath(raw_path)
    name = str(item.get("name") or Path(norm).stem).strip()[:80]
    exe_name = os.path.basename(norm).lower()
    if not exe_name.endswith(".exe"):
        return None
    return {
        "id": str(item.get("id") or exe_name + ":" + str(abs(hash(os.path.normcase(norm))) % 100000)),
        "name": name or exe_name,
        "exe_path": norm,
        "exe_name": exe_name,
        "source": str(item.get("source") or "manual")[:24],
        "auto_boost": bool(item.get("auto_boost", True)),
        "prefer_dgpu": bool(item.get("prefer_dgpu", True)),
    }


def load_settings() -> dict:
    with _LOCK:
        data = json.loads(json.dumps(DEFAULT_SETTINGS))
        path = settings_file()
        if path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for key in DEFAULT_SETTINGS:
                        if key in saved:
                            data[key] = saved[key]
            except (OSError, json.JSONDecodeError):
                pass
        return data


def save_settings(updates: dict) -> dict:
    with _LOCK:
        current = json.loads(json.dumps(DEFAULT_SETTINGS))
        path = settings_file()
        if path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for key in DEFAULT_SETTINGS:
                        if key in saved:
                            current[key] = saved[key]
            except (OSError, json.JSONDecodeError):
                pass

        for bkey in (
            "auto_detect_games",
            "auto_watch_games",
            "auto_restore_on_exit",
            "ram_auto_trim_enabled",
            "ram_trim_during_game",
            "boost_trim_ram",
            "boost_purge_standby",
            "boost_switch_power",
            "boost_close_apps",
            "boost_lower_priority",
            "boost_optimize_network",
        ):
            if bkey in updates:
                current[bkey] = bool(updates[bkey])

        if "network_ping_host" in updates:
            raw_host = str(updates["network_ping_host"] or "").strip()
            if raw_host and len(raw_host) <= 128 and ".." not in raw_host:
                current["network_ping_host"] = raw_host

        if "ram_auto_trim_threshold_pct" in updates:
            try:
                pct = int(updates["ram_auto_trim_threshold_pct"])
                if 60 <= pct <= 98:
                    current["ram_auto_trim_threshold_pct"] = pct
            except (TypeError, ValueError):
                pass

        if "boost_power_preset" in updates and str(updates["boost_power_preset"]) in ALLOWED_PRESETS:
            current["boost_power_preset"] = str(updates["boost_power_preset"])

        if "boost_game_priority" in updates and str(updates["boost_game_priority"]) in ALLOWED_PRIORITIES:
            current["boost_game_priority"] = str(updates["boost_game_priority"])

        if "close_app_list" in updates and isinstance(updates["close_app_list"], list):
            cleaned_apps: list[str] = []
            seen: set[str] = set()
            for raw in updates["close_app_list"][:50]:
                val = str(raw).strip().lower()
                if val and not val.endswith(".exe"):
                    val += ".exe"
                if val and val not in seen:
                    seen.add(val)
                    cleaned_apps.append(val)
            current["close_app_list"] = cleaned_apps

        if "games" in updates and isinstance(updates["games"], list):
            cleaned_games: list[dict] = []
            seen_paths: set[str] = set()
            for item in updates["games"][:100]:
                g = _sanitize_game(item)
                if g is None:
                    continue
                key = os.path.normcase(g["exe_path"])
                if key not in seen_paths:
                    seen_paths.add(key)
                    cleaned_games.append(g)
            current["games"] = cleaned_games

        if "removed_game_paths" in updates and isinstance(updates["removed_game_paths"], list):
            cleaned_rm: list[str] = []
            seen_rm: set[str] = set()
            for raw_p in updates["removed_game_paths"][:200]:
                np = os.path.normcase(os.path.normpath(str(raw_p or "").strip()))
                if np and np not in seen_rm:
                    seen_rm.add(np)
                    cleaned_rm.append(np)
            current["removed_game_paths"] = cleaned_rm

        path.write_text(json.dumps(current, indent=2), encoding="utf-8")
        return current


def load_snapshot() -> dict | None:
    with _LOCK:
        path = snapshot_file()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None


def save_snapshot(data: dict | None) -> None:
    with _LOCK:
        path = snapshot_file()
        if data is None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)


def load_network_snapshot() -> dict | None:
    with _LOCK:
        path = network_snapshot_file()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None


def save_network_snapshot(data: dict | None) -> None:
    with _LOCK:
        path = network_snapshot_file()
        if data is None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)


def append_history(entry: dict) -> dict:
    record = {
        "id": f"{int(time.time() * 1000)}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **entry,
    }
    with _LOCK:
        with history_file().open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def load_history(limit: int = 80) -> dict:
    with _LOCK:
        path = history_file()
        entries: list[dict] = []
        if path.exists():
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            except OSError:
                pass
    total_ram_freed = sum(int(e.get("ram_freed_bytes", 0) or 0) for e in entries)
    total_shader_freed = sum(int(e.get("shader_freed_bytes", 0) or 0) for e in entries)
    total_boosts = sum(1 for e in entries if e.get("kind") == "boost")
    entries.reverse()
    return {
        "entries": entries[:limit],
        "total_runs": len(entries),
        "total_boosts": total_boosts,
        "total_ram_freed_bytes": total_ram_freed,
        "total_shader_freed_bytes": total_shader_freed,
        "log_path": str(history_file()),
    }
