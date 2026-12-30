"""Offline power/auto-control regression tests using the real TION API messages."""
import asyncio
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


class Entity:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.hass = types.SimpleNamespace(async_create_task=asyncio.create_task)

    @classmethod
    def __class_getitem__(cls, key):
        return cls

    async def async_added_to_hass(self):
        pass

    def async_on_remove(self, callback):
        pass

    def _handle_coordinator_update(self):
        pass


def load_modules():
    """Import the platforms without starting Home Assistant."""
    def stub(name, **values):
        sys.modules[name] = types.ModuleType(name)
        vars(sys.modules[name]).update(values)

    with patch.dict(sys.modules):
        stub("tion_test", __path__=[str(Path(__file__).resolve().parents[1] / "custom_components/tion")])
        stub("tion_test.coordinator", TionCoordinator=object)
        stub("homeassistant.components.switch", SwitchEntity=object)
        stub("homeassistant.config_entries", ConfigEntry=object)
        stub("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
        stub("homeassistant.const", ATTR_TEMPERATURE="temperature", UnitOfTemperature=types.SimpleNamespace(CELSIUS="C"))
        stub("homeassistant.exceptions", HomeAssistantError=RuntimeError)
        stub("homeassistant.helpers", entity_registry=None)
        stub("homeassistant.helpers.entity", DeviceInfo=dict)
        stub("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
        stub("homeassistant.helpers.storage", Store=dict)
        stub("homeassistant.helpers.update_coordinator", CoordinatorEntity=Entity)
        stub("homeassistant.components.climate.const", PRESET_SLEEP="sleep", PRESET_BOOST="boost", PRESET_COMFORT="comfort")
        stub("homeassistant.components.climate", FAN_OFF="off", ClimateEntity=object,
             ClimateEntityFeature=object, HVACMode=types.SimpleNamespace(HEAT="heat", OFF="off", FAN_ONLY="fan_only"))
        return tuple(importlib.import_module("tion_test." + name) for name in ("api", "restore", "climate", "switch"))


api, restore, climate, switch = load_modules()


class PowerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        rid = api._msg("domain.entities.RoomId")()
        rid.value.lo = 1
        self.room = rid.SerializeToString()
        self.loc = api.Location("home", "Home", location_id="location")
        self.loc.room_auto_profiles[self.room] = api.RoomAutoProfile(True, 1, 3, 650, 1)
        self.data = api.Structure({"home": self.loc})
        self.enabled = True
        self.events = []
        self.disk = {}
        self.restore = restore.RoomRestore(self, {})
        self.api = api.TionApi(None, api.Tokens("test", ""))
        self.api.set_dps = self.command
        self.fail_auto = self.ignore_power = False
        self.climate = self.add_device("a")
        self.device = self.loc.devices["a"]
        self.turbo = switch.TionTurboSwitch(self, "a", self.restore, types.SimpleNamespace(data={}))
        mock = patch.object(api, "call", self.rpc)
        mock.start()
        self.addCleanup(mock.stop)

    def add_device(self, vid):
        device = api.Device(vid, "4S", 32771, True, room_id=self.room)
        device.dp.update({70: True, 84: 0, 210: False})
        self.loc.devices[vid] = device
        return climate.TionClimate(self, vid)

    def location_of(self, vid):
        return self.loc

    async def async_save(self, values):
        self.disk = values.copy()

    async def rpc(self, session, service, method, request, response, **kwargs):
        self.assertEqual(kwargs["extra_headers"], {"locationid": "location"})
        if method == "GetAutoControlParams":
            result = response()
            p = result.success
            p.enabled, p.speedmin, p.speedmax, p.co2target, p.currentco2alg = self.enabled, 1, 3, 650, 1
            return result
        self.assertEqual(method, "SetAutoControlParams")
        self.assertEqual((request.speedmin, request.speedmax, request.co2target, request.currentco2alg), (1, 3, 650, 1))
        self.assertTrue(self.disk)
        if self.fail_auto:
            raise api.TionError("Simulated failure")
        self.enabled = request.enabled
        self.events.append(("auto", self.enabled))
        return response(ok=True)

    def async_publish_room_auto_profile(self, sid, room, profile):
        self.loc.room_auto_profiles[room] = profile

    async def command(self, location, device, values):
        if 70 in values:
            self.assertFalse(self.enabled)
            self.events.append((device.vid, values[70]))
            if self.ignore_power:
                return
        if 217 in values:
            device.dp[210] = bool(values[217])
        device.dp.update(values)

    async def async_request_refresh(self):
        pass

    async def async_wait_dp(self, vid, field, value, timeout=5):
        return self.loc.devices[vid].dp.get(field) == value

    async def async_wait_all(self, vid, values, timeout):
        return all(self.loc.devices[vid].dp.get(k) == v for k, v in values.items())

    async def test_repeat_off_and_restart(self):
        await self.climate.async_turn_off()
        await self.climate.async_set_hvac_mode("off")
        self.restore = restore.RoomRestore(self, self.disk.copy())
        entity = climate.TionClimate(self, "a")
        await entity.async_added_to_hass()
        self.assertIsNone(entity._resume_task)
        await entity.async_set_hvac_mode("heat")
        self.assertEqual(self.events, [("auto", False), ("a", False), ("a", False), ("a", True), ("auto", True)])
        self.assertFalse(self.disk)

    async def test_initially_disabled_despite_stale_cache(self):
        self.enabled = False
        await self.climate.async_set_fan_mode("off")
        await self.climate.async_set_fan_mode("3")
        self.assertFalse(self.enabled)
        self.assertFalse(self.disk)
        self.assertEqual(self.device.dp[140], 3)

    async def test_no_profile(self):
        self.loc.room_auto_profiles.clear()
        self.enabled = False
        await self.climate.async_turn_off()
        await self.climate.async_turn_on()
        self.assertFalse(self.disk)

    async def test_other_power_on_paths(self):
        for command in (self.climate.async_turn_on, lambda: self.climate.async_set_preset_mode("comfort"),
                        lambda: self.climate.async_set_hvac_mode("fan_only"), lambda: self.climate.async_set_fan_mode("2")):
            await self.climate.async_turn_off()
            await command()
            self.assertTrue(self.enabled)
            self.assertFalse(self.disk)

    async def test_auto_failure_prevents_power_off(self):
        self.fail_auto = True
        with self.assertRaises(RuntimeError):
            await self.climate.async_turn_off()
        self.assertEqual(self.events, [])
        self.assertFalse(self.disk)

    async def test_failed_power_off_restores_auto(self):
        self.ignore_power = True
        with self.assertRaises(RuntimeError):
            await self.climate.async_turn_off()
        self.assertTrue(self.enabled)
        self.assertFalse(self.disk)

    async def test_failed_on_does_not_restore_too_soon(self):
        await self.climate.async_turn_off()
        self.ignore_power = True
        with self.assertRaises(RuntimeError):
            await self.climate.async_turn_on()
        self.assertFalse(self.enabled)
        self.device.dp[70] = True
        self.climate._handle_coordinator_update()
        await self.climate._resume_task
        self.assertTrue(self.enabled)

    async def test_retry_restore(self):
        await self.climate.async_turn_off()
        self.fail_auto = True
        with self.assertRaises(RuntimeError):
            await self.climate.async_turn_on()
        self.assertTrue(self.disk)
        self.fail_auto = False
        self.climate._handle_coordinator_update()
        await self.climate._resume_task
        self.assertTrue(self.enabled)
        self.assertFalse(self.disk)

    async def test_off_during_turbo(self):
        await self.turbo.async_turn_on()
        self.assertFalse(self.enabled)
        await self.climate.async_turn_off()
        await self.turbo.async_turn_off()
        self.assertFalse(self.enabled)
        self.assertTrue(self.device.heater_enabled)
        await self.climate.async_turn_on()
        self.assertTrue(self.enabled)
        self.assertFalse(self.disk)

    async def test_multiple_devices_sharing_room(self):
        other = self.add_device("b")
        await asyncio.gather(self.climate.async_turn_off(), other.async_turn_off())
        await self.climate.async_turn_on()
        self.assertFalse(self.enabled)
        await other.async_turn_on()
        self.assertTrue(self.enabled)
        self.assertFalse(self.disk)

    async def test_turbo_without_power_change(self):
        await self.turbo.async_turn_on()
        self.assertFalse(self.enabled)
        await self.turbo.async_turn_off()
        self.assertTrue(self.enabled)
        self.assertTrue(self.device.heater_enabled)
        self.assertFalse(self.disk)

    async def test_switch_cannot_override_off(self):
        control = switch.TionRoomAutoSwitch(self, self.loc, self.device)
        await self.climate.async_turn_off()
        with self.assertRaises(RuntimeError):
            await control.async_turn_on()
        self.assertFalse(self.enabled)
        await self.climate.async_turn_on()
        self.assertTrue(self.enabled)
