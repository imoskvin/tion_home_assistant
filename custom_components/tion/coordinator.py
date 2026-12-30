"""Coordinator for the TION integration."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    Device,
    Location,
    NatsConnection,
    RoomAutoProfile,
    Structure,
    TionApi,
    TionAuthError,
    TionError,
    _msg,
)
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    DP_HEATER_ON_OFF,
    DP_RSSI,
    MAGICAIR_SENSOR_MODELS,
    MAGICAIR_V4_MODELS,
    MODEL_BREEZER_4S,
    POLL_DPS,
    POLL_DPS_4S,
    POLL_DPS_MAGICAIR,
    POLL_DPS_MAGICAIR_V4,
)
from .restore import RoomRestore

_LOGGER = logging.getLogger(__name__)

_DP_STATE_REPORT = "iot.device.messaging.DPStateReport"
_DP_VALUE = "iot.device.messaging.DPValue"


class TionCoordinator(DataUpdateCoordinator[Structure]):
    """Poll locations and keep device datapoints up to date via NATS."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: TionApi,
        restore: RoomRestore,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.api = api
        self.restore = restore
        self.scan_interval = scan_interval
        self._nats_subscriptions: dict[str, NatsConnection] = {}
        self._unsub_debounce = None
        # (vid, dp_id) -> (expected value, deadline). Incoming reports that still
        # carry the old value are ignored until the device confirms the change.
        self._pending: dict[tuple[str, int], tuple[Any, float]] = {}

    async def _async_update_data(self) -> Structure:
        try:
            structure = await self.api.get_structure()
        except TionAuthError as err:
            raise UpdateFailed(f"authorization failed: {err}") from err
        except TionError as err:
            raise UpdateFailed(str(err)) from err

        previous = self.data.devices if self.data else {}
        for vid, device in structure.devices.items():
            if vid in previous:
                device.dp = dict(previous[vid].dp)
                device.last_report = previous[vid].last_report

        # Publish the new structure before asking the hardware for state, so
        # incoming reports update the objects that entities will read.
        self.data = structure
        try:
            await self._ensure_nats(structure)
            await self._query_state(structure)
        except Exception as err:  # noqa: BLE001 - live updates are best effort
            _LOGGER.debug("TION: live update failed: %s", err)
        return structure

    async def _ensure_nats(self, structure: Structure) -> None:
        for sid, location in structure.locations.items():
            try:
                connection = await self.api.nats(location)
                if self._nats_subscriptions.get(sid) is connection:
                    continue
                connection.add_callback(self._make_handler(sid))
                await connection.subscribe(f"hw.tx.{sid}.>")
            except Exception as err:  # noqa: BLE001 - polling still works
                _LOGGER.warning("TION: cannot connect to live updates for %s: %s", location.name, err)
                continue
            self._nats_subscriptions[sid] = connection

    def _make_handler(self, sid: str):
        report_class = _msg(_DP_STATE_REPORT)

        def handler(subject: str, payload: bytes) -> None:
            if not subject.startswith(f"hw.tx.{sid}.dps."):
                return
            try:
                report = report_class()
                report.ParseFromString(payload)
            except Exception:  # noqa: BLE001 - ignore malformed frames
                return
            location = self.data.locations.get(sid) if self.data else None
            if location is None:
                return
            device = location.devices.get(report.device_id)
            subject_device = location.devices.get(subject.rsplit(".", 1)[-1])
            # The gateway can put its own ID in a report sent on a child's topic.
            if subject_device is not None and (
                device is None or subject_device.parent_id == device.vid
            ):
                device = subject_device
            if device is None:
                return
            vid = device.vid
            for dp in report.dps:
                value = _dp_value(dp)
                if dp.dp_id == DP_RSSI and (
                    not dp.valid or type(value) not in (int, float) or not -150 <= value <= 150
                ):
                    value = None
                pending = self._pending.get((vid, dp.dp_id))
                if pending is not None:
                    expected, deadline = pending
                    if time.monotonic() < deadline:
                        if value != expected:
                            continue
                    self._pending.pop((vid, dp.dp_id), None)
                device.dp[dp.dp_id] = value
            if report.dps:
                device.last_report = time.monotonic()
            self._schedule_update()

        return handler

    async def async_wait_dp(self, vid: str, dp_id: int, value: Any, timeout: float = 5) -> bool:
        """Wait until the device reports the expected value."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            device = self._find_device(vid)
            if device is not None and device.dp.get(dp_id) == value:
                return True
            await asyncio.sleep(0.2)
        return False

    async def async_wait_all(self, vid: str, values: dict[int, Any], timeout: float = 5) -> bool:
        """Wait until every datapoint matches the expected value."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            device = self._find_device(vid)
            if device is not None and all(device.dp.get(k) == v for k, v in values.items()):
                return True
            await asyncio.sleep(0.2)
        return False

    def set_pending(self, vid: str, dp_id: int, value: Any, ttl: float = 20) -> None:
        """Remember the value we just sent, to ignore stale reports for a while."""
        self._pending[(vid, dp_id)] = (value, time.monotonic() + ttl)

    def clear_pending(self, vid: str, dp_id: int) -> None:
        self._pending.pop((vid, dp_id), None)

    def _schedule_update(self) -> None:
        """Coalesce bursts of hardware reports into one state write."""
        if self._unsub_debounce is not None:
            return

        @callback
        def _publish(_now) -> None:
            self._unsub_debounce = None
            if self.data is not None:
                self.async_set_updated_data(self.data)

        self._unsub_debounce = async_call_later(self.hass, 1, _publish)

    def _find_device(self, vid: str) -> Device | None:
        if not self.data:
            return None
        for location in self.data.locations.values():
            if vid in location.devices:
                return location.devices[vid]
        return None

    async def _query_state(self, structure: Structure) -> None:
        command_id = int(time.time() * 1000)
        for sid, location in structure.locations.items():
            connection = self._nats_subscriptions.get(sid)
            if connection is None or connection.closed:
                continue
            for device in location.devices.values():
                if device.model in MAGICAIR_V4_MODELS:
                    datapoints = POLL_DPS_MAGICAIR_V4
                elif device.model in MAGICAIR_SENSOR_MODELS:
                    datapoints = POLL_DPS_MAGICAIR
                elif device.model == MODEL_BREEZER_4S:
                    datapoints = POLL_DPS_4S
                else:
                    datapoints = [*POLL_DPS, DP_HEATER_ON_OFF]
                # Keep the query size within the batches tested through MagicAir.
                for start in range(0, len(datapoints), 15):
                    if start:
                        await asyncio.sleep(0.15)
                    command_id += 1
                    query = _msg("iot.device.messaging.DPStateQuery")(
                        device_id=device.vid,
                        command_id=command_id & 0xFFFFFFFF,
                        dp_ids_to_query=datapoints[start:start + 15],
                    )
                    try:
                        await connection.publish(
                            f"hw.rx.{sid}.dps.{device.vid}", query.SerializeToString()
                        )
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("TION state query failed: %s", err)
        # Give the hardware a moment to answer before entities are written.
        await asyncio.sleep(1)

    def device(self, vid: str) -> Device | None:
        return self._find_device(vid)

    def location_of(self, vid: str) -> Location | None:
        if not self.data:
            return None
        for location in self.data.locations.values():
            if vid in location.devices:
                return location
        return None

    @callback
    def async_publish_room_auto_profile(self, sid: str, room_id: bytes, profile: RoomAutoProfile) -> None:
        """Publish the RoomService readback without waiting for a structure poll."""
        location = self.data.locations.get(sid) if self.data else None
        if location is not None and location.room_auto_profiles.get(room_id) != profile:
            location.room_auto_profiles[room_id] = profile
            self.async_update_listeners()


def _dp_value(dp) -> Any:
    kind = dp.WhichOneof("value")
    if kind == "bool_value":
        return dp.bool_value
    if kind == "int_value":
        return dp.int_value
    if kind == "enum_value":
        return dp.enum_value
    if kind == "flags_value":
        return dp.flags_value
    if kind == "float_value":
        return dp.float_value
    if kind == "raw_value":
        return dp.raw_value
    if kind == "string_value":
        return dp.string_value
    return None
