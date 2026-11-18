"""Save TELUS recorded clips to Home Assistant's media folder as MP4.

Used by: the `telus_smarthome_plus.download_clip` service, the optional auto-save
(options), and the "Play & download" folder in the Media browser.
Clips are remuxed (no re-encode) from TELUS's HLS stream with ffmpeg.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SAVE_SUBDIR = "telus_clips"
SYNC_INTERVAL = timedelta(minutes=5)
MAX_NEW_PER_SYNC = 5          # don't hammer the camera/cloud in one pass
MAX_AUTO_TRIES = 3            # per clip, then a RETRY_AFTER pause (or on request)
# Not "never again": a shared fault (save folder on a NAS mount that is down,
# disk full, the clip-stream endpoint answering 5xx) fails every listed clip
# on each pass, and they must be saved once it clears, before they age out of
# the TELUS cloud.
RETRY_AFTER = 6 * 3600
FFMPEG_TIMEOUT = 600
# One download at a time across ALL ClipSaver instances: a reload builds a new
# saver while the old one's pass may still be writing the same "<path>.part".
_SAVE_LOCK = asyncio.Lock()
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _media_root(hass: HomeAssistant) -> str:
    dirs = getattr(hass.config, "media_dirs", None) or {}
    return dirs.get("local") or hass.config.path("media")


def _allowed_roots(hass: HomeAssistant) -> list[str]:
    """Folders a clip may be written under: every configured media dir."""
    dirs = getattr(hass.config, "media_dirs", None) or {}
    roots = [os.path.realpath(p) for p in dirs.values() if p]
    roots.append(os.path.realpath(hass.config.path("media")))
    return roots


def save_base(hass: HomeAssistant, folder: str | None) -> str:
    """Folder clips are saved into: the configured folder, else <media>/telus_clips.

    A caller-supplied folder (options or the download_clip service) must sit
    under one of Home Assistant's media directories; anything else is refused so
    a service call cannot write (or prune) outside the media tree."""
    if folder and folder.strip():
        wanted = os.path.realpath(folder.strip())
        for root in _allowed_roots(hass):
            if os.path.commonpath([wanted, root]) == root:
                return wanted
        raise ValueError(
            f"save folder {folder!r} is outside Home Assistant's media directories"
        )
    return os.path.join(_media_root(hass), SAVE_SUBDIR)


# Files this integration wrote: "<YYYYMMDD_HHMMSS|clip>_<event>_<clipid>.mp4".
# _prune deletes nothing that does not match, so a save folder pointed at a
# shared camera directory never loses other recordings.
_OWN_CLIP = re.compile(r"^(\d{8}_\d{6}|clip)_[a-z0-9-]+_[A-Za-z0-9._-]+\.mp4$")


def clip_path(
    hass: HomeAssistant, device_id: str, clip: dict, folder: str | None = None
) -> str:
    """Deterministic file path for a clip (so 'already saved' = file exists)."""
    from .media_source import _clip_event, _clip_id, _clip_time

    cid = _clip_id(clip) or "unknown"
    t = _clip_time(clip)
    stamp = t.strftime("%Y%m%d_%H%M%S") if isinstance(t, datetime) else "clip"
    ev = _SAFE.sub("-", _clip_event(clip).lower()).strip("-") or "clip"
    name = f"{stamp}_{ev}_{_SAFE.sub('_', cid)}.mp4"
    # strip(".") so a device id of ".." cannot step out of the save folder
    dev_dir = _SAFE.sub("_", device_id).strip(".") or "device"
    return os.path.join(save_base(hass, folder), dev_dir, name)


def _captured(clip: dict) -> bool:
    """False while TELUS is still recording the clip: saving it then leaves a
    short file under the final name, which is never fetched again."""
    return str(clip.get("status", "CAPTURED")).upper() == "CAPTURED"


def _ffmpeg_bin(hass: HomeAssistant) -> str | None:
    mgr = hass.data.get("ffmpeg")
    binary = getattr(mgr, "binary", None)
    return binary or shutil.which("ffmpeg")


class ClipSaver:
    """Downloads clips; one at a time, never twice."""

    def __init__(self, hass: HomeAssistant, api, coordinator, folder: str | None = None) -> None:
        self.folder = folder or None
        self.hass = hass
        self.api = api
        self.coordinator = coordinator
        # clip id -> (failed auto-save tries, time.monotonic() of the last)
        self._failed: dict[str | None, tuple[int, float]] = {}

    def cameras(self) -> dict[str, str]:
        from .entity import device_name_of, is_camera

        return {
            dev_id: device_name_of(dev)
            for dev_id, dev in self.coordinator.data.items()
            if is_camera(dev)
        }

    async def async_list(self, device_id: str, max_results: int = 50) -> list[dict]:
        from .media_source import _clip_device

        clips, _ = await self.api.async_get_clips(device_id, max_results)
        return [c for c in clips if _clip_device(c) in (None, device_id)]

    async def async_save(
        self, device_id: str, clip: dict, folder: str | None = None
    ) -> str:
        """Ensure the clip exists on disk as MP4 and return its path."""
        from .media_source import _clip_id

        cid = _clip_id(clip)
        if not cid:
            raise ValueError("clip has no id")
        path = clip_path(self.hass, device_id, clip, folder or self.folder)
        if await self.hass.async_add_executor_job(_nonempty, path):
            return path
        async with _SAVE_LOCK:
            # re-check: another task may have saved it while we waited
            if await self.hass.async_add_executor_job(_nonempty, path):
                return path
            url = await self.api.async_get_clip_stream_url(cid)
            if not url:
                raise RuntimeError("TELUS returned no stream URL for this clip")
            ffmpeg = _ffmpeg_bin(self.hass)
            if not ffmpeg:
                raise RuntimeError("ffmpeg not found on this Home Assistant host")
            await self.hass.async_add_executor_job(
                os.makedirs, os.path.dirname(path), 0o755, True
            )
            tmp = path + ".part"
            _LOGGER.info("Saving TELUS clip %s with %s -> %s", cid, ffmpeg, path)
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                # no "file": a hostile playlist must not be able to read local files
                "-protocol_whitelist", "http,https,tcp,tls,crypto",
                "-i", url, "-c", "copy", "-bsf:a", "aac_adtstoasc",
                "-movflags", "+faststart", "-f", "mp4", tmp,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), FFMPEG_TIMEOUT)
            except asyncio.TimeoutError:
                raise RuntimeError("ffmpeg timed out saving clip") from None
            finally:
                # Also on cancellation (entry unload): an orphaned ffmpeg kept
                # writing the .part the next saver was about to reuse. Its
                # .part goes too: _prune only knows "*.mp4", and a clip that
                # is not tried again would leave it forever. Not awaited: an
                # await here would not run under cancellation.
                if proc.returncode is None:
                    proc.kill()
                    self.hass.async_add_executor_job(_rm, tmp)
            if proc.returncode != 0:
                await self.hass.async_add_executor_job(_rm, tmp)
                msg = (err or b"").decode(errors="replace")[:300]
                raise RuntimeError(f"ffmpeg failed ({proc.returncode}): {msg}")
            await self.hass.async_add_executor_job(os.replace, tmp, path)
            _LOGGER.info("Saved TELUS clip %s -> %s", cid, path)
            return path

    async def async_find_and_save(
        self, device_id: str, clip_id: str | None, folder: str | None = None
    ) -> str:
        """Save a given clip id (or the newest clip) for a camera."""
        from .media_source import _clip_id, _clip_time

        clips = await self.async_list(device_id)
        if clip_id:
            match = next((c for c in clips if _clip_id(c) == clip_id), None)
            if match is None:
                raise ValueError(f"clip {clip_id} not found for {device_id}")
            if not _captured(match):
                raise ValueError("clip is still recording")
        else:
            clips = [c for c in clips if _captured(c)]
            if not clips:
                raise ValueError("no clips available")
            floor = datetime.min.replace(tzinfo=timezone.utc)
            match = max(clips, key=lambda c: _clip_time(c) or floor)
        return await self.async_save(device_id, match, folder)

    async def async_sync(self, keep_days: int) -> None:
        """Auto-save recent new clips, then prune old files."""
        from .media_source import _clip_id

        saved = 0
        for dev_id in self.cameras():
            if saved >= MAX_NEW_PER_SYNC:
                break
            try:
                clips = await self.async_list(dev_id)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Auto-save: could not list clips: %s", err)
                continue
            for c in clips:
                if not _captured(c):
                    continue
                # A clip TELUS lists but can no longer serve would otherwise
                # be retried (cloud call + warning) every pass, forever.
                cid = _clip_id(c)
                tries, last = self._failed.get(cid, (0, 0.0))
                if tries >= MAX_AUTO_TRIES and time.monotonic() - last < RETRY_AFTER:
                    continue
                path = clip_path(self.hass, dev_id, c, self.folder)
                if await self.hass.async_add_executor_job(_nonempty, path):
                    continue
                if keep_days and _too_old(c, keep_days):
                    continue
                if saved >= MAX_NEW_PER_SYNC:
                    break  # not return: the prune below still runs
                try:
                    await self.async_save(dev_id, c)
                    saved += 1
                except Exception as err:  # noqa: BLE001
                    # % : the try after a pause starts a new count of three
                    self._failed[cid] = (tries % MAX_AUTO_TRIES + 1, time.monotonic())
                    _LOGGER.warning("Auto-save failed: %s", err)
        if keep_days:
            await self.hass.async_add_executor_job(self._prune, keep_days)

    def _prune(self, keep_days: int) -> None:
        root = save_base(self.hass, self.folder)
        cutoff = time.time() - keep_days * 86400
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                if _OWN_CLIP.match(f):
                    p = os.path.join(dirpath, f)
                    try:
                        if os.path.getmtime(p) < cutoff:
                            os.remove(p)
                    except OSError:
                        pass


def _too_old(clip: dict, keep_days: int) -> bool:
    from .media_source import _clip_time

    t = _clip_time(clip)
    return bool(
        isinstance(t, datetime)
        and t < datetime.now(timezone.utc) - timedelta(days=keep_days)
    )


def _nonempty(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _rm(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


class TelusClipView(HomeAssistantView):
    """GET /api/telus_smarthome_plus/clip/{device_id}/{clip_id}.mp4 -> MP4 file.

    Saves the clip on first request (to /media/telus_clips) then serves it with
    range support, so it plays, seeks, and the browser's Download works.
    """

    url = "/api/telus_smarthome_plus/clip/{device_id}/{clip_id}.mp4"
    name = "api:telus_smarthome_plus:clip"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, device_id: str, clip_id: str):
        savers = [
            s["clip_saver"]
            for s in (self.hass.data.get(DOMAIN) or {}).values()
            if isinstance(s, dict) and "clip_saver" in s
        ]
        if not savers:
            return web.Response(status=404, text="TELUS SmartHome+ not set up")
        _LOGGER.info("Clip request: %s / %s", device_id, clip_id)
        try:
            path = await savers[0].async_find_and_save(device_id, clip_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Clip download failed: %s", err)
            return web.Response(status=502, text=f"Could not save clip: {err}")
        return web.FileResponse(
            path,
            headers={
                "Content-Type": "video/mp4",
                "Content-Disposition": f'inline; filename="{os.path.basename(path)}"',
            },
        )
