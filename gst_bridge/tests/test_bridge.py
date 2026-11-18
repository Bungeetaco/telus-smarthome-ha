"""Bridge unit tests. Run INSIDE the bridge's test image (the runtime image has
no x264enc). The second mount puts the working-tree module over the copy baked
into the image, so a re-run without a rebuild tests the code being edited:

    cd gst_bridge && docker build --target test -t gst_bridge-test . && \
    docker run --rm --init --ulimit nofile=65536:65536 -v "$PWD/tests:/t:ro" \
        -v "$PWD/telus_gst_bridge.py:/app/telus_gst_bridge.py:ro" \
        gst_bridge-test python3 -I -m unittest discover -s /t -v

Stdlib unittest only: the image has no pytest.
"""
import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, "/app")
os.environ.setdefault("FFMPEG_KILL_GRACE_SEC", "2")
import telus_gst_bridge as b  # noqa: E402

from gi.repository import Gst  # noqa: E402


def mk(audio=True):
    return b.GstSession("dev", {}, "rtsp://127.0.0.1:1/x", "rtsp://127.0.0.1:1/x", audio=audio)


def ffprobe_packets(path, stream):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
         "packet=pts_time", "-of", "json", path], capture_output=True, text=True, check=True).stdout
    pts = [float(p["pts_time"]) for p in json.loads(out)["packets"] if p.get("pts_time") not in (None, "N/A")]
    return pts


class KillFfmpeg(unittest.TestCase):
    def test_child_blocked_in_read_is_gone(self):
        s = mk()
        proc = s.ffmpeg = subprocess.Popen(["sleep", "60"], stdin=subprocess.PIPE)
        t0 = time.monotonic(); s._kill_ffmpeg(); dt = time.monotonic() - t0
        self.assertIsNone(s.ffmpeg)
        self.assertLess(dt, b.FFMPEG_KILL_GRACE_SEC + 3)
        self.assertIsNotNone(proc.poll(), "the child is still running")

    def test_kill_gives_eof_and_keeps_the_fd_number_taken(self):
        """fdsink writes to ffmpeg's stdin by fd NUMBER until the pipeline is
        NULL. The kill must end the pipe (EOF is what stops ffmpeg) without
        freeing the number, or the next socket opened in the process gets the
        stream written into it."""
        s = mk()
        # ignores SIGTERM, so only EOF on stdin can end it before the grace
        proc = s.ffmpeg = subprocess.Popen(["sh", "-c", 'trap "" TERM; cat >/dev/null'],
                                           stdin=subprocess.PIPE)
        fd = proc.stdin.fileno()
        time.sleep(0.2)
        t0 = time.monotonic(); s._kill_ffmpeg(); dt = time.monotonic() - t0
        self.assertEqual(proc.poll(), 0, "the child did not end on EOF")
        self.assertLess(dt, b.FFMPEG_KILL_GRACE_SEC - 0.5)
        self.assertTrue(stat.S_ISCHR(os.fstat(fd).st_mode), "fd number was freed or is still the pipe")

    def test_child_ignoring_sigterm_is_killed(self):
        s = mk()
        s.ffmpeg = subprocess.Popen(["sh", "-c", 'trap "" TERM; sleep 60'], stdin=subprocess.PIPE)
        pid = s.ffmpeg.pid
        time.sleep(0.2)
        t0 = time.monotonic(); s._kill_ffmpeg(); dt = time.monotonic() - t0
        self.assertGreaterEqual(dt, b.FFMPEG_KILL_GRACE_SEC - 0.1)
        self.assertLess(dt, b.FFMPEG_KILL_GRACE_SEC + 3)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_real_ffmpeg_blocked_on_empty_stdin_and_stop(self):
        """Production argv, nothing ever written: stop() must take it down."""
        s = mk()
        cmd = s._ffmpeg_cmd()
        self.assertEqual(cmd[-5:], ["-f", "rtsp", "-rtsp_transport", "tcp", s.publish_url])
        cmd = cmd[:-5] + ["-f", "null", "-"]
        proc = s.ffmpeg = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        self.assertIsNone(proc.poll(), "ffmpeg should be waiting on stdin")
        t0 = time.monotonic(); s.stop(); dt = time.monotonic() - t0
        self.assertIsNone(s.ffmpeg)
        self.assertLess(dt, b.FFMPEG_KILL_GRACE_SEC + 4)
        self.assertIsNotNone(proc.poll(), "ffmpeg is still running")

    def test_reaper_kills_stopped_sessions_child(self):
        s = mk()
        proc = s.ffmpeg = subprocess.Popen(["sleep", "60"], stdin=subprocess.PIPE)
        s._stop_ts = time.time() - 100
        b._reap_stopped_sessions()
        self.assertIsNone(s.ffmpeg)
        self.assertIsNotNone(proc.poll(), "the child is still running")
        self.assertEqual(b._process_metrics()["ffmpeg_children"], 0)

    def test_grow_pipe(self):
        import fcntl
        r, w = os.pipe()
        b._grow_pipe(w)
        self.assertGreaterEqual(fcntl.fcntl(w, fcntl.F_GETPIPE_SZ), b.PIPE_BUFFER_BYTES)
        os.close(r); os.close(w)


class MediaChain(unittest.TestCase):
    """The exact production chain (VIDEO_BRANCH + AUDIO_BRANCH + MUX_CHAIN) fed by a
    synthetic 30 fps H.264 RTP source and a 48 kHz Opus RTP source, written to a
    file through fdsink exactly as in production. The timestamp contract that
    was broken before 2026-11-12 (fixed 19 fps from the SPS VUI) is asserted on
    the MPEG-TS output AND on ffmpeg's remux of it."""

    FPS = 30
    SECONDS = 3

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.mkv = os.path.join(cls.tmp, "chain.ts")
        fd = os.open(cls.mkv, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        desc = (
            f"videotestsrc num-buffers={cls.FPS * cls.SECONDS} is-live=false ! "
            f"video/x-raw,width=320,height=240,framerate={cls.FPS}/1 ! "
            "x264enc tune=zerolatency key-int-max=30 speed-preset=ultrafast ! "
            "rtph264pay pt=101 config-interval=1 ! "
            "application/x-rtp,media=video,encoding-name=H264,payload=101,clock-rate=90000 ! "
            + b.VIDEO_BRANCH + " "
            f"audiotestsrc num-buffers={50 * cls.SECONDS} samplesperbuffer=960 is-live=false ! "
            "audio/x-raw,rate=48000,channels=2 ! opusenc ! rtpopuspay pt=111 ! "
            "application/x-rtp,media=audio,encoding-name=OPUS,payload=111,clock-rate=48000 ! "
            + b.AUDIO_BRANCH + " " + b.AUDIO_MIX + " "
            + b.MUX_CHAIN % fd
        )
        pipe = Gst.parse_launch(desc)
        pipe.set_state(Gst.State.PLAYING)
        # The silence source is live and endless (as in production), so the
        # pipeline is ended from here once the finite sources have played out.
        time.sleep(cls.SECONDS + 1.5)
        pipe.send_event(Gst.Event.new_eos())
        msg = pipe.get_bus().timed_pop_filtered(
            30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        os.close(fd)
        if msg is None or msg.type == Gst.MessageType.ERROR:
            raise RuntimeError(f"pipeline failed: {msg.parse_error() if msg else 'timeout'}")

    def test_ts_has_both_tracks_with_real_timestamps(self):
        v = ffprobe_packets(self.mkv, "v:0")
        a = ffprobe_packets(self.mkv, "a:0")
        self.assertGreaterEqual(len(v), self.FPS * self.SECONDS - 5, "video frames missing")
        self.assertGreater(len(a), 100, "audio packets missing")
        deltas = [y - x for x, y in zip(v, v[1:])]
        self.assertTrue(all(d > 0 for d in deltas), "video PTS not strictly increasing")
        bad = [d for d in deltas if abs(d - 1 / self.FPS) > 0.004]
        self.assertLess(len(bad), 3, f"video PTS spacing is not 1/{self.FPS}: {bad[:5]}")
        # A/V start within 100 ms of each other (same clock, not a paced thread).
        self.assertLess(abs(v[0] - a[0]), 0.1, (v[0], a[0]))

    def test_ffmpeg_preserves_timestamps_from_ts(self):
        """Production argv with the RTSP output swapped for a Matroska file (any muxer that keeps PTS)."""
        s = mk()
        cmd = s._ffmpeg_cmd()
        out = os.path.join(self.tmp, "remux.mkv")
        cmd = cmd[:-5] + ["-y", "-f", "matroska", out]
        with open(self.mkv, "rb") as fh:
            res = subprocess.run(cmd, stdin=fh, capture_output=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr.decode(errors="replace")[-500:])
        v = ffprobe_packets(out, "v:0")
        a = ffprobe_packets(out, "a:0")
        self.assertGreaterEqual(len(v), self.FPS * self.SECONDS - 5)
        self.assertGreater(len(a), 50, "AAC audio missing after remux")
        deltas = [y - x for x, y in zip(v, v[1:])]
        bad = [d for d in deltas if abs(d - 1 / self.FPS) > 0.004]
        self.assertLess(len(bad), 3, f"ffmpeg did not keep 1/{self.FPS} spacing: {bad[:5]}")
        # 3 s of input must be ~3 s of output (not 3*30/19 as with the VUI clock).
        self.assertAlmostEqual(v[-1] - v[0], (len(v) - 1) / self.FPS, delta=0.1)


    def test_mid_stream_resolution_change_survives(self):
        """The camera re-sends a different SPS on day/night or bitrate switches.
        Matroska died on it ("Could not multiplex stream", 2026-11-12); MPEG-TS
        must carry the new parameters in-band. Two live sources at different
        sizes feed the production video branch through an input-selector that
        is switched after ~1.5 s; the output must contain both sizes and the
        bus must not report an error."""
        out = os.path.join(self.tmp, "switch.ts")
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        desc = (
            "input-selector name=sel ! x264enc tune=zerolatency key-int-max=15 speed-preset=ultrafast ! "
            "rtph264pay pt=101 config-interval=1 ! "
            "application/x-rtp,media=video,encoding-name=H264,payload=101,clock-rate=90000 ! "
            + b.VIDEO_BRANCH + " "
            "videotestsrc is-live=true num-buffers=60 pattern=smpte ! video/x-raw,width=320,height=240,framerate=30/1 ! sel.sink_0 "
            "videotestsrc is-live=true num-buffers=120 pattern=ball ! video/x-raw,width=640,height=480,framerate=30/1 ! sel.sink_1 "
            + b.MUX_CHAIN % fd
        )
        pipe = Gst.parse_launch(desc)
        sel = pipe.get_by_name("sel")
        pipe.set_state(Gst.State.PLAYING)
        time.sleep(1.5)
        sel.set_property("active-pad", sel.get_static_pad("sink_1"))
        msg = pipe.get_bus().timed_pop_filtered(
            20 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        os.close(fd)
        self.assertIsNotNone(msg, "pipeline neither finished nor errored in 20 s")
        self.assertNotEqual(msg.type, Gst.MessageType.ERROR,
                            msg.parse_error() if msg.type == Gst.MessageType.ERROR else "")
        widths = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=width",
             "-of", "csv=p=0", out], capture_output=True, text=True, check=True).stdout.split()
        self.assertGreater(len(widths), 60, f"too few frames decoded: {len(widths)}")
        self.assertIn("320", widths[:30], "first frames should be 320 wide")
        self.assertIn("640", widths[-30:], "last frames should be 640 wide")


    def test_heartbeat_probe_sees_mux_output(self):
        """mpegtsmux emits buffer lists, not buffers. The watchdog heartbeat is
        a pad probe on fdsink; with a BUFFER-only probe it never fired and every
        session was torn down as stale after 8 s (live, 2026-11-12). The probe
        type the bridge uses must see the output; a BUFFER-only one is the trap."""
        seen = {"prod": 0, "buffer_only": 0}
        fd = os.open(os.devnull, os.O_WRONLY)
        pipe = Gst.parse_launch(
            "videotestsrc num-buffers=30 ! x264enc tune=zerolatency key-int-max=15 speed-preset=ultrafast ! "
            "rtph264pay pt=101 config-interval=1 ! "
            "application/x-rtp,media=video,encoding-name=H264,payload=101,clock-rate=90000 ! "
            + b.VIDEO_BRANCH + " " + b.MUX_CHAIN % fd)
        sink = pipe.get_by_name("out").get_static_pad("sink")

        def prod(pad, info):
            seen["prod"] += 1
            return Gst.PadProbeReturn.OK

        def buffer_only(pad, info):
            seen["buffer_only"] += 1
            return Gst.PadProbeReturn.OK

        sink.add_probe(b.OUT_PROBE_TYPE, prod)
        sink.add_probe(Gst.PadProbeType.BUFFER, buffer_only)
        pipe.set_state(Gst.State.PLAYING)
        msg = pipe.get_bus().timed_pop_filtered(
            10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        os.close(fd)
        self.assertEqual(msg.type, Gst.MessageType.EOS)
        self.assertGreater(seen["prod"], 20, seen)
        self.assertEqual(seen["buffer_only"], 0,
                         "mpegtsmux now pushes plain buffers; fine, but re-check the probe comment")


    def test_video_gate_drops_until_keyframe_and_requests_one(self):
        """A session that joins mid-GOP must not emit delta frames before the
        first IDR, and must ask upstream for a keyframe (GstForceKeyUnit, which
        rtpsession turns into a PLI). Emulated by dropping the encoder's first
        five frames so the depayloader starts on P-frames."""
        sess = b.GstSession("test", {}, "rtsp://x/pub", "rtsp://x/read", audio=False)
        pipe = Gst.parse_launch(
            "videotestsrc num-buffers=40 ! video/x-raw,width=160,height=120,framerate=30/1 ! "
            "x264enc name=enc tune=zerolatency key-int-max=30 speed-preset=ultrafast ! "
            "rtph264pay pt=101 config-interval=-1 ! "
            "application/x-rtp,media=video,encoding-name=H264,payload=101,clock-rate=90000 ! "
            # the depayloader's own gate is OFF here so the session's gate is
            # what is under test (in production both are on)
            "rtph264depay name=vdepay request-keyframe=false wait-for-keyframe=false ! "
            "video/x-h264,stream-format=avc,alignment=au ! fakesink name=sink")
        enc_src = pipe.get_by_name("enc").get_static_pad("src")
        state = {"n": 0, "kf_requests": 0, "passed": []}

        def drop_first(pad, info):
            state["n"] += 1
            return Gst.PadProbeReturn.DROP if state["n"] <= 5 else Gst.PadProbeReturn.OK

        def see_event(pad, info):
            ev = info.get_event()
            if ev is not None and ev.get_structure() is not None and \
                    ev.get_structure().get_name() == "GstForceKeyUnit":
                state["kf_requests"] += 1
            return Gst.PadProbeReturn.OK

        enc_src.add_probe(Gst.PadProbeType.BUFFER, drop_first)
        enc_src.add_probe(Gst.PadProbeType.EVENT_UPSTREAM, see_event)
        depay_src = pipe.get_by_name("vdepay").get_static_pad("src")
        depay_src.add_probe(Gst.PadProbeType.BUFFER, sess._on_au, "video")

        def record(pad, info):   # added after _on_au, so it sees what passed
            state["passed"].append(info.get_buffer().has_flags(Gst.BufferFlags.DELTA_UNIT))
            return Gst.PadProbeReturn.OK
        depay_src.add_probe(Gst.PadProbeType.BUFFER, record)
        pipe.set_state(Gst.State.PLAYING)
        msg = pipe.get_bus().timed_pop_filtered(
            10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        self.assertEqual(msg.type, Gst.MessageType.EOS)
        self.assertGreater(sess._pre_kf_dropped, 0, "nothing was dropped: did the stream start on a keyframe?")
        self.assertTrue(state["passed"], "no frame passed the gate")
        self.assertFalse(state["passed"][0], "the first frame that passed must be a keyframe")
        self.assertGreaterEqual(state["kf_requests"], 1,
                                f"no GstForceKeyUnit reached the encoder: {state} dropped={sess._pre_kf_dropped}")
        self.assertTrue(sess._kf_seen)
        # the encoder honoured the request well before its 30-frame interval
        self.assertLess(sess._pre_kf_dropped, 25, sess._pre_kf_dropped)
        # production framing (AVC), so the frame_num parser ran on real
        # encoder output: it read the SPS and saw no gap in a clean stream
        self.assertIsNotNone(sess._gap.bits, "SPS not read from the depayloader's codec_data")
        self.assertEqual(sess._frame_gaps, 0)


    def test_stream_opens_with_sps_pps_even_without_sprop(self):
        """The first video access unit in the TS must be SPS, PPS, IDR even when
        the SDP has no sprop-parameter-sets and the first RTP frames are not a
        keyframe (so the depayloader has to learn the parameter sets in-band
        and h264parse has to re-insert them)."""
        out = os.path.join(self.tmp, "open.ts")
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        pipe = Gst.parse_launch(
            "videotestsrc num-buffers=50 ! video/x-raw,width=160,height=120,framerate=25/1 ! "
            "x264enc name=enc tune=zerolatency key-int-max=25 speed-preset=ultrafast ! "
            # config-interval=0: parameter sets only where the encoder put them
            "rtph264pay pt=101 config-interval=0 ! "
            # strip sprop-parameter-sets (and everything else optional) from the caps
            "capssetter replace=true caps=\"application/x-rtp,media=video,encoding-name=H264,"
            "payload=101,clock-rate=90000\" ! "
            + b.VIDEO_BRANCH + " " + b.MUX_CHAIN % fd)
        n = {"i": 0}

        def drop_first_gop_head(pad, info):   # start the stream on P-frames
            n["i"] += 1
            return Gst.PadProbeReturn.DROP if n["i"] <= 3 else Gst.PadProbeReturn.OK
        pipe.get_by_name("enc").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, drop_first_gop_head)
        pipe.set_state(Gst.State.PLAYING)
        msg = pipe.get_bus().timed_pop_filtered(
            15 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        os.close(fd)
        self.assertEqual(msg.type, Gst.MessageType.EOS,
                         msg.parse_error() if msg.type == Gst.MessageType.ERROR else "")
        trace = subprocess.run(
            ["ffmpeg", "-v", "info", "-i", out, "-c:v", "copy", "-bsf:v", "trace_headers", "-f", "null", "-"],
            capture_output=True, text=True).stderr
        import re
        # trace_headers prints the field in binary ("nal_unit_type  00111 = 7")
        nals = [int(x, 2) for x in re.findall(r"nal_unit_type\s+([01]+)", trace)[:12]]
        self.assertTrue(nals, "trace_headers printed no NAL units")
        head = [x for x in nals if x not in (6, 9)]      # ignore SEI and AUD
        first_slice = next((i for i, x in enumerate(head) if x in (1, 5)), None)
        self.assertIsNotNone(first_slice, f"no slice in the first NALs: {nals}")
        self.assertEqual(head[first_slice], 5, f"first slice is not an IDR: {nals}")
        self.assertIn(7, head[:first_slice], f"no SPS before the first IDR: {nals}")
        self.assertIn(8, head[:first_slice], f"no PPS before the first IDR: {nals}")
        self.assertNotIn("Could not find codec parameters", trace)


    def test_audio_pause_does_not_stall_the_mux(self):
        """BACKLOG B3: the camera pausing its audio (DTX, Wi-Fi) must not stop
        the video. The real audio goes through a valve that is closed for 3 s;
        the mux must keep emitting (the silence source fills the gap) and the
        bus must stay clean."""
        fd = os.open(os.devnull, os.O_WRONLY)
        pipe = Gst.parse_launch(
            "videotestsrc is-live=true ! video/x-raw,width=160,height=120,framerate=20/1 ! "
            "x264enc tune=zerolatency key-int-max=20 speed-preset=ultrafast ! rtph264pay pt=101 config-interval=1 ! "
            "application/x-rtp,media=video,encoding-name=H264,payload=101,clock-rate=90000 ! "
            + b.VIDEO_BRANCH + " "
            "audiotestsrc is-live=true samplesperbuffer=960 ! audio/x-raw,rate=48000,channels=1 ! opusenc ! "
            "rtpopuspay pt=111 ! application/x-rtp,media=audio,encoding-name=OPUS,payload=111,clock-rate=48000 ! "
            "valve name=v ! " + b.AUDIO_BRANCH + " " + b.AUDIO_MIX + " " + b.MUX_CHAIN % fd)
        n = {"before": 0, "during": 0, "after": 0}
        phase = {"p": "before"}

        def pr(pad, info):
            n[phase["p"]] += 1
            return Gst.PadProbeReturn.OK
        pipe.get_by_name("out").get_static_pad("sink").add_probe(b.OUT_PROBE_TYPE, pr)
        pipe.set_state(Gst.State.PLAYING)
        time.sleep(3)
        pipe.get_by_name("v").set_property("drop", True)
        phase["p"] = "during"
        time.sleep(3)
        pipe.get_by_name("v").set_property("drop", False)
        phase["p"] = "after"
        time.sleep(2)
        msg = pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        os.close(fd)
        self.assertIsNone(msg, msg.parse_error() if msg else "")
        self.assertGreater(n["before"], 50, n)
        self.assertGreater(n["during"], 50, f"mux stalled while audio paused: {n}")
        self.assertGreater(n["after"], 20, n)

    def test_audio_gate_holds_audio_until_first_video_keyframe(self):
        """Mixed audio is dropped on its way into the muxer while the session
        has not yet passed a video keyframe, and flows once it has (so the TS
        never opens with a stretch of audio alone, which made ffmpeg's probe
        give up on video)."""
        def run(kf_seen):
            sess = b.GstSession("test", {}, "rtsp://x/pub", "rtsp://x/read", audio=True)
            sess._kf_seen = kf_seen
            pipe = Gst.parse_launch(
                "audiotestsrc num-buffers=25 samplesperbuffer=960 ! audio/x-raw,rate=48000,channels=1 ! "
                "opusenc name=aenc ! fakesink")
            passed = []
            src = pipe.get_by_name("aenc").get_static_pad("src")
            src.add_probe(Gst.PadProbeType.BUFFER, sess._on_mix_out, None)
            src.add_probe(Gst.PadProbeType.BUFFER,
                          lambda pad, info: passed.append(1) or Gst.PadProbeReturn.OK)
            pipe.set_state(Gst.State.PLAYING)
            msg = pipe.get_bus().timed_pop_filtered(
                10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
            pipe.set_state(Gst.State.NULL)
            self.assertEqual(msg.type, Gst.MessageType.EOS)
            return len(passed), sess._pre_kf_audio_dropped
        passed, dropped = run(False)       # opusenc may add a lookahead packet
        self.assertEqual(passed, 0)
        self.assertGreaterEqual(dropped, 25)
        passed, dropped = run(True)
        self.assertEqual(dropped, 0)
        self.assertGreaterEqual(passed, 25)

    def test_audio_older_than_the_opening_keyframe_is_held_back(self):
        """The mixer runs behind the video, so when the keyframe passes it
        still holds audio from BEFORE it. Released, 2.7 s of that left the
        muxer first and alone at a cold start (2026-11-17) and ffmpeg's probe
        closed without a picture. Audio older than the first video stamp
        (minus AUDIO_LEAD_NS) never enters the muxer."""
        sess = mk()
        sess._kf_seen = True
        sess._first_video_pts = 5_000_000_000

        class Info:
            def __init__(self, pts):
                self.buf = Gst.Buffer.new_wrapped(b"\x00" * 8)
                self.buf.pts = pts

            def get_buffer(self):
                return self.buf

        verdicts = [sess._on_mix_out(None, Info(p), None) for p in
                    (2_300_000_000, 4_000_000_000, 4_899_000_000,      # before the keyframe
                     4_900_000_000, 5_000_000_000, 5_020_000_000)]     # within the lead / after
        D, OK = Gst.PadProbeReturn.DROP, Gst.PadProbeReturn.OK
        self.assertEqual(verdicts, [D, D, D, OK, OK, OK])
        self.assertEqual(sess._pre_kf_audio_dropped, 3)
        self.assertEqual(sess._mix_out_span[0], 4_900_000_000)

    def test_build_chain_strings(self):
        self.assertIn("fd=7", b.build_chain(7, False))
        self.assertNotIn("rtpopusdepay", b.build_chain(7, False))
        self.assertIn("mux.sink_65", b.build_chain(7, True))
        self.assertIn("mpegtsmux", b.build_chain(7, False))
        # the audio track exists even without a camera audio pad (BACKLOG C4)
        self.assertIn("audiomixer", b.build_chain(7, False))
        self.assertIn("mux.sink_65", b.build_chain(7, False))
        self.assertIn("-map", b.GstSession("d", {}, "rtsp://x", "rtsp://x", audio=False)._ffmpeg_cmd())
        self.assertIn("0:a", b.GstSession("d", {}, "rtsp://x", "rtsp://x", audio=False)._ffmpeg_cmd())


class Pll(unittest.TestCase):
    """Bursty arrivals (as measured on the wire) in, smooth monotonic clock out."""

    def _run(self, fps, burst, pause_ms, seconds, jitter_ms=0):
        import random
        rnd = random.Random(1)
        pll = b._Pll(33_000_000)
        T = 1e9 / fps
        out, arr = [], []
        t = 0.0
        n = 0
        while t < seconds * 1e9:
            # `burst` frames captured one interval apart are delivered together
            base = t + pause_ms * 1e6
            for i in range(burst):
                a = int(base + rnd.uniform(0, jitter_ms) * 1e6)
                arr.append(a); out.append(pll.update(a)); n += 1
            t += burst * T
        return arr, out, T

    def test_smooth_and_tracking(self):
        arr, out, T = self._run(fps=27, burst=5, pause_ms=150, seconds=20, jitter_ms=2)
        d = [y - x for x, y in zip(out, out[1:])]
        self.assertTrue(all(x > 0 for x in d), "not monotonic")
        steady = d[200:]  # after lock-in
        bad = [x for x in steady if abs(x - T) > 0.35 * T]
        self.assertLess(len(bad) / len(steady), 0.05, f"spacing off in {len(bad)}/{len(steady)}: {bad[:5]}")
        # long-term: output clock tracks real time within the burst length
        self.assertLess(abs(out[-1] - arr[-1]), 0.4e9, (out[-1] - arr[-1]) / 1e9)
        self.assertAlmostEqual((out[-1] - out[200]) / (len(out) - 201), T, delta=0.03 * T)

    def test_rate_change_and_stall(self):
        pll = b._Pll(33_000_000)
        t = 0; outs = []
        for _ in range(300):              # 30 fps, smooth
            t += 33_333_333; outs.append(pll.update(t))
        t += 2_000_000_000               # 2 s stall, then a burst of the backlog
        for _ in range(60):
            t += 1000; outs.append(pll.update(t))
        for _ in range(600):             # then 15 fps
            t += 66_666_667; outs.append(pll.update(t))
        d = [y - x for x, y in zip(outs, outs[1:])]
        self.assertTrue(all(x > 0 for x in d))
        self.assertLess(abs(outs[-1] - t), 0.5e9, "did not re-lock after the stall")
        # the backlog burst after the stall must not be squeezed into a few ms
        burst = d[300:360]
        self.assertTrue(all(x >= 11_000_000 for x in burst), min(burst))
        tail = d[-100:]
        self.assertTrue(all(abs(x - 66_666_667) < 0.35 * 66_666_667 for x in tail), tail[:5])

    def test_stall_and_backlog_do_not_change_playback_speed(self):
        """The fault seen in Frigate clips on 2026-11-17: a ~1 s Wi-Fi stall
        stretched the spacing to 94 ms and the backlog burst squeezed it to
        27 ms (slow motion, then fast-forward; this test read 137 ms against
        that clock). A stall delays frames, it does not change when they were
        captured: the spacing must stay within 30 % of one frame interval
        throughout (the 8 s rate window sees a 1.2 s stall as a 15 % slower
        camera for a few frames; a longer window would not, and was rejected
        because it trails real rate changes by seconds)."""
        pll = b._Pll(50_000_000)
        T = 50_000_000
        cap = 0; outs = []
        for i in range(1600):                       # 80 s of a 20 fps camera
            cap += T
            arrival = cap + 5_000_000                # prompt delivery
            if 1000 <= i < 1024:                     # 1.2 s stall: 24 frames
                arrival = 1024 * T + 5_000_000 + (i - 1000) * 2000   # arrive together
            outs.append((i, pll.update(arrival)))
        d = [(i, y - x) for (_, x), (i, y) in zip(outs, outs[1:])]
        window = [x for i, x in d if 900 <= i < 1200]   # before, during, after
        worst = max(window, key=lambda x: abs(x - T))
        self.assertTrue(all(abs(x - T) <= 0.30 * T for x in window),
                        f"spacing left the +-30% band: {worst / 1e6:.1f} ms")
        self.assertEqual(pll.resyncs, 0)
        # and the clock is still on real time afterwards
        self.assertLess(abs(outs[-1][1] - (cap + 5_000_000)), 0.1e9)

    def test_outage_without_backlog_jumps(self):
        """A camera that was really gone for 6 s (frames never sent) leaves a
        6 s hole in the timeline, not minutes of fast-forward to close it."""
        pll = b._Pll(50_000_000)
        t = 0
        for _ in range(400):
            t += 50_000_000; last = pll.update(t)
        t += 6_000_000_000
        first = pll.update(t)
        self.assertEqual(pll.resyncs, 1)
        self.assertGreater(first - last, 5_500_000_000)
        self.assertLess(abs(first - t), 0.1e9)
        # ... and the hole is not rate information: with it still inside the
        # 8 s window the frames after it were spaced 173 ms and stamped up to
        # 1.9 s later than they arrived.
        prev = first
        for _ in range(200):
            t += 50_000_000; out = pll.update(t)
            self.assertLessEqual(out, t + 100_000_000, f"{(out - t) / 1e6:.0f} ms ahead of arrival")
            self.assertLess(abs(out - prev - 50_000_000), 0.30 * 50_000_000, f"{(out - prev) / 1e6:.0f} ms step")
            prev = out

    def test_lost_frames_are_caught_up_gently(self):
        """Frames lost for good leave the clock behind. Half a second behind
        is past OFF_NS, so the catch-up runs at up to UP2 on top of a rate the
        missing frames inflate: never more than 1.55x one interval, and back
        on real time afterwards (the first clock read 1.69x here)."""
        pll = b._Pll(50_000_000)
        t = 0; outs = []
        for i in range(1200):
            t += 50_000_000
            if 600 <= i < 610:
                continue                              # ten frames never arrive
            outs.append(pll.update(t))
        d = [y - x for x, y in zip(outs, outs[1:])]
        self.assertTrue(all(0 < x <= 1.55 * 50_000_000 for x in d[500:]), max(d[500:]))
        self.assertLess(abs(outs[-1] - t), 0.06e9)

    def test_never_stamped_later_than_arrival(self):
        """A frame cannot have been captured after it arrived. The backlog a
        camera sends when a session opens (40 frames at once, rate unknown)
        once ran the video clock two seconds ahead of the audio and ffmpeg's
        start-up probe gave up on the stream (two cold starts, 2026-11-17)."""
        pll = b._Pll(50_000_000)
        t = 1_000_000_000
        outs = [pll.update(t)]
        for _ in range(200):                          # opening backlog (pre-roll)
            t += 100_000; outs.append(pll.update(t))
        self.assertLessEqual(outs[-1] - t, 250_000_000, (outs[-1] - t) / 1e6)
        self.assertEqual(pll.resyncs, 0, "a start-up backlog is not an outage")
        self.assertTrue(all(y > x for x, y in zip(outs, outs[1:])), "not monotonic")
        for _ in range(400):                          # then live at 20 fps
            t += 50_000_000; out = pll.update(t)
        self.assertLessEqual(out, t + 1_000_000)
        self.assertLess(t - out, 0.06e9, "did not settle on real time")


class H264Gap(unittest.TestCase):
    """frame_num continuity: a lost keyframe must be noticed, a clean stream
    and anything unparsable must pass."""

    @staticmethod
    def _bits(s):
        s = s + "1" + "0" * ((8 - (len(s) + 1) % 8) % 8)     # rbsp trailing bits
        return bytes(int(s[i:i + 8], 2) for i in range(0, len(s), 8))

    @staticmethod
    def _ue(v):
        code = bin(v + 1)[2:]
        return "0" * (len(code) - 1) + code

    def _sps(self, log2=16, profile=77):
        body = format(profile, "08b") + "0" * 8 + format(40, "08b") + self._ue(0)
        if profile == 100:
            body += self._ue(1) + self._ue(0) + self._ue(0) + "0" + "0"
        body += self._ue(log2 - 4)
        return bytes([0x67]) + self._bits(body)

    def _slice(self, frame_num, idr=False, ref=True, log2=16):
        head = (0x65 if idr else (0x41 if ref else 0x01))
        body = self._ue(0) + self._ue(0) + self._ue(0) + format(frame_num, f"0{log2}b") + "1010101010"
        return bytes([head]) + self._bits(body)

    @staticmethod
    def _au(*nals):
        return b"".join(len(n).to_bytes(4, "big") + n for n in (b"\x09\xf0",) + nals)

    def test_clean_stream_then_lost_idr(self):
        g = b._H264Gap()
        self.assertEqual(g.check(self._au(self._sps(), self._slice(0, idr=True))), "idr")
        for n in range(1, 30):
            self.assertEqual(g.check(self._au(self._slice(n))), "ok", n)
        # the next GOP's IDR is lost: frame_num restarts at 1 without it
        self.assertEqual(g.check(self._au(self._slice(1))), "gap")
        self.assertIsNone(g.check(self._au(self._slice(2))), "no reference point until an IDR")
        self.assertEqual(g.check(self._au(self._slice(0, idr=True))), "idr")
        self.assertEqual(g.check(self._au(self._slice(1))), "ok")

    def test_lost_p_frame_and_wraparound(self):
        g = b._H264Gap()
        g.check(self._au(self._sps(log2=4), self._slice(0, idr=True, log2=4)))
        for n in list(range(1, 16)) + [0, 1, 2]:           # wraps at 16
            self.assertEqual(g.check(self._au(self._slice(n, log2=4))), "ok", n)
        self.assertEqual(g.check(self._au(self._slice(4, log2=4))), "gap")   # 3 missing

    def test_non_reference_frames_do_not_advance(self):
        g = b._H264Gap()
        g.check(self._au(self._sps(), self._slice(0, idr=True)))
        self.assertEqual(g.check(self._au(self._slice(1, ref=False))), "ok")
        self.assertEqual(g.check(self._au(self._slice(1))), "ok")           # same number again
        self.assertEqual(g.check(self._au(self._slice(2))), "ok")

    def test_sps_from_avcc_and_high_profile(self):
        g = b._H264Gap()
        sps = self._sps(log2=10, profile=100)
        avcc = bytes([1, 100, 0, 40, 0xFF, 0xE1]) + len(sps).to_bytes(2, "big") + sps + bytes([1, 0, 1, 0x68])
        self.assertTrue(g.parse_avcc(avcc))
        self.assertEqual(g.bits, 10)
        self.assertEqual(g.check(self._au(self._slice(0, idr=True, log2=10))), "idr")
        self.assertEqual(g.check(self._au(self._slice(1, log2=10))), "ok")
        self.assertEqual(g.check(self._au(self._slice(3, log2=10))), "gap")

    def test_unknown_or_broken_input_is_never_a_gap(self):
        g = b._H264Gap()
        self.assertIsNone(g.check(self._au(self._slice(5))), "no SPS yet")
        g.check(self._au(self._sps(), self._slice(0, idr=True)))
        for junk in (b"", b"\x00", b"\x00\x00\x00\x09\x41", b"\xff" * 40,
                     (10).to_bytes(4, "big") + b"\x41\x00"):
            self.assertIsNone(g.check(junk), junk[:8])
        self.assertFalse(b._H264Gap().parse_sps(b"\x67\x4d"))


class GapGate(unittest.TestCase):
    """The session drops undecodable frames after a gap, asks for a keyframe,
    and lets everything through again from the IDR."""

    class _Pad:
        def __init__(self):
            self.events = 0

        def get_current_caps(self):
            return None

        def send_event(self, _ev):
            self.events += 1
            return True

    def _buf(self, data):
        return Gst.Buffer.new_wrapped(data)

    def test_drop_until_idr(self):
        h = H264Gap()
        s = mk()
        pad = self._Pad()
        seq = [h._au(h._sps(), h._slice(0, idr=True))] + [h._au(h._slice(n)) for n in (1, 2)]
        self.assertEqual([s._gap_blocks(pad, self._buf(x)) for x in seq], [False, False, False])
        lost = [h._au(h._slice(n)) for n in (1, 2, 3)]       # IDR of the next GOP lost
        self.assertEqual([s._gap_blocks(pad, self._buf(x)) for x in lost], [True, True, True])
        self.assertEqual((s._frame_gaps, s._gap_dropped), (1, 3))
        self.assertEqual(pad.events, 1, "one keyframe request per second, not per frame")
        after = [h._au(h._slice(0, idr=True)), h._au(h._slice(1))]
        self.assertEqual([s._gap_blocks(pad, self._buf(x)) for x in after], [False, False])
        self.assertFalse(s._gap_wait)

    def test_unparsable_frames_pass(self):
        s = mk()
        pad = self._Pad()
        self.assertFalse(s._gap_blocks(pad, self._buf(b"\xde\xad\xbe\xef" * 8)))
        self.assertEqual(s._frame_gaps, 0)

    def test_stream_opens_only_on_a_real_idr(self):
        """rtph264depay clears DELTA_UNIT for an access unit that merely
        carried SPS/PPS. A session that opened on such a unit plus P-frames
        gave ffmpeg audio and no picture size, and died (four cold starts in a
        row on 2026-11-17). The start gate must look for the IDR slice."""
        h = H264Gap()
        s = mk()
        pad = self._Pad()

        class Info:
            def __init__(self, buf):
                self.buf = buf

            def get_buffer(self):
                return self.buf

        def feed(data, delta, pts):
            buf = self._buf(data)
            buf.pts = pts
            if delta:
                buf.set_flags(Gst.BufferFlags.DELTA_UNIT)
            return s._on_au(pad, Info(buf), "video")

        fake_key = h._au(h._slice(7))               # flagged key, holds a P slice
        self.assertEqual(feed(fake_key, False, 1_000_000_000), Gst.PadProbeReturn.DROP)
        self.assertFalse(s._kf_seen)
        self.assertEqual(feed(h._au(h._slice(8)), True, 1_050_000_000), Gst.PadProbeReturn.DROP)
        self.assertEqual(pad.events, 1, "a keyframe must have been requested")
        idr = h._au(h._sps(), h._slice(0, idr=True))
        self.assertEqual(feed(idr, False, 1_100_000_000), Gst.PadProbeReturn.OK)
        self.assertTrue(s._kf_seen)
        self.assertEqual(s._pre_kf_dropped, 2)
        self.assertIs(b._H264Gap.has_idr(idr), True)
        self.assertIs(b._H264Gap.has_idr(fake_key), False)
        self.assertIsNone(b._H264Gap.has_idr(b"\x00\x00\x00\x02\x09\xf0"), "no slice: cannot tell")


class LiveConfig(unittest.TestCase):
    PAYLOAD = {"liveConfig": {"data": {
        "channelArn": "arn:aws:kinesisvideo:ca-central-1:1:channel/x/1",
        "client": {"credentials": {"AccessKeyId": "AKIA", "SecretAccessKey": "s", "SessionToken": "t"},
                   "resourceEndpointList": [{"Protocol": "WSS", "ResourceEndpoint": "wss://m.kinesisvideo.ca-central-1.amazonaws.com"},
                                            {"Protocol": "HTTPS", "ResourceEndpoint": "https://r.kinesisvideo.ca-central-1.amazonaws.com"}]}}}}

    def test_parse_nested_data(self):
        c = b.parse_live_config(self.PAYLOAD)
        self.assertEqual(c["region"], "ca-central-1")
        self.assertEqual(c["wss_endpoint"], "wss://m.kinesisvideo.ca-central-1.amazonaws.com")

    def test_parse_rejects_garbage(self):
        with self.assertRaises((KeyError, AttributeError, TypeError)):
            b.parse_live_config({"liveConfig": {"nope": 1}})

    def test_signed_url(self):
        url = b.sign_wss_url(b.parse_live_config(self.PAYLOAD), "ha-test")
        for needle in ("X-Amz-ChannelARN", "X-Amz-ClientId=ha-test", "X-Amz-Expires=299", "X-Amz-Signature"):
            self.assertIn(needle, url)

    def test_endpoint_allow_list(self):
        ok = ["wss://v-abc123.kinesisvideo.ca-central-1.amazonaws.com",
              "https://r-abc123.kinesisvideo.us-west-2.amazonaws.com",
              "wss://m-d73cdb17.kinesisvideo.ca-central-1.amazonaws.com/"]
        bad = ["wss://evil.example.com", "wss://kinesisvideo.ca-central-1.amazonaws.com.evil.net",
               "http://v-abc.kinesisvideo.ca-central-1.amazonaws.com", "ws://10.13.37.3:1234",
               None, 42, "wss://v-abc.kinesisvideo.ca-central-1.amazonaws.com:8443"]
        for u in ok:
            self.assertTrue(b.endpoint_allowed(u), u)
        for u in bad:
            self.assertFalse(b.endpoint_allowed(u), u)
        cfg = {"wss_endpoint": ok[0], "https_endpoint": ok[1], "region": "ca-central-1"}
        self.assertIsNone(b.check_endpoints(cfg))
        # region ends up in the STUN host name
        for region in ("x.attacker.net:3478?", 123, None):
            self.assertEqual(b.check_endpoints({**cfg, "region": region}), "region not allowed", region)
        self.assertIn("wss_endpoint", b.check_endpoints({**cfg, "wss_endpoint": 123}))   # was a TypeError (HTTP 500)
        self.assertIn("https_endpoint", b.check_endpoints({**cfg, "https_endpoint": bad[0]}))
        self.assertIn("missing", b.check_endpoints({"https_endpoint": ok[1]}))

    def test_shared_secret(self):
        class Req:
            def __init__(self, **h):
                self.headers = h
        saved = b.BRIDGE_TOKEN
        try:
            b.BRIDGE_TOKEN = ""
            self.assertTrue(b.authorized(Req()))
            b.BRIDGE_TOKEN = "s3cret"
            self.assertFalse(b.authorized(Req()))
            self.assertFalse(b.authorized(Req(**{"X-Bridge-Token": "wrong"})))
            self.assertTrue(b.authorized(Req(**{"X-Bridge-Token": "s3cret"})))
        finally:
            b.BRIDGE_TOKEN = saved

    def test_device_id_regex(self):
        self.assertTrue(b.DEVICE_ID_RE.fullmatch("db-C0F5358935AC"))
        for bad in ("a/b", "a b", "x%0d%0a", "a?b", "", "x" * 65):
            self.assertIsNone(b.DEVICE_ID_RE.fullmatch(bad), bad)


class Reconnects(unittest.TestCase):
    """The watchdog / handle_start state machine: attempt counting, give-up,
    backoff and session replacement (the 806-offers class). Real GstSession
    objects whose thread is replaced by a flag and which never start."""

    class _Thread:
        def __init__(self, alive):
            self.alive = alive

        def is_alive(self):
            return self.alive

    class _Req:
        match_info = {"device_id": "dev"}
        headers = {}

        async def json(self):
            return LiveConfig.PAYLOAD

    def setUp(self):
        self.spawned, self.stopped = [], []
        self.linked = False      # what a spawned session does: nothing / link a pad and die
        test = self

        def start(sess):
            test.spawned.append(sess)
            sess._thread = test._Thread(False)
            if test.linked:
                sess.started = True
                sess.last_sample_ts = time.time()
            sess.started_evt.set()

        self.saved = (b.GstSession.start, b._stop_session, b.BRIDGE_TOKEN)
        b.GstSession.start = start
        b._stop_session = self.stopped.append
        b.BRIDGE_TOKEN = ""
        b.SESSIONS.clear()

    def tearDown(self):
        b.GstSession.start, b._stop_session, b.BRIDGE_TOKEN = self.saved
        b.SESSIONS.clear()
        b._ALL_SESSIONS[:] = [s for s in b._ALL_SESSIONS if s.device_id != "dev"]

    def _session(self, alive, attempts, started=False, age=0.0):
        s = mk()
        s._thread = self._Thread(alive)
        s.reconnect_attempts = attempts
        s.created_ts = time.time() - age
        if started:
            s.started = True
            s.last_sample_ts = time.time()
        b.SESSIONS["dev"] = s
        return s

    def _start(self):
        return json.loads(asyncio.run(b.handle_start(self._Req())).text)

    def test_only_a_proven_session_clears_the_counter(self):
        """A linked video pad is not a working stream: the counter survives
        until the session has outlived its handshake grace."""
        s = self._session(alive=True, attempts=3, started=True)
        b._watchdog_tick()
        self.assertEqual(s.reconnect_attempts, 3)
        self.assertTrue(self._start()["reused"])
        self.assertEqual(s.reconnect_attempts, 3)
        s.created_ts = time.time() - b.STARTUP_GRACE_SEC - 5
        b._watchdog_tick()
        self.assertEqual(s.reconnect_attempts, 0)
        self.assertEqual(self.spawned, [])

    def test_sessions_that_link_and_die_end_in_give_up(self):
        """MediaMTX down / ffmpeg's probe failing: every session links its
        video pad and its thread ends. Six reconnects, then nothing."""
        self.linked = True
        self._session(alive=False, attempts=0, started=True)
        for _ in range(b.MAX_AUTO_RECONNECTS + 4):
            b._watchdog_tick()
        self.assertEqual(len(self.spawned), b.MAX_AUTO_RECONNECTS)
        self.assertEqual(b.SESSIONS["dev"].reconnect_attempts, b.MAX_AUTO_RECONNECTS)
        self.assertTrue(b.SESSIONS["dev"]._gave_up_logged)
        self.assertFalse(b.SESSIONS["dev"].is_healthy(), "a dead thread is not healthy")

    def test_start_honours_give_up_when_the_thread_has_exited(self):
        s = self._session(alive=False, attempts=b.MAX_AUTO_RECONNECTS, age=b.STARTUP_GRACE_SEC + 5)
        self.assertTrue(self._start().get("backoff"))
        self.assertEqual((self.spawned, self.stopped), ([], []))
        self.assertIs(b.SESSIONS["dev"], s)
        # short of give-up the replacement inherits the count
        s.reconnect_attempts = 3
        self.assertNotIn("backoff", self._start())
        self.assertEqual(self.stopped, [s])
        self.assertEqual([x.reconnect_attempts for x in self.spawned], [3])
        self.assertIs(b.SESSIONS["dev"], self.spawned[0])
        # past the backoff: one attempt, still at the give-up count, so the
        # watchdog adds none of its own
        s = self._session(alive=False, attempts=b.MAX_AUTO_RECONNECTS, age=b.RESTART_BACKOFF_SEC + 1)
        self.assertNotIn("backoff", self._start())
        self.assertEqual(self.spawned[-1].reconnect_attempts, b.MAX_AUTO_RECONNECTS)
        self.spawned[-1].created_ts -= b.STARTUP_GRACE_SEC + 5
        b._watchdog_tick()
        self.assertEqual(len(self.spawned), 2)

    def test_overlapping_starts_leave_one_session(self):
        """The second /start arrives while the first is still stopping the old
        session. Both used to spawn; the loser stayed up, out of SESSIONS,
        where nothing ever stopped it."""
        old = self._session(alive=False, attempts=0, age=b.STARTUP_GRACE_SEC + 5)
        stopping, release = threading.Event(), threading.Event()

        def slow_stop(sess):
            self.stopped.append(sess)
            stopping.set()
            release.wait(10)
        b._stop_session = slow_stop

        async def go():
            loop = asyncio.get_running_loop()
            first = asyncio.ensure_future(b.handle_start(self._Req()))
            await loop.run_in_executor(None, stopping.wait, 10)
            second = await b.handle_start(self._Req())
            release.set()
            return json.loads((await first).text), json.loads(second.text)

        first, second = asyncio.run(go())
        self.assertEqual(self.stopped, [old])
        self.assertEqual(len(self.spawned), 1, "two sessions for one camera")
        self.assertIs(b.SESSIONS["dev"], self.spawned[0])
        self.assertTrue(first.get("reused"))
        self.assertNotIn("reused", second)


if __name__ == "__main__":
    unittest.main()
