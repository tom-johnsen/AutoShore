# SPDX-License-Identifier: MIT

"""Configuration loading and live-reload tests without GX D-Bus libraries."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = PROJECT_ROOT / "src" / "autoshore.py"
CONFIG_TEXT = """\
Global_Enable: True
Use_External_Battery_Soc: Auto
Connection_Logic: Threshold
Best_Of_Mode_Number_Of_Hours: 8
Best_Of_Mode_Late_Behavior: Recalculate
SoC_Percentage_Connect_Under: 80
SoC_Percentage_Disconnect_Over: 90
Nord_Pool_Query_Time_UTC: 1500
Nord_Pool_Poll_Interval_On_Error: 30m
Nord_Pool_Poll_Tries_Before_Bail: 10
Nord_Pool_Zone: NO3
Nord_Pool_Currency: NOK
Nord_Pool_Price_Threshold_Per_MWh: 300
Nord_Pool_Connect_Before_Offset_Seconds: 5
Nord_Pool_Disconnect_Before_Offset_Seconds: 1
Local_Time_Zone_Offset_Override:
"""


def load_daemon_module():
    """Imports the daemon with the GX-only imports replaced by small stubs."""
    aiohttp = types.ModuleType("aiohttp")
    aiovelib = types.ModuleType("aiovelib")
    aiovelib_client = types.ModuleType("aiovelib.client")
    aiovelib_service = types.ModuleType("aiovelib.service")
    dbus_fast = types.ModuleType("dbus_fast")
    dbus_fast_aio = types.ModuleType("dbus_fast.aio")
    dbus_fast_constants = types.ModuleType("dbus_fast.constants")

    class ValueItem:
        def __init__(self):
            self.value = None

        def update(self, value):
            self.value = value

    class MonitorService:
        def __init__(self, monitor, name, owner):
            self.monitor = monitor
            self.name = name
            self.owner = owner
            self.values = defaultdict(ValueItem)

        def get_value(self, path):
            return self.values[path].value

    class ServiceHandler:
        pass

    class Item:
        def __init__(self, *args, **kwargs):
            pass

    aiovelib_client.Monitor = object
    aiovelib_client.Service = MonitorService
    aiovelib_client.ServiceHandler = ServiceHandler
    aiovelib_service.Service = object
    aiovelib_service.IntegerItem = Item
    aiovelib_service.TextItem = Item
    dbus_fast_aio.MessageBus = object
    dbus_fast_constants.BusType = types.SimpleNamespace(SYSTEM=object())

    dependencies = {
        "aiohttp": aiohttp,
        "aiovelib": aiovelib,
        "aiovelib.client": aiovelib_client,
        "aiovelib.service": aiovelib_service,
        "dbus_fast": dbus_fast,
        "dbus_fast.aio": dbus_fast_aio,
        "dbus_fast.constants": dbus_fast_constants,
    }
    spec = importlib.util.spec_from_file_location("autoshore_config_test", SOURCE_PATH)
    module = importlib.util.module_from_spec(spec)
    dependencies[spec.name] = module
    with patch.dict(sys.modules, dependencies):
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module


autoshore = load_daemon_module()


class ConfigRuntimeTest(unittest.TestCase):
    def write_config(self, directory: Path, text: str = CONFIG_TEXT) -> Path:
        path = directory / "autoshore.conf"
        path.write_text(text, encoding="utf-8")
        return path

    def test_invalid_numeric_value_is_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = self.write_config(
                Path(temp_dir),
                CONFIG_TEXT.replace("Nord_Pool_Price_Threshold_Per_MWh: 300",
                                    "Nord_Pool_Price_Threshold_Per_MWh: broken"),
            )
            with self.assertRaisesRegex(autoshore.ConfigError, "price threshold"):
                autoshore.Config.load(path)

    def test_missing_external_soc_setting_is_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = self.write_config(
                Path(temp_dir),
                CONFIG_TEXT.replace("Use_External_Battery_Soc: Auto\n", ""),
            )
            with self.assertRaisesRegex(autoshore.ConfigError, "Use_External_Battery_Soc"):
                autoshore.Config.load(path)

    def test_best_of_settings_are_required_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            missing = self.write_config(
                directory, CONFIG_TEXT.replace("Connection_Logic: Threshold\n", ""))
            with self.assertRaisesRegex(autoshore.ConfigError, "Connection_Logic"):
                autoshore.Config.load(missing)

            invalid = self.write_config(
                directory,
                CONFIG_TEXT.replace("Best_Of_Mode_Late_Behavior: Recalculate",
                                    "Best_Of_Mode_Late_Behavior: Later"),
            )
            with self.assertRaisesRegex(autoshore.ConfigError, "Best_Of_Mode_Late_Behavior"):
                autoshore.Config.load(invalid)

            best = self.write_config(
                directory, CONFIG_TEXT.replace("Connection_Logic: Threshold",
                                               "Connection_Logic: Best"))
            self.assertEqual(autoshore.Config.load(best).connection_logic, "Best")

    def test_invalid_startup_config_logs_and_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "missing.conf"
            with self.assertLogs("autoshore", level="CRITICAL") as logs:
                with self.assertRaises(SystemExit) as raised:
                    autoshore.load_initial_config(path)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("AutoShore cannot start", logs.output[0])

    def test_runtime_rejects_bad_file_then_applies_valid_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            path = self.write_config(directory)
            manager = autoshore.ConfigManager(path, autoshore.Config.load(path))
            original = manager.config

            path.write_text(
                CONFIG_TEXT.replace("Nord_Pool_Zone: NO3", "Nord_Pool_Zone: invalid"),
                encoding="utf-8",
            )
            with self.assertLogs("autoshore", level="ERROR"):
                self.assertIsNone(manager.reload_if_changed())
            self.assertEqual(manager.config, original)

            path.write_text(
                CONFIG_TEXT.replace("Nord_Pool_Price_Threshold_Per_MWh: 300",
                                    "Nord_Pool_Price_Threshold_Per_MWh: 275"),
                encoding="utf-8",
            )
            changed = manager.reload_if_changed()
            self.assertIsNotNone(changed)
            self.assertEqual(changed[0], original)
            self.assertEqual(changed[1].nordpool_price_threshold, 275)

    def test_price_cache_is_namespaced_by_zone_and_currency(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = autoshore.Config.load(self.write_config(Path(temp_dir)))
            alternate = replace(config, nordpool_zone="NO1", nordpool_currency="EUR")
            target = autoshore.date(2026, 7, 17)
            slots = [{"start": "2026-07-17T00:00:00+00:00", "price": 300}]

            with patch.object(autoshore, "DATA_DIR", Path(temp_dir) / "data"):
                autoshore.save_prices(target, slots, config)
                self.assertEqual(autoshore.load_cached_prices(target, config), slots)
                self.assertIsNone(autoshore.load_cached_prices(target, alternate))
                self.assertNotEqual(
                    autoshore.price_cache_path(target, config),
                    autoshore.price_cache_path(target, alternate),
                )

    def test_cached_price_uses_new_delivery_day_at_norwegian_midnight(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = autoshore.Config.load(self.write_config(Path(temp_dir)))
            summer_midnight = autoshore.datetime(
                2026, 7, 25, 22, 0, tzinfo=autoshore.timezone.utc)
            winter_midnight = autoshore.datetime(
                2026, 1, 25, 23, 0, tzinfo=autoshore.timezone.utc)

            with patch.object(autoshore, "DATA_DIR", Path(temp_dir) / "data"):
                for midnight in (summer_midnight, winter_midnight):
                    old_date = midnight.date()
                    new_date = old_date + autoshore.timedelta(days=1)
                    autoshore.save_prices(
                        old_date,
                        [{"start": (midnight - autoshore.timedelta(minutes=15)).isoformat(),
                          "end": midnight.isoformat(), "price": 600}],
                        config,
                    )
                    autoshore.save_prices(
                        new_date,
                        [{"start": midnight.isoformat(),
                          "end": (midnight + autoshore.timedelta(minutes=15)).isoformat(),
                          "price": 100}],
                        config,
                    )
                    self.assertEqual(autoshore.cached_price_for(midnight, config), 100)

    def test_best_of_selects_lowest_slots_with_stable_ties(self) -> None:
        slots = [
            {"start": "2026-07-17T00:00:00+00:00", "end": "2026-07-17T00:15:00+00:00", "price": 20},
            {"start": "2026-07-17T00:15:00+00:00", "end": "2026-07-17T00:30:00+00:00", "price": 10},
            {"start": "2026-07-17T00:30:00+00:00", "end": "2026-07-17T00:45:00+00:00", "price": 10},
        ]
        self.assertEqual(
            autoshore.best_of_slot_starts(slots, 2),
            {"2026-07-17T00:15:00+00:00", "2026-07-17T00:30:00+00:00"},
        )

    def test_best_of_handles_short_and_long_delivery_days(self) -> None:
        start = autoshore.datetime(2026, 3, 29, tzinfo=autoshore.timezone.utc)

        def day_slots(count):
            return [
                {
                    "start": (start + autoshore.timedelta(minutes=15 * index)).isoformat(),
                    "end": (start + autoshore.timedelta(minutes=15 * (index + 1))).isoformat(),
                    "price": index,
                }
                for index in range(count)
            ]

        self.assertEqual(len(autoshore.best_of_slot_starts(day_slots(92), 96)), 92)
        self.assertEqual(len(autoshore.best_of_slot_starts(day_slots(100), 96)), 96)

    def test_late_best_of_recalculates_only_when_remaining_day_can_fit_plan(self) -> None:
        start = autoshore.datetime(2026, 7, 17, tzinfo=autoshore.timezone.utc)
        slots = [
            {
                "start": (start + autoshore.timedelta(minutes=15 * index)).isoformat(),
                "end": (start + autoshore.timedelta(minutes=15 * (index + 1))).isoformat(),
                "price": price,
            }
            for index, price in enumerate((10, 50, 40, 30, 20))
        ]
        planned = {slots[0]["start"], slots[1]["start"]}

        self.assertEqual(
            autoshore.late_best_of_slot_starts(
                slots, planned, start + autoshore.timedelta(minutes=4), "Recalculate"),
            {slots[3]["start"], slots[4]["start"]},
        )
        self.assertEqual(
            autoshore.late_best_of_slot_starts(
                slots, planned, start + autoshore.timedelta(minutes=4), "Keep"),
            planned,
        )

        constrained = slots[:2]
        self.assertEqual(
            autoshore.late_best_of_slot_starts(
                constrained, planned, start + autoshore.timedelta(minutes=14), "Keep"),
            {slots[1]["start"]},
        )

    def test_best_of_enters_selected_slot_at_connect_lead_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = replace(
                autoshore.Config.load(self.write_config(Path(temp_dir))),
                connection_logic="Best",
                best_of_mode_number_of_hours=1,
            )
            start = autoshore.datetime(2026, 7, 17, tzinfo=autoshore.timezone.utc)
            slots = [
                {
                    "start": (start + autoshore.timedelta(minutes=15 * index)).isoformat(),
                    "end": (start + autoshore.timedelta(minutes=15 * (index + 1))).isoformat(),
                    "price": price,
                }
                for index, price in enumerate((100, 10, 20, 30, 40))
            ]
            with patch.object(autoshore, "DATA_DIR", Path(temp_dir) / "data"):
                autoshore.save_prices(start.date(), slots, config)
                control = autoshore.ControlLoop(config, monitor=object(), gui=object())
                active, slot = control._connection_state_at(
                    start + autoshore.timedelta(minutes=14, seconds=56))

            self.assertTrue(active)
            self.assertEqual(slot["start"], slots[1]["start"])

    def test_control_reload_keeps_gui_override_for_unrelated_file_edit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = autoshore.Config.load(self.write_config(Path(temp_dir)))
            control = autoshore.ControlLoop(config, monitor=object(), gui=object())
            control.set_enabled(False)
            control._wake.clear()

            replacement = replace(config, nordpool_price_threshold=275)
            control.apply_config(config, replacement)

            self.assertFalse(control.enabled)
            self.assertEqual(control.config, replacement)
            self.assertTrue(control._wake.is_set())

    def test_market_reload_replaces_client_and_wakes_scheduler(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = autoshore.Config.load(self.write_config(Path(temp_dir)))
            scheduler = autoshore.PriceScheduler(
                config, autoshore.NordPoolClient(config.nordpool_zone, config.nordpool_currency))
            replacement = replace(config, nordpool_zone="NO1", nordpool_currency="EUR")

            with patch.object(
                autoshore.asyncio,
                "create_task",
                side_effect=lambda coroutine: coroutine.close(),
            ) as create_task:
                scheduler.apply_config(config, replacement)

            create_task.assert_called_once()
            self.assertEqual(scheduler.client.zone, "NO1")
            self.assertEqual(scheduler.client.currency, "EUR")
            self.assertTrue(scheduler._wake.is_set())

    def test_soc_source_auto_prefers_external_and_falls_back_to_vebus(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = autoshore.Config.load(self.write_config(Path(temp_dir)))
            vebus = autoshore.VebusService(None, "com.victronenergy.vebus.ttyS3", "vebus")
            battery = autoshore.BatteryService(None, "com.victronenergy.battery.ttyS2", "battery")
            vebus.values["/Soc"].update(62)
            battery.values["/Soc"].update(51)
            monitor = types.SimpleNamespace(services=[vebus, battery])
            control = autoshore.ControlLoop(config, monitor=monitor, gui=object())

            self.assertEqual(control._read_soc(vebus), 51)
            self.assertEqual(control._soc_source_name, "external com.victronenergy.battery.ttyS2")

            battery.values["/Connected"].update(0)
            self.assertEqual(control._read_soc(vebus), 62)
            self.assertEqual(control._soc_source_name, "VE.Bus internal SoC")

            control.apply_config(config, replace(config, use_external_battery_soc=False))
            battery.values["/Connected"].update(1)
            self.assertEqual(control._read_soc(vebus), 62)

    def test_gx_timezone_formats_labels_without_changing_utc_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = autoshore.Config.load(self.write_config(Path(temp_dir)))
            settings = autoshore.SettingsService(
                None, "com.victronenergy.settings", "settings")
            settings.values["/Settings/System/TimeZone"].update("Europe/Oslo")
            resolver = autoshore.DeviceTimezoneResolver(
                types.SimpleNamespace(services=[settings]))
            display_tz = resolver.resolve(config)

            summer_utc = autoshore.datetime(2026, 7, 17, 21, 30, tzinfo=autoshore.timezone.utc)
            winter_utc = autoshore.datetime(2026, 1, 17, 21, 30, tzinfo=autoshore.timezone.utc)
            self.assertEqual(summer_utc.astimezone(display_tz).strftime("%H:%M"), "23:30")
            self.assertEqual(winter_utc.astimezone(display_tz).strftime("%H:%M"), "22:30")

            next_slot = autoshore.datetime.now(autoshore.timezone.utc).replace(
                second=0, microsecond=0) + autoshore.timedelta(hours=1)
            slots = [
                {"start": (next_slot - autoshore.timedelta(minutes=15)).isoformat(), "price": 600},
                {"start": next_slot.isoformat(), "price": 100},
            ]
            with patch.object(autoshore, "merged_upcoming_slots", return_value=slots):
                label = autoshore.describe_next_change(config, display_tz)
            self.assertEqual(label, f"Next: connect at {next_slot.astimezone(display_tz):%H:%M}")

            override = replace(config, local_tz_override=0)
            self.assertEqual(
                resolver.resolve(override).utcoffset(summer_utc), autoshore.timedelta(0))

            settings.values["/Settings/System/TimeZone"].update("Not/A_Real_Timezone")
            with self.assertLogs("autoshore", level="WARNING") as logs:
                self.assertIsNotNone(resolver.resolve(config))
            self.assertIn("GX timezone 'Not/A_Real_Timezone' is invalid", logs.output[0])
