"""Binary telemetry for TION 4S breezers."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    DP_AUTO_MODE_INDICATOR,
    DP_HEATER_POWER_PERCENT_4S,
    DP_HEATER_STATUS,
    DP_MAGICAIR_CONTROL,
    DP_TIMER_ACTIVE,
    MODEL_BREEZER_4S,
)
from .coordinator import TionCoordinator

BINARY_SENSORS = {
    "heating": DP_HEATER_POWER_PERCENT_4S,
    "heater_status": DP_HEATER_STATUS,
    "timer_active": DP_TIMER_ACTIVE,
    "magicair_control": DP_MAGICAIR_CONTROL,
    "auto_mode_indicator": DP_AUTO_MODE_INDICATOR,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        TionBinarySensor(coordinator, vid, key, dp)
        for vid, device in coordinator.data.devices.items()
        if device.model == MODEL_BREEZER_4S
        for key, dp in BINARY_SENSORS.items()
    )


class TionBinarySensor(CoordinatorEntity[TionCoordinator], BinarySensorEntity):
    """Report actual heating separately from the firmware's heater status bit."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TionCoordinator, vid: str, key: str, dp: int) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._dp = dp
        self._attr_unique_id = f"{vid}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, vid)})
        if dp == DP_HEATER_POWER_PERCENT_4S:
            self._attr_icon = "mdi:heating-coil"
        else:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        return self.coordinator.data.devices[self._vid].connected

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.devices[self._vid].value(self._dp)
        if self._dp == DP_HEATER_POWER_PERCENT_4S:
            return value > 0 if type(value) in (int, float) and 0 <= value <= 100 else None
        return bool(value) if value in (0, 1) else None
