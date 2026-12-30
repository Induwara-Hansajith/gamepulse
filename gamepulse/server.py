"""Loopback-only HTTP server, auto-game watcher, and Edge app window for GamePulse."""

from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .icon import ensure_icon
from .network import (
    apply_dns_preset,
    apply_gaming_network_profile,
    apply_network_tweak,
    benchmark_dns,
    flush_dns_cache,
    restore_network_defaults,
)
from .optimizer import (
    apply_cpu_setting,
    apply_power_preset,
    boost_now,
    clear_shader_caches,
    detect_running_game,
    discover_installed_games,
    get_exe_gpu_pref,
    get_gaming_flags,
    get_power_state,
    merge_discovered_games,
    optimize_ram,
    restore_boost,
    scan_shader_caches,
    set_active_power_scheme,
    set_exe_gpu_pref,
    set_gaming_flag,
)
from .state import (
    app_data_dir,
    load_history,
    load_settings,
    load_snapshot,
    save_settings,
)
from .telemetry import TelemetrySampler
from .win_api import (
    IS_WINDOWS,
    create_desktop_shortcut,
    empty_process_working_set,
    get_work_area_size,
    is_admin,
    launch_exe,
    list_processes,
    open_in_explorer,
    pick_exe_dialog,
    relaunch_as_admin,
    set_extra_protected_process,
    terminate_process_tree,
)


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _resource_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if _is_frozen() and meipass:
        return Path(meipass) / "gamepulse"
    return Path(__file__).resolve().parent


def _launch_target() -> str:
    if _is_frozen():
        return sys.executable
    return str(ROOT_SCRIPT)


def _log_server(msg: str) -> None:
    """Append lifecycle/error diagnostics to %LOCALAPPDATA%\\GamePulse\\server.log."""
    try:
        log_path = app_data_dir() / "server.log"
        if log_path.exists() and log_path.stat().st_size > 131072:
            tail = log_path.read_text(encoding="utf-8", errors="ignore")[-65536:]
            log_path.write_text(tail, encoding="utf-8")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] pid={os.getpid()} admin={is_admin()} {msg}\n")
    except OSError:
        pass


def should_auto_elevate(
    *,
    is_win: bool,
    admin: bool,
    no_browser: bool,
    snapshot: bool,
    no_elevate: bool,
    ready_file: str | None,
    elevated_attempt: bool,
) -> bool:
    """Return True when an interactive launch should auto-elevate via UAC once."""
    return bool(
        is_win
        and not admin
        and not no_browser
        and not snapshot
        and not no_elevate
        and not ready_file
        and not elevated_attempt
    )


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # type: ignore[override]
        # Avoid AttributeError when pythonw.exe has sys.stderr = None.
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        _log_server(f"http_error from={client_address} err={exc!r}")


ROOT_SCRIPT = Path(__file__).resolve().parent.parent / "GamePulse.pyw"
STATIC_DIR = _resource_dir() / "static"


class AppState:
    def __init__(self, token: str, auto_shutdown: bool = True) -> None:
        self.token = token
        self.auto_shutdown = auto_shutdown
        self.lock = threading.Lock()
        self.sampler = TelemetrySampler()
        self.last_telemetry: dict | None = None
        self.last_ram_trim_ts: float = 0.0
        self.active_watched_game: str | None = None
        self.running_game: dict | None = None
        self.discovered_cache: list[dict] = []
        self.last_game_scan_at: float = 0.0
        self.last_auto_added_count: int = 0
        self.auto_boosted_active: bool = False
        self.watcher_note: str = ""
        self.last_heartbeat: float = 0.0
        self.bye_at: float | None = None
        self.window_proc: subprocess.Popen | None = None
        self.shutdown_event = threading.Event()
        self.port: int = 0
        self.icon_path: Path | None = None


def _decorate_games(games: list[dict]) -> list[dict]:
    return [
        {**g, "gpu_pref": get_exe_gpu_pref(g["exe_path"]), "exists": os.path.isfile(g["exe_path"])}
        for g in (games or [])
    ]


def auto_sync_games(state: AppState, force_merge: bool = False) -> dict:
    """Discover installed games and auto-add new ones (respecting removed_game_paths)."""
    settings = load_settings()
    discovered = discover_installed_games()
    added = 0
    if force_merge or settings.get("auto_detect_games", True):
        merged, added = merge_discovered_games(
            settings.get("games", []),
            discovered,
            settings.get("removed_game_paths", []),
        )
        if added > 0:
            settings = save_settings({"games": merged})
    now = time.time()
    with state.lock:
        state.discovered_cache = discovered
        state.last_game_scan_at = now
        state.last_auto_added_count = added
    return {
        "discovered_count": len(discovered),
        "added_count": added,
        "last_game_scan_at": now,
        "settings": {**settings, "games": _decorate_games(settings.get("games", []))},
    }


def _background_monitor(state: AppState) -> None:
    """Auto-sync installed games, detect running games, and run optional auto-boost/RAM trim."""
    last_game_check = 0.0
    last_scan_check = 0.0
    # Immediate initial auto-detection on startup without blocking HTTP launch
    if load_settings().get("auto_detect_games", True):
        try:
            auto_sync_games(state)
            last_scan_check = time.time()
        except Exception:
            pass

    while not state.shutdown_event.is_set():
        time.sleep(2.5)
        try:
            now = time.time()
            settings = load_settings()
            snap = load_snapshot()
            boost_active = bool(snap and snap.get("active"))

            # Periodically rescan installed libraries (every 10 min) when auto-detect is ON
            if settings.get("auto_detect_games", True) and (now - last_scan_check) >= 600.0:
                last_scan_check = now
                try:
                    auto_sync_games(state)
                except Exception:
                    pass

            # Live running-game detection (runs when auto-detect OR auto-watch is enabled)
            if settings.get("auto_detect_games", True) or settings.get("auto_watch_games") or state.auto_boosted_active:
                if (now - last_game_check) >= 4.0:
                    last_game_check = now
                    with state.lock:
                        disc_cache = list(state.discovered_cache)
                    procs = list_processes(include_paths=True)
                    running = detect_running_game(procs, settings.get("games", []), disc_cache)

                    if running and not boost_active and settings.get("auto_watch_games") and running.get("auto_boost", True):
                        res = boost_now(trigger=f"auto:{running['name']}", game_exe_names=[running["exe_name"]])
                        if res.get("ok"):
                            with state.lock:
                                state.running_game = running
                                state.active_watched_game = running["name"]
                                state.auto_boosted_active = True
                                state.watcher_note = f"Auto-boosted for {running['name']}"
                    elif not running and boost_active and state.auto_boosted_active and settings.get("auto_restore_on_exit", True):
                        prev_game = state.active_watched_game or "game"
                        restore_boost(reason=f"auto_exit:{prev_game}")
                        with state.lock:
                            state.running_game = None
                            state.active_watched_game = None
                            state.auto_boosted_active = False
                            state.watcher_note = f"Restored after {prev_game} exited"
                    elif running:
                        with state.lock:
                            state.running_game = running
                            state.active_watched_game = running["name"]
                    else:
                        with state.lock:
                            state.running_game = None
                            state.active_watched_game = None

            # Optional auto-RAM trim (skips mid-game by default to avoid stutter)
            if settings.get("ram_auto_trim_enabled"):
                if (now - state.last_ram_trim_ts) >= 90.0:
                    in_game = bool(state.active_watched_game)
                    if not in_game or settings.get("ram_trim_during_game"):
                        from .win_api import get_memory_status

                        mem = get_memory_status()
                        threshold = int(settings.get("ram_auto_trim_threshold_pct", 85))
                        if mem["load_pct"] >= threshold:
                            state.last_ram_trim_ts = now
                            optimize_ram(
                                trim_working_sets=True,
                                purge_standby=is_admin(),
                                low_priority_only=True,
                                reason=f"auto_threshold:{mem['load_pct']}%",
                            )
        except Exception as exc:
            _log_server(f"monitor_error err={exc!r}")


def make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _valid_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            return host in {f"127.0.0.1:{state.port}", f"localhost:{state.port}"}

        def _valid_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return origin.strip().lower() in {f"http://127.0.0.1:{state.port}", f"http://localhost:{state.port}"}

        def _has_token(self, query_token: str | None = None) -> bool:
            hdr = self.headers.get("X-GamePulse-Token") or ""
            if hdr and hmac.compare_digest(hdr, state.token):
                return True
            if query_token and hmac.compare_digest(query_token, state.token):
                return True
            raw_cookie = self.headers.get("Cookie")
            if raw_cookie:
                try:
                    c = SimpleCookie()
                    c.load(raw_cookie)
                    if "gp_token" in c and hmac.compare_digest(c["gp_token"].value, state.token):
                        return True
                except Exception:
                    pass
            return False

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 2 * 1024 * 1024:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _serve_static(self, rel_name: str, set_cookie: bool = False) -> None:
            target = (STATIC_DIR / rel_name).resolve()
            if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                self._send_json(403, {"error": "Forbidden"})
                return
            if not target.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            content = target.read_bytes()
            if rel_name == "index.html":
                content = content.decode("utf-8").replace("__GAMEPULSE_TOKEN__", state.token).encode("utf-8")
            ctype, _ = mimetypes.guess_type(str(target))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none';",
            )
            if set_cookie:
                self.send_header("Set-Cookie", f"gp_token={state.token}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:
            if not self._valid_host():
                self._send_json(403, {"error": "Invalid host"})
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qt = (parse_qs(parsed.query).get("t") or [None])[0]

            if path in ("/", "/index.html"):
                if not self._has_token(qt):
                    self._send_json(403, {"error": "Open GamePulse via its launcher."})
                    return
                with state.lock:
                    state.last_heartbeat = time.time()
                    state.bye_at = None
                self._serve_static("index.html", set_cookie=True)
                return

            if path in ("/styles.css", "/app.js", "/favicon.ico"):
                if path == "/favicon.ico":
                    if state.icon_path and state.icon_path.exists():
                        data = state.icon_path.read_bytes()
                        self.send_response(200)
                        self.send_header("Content-Type", "image/x-icon")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    self._send_json(404, {"error": "No icon"})
                    return
                self._serve_static(path.lstrip("/"))
                return

            if not self._has_token():
                self._send_json(403, {"error": "Unauthorized"})
                return

            if path == "/api/status":
                with state.lock:
                    state.last_heartbeat = time.time()
                    state.bye_at = None
                tel = state.sampler.sample(force_processes=True)
                settings = load_settings()
                games_out = _decorate_games(settings.get("games", []))
                with state.lock:
                    running_g = state.running_game
                    last_scan = state.last_game_scan_at
                    disc_cnt = len(state.discovered_cache)
                self._send_json(
                    200,
                    {
                        "version": __version__,
                        "is_admin": is_admin(),
                        "system": state.sampler.get_system_summary(),
                        "telemetry": tel,
                        "power": get_power_state(),
                        "gaming_flags": get_gaming_flags(),
                        "shaders": scan_shader_caches(),
                        "network": state.sampler.get_network_state(),
                        "settings": {**settings, "games": games_out},
                        "snapshot": load_snapshot(),
                        "history": load_history(limit=60),
                        "watcher_note": state.watcher_note,
                        "active_watched_game": state.active_watched_game,
                        "running_game": running_g,
                        "last_game_scan_at": last_scan,
                        "discovered_count": disc_cnt,
                    },
                )
                return

            if path == "/api/telemetry":
                force_p = (parse_qs(parsed.query).get("procs") or ["0"])[0] == "1"
                tel = state.sampler.sample(force_processes=force_p)
                settings = load_settings()
                with state.lock:
                    state.last_heartbeat = time.time()
                    state.bye_at = None
                    state.last_telemetry = tel
                    running_g = state.running_game
                    last_scan = state.last_game_scan_at
                    disc_cnt = len(state.discovered_cache)
                self._send_json(
                    200,
                    {
                        "telemetry": tel,
                        "snapshot": load_snapshot(),
                        "watcher_note": state.watcher_note,
                        "active_watched_game": state.active_watched_game,
                        "running_game": running_g,
                        "last_game_scan_at": last_scan,
                        "discovered_count": disc_cnt,
                        "games_count": len(settings.get("games", [])),
                    },
                )
                return

            if path == "/api/power":
                self._send_json(200, get_power_state())
                return

            if path == "/api/gpu":
                self._send_json(200, {"gaming_flags": get_gaming_flags(), "shaders": scan_shader_caches()})
                return

            if path == "/api/network":
                self._send_json(200, state.sampler.get_network_state())
                return

            if path == "/api/games/discover":
                self._send_json(200, {"games": discover_installed_games()})
                return

            if path == "/api/games":
                settings = load_settings()
                with state.lock:
                    running_g = state.running_game
                    last_scan = state.last_game_scan_at
                    disc_cnt = len(state.discovered_cache)
                self._send_json(
                    200,
                    {
                        "settings": {**settings, "games": _decorate_games(settings.get("games", []))},
                        "running_game": running_g,
                        "last_game_scan_at": last_scan,
                        "discovered_count": disc_cnt,
                    },
                )
                return

            if path == "/api/history":
                self._send_json(200, load_history(limit=80))
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._valid_host() or not self._valid_origin():
                self._send_json(403, {"error": "Forbidden origin"})
                return
            if not self._has_token():
                self._send_json(403, {"error": "Unauthorized"})
                return

            path = urlparse(self.path).path
            body = self._read_json()

            if path == "/api/heartbeat":
                with state.lock:
                    state.last_heartbeat = time.time()
                    state.bye_at = None
                self._send_json(200, {"ok": True})
                return

            if path == "/api/bye":
                with state.lock:
                    state.bye_at = time.time()
                self._send_json(200, {"ok": True})
                return

            if path == "/api/ram/optimize":
                res = optimize_ram(
                    trim_working_sets=bool(body.get("trim_working_sets", True)),
                    flush_modified=bool(body.get("flush_modified", False)),
                    purge_standby=bool(body.get("purge_standby", True)),
                    low_priority_only=bool(body.get("low_priority_only", False)),
                    system_empty_working_sets=bool(body.get("system_empty_working_sets", False)),
                    reason="manual",
                )
                self._send_json(200, {"result": res, "telemetry": state.sampler.sample(force_processes=True), "history": load_history(limit=60)})
                return

            if path == "/api/ram/trim-app":
                exe_name = str(body.get("name") or "").strip().lower()
                if not exe_name:
                    self._send_json(400, {"error": "Missing app name"})
                    return
                procs = list_processes(include_paths=False)
                trimmed = 0
                blocked = False
                for p in procs:
                    if p["name_lower"] == exe_name:
                        if p["protected"] or p["anti_cheat"]:
                            blocked = True
                            continue
                        if empty_process_working_set(p["pid"]):
                            trimmed += 1
                self._send_json(
                    200,
                    {
                        "ok": trimmed > 0,
                        "trimmed": trimmed,
                        "blocked": blocked,
                        "telemetry": state.sampler.sample(force_processes=True),
                    },
                )
                return

            if path == "/api/boost":
                res = boost_now(trigger="manual")
                self._send_json(
                    200 if res.get("ok") else 409,
                    {
                        **res,
                        "power": get_power_state(),
                        "telemetry": state.sampler.sample(force_processes=True),
                        "history": load_history(limit=60),
                    },
                )
                return

            if path == "/api/restore":
                res = restore_boost(reason="manual")
                with state.lock:
                    state.auto_boosted_active = False
                    state.watcher_note = ""
                self._send_json(
                    200 if res.get("ok") else 409,
                    {
                        **res,
                        "power": get_power_state(),
                        "telemetry": state.sampler.sample(force_processes=True),
                        "history": load_history(limit=60),
                    },
                )
                return

            if path == "/api/power/scheme":
                ok, msg = set_active_power_scheme(str(body.get("guid") or ""))
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "power": get_power_state()})
                return

            if path == "/api/power/preset":
                res = apply_power_preset(str(body.get("preset") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/power/setting":
                alias = str(body.get("alias") or "")
                ac_v = body.get("ac")
                dc_v = body.get("dc")
                ok, msg = apply_cpu_setting(
                    alias,
                    ac_val=int(ac_v) if ac_v is not None else None,
                    dc_val=int(dc_v) if dc_v is not None else None,
                )
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "power": get_power_state()})
                return

            if path == "/api/gpu/flag":
                flag = str(body.get("flag") or "")
                enabled = bool(body.get("enabled", False))
                ok, msg = set_gaming_flag(flag, enabled)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "gaming_flags": get_gaming_flags()})
                return

            if path == "/api/gpu/shaders/clear":
                ids = body.get("cache_ids")
                if not isinstance(ids, list) or not ids:
                    self._send_json(400, {"error": "Select at least one shader cache."})
                    return
                if not bool(body.get("confirm", False)):
                    self._send_json(400, {"error": "Confirmation required before clearing shader caches."})
                    return
                res = clear_shader_caches([str(x) for x in ids if isinstance(x, str)])
                self._send_json(200, {"result": res, "history": load_history(limit=60)})
                return

            if path == "/api/network/ping-host":
                raw_host = str(body.get("host") or "").strip()
                ok, out = state.sampler.set_ping_host(raw_host)
                if ok:
                    save_settings({"network_ping_host": out})
                self._send_json(
                    200 if ok else 400,
                    {"ok": ok, "message": f"Ping monitor target set to {out}." if ok else out, "network": state.sampler.get_network_state()},
                )
                return

            if path == "/api/network/flush-dns":
                res = flush_dns_cache()
                self._send_json(
                    200 if res.get("ok") else 400,
                    {**res, "network": state.sampler.get_network_state(), "history": load_history(limit=60)},
                )
                return

            if path == "/api/network/dns/benchmark":
                results = benchmark_dns()
                self._send_json(200, {"ok": True, "results": results, "network": state.sampler.get_network_state()})
                return

            if path == "/api/network/dns/apply":
                preset = str(body.get("preset") or "").strip().lower()
                ok, msg = apply_dns_preset(preset)
                self._send_json(
                    200 if ok else 400,
                    {"ok": ok, "message": msg, "network": state.sampler.get_network_state(), "history": load_history(limit=60)},
                )
                return

            if path == "/api/network/tweak":
                key = str(body.get("key") or "").strip()
                enabled = bool(body.get("enabled", False))
                ok, msg = apply_network_tweak(key, enabled)
                self._send_json(
                    200 if ok else 400,
                    {"ok": ok, "message": msg, "network": state.sampler.get_network_state()},
                )
                return

            if path == "/api/network/apply-profile":
                include_nagle = bool(body.get("include_nagle", False))
                res = apply_gaming_network_profile(include_nagle=include_nagle)
                self._send_json(
                    200 if res.get("ok") else 400,
                    {**res, "network": state.sampler.get_network_state(), "history": load_history(limit=60)},
                )
                return

            if path == "/api/network/restore":
                res = restore_network_defaults()
                self._send_json(
                    200 if res.get("ok") else 400,
                    {**res, "network": state.sampler.get_network_state(), "history": load_history(limit=60)},
                )
                return

            if path == "/api/games/pref":
                exe_path = str(body.get("exe_path") or "")
                pref = int(body.get("pref", 2))
                ok, msg = set_exe_gpu_pref(exe_path, pref)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "pref": get_exe_gpu_pref(exe_path)})
                return

            if path == "/api/games/launch":
                exe_path = str(body.get("exe_path") or "")
                settings = load_settings()
                known = {os.path.normcase(os.path.normpath(g["exe_path"])) for g in settings.get("games", [])}
                if os.path.normcase(os.path.normpath(exe_path)) not in known:
                    self._send_json(403, {"error": "Add the game to your saved list before launching."})
                    return
                if bool(body.get("boost_first", True)):
                    snap = load_snapshot()
                    if not (snap and snap.get("active")):
                        boost_now(trigger=f"launch:{os.path.basename(exe_path)}", game_exe_names=[os.path.basename(exe_path)])
                        with state.lock:
                            state.auto_boosted_active = True
                            state.active_watched_game = os.path.basename(exe_path)
                ok, err = launch_exe(exe_path)
                self._send_json(200 if ok else 400, {"ok": ok, "error": err, "snapshot": load_snapshot()})
                return

            if path == "/api/games/rescan":
                res = auto_sync_games(state, force_merge=True)
                self._send_json(200, res)
                return

            if path == "/api/games/browse":
                chosen = pick_exe_dialog()
                self._send_json(200, {"exe_path": chosen})
                return

            if path == "/api/settings":
                updated = save_settings(body)
                games_out = [
                    {**g, "gpu_pref": get_exe_gpu_pref(g["exe_path"]), "exists": os.path.isfile(g["exe_path"])}
                    for g in updated.get("games", [])
                ]
                self._send_json(200, {"settings": {**updated, "games": games_out}})
                return

            if path == "/api/relaunch-admin":
                if is_admin():
                    self._send_json(200, {"ok": True, "already_admin": True})
                    return
                ready_path = app_data_dir() / f"gp_ready_{secrets.token_hex(8)}.ready"
                ok, code = relaunch_as_admin(_launch_target(), ["--ready-file", str(ready_path)])
                if not ok:
                    cancelled = code in (5, 1223)
                    msg = "Admin prompt was cancelled." if cancelled else f"Could not request Admin rights (code {code})."
                    self._send_json(200 if cancelled else 500, {"ok": False, "cancelled": cancelled, "error": msg})
                    return
                confirmed = _wait_for_ready_file(ready_path, timeout_s=10.0)
                if not confirmed:
                    self._send_json(
                        500,
                        {"ok": False, "error": "The Admin window did not confirm startup. Check startup_error.log in %LOCALAPPDATA%\\GamePulse."},
                    )
                    return
                if not confirmed.get("is_admin"):
                    self._send_json(500, {"ok": False, "error": "The relaunched instance started without Admin rights."})
                    return
                threading.Timer(0.4, _close_window_and_shutdown, args=(state,)).start()
                self._send_json(200, {"ok": True, "launched": True})
                return

            if path == "/api/shortcut":
                ok, msg = create_desktop_shortcut(_launch_target(), str(state.icon_path) if state.icon_path else None)
                self._send_json(200 if ok else 500, {"ok": ok, "message": msg})
                return

            if path == "/api/open-logs":
                ok, err = open_in_explorer(str(app_data_dir()))
                self._send_json(200 if ok else 500, {"ok": ok, "error": err})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return Handler


def _find_app_browser() -> str | None:
    pf86 = os.environ.get("ProgramFiles(x86)", "")
    pf = os.environ.get("ProgramFiles", "")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pf86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pf, r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.join(local, r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.join(pf, r"Chromium\Application\chrome.exe"),
        os.path.join(local, r"Chromium\Application\chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("brave")


def profile_dir_for_mode(elevated: bool) -> Path:
    return app_data_dir() / ("window_profile_admin" if elevated else "window_profile")


def _wait_for_ready_file(ready_path: Path, timeout_s: float = 10.0) -> dict | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if ready_path.exists():
            try:
                data = json.loads(ready_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {"ok": True}
            except (OSError, json.JSONDecodeError):
                time.sleep(0.1)
                continue
            finally:
                try:
                    ready_path.unlink(missing_ok=True)
                except OSError:
                    pass
        time.sleep(0.15)
    return None


def _write_ready_file(raw_path: str | None, port: int) -> None:
    if not raw_path:
        return
    try:
        p = Path(raw_path).resolve()
        if not (p.name.startswith("gp_ready_") and p.suffix == ".ready"):
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "port": port, "is_admin": is_admin()}), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _close_window_and_shutdown(state: AppState) -> None:
    _log_server("shutdown reason=relaunch_handoff")
    with state.lock:
        proc = state.window_proc
    if proc is not None and proc.poll() is None:
        terminate_process_tree(proc.pid)
    state.shutdown_event.set()


def _launch_desktop_window(url: str, state: AppState, elevated: bool | None = None) -> bool:
    browser = _find_app_browser()
    if browser:
        set_extra_protected_process(os.path.basename(browser))
        use_admin = is_admin() if elevated is None else bool(elevated)
        profile_dir = profile_dir_for_mode(use_admin)
        profile_dir.mkdir(parents=True, exist_ok=True)
        work_w, work_h = get_work_area_size()
        win_w = min(1220, max(780, work_w - 40))
        win_h = min(820, max(540, work_h - 40))
        cmd = [
            browser,
            f"--app={url}",
            f"--window-size={win_w},{win_h}",
            f"--user-data-dir={profile_dir}",
            "--disk-cache-size=1048576",
            "--media-cache-size=1",
            "--disable-gpu-shader-disk-cache",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-gpu-program-cache",
            "--disable-sync",
            "--disable-extensions",
            "--disable-features=msEdgeSidebarV2",
        ]
        try:
            proc = subprocess.Popen(cmd)
            with state.lock:
                state.window_proc = proc
            return True
        except OSError:
            pass
    webbrowser.open(url)
    return False


def _watch_lifetime(state: AppState, server: ThreadingHTTPServer) -> None:
    started = time.time()
    reason = "event_set"
    while not state.shutdown_event.is_set():
        time.sleep(1.0)
        if not state.auto_shutdown:
            continue
        with state.lock:
            hb = state.last_heartbeat
            bye = state.bye_at
            proc = state.window_proc
        now = time.time()
        # Any active /api/status, /api/telemetry, or /api/heartbeat clears bye_at and updates hb,
        # so reloads or spurious beacons never kill the server while the UI is open.
        if bye is not None and (now - bye) > 8.0 and (hb <= bye):
            reason = f"bye_timeout bye_age={now - bye:.1f}s hb_minus_bye={hb - bye:.1f}s"
            state.shutdown_event.set()
            break
        if proc is not None and proc.poll() is not None and hb > 0 and (now - hb) > 8.0:
            reason = f"window_exited rc={proc.poll()} hb_age={now - hb:.1f}s"
            state.shutdown_event.set()
            break
        if hb == 0 and (now - started) > 60.0:
            reason = f"no_first_heartbeat elapsed={now - started:.1f}s"
            state.shutdown_event.set()
            break
    _log_server(f"shutdown reason={reason}")
    server.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GamePulse game optimizer")
    parser.add_argument("--no-browser", action="store_true", help="Run server without opening a window")
    parser.add_argument("--no-elevate", action="store_true", help="Do not automatically prompt for Administrator")
    parser.add_argument("--port", type=int, default=0, help="Port to bind on 127.0.0.1")
    parser.add_argument("--snapshot", action="store_true", help="Print read-only telemetry/power JSON and exit")
    parser.add_argument("--ready-file", default=None, help="Internal handshake file path after relaunch")
    parser.add_argument("--elevated-attempt", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.snapshot:
        sampler = TelemetrySampler()
        sampler._fan_monitor.probe_now()
        time.sleep(0.25)
        payload = {
            "version": __version__,
            "is_admin": is_admin(),
            "system": sampler.get_system_summary(),
            "telemetry": sampler.sample(force_processes=True),
            "power": get_power_state(),
            "gaming_flags": get_gaming_flags(),
            "shaders": scan_shader_caches(),
            "discovered_games": discover_installed_games(),
        }
        sampler.close()
        if sys.stdout is not None:
            print(json.dumps(payload, indent=2))
        return 0

    if should_auto_elevate(
        is_win=IS_WINDOWS,
        admin=is_admin(),
        no_browser=args.no_browser,
        snapshot=args.snapshot,
        no_elevate=args.no_elevate,
        ready_file=args.ready_file,
        elevated_attempt=args.elevated_attempt,
    ):
        ready_path = app_data_dir() / f"gp_ready_{secrets.token_hex(8)}.ready"
        extra = ["--ready-file", str(ready_path), "--elevated-attempt"]
        if args.port:
            extra.extend(["--port", str(args.port)])
        ok, code = relaunch_as_admin(_launch_target(), extra)
        if ok:
            confirmed = _wait_for_ready_file(ready_path, timeout_s=15.0)
            if confirmed:
                _log_server(f"auto_elevate_handoff child_pid={confirmed.get('pid')} child_admin={confirmed.get('is_admin')}")
                return 0
            _log_server("auto_elevate_no_ready_fallback")
        else:
            _log_server(f"auto_elevate_fallback code={code}")

    token = secrets.token_urlsafe(24)
    state = AppState(token=token, auto_shutdown=not args.no_browser)
    state.icon_path = ensure_icon(app_data_dir() / "gamepulse.ico", sizes=(16, 32, 48, 64))

    server = QuietThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    state.port = server.server_address[1]
    url = f"http://127.0.0.1:{state.port}/?t={token}"
    _log_server(
        f"startup version={__version__} port={state.port} auto_shutdown={state.auto_shutdown} elevated_attempt={args.elevated_attempt}"
    )

    threading.Thread(target=_watch_lifetime, args=(state, server), daemon=True).start()
    threading.Thread(target=_background_monitor, args=(state,), daemon=True).start()

    if args.no_browser:
        if sys.stdout is not None:
            print(f"GAMEPULSE_URL={url}", flush=True)
        _write_ready_file(args.ready_file, state.port)
    else:
        _launch_desktop_window(url, state)
        _write_ready_file(args.ready_file, state.port)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log_server("shutdown reason=keyboard_interrupt")
        state.shutdown_event.set()
    finally:
        state.sampler.close()
        server.server_close()
    return 0
