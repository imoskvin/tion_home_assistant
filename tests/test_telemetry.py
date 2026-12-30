"""Model-specific polling, diagnostics and indicator commands."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ha_stubs import api, binary_sensor as binary, coordinator as coord, sensor, switch


class TelemetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = api.Location("home", "Home")
        for model in (32771, 16384, 4097, 4096, 4103):
            vid = str(model)
            self.home.devices[vid] = api.Device(vid, "Device", model, True, room_name="Room")
        self.breezer = self.home.devices["32771"]
        self.breezer.parent_id = "16384"
        self.data = api.Structure({"home": self.home})
        self.hass = SimpleNamespace(data={"tion": {"entry": {"coordinator": self}}})
        self.entry = SimpleNamespace(entry_id="entry")

    async def entities(self, platform):
        result = []
        await platform.async_setup_entry(self.hass, self.entry, result.extend)
        indexed = {entity._attr_unique_id: entity for entity in result}
        self.assertEqual(len(result), len(indexed))
        return indexed

    async def test_units_categories_and_models(self):
        entities = await self.entities(sensor)
        self.breezer.dp.update({102: 195, 103: -20, 170: 5400, 215: 42, 13: 0, 952: 1223})
        for key, expected in (("mainboard_temperature", 19.5), ("powerboard_temperature", -2),
                              ("engine_hours", 1.5), ("error_flags", 0), ("firmware_version", 1223)):
            entity = entities["32771_" + key]
            self.assertEqual(entity.native_value, expected)
            self.assertEqual(entity._attr_entity_category, "diagnostic")
        self.assertEqual(entities["32771_turbo_remaining"].native_value, 42)
        self.assertIsNone(entities["32771_state_flags"]._attr_state_class)
        self.assertIsNone(entities["32771_command_source"].native_value)
        self.assertIn("4097_hardware_version", entities)
        self.assertNotIn("4097_engine_hours", entities)
        self.assertNotIn("4096_hardware_version", entities)
        self.assertNotIn("4103_turbo_remaining", entities)
        self.assertIn("4103_filter_hours", entities)
        self.assertEqual(entities["4097_co2"].extra_state_attributes, {"tion_room": "Room"})

    async def test_heater_status_does_not_imply_heating(self):
        sensors = await self.entities(binary)
        self.assertTrue(all(k.startswith("32771_") for k in sensors))
        self.assertIsNone(sensors["32771_heating"].is_on)
        self.breezer.dp.update({180: 0, 202: True, 205: False, 906: True})
        self.assertTrue(sensors["32771_heater_status"].is_on)
        self.assertFalse(sensors["32771_heating"].is_on)
        self.assertFalse(sensors["32771_timer_active"].is_on)
        self.assertEqual(sensors["32771_magicair_control"]._attr_entity_category, "diagnostic")
        self.breezer.dp[180] = 9
        self.assertTrue(sensors["32771_heating"].is_on)

    async def test_real_rssi_message_and_gateway_routing(self):
        self._pending = {}
        self._schedule_update = Mock()
        handle = coord.TionCoordinator._make_handler(self, "home")
        sensors = await self.entities(sensor)
        rssi = sensors["32771_rssi"]
        self.assertEqual(rssi.extra_state_attributes["report_status"], "not_reported")
        for valid, raw, expected in [(True, -58, -58), (False, -58, None), (True, 32767, None)]:
            report = api._msg("iot.device.messaging.DPStateReport")(device_id="16384")
            report.dps.add(dp_id=17, int_value=raw, valid=int(valid))
            handle("hw.tx.home.dps.32771", report.SerializeToString())
            self.assertEqual(rssi.native_value, expected)
            self.assertEqual(rssi.extra_state_attributes["report_status"], "invalid" if expected is None else "received")
            self.assertIsNone(sensors["16384_rssi"].native_value)

    async def test_poll_contains_every_sensor(self):
        transport = SimpleNamespace(closed=False, publish=AsyncMock())
        self._nats_subscriptions = {"home": transport}
        with patch.object(coord.asyncio, "sleep", new_callable=AsyncMock):
            await coord.TionCoordinator._query_state(self, self.data)
        fields, ids = {}, set()
        for call in transport.publish.await_args_list:
            topic, data = call.args
            query = api._msg("iot.device.messaging.DPStateQuery").FromString(data)
            self.assertEqual(topic, "hw.rx.home.dps." + query.device_id)
            self.assertNotIn(query.command_id, ids)
            ids.add(query.command_id)
            self.assertLessEqual(len(query.dp_ids_to_query), 15)
            fields.setdefault(query.device_id, []).extend(query.dp_ids_to_query)
        for vid, keys in fields.items():
            self.assertEqual(len(keys), len(set(keys)))
        for entity in (await self.entities(sensor)).values():
            self.assertIn(entity._description.dp_id, fields[entity._vid])
        for entity in (await self.entities(binary)).values():
            self.assertIn(entity._dp, fields[entity._vid])
        self.assertIn(78, fields["32771"])
        for vid in ("4097", "16384"):
            self.assertIn(76, fields[vid])
            self.assertNotIn(78, fields[vid])

    async def test_indicator_commands_and_confirmation(self):
        self.api = SimpleNamespace(set_dp=AsyncMock())
        self.location_of = Mock(return_value=self.home)
        self.async_request_refresh = AsyncMock()
        self.async_wait_dp = AsyncMock(return_value=True)
        for cls, vid, field in ((switch.TionBeeperSwitch, "32771", 78),
                                (switch.TionBacklightSwitch, "4097", 76),
                                (switch.TionBacklightSwitch, "16384", 76)):
            entity = cls(self, vid)
            self.assertFalse(entity.available)
            device = self.home.devices[vid]
            device.dp[field] = 0
            self.assertTrue(entity.available)
            await entity.async_turn_on()
            self.api.set_dp.assert_awaited_with(self.home, device, field, 1)
            self.assertIs(type(self.api.set_dp.await_args.args[-1]), int)
            self.async_wait_dp.assert_awaited_with(vid, field, 1, timeout=25)
        self.async_wait_dp.return_value = False
        with self.assertRaises(RuntimeError):
            await entity.async_turn_on()
        self.assertFalse(entity.is_on)

    async def test_translations(self):
        folder = Path(sensor.__file__).parent
        for file in ("strings.json", "translations/en.json", "translations/ru.json"):
            labels = json.loads((folder / file).read_text())["entity"]
            for domain, platform in (("sensor", sensor), ("binary_sensor", binary)):
                for entity in (await self.entities(platform)).values():
                    if key := getattr(entity, "_attr_translation_key", None):
                        self.assertTrue(labels[domain][key]["name"])
            self.assertIn("beeper", labels["switch"])
