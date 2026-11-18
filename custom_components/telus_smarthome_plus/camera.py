"""Camera platform for TELUS SmartHome+.

Live view uses the KVS-WebRTC -> RTSP bridge (see gst_bridge/). The camera
entity asks the bridge to start a viewer session for this device and hands HA
the returned RTSP URL; HA's `stream` component takes it from there (and the
HomeKit Bridge can then expose it to Apple Home).

If no bridge is configured, the entity still appears but live streaming is
disabled; a still is served only when the API gives the device a thumbnail URL.
"""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import TelusEntity, is_camera, is_online

_LOGGER = logging.getLogger(__name__)

# Seconds between two /start posts the integration makes on its own. Longer than
# the bridge's RESTART_BACKOFF_SEC (120): the bridge measures its backoff from
# the session it last spawned, so a re-post at exactly 120 s can still land
# inside it and be answered backoff:true.
REKICK_INTERVAL = 300
# Once the bridge reports gave_up its watchdog has stopped dialling, so waiting
# the full interval only keeps the stream dark after the fault has cleared (a
# MediaMTX outage of a minute cost ~5 min). The bridge takes one /start per
# RESTART_BACKOFF_SEC then; one health poll (30 s) on top, for the reason above.
GAVE_UP_REKICK_INTERVAL = 150


def _should_rekick(reachable, online: bool, sess: dict | None, since_start: float) -> bool:
    """The whole keep-open decision (see TelusCamera._keep_session_open);
    since_start = seconds since the last /start from any caller."""
    gave_up = bool(sess and sess.get("gave_up"))
    return bool(
        reachable and online
        and not (sess and sess.get("healthy"))
        and since_start >= (GAVE_UP_REKICK_INTERVAL if gave_up else REKICK_INTERVAL)
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    store = hass.data[DOMAIN][entry.entry_id]
    coordinator = store["coordinator"]
    bridge_url = store.get("bridge_url")
    bridge_token = store.get("bridge_token") or ""

    entities = []
    for dev_id, dev in coordinator.data.items():
        if is_camera(dev):
            entities.append(TelusCamera(
                coordinator, dev_id, bridge_url, bridge_token, store.get("bridge_health")
            ))
    _LOGGER.debug("Set up %d TELUS camera(s)", len(entities))
    async_add_entities(entities)


class TelusCamera(TelusEntity, Camera):
    """A TELUS / linked camera exposed via the KVS bridge."""

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, coordinator, device_id: str, bridge_url: str | None,
                 bridge_token: str = "", bridge_health=None) -> None:
        TelusEntity.__init__(self, coordinator, device_id)
        Camera.__init__(self)
        self._bridge_url = bridge_url
        self._bridge_token = bridge_token
        self._bridge_health = bridge_health
        self._attr_unique_id = f"{device_id}_camera"
        self._rtsp_url: str | None = None
        self._last_start = float("-inf")  # time.monotonic() of the last /start
        if not bridge_url:
            # Without a bridge stream_source() is always None; do not offer a
            # live view that can only fail.
            self._attr_supported_features = CameraEntityFeature(0)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._bridge_health:
            self.async_on_remove(
                self._bridge_health.async_add_listener(self._keep_session_open)
            )

    @callback
    def _keep_session_open(self) -> None:
        """Re-post /start when the bridge has no healthy session for this camera.

        Why: stream_source() was the only caller of /start and Home Assistant
        calls it only when someone opens the camera. Frigate, the 24/7 consumer,
        reads MediaMTX directly and never does, so after the bridge gave up
        (its stored AWS credentials expire in minutes) or was restarted the
        feed stayed dark until a person opened the camera. This runs on every
        bridge-health poll (30 s).

        Every enabled camera entity counts as wanted, opened before or not: a
        host reboot or power cut brings Home Assistant and the bridge up
        together with no session and no memory of one, and requiring either
        left the doorbell dark until someone opened it. Disabling the entity
        opts out (no listener is registered for it).
        Only while TELUS reports the camera online (a powered-off doorbell
        would otherwise cost a cloud call per interval, forever). At most one
        /start per REKICK_INTERVAL (GAVE_UP_REKICK_INTERVAL once the bridge
        has given up), counted from ANY start including a person opening the
        camera; within that the bridge's own watchdog retries with the
        credentials the last /start delivered.
        """
        if not _should_rekick(
            (self._bridge_health.data or {}).get("_reachable"),
            is_online(self.device),
            self._bridge_health.session(self._device_id),
            time.monotonic() - self._last_start,
        ):
            return
        _LOGGER.info("%s: bridge has no healthy session; re-opening it", self._device_id)
        self.hass.async_create_background_task(
            self.stream_source(), f"telus_smarthome_plus_rekick_{self._device_id}"
        )

    @property
    def name(self) -> str | None:
        return None  # use device name (has_entity_name)

    async def stream_source(self) -> str | None:
        """Fetch a fresh live-stream config from TELUS and hand it to the bridge.

        The bridge does the AWS KVS WebRTC viewer handshake and returns an RTSP
        URL that HA's stream component plays. The integration owns auth, so the
        bridge needs no TELUS credentials — just this per-session config (whose
        AWS creds expire in minutes).
        """
        if not self._bridge_url:
            _LOGGER.debug("No bridge configured; live stream unavailable")
            return None

        # Stamped before the first await: the call can take 45 s and the
        # health listener fires every 30 s.
        self._last_start = time.monotonic()
        api = self.coordinator.api
        try:
            live_config = await api.async_get_live_config(self._device_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("%s: could not get live config from TELUS: %s",
                          self._device_id, err)
            # The bridge may still be publishing: its read URL is a fixed
            # per-device path, so the last one stays valid (None before the
            # first successful start, as before).
            return self._rtsp_url

        session = async_get_clientsession(self.hass)
        url = f"{self._bridge_url.rstrip('/')}/session/{self._device_id}/start"
        try:
            # The bridge itself waits up to 12 s for the video pad; 45 s covers a
            # slow KVS handshake plus the request round trip.
            async with asyncio.timeout(45):
                async with session.post(
                    url,
                    json={"deviceId": self._device_id, "liveConfig": live_config},
                    headers={"X-Bridge-Token": self._bridge_token} if self._bridge_token else None,
                ) as resp:
                    if resp.status == 401:
                        _LOGGER.error(
                            "%s: bridge %s rejected the token (HTTP 401): set the same "
                            "value in the integration's 'bridge token' option and the "
                            "bridge's BRIDGE_TOKEN",
                            self._device_id, self._bridge_url,
                        )
                        return None
                    if resp.status != 200:
                        _LOGGER.error(
                            "%s: bridge %s refused the session: HTTP %s %s",
                            self._device_id, self._bridge_url, resp.status,
                            (await resp.text())[:200],
                        )
                        return None
                    data = await resp.json()
                    if data.get("started") is False:
                        # The bridge answered with the URL anyway so HA can keep
                        # retrying the RTSP source; nothing is published yet.
                        _LOGGER.warning(
                            "%s: bridge %s accepted the session but video has not "
                            "started yet (reused=%s); the stream may be dark for a "
                            "few seconds",
                            self._device_id, self._bridge_url, data.get("reused"),
                        )
                    self._rtsp_url = data.get("rtsp_url")
                    return self._rtsp_url
        except (aiohttp.ClientError, TimeoutError) as err:
            if isinstance(err, aiohttp.ClientConnectorError):
                # Nothing was listening yet (host reboot, bridge recreate):
                # try again on the next health poll that reaches the bridge,
                # not REKICK_INTERVAL later. Not for a timeout: a bridge that
                # answers /health but hangs /start would cost a cloud call
                # per poll.
                self._last_start = float("-inf")
            _LOGGER.error("%s: bridge %s unreachable: %s",
                          self._device_id, self._bridge_url, err)
            return None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Still image: the device's thumbnail URL when the API offers one, else a
        frame from the go2rtc on this host, which already relays this camera's
        stream. Returning None here made camera_proxy answer 500 on every
        dashboard load (card poster, more-info preview, notification images)."""
        dev = self.device
        thumb = (
            dev.get("thumbnailUrl")
            or dev.get("snapshotUrl")
            or (dev.get("camera") or {}).get("thumbnailUrl")
        )
        session = async_get_clientsession(self.hass)
        if thumb:
            try:
                async with asyncio.timeout(15):
                    async with session.get(thumb) as resp:
                        if resp.status == 200:
                            return await resp.read()
            except (aiohttp.ClientError, TimeoutError):
                pass
        return await self._go2rtc_frame(session)

    async def _go2rtc_frame(self, session: aiohttp.ClientSession) -> bytes | None:
        """One JPEG frame from the go2rtc listening on loopback 1984, or None if
        it cannot. This needs a go2rtc stream NAMED AFTER THIS ENTITY ID (in
        this deployment go2rtc.yaml defines it, and 1984 belongs to the WebRTC
        custom integration's go2rtc, not HA core's: see docs/BACKLOG.md,
        "Operational notes"). Without one there is no still."""
        if not self.entity_id:
            return None
        url = f"http://127.0.0.1:1984/api/frame.jpeg?src={self.entity_id}"
        try:
            async with asyncio.timeout(8):
                async with session.get(url) as resp:
                    if resp.status == 200:
                        return await resp.read()
        except (aiohttp.ClientError, TimeoutError):
            pass
        return None
