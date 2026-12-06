"""Switch platform for TION breezers."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Device, Location, TionError
from .const import (
    DOMAIN,
    DP_TURBO_ACTIVE,
    DP_TURBO_TIME_TARGET,
    MANUFACTURER,
    MODEL_BREEZER_4S,
    TURBO_DURATION_SECONDS,
)
from .coordinator import TionCoordinator


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    """Add the supported device and room switches."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        TionHeaterSwitch(coordinator, vid)
        for vid, device in coordinator.data.devices.items()
        if device.is_breezer
    )
    async_add_entities(
        TionTurboSwitch(coordinator, vid)
        for vid, device in coordinator.data.devices.items()
        if device.model == MODEL_BREEZER_4S
    )
    room_switches: list[TionRoomAutoSwitch] = []
    for location in coordinator.data.locations.values():
        if not location.location_id:
            continue
        breezers_by_room: dict[bytes, Device] = {}
        for device in location.devices.values():
            if device.is_breezer and device.room_id in location.room_auto_enabled:
                breezers_by_room.setdefault(device.room_id, device)
        room_switches.extend(
            TionRoomAutoSwitch(coordinator, location, device)
            for device in breezers_by_room.values()
        )
    async_add_entities(room_switches)


class TionBreezerSwitch(CoordinatorEntity[TionCoordinator], SwitchEntity):
    """A switch associated with a breezer."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TionCoordinator, vid: str, suffix: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_{suffix}"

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

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class TionHeaterSwitch(TionBreezerSwitch):
    """Heater of a breezer. Works independently from fan speed."""

    _attr_translation_key = "heater"
    _attr_icon = "mdi:radiator"

    def __init__(self, coordinator: TionCoordinator, vid: str) -> None:
        super().__init__(coordinator, vid, "heater")

    @property
    def is_on(self) -> bool | None:
        return self._device.heater_enabled

    async def _set(self, value: bool) -> None:
        location = self.coordinator.location_of(self._vid)
        if location is None:
            return
        device = self._device
        await self.coordinator.api.set_dp(location, device, device.heater_dp, device.heater_command_value(value))
        await self.coordinator.async_request_refresh()


class TionTurboSwitch(TionBreezerSwitch):
    """Use the 4S timer to enter and leave its native Turbo mode."""

    _attr_name = "Turbo"
    _attr_icon = "mdi:fan-plus"

    def __init__(self, coordinator: TionCoordinator, vid: str) -> None:
        super().__init__(coordinator, vid, "turbo")

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        value = self._device.value(DP_TURBO_ACTIVE)
        return value if isinstance(value, bool) else None

    async def _set(self, value: bool) -> None:
        if self.is_on is value:
            return
        location = self.coordinator.location_of(self._vid)
        if location is None:
            raise HomeAssistantError("The TION breezer is unavailable")
        duration = TURBO_DURATION_SECONDS if value else 0
        await self.coordinator.api.set_dp(location, self._device, DP_TURBO_TIME_TARGET, duration)
        await self.coordinator.async_request_refresh()
        if not await self.coordinator.async_wait_dp(self._vid, DP_TURBO_ACTIVE, value):
            raise HomeAssistantError("The TION breezer did not confirm the requested Turbo state")


class TionRoomAutoSwitch(TionBreezerSwitch):
    """Control the native MagicAir auto-control profile of a room."""

    _attr_translation_key = "auto_control"
    _attr_icon = "mdi:fan-auto"

    def __init__(self, coordinator: TionCoordinator, location: Location, device: Device) -> None:
        super().__init__(coordinator, device.vid, "auto_control")
        self._location_sid = location.sid
        self._room_id = device.room_id
        self._attr_unique_id = f"{location.location_id}_{self._room_id.hex()}_auto_control"

    @property
    def _location(self) -> Location | None:
        return self.coordinator.data.locations.get(self._location_sid)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        location = self._location
        return location.room_auto_enabled.get(self._room_id) if location else None

    async def _set(self, value: bool) -> None:
        location = self._location
        if location is None:
            raise HomeAssistantError("The MagicAir room is unavailable")
        try:
            await self.coordinator.api.set_room_auto_enabled(location, self._room_id, value)
        except TionError as err:
            raise HomeAssistantError(f"Unable to change MagicAir auto-control: {err}") from err
        await self.coordinator.async_request_refresh()
