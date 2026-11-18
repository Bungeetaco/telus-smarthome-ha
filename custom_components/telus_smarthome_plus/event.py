"""Doorbell button-press event for TELUS cameras.

The /chime OCF resource (rt ``aws.r.kvs.video_event``, ``ve.vet`` == "chime") is
the camera's button-press channel: each press carries a new ``ve.vei`` event id.
We fire an HA event whenever a new vei appears, so automations can react to a
real ring -- distinct from /pirSensor (motion) and /aiSensor (AI classification),
all three of which share ``ve.vii`` (the video-interval id) so they correlate to
the same clip.

Note: /chime is polled via the coordinator (not pushed), so the ring lands within
one poll interval of the physical press -- the authoritative "they rang" signal,
not the fastest one (local Frigate motion is sub-second).
"""
from __future__ import annotations

import logging
import time

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import TelusEntity, get_resource, resources_of

_LOGGER = logging.getLogger(__name__)

# A press older than this is not fired as a ring. Six poll intervals (30 s),
# not the 60 s motion window: at two intervals one failed poll, or the clock
# offset between this host and the cloud timestamp, silently dropped a real
# ring. Still far short of the outage this exists for.
RING_MAX_AGE_SECONDS = 180


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities: list[EventEntity] = []
    for dev_id, dev in coordinator.data.items():
        if "/chime" in {r.get("href") for r in resources_of(dev)}:
            entities.append(TelusDoorbellPress(coordinator, dev_id))
    async_add_entities(entities)


class TelusDoorbellPress(TelusEntity, EventEntity):
    """Fires 'ring' when the /chime resource reports a new press event id."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring"]
    _attr_translation_key = "doorbell_press"

    def __init__(self, coordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_doorbell_press"
        self._last_vei: str | None = None

    def _chime_vei(self) -> str | None:
        res = get_resource(self.device, "/chime") or {}
        return (res.get("ve") or {}).get("vei")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Baseline the current event id so a restored/last press on startup does
        # not fire a spurious ring.
        self._last_vei = self._chime_vei()

    @callback
    def _handle_coordinator_update(self) -> None:
        res = get_resource(self.device, "/chime") or {}
        vei = (res.get("ve") or {}).get("vei")
        if vei and vei != self._last_vei:
            # A new ve.vei is a fresh chime event; value:true is the active press.
            # The backend cache keeps value:true after the event, so the first
            # poll after a cloud/WAN outage would ring for a visitor who left.
            # A resource without a timestamp rings as before, and so does one
            # whose timestamp is not epoch milliseconds (the unit was never
            # captured; epoch seconds would read as 50 years old).
            ts = res.get("timestamp")
            stale = (
                isinstance(ts, (int, float)) and ts > 1e12
                and time.time() * 1000 - ts > RING_MAX_AGE_SECONDS * 1000
            )
            if stale:
                _LOGGER.warning(
                    "%s: doorbell press %s is %.0f s old; not fired as a ring",
                    self._device_id, vei, time.time() - ts / 1000,
                )
            elif res.get("value") is True:
                self._trigger_event(
                    "ring",
                    {
                        "event_id": vei,
                        "video_interval_id": (res.get("ve") or {}).get("vii"),
                    },
                )
            # Advance the baseline either way so we never fire late on a stale id.
            self._last_vei = vei
        super()._handle_coordinator_update()
