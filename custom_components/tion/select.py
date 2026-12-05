"""Select platform: airflow source of a TION breezer."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Device
from .const import (
    DOMAIN,
    DP_FLAP_MODE,
    FLAP_MODE_4S_INSIDE,
    FLAP_MODE_4S_OUTSIDE,
    FLAP_MODE_INSIDE,
    FLAP_MODE_MIXED,
    FLAP_MODE_OUTSIDE,
    MANUFACTURER,
    MODEL_BREEZER_4S,
)
from .coordinator import TionCoordinator

OPTION_OUTSIDE = "outside"
OPTION_MIXED = "mixed"
OPTION_INSIDE = "inside"

FLAP_BY_OPTION = {
    OPTION_OUTSIDE: FLAP_MODE_OUTSIDE,
    OPTION_MIXED: FLAP_MODE_MIXED,
    OPTION_INSIDE: FLAP_MODE_INSIDE,
}
FLAP_BY_OPTION_4S = {
    OPTION_OUTSIDE: FLAP_MODE_4S_OUTSIDE,
    OPTION_INSIDE: FLAP_MODE_4S_INSIDE,
}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    """Add the airflow select for every breezer."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        TionAirflowSelect(coordinator, vid)
        for vid, device in coordinator.data.devices.items()
        if device.is_breezer
    )


class TionAirflowSelect(CoordinatorEntity[TionCoordinator], SelectEntity):
    """Air source: street, mixed or recirculation."""

    _attr_has_entity_name = True
    _attr_translation_key = "airflow"
    _attr_icon = "mdi:air-filter"

    def __init__(self, coordinator: TionCoordinator, vid: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_airflow"
        self._flap_by_option = (
            FLAP_BY_OPTION_4S if self._device.model == MODEL_BREEZER_4S else FLAP_BY_OPTION
        )
        self._option_by_flap = {value: key for key, value in self._flap_by_option.items()}
        self._attr_options = list(self._flap_by_option)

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
        )

    @property
    def available(self) -> bool:
        return self._device.connected

    @property
    def current_option(self) -> str | None:
        return self._option_by_flap.get(self._device.value(DP_FLAP_MODE))

    async def async_select_option(self, option: str) -> None:
        flap = self._flap_by_option.get(option)
        location = self.coordinator.location_of(self._vid)
        if flap is None or location is None:
            return
        await self.coordinator.api.set_dp(location, self._device, DP_FLAP_MODE, flap)
        await self.coordinator.async_request_refresh()
