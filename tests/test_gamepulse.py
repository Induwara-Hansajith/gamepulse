"""Automated safety, localization, universal PC, and logic tests for GamePulse."""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gamepulse import fans as fan_mod
from gamepulse import network as net_mod
from gamepulse import optimizer as opt
from gamepulse import server as srv
from gamepulse import state as st
from gamepulse import telemetry as tel
from gamepulse import win_api as wa
from gamepulse.icon import _render_icon_png, ensure_icon


class GamePulseTests(unittest.TestCase):
    def test_protected_and_anticheat_guards_all_brands(self) -> None:
        protected = (
            "System", "csrss.exe", "lsass.exe", "MsMpEng.exe", "dwm.exe",
            # Anti-cheat
            "vgk.exe", "vgc.exe", "EasyAntiCheat_EOS.exe", "BEService.exe",
            "BEClient_x64.exe", "EAAntiCheat.GameService.exe", "PnkBstrA.exe", "SGuard64.exe",
            # OEM & GPU drivers across brands
            "OmenCommandCenter.exe", "ArmouryCrate.Service.exe", "LenovoVantageService.exe",
            "AWCC.exe", "MSICenter.exe", "PSAgent.exe", "gcc.exe", "Razer Central.exe",
            "amdrsserv.exe", "RadeonSoftware.exe", "IntelGraphicsSoftware.exe", "nvcontainer.exe",
            "NahimicService.exe", "GamePulse.Portable.1.1.0.exe", "msedge.exe",
        )
        for name in protected:
            self.assertTrue(wa.is_protected_process(name, 1234), f"{name} must be protected")
        self.assertTrue(wa.is_anti_cheat("vgk.exe"))
        self.assertTrue(wa.is_anti_cheat("RicochetDriver.exe"))
        self.assertTrue(wa.is_anti_cheat("EAAntiCheat.GameServiceLauncher.exe"))
        self.assertFalse(wa.is_protected_process("spotify.exe", 5555))
        self.assertFalse(wa.is_protected_process("discord.exe", 6666))
        self.assertFalse(wa.is_protected_process("hplayer.exe", 7777))  # Over-broad "hp" prefix fixed
        self.assertTrue(wa.is_protected_process("anything.exe", os.getpid()))
        ok, err = wa.set_process_priority(999999, "realtime")
        self.assertFalse(ok)
        self.assertIn("Disallowed", err or "")

    def test_parsers_localized_powercfg_and_nvidia_dx_tokens(self) -> None:
        # English + German localized powercfg /list output
        schemes_raw = (
            "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n"
            "Energieschema GUID: a353fe83-ce22-4b88-95b6-5861244c1e55  (Höchstleistung) *\n"
        )
        schemes = opt.parse_power_schemes(schemes_raw)
        self.assertEqual(len(schemes), 2)
        self.assertFalse(schemes[0]["active"])
        self.assertTrue(schemes[1]["active"])
        self.assertEqual(schemes[1]["name"], "Höchstleistung")

        # English powercfg /qh
        proc_raw_en = (
            "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n"
            "  Subgroup GUID: 54533251-82be-4824-96c1-47b60b740d00  (Processor power management)\n"
            "    Power Setting GUID: 893dee8e-2bef-41e0-89c6-b55d0929964c  (Minimum processor state)\n"
            "      GUID Alias: PROCTHROTTLEMIN\n"
            "    Current AC Power Setting Index: 0x00000064\n"
            "    Current DC Power Setting Index: 0x00000005\n"
            "    Power Setting GUID: 36687f9e-e3a5-4dbf-b1dc-15eb381c6863  (EPP)\n"
            "      GUID Alias: PERFEPP\n"
            "    Current AC Power Setting Index: 0x00000000\n"
            "    Current DC Power Setting Index: 0x0000003c\n"
        )
        parsed = opt.parse_processor_settings(proc_raw_en)
        self.assertEqual(parsed["PROCTHROTTLEMIN"]["ac"], 100)
        self.assertEqual(parsed["PROCTHROTTLEMIN"]["dc"], 5)
        self.assertEqual(parsed["PERFEPP"]["ac"], 0)
        self.assertEqual(parsed["PERFEPP"]["dc"], 60)

        # Localized (non-English, e.g. German/Japanese) powercfg /qh fallback
        proc_raw_de = (
            "Energieschema GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Ausbalanciert)\n"
            "  Untergruppen-GUID: 54533251-82be-4824-96c1-47b60b740d00  (Prozessorenergieverwaltung)\n"
            "    GUID der Energieeinstellung: 893dee8e-2bef-41e0-89c6-b55d0929964c  (Minimaler Leistungszustand)\n"
            "      Minimum möglicher Wert: 0x00000000\n"
            "      Maximum möglicher Wert: 0x00000064\n"
            "      Aktueller Index der Wechselstromeinstellung: 0x0000000a\n"
            "      Aktueller Index der Gleichstromeinstellung: 0x00000005\n"
            "    GUID der Energieeinstellung: be337238-0d82-4146-a960-4f3749d470c7  (Boost)\n"
            "      Möglicher Einstellungsindex: 0x000\n"
            "      Möglicher Einstellungsindex: 0x002\n"
            "      Aktueller Index der Wechselstromeinstellung: 0x00000002\n"
            "      Aktueller Index der Gleichstromeinstellung: 0x00000001\n"
        )
        parsed_de = opt.parse_processor_settings(proc_raw_de)
        self.assertEqual(parsed_de["PROCTHROTTLEMIN"]["ac"], 10)
        self.assertEqual(parsed_de["PROCTHROTTLEMIN"]["dc"], 5)
        self.assertEqual(parsed_de["PERFBOOSTMODE"]["ac"], 2)
        self.assertEqual(parsed_de["PERFBOOSTMODE"]["dc"], 1)

        # Multi-GPU NVIDIA CSV picks highest-VRAM GPU
        multi_csv = (
            "NVIDIA GeForce GTX 1650, 50, 10, 5, 1000, 4096, 30, [N/A], 1400, 1800, 6000, 6000, P0\n"
            "NVIDIA GeForce RTX 4080, 45, 25, 12, 2400, 16376, 85.2, 320, 2500, 2800, 11201, 11201, P0\n"
        )
        gpu = tel.parse_nvidia_csv_multi(multi_csv)
        self.assertIsNotNone(gpu)
        self.assertEqual(gpu["name"], "NVIDIA GeForce RTX 4080")
        self.assertEqual(gpu["vendor"], "nvidia")
        self.assertEqual(gpu["vram_total_mb"], 16376.0)
        self.assertEqual(gpu["source"], "nvidia-smi")

        tokens = opt.parse_dx_tokens("VRROptimizeEnable=0;AutoHDREnable=1;")
        tokens["SwapEffectUpgradeEnable"] = "1"
        formatted = opt.format_dx_tokens(tokens)
        self.assertIn("VRROptimizeEnable=0;", formatted)
        self.assertIn("AutoHDREnable=1;", formatted)
        self.assertIn("SwapEffectUpgradeEnable=1;", formatted)

    def test_universal_gpu_classification_and_vram(self) -> None:
        self.assertEqual(tel.classify_gpu_vendor("AMD Radeon RX 7800 XT"), "amd")
        self.assertTrue(tel.is_discrete_gpu("AMD Radeon RX 7800 XT", "amd"))
        self.assertFalse(tel.is_discrete_gpu("AMD Radeon(TM) Graphics", "amd"))
        self.assertEqual(tel.classify_gpu_vendor("Intel(R) Arc(TM) B580 Graphics"), "intel")
        self.assertTrue(tel.is_discrete_gpu("Intel(R) Arc(TM) B580 Graphics", "intel"))
        self.assertFalse(tel.is_discrete_gpu("Intel(R) Iris(R) Xe Graphics", "intel"))
        self.assertEqual(tel.classify_gpu_vendor("Qualcomm Adreno X1-85 GPU"), "qualcomm")
        self.assertEqual(tel._decode_vram_bytes(8546942976, 4293918720), 8546942976)
        self.assertEqual(tel._decode_vram_bytes(None, struct.pack("<Q", 12 * 1024**3)), 12 * 1024**3)

        ranked = tel.rank_gpus([
            {"name": "Microsoft Basic Display Adapter", "is_virtual": True, "is_discrete": False, "vram_total_mb": 0},
            {"name": "Intel(R) Graphics", "is_virtual": False, "is_discrete": False, "vram_total_mb": 9216},
            {"name": "AMD Radeon RX 7900 GRE", "is_virtual": False, "is_discrete": True, "vram_total_mb": 16384},
        ])
        self.assertEqual(ranked[0]["name"], "AMD Radeon RX 7900 GRE")
        self.assertEqual(ranked[-1]["name"], "Microsoft Basic Display Adapter")

        self.assertIsInstance(tel._PDH_FMT_DOUBLE, int)
        self.assertIsInstance(tel._PDH_FMT_LARGE, int)
        if wa.IS_WINDOWS:
            mon = tel._PdhGpuMonitor()
            try:
                if mon._available:
                    import time as _t
                    _t.sleep(0.35)
                    sample = mon.sample({"is_discrete": True})
                    self.assertIsNotNone(sample)
                    self.assertEqual(sample["source"], "Windows GPU Engine")
                    self.assertGreaterEqual(sample["util_pct"], 0.0)
                    self.assertLessEqual(sample["util_pct"], 100.0)
            finally:
                mon.close()

    def test_universal_shader_specs_and_game_manifests(self) -> None:
        ids = {s["id"] for s in opt.shader_cache_specs()}
        for expected in ("nvidia_dxcache", "nvidia_glcache", "amd_dxcache", "amd_glvkcache", "intel_cache", "dx_cache"):
            self.assertIn(expected, ids)

        vdf = (
            '"libraryfolders"\n{\n  "0"\n  {\n    "path" "C:\\\\Program Files (x86)\\\\Steam"\n  }\n'
            '  "1"\n  {\n    "path" "D:\\\\Games\\\\SteamLibrary"\n  }\n}\n'
        )
        libs = opt.parse_steam_library_folders(vdf)
        self.assertEqual(len(libs), 2)
        self.assertTrue(libs[1].endswith(r"Games\SteamLibrary"))

        acf = '"AppState"\n{\n  "appid" "2358720"\n  "name" "Black Myth: Wukong"\n  "installdir" "BlackMythWukong"\n}\n'
        self.assertEqual(opt.parse_steam_appmanifest(acf), ("2358720", "Black Myth: Wukong", "BlackMythWukong"))

        epic = opt.parse_epic_manifest({
            "DisplayName": "Alan Wake 2",
            "InstallLocation": r"D:\Epic\AlanWake2",
            "LaunchExecutable": "AlanWake2.exe",
        })
        self.assertEqual(epic["name"], "Alan Wake 2")
        self.assertTrue(epic["exe_path"].endswith("AlanWake2.exe"))

    def test_desktop_no_battery_suppresses_battery_warning(self) -> None:
        fake_schemes = [{"guid": "381b4222-f694-41f0-9685-ff5bb260df2e", "name": "Razer Cortex Power Plan", "active": True}]
        fake_qh = (
            "    Power Setting GUID: 893dee8e-2bef-41e0-89c6-b55d0929964c  (Min)\n"
            "      GUID Alias: PROCTHROTTLEMIN\n"
            "    Current AC Power Setting Index: 0x00000064\n"
            "    Current DC Power Setting Index: 0x00000064\n"
        )
        with mock.patch.object(opt, "list_power_schemes", return_value=fake_schemes), \
                mock.patch.object(opt, "_run_powercfg", return_value=(True, fake_qh)), \
                mock.patch.object(opt, "get_power_status", return_value={"ac_online": True, "battery_pct": None, "has_battery": False}):
            state_desk = opt.get_power_state()
            self.assertEqual(state_desk["warnings"], [])
        with mock.patch.object(opt, "list_power_schemes", return_value=fake_schemes), \
                mock.patch.object(opt, "_run_powercfg", return_value=(True, fake_qh)), \
                mock.patch.object(opt, "get_power_status", return_value={"ac_online": True, "battery_pct": 95, "has_battery": True}):
            state_lap = opt.get_power_state()
            self.assertEqual(len(state_lap["warnings"]), 1)

    def test_shader_cache_clear_sandbox_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "DXCache"
            outside = Path(tmp) / "keep.txt"
            root.mkdir()
            (root / "a.bin").write_bytes(b"1" * 1024)
            (root / "sub").mkdir()
            (root / "sub" / "b.bin").write_bytes(b"2" * 512)
            outside.write_text("do not delete", encoding="utf-8")

            sz, cnt, _ = opt._scan_dir_safe(str(root))
            self.assertEqual(sz, 1536)
            self.assertEqual(cnt, 2)

            res = opt.clear_shader_dir_safe(str(root))
            self.assertEqual(res["bytes_freed"], 1536)
            self.assertEqual(res["files_deleted"], 2)
            self.assertTrue(root.exists())
            self.assertTrue(outside.exists())

    def test_boost_and_restore_snapshot_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_dir = Path(tmp)
            fake_settings = {
                "boost_close_apps": False,
                "boost_lower_priority": True,
                "boost_game_priority": "above_normal",
                "boost_switch_power": True,
                "boost_power_preset": "gaming",
                "boost_trim_ram": True,
                "boost_purge_standby": False,
                "close_app_list": ["discord.exe"],
                "games": [{"name": "TestGame", "exe_name": "testgame.exe", "exe_path": "C:\\Games\\testgame.exe", "auto_boost": True}],
            }
            fake_procs = [
                {"pid": 1001, "name": "discord.exe", "name_lower": "discord.exe", "ram_bytes": 200 * 1024 * 1024, "exe_path": "", "priority": "normal", "protected": False, "anti_cheat": False},
                {"pid": 1002, "name": "vgk.exe", "name_lower": "vgk.exe", "ram_bytes": 100 * 1024 * 1024, "exe_path": "", "priority": "normal", "protected": True, "anti_cheat": True},
                {"pid": 1003, "name": "testgame.exe", "name_lower": "testgame.exe", "ram_bytes": 2000 * 1024 * 1024, "exe_path": "C:\\Games\\testgame.exe", "priority": "normal", "protected": False, "anti_cheat": False},
            ]
            with mock.patch.object(st, "app_data_dir", return_value=fake_dir), \
                    mock.patch.object(opt, "load_settings", return_value=fake_settings), \
                    mock.patch.object(opt, "get_active_power_scheme", return_value={"guid": "381b4222-f694-41f0-9685-ff5bb260df2e", "name": "Balanced"}), \
                    mock.patch.object(opt, "list_processes", return_value=fake_procs), \
                    mock.patch.object(opt, "set_process_priority", return_value=(True, None)) as prio_mock, \
                    mock.patch.object(opt, "get_process_priority", return_value="normal"), \
                    mock.patch.object(opt, "apply_power_preset", return_value={"ok": True}), \
                    mock.patch.object(opt, "optimize_ram", return_value={"ram_freed_bytes": 500000000, "actions": ["trimmed"], "warnings": []}), \
                    mock.patch.object(opt, "set_active_power_scheme", return_value=(True, "ok")) as scheme_mock:
                res = opt.boost_now(trigger="test")
                self.assertTrue(res["ok"])
                touched_pids = {c.args[0] for c in prio_mock.call_args_list}
                self.assertIn(1001, touched_pids)
                self.assertIn(1003, touched_pids)
                self.assertNotIn(1002, touched_pids)

                res2 = opt.boost_now(trigger="test")
                self.assertFalse(res2["ok"])

                prio_mock.reset_mock()
                r_res = opt.restore_boost(reason="test")
                self.assertTrue(r_res["ok"])
                scheme_mock.assert_called_once_with("381b4222-f694-41f0-9685-ff5bb260df2e")
                self.assertIsNone(st.load_snapshot())
                restored_pids = {c.args[0] for c in prio_mock.call_args_list}
                self.assertEqual(restored_pids, {1001, 1003})

    def test_http_auth_origin_and_admin_handshake(self) -> None:
        state = srv.AppState(token="gp-test-token", auto_shutdown=False)
        server = ThreadingHTTPServer(("127.0.0.1", 0), srv.make_handler(state))
        state.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{state.port}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/api/status")
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            bad_origin = urllib.request.Request(
                f"{base}/api/boost",
                method="POST",
                headers={"X-GamePulse-Token": "gp-test-token", "Origin": "https://evil.example"},
                data=b"{}",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(bad_origin)
            self.assertEqual(ctx2.exception.code, 403)
            ctx2.exception.close()

            ok_req = urllib.request.Request(
                f"{base}/api/status",
                headers={"X-GamePulse-Token": "gp-test-token"},
            )
            with urllib.request.urlopen(ok_req) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertIn("system", body)
                self.assertIn("telemetry", body)
                self.assertIn("fans", body["telemetry"])
                self.assertIn("network", body["telemetry"])
                self.assertIn("network", body)
                self.assertEqual(body["version"], "1.2.1")

            net_req = urllib.request.Request(
                f"{base}/api/network",
                headers={"X-GamePulse-Token": "gp-test-token"},
            )
            with urllib.request.urlopen(net_req) as resp_n:
                self.assertEqual(resp_n.status, 200)
                nbody = json.loads(resp_n.read().decode("utf-8"))
                self.assertIn("summary", nbody)
                self.assertIn("tweaks", nbody)
                self.assertIn("dns", nbody)

            # Regression: a /api/bye beacon (e.g. reload/prerender) must be cleared by active /api/telemetry polling.
            bye_req = urllib.request.Request(
                f"{base}/api/bye",
                method="POST",
                headers={"X-GamePulse-Token": "gp-test-token"},
                data=b"{}",
            )
            with urllib.request.urlopen(bye_req) as resp_b:
                self.assertEqual(resp_b.status, 200)
            self.assertIsNotNone(state.bye_at)
            tel_req = urllib.request.Request(
                f"{base}/api/telemetry?procs=0",
                headers={"X-GamePulse-Token": "gp-test-token"},
            )
            with urllib.request.urlopen(tel_req) as resp_t:
                self.assertEqual(resp_t.status, 200)
            self.assertIsNone(state.bye_at)
            self.assertGreater(state.last_heartbeat, 0.0)

            games_req = urllib.request.Request(
                f"{base}/api/games",
                headers={"X-GamePulse-Token": "gp-test-token"},
            )
            with urllib.request.urlopen(games_req) as resp_g:
                self.assertEqual(resp_g.status, 200)
                gbody = json.loads(resp_g.read().decode("utf-8"))
                self.assertIn("settings", gbody)
                self.assertIn("running_game", gbody)
        finally:
            server.shutdown()
            server.server_close()

        self.assertNotEqual(
            os.path.normcase(str(srv.profile_dir_for_mode(False))),
            os.path.normcase(str(srv.profile_dir_for_mode(True))),
        )
        with tempfile.TemporaryDirectory() as tmp:
            ready = Path(tmp) / "gp_ready_abc123.ready"
            srv._write_ready_file(str(ready), 51234)
            data = srv._wait_for_ready_file(ready, timeout_s=1.0)
            self.assertIsNotNone(data)
            self.assertEqual(data["port"], 51234)
            self.assertFalse(ready.exists())

    def test_universal_fan_parsers_and_pdh_thermals(self) -> None:
        self.assertEqual(fan_mod.classify_oem_vendor("HP", "OMEN Gaming Laptop 16-am0xxx"), "hp")
        self.assertEqual(fan_mod.classify_oem_vendor("ASUSTeK COMPUTER INC.", "ROG Strix G16"), "asus")
        self.assertEqual(fan_mod.classify_oem_vendor("Dell Inc.", "Alienware m16"), "dell")
        self.assertEqual(fan_mod.classify_oem_vendor("LENOVO", "Legion Pro 7"), "lenovo")
        self.assertEqual(fan_mod.classify_oem_vendor("Custom Builder", "Desktop"), "generic")

        # HWiNFO64 shared memory binary struct parser
        def _pad(txt: str, n: int) -> bytes:
            b = txt.encode("utf-8")[: n - 1]
            return b + b"\x00" * (n - len(b))

        readings = b"".join([
            struct.pack(fan_mod._HWINFO_READING_FMT, 3, 0, 1, _pad("CPU Fan", 128), _pad("", 128), _pad("RPM", 16), 2450.0, 0.0, 5000.0, 2000.0),
            struct.pack(fan_mod._HWINFO_READING_FMT, 3, 0, 2, _pad("GPU Fan 1", 128), _pad("", 128), _pad("RPM", 16), 3100.0, 0.0, 5500.0, 2500.0),
            struct.pack(fan_mod._HWINFO_READING_FMT, 1, 0, 3, _pad("CPU Package", 128), _pad("", 128), _pad("°C", 16), 68.5, 40.0, 90.0, 62.0),
            struct.pack(fan_mod._HWINFO_READING_FMT, 1, 1, 4, _pad("GPU Temperature", 128), _pad("", 128), _pad("°C", 16), 54.0, 35.0, 75.0, 50.0),
        ])
        hdr = struct.pack(
            fan_mod._HWINFO_HDR_FMT,
            fan_mod._HWINFO_SIG, 1, 0, 0,
            fan_mod._HWINFO_HDR_SIZE, 0, 0,
            fan_mod._HWINFO_HDR_SIZE, fan_mod._HWINFO_READING_SIZE, 4, 1000,
        )
        hw = fan_mod.parse_hwinfo_buffer(hdr + readings)
        self.assertIsNotNone(hw)
        self.assertEqual([f["rpm"] for f in hw["fans"]], [2450, 3100])
        self.assertEqual(hw["cpu_c"], 68.5)
        self.assertEqual(hw["gpu_c"], 54.0)
        self.assertIsNone(fan_mod.parse_hwinfo_buffer(b"DEAD" + b"\x00" * 100))

        # LibreHardwareMonitor WMI rows parser
        lhm = fan_mod.parse_lhm_sensors([
            {"Name": "Fan #1", "Identifier": "/lpc/nct6798d/fan/0", "SensorType": "Fan", "Value": 1420},
            {"Name": "GPU Fan", "Identifier": "/gpu-nvidia/0/fan/0", "SensorType": "Fan", "Value": 1800},
            {"Name": "Chassis Rear", "Identifier": "/lpc/nct6798d/fan/2", "SensorType": "Fan", "Value": 950},
            {"Name": "CPU Package", "Identifier": "/intelcpu/0/temperature/1", "SensorType": "Temperature", "Value": 61.2},
            {"Name": "GPU Core", "Identifier": "/gpu-nvidia/0/temperature/0", "SensorType": "Temperature", "Value": 49.0},
        ])
        self.assertIsNotNone(lhm)
        self.assertEqual(len(lhm["fans"]), 3)
        slots = fan_mod._normalize_fan_slots(lhm["fans"], gpu_fan_pct=55.0)
        self.assertEqual(slots[0]["rpm"], 1420)
        self.assertEqual(slots[1]["rpm"], 1800)
        self.assertEqual(slots[1]["pct"], 55.0)
        self.assertEqual(slots[2]["rpm"], 950)

        # HP OMEN BIOS 0x2D and legacy 0x11 parsers
        hp2d = fan_mod.parse_hp_omen_fan_bytes([28, 32, 0, 0], "0x2D")
        self.assertEqual([(f["role"], f["rpm"]) for f in hp2d], [("cpu", 2800), ("gpu", 3200)])
        self.assertEqual(fan_mod.parse_hp_omen_fan_bytes([250, 255], "0x2D"), [])
        hp11 = fan_mod.parse_hp_omen_fan_bytes([0, 0, 0x0A, 0xF0], "0x11")
        self.assertEqual(hp11[0]["rpm"], 0x0AF0)

        # ASUS Armoury Crate DSTS Spec 8.3 parser
        asus_cpu = fan_mod.parse_asus_dsts_fan(0x1003F, "cpu", "CPU Fan")
        self.assertIsNotNone(asus_cpu)
        self.assertEqual(asus_cpu["rpm"], 6300)
        self.assertIsNone(fan_mod.parse_asus_dsts_fan(0x0003F, "cpu", "CPU Fan"))

        # Regression: HP OMEN hpqBDataIn property is hpqBData, not Data.
        hp_script = fan_mod.build_hp_omen_fan_script()
        self.assertIn("hpqBData", hp_script)
        self.assertNotIn("$inObj.Data =", hp_script)
        self.assertNotIn("$in2.Data =", hp_script)
        self.assertIn("$inObj.$dataProp = [byte[]](0,0,0,0)", hp_script)
        self.assertIn("$in2.$dataProp = [byte[]]($idx,0,0,0)", hp_script)

        # Auto-elevation decision guard (prevents infinite UAC loops and keeps CLI/tests non-interactive).
        self.assertTrue(srv.should_auto_elevate(is_win=True, admin=False, no_browser=False, snapshot=False, no_elevate=False, ready_file=None, elevated_attempt=False))
        self.assertFalse(srv.should_auto_elevate(is_win=True, admin=True, no_browser=False, snapshot=False, no_elevate=False, ready_file=None, elevated_attempt=False))
        self.assertFalse(srv.should_auto_elevate(is_win=True, admin=False, no_browser=True, snapshot=False, no_elevate=False, ready_file=None, elevated_attempt=False))
        self.assertFalse(srv.should_auto_elevate(is_win=True, admin=False, no_browser=False, snapshot=True, no_elevate=False, ready_file=None, elevated_attempt=False))
        self.assertFalse(srv.should_auto_elevate(is_win=True, admin=False, no_browser=False, snapshot=False, no_elevate=True, ready_file=None, elevated_attempt=False))
        self.assertFalse(srv.should_auto_elevate(is_win=True, admin=False, no_browser=False, snapshot=False, no_elevate=False, ready_file="gp_ready_x.ready", elevated_attempt=False))
        self.assertFalse(srv.should_auto_elevate(is_win=True, admin=False, no_browser=False, snapshot=False, no_elevate=False, ready_file=None, elevated_attempt=True))
        self.assertFalse(srv.should_auto_elevate(is_win=False, admin=False, no_browser=False, snapshot=False, no_elevate=False, ready_file=None, elevated_attempt=False))

        # nvidia-smi 14-column fan.speed CSV parsing
        nv14 = tel.parse_nvidia_csv(
            "NVIDIA GeForce RTX 4070, 52, 60, 40, 4096, 12288, 130.5, 200, 2400, 2800, 10500, 10500, P0, 48"
        )
        self.assertEqual(nv14["fan_pct"], 48.0)
        nv14_na = tel.parse_nvidia_csv(
            "NVIDIA GeForce RTX 5060 Laptop GPU, 47, 5, 2, 300, 8151, 24.5, [N/A], 2100, 2600, 11000, 11000, P0, [N/A]"
        )
        self.assertIsNone(nv14_na["fan_pct"])

        if wa.IS_WINDOWS:
            tz = fan_mod._PdhThermalMonitor()
            try:
                t = tz.sample_max_c()
                if t is not None:
                    self.assertGreater(t, 0.0)
                    self.assertLess(t, 135.0)
            finally:
                tz.close()

    def test_auto_game_merge_riot_and_running_detection(self) -> None:
        existing = [{"name": "ASTRONEER", "exe_path": r"C:\Steam\steamapps\common\ASTRONEER\Astro.exe", "exe_name": "astro.exe", "source": "steam"}]
        discovered = [
            {"name": "ASTRONEER", "exe_path": r"c:\steam\steamapps\common\ASTRONEER\Astro.exe", "exe_name": "astro.exe", "source": "steam"},
            {"name": "Black Myth: Wukong", "exe_path": r"D:\Steam\steamapps\common\BlackMythWukong\b1.exe", "exe_name": "b1.exe", "source": "steam"},
            {"name": "Unwanted Game", "exe_path": r"D:\Games\Old\old.exe", "exe_name": "old.exe", "source": "windows"},
        ]
        merged, added = opt.merge_discovered_games(existing, discovered, [r"d:\games\old\old.exe"])
        self.assertEqual(added, 1)
        self.assertEqual([g["name"] for g in merged], ["ASTRONEER", "Black Myth: Wukong"])

        riot_roots = opt.parse_riot_installs({"associated_client": {r"D:\Riot Games\VALORANT\live": "x"}})
        self.assertEqual(riot_roots, [r"D:\Riot Games\VALORANT\live"])

        # Launcher/helper inside game directory must not trigger false playing detection
        procs_launcher = [
            {"pid": 1, "name": "RiotClientServices.exe", "name_lower": "riotclientservices.exe", "exe_path": r"C:\Riot Games\Riot Client\RiotClientServices.exe", "protected": False, "anti_cheat": False},
            {"pid": 2, "name": "vgk.exe", "name_lower": "vgk.exe", "exe_path": r"C:\Program Files\Riot Vanguard\vgk.exe", "protected": True, "anti_cheat": True},
        ]
        self.assertIsNone(opt.detect_running_game(procs_launcher, merged, discovered))

        # Live game inside Steam library folder detected automatically even if unsaved
        procs_live = [
            {"pid": 3, "name": "Cyberpunk2077.exe", "name_lower": "cyberpunk2077.exe", "exe_path": r"D:\Steam\steamapps\common\Cyberpunk 2077\bin\x64\Cyberpunk2077.exe", "protected": False, "anti_cheat": False},
        ]
        hit = opt.detect_running_game(procs_live, [], [])
        self.assertIsNotNone(hit)
        self.assertEqual(hit["name"], "Cyberpunk 2077")
        self.assertEqual(hit["source"], "steam")
        self.assertFalse(hit["saved"])

        # Saved game takes priority with friendly title
        procs_saved = [
            {"pid": 4, "name": "b1.exe", "name_lower": "b1.exe", "exe_path": r"D:\Steam\steamapps\common\BlackMythWukong\b1.exe", "protected": False, "anti_cheat": False},
        ]
        hit_saved = opt.detect_running_game(procs_saved, merged, discovered)
        self.assertIsNotNone(hit_saved)
        self.assertEqual(hit_saved["name"], "Black Myth: Wukong")
        self.assertTrue(hit_saved["saved"])

    def test_network_helpers_stats_dns_and_snapshot_flow(self) -> None:
        # Host validation blocks injection / bad inputs
        self.assertTrue(net_mod.is_valid_ping_host("1.1.1.1"))
        self.assertTrue(net_mod.is_valid_ping_host("dns.google"))
        self.assertFalse(net_mod.is_valid_ping_host("1.1.1.1; calc.exe"))
        self.assertFalse(net_mod.is_valid_ping_host("bad..host"))
        self.assertFalse(net_mod.is_valid_ping_host(""))

        # Adapter classification
        self.assertEqual(net_mod.classify_adapter_kind(71, 9), "wifi")
        self.assertEqual(net_mod.classify_adapter_kind(6, 14), "ethernet")
        self.assertEqual(net_mod.classify_adapter_kind(243, 8), "cellular")

        # Ping stats, jitter, packet loss
        stats = net_mod.compute_ping_stats([
            {"rtt_ms": 20.0, "ok": True},
            {"rtt_ms": 24.0, "ok": True},
            {"rtt_ms": None, "ok": False},
            {"rtt_ms": 22.0, "ok": True},
        ])
        self.assertEqual(stats["current_ms"], 22.0)
        self.assertEqual(stats["avg_ms"], 22.0)
        self.assertEqual(stats["min_ms"], 20.0)
        self.assertEqual(stats["max_ms"], 24.0)
        self.assertEqual(stats["jitter_ms"], 3.0)  # (|24-20| + |22-24|) / 2 = 3.0
        self.assertEqual(stats["loss_pct"], 25.0)
        self.assertIsNone(net_mod.compute_ping_stats([{"rtt_ms": None, "ok": False}])["avg_ms"])

        # DNS command builder + preset detection
        cmd_cf = net_mod.build_dns_ps_command(24, "cloudflare")
        self.assertIsNotNone(cmd_cf)
        self.assertIn("-InterfaceIndex 24", cmd_cf[-1])
        self.assertIn("'1.1.1.1','1.0.0.1'", cmd_cf[-1])
        cmd_auto = net_mod.build_dns_ps_command(24, "auto")
        self.assertIn("-ResetServerAddresses", cmd_auto[-1])
        self.assertIsNone(net_mod.build_dns_ps_command(0, "cloudflare"))
        self.assertIsNone(net_mod.build_dns_ps_command(24, "invalid"))
        self.assertEqual(net_mod.detect_active_dns_preset([]), "auto")
        self.assertEqual(net_mod.detect_active_dns_preset(["1.1.1.1", "1.0.0.1"]), "cloudflare")
        self.assertEqual(net_mod.detect_active_dns_preset(["8.8.8.8", "8.8.4.4"]), "google")
        self.assertEqual(net_mod.detect_active_dns_preset(["208.67.222.222"]), "custom")

        # Tweak snapshot + lossless restore (mocked registry, never touches host network)
        fake_reg: dict[tuple[str, str], tuple[int, int]] = {
            (net_mod.MMCSS_PROFILE_KEY, "NetworkThrottlingIndex"): (16, 4),
            (net_mod.MMCSS_PROFILE_KEY, "SystemResponsiveness"): (32, 4),
        }

        def _fake_read(hive, sub, val):
            if (sub, val) in fake_reg:
                v, t = fake_reg[(sub, val)]
                return {"exists": True, "value": v, "type": t}
            return {"exists": False, "value": None, "type": None}

        def _fake_write(hive, sub, val, data, typ):
            fake_reg[(sub, val)] = (data, typ)

        def _fake_restore(hive, sub, val, ent):
            if ent.get("exists"):
                fake_reg[(sub, val)] = (ent["value"], ent["type"])
            else:
                fake_reg.pop((sub, val), None)

        with tempfile.TemporaryDirectory() as tmp:
            fake_dir = Path(tmp)
            fake_ad = {"index": 24, "guid": "{E08C42F7-11FC-4EF2-BA3F-5B7F8A8AE616}", "alias": "Wi-Fi"}
            with mock.patch.object(st, "app_data_dir", return_value=fake_dir), \
                    mock.patch.object(net_mod, "is_admin", return_value=True), \
                    mock.patch.object(net_mod, "_reg_read", side_effect=_fake_read), \
                    mock.patch.object(net_mod, "_reg_write", side_effect=_fake_write), \
                    mock.patch.object(net_mod, "_reg_restore", side_effect=_fake_restore):
                ok1, _ = net_mod.apply_network_tweak("mmcss_throttle", True, adapter=fake_ad)
                self.assertTrue(ok1)
                self.assertEqual(fake_reg[(net_mod.MMCSS_PROFILE_KEY, "NetworkThrottlingIndex")][0], 0xFFFFFFFF)
                ok2, _ = net_mod.apply_network_tweak("system_responsiveness", True, adapter=fake_ad)
                self.assertTrue(ok2)
                self.assertEqual(fake_reg[(net_mod.MMCSS_PROFILE_KEY, "SystemResponsiveness")][0], 10)
                ok3, _ = net_mod.apply_network_tweak("delivery_opt_p2p", True, adapter=fake_ad)
                self.assertTrue(ok3)
                self.assertEqual(fake_reg[(net_mod.DO_POLICY_KEY, "DODownloadMode")][0], 0)

                # Restore must put back exact original 16 and 32 and remove DODownloadMode
                r = net_mod.restore_network_defaults()
                self.assertTrue(r["ok"])
                self.assertEqual(fake_reg[(net_mod.MMCSS_PROFILE_KEY, "NetworkThrottlingIndex")][0], 16)
                self.assertEqual(fake_reg[(net_mod.MMCSS_PROFILE_KEY, "SystemResponsiveness")][0], 32)
                self.assertNotIn((net_mod.DO_POLICY_KEY, "DODownloadMode"), fake_reg)
                self.assertIsNone(st.load_network_snapshot())

    def test_neon_red_icon_and_frozen_paths(self) -> None:
        png = _render_icon_png(32)
        # Extract IDAT chunk and confirm neon red (R > G and R > B) dominates opaque pixels
        pos = 8
        idat = b""
        while pos < len(png):
            ln = struct.unpack(">I", png[pos:pos + 4])[0]
            tag = png[pos + 4:pos + 8]
            chunk = png[pos + 8:pos + 8 + ln]
            if tag == b"IDAT":
                idat += chunk
            pos += 12 + ln
        raw = zlib.decompress(idat)
        stride = 1 + 32 * 4
        red_sum = green_sum = blue_sum = 0
        for y in range(32):
            row = raw[y * stride + 1:(y + 1) * stride]
            for x in range(32):
                r, g, b, a = row[x * 4:x * 4 + 4]
                if a > 200:
                    red_sum += r
                    green_sum += g
                    blue_sum += b
        self.assertGreater(red_sum, green_sum * 2)
        self.assertGreater(red_sum, blue_sum * 2)

        with tempfile.TemporaryDirectory() as tmp:
            ico = ensure_icon(Path(tmp) / "gp.ico", sizes=(16, 32, 64))
            data = ico.read_bytes()
            self.assertEqual(data[:6], b"\x00\x00\x01\x00\x03\x00")
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", "C:\\fake_mei", create=True), \
                mock.patch.object(sys, "executable", "C:\\apps\\GamePulse.Portable.1.1.0.exe"):
            self.assertEqual(srv._resource_dir(), Path("C:\\fake_mei") / "gamepulse")
            self.assertEqual(srv._launch_target(), "C:\\apps\\GamePulse.Portable.1.1.0.exe")


if __name__ == "__main__":
    unittest.main()
