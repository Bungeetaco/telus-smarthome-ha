"""Media Source: browse and play TELUS SmartHome+ recorded clips.

Appears in Home Assistant's Media browser as "TELUS SmartHome+" ->
camera -> recent clips. Playback uses the clip's own HLS URL from TELUS, so no
bridge and no extra camera slot is needed.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .entity import device_name_of, is_camera

_LOGGER = logging.getLogger(__name__)

MAX_CLIPS = 50
HLS_MIME = "application/x-mpegURL"


async def async_get_media_source(hass: HomeAssistant) -> "TelusMediaSource":
    return TelusMediaSource(hass)


# -- tolerant field readers (clip response shape is not yet confirmed live) --
def _clip_id(c: dict) -> str | None:
    for k in ("clipId", "id", "clip_id", "eventId", "recordingId"):
        if c.get(k):
            return str(c[k])
    return None


def _clip_time(c: dict) -> datetime | None:
    for k in ("startTime", "startTimestamp", "timestamp", "createdAt",
              "eventTime", "time"):
        v = c.get(k)
        if not v:
            continue
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v / 1000 if v > 1e12 else v, tz=timezone.utc)
        try:
            t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            # No offset = UTC: a naive value raises on every comparison with
            # the aware datetimes used by the sort, newest-pick and keep_days.
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _clip_event(c: dict) -> str:
    """Detection label(s). Real responses carry keywords: ["PERSON","MOTION"]."""
    kw = c.get("keywords")
    if isinstance(kw, list) and kw:
        return " + ".join(str(k).replace("_", " ").title() for k in kw)
    for k in ("eventName", "eventType", "type", "label", "detectionType", "category"):
        if c.get(k):
            return str(c[k]).replace("_", " ").title()
    return "Clip"


def _dur(c: dict) -> str:
    d = c.get("duration")
    return f" ({int(d)}s)" if isinstance(d, (int, float)) and d else ""


def _clip_thumb(c: dict) -> str | None:
    for k in ("thumbnailUrl", "thumbnail", "thumbnailURL", "imageUrl"):
        v = c.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
        if isinstance(v, dict):
            for vv in v.values():
                if isinstance(vv, str) and vv.startswith("http"):
                    return vv
    return None


def _clip_device(c: dict) -> str | None:
    for k in ("deviceId", "device_id", "assetId", "cameraId"):
        if c.get(k):
            return str(c[k])
    return None


class TelusMediaSource(MediaSource):
    """Browse TELUS recorded clips."""

    name = "TELUS SmartHome+"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    def _store(self) -> dict[str, Any]:
        entries = self.hass.data.get(DOMAIN) or {}
        for store in entries.values():
            if isinstance(store, dict) and "api" in store:
                return store
        raise BrowseError("TELUS SmartHome+ is not set up")

    def _cameras(self, store: dict) -> dict[str, str]:
        out = {}
        for dev_id, dev in store["coordinator"].data.items():
            if is_camera(dev):
                out[dev_id] = device_name_of(dev)
        return out

    # ------------------------------------------------------------------ #
    # Identifier scheme:
    #   ""                       root (cameras)
    #   "<dev>"                  camera -> two folders
    #   "<dev>|cloud"            clips, played by streaming from TELUS
    #   "<dev>|dl"               clips, saved as MP4 in /media and played from there
    #   "<dev>/<clip>"           a streamed clip
    #   "dl/<dev>/<clip>"        a saved/downloadable clip
    # ------------------------------------------------------------------ #
    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        store = self._store()
        ident = item.identifier or ""

        if ident.startswith("dl/"):
            try:
                _, dev_id, clip_id = ident.split("/", 2)
            except ValueError as err:
                raise Unresolvable("Bad clip id") from err
            from datetime import timedelta
            from homeassistant.components.http.auth import async_sign_path

            path = f"/api/telus_smarthome_plus/clip/{dev_id}/{clip_id}.mp4"
            signed = async_sign_path(self.hass, path, timedelta(hours=2))
            return PlayMedia(signed, "video/mp4")

        if "/" not in ident:
            raise Unresolvable("Select a specific clip")
        clip_id = ident.split("/", 1)[1]
        # Free text from any logged-in user, formatted into the TELUS API path
        # with the owner's token: "../" would reach other GET paths, "?"/"#"
        # would cut off the query.
        if not clip_id or any(ch in clip_id for ch in "/?#\\"):
            raise Unresolvable("Bad clip id")
        try:
            url = await store["api"].async_get_clip_stream_url(clip_id)
        except Exception as err:  # noqa: BLE001
            raise Unresolvable(f"Could not get clip stream: {err}") from err
        if not url:
            raise Unresolvable("TELUS returned no stream URL for this clip")
        return PlayMedia(url, HLS_MIME)

    def _folder(self, ident: str, title: str, children=None) -> BrowseMediaSource:
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=ident or None,
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=title,
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.DIRECTORY,
        )

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        store = self._store()
        cameras = self._cameras(store)
        ident = item.identifier or ""

        if not ident:  # root: list cameras
            return self._folder(
                "", self.name,
                [self._folder(d, n) for d, n in cameras.items()],
            )

        mode = None
        dev_id = ident
        if "|" in ident:
            dev_id, mode = ident.split("|", 1)
        if dev_id not in cameras:
            raise BrowseError(f"Unknown camera: {dev_id}")

        if mode is None:  # camera: pick how to play
            return self._folder(
                dev_id, cameras[dev_id],
                [
                    self._folder(f"{dev_id}|cloud", "Play from cloud (stream)"),
                    self._folder(
                        f"{dev_id}|dl",
                        "Play & download (saves MP4 to HA media)",
                    ),
                ],
            )

        try:
            clips, _ = await store["api"].async_get_clips(dev_id, MAX_CLIPS)
        except Exception as err:  # noqa: BLE001
            raise BrowseError(f"Could not list clips: {err}") from err

        rows = []
        for c in clips:
            # If TELUS ignored the deviceId filter, drop other cameras' clips.
            cd = _clip_device(c)
            if cd and cd != dev_id:
                continue
            cid = _clip_id(c)
            if not cid:
                continue
            rows.append((_clip_time(c), c, cid))
        rows.sort(key=lambda r: r[0] or datetime.min.replace(tzinfo=timezone.utc),
                  reverse=True)

        download = mode == "dl"
        children = []
        for t, c, cid in rows:
            when = (
                dt_util.as_local(t).strftime("%b %d, %I:%M:%S %p")
                if t else "Unknown time"
            )
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"dl/{dev_id}/{cid}" if download else f"{dev_id}/{cid}",
                    media_class=MediaClass.VIDEO,
                    media_content_type="video/mp4" if download else HLS_MIME,
                    title=f"{when} - {_clip_event(c)}{_dur(c)}",
                    can_play=True,
                    can_expand=False,
                    thumbnail=_clip_thumb(c),
                )
            )
        title = "Play & download" if download else "Play from cloud"
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=ident,
            media_class=MediaClass.DIRECTORY,
            media_content_type="",
            title=f"{cameras[dev_id]} - {title}",
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.VIDEO,
        )
