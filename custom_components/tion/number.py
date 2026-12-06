"""Editable MagicAir room limits and TION Turbo duration."""
from __future__ import annotations

from math import isfinite

from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Device, Location, RoomAutoProfile, TionError
from .const import (
    CONF_TURBO_DURATIONS,
    DEFAULT_TURBO_DURATION_MINUTES,
    DOMAIN,
    MANUFACTURER,
    MAX_TURBO_DURATION_MINUTES,
    MODEL_BREEZER_4S,
)
from .coordinator import TionCoordinator

LIMITS = (
    NumberEntityDescription(
        key="minimum",
        translation_key="minimum_fan_speed",
        native_min_value=1,
        native_max_value=6,
    ),
    NumberEntityDescription(
        key="maximum",
        translation_key="maximum_fan_speed",
        native_min_value=1,
        native_max_value=6,
    ),
    NumberEntityDescription(
        key="co2_target",
        translation_key="co2_target",
        native_min_value=550,
        native_max_value=1500,
        native_unit_of_measurement="ppm",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Attach room limits and per-device Turbo settings to breezers."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        TionRoomLimit(coordinator, location, device, description)
        for location in coordinator.data.locations.values()
        for device in location.auto_control_breezers()
        for description in LIMITS
    )
    async_add_entities(
        TionTurboDuration(entry, device)
        for device in coordinator.data.devices.values()
        if device.model == MODEL_BREEZER_4S
    )


class TionTurboDuration(NumberEntity):
    """Set the duration used the next time Home Assistant starts Turbo."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "turbo_duration"
    _attr_icon = "mdi:timer-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = 1
    _attr_native_max_value = MAX_TURBO_DURATION_MINUTES
    _attr_native_step = 1

    def __init__(self, entry: ConfigEntry, device: Device) -> None:
        self._entry = entry
        self._vid = device.vid
        self._attr_unique_id = f"{device.vid}_turbo_duration"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.vid)}, manufacturer=MANUFACTURER, name=device.name
        )

    @property
    def native_value(self) -> int:
        return self._entry.data.get(CONF_TURBO_DURATIONS, {}).get(
            self._vid, DEFAULT_TURBO_DURATION_MINUTES
        )

    async def async_set_native_value(self, value: float) -> None:
        """Save the duration for this device without starting Turbo."""
        if not 1 <= value <= MAX_TURBO_DURATION_MINUTES or int(value) != value:
            raise HomeAssistantError("Turbo duration must be a whole number from 1 to 30 minutes")
        durations = {**self._entry.data.get(CONF_TURBO_DURATIONS, {}), self._vid: int(value)}
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, CONF_TURBO_DURATIONS: durations}
        )
        self.async_write_ha_state()


class TionRoomLimit(CoordinatorEntity[TionCoordinator], NumberEntity):
    """A native MagicAir minimum speed, maximum speed, or CO₂ target."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(
        self,
        coordinator: TionCoordinator,
        location: Location,
        device: Device,
        description: NumberEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._location_sid = location.sid
        self._room_id = device.room_id
        self._attr_unique_id = f"{device.vid}_room_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.vid)}, manufacturer=MANUFACTURER, name=device.name
        )

    @property
    def _location(self) -> Location | None:
        return self.coordinator.data.locations.get(self._location_sid)

    @property
    def _profile(self) -> RoomAutoProfile | None:
        location = self._location
        return location.room_auto_profiles.get(self._room_id) if location else None

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and self._profile is not None

    @property
    def native_value(self) -> int | None:
        profile = self._profile
        return getattr(profile, self.entity_description.key) if profile is not None else None

    @property
    def native_min_value(self) -> float:
        profile = self._profile
        limit = self.entity_description.native_min_value
        if profile is None:
            return limit
        if self.entity_description.key == "maximum":
            limit = max(limit, profile.minimum)
        return min(limit, getattr(profile, self.entity_description.key))

    @property
    def native_max_value(self) -> float:
        profile = self._profile
        limit = self.entity_description.native_max_value
        if profile is None:
            return limit
        if self.entity_description.key == "minimum":
            limit = min(limit, profile.maximum)
        return max(limit, getattr(profile, self.entity_description.key))

    async def async_set_native_value(self, value: float) -> None:
        """Write just this field through the shared room-profile API."""
        if not isfinite(value) or int(value) != value:
            raise HomeAssistantError("MagicAir room limits must be whole numbers")
        location = self._location
        if location is None:
            raise HomeAssistantError("The MagicAir room is unavailable")
        try:
            await self.coordinator.api.update_room_auto_profile(
                location, self._room_id, **{self.entity_description.key: int(value)}
            )
        except TionError as err:
            raise HomeAssistantError(f"Unable to update the MagicAir room limit: {err}") from err
        await self.coordinator.async_request_refresh()
