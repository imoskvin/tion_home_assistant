"""Sensor platform for TION devices."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfTemperature, UnitOfTime

# Home Assistant 2026.11 replaced CONCENTRATION_PARTS_PER_MILLION with UnitOfRatio.
try:
    from homeassistant.const import UnitOfRatio

    _PARTS_PER_MILLION = UnitOfRatio.PARTS_PER_MILLION.value
except ImportError:  # pragma: no cover - older Home Assistant
    from homeassistant.const import CONCENTRATION_PARTS_PER_MILLION

    _PARTS_PER_MILLION = CONCENTRATION_PARTS_PER_MILLION
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Device
from .const import (
    DOMAIN,
    DP_CLIMATE_FLAGS,
    DP_CO2,
    DP_COMMAND_SOURCE,
    DP_DEVICE_SUBTYPE,
    DP_DEVICE_TYPE,
    DP_ENGINE_HOURS,
    DP_ERROR_FLAGS,
    DP_EXTENDED_FLAGS,
    DP_FAN_SPEED_LEVEL,
    DP_FAN_SPEED_MAX_AVAILABLE,
    DP_FAN_SPEED_PHY,
    DP_FILTER_HOURS,
    DP_FIRMWARE_VERSION,
    DP_HARDWARE_VERSION,
    DP_HEATER_POWER_PERCENT_4S,
    DP_HUMIDITY,
    DP_RSSI,
    DP_STATE_FLAGS,
    DP_TEMP_INDOOR,
    DP_TEMP_MAINBOARD,
    DP_TEMP_OUTDOOR,
    DP_TEMP_POWERBOARD,
    DP_TURBO_ERROR,
    DP_TURBO_REMAINING,
    DP_TURBO_TIME_TARGET,
    MAGICAIR_SENSOR_MODELS,
    MAGICAIR_V4_MODELS,
    MANUFACTURER,
    MODEL_BREEZER_4S,
)
from .coordinator import TionCoordinator


@dataclass(frozen=True)
class SensorDescription:
    """Description of one TION datapoint exposed as a sensor."""

    key: str
    dp_id: int
    name: str | None
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT
    divisor: float = 1
    diagnostic: bool = False


def diagnostic_code(key: str, dp_id: int) -> SensorDescription:
    """Raw codes are identifiers or flags, never quantities to average."""
    return SensorDescription(key, dp_id, None, state_class=None, diagnostic=True)


RSSI = SensorDescription(
    "rssi", DP_RSSI, "RSSI", "dBm", SensorDeviceClass.SIGNAL_STRENGTH, diagnostic=True
)

DEVICE_DIAGNOSTICS = [
    diagnostic_code("state_flags", DP_STATE_FLAGS),
    diagnostic_code("extended_flags", DP_EXTENDED_FLAGS),
    diagnostic_code("firmware_version", DP_FIRMWARE_VERSION),
    diagnostic_code("hardware_version", DP_HARDWARE_VERSION),
]


BREEZER_SENSORS = [
    SensorDescription("temp_in", DP_TEMP_INDOOR, "Temperature in", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, divisor=10),
    SensorDescription("temp_out", DP_TEMP_OUTDOOR, "Temperature out", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, divisor=10),
    SensorDescription("speed", DP_FAN_SPEED_LEVEL, "Speed"),
    SensorDescription("speed_phy", DP_FAN_SPEED_PHY, "Air flow", "m³/h"),
    SensorDescription("filter_hours", DP_FILTER_HOURS, "Filter hours", "h", divisor=3600, diagnostic=True),
    RSSI,
]

BREEZER_4S_SENSORS = [
    *BREEZER_SENSORS,
    SensorDescription("heater_power", DP_HEATER_POWER_PERCENT_4S, None, PERCENTAGE),
    SensorDescription(
        "turbo_remaining", DP_TURBO_REMAINING, None, UnitOfTime.SECONDS,
        SensorDeviceClass.DURATION, state_class=None,
    ),
    *DEVICE_DIAGNOSTICS,
    SensorDescription(
        "mainboard_temperature", DP_TEMP_MAINBOARD, None, UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE, divisor=10, diagnostic=True,
    ),
    SensorDescription(
        "powerboard_temperature", DP_TEMP_POWERBOARD, None, UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE, divisor=10, diagnostic=True,
    ),
    SensorDescription(
        "engine_hours", DP_ENGINE_HOURS, None, UnitOfTime.HOURS,
        SensorDeviceClass.DURATION, state_class=None, divisor=3600, diagnostic=True,
    ),
    SensorDescription(
        "turbo_target", DP_TURBO_TIME_TARGET, None, UnitOfTime.SECONDS,
        SensorDeviceClass.DURATION, state_class=None, diagnostic=True,
    ),
    diagnostic_code("available_fan_speed", DP_FAN_SPEED_MAX_AVAILABLE),
    diagnostic_code("error_flags", DP_ERROR_FLAGS),
    diagnostic_code("turbo_error", DP_TURBO_ERROR),
    diagnostic_code("climate_flags", DP_CLIMATE_FLAGS),
    diagnostic_code("command_source", DP_COMMAND_SOURCE),
]

GATE_SENSORS = [
    SensorDescription("co2", DP_CO2, "CO2", _PARTS_PER_MILLION, SensorDeviceClass.CO2),
    SensorDescription("temp", DP_TEMP_OUTDOOR, "Temperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, divisor=10),
    SensorDescription("humidity", DP_HUMIDITY, "Humidity", PERCENTAGE, SensorDeviceClass.HUMIDITY, divisor=10),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensors for every device."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities: list[TionSensor] = []
    for vid, device in coordinator.data.devices.items():
        if device.model in MAGICAIR_V4_MODELS:
            descriptions = [*GATE_SENSORS, *DEVICE_DIAGNOSTICS, RSSI]
        elif device.model in MAGICAIR_SENSOR_MODELS:
            descriptions = GATE_SENSORS
        elif device.model == MODEL_BREEZER_4S:
            descriptions = BREEZER_4S_SENSORS
        elif device.is_breezer:
            descriptions = BREEZER_SENSORS
        else:
            continue
        for description in descriptions:
            entities.append(TionSensor(coordinator, vid, description))
    async_add_entities(entities)


class TionSensor(CoordinatorEntity[TionCoordinator], SensorEntity):
    """A single datapoint of a TION device."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: TionCoordinator, vid: str, description: SensorDescription
    ) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._description = description
        self._attr_unique_id = f"{vid}_{description.key}"
        if description.diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if description.name is not None:
            self._attr_name = description.name
        else:
            self._attr_translation_key = description.key
        self._attr_native_unit_of_measurement = description.unit
        self._attr_device_class = description.device_class
        self._attr_state_class = description.state_class

    @property
    def _device(self) -> Device:
        return self.coordinator.data.devices[self._vid]

    @property
    def device_info(self) -> DeviceInfo:
        device = self._device
        return DeviceInfo(
            identifiers={(DOMAIN, self._vid)},
            manufacturer=MANUFACTURER,
            name=device.name,
            model=str(device.model),
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        device = self._device
        attrs = {}
        if device.model in MAGICAIR_SENSOR_MODELS and device.room_name:
            attrs["tion_room"] = device.room_name
        if self._description.dp_id == DP_HARDWARE_VERSION:
            attrs["device_type"] = device.value(DP_DEVICE_TYPE)
            attrs["device_subtype"] = device.value(DP_DEVICE_SUBTYPE)
        if self._description.dp_id == DP_RSSI:
            if DP_RSSI not in device.dp:
                attrs["report_status"] = "not_reported"
            elif device.value(DP_RSSI) is None:
                attrs["report_status"] = "invalid"
            else:
                attrs["report_status"] = "received"
        return attrs or None

    @property
    def available(self) -> bool:
        return self._device.connected

    @property
    def native_value(self) -> Any:
        device = self._device
        value = device.value(self._description.dp_id)
        if value is None:
            return None
        if (
            self._description.dp_id == DP_FAN_SPEED_PHY
            and device.model == MODEL_BREEZER_4S
            and device.is_on
            and value == 0
        ):
            # Some 4S firmware reports a placeholder even when the fan runs.
            return None
        if self._description.divisor != 1:
            return round(value / self._description.divisor, 1)
        return value
