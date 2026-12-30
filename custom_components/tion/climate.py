"""Climate platform for TION breezers."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.components.climate.const import (
    PRESET_BOOST,
    PRESET_COMFORT,
    PRESET_SLEEP,
)
from homeassistant.components.climate import (
    FAN_OFF,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Device, Location, TionError
from .const import (
    DOMAIN,
    DP_FAN_SPEED_LEVEL,
    DP_FAN_SPEED_MAX_AVAILABLE,
    DP_FLAP_MODE,
    DP_ON_OFF,
    DP_TARGET_TEMPERATURE,
    DP_TEMP_INDOOR,
    DP_TEMP_OUTDOOR,
    DP_TURBO_ACTIVE,
    DP_TURBO_TIME_TARGET,
    MANUFACTURER,
    MODEL_BREEZER_3S,
    MODEL_BREEZER_4S,
)
from .coordinator import TionCoordinator
from .restore import room_key, turbo_active

_LOGGER = logging.getLogger(__name__)

# One command controls power, speed, airflow and heater.
PRESET_SPEEDS: dict[str, int] = {
    PRESET_SLEEP: 1,
    PRESET_COMFORT: 2,
    PRESET_BOOST: 6,
}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up climate entities for every breezer."""
    coordinator: TionCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        TionClimate(coordinator, vid)
        for vid, device in coordinator.data.devices.items()
        if device.is_breezer
    )


class TionClimate(CoordinatorEntity[TionCoordinator], ClimateEntity):
    """A TION breezer."""

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 1
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, coordinator: TionCoordinator, vid: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = vid
        self._resume_task: asyncio.Task[None] | None = None
        self._resume_retry_at = 0.0

    @property
    def _device(self) -> Device:
        return self.coordinator.data.devices[self._vid]

    @property
    def _location(self) -> Location:
        return self.coordinator.location_of(self._vid)

    @property
    def device_info(self) -> DeviceInfo:
        device = self._device
        return DeviceInfo(
            identifiers={(DOMAIN, self._vid)},
            manufacturer=MANUFACTURER,
            name=device.name,
            model="Breezer 3S" if device.model == MODEL_BREEZER_3S else f"Breezer ({device.model})",
        )

    @property
    def available(self) -> bool:
        return self._device.connected

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = (
            ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self.hvac_mode == HVACMode.HEAT:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def hvac_modes(self) -> list[HVACMode]:
        return [HVACMode.OFF, HVACMode.FAN_ONLY, HVACMode.HEAT]

    @property
    def hvac_mode(self) -> HVACMode | None:
        device = self._device
        if not device.is_on:
            return HVACMode.OFF
        if (heater := device.heater_enabled) is None:
            return None
        return HVACMode.HEAT if heater else HVACMode.FAN_ONLY

    @property
    def icon(self) -> str:
        return "mdi:heat-wave" if self.hvac_mode == HVACMode.HEAT else "mdi:air-filter"

    @property
    def current_temperature(self) -> float | None:
        value = self._device.value(DP_TEMP_INDOOR)
        if not value:
            value = self._device.value(DP_TEMP_OUTDOOR)
        if value is None:
            return None
        return round(value / 10, 1)

    @property
    def target_temperature(self) -> float | None:
        if self.hvac_mode != HVACMode.HEAT:
            return None
        value = self._device.value(DP_TARGET_TEMPERATURE)
        return None if value is None else round(value / 10, 1)

    @property
    def min_temp(self) -> float:
        return 0 if self._device.model == MODEL_BREEZER_4S else 10

    @property
    def max_temp(self) -> float:
        return 30 if self._device.model == MODEL_BREEZER_4S else 28

    @property
    def fan_modes(self) -> list[str]:
        maximum = self._device.value(DP_FAN_SPEED_MAX_AVAILABLE, 6) or 6
        return [str(speed) for speed in range(1, int(maximum) + 1)]

    @property
    def fan_mode(self) -> str | None:
        if not self._device.is_on:
            return FAN_OFF
        return str(self._device.value(DP_FAN_SPEED_LEVEL, 1))

    @property
    def preset_modes(self) -> list[str]:
        return list(PRESET_SPEEDS)

    @property
    def preset_mode(self) -> str | None:
        device = self._device
        if not device.is_on or device.heater_enabled is not False:
            return None
        if device.value(DP_FLAP_MODE) != device.outside_flap_mode:
            return None
        speed = device.value(DP_FAN_SPEED_LEVEL)
        for preset, preset_speed in PRESET_SPEEDS.items():
            if preset_speed == speed:
                return preset
        return None

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return

        device = self._device
        enable_heater = hvac_mode == HVACMode.HEAT
        if enable_heater and device.value(DP_TURBO_ACTIVE) is True:
            raise HomeAssistantError("Stop Turbo before enabling heating")
        values = {}
        if device.heater_enabled is not enable_heater:
            values[device.heater_dp] = device.heater_command_value(enable_heater)
        if not device.is_on:
            await self._set_power(True, values)
        elif values:
            await self._set_confirmed(values)

    async def async_turn_on(self) -> None:
        await self._set_power(True)

    async def async_turn_off(self) -> None:
        await self._set_power(False)

    async def _set_power(self, enabled: bool, settings: dict[int, Any] | None = None) -> None:
        """Serialize power, Turbo and Auto Control transitions within the room."""
        location = self._location
        if location is None:
            raise HomeAssistantError("The TION breezer is unavailable")
        key = room_key(location, self._device)
        restore = self.coordinator.restore
        async with restore.lock_for(key):
            try:
                if enabled:
                    await self._set_confirmed({**(settings or {}), DP_ON_OFF: True})
                    await self._resume_auto(key)
                else:
                    await self._power_off(key)
            except TionError as err:
                raise HomeAssistantError(f"Unable to change TION power or auto-control: {err}") from err

    async def _power_off(self, key: str) -> None:
        location = self._location
        room_id = self._device.room_id
        restore = self.coordinator.restore
        try:
            if location.location_id and room_id in location.room_auto_profiles:
                # The API reads the actual profile under its own lock. Its callback
                # only runs if the flag changes from enabled to disabled.
                profile = await self.coordinator.api.update_room_auto_profile(
                    location, room_id, enabled=False,
                    before_write=lambda: restore.remember_off(key, self._vid, True),
                )
                if restore.off_snapshot(key, self._vid) is None:
                    await restore.remember_off(key, self._vid, False)
                self.coordinator.async_publish_room_auto_profile(location.sid, room_id, profile)
            if self._device.value(DP_TURBO_ACTIVE) is True:
                await self.coordinator.api.set_dp(location, self._device, DP_TURBO_TIME_TARGET, 0)
                await self.coordinator.async_request_refresh()
                if not await self.coordinator.async_wait_dp(self._vid, DP_TURBO_ACTIVE, False, timeout=25):
                    raise HomeAssistantError("The TION breezer did not confirm stopping Turbo")
            await self._set_confirmed({DP_ON_OFF: False})
        except Exception:
            # If it stayed on, undo the suspension. A failed rollback is retried
            # from subsequent hardware reports, including after a restart.
            try:
                await self._resume_auto(key)
            except Exception as err:
                _LOGGER.warning("Unable to roll back TION auto-control: %s", err)
            raise

    async def _resume_auto(self, key: str) -> None:
        restore = self.coordinator.restore
        enabled = restore.off_snapshot(key, self._vid)
        location = self._location
        device = self._device
        if enabled is None or location is None or not device.is_on or room_key(location, device) != key:
            return
        if turbo_active(location, device.room_id):
            return
        if restore.room_off_snapshot(key, exclude=self._vid) is None:
            profile = await self.coordinator.api.update_room_auto_profile(
                location, device.room_id, enabled=enabled
            )
            self.coordinator.async_publish_room_auto_profile(location.sid, device.room_id, profile)
            # A Turbo interrupted by Off has now been restored as well.
            await restore.save(key, None)
        await restore.forget_off(key, self._vid)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_resume)
        self._schedule_resume()

    @callback
    def _cancel_resume(self) -> None:
        if self._resume_task is not None:
            self._resume_task.cancel()

    @callback
    def _handle_coordinator_update(self) -> None:
        super()._handle_coordinator_update()
        self._schedule_resume()

    @callback
    def _schedule_resume(self) -> None:
        """Handle a physical power-on or retry a pending cloud write."""
        location = self._location
        if location is None or not self._device.is_on or not self.available:
            return
        key = room_key(location, self._device)
        restore = self.coordinator.restore
        if restore.off_snapshot(key, self._vid) is None or restore.lock_for(key).locked():
            return
        if self._resume_task is not None and not self._resume_task.done():
            return
        if time.monotonic() < self._resume_retry_at or turbo_active(location, self._device.room_id):
            return
        self._resume_task = self.hass.async_create_task(self._retry_resume(key))

    async def _retry_resume(self, key: str) -> None:
        try:
            async with self.coordinator.restore.lock_for(key):
                await self._resume_auto(key)
        except Exception as err:
            self._resume_retry_at = time.monotonic() + 15
            _LOGGER.warning("Unable to restore TION auto-control: %s", err)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (hvac_mode := kwargs.get("hvac_mode")) is not None:
            await self.async_set_hvac_mode(hvac_mode)
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is not None and self.hvac_mode == HVACMode.HEAT:
            await self._set_confirmed({DP_TARGET_TEMPERATURE: int(round(temperature * 10))})

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        if fan_mode == FAN_OFF:
            await self.async_turn_off()
            return
        try:
            speed = int(fan_mode)
        except (TypeError, ValueError):
            return
        if not self._device.is_on:
            await self._set_power(True, {DP_FAN_SPEED_LEVEL: speed})
            return
        await self._set(DP_FAN_SPEED_LEVEL, speed)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        speed = PRESET_SPEEDS.get(preset_mode)
        if speed is None:
            return
        device = self._device
        await self._set_power(
            True,
            {
                device.heater_dp: device.heater_command_value(False),
                DP_FLAP_MODE: device.outside_flap_mode,
                DP_FAN_SPEED_LEVEL: speed,
            },
        )

    async def _set_confirmed(self, values: dict[int, Any]) -> None:
        location = self._location
        if location is None:
            raise HomeAssistantError("The TION breezer is unavailable")
        await self.coordinator.api.set_dps(location, self._device, values)
        await self.coordinator.async_request_refresh()
        if not await self.coordinator.async_wait_all(self._vid, values, timeout=25):
            raise HomeAssistantError("The TION breezer did not confirm the requested setting")

    async def _set(self, dp_id: int, value: Any) -> None:
        await self._set_many({dp_id: value})

    async def _set_many(self, values: dict[int, Any]) -> None:
        """Send a command, retry it, and never leave a wrong value in the UI."""
        location = self._location
        if location is None:
            return
        device = self._device
        previous = {dp_id: device.dp.get(dp_id) for dp_id in values}

        for _attempt in range(3):
            self._optimistic(values)
            try:
                await self.coordinator.api.set_dps(location, device, values)
            except Exception:
                for dp_id in values:
                    self.coordinator.clear_pending(self._vid, dp_id)
                raise
            if await self.coordinator.async_wait_all(self._vid, values, timeout=4):
                return
            await asyncio.sleep(2)

        # The device ignored the batch. Apply the datapoints one by one in a
        # safe order and confirm each step.
        confirmed: set[int] = set()
        for dp_id in (DP_FAN_SPEED_LEVEL, DP_FLAP_MODE, device.heater_dp, DP_ON_OFF):
            if dp_id not in values:
                continue
            value = values[dp_id]
            for _attempt in range(2):
                self._optimistic({dp_id: value})
                try:
                    await self.coordinator.api.set_dps(location, device, {dp_id: value})
                except Exception:
                    self.coordinator.clear_pending(self._vid, dp_id)
                    raise
                if await self.coordinator.async_wait_dp(self._vid, dp_id, value, timeout=5):
                    confirmed.add(dp_id)
                    break
                await asyncio.sleep(2)

        unconfirmed = set(values) - confirmed
        if unconfirmed:
            _LOGGER.warning(
                "TION: %s did not confirm datapoints %s, restoring previous values",
                device.name,
                sorted(unconfirmed),
            )
        for dp_id in values:
            if dp_id in confirmed:
                continue
            self.coordinator.clear_pending(self._vid, dp_id)
            old = previous[dp_id]
            if old is None:
                device.dp.pop(dp_id, None)
            else:
                device.dp[dp_id] = old
        self.async_write_ha_state()

    def _optimistic(self, values: dict[int, Any]) -> None:
        device = self._device
        for dp_id, value in values.items():
            device.dp[dp_id] = value
            self.coordinator.set_pending(self._vid, dp_id, value)
        self.async_write_ha_state()
