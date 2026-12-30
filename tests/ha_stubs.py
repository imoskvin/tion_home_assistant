"""Minimal entity bases and constants for standalone TION tests."""
import asyncio
import importlib
from pathlib import Path
import sys
import types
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


def _load_modules():
    """Load one copy of the protobuf classes shared by all test cases."""
    modules = ("api", "restore", "climate", "switch", "coordinator", "sensor", "binary_sensor")

    def stub(name, **values):
        sys.modules[name] = types.ModuleType(name)
        vars(sys.modules[name]).update(values)

    with patch.dict(sys.modules):
        stub("tion_test", __path__=[str(Path(__file__).resolve().parents[1] / "custom_components/tion")])
        stub("homeassistant.helpers.event", async_call_later=None)
        stub("homeassistant.helpers.device_registry", DeviceInfo=dict)
        stub("homeassistant.components.sensor", SensorEntity=object,
             SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement"),
             SensorDeviceClass=types.SimpleNamespace(SIGNAL_STRENGTH="signal_strength", DURATION="duration",
                 TEMPERATURE="temperature", CO2="co2", HUMIDITY="humidity"))
        stub("homeassistant.components.binary_sensor", BinarySensorEntity=object)
        stub("homeassistant.components.switch", SwitchEntity=object)
        stub("homeassistant.config_entries", ConfigEntry=object)
        stub("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
        stub("homeassistant.const", ATTR_TEMPERATURE="temperature", UnitOfTemperature=types.SimpleNamespace(CELSIUS="C"),
             UnitOfTime=types.SimpleNamespace(SECONDS="s", HOURS="h"), CONCENTRATION_PARTS_PER_MILLION="ppm",
             PERCENTAGE="%", EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"))
        stub("homeassistant.exceptions", HomeAssistantError=RuntimeError)
        stub("homeassistant.helpers", entity_registry=None)
        stub("homeassistant.helpers.entity", DeviceInfo=dict)
        stub("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
        stub("homeassistant.helpers.storage", Store=dict)
        stub("homeassistant.helpers.update_coordinator", CoordinatorEntity=Entity, DataUpdateCoordinator=Entity, UpdateFailed=RuntimeError)
        stub("homeassistant.components.climate.const", PRESET_SLEEP="sleep", PRESET_BOOST="boost", PRESET_COMFORT="comfort")
        stub("homeassistant.components.climate", FAN_OFF="off", ClimateEntity=object,
             ClimateEntityFeature=object, HVACMode=types.SimpleNamespace(HEAT="heat", OFF="off", FAN_ONLY="fan_only"))
        return tuple(importlib.import_module("tion_test." + name) for name in modules)


api, restore, climate, switch, coordinator, sensor, binary_sensor = _load_modules()
