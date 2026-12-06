"""Switch platform for TION breezers."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.storage import Store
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

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    """Add the supported device and room switches."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    store = Store[dict[str, bool]](hass, 1, f"{DOMAIN}.{entry.entry_id}.turbo_auto_restore")
    turbo_restore = TurboAutoRestore(store, await store.async_load() or {})
    async_add_entities(
        TionHeaterSwitch(coordinator, vid)
        for vid, device in coordinator.data.devices.items()
        if device.is_breezer
    )
    async_add_entities(
        TionTurboSwitch(coordinator, vid, turbo_restore)
        for vid, device in coordinator.data.devices.items()
        if device.model == MODEL_BREEZER_4S
    )
    async_add_entities(
        TionRoomAutoSwitch(coordinator, location, device)
        for location in coordinator.data.locations.values()
        for device in location.auto_control_breezers()
    )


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


class TurboAutoRestore:
    """Keep track of auto-control suspended for Turbo, even across a restart."""

    def __init__(self, store: Store[dict[str, bool]], pending: dict[str, bool]) -> None:
        self._store = store
        self._pending = pending
        self._save_lock = asyncio.Lock()
        self._room_locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, key: str) -> asyncio.Lock:
        return self._room_locks.setdefault(key, asyncio.Lock())

    def needs_restore(self, key: str) -> bool:
        return self._pending.get(key, False)

    async def set_pending(self, key: str, pending: bool) -> None:
        async with self._save_lock:
            if self.needs_restore(key) == pending:
                return
            updated = self._pending.copy()
            if pending:
                updated[key] = True
            else:
                updated.pop(key, None)
            await self._store.async_save(updated)
            self._pending = updated


class TionTurboSwitch(TionBreezerSwitch):
    """Use the 4S Turbo timer and temporarily suspend native room auto-control."""

    _attr_name = "Turbo"
    _attr_icon = "mdi:fan-plus"

    def __init__(self, coordinator: TionCoordinator, vid: str, restore: TurboAutoRestore) -> None:
        super().__init__(coordinator, vid, "turbo")
        self._restore = restore
        self._restore_task: asyncio.Task[None] | None = None
        self._restore_retry_at = 0.0

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        value = self._device.value(DP_TURBO_ACTIVE)
        return value if isinstance(value, bool) else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_restore_task)
        self._schedule_auto_restore()

    @callback
    def _handle_coordinator_update(self) -> None:
        super()._handle_coordinator_update()
        self._schedule_auto_restore()

    @callback
    def _cancel_restore_task(self) -> None:
        if self._restore_task is not None:
            self._restore_task.cancel()

    @callback
    def _schedule_auto_restore(self) -> None:
        if self.is_on is not False or time.monotonic() < self._restore_retry_at:
            return
        if self._restore_task is not None and not self._restore_task.done():
            return
        location = self.coordinator.location_of(self._vid)
        if location is None:
            return
        room_id = self._device.room_id
        key = self._restore_key(location, room_id)
        if not self._restore.needs_restore(key) or self._restore.lock_for(key).locked():
            return
        self._restore_retry_at = time.monotonic() + 15
        self._restore_task = self.hass.async_create_task(
            self._async_restore_after_report(location, room_id, key)
        )

    def _restore_key(self, location: Location, room_id: bytes) -> str:
        if location.location_id and room_id:
            return f"{location.location_id}:{room_id.hex()}"
        return f"device:{self._vid}"

    async def _async_restore_after_report(self, location: Location, room_id: bytes, key: str) -> None:
        try:
            async with self._restore.lock_for(key):
                if self.is_on is False:
                    await self._restore_auto_if_stopped(location, room_id, key)
        except Exception as err:  # noqa: BLE001 - keep the pending restore for the next update
            _LOGGER.warning("Unable to restore MagicAir auto-control after Turbo: %s", err)

    async def _set(self, value: bool) -> None:
        location = self.coordinator.location_of(self._vid)
        if location is None:
            raise HomeAssistantError("The TION breezer is unavailable")
        room_id = self._device.room_id
        key = self._restore_key(location, room_id)
        async with self._restore.lock_for(key):
            if value:
                if self.is_on is not True:
                    await self._start(location, room_id, key)
            else:
                if self.is_on is not False:
                    await self._set_duration(location, False)
                await self._restore_auto_if_stopped(location, room_id, key)

    async def _start(self, location: Location, room_id: bytes, key: str) -> None:
        attempted_turbo = False
        try:
            if location.location_id and room_id in location.room_auto_profiles:
                profile = await self.coordinator.api.update_room_auto_profile(
                    location,
                    room_id,
                    enabled=False,
                    before_write=lambda: self._restore.set_pending(key, True),
                )
                self.coordinator.async_publish_room_auto_profile(location.sid, room_id, profile)
            attempted_turbo = True
            await self._set_duration(location, True)
        except Exception:
            try:
                if attempted_turbo:
                    await self._set_duration(location, False)
                await self._restore_auto_if_stopped(location, room_id, key)
            except Exception as err:  # noqa: BLE001 - preserve the original error and the saved restore
                _LOGGER.warning("Unable to roll back a failed Turbo start: %s", err)
            raise

    async def _restore_auto_if_stopped(self, location: Location, room_id: bytes, key: str) -> None:
        if not self._restore.needs_restore(key):
            return
        current = self.coordinator.data.locations.get(location.sid, location)
        if any(
            device.room_id == room_id and device.value(DP_TURBO_ACTIVE) is True
            for device in current.devices.values()
        ):
            return
        profile = await self.coordinator.api.update_room_auto_profile(current, room_id, enabled=True)
        self.coordinator.async_publish_room_auto_profile(current.sid, room_id, profile)
        await self._restore.set_pending(key, False)

    async def _set_duration(self, location: Location, value: bool) -> None:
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
        profile = location.room_auto_profiles.get(self._room_id) if location else None
        return profile.enabled if profile is not None else None

    async def _set(self, value: bool) -> None:
        location = self._location
        if location is None:
            raise HomeAssistantError("The MagicAir room is unavailable")
        try:
            await self.coordinator.api.set_room_auto_enabled(location, self._room_id, value)
        except TionError as err:
            raise HomeAssistantError(f"Unable to change MagicAir auto-control: {err}") from err
        await self.coordinator.async_request_refresh()
