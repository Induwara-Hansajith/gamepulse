# GamePulse

Lightweight, zero-dependency, reversible Windows 10/11 game optimizer with a **Neon Red** dark UI, designed to work on **every PC** (desktops, laptops, Intel, AMD, hybrid CPUs, ARM64, NVIDIA/AMD/Intel/Qualcomm GPUs, and localized Windows languages). Combines **Razer Cortex** (Game Boost + Restore snapshot), **QuickCPU** (live core load + AC/DC `powercfg` tuning), **MemReduct** (working-set trim + Admin Standby List purge), **Armoury Crate-style turbofan/thermal telemetry**, automatic game detection, and safe **network optimization**.

## Run
- Double-click `GamePulse.pyw`, `GamePulse.cmd` (forwards CLI flags), or the standalone `GamePulse.Portable.<version>.exe` (built with `--uac-admin` manifest).
- Requests **Administrator** by default via UAC so HP/OEM BIOS fan RPM, Standby List purge, HAGS, and registry-based network tweaks work immediately (pass `--no-elevate` for standard mode; falls back to standard mode if UAC is cancelled).
- Inside **Games & Settings**, click **Create Desktop Shortcut** (sets the Windows `SLDF_RUNAS_USER` Run-as-Admin flag and resolves OneDrive-redirected or custom Desktop folders).
- Read-only CLI check: `python GamePulse.pyw --snapshot`

## Modules
- **Dashboard & Boost**: Live CPU, RAM, GPU, and **Ping** KPIs, **Jet-Engine Turbofan & Thermal Monitor** (4-layer GPU-composited SVG nacelles with 20 wide-chord blades, vortex spiral spinner, sub-Nyquist frame-rate-independent spooling, and motion-blur sheen driven by real RPM/% from HWiNFO64 shared memory, LibreHardwareMonitor/OpenHardwareMonitor, HP OMEN `hpqBIntM`/`hpqBData`, ASUS `AsusAtkWmi_WMNB`, `Win32_Fan`, `nvidia-smi` fan %, and Windows PDH Thermal Zone temps — never fabricating RPM), a smooth **60 FPS HiDPI spline Live Pulse oscilloscope** (`1s` sampling, rolling `60s` window), and reversible **Boost Now / Restore** session snapshot.
- **RAM & Memory**: Working-set trim (non-admin) + Admin Windows Standby List / Modified Page List purge via `NtSetSystemInformation`, optional threshold auto-trim (skips mid-game by default), and per-app safe trim table.
- **CPU & Power**: Auto-fitting per-logical-core live utilization grid (2–64+ cores), language-independent `powercfg` parsing, power plan switcher with Modern Standby fallback, AC/DC aware presets (`Balanced`, `Gaming Performance (AC)`, `Cool / Quiet (Battery)`), and live controls for Min/Max Processor State, Core Parking (`CPMINCORES`/`CPMINCORES1`), Energy Performance Preference (`PERFEPP`), and Boost Mode (`PERFBOOSTMODE`).
- **GPU & Shaders**: Auto-detects all physical GPUs via the Windows Display class registry (64-bit VRAM, discrete-over-integrated ranking). Uses `nvidia-smi` on NVIDIA GPUs and language-independent Windows **PDH GPU Engine / Adapter Memory** counters on AMD, Intel, Qualcomm, and fallback GPUs. Includes Windows gaming flags (**Game Mode**, **Windowed Game Optimizations**, **HAGS**) and shader cache inspector/cleaner covering **NVIDIA**, **AMD Adrenalin**, **Intel**, and **DirectX** caches with symlink safety checks.
- **Network**: Zero-subprocess active adapter detection (`GetBestInterface` / `GetIfEntry2`) with live throughput, pure-Win32 ICMP latency probe (`IcmpSendEcho` — ping, avg/min/max, jitter, packet loss %, customizable target), HiDPI latency spline chart, **DNS benchmark/switcher** (Cloudflare, Google, Quad9, ISP/Auto) + instant `DnsFlushResolverCache`, and 4 safe reversible Admin tweaks (MMCSS `NetworkThrottlingIndex`, `SystemResponsiveness`, Nagle's algorithm per active adapter, Windows Update Delivery Optimization P2P) with snapshot restore and opt-in **Boost Now** integration.
- **Games & Settings**: **Automatically detects installed games** on startup and every 10 minutes across **Steam** (all libraries/drives with real `appmanifest_*.acf` titles), **Epic Games**, **GOG Galaxy**, **Xbox / PC Game Pass**, **Ubisoft Connect**, **EA App / Origin**, **Battle.net**, **Riot Games**, and **DirectX UserGpuPreferences** (respecting removed games). Also **detects running games in real time** with a live `PLAYING` badge and optional auto-boost/restore on exit. Pins games to your High Performance GPU (`GpuPreference=2;`), manages the background close allowlist, and logs history to `%LOCALAPPDATA%\GamePulse\history.jsonl`.

## Safety
- Never touches Windows core processes, Defender, GPU/audio drivers, OEM thermal/fan services (HP, ASUS, Lenovo, Dell/Alienware, MSI, Acer, Gigabyte, Razer), or anti-cheat (`Vanguard`, `EAC`, `BattlEye`, `EA AntiCheat`, `FACEIT`, `Ricochet`, `PunkBuster`, etc.).
- Never sets `Realtime` priority.
- Loopback-only HTTP server with per-launch random token, Host/Origin checks, `HttpOnly` cookie, and separate standard vs Admin browser window profiles.
- Network tweaks save exact original registry values once to `%LOCALAPPDATA%\GamePulse\network_snapshot.json` before modifying them, enabling lossless restore.

## Tests & Build
```powershell
python -m compileall -q GamePulse.pyw gamepulse scripts tests
node --check gamepulse/static/app.js
python -m unittest discover -s tests -v
uv run --no-project --python 3.12 --with pyinstaller python scripts/build.py
```

Pushing a `v*` tag (or running the `Release` workflow manually) builds `GamePulse.Portable.<version>.exe`, `GamePulse.Source.<version>.zip`, and `SHA256SUMS.txt` on `windows-latest` and publishes them to GitHub Releases.
