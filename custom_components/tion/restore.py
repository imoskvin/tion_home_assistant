"""Persistent state shared by power and Turbo operations in each MagicAir room."""
from __future__ import annotations

import asyncio

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import Device, Location
from .const import DOMAIN, DP_TURBO_ACTIVE


def room_key(location: Location, device: Device) -> str:
    if location.location_id and device.room_id:
        return f"{location.location_id}:{device.room_id.hex()}"
    return f"device:{device.vid}"


def turbo_active(location: Location, room_id: bytes) -> bool:
    return any(
        d.room_id == room_id and d.value(DP_TURBO_ACTIVE) is True
        for d in location.devices.values()
    )


async def async_load_restore(hass: HomeAssistant, entry_id: str) -> RoomRestore:
    """Reuse the previous store so an ongoing Turbo cycle survives updates."""
    store = Store[dict[str, bool]](hass, 1, f"{DOMAIN}.{entry_id}.turbo_auto_restore")
    pending = await store.async_load() or {}
    active_restores = {}
    for key, value in pending.items():
        if key.startswith("heater:"):
            # This legacy key stored the backlight, not the heater.
            continue
        if key.startswith("heater84:"):
            # Old snapshots used the raw active-low bit as the enabled flag.
            key = "heater_enabled:" + key.removeprefix("heater84:")
            value = not value
        active_restores[key] = value
    if active_restores != pending:
        await store.async_save(active_restores)
    return RoomRestore(store, active_restores)


class RoomRestore:
    """Keep settings suspended by power-off or Turbo, even across a restart."""

    def __init__(self, store: Store[dict[str, bool]], pending: dict[str, bool]) -> None:
        self._store = store
        self._pending = pending
        self._save_lock = asyncio.Lock()
        self._room_locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, key: str) -> asyncio.Lock:
        return self._room_locks.setdefault(key, asyncio.Lock())

    def saved(self, key: str) -> bool | None:
        return self._pending.get(key)

    async def save(self, key: str, value: bool | None) -> None:
        async with self._save_lock:
            if self.saved(key) is value:
                return
            updated = self._pending.copy()
            if value is None:
                updated.pop(key, None)
            else:
                updated[key] = value
            await self._store.async_save(updated)
            self._pending = updated

    def off_snapshot(self, key: str, vid: str) -> bool | None:
        return self.saved(f"off:{key}:{vid}")

    def room_off_snapshot(self, key: str, *, exclude: str | None = None) -> bool | None:
        """All powered-down breezers in the same room share one original value."""
        for name, enabled in self._pending.items():
            if name.startswith(f"off:{key}:") and name != f"off:{key}:{exclude}":
                return enabled
        return None

    async def remember_off(self, key: str, vid: str, enabled: bool) -> None:
        """Take the first snapshot only, including any suspension by Turbo."""
        original = self.room_off_snapshot(key)
        if original is None:
            original = enabled or self.saved(key) is True
        await self.save(f"off:{key}:{vid}", original)

    async def forget_off(self, key: str, vid: str) -> None:
        await self.save(f"off:{key}:{vid}", None)
