"""Tests for four decisions in the entity code: the camera keep-open re-kick,
the doorbell ring freshness window, the auto-light select's reported key and
the clip auto-save retry cap.

Like test_api.py this runs without Home Assistant: every `homeassistant.*`
import resolves to a stub (below), and the integration is imported under a
stub package so its real __init__ never runs.

The modules under test import aiohttp, which the host does not have, so run
it in the bridge test image:

    docker run --rm --network none -v $PWD:/w:ro -w /w gst_bridge-test python3 -m unittest discover -s tests
"""
import asyncio
import importlib
import importlib.abc
import importlib.machinery
import pathlib
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

_PKG = pathlib.Path(__file__).resolve().parent.parent / (
    "custom_components/telus_smarthome_plus"
)


class _Meta(type):
    def __getattr__(cls, name):  # CameraEntityFeature.STREAM, EventDeviceClass.DOORBELL
        if name.startswith("__"):
            raise AttributeError(name)
        return 0

    def __getitem__(cls, item):  # CoordinatorEntity[TelusCoordinator]
        return cls


class _Any(metaclass=_Meta):
    """Stands in for every Home Assistant class."""

    def __init__(self, coordinator=None, *args, **kwargs):
        self.coordinator = coordinator

    def _handle_coordinator_update(self):
        pass


class _HaModule(types.ModuleType):
    __path__ = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return (lambda f: f) if name == "callback" else _Any


class _HaFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "homeassistant":
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        return _HaModule(spec.name)

    def exec_module(self, module):
        pass


sys.meta_path.insert(0, _HaFinder())
_pkg = types.ModuleType("telus_ha_stub")
_pkg.__path__ = [str(_PKG)]
sys.modules["telus_ha_stub"] = _pkg
camera = importlib.import_module("telus_ha_stub.camera")
clips = importlib.import_module("telus_ha_stub.clips")
event = importlib.import_module("telus_ha_stub.event")
select = importlib.import_module("telus_ha_stub.select")


class RekickTest(unittest.TestCase):
    def test_table(self):
        late, soon = camera.REKICK_INTERVAL, camera.GAVE_UP_REKICK_INTERVAL
        for reachable, online, sess, since, want in (
            # bridge restarted, or host reboot with a never-opened camera
            (True, True, None, float("inf"), True),
            (True, True, {"healthy": False, "gave_up": True}, late, True),
            (True, True, {"healthy": True}, late, False),
            (False, True, None, late, False),   # bridge unreachable
            (None, True, None, late, False),    # no health data yet
            (True, False, None, late, False),   # TELUS says camera offline
            (True, True, None, late - 1, False),  # second call inside the interval
            # the bridge gave up: its watchdog is idle, so the shorter interval
            (True, True, {"healthy": False, "gave_up": True}, soon, True),
            (True, True, {"healthy": False, "gave_up": True}, soon - 1, False),
            # unhealthy but the watchdog is still retrying: the long interval
            (True, True, {"healthy": False, "gave_up": False}, soon, False),
        ):
            with self.subTest(reachable=reachable, online=online, sess=sess, since=since):
                self.assertIs(camera._should_rekick(reachable, online, sess, since), want)

    def test_refused_start_does_not_use_up_the_interval(self):
        # Host reboot: Home Assistant asks for the stream before the bridge listens.
        def post(err):
            cam = camera.TelusCamera(None, "d", "http://bridge.invalid")
            cam.coordinator = types.SimpleNamespace(
                api=types.SimpleNamespace(async_get_live_config=AsyncMock())
            )
            cam.hass = None
            session = types.SimpleNamespace(post=lambda *a, **k: (_ for _ in ()).throw(err))
            with patch.object(camera, "async_get_clientsession", return_value=session), \
                    self.assertLogs(camera._LOGGER, "ERROR"):
                asyncio.run(cam.stream_source())
            return cam._last_start

        refused = camera.aiohttp.ClientConnectorError(
            types.SimpleNamespace(host="h", port=1, ssl=None), OSError(111, "refused")
        )
        self.assertEqual(post(refused), float("-inf"))
        self.assertGreater(post(TimeoutError()), 0)  # a hung /start still waits


class AutoLightSelectTest(unittest.TestCase):
    def test_reads_whichever_key_holds_an_option(self):
        for res, want in (
            ({"modes": "on"}, "on"),
            ({"mode": "auto"}, "auto"),
            ({"modes": ["auto", "on", "off"], "mode": "auto"}, "auto"),
            ({"modes": "dim"}, None),
        ):
            dev = {"smartHomeDeviceMetadata": {"resources": [{"href": "/spotlight", **res}]}}
            ent = select.TelusAutoLightSelect(
                types.SimpleNamespace(data={"d": dev}), "d", "/spotlight",
                *select.AUTOLIGHT["/spotlight"],
            )
            with self.subTest(res=res):
                self.assertEqual(ent.current_option, want)


class RingFreshnessTest(unittest.TestCase):
    NOW = 1_800_000_000

    def _poll(self, age_s, unit=1000):
        res = {"href": "/chime", "value": True, "ve": {"vei": "new"}}
        if age_s is not None:
            res["timestamp"] = (self.NOW - age_s) * unit
        dev = {"smartHomeDeviceMetadata": {"resources": [res]}}
        ent = event.TelusDoorbellPress(types.SimpleNamespace(data={"d": dev}), "d")
        ent._last_vei = "old"
        fired = []
        ent._trigger_event = lambda *a: fired.append(a)
        with patch.object(event.time, "time", return_value=self.NOW):
            ent._handle_coordinator_update()
        self.assertEqual(ent._last_vei, "new")  # baseline advances either way
        return len(fired)

    def test_ring_seen_after_one_failed_poll_still_fires(self):
        self.assertEqual(self._poll(65), 1)

    def test_ring_from_before_an_outage_is_dropped(self):
        self.assertEqual(self._poll(900), 0)

    def test_no_timestamp_rings(self):
        self.assertEqual(self._poll(None), 1)

    def test_timestamp_in_seconds_rings(self):
        self.assertEqual(self._poll(5, unit=1), 1)


class AutoSaveRetryTest(unittest.TestCase):
    def test_gives_up_after_three_tries_then_retries_after_the_pause(self):
        async def run_job(func, *args):
            return func(*args)

        hass = types.SimpleNamespace(
            config=types.SimpleNamespace(media_dirs={"local": "/nonexistent"}),
            async_add_executor_job=run_job,
        )
        saver = clips.ClipSaver(hass, None, None)
        saver.cameras = lambda: {"d": "Door"}
        saver.async_list = AsyncMock(return_value=[{"clipId": "c1"}])
        saver.async_save = AsyncMock(side_effect=RuntimeError("mount is down"))

        async def passes(n):
            with self.assertLogs(clips._LOGGER, "WARNING"):
                for _ in range(n):
                    await saver.async_sync(0)

        with patch.object(clips.time, "monotonic", return_value=1000.0):
            asyncio.run(passes(5))
        self.assertEqual(saver.async_save.await_count, clips.MAX_AUTO_TRIES)
        with patch.object(clips.time, "monotonic",
                          return_value=1000.0 + clips.RETRY_AFTER):
            asyncio.run(passes(1))
        self.assertEqual(saver.async_save.await_count, clips.MAX_AUTO_TRIES + 1)


if __name__ == "__main__":
    unittest.main()
