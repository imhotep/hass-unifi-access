"""Unifi Access Hub.

Manages door state, websocket event handling, and update notifications
for the Home Assistant integration.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
import time
from typing import Any
import unicodedata

from unifi_access_api import (
    ApiError,
    ApiNotFoundError,
    BaseInfo,
    Device,
    DeviceSettings,
    DeviceUpdate,
    Door,
    DoorLockRelayStatus,
    DoorLockRule,
    DoorLockRuleType,
    DoorPositionStatus,
    EmergencyStatus,
    HwDoorbell,
    InsightsAdd,
    LocationUpdateLegacy,
    LocationUpdateV2,
    LogAdd,
    RemoteUnlock,
    RemoteView,
    RemoteViewChange,
    SettingUpdate,
    UnifiAccessApiClient,
    V2DeviceUpdate,
    V2LocationUpdate,
    WsMessageHandler,
)
from unifi_access_api.models.websocket import WebsocketMessage

from .const import (
    ACCESS_ENTRY_EVENT,
    ACCESS_EXIT_EVENT,
    ACCESS_GENERIC_EVENT,
    DOOR_TYPE_LOCK,
    DOORBELL_START_EVENT,
    DOORBELL_STOP_EVENT,
    GATE_DIRECTION_IN,
    GATE_DIRECTION_OUT,
    INTERCOM_HUB_TYPES,
)

_LOGGER = logging.getLogger(__name__)


def _normalize_name(name: str) -> str:
    """Normalize a door name using NFC normalization."""
    if not name:
        return ""
    return unicodedata.normalize("NFC", name.strip())


EventListener = Callable[[str, dict[str, str]], None]


@dataclass
class DoorState:
    """Mutable runtime state for a single door."""

    door: Door
    hub_id: str | None = None
    hub_type: str | None = None
    entity_type: str = DOOR_TYPE_LOCK
    lock_rule: str = ""
    lock_rule_ended_time: int = 0
    lock_rule_interval: int = 10
    open_time: int = 0
    close_time: int = 0
    obstruction_detected: bool = False
    # Declared via the integration's options flow (see config_flow.py) — a
    # UGT hub can service multiple doors that share the same hub device/type
    # but are wired differently (e.g. a dual-relay driveway gate and a
    # single-relay pedestrian gate on the same hub), and the API has no way
    # to tell them apart. Gates whether DoubleDrivewayModeSwitch is created
    # for this door at all.
    double_driveway_eligible: bool = False
    # User-declared runtime toggle (not API-visible) — only meaningful when
    # double_driveway_eligible is also True. See DoubleDrivewayModeSwitch in
    # switch.py.
    double_driveway_mode: bool = False
    doorbell_request_id: str | None = None
    thumbnail: bytes | None = None
    thumbnail_last_updated: datetime | None = None
    device_settings: DeviceSettings | None = None
    has_face_unlock: bool = False

    _event_listeners: dict[str, list[EventListener]] = field(
        default_factory=dict, repr=False
    )

    @property
    def id(self) -> str:
        """Return the door id."""
        return str(self.door.id)

    @property
    def name(self) -> str:
        """Return the door name."""
        return str(self.door.name)

    @property
    def door_position_status(self) -> DoorPositionStatus:
        """Return the door position status."""
        return self.door.door_position_status

    @property
    def door_lock_relay_status(self) -> DoorLockRelayStatus:
        """Return the door lock relay status."""
        return self.door.door_lock_relay_status

    @property
    def is_locked(self) -> bool:
        """Return whether the door is locked."""
        return bool(self.door.door_lock_relay_status == DoorLockRelayStatus.LOCK)

    @property
    def is_open(self) -> bool:
        """Return whether the door is open."""
        return bool(self.door.door_position_status == DoorPositionStatus.OPEN)

    @property
    def doorbell_pressed(self) -> bool:
        """Return whether the doorbell is currently pressed."""
        return self.doorbell_request_id is not None

    def add_event_listener(self, event: str, listener: EventListener) -> None:
        """Add an event listener."""
        self._event_listeners.setdefault(event, []).append(listener)

    def remove_event_listener(self, event: str, listener: EventListener) -> None:
        """Remove an event listener."""
        listeners = self._event_listeners.get(event)
        if listeners and listener in listeners:
            listeners.remove(listener)

    def trigger_event(self, event: str, attributes: dict[str, str]) -> None:
        """Trigger all listeners for a given event."""
        for listener in self._event_listeners.get(event, []):
            listener(event, attributes)


class UnifiAccessHub:
    """Manages door state and websocket events on top of the async API client."""

    def __init__(
        self,
        client: UnifiAccessApiClient,
        *,
        use_polling: bool = False,
    ) -> None:
        """Initialize the hub."""
        self.client = client
        self.use_polling = use_polling
        self.doors: dict[str, DoorState] = {}
        self.evacuation: bool = False
        self.lockdown: bool = False
        self.supports_door_lock_rules: bool = True

        # Dedup: track last insights.add timestamp per door to suppress
        # redundant logs.add events when a hub sends both.
        self._last_insight_time: dict[str, float] = {}

        # Device ids the devices API reports as hubs. Only these may be
        # recorded as a door's hub from websocket device updates, so a
        # Protect camera bound to a door is never mistaken for its hub.
        self._hub_device_ids: set[str] = set()

        # Set by __init__.py after coordinator creation to push WS updates.
        self.on_doors_updated: Callable[[], None] | None = None
        self.on_emergency_updated: Callable[[], None] | None = None
        self.create_task: Callable[[Coroutine[Any, Any, None]], Any] | None = None

    def _notify_doors_updated(self) -> None:
        """Notify that door state changed (triggers coordinator update)."""
        if self.on_doors_updated:
            self.on_doors_updated()

    def _notify_emergency_updated(self) -> None:
        """Notify that emergency state changed (triggers coordinator update)."""
        if self.on_emergency_updated:
            self.on_emergency_updated()

    # ------------------------------------------------------------------
    # Data fetching
    # ------------------------------------------------------------------

    async def async_update(self) -> dict[str, DoorState]:
        """Fetch all doors and return the door state dict (for coordinator)."""
        api_doors = await self.client.get_doors()
        for api_door in api_doors:
            if api_door.id in self.doors:
                self.doors[api_door.id].door = api_door
            else:
                self.doors[api_door.id] = DoorState(door=api_door)
        # Fetch lock rules for each door
        for door_id, state in self.doors.items():
            try:
                rule_status = await self.client.get_door_lock_rule(door_id)
                state.lock_rule = rule_status.type.value
                state.lock_rule_ended_time = rule_status.ended_time
            except ApiNotFoundError:
                _LOGGER.debug("Door lock rules not supported for door %s", door_id)
                self.supports_door_lock_rules = False
                break
        if any(state.hub_id is None for state in self.doors.values()):
            # Populate hub_type from the devices API at startup instead of
            # waiting for a later device update websocket event.
            await self._async_map_hub_types()
        else:
            await self.async_refresh_device_settings()
        return self.doors

    @staticmethod
    def _is_hub_device(device: Device) -> bool:
        """Return True when a device represents a hub/controller."""
        capabilities = set(getattr(device, "capabilities", []))
        return "is_hub" in capabilities or "identity_is_hub" in capabilities

    def _may_be_door_hub(self, device_id: str) -> bool:
        """Return True if a websocket device update may set a door's hub.

        Protect cameras bound to a door (G6 Entry, G6 Instant, ...) send
        device updates for it too. Once the devices API has listed the hubs,
        only those count.
        """
        return not self._hub_device_ids or device_id in self._hub_device_ids

    async def _async_map_hub_types(self) -> None:
        """Fetch devices and map hub types to doors."""
        try:
            devices = await self.client.get_devices()
        except ApiError:
            _LOGGER.warning(
                "Could not fetch devices for hub type mapping", exc_info=True
            )
            return

        hub_types = {
            device.id: device.type for device in devices if self._is_hub_device(device)
        }
        self._hub_device_ids = set(hub_types)

        for device in devices:
            location_id = device.location_id
            if not location_id or location_id not in self.doors:
                continue

            state = self.doors[location_id]
            if state.hub_id is not None:
                continue

            if self._is_hub_device(device):
                state.hub_type = device.type
                state.hub_id = device.id
            elif device.connected_uah_id in hub_types:
                connected_id = device.connected_uah_id
                state.hub_type = hub_types[connected_id]
                state.hub_id = connected_id

        # A hub serving more than one door (e.g. a UGT driving a gate and a
        # pedestrian door) reports the building as its location_id, so the
        # loop above can't match it to a door. Its websocket device update
        # maps it exactly (see _apply_port_settings); until that arrives, or
        # in polling mode, a sole hub must serve every hub-bound door still
        # unmapped.
        unplaced_hubs = [
            device
            for device in devices
            if self._is_hub_device(device) and device.location_id not in self.doors
        ]
        if len(hub_types) == 1 and len(unplaced_hubs) == 1:
            hub_device = unplaced_hubs[0]
            for state in self.doors.values():
                if state.hub_id is None and state.door.is_bind_hub:
                    state.hub_type = hub_device.type
                    state.hub_id = hub_device.id

        _LOGGER.debug(
            "Hub type mapping: %s",
            {k: (v.hub_type, v.hub_id) for k, v in self.doors.items()},
        )

        # Mark doors whose hub device supports face unlock, then fetch settings.
        face_capable_capabilities = {"support_face", "identity_face_unlock"}
        face_doors: list[tuple[str, str]] = []
        for device in devices:
            if not self._is_hub_device(device):
                continue
            caps = set(getattr(device, "capabilities", []))
            if caps & face_capable_capabilities and device.location_id in self.doors:
                self.doors[device.location_id].has_face_unlock = True
                face_doors.append((device.location_id, device.id))

        if face_doors:
            results = await asyncio.gather(
                *(self.client.get_device_settings(dev_id) for _, dev_id in face_doors),
                return_exceptions=True,
            )
            for (door_id, _), result in zip(face_doors, results):
                if isinstance(result, DeviceSettings):
                    self.doors[door_id].device_settings = result
                else:
                    _LOGGER.warning(
                        "Could not fetch device settings for door %s: %s",
                        door_id,
                        result,
                    )

    def _resolve_door_state(
        self,
        reported_door_id: str,
        msg: WebsocketMessage | None = None,
    ) -> DoorState | None:
        """Resolve a websocket door identifier to a tracked door state."""
        state = self.doors.get(reported_door_id)
        if state is not None:
            return state

        mapped_door_id = getattr(msg, "door_id", "")
        if not isinstance(mapped_door_id, str):
            mapped_door_id = ""
        if not mapped_door_id:
            mapped_door_id = self.client.resolve_door_id(reported_door_id)
        if mapped_door_id:
            state = self.doors.get(mapped_door_id)
            if state is not None:
                return state

        return next(
            (
                door
                for door in self.doors.values()
                if getattr(door, "hub_id", None) == reported_door_id
            ),
            None,
        )

    async def async_get_emergency_status(self) -> EmergencyStatus:
        """Fetch the current emergency status."""
        status = await self.client.get_emergency_status()
        self.evacuation = status.evacuation
        self.lockdown = status.lockdown
        return status

    async def async_set_emergency_status(
        self, *, evacuation: bool | None = None, lockdown: bool | None = None
    ) -> None:
        """Set the emergency status."""
        current = await self.client.get_emergency_status()
        new_status = EmergencyStatus(
            evacuation=evacuation if evacuation is not None else current.evacuation,
            lockdown=lockdown if lockdown is not None else current.lockdown,
        )
        await self.client.set_emergency_status(new_status)
        self.evacuation = new_status.evacuation
        self.lockdown = new_status.lockdown
        self._notify_emergency_updated()

    async def async_set_lock_rule(self, door_id: str, rule_type: str) -> None:
        """Set a door lock rule."""
        if not rule_type:
            return

        state = self.doors.get(door_id)
        interval = state.lock_rule_interval if state else 0

        try:
            door_lock_rule_type = DoorLockRuleType(rule_type)
        except ValueError:
            _LOGGER.warning(
                "Unsupported door lock rule type '%s' for door %s",
                rule_type,
                door_id,
            )
            return

        rule = DoorLockRule(type=door_lock_rule_type, interval=interval)
        await self.client.set_door_lock_rule(door_id, rule)

        if state is not None:
            state.lock_rule = rule_type
            self._notify_doors_updated()

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------

    def start_websocket(
        self,
        on_connect: Callable[[], Any] | None = None,
        on_disconnect: Callable[[], Any] | None = None,
    ) -> None:
        """Start the websocket connection with all event handlers."""
        handlers: dict[str, WsMessageHandler] = {
            "access.data.device.location_update_v2": self._handle_location_update,
            "access.data.v2.location.update": self._handle_v2_location_update,
            "access.data.location.update": self._handle_location_update_legacy,
            "access.data.v2.device.update": self._handle_v2_device_update,
            "access.logs.insights.add": self._handle_insights_add,
            "access.base.info": self._handle_base_info,
            "access.remote_view": self._handle_remote_view,
            "access.remote_view.change": self._handle_remote_view_change,
            "access.data.device.update": self._handle_device_update,
            "access.logs.add": self._handle_logs_add,
            "access.hw.door_bell": self._handle_hw_door_bell,
            "access.data.setting.update": self._handle_settings_update,
            "access.data.device.remote_unlock": self._handle_remote_unlock,
        }
        self.client.start_websocket(
            handlers,
            on_connect=on_connect,
            on_disconnect=on_disconnect,
        )

    async def async_update_user_status(self, user_id: str, *, enabled: bool) -> None:
        """Enable or disable a user."""
        await self.client.update_user_status(user_id, enabled=enabled)

    async def async_update_user_pin(self, user_id: str, pin: str | None) -> None:
        """Update or remove a user's PIN."""
        await self.client.update_user_pin(user_id, pin)

    async def async_open_door(self, door_id: str) -> None:
        """Send open command to a UGT gate/garage door."""
        await self.client.unlock_door(door_id, control_cmd="open")

    async def async_close_door(self, door_id: str) -> None:
        """Send close command to a UGT gate/garage door."""
        await self.client.unlock_door(door_id, control_cmd="close")

    async def async_stop_door(self, door_id: str) -> None:
        """Send stop command to a UGT gate/garage door."""
        await self.client.unlock_door(door_id, control_cmd="stop")

    async def async_open_door_direction(self, door_id: str, direction: str) -> None:
        """Trigger one gate motor on a double-driveway UGT hub.

        Only valid for a UA Hub Gate with double-driveway mode enabled
        (Access API reference 7.9): the door_id is shared by both gates,
        and entry_method=in/out selects which motor fires — not
        control_cmd, which only carries open/close/stop for three-button
        mode. (Confirmed against a live double-driveway hub: control_cmd=out
        silently fires the same relay as control_cmd=in/entry_method=in;
        entry_method=out is what actually reaches the exit relay.)
        """
        if direction not in (GATE_DIRECTION_IN, GATE_DIRECTION_OUT):
            _LOGGER.warning(
                "Unsupported gate direction '%s' for door %s (expected '%s' or '%s')",
                direction,
                door_id,
                GATE_DIRECTION_IN,
                GATE_DIRECTION_OUT,
            )
            return
        await self.client.unlock_door(door_id, entry_method=direction)

    async def async_set_face_unlock(self, door_id: str, *, enabled: bool) -> None:
        """Enable or disable face unlock on a device."""
        state = self.doors[door_id]
        value = "yes" if enabled else "no"
        await self.client.put_device_settings(
            state.hub_id,
            {"face": {"enabled": value}},
        )
        if state.device_settings is not None:
            updated_face = state.device_settings.access_methods.face.model_copy(
                update={"enabled": value}
            )
            updated_methods = state.device_settings.access_methods.model_copy(
                update={"face": updated_face}
            )
            state.device_settings = state.device_settings.model_copy(
                update={"access_methods": updated_methods}
            )
        self._notify_doors_updated()

    async def async_refresh_device_settings(self) -> None:
        """Re-fetch device settings for all face-capable doors."""
        face_doors = [
            (door_id, state.hub_id)
            for door_id, state in self.doors.items()
            if state.has_face_unlock and state.hub_id
        ]
        if not face_doors:
            return
        results = await asyncio.gather(
            *(self.client.get_device_settings(hub_id) for _, hub_id in face_doors),
            return_exceptions=True,
        )
        for (door_id, _), result in zip(face_doors, results):
            if isinstance(result, DeviceSettings):
                self.doors[door_id].device_settings = result

    async def async_close(self) -> None:
        """Close the API client (stops websocket)."""
        await self.client.close()

    # ------------------------------------------------------------------
    # WebSocket helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _apply_lock_dps(
        state: DoorState, *, dps: DoorPositionStatus, lock: str
    ) -> None:
        """Apply lock relay and door position updates to a door state."""
        updates: dict[str, DoorPositionStatus | DoorLockRelayStatus] = {
            "door_position_status": dps,
        }
        if lock == "locked":
            updates["door_lock_relay_status"] = DoorLockRelayStatus.LOCK
        elif lock == "unlocked":
            updates["door_lock_relay_status"] = DoorLockRelayStatus.UNLOCK
        state.door = state.door.with_updates(**updates)

    # ------------------------------------------------------------------
    # WebSocket handlers
    # ------------------------------------------------------------------

    async def _handle_location_update(self, msg: WebsocketMessage) -> None:
        """Handle location_update_v2 messages."""
        update: LocationUpdateV2 = msg  # type: ignore[assignment]
        door_id = update.data.id

        state = self.doors.get(door_id)
        if state is None:
            return

        # Update door with fields from the websocket
        ws_state = update.data.state
        if ws_state is not None:
            self._apply_lock_dps(state, dps=ws_state.dps, lock=ws_state.lock)

            state.lock_rule = ""
            state.lock_rule_ended_time = 0
            if ws_state.remain_lock is not None:
                state.lock_rule = ws_state.remain_lock.type.value
                state.lock_rule_ended_time = ws_state.remain_lock.until
            elif ws_state.remain_unlock is not None:
                state.lock_rule = ws_state.remain_unlock.type.value
                state.lock_rule_ended_time = ws_state.remain_unlock.until

        # Handle thumbnail
        if update.data.thumbnail is not None:
            thumb_url = update.data.thumbnail.url
            try:
                state.thumbnail = await self.client.get_thumbnail(thumb_url)
                state.thumbnail_last_updated = datetime.fromtimestamp(
                    update.data.thumbnail.door_thumbnail_last_update, tz=UTC
                )
            except (ApiError, TimeoutError):
                _LOGGER.debug("Failed to fetch thumbnail for door %s", door_id)

        _LOGGER.info(
            "Location update V2 door %s (%s): locked=%s dps=%s rule=%s",
            state.name,
            state.id,
            state.door_lock_relay_status,
            state.door_position_status,
            state.lock_rule,
        )
        self._notify_doors_updated()

    async def _handle_remote_view(self, msg: WebsocketMessage) -> None:
        """Handle remote_view (doorbell press start) messages."""
        update: RemoteView = msg  # type: ignore[assignment]
        door_name = update.data.door_name
        normalized = _normalize_name(door_name)

        state = next(
            (s for s in self.doors.values() if _normalize_name(s.name) == normalized),
            None,
        )
        if state is None:
            _LOGGER.warning("Could not find door with name '%s'", door_name)
            return

        state.doorbell_request_id = update.data.request_id
        event_attributes: dict[str, object] = {
            "door_name": state.name,
            "door_id": state.id,
            "type": DOORBELL_START_EVENT,
        }
        if update.data.device_type in INTERCOM_HUB_TYPES and update.data.door_guard_ids:
            event_attributes["guard_ids"] = update.data.door_guard_ids
        if update.data.device_type in INTERCOM_HUB_TYPES and update.data.room_id:
            event_attributes["room_id"] = update.data.room_id
        _LOGGER.info(
            "Doorbell press on %s request id %s",
            door_name,
            update.data.request_id,
        )
        self._notify_doors_updated()
        state.trigger_event("doorbell_press", event_attributes)

    async def _handle_remote_view_change(self, msg: WebsocketMessage) -> None:
        """Handle remote_view.change (doorbell press stop) messages."""
        update: RemoteViewChange = msg  # type: ignore[assignment]
        request_id = update.data.remote_call_request_id

        state = next(
            (s for s in self.doors.values() if s.doorbell_request_id == request_id),
            None,
        )
        if state is None:
            return

        state.doorbell_request_id = None
        event_attributes = {
            "door_name": state.name,
            "door_id": state.id,
            "type": DOORBELL_STOP_EVENT,
        }
        _LOGGER.info("Doorbell press stopped on %s", state.name)
        self._notify_doors_updated()
        state.trigger_event("doorbell_press", event_attributes)

    async def _handle_device_update(self, msg: WebsocketMessage) -> None:
        """Handle device update messages."""
        update: DeviceUpdate = msg  # type: ignore[assignment]
        device_id = update.data.unique_id
        device_type = update.data.device_type
        door_id = update.data.door.unique_id if update.data.door else None

        updated = self._apply_port_settings(device_id, device_type, update.data)

        if door_id and door_id in self.doors:
            state = self.doors[door_id]
            if state.hub_id is None and self._may_be_door_hub(device_id):
                state.hub_type = device_type
                state.hub_id = device_id
                _LOGGER.debug(
                    "Door %s (%s) associated with hub %s (%s)",
                    state.name,
                    state.id,
                    device_type,
                    device_id,
                )
                updated = True

        if updated:
            self._notify_doors_updated()

    def _apply_port_settings(
        self, device_id: str, device_type: str, data: Any
    ) -> bool:
        """Map doors to a hub from the port settings in its device update.

        A hub's ``access.data.device.update`` lists, per output port, the door
        wired to it (``extensions`` entries named ``port_setting``). This is
        the only place the Access API ties a door to a hub that reports the
        building as its location, such as a UGT serving a gate and a door.
        Returns True if a door's hub changed.
        """
        extensions = getattr(data, "extensions", None)
        if not isinstance(extensions, list):
            return False

        updated = False
        for extension in extensions:
            if (
                not isinstance(extension, dict)
                or extension.get("extension_name") != "port_setting"
                or extension.get("target_type") != "door"
            ):
                continue
            state = self.doors.get(extension.get("target_value", ""))
            if state is None or (state.hub_id, state.hub_type) == (
                device_id,
                device_type,
            ):
                continue
            state.hub_id = device_id
            state.hub_type = device_type
            _LOGGER.debug(
                "Door %s (%s) wired to %s of hub %s (%s)",
                state.name,
                state.id,
                extension.get("source_id"),
                device_type,
                device_id,
            )
            updated = True
        return updated

    async def _handle_logs_add(self, msg: WebsocketMessage) -> None:
        """Handle access log messages.

        Fires access events as a fallback for hubs that send ``logs.add``
        but not ``insights.add``.
        """
        update: LogAdd = msg  # type: ignore[assignment]
        source = update.data.source

        door_target = next((t for t in source.target if t.type == "door"), None)
        if door_target is None:
            return

        _LOGGER.debug(
            "Log add for door %s: %s by %s (%s)",
            door_target.id,
            source.event.result,
            source.actor.display_name,
            source.authentication.credential_provider,
        )

        # Fire access events from logs.add as fallback — but skip if
        # insights.add already fired for this door recently.
        resolved_door_id = getattr(msg, "door_id", "")
        if not isinstance(resolved_door_id, str):
            resolved_door_id = ""
        if not resolved_door_id:
            resolved_door_id = self.client.resolve_door_id(door_target.id)
        last_insight = self._last_insight_time.get(
            resolved_door_id or door_target.id, 0.0
        )
        if time.monotonic() - last_insight < 5.0:
            return

        device_config = source.device_config
        if device_config is None:
            return

        state = self._resolve_door_state(door_target.id, msg)
        if state is None:
            _LOGGER.warning(
                "Could not find door for log event with door id %s",
                door_target.id,
            )
            return

        access_type = device_config.display_name.lower()
        if access_type == "entry":
            event_type = ACCESS_ENTRY_EVENT
        elif access_type == "exit":
            event_type = ACCESS_EXIT_EVENT
        else:
            event_type = ACCESS_GENERIC_EVENT

        event_attributes = {
            "door_name": state.name,
            "door_id": state.id,
            "actor": source.actor.display_name,
            "authentication": source.authentication.credential_provider,
            "type": event_type,
            "result": source.event.result,
        }
        state.trigger_event("access", event_attributes)

    async def _handle_hw_door_bell(self, msg: WebsocketMessage) -> None:
        """Handle hardware doorbell press messages."""
        update: HwDoorbell = msg  # type: ignore[assignment]
        door_id = update.data.door_id
        door_name = update.data.door_name

        state = self.doors.get(door_id)
        if state is None:
            return

        state.doorbell_request_id = update.data.request_id
        event_attributes = {
            "door_name": state.name,
            "door_id": state.id,
            "type": DOORBELL_START_EVENT,
        }
        _LOGGER.info("Hardware doorbell press on %s (%s)", door_name, door_id)
        self._notify_doors_updated()
        state.trigger_event("doorbell_press", event_attributes)

        # Schedule automatic stop after 2 seconds
        captured_request_id = update.data.request_id

        async def _auto_stop() -> None:
            await asyncio.sleep(2)
            if state.doorbell_request_id != captured_request_id:
                return
            state.doorbell_request_id = None
            stop_attrs = {
                "door_name": state.name,
                "door_id": state.id,
                "type": DOORBELL_STOP_EVENT,
            }
            self._notify_doors_updated()
            state.trigger_event("doorbell_press", stop_attrs)

        if self.create_task:
            self.create_task(_auto_stop())
        else:
            _LOGGER.warning("Cannot schedule doorbell auto-stop: create_task not set")

    async def _handle_insights_add(self, msg: WebsocketMessage) -> None:
        """Handle insights add (access entry/exit) events."""
        update: InsightsAdd = msg  # type: ignore[assignment]
        door_entries = update.data.metadata.door
        if not door_entries:
            _LOGGER.debug("Ignoring insights event without door metadata: %s", update)
            return
        reported_door_id = door_entries[0].id
        state = self._resolve_door_state(reported_door_id, msg)
        if state is None:
            _LOGGER.warning(
                "Could not find door for insights event with door id %s",
                reported_door_id,
            )
            return

        canonical_door_id = state.id

        direction_entries = update.data.metadata.opened_direction
        direction = (
            direction_entries[0].display_name.lower() if direction_entries else ""
        )
        if direction == "entry":
            event_type = ACCESS_ENTRY_EVENT
        elif direction == "exit":
            event_type = ACCESS_EXIT_EVENT
        else:
            event_type = ACCESS_GENERIC_EVENT

        method_entries = update.data.metadata.opened_method
        method = method_entries[0].display_name if method_entries else ""

        event_attributes: dict[str, object] = {
            "door_name": state.name,
            "door_id": state.id,
            "actor": update.data.metadata.actor.display_name,
            "authentication": update.data.metadata.authentication.display_name,
            "type": event_type,
            "method": method,
            "result": update.data.result,
        }
        # G6 Entry readers leave reader_capture empty and name the reader that
        # processed the event under camera instead.
        reader_entries = (
            update.data.metadata.reader_capture or update.data.metadata.camera
        )
        if reader_entries:
            event_attributes["reader_id"] = reader_entries[0].id
            event_attributes["reader_name"] = reader_entries[0].display_name
        _LOGGER.info(
            "Insight: %s on %s (%s) by %s via %s: %s",
            update.data.event_type,
            state.name,
            state.id,
            update.data.metadata.actor.display_name,
            update.data.metadata.authentication.display_name,
            update.data.result,
        )
        self._last_insight_time[canonical_door_id] = time.monotonic()
        state.trigger_event("access", event_attributes)

    async def _handle_v2_location_update(self, msg: WebsocketMessage) -> None:
        """Handle V2 location update messages."""
        update: V2LocationUpdate = msg  # type: ignore[assignment]
        door_id = update.data.id

        state = self.doors.get(door_id)
        if state is None:
            return

        ws_state = update.data.state
        if ws_state is not None:
            self._apply_lock_dps(state, dps=ws_state.dps, lock=ws_state.lock)

            # Lock rules
            state.lock_rule = ""
            state.lock_rule_ended_time = 0
            if ws_state.remain_lock is not None:
                state.lock_rule = ws_state.remain_lock.type.value
                state.lock_rule_ended_time = ws_state.remain_lock.until
            elif ws_state.remain_unlock is not None:
                state.lock_rule = ws_state.remain_unlock.type.value
                state.lock_rule_ended_time = ws_state.remain_unlock.until

        # Handle thumbnail
        if update.data.thumbnail is not None:
            thumb_url = update.data.thumbnail.url
            try:
                state.thumbnail = await self.client.get_thumbnail(thumb_url)
                state.thumbnail_last_updated = datetime.fromtimestamp(
                    update.data.thumbnail.door_thumbnail_last_update, tz=UTC
                )
            except (ApiError, TimeoutError):
                _LOGGER.debug("Failed to fetch thumbnail for door %s", door_id)

        _LOGGER.info(
            "V2 location update door %s (%s): locked=%s dps=%s rule=%s",
            state.name,
            state.id,
            state.door_lock_relay_status,
            state.door_position_status,
            state.lock_rule,
        )
        self._notify_doors_updated()

    async def _handle_v2_device_update(self, msg: WebsocketMessage) -> None:
        """Handle V2 device update messages."""
        update: V2DeviceUpdate = msg  # type: ignore[assignment]
        device_id = update.data.id
        device_type = update.data.device_type

        updated = False
        for loc_state in update.data.location_states:
            door_id = loc_state.location_id
            state = self.doors.get(door_id)
            if state is None:
                continue

            if state.hub_id is None and self._may_be_door_hub(device_id):
                state.hub_type = device_type
                state.hub_id = device_id

            self._apply_lock_dps(state, dps=loc_state.dps, lock=loc_state.lock)

            # Lock rules
            state.lock_rule = ""
            state.lock_rule_ended_time = 0
            if loc_state.remain_lock is not None:
                state.lock_rule = loc_state.remain_lock.type.value
                state.lock_rule_ended_time = loc_state.remain_lock.until
            elif loc_state.remain_unlock is not None:
                state.lock_rule = loc_state.remain_unlock.type.value
                state.lock_rule_ended_time = loc_state.remain_unlock.until

            updated = True

        _LOGGER.debug(
            "V2 device update %s (%s): online=%s firmware=%s",
            update.data.alias or update.data.name,
            device_id,
            update.data.online,
            update.data.firmware,
        )
        if updated:
            self._notify_doors_updated()

    async def _handle_location_update_legacy(self, msg: WebsocketMessage) -> None:
        """Handle legacy (V1) location update messages."""
        update: LocationUpdateLegacy = msg  # type: ignore[assignment]
        door_id = update.data.unique_id

        state = self.doors.get(door_id)
        if state is None:
            return

        updated = False
        extras = update.data.extras
        if extras is not None:
            thumb_url = extras.get("door_thumbnail")
            thumb_ts = extras.get("door_thumbnail_last_update")
            if thumb_url and isinstance(thumb_url, str):
                try:
                    state.thumbnail = await self.client.get_thumbnail(thumb_url)
                    if thumb_ts is not None:
                        state.thumbnail_last_updated = datetime.fromtimestamp(
                            int(thumb_ts), tz=UTC
                        )
                    updated = True
                except (ApiError, TimeoutError, ValueError):
                    _LOGGER.debug("Failed to fetch thumbnail for door %s", door_id)

        _LOGGER.debug(
            "Legacy location update door %s (%s)",
            state.name,
            state.id,
        )
        if updated:
            self._notify_doors_updated()

    async def _handle_base_info(self, msg: WebsocketMessage) -> None:
        """Handle base info (log counter) messages."""
        update: BaseInfo = msg  # type: ignore[assignment]
        _LOGGER.debug("Base info: top_log_count=%s", update.data.top_log_count)

    async def _handle_settings_update(self, msg: WebsocketMessage) -> None:
        """Handle settings update (evacuation/lockdown) messages."""
        update: SettingUpdate = msg  # type: ignore[assignment]
        self.evacuation = update.data.evacuation
        self.lockdown = update.data.lockdown
        _LOGGER.info(
            "Settings updated: evacuation=%s lockdown=%s",
            self.evacuation,
            self.lockdown,
        )
        self._notify_emergency_updated()

    async def _handle_remote_unlock(self, msg: WebsocketMessage) -> None:
        """Handle remote door unlock messages."""
        update: RemoteUnlock = msg  # type: ignore[assignment]
        door_id = update.data.unique_id

        state = self.doors.get(door_id)
        if state is None:
            return

        state.door = state.door.with_updates(
            door_lock_relay_status=DoorLockRelayStatus.UNLOCK
        )
        _LOGGER.info("Remote unlock on %s (%s)", state.name, state.id)
        self._notify_doors_updated()
