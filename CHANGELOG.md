# Changelog

All notable changes to this project are documented here. This project adheres
to [Semantic Versioning](https://semver.org/). It is **pre-1.0** — expect
breaking changes between minor versions until the API surface stabilizes.

## [Unreleased]

### Changed (bridge)
- **MediaMTX 1.22.1 -> 1.23.0.** No configuration change: its new web UI is off
  by default. Checked on the live doorbell: one listener (loopback RTSP), 300
  video frames in 10 s, audio present.

## [0.15.1] — 2026-12-20

Upstream refresh. The parent repository has nothing new (still 0.7.1). No
integration code changed; a Home Assistant restart is only needed to pick up
the manifest version.

### Changed (bridge)
- **MediaMTX 1.9.3 -> 1.22.1.** 1.22 adds a MoQ listener that is on by
  default on every interface (TCP/UDP 8892, UDP 8893): `MTX_MOQ: "no"`.
  `MTX_PROTOCOLS` is now `MTX_RTSPTRANSPORTS` (the old name still works but
  warns).
- **Debian base digest refreshed** (`bookworm-slim`, 12.15). 37 packages are
  newer than in the image built on 2026-11-18, among them libc6, libexpat1,
  zlib1g and libde265. GStreamer 1.22.0, ffmpeg 5.1.9 and libnice are the
  same builds.
- **Not moved to Debian 13 (trixie).** Tried and rolled back: the suite
  passes on GStreamer 1.26.2 / ffmpeg 7.1.6, but the real camera's RTP all
  but stops arriving (1,697 packets in 80 s against about 460 per second)
  while `/health` still says healthy. Evidence and what was ruled out:
  `docs/BACKLOG.md` rows L1 and L2.

### Fixed (integration)
- **hassfest passes** (1 error, 2 warnings before): manifest keys in the
  required order; `brand/logo.png` is now 640x180 with the former 1280x360
  image as `brand/logo@2x.png` (shortest side 128-256 px, 256-512 px for
  `@2x`); `icon.svg` moved to `docs/`, because `brand/` may only hold the
  PNG names Home Assistant serves.

## [0.15.0] — 2026-11-18

Findings of the 2026-11-17 audit; one row per finding with its status is in
`docs/BACKLOG.md`. Integration code changes need a full Home Assistant
restart, not a config-entry reload.

### Fixed (integration) — audit 2026-11-17
- **The 24/7 feed stayed dark after the bridge gave up or was restarted,
  until a person opened the camera.** `stream_source()` was the only caller
  of `/start`, and Home Assistant calls it only when somebody views the
  camera; Frigate reads MediaMTX directly and never does. The camera entity
  now listens to the 30 s bridge-health poll and posts a fresh `/start`
  (new TELUS live config) when the bridge is reachable, TELUS reports the
  camera online and the bridge has no healthy session for it. At most one
  per 300 s, or per 150 s once the bridge reports `gave_up`, counted from any
  start (a `/start` that found nothing listening on the bridge port does not
  count, so the next health poll that reaches the bridge retries). Every
  enabled camera entity is covered, opened through HA or not, so
  the feed also returns after a host reboot that brings Home Assistant and
  the bridge up together with no session.
- **One failed re-login stopped polling for good.** The login POST treated
  every non-2xx status as bad credentials, so a single 502 or 429 from the
  TELUS login gateway during a token refresh became `ConfigEntryAuthFailed`,
  and the config flow had no reauth step to recover with. Now a 4xx other
  than 408/429 means the password was rejected: polling stops, a **reauth
  prompt** asks for the password only, and the client sends TELUS nothing
  further until it is answered or the entry is reloaded (the clip timer and
  every stream open would otherwise re-send the rejected password, or spend
  two failing calls each). Any other failed login is an outage: 408, 429 or
  5xx, a timeout or a connection error, at idpurl, the credentials POST or
  acr/token. Polling continues and logins for that username pause for
  5 minutes after each, so recovery from an outage with an expired token can
  take up to 5 minutes. The pause survives setup retries and reloads (not a
  Home Assistant restart) and also holds the sign-in form, which then shows
  "cannot connect".
- **A hung request escaped as a bare `TimeoutError`.** A stalled "non-fatal"
  `refreshDeviceStatus` call failed the whole poll. Timeouts and connection
  errors in `_request` and in the login POST are now `TelusApiError`.
- **A malformed token response wiped the working token.** `_store_token`
  cleared the access token before validating the payload and raised
  `AttributeError` on a non-dict. It now validates first, keeps the old
  token on failure and raises `TelusAuthError`, so the login fallback runs.
- **Options form: a cleared field came back.** Bridge URL, bridge token and
  save folder were declared with `default=`; the frontend omits an emptied
  optional field, so the old value was re-inserted. They use
  `suggested_value` now and can be cleared. (Not verified in a running HA.)
- **Options form accepted a save folder that every save then refused.** A
  folder outside Home Assistant's media directories is rejected in the form
  (`outside_media`), and the write probe no longer creates a directory at an
  arbitrary path.
- **`download_clip` and the clip view saved a clip that was still being
  recorded**, and the truncated file was then kept as the finished clip.
  Auto-save, the explicit-id path ("clip is still recording") and the
  newest-clip pick all skip clips TELUS has not finished.
- **Two ffmpeg processes could write the same `.part` after a reload, and a
  cancelled download left ffmpeg running.** One module-level save lock; on a
  timeout or a cancellation ffmpeg is killed and its `.part` file removed.
- **A clip that always failed was retried every 5 minutes forever.** Auto-save
  stops after 3 failed tries on a clip and tries it again after a 6 h pause
  (so a fault shared by every clip, like a save folder that is not mounted,
  does not lose them; manual download still retries at once). Hitting the
  per-pass cap no longer skips the prune.
- **A clip timestamp without a UTC offset raised `TypeError`** in the
  auto-save pass and the newest-clip pick (aware vs naive comparison). Such a
  timestamp is read as UTC.
- **Media browser clip times used the process time zone**, not Home
  Assistant's.
- **A free-text clip id went unescaped into the TELUS API path.** An id that
  is empty or contains `/`, `?`, `#` or a backslash is refused ("Bad clip
  id").
- **Rapid AI Detect/Notify toggles reverted each other.** Each toggle did a
  read-modify-write on an array cached by the last poll. The switch platform
  now runs one update at a time and a successful write updates the cache.
- **AI Detect/Notify switches were never created if the first
  video-event-settings GET failed.** They are added on whichever later poll
  first returns the settings; the first failure per device logs at WARNING.
- **A doorbell press during a cloud outage rang minutes later.** A new
  `/chime` event whose own timestamp is more than 180 s old (six polls) no
  longer fires `ring`; a WARNING records the press and its age. An event
  without a timestamp, or with one that is not epoch milliseconds, rings as
  before. (Whether `/chime` carries one, its unit and its usual delay were
  not checked against the cloud: if that WARNING appears for a press that
  just happened, the field is not the press time.)
- **Live view failed when the TELUS call failed although the bridge session
  was healthy.** `stream_source()` returns the last known bridge RTSP URL in
  that case.
- **The Spotlight / Night vision selects read `mode` but wrote `modes`.**
  The state now is whichever of `modes` and `mode` holds one of the three
  options. Which key the camera reports is
  still unconfirmed; the write is unchanged.
- `services.yaml` described `send_command` with a command format the working
  entities do not use and said those entities "are not built yet".
- The returnCode error and the idp-discovery error no longer carry a full
  response body (first 200 characters, or the key list).

### Changed (integration) — audit 2026-11-17
- `hacs.json` and the README badge say Home Assistant **2025.8** or newer:
  the options flow subclasses `OptionsFlowWithReload`, which Home Assistant
  added in 2025.8. The declared 2024.1 offered an install that could not
  load. Tested on 2026.11.0 only.
- Options changes reload the entry through `OptionsFlowWithReload` instead of
  an update listener. With the listener a successful reauth reloaded the
  entry twice, and Home Assistant 2026.12 stops accepting that pairing.
- The camera does not advertise live streaming when no bridge is configured.
- `binary_sensor.<camera>_bridge_stream`: the `reason` for a camera the bridge
  holds no session for reads "no session on the bridge" (it said "camera not
  opened yet", which is no longer what decides it).
- `binary_sensor.<camera>_bridge_stream`: `bridge_watchdog_age_s`,
  `secs_since_frame` and `last_au_age_s` are not recorded, so the recorder
  no longer stores a new attribute set every 30 s.
- `manifest.json` no longer lists `aiohttp` as a requirement (Home Assistant
  pins it), and nothing imports the undeclared `async_timeout` any more:
  `api.py`, `config_flow.py`, `camera.py` and `bridge_health.py` use
  `asyncio.timeout`.
- One `is_camera()` rule in `entity.py` replaces five copies of the
  camera/doorbell test.
- Tests in `tests/` (unittest; they need aiohttp, no Home Assistant; README
  "Verifying the bridge" has the command). `test_api.py` covers the 401/403
  refresh-and-retry path, the login status split with its latch and
  cooldown, the timeout mapping and `_store_token`; `test_entities.py` covers
  the keep-open decision, the ring age limit, the auto-light select's key and
  the clip retry pause.

### Removed (integration) — audit 2026-11-17
- **The light and lock platforms and the generic plug switch.** They were
  scaffolding for devices nobody had a payload from, built on a guessed
  `capabilities` shape: the light advertised colour modes it could not set
  and the lock sent `unlock` to anything exposing a door-state capability.
  Gone with them: `light.py`, `lock.py`, `TelusSwitch`, the capability
  helpers in `entity.py` and the last `CAP_*` constants. The siren, HDR and
  AI Detect/Notify switches are untouched (same classes, same unique ids).
  Checked before deleting: this household's entity registry holds no light
  or lock entity of the integration and no `_switch` / `_light` / `_lock`
  unique id. On another account that did get such an entity, it is gone.
- Unused API client methods (`async_get_device`, `async_set_homestate`,
  `async_delete_live_session`), the never-read `last_devices_raw`, and the
  unused constants in `const.py`; the endpoints nothing calls are kept there
  as a comment block.
- `tools/login_test.py`. It read `profileId` from the wrong level of the
  profile response and so reported success without fetching devices, printed
  parts of the session cookies and the access token, and posted a mistyped
  password up to eight times. Its purpose (confirming the API key and auth
  domain) is finished; `tools/fetch_clips.py` has a working login for a
  standalone check.
- The root `brand/` folder and `custom_components/telus_smarthome_plus/icon.png`
  / `icon@2x.png`: byte-identical copies of the files in the component's
  `brand/` folder, which is the only one Home Assistant serves.

### Fixed (gst_bridge) — audit 2026-11-17
- **Give-up never triggered when the fault was downstream of the video
  pad.** A session counted as healthy as soon as the pad linked, and that
  reset the reconnect counter, so with MediaMTX down or ffmpeg failing its
  probe the bridge redialled the camera about every 11 s without end. Only a
  session that stayed healthy for longer than `STARTUP_GRACE_SEC` clears the
  counter now. Consequence: a MediaMTX or publish-side outage of more than
  about 45 s ends in give-up, and recovery then needs a `/start` that arrives
  after `RESTART_BACKOFF_SEC`. The integration sends one every 150 s in that
  state, so the stream can stay dark for up to about 3 minutes after the
  fault is gone.
- **The give-up backoff was skipped when the gave-up session's thread had
  exited**, and a `/start` that replaced a stale session reset the counter to
  0. The backoff applies either way and the replacement inherits the count.
- **Two overlapping `/start` calls for one device left an orphan session**
  that nothing ever stopped. After stopping the old session `/start` checks
  again and reuses a session a concurrent call already spawned.
- **A recovered stream stayed silent until the next reconnect.** After two
  failed reconnects the bridge stopped asking the camera for audio; the
  reason for that (a missing audio pad stalling the muxer) went away with
  the silence mixer. The fallback is deleted: every session requests audio
  when `ENABLE_AUDIO` is on.
- **After an outage of 2 to 8 s the clock ran up to 2 s ahead of arrival**
  (slow motion, then 1 ms steps): the resync kept the outage inside the rate
  window. The resync now clears the window. The backlog-after-stall case
  (up to about 1.3 s behind) is unchanged.
- **A black-holed network made `/health` report a wedged session.**
  `GetIceServerConfig` ran with boto3's default timeouts and retries; it now
  gives up after two attempts of 5 s and falls back to STUN only, as the
  existing error path already did.
- **`/start` accepted any `region` and answered 500 for a non-string
  endpoint.** The region must match `[a-z0-9-]{1,32}`; both cases are a 400.
- **ffmpeg's pipe fd number could be reused while `fdsink` still wrote to
  it** (about a 20 ms window per session stop; the bytes would have gone
  into whatever socket got the number). `/dev/null` is put on the number
  until the pipeline is down.
- A watchdog error logs its traceback. The give-up log line says the stream
  waits for the integration's next `/start`, not for someone to open the
  camera.
- Tests: the watchdog and `/start` state machine (give-up, backoff, overlap,
  proven-session reset) is covered; the kill tests assert the child is
  really gone; the start-gate test checks the frame-gap parser on real
  x264 output.

### Changed (gst_bridge) — audit 2026-11-17
- The tracked compose file turns off MediaMTX's RTMP, HLS, WebRTC and SRT
  listeners. They default to on, on every interface, with anonymous read and
  publish, so a deployment without a local override exposed the doorbell
  over HLS and accepted an RTMP publish onto its path. RTSP port and path
  are unchanged.
- `/health` `healthy` is false as soon as the session thread has exited (it
  stayed true for up to 8 s). New key `gap_gate_armed`: false when the gate
  is off or could not read the SPS, which `frame_gaps: 0` alone could not
  tell from a clean stream.
- `WEBRTC_NACK`, `ENABLE_AUDIO` and `H264_GAP_GATE` are parsed by one rule:
  `0`, `false`, `no`, `off` (any case, spaces ignored) and an empty value
  mean off.
- README: the tuning table, the `/health` keys, the endpoint list and the
  test command were compared with the code in both directions; the
  troubleshooting step that pointed at a dump file removed in 0.13.0 and the
  "~10 minute session cap" text are gone.

### Removed (gst_bridge) — audit 2026-11-17
- `AUDIO_FALLBACK_AFTER` and `PAD_SETTLE_MS` are no longer read (setting
  them is harmless). `/health` still has `audio_fallback` because the
  integration reads it; it is always false.
- The nicesrc half of the arrival histograms (`arrival_hist` keeps `jb_in`)
  and the log lines "audio pad did not arrive within N ms", "no video pad
  within N ms of the first pad" and "diagnostics probe on nicesrc";
  `audio_source` in `/health` carries the first fact and the watchdog's
  "never started (Ns)" line the second.
- Dead state (`ffmpeg_exited`, the live config's `session_id`, the unused
  `audio` argument of the ffmpeg command builder) and comments that described
  the appsink, Matroska and 10-minute-cap designs.

### Fixed (tools) — audit 2026-11-17
- `tools/fetch_clips.py` exited 0 after `0/N downloaded` and skipped a clip
  TELUS reports as unavailable (returnCode 7512, empty `streamingUrl`)
  without a word. It now says so and exits 1 unless every requested clip was
  saved; ffmpeg gets the same `-protocol_whitelist` as the integration, and
  the signed stream URL is no longer echoed when ffmpeg fails.

### Fixed (gst_bridge) — presentation clock and start gate, 2026-11-17
- **Recordings played in slow motion, then fast-forward, around every Wi-Fi
  stall.** Review of Frigate doorbell segments (2026-11-17): frame spacing
  inside a clip swung between 94 ms and 27 ms while the camera was capturing
  every 50 ms, so clips ran at 17 to 28 fps and ffmpeg warned about
  non-monotonic DTS on re-timing. The smoothing clock averaged arrival
  intervals over 3 s and pulled toward every arrival, so a one-second stall
  stretched time and the backlog burst compressed it. The clock now advances
  one frame interval per frame, measures that interval over 8 s (a stall and
  its burst mostly cancel out), and follows the minimum-delay envelope of the
  arrivals with bounded, proportional corrections; an outage with no backlog
  (> 2 s) is a jump, not minutes of catch-up. The camera also changes its own
  frame rate (10 to 30 fps within seconds), so the window sizes are a trade
  between steady speed and trailing a rate change; they were picked by
  replaying two real arrival traces from the live bridge through a parameter
  sweep. Against the old clock: video frames more than 50 % off speed
  2.3-2.9 % → 0.6-1.9 %, audio 9 % → 0; the cost is on-time video frames
  stamped up to 0.7-1.0 s late for 1 % of the time (was 0.4 s) while a rate
  change is absorbed. `/health` reports `clock_resyncs`;
  `GET /debug/clock/{id}` (token) returns the clock's last inputs and outputs
  for such a replay.
- **A session could open on P-frames and die in its first second.** The start
  gate trusted the buffer's keyframe flag, which `rtph264depay` also sets for
  an access unit that only carries SPS/PPS; ffmpeg then saw a second of audio
  and no picture size ("Could not find codec parameters"), and the watchdog
  had to reconnect. The gate now waits for an IDR slice. A session that ends
  within its first 400 frames logs what it stamped.
- **The first session after the bridge had been down for a while always
  failed once.** The mixer runs behind the video, so when the opening
  keyframe passed it released up to 2.7 s of audio stamped before it; ffmpeg
  read that audio first and alone and gave up on the picture. Audio older
  than the opening keyframe no longer enters the muxer; cold starts come up
  on the first attempt.
- **Frames after a lost keyframe were recorded although nothing can decode
  them.** One segment held 16 P-frames whose IDR never arrived (frame_num
  29 → 1): ffmpeg skips them, browser and hardware decoders smear them over
  the old picture. The bridge now reads `frame_num` from each slice header,
  drops video from the first jump until the next IDR and asks the camera for
  a keyframe at once (`frame_gaps`, `gap_frames_dropped` in `/health`;
  `H264_GAP_GATE=0` turns it off). Anything it cannot parse passes untouched.

## [0.14.0] — 2026-11-12

### Fixed (gst_bridge)
- **A camera that never answers was dialled every 27 s, forever.** Regression
  from the credential-refresh change: the `/start` reuse path reset the
  reconnect counter on every Home Assistant call, so the watchdog's "give up
  after 6" never held. With the doorbell off Wi-Fi from 08:04 UTC on
  2026-11-12 that meant 806 SDP offers in six hours, and the camera's cloud
  connectivity flapped on/off every 30-60 s in step with the attempts (each
  viewer request wakes the camera). Now the counter is reset only when video is
  actually flowing; a connecting session is reused untouched; after giving up,
  one fresh attempt is made per `RESTART_BACKOFF_SEC` (120 s), with audio,
  inheriting the give-up state so the watchdog adds nothing. `/start` answers
  `backoff: true` while waiting. Observed afterwards: one offer per ~3 min and
  the connectivity flapping slowed to match.

### Added / Changed (gst_bridge) — backlog sweep 2026-11-12
- **Audio is continuous and always present** (BACKLOG B3, C4). `mpegtsmux`
  (a GstAggregator with no next-time hook; `force-live` only exists from
  GStreamer 1.24) emits nothing until every pad has a buffer, so a camera
  pausing its audio stalled the video and the watchdog restarted a healthy
  session after 8 s; and a session without audio changed MediaMTX's track
  count under its readers. The camera's Opus is now decoded into a live
  `audiomixer` together with a silence source and re-encoded (`opusenc`),
  so there is always exactly one audio track and an audio pause is silence.
  The video-only fallback and the "audio pad never arrived" case produce the
  same two-track stream; a late audio pad simply joins the mix. New knob
  `AUDIO_MIX_LATENCY_MS` (1000). The pre-keyframe audio gate moved to the mix
  output. `/health` gains `audio_source` (`camera`/`silence`) and
  `audio_rms_db` (camera vs mix, from `level` meters). Verified live: camera
  and mix within 1 dB, Frigate 5 fps; a test closes a valve on the audio for
  3 s and asserts the mux keeps emitting.
- **Control API hardening** (BACKLOG A2). `/start` refuses signaling
  endpoints outside `ENDPOINT_ALLOW_RE` (AWS Kinesis Video `wss`/`https`
  hosts), so the bridge cannot be used as a reachability oracle; with
  `BRIDGE_TOKEN` set, `/session/*` requires the `X-Bridge-Token` header
  (constant-time compare; `/health` stays open for the Docker healthcheck).
  Compose and `.env.example` carry the knob; the integration sends the
  token from its new "bridge token" option.
- **Test build stage** (BACKLOG D1). `gstreamer1.0-plugins-ugly` (x264enc,
  tests only) moved to a `test` stage; the runtime image has no H.264
  encoder. Measured: 1137 MB runtime vs 1141 MB test image, i.e. the
  package was never the size problem; ffmpeg's libav libraries are, and
  only dropping ffmpeg (B1 option b) would change that.

### Added / Changed (integration 0.14.0)
- Options flow: **bridge token**, sent as `X-Bridge-Token` on `/session/*`
  (and on `/health`); a 401 from the bridge is logged with the fix.
- `binary_sensor.<camera>_bridge_stream` attributes gain `audio_source`,
  `pre_keyframe_dropped`, `pre_keyframe_audio_dropped`, `last_au_age_s`.
- Clip stream URL is read from the confirmed response field
  `body.streamingUrl` (BACKLOG E2; the regex sweep stays as fallback).

### Operations (outside this repo, recorded here because the backlog lived here)
- BACKLOG B4: the host's 10-minute container watchdog (`ha-vm-maintenance`)
  restarts Frigate when a camera reads 0 fps for 5 min while its source still
  answers ffprobe (the wedged-capture state after a stream rotation).
- BACKLOG A5: the same run re-tightens `.storage/core.config_entries` to
  0600; Home Assistant rewrites it 0644 on every save (its Store is not
  private), so a one-time chmod did not hold.

### Fixed (gst_bridge) — MPEG-TS instead of Matroska
- **A mid-session H.264 parameter change ended the session.** The Matroska
  path (below) died with `gst_matroska_mux_video_pad_setcaps: Could not
  multiplex stream` the moment the camera sent a new SPS (day/night or
  bitrate switch): a streamable Matroska header cannot take new codec data.
  That ended a 95-minute session at 16:58 UTC on 2026-11-12 and, through the
  resulting rotation, left Frigate's doorbell capture process dead (the
  second "doorbell offline" of the day). The container is now MPEG-TS
  (`mpegtsmux`, H.264 as byte-stream with SPS/PPS in-band via `h264parse
  config-interval=-1`, Opus as-is; `ffmpeg -f mpegts -i pipe:0`). Parameter
  changes flow through; a test switches the resolution mid-stream and asserts
  the output decodes at both sizes (the same test fails on the Matroska
  chain).
- Four things that only showed up live, each with a regression test:
  - `mpegtsmux` pushes buffer *lists*; the fdsink heartbeat probe was
    BUFFER-only, never fired, and the watchdog killed every healthy session
    as "stale" after 8 s (`OUT_PROBE_TYPE` now includes `BUFFER_LIST`).
  - `mpegtsmux` request pads are named by PID; `sink_0`/`sink_1` are rejected
    (PIDs below 0x40 are reserved), so the branches link to `sink_64`/`sink_65`.
  - The SDP carries no `sprop-parameter-sets` and the camera's first IDR did
    not always bring its SPS/PPS, so the TS opened on an undecodable keyframe
    and ffmpeg's probe ended with "Could not find codec parameters ...
    unspecified size". The depayloader now outputs AVC and `h264parse`
    converts back to byte-stream, putting SPS/PPS in front of every keyframe
    including the first (`test_stream_opens_with_sps_pps_even_without_sprop`).
  - Audio that arrived while the depayloader was still waiting for the first
    keyframe came out of the mux first and alone (DTS order), so ffmpeg's
    probe window closed on audio only. Audio is now dropped until the first
    video keyframe has passed (`pre_keyframe_audio_dropped` in `/health`);
    video is gated on a keyframe too, with an upstream `GstForceKeyUnit`
    (PLI) request once per second while waiting (`pre_keyframe_dropped`).
- ffmpeg's TS probe always runs the full `-analyzeduration` (MPEG-TS has no
  header), so it *is* the start-up delay: 1 s now (`-probesize 2000000`),
  measured 1-2 s from "publishing" to MediaMTX "is publishing" (was 4 s with
  the 4 s window tried first).
- `/health` per session now also reports `last_au_age_s` per track (which
  track starved tells a camera pause from a mux stall), the two pre-keyframe
  drop counters, and the bridge logs ffmpeg's exit code (`rc=255` = killed by
  us, `rc=1` = ffmpeg gave up on its own, `rc=0` = EOF on its stdin).
- Guarded `_running_time()` against probes that fire while the pipeline is
  already torn down (a burst of `AttributeError: 'NoneType'` tracebacks per
  teardown).

### Fixed (gst_bridge) — real timestamps end to end
- **Video was published at a fixed 19 fps clock regardless of the camera's real
  14-30 fps**, so Frigate recordings ran fast or slow against their audio and a
  10 s segment held 10·fps/19 s of playback. The bridge wrote bare Annex-B
  H.264 into ffmpeg, which can carry no timestamps; ffmpeg then stamped every
  frame from the SPS VUI timing. The media path is now muxed in GStreamer (Matroska at first, MPEG-TS
  since the entry above):
  `rtph264depay ! h264parse ! queue ! matroskamux` with the camera's Opus
  (`rtpopusdepay ! opusparse ! queue ! matroskamux`) in the same Matroska
  stream, written by `fdsink` straight into `ffmpeg -f matroska -i pipe:0`,
  which copies the video, decodes/boosts/AAC-encodes the audio and publishes
  RTSP. Both tracks carry the jitterbuffer's PTS, so A/V stay in sync and
  ffmpeg's interleaver no longer holds a stream back. Measured on the published
  stream: reading 15 PTS-seconds takes 15 wall-seconds (was ~12), PTS spacing
  follows the real frame rate (33 ms at ~28 fps).
- Removed with it: the second (PCM) pipe, the Python audio writer and silence
  pacer, the bounded `_write_pipe`, the IDR-wait after a drop (`fdsink` writes
  whole clusters; stalls are isolated by per-track `queue leaky=downstream`
  and surface as `video_drops`/`audio_drops` via the queues' `overrun`), and
  `PIPE_WRITE_TIMEOUT_SEC`. New knob `PAD_SETTLE_MS` (1500): how long the muxer
  waits for the audio pad before publishing video-only. The heartbeat is a
  probe on `fdsink`'s sink pad (what ffmpeg actually receives).
- Every webrtcbin src pad is linked inside its own pad-added handler, because
  the first RTP buffer follows pad-added by ~1 ms and a push on an unlinked
  pad is a fatal not-linked error for the source; audio and video pad-added
  arrive on different threads, so the handler is serialised. The muxer's
  audio request pad is created up front and released on the settle timeout
  if the track never arrives (`-map 0:a?` keeps ffmpeg happy without audio).
- `aresample=async=1` on the audio filter: the camera's Opus RTP clock jumps
  backwards by ~100 ms now and then, which showed up as "Non-monotonous DTS"
  on the AAC output once the real timestamps were carried through.
- Teardown clears the chain and pad references too (fd count after a
  reconnect is identical to a fresh start again).
- **Arrival-time stamping + smoothing clock.** With real timestamps carried
  through, the camera's own clock turned out to be unusable: its RTP
  timestamps are frame-count based at a nominal 19 fps (like its SPS VUI) while
  it captures 14-30 fps, so RTP time runs up to 1.4x real time; rtpjitterbuffer
  (slave mode) paces to that clock and re-syncs every few seconds (forward
  bursts, backward jumps, a "Non-monotonous DTS" every ~3 s). And on the wire
  (tcpdump of the doorbell's own UDP flow) the camera transmits in bursts over
  Wi-Fi: several frames within 2 ms, then 200-500 ms of silence, while
  capturing steadily. The bridge therefore (1) records each RTP packet's
  arrival running time at the jitterbuffer's sink pad and writes it back as
  the packet PTS at its src pad (keyed by sequence number, first arrival wins
  so retransmissions do not count), and (2) per track replaces that bursty
  arrival time with a phase-locked clock (`_Pll`): constant spacing equal to the
  mean arrival interval over the last 3 s of arrivals (time-based, so a
  post-stall burst of 60 frames cannot collapse it), pulled toward arrival with
  gain 0.05 so it never drifts, each step floored at a third of the nominal
  interval (no fast-forward) and capped at 4x (gradual catch-up), monotonic by
  construction; a buffer that somehow reaches the muxer without a PTS is given
  the next tick instead of a duplicate timecode (`au_without_pts` in /health). Measured on the published
  stream: 19.3 PTS-seconds read in 19.5 wall-seconds, video spacing 20-50 ms
  (median 33 ms), audio exactly 20 ms, zero ffmpeg timestamp warnings, zero
  queue drops. `/health` gains `rtp_restamped` / `rtp_unstamped` and
  `arrival_hist` (inter-arrival histograms at nicesrc and at the jitterbuffer
  input, the diagnostics that located the burstiness). Per-track queues hold
  5 s so ffmpeg's start-up no longer costs frames. Tests: `Pll` runs the clock
  on synthetic bursty arrivals (5 frames per 185 ms burst, a 2 s stall, a rate
  change) and asserts monotonicity, spacing and long-term tracking.
- Tests: `MediaChain` runs the exact production chain against synthetic 30 fps
  H.264 + Opus RTP sources into a file via fdsink and asserts 1/30 s PTS
  spacing and A/V alignment on the Matroska output and on ffmpeg's remux of it
  (this would have caught the 19 fps clock). Also caught during development:
  `-fflags +nobuffer` makes ffmpeg's Matroska demuxer drop a third of the
  frames, and `Gst.Iterator` is not Python-iterable in PyGObject 3.42.

## [0.13.0] — 2026-11-12

### Added
- `binary_sensor.<camera>_bridge_stream` (connectivity, diagnostic): ON while the
  camera bridge is reachable and this camera's live session has video flowing.
  Attributes carry the bridge's per-session counters (`secs_since_frame`,
  `reconnect_attempts`, `reconnects_total`, `gave_up`, `nack_negotiated`,
  `audio_fallback`, `video_drops`, `audio_drops`) and its process-level leak
  indicators (`bridge_fds`, `bridge_ffmpeg_children`, `bridge_wedged_sessions`,
  `bridge_version`, ...). A bridge that is down shows OFF with a `reason`, not
  unavailable, so automations can trigger on it.
- `sensor.<camera>_bridge_reconnects` (total_increasing, diagnostic): how often
  the bridge had to restart this camera's session since it started.
- Both come from a new `BridgeHealthCoordinator` polling `GET {bridge_url}/health`
  every 30 s (5 s timeout). Needs gst_bridge >= the 2026-11-12 build.

### Changed
- Config flow and options flow probe `{bridge_url}/health` and refuse an
  unreachable bridge URL with a clear message (the #1 support issue was a URL
  pointing at a loopback-only or wrong host).
- Camera: logs name the device and bridge URL; a `/start` that returns
  `started: false` is logged as a warning instead of silently handing HA a path
  nobody publishes yet.
- gst_bridge compose: both containers run as uid 65534 with a read-only root
  filesystem, all capabilities dropped and `no-new-privileges`; `/tmp` is a
  tmpfs (GStreamer registry, Python caches). Healthcheck `start_period` 60 s.
  Dockerfile pinned to `debian:bookworm-slim` by digest; `gstreamer1.0-libav`
  dropped (not in the data path; the image stays ~1.1 GB because ffmpeg itself
  needs the libav libraries).

### Removed
- The one-time diagnostic dumps (`telus_smarthome_plus_dump.json`,
  `_livestream.json`, `_clips.json`). The livestream dump wrote a temporary AWS
  credential set and the channel ARN world-readable into `/config`, where it
  also rode along in backups. Delete those three files if they exist.

### Fixed
- `download_clip` / the save folder option: a folder is only accepted under one
  of Home Assistant's media directories; the pruner deletes only files this
  integration wrote (`<stamp>_<event>_<clipid>.mp4`), never every `.mp4` under
  the folder; a device id of `..` can no longer escape the save folder.
- Clip remux no longer whitelists the `file` protocol for ffmpeg, so a hostile
  playlist cannot reference local files.
- API errors log at most 200 characters of a response body and never a full
  token response.
- `camera.py` docstring pointed at a `kvs_bridge/` directory that does not exist.

### Deployment note (this household, 2026-11-12)
- MediaMTX (`MTX_RTSPADDRESS: 127.0.0.1:8556`) and the bridge API
  (`BRIDGE_HOST: 127.0.0.1`) are bound to loopback in the local compose
  override; HA's `go2rtc.yaml` doorbell sources and the integration's bridge URL
  point at `127.0.0.1`. Before this any device on the IoT VLAN could read the
  doorbell stream or publish its own video onto the path.

### Fixed (gst_bridge)
- **Review follow-up (same day): defects found by four independent code reviews.**
  Full list with evidence in `docs/BACKLOG.md`; applied here:
  - The stale clock started at the Unix epoch: `started` was set at pad-added
    while `last_sample_ts` was still 0, so a freshly linked session was judged
    stale on the watchdog's next 3 s tick (`stale (no frames 1794449565.4s)` in
    the logs) and burned a reconnect attempt before its first keyframe. The
    clock now starts at pad-added.
  - A `/start` that reused a healthy or connecting session discarded the fresh
    credentials HA had just fetched; auto-reconnects then ran on the original,
    expiring ones (`ExpiredTokenException`). The reuse path now swaps in the
    new live config and resets the attempt counter.
  - `_write_pipe` used `select()`, which raises for any fd >= 1024 (reachable
    since nofile was raised to 65536) and would have truncated every keyframe
    silently while P-frames kept the heartbeat alive; now `poll()`. Pipes are
    grown to 1 MiB (`PIPE_BUFFER_BYTES`) so a 115 KB keyframe is one write,
    and the video write bound is 0.5 s (`PIPE_WRITE_TIMEOUT_SEC`) so a stalled
    ffmpeg cannot back-pressure the jitterbuffer for long.
  - After any dropped or partial video write the stream is corrupt until the
    next keyframe; delta frames are now skipped until an IDR arrives instead
    of being forwarded as smear.
  - Pipe writes and `_kill_ffmpeg`'s pipe closes are serialised per pipe so a
    write in flight can never land on a reused fd number.
  - The watchdog never healed a session that never produced a frame (signaling
    or ffmpeg failure) or whose thread had exited; both are now treated as
    stale. A GStreamer bus `message::error` ends the session's GLib loop.
    Giving up after `MAX_AUTO_RECONNECTS` is logged once at WARNING.
  - `stop()` racing `loop.run()` could lose the quit; the quit is also
    scheduled as an idle source. `_teardown` closes the signaling websocket,
    removes the bus watch and drops the webrtcbin reference so libnice sockets
    are freed immediately (fd count after a reconnect now equals a fresh start).
  - `STOP_TIMEOUT_SEC` is never below the kill path's worst case (grace + 3 s).
  - `/start` validates `device_id` (`[A-Za-z0-9_.:-]{1,64}`) and the live
    config BEFORE stopping the running session (a malformed body used to leave
    the camera with nothing to heal and then 500); caps concurrent sessions
    (`MAX_SESSIONS`, 8) with 429; waits on an Event instead of polling.
    `/stop` takes the sessions lock. Popen failure in `_on_pad` closes its pipes.
    A second video pad or a pad after `stop()` no longer spawns an untracked ffmpeg.
  - Logs: timestamps on every line, ffmpeg stderr relayed with the device id
    and pid, the 30 s `/health` access-log lines filtered out.
  - `/health`: `degraded` + `reasons`, `version`, `watchdog_age_s`, per-session
    `reconnects_total`, `gave_up`, `nack_negotiated`, `audio_fallback`;
    returns 503 only for process sickness a restart cures (watchdog thread
    silent, session wedged > 5 min), never for a camera outage.
  - `BRIDGE_HOST` (default unchanged, 0.0.0.0) to bind the control API to
    loopback; startup warning when `RTSP_READ_BASE` is loopback-only.
  - Image stamped with the git revision (`GIT_SHA` build arg → `BRIDGE_VERSION`
    in logs and `/health`).
  - Tests: `gst_bridge/tests/test_bridge.py` (stdlib unittest, runs inside the
    image) covers pipe-write bounds incl. fd >= 1024, ffmpeg kill paths, the
    audio writer on a full pipe, the reaper, IDR-wait after a drop, the exact
    production video chain against a synthetic 30 fps RTP source, live-config
    parsing/signing and device-id validation.
  - Tried and reverted: `-use_wallclock_as_timestamps` for the video input.
    The fixed-19-fps timestamp problem is documented in `docs/BACKLOG.md` B1.
- **Frigate recordings of the doorbell were full of artifacting (smeared, blocky
  frames and multi-second freezes).** Two causes, both in the bridge:
  1. *Leaked sessions.* Every stale-session restart left the previous ffmpeg
     child alive: `stop()` only sent SIGTERM and never closed the pipes, and
     ffmpeg 5.1 blocked in `read()` on the video pipe does not act on that flag.
     Each leaked ffmpeg pinned an audio-writer thread in `write()` on its full
     audio pipe, and its webrtcbin kept its libnice sockets. After 9 h the bridge
     had 18 ffmpeg children, 92 threads and 803 of its 1024 file descriptors
     (gupnp already logging "Too many open files"); the kernel counted 5.8 M
     UDP receive-buffer drops on the dead sockets. `_kill_ffmpeg()` now closes
     both pipes (EOF makes ffmpeg finish), then SIGTERM, then SIGKILL after
     `FFMPEG_KILL_GRACE_SEC` (3 s); pipe writes go through `_write_pipe()` with a
     bound (`PIPE_WRITE_TIMEOUT_SEC`, 2 s video / 0.5 s audio) and drop instead
     of blocking a GStreamer streaming thread or the audio writer for good; the
     watchdog reaps any stopped session whose ffmpeg is still alive; the compose
     file raises `nofile` to 65536; `/health` reports `process.fds`, `threads`,
     `ffmpeg_children`, `session_objects`, `wedged_sessions` and per-session
     `video_drops` / `audio_drops`.
  2. *No loss recovery on the WebRTC leg.* KVS delivers RTP over UDP; a
     1440x1920 keyframe is ~115 KB = ~95 packets, so one lost packet discarded
     the whole keyframe and every P-frame of that GOP then referenced a picture
     that never arrived. Measured before the fix: 6 of 50 keyframes lost in
     45 s on a quiet night, 12 of 14 inside one 17 s recording (36 decodable
     frames out of 250, the rest "no picture ooo"). The video transceiver now
     sets `do-nack` (the camera answers `a=rtcp-fb:101 nack` and `nack pli`),
     webrtcbin `latency` is `WEBRTC_JITTER_MS` (300 ms) so a retransmit has time
     to land, and the depayloader runs `request-keyframe=true` (PLI on loss)
     `wait-for-keyframe=true` with AU alignment so a broken GOP is dropped
     rather than forwarded smeared. Measured after: 44 of 44 keyframes in 45 s,
     0 decoder-dropped frames. `WEBRTC_NACK=0` turns the NACK negotiation off.
- The bridge could hang for good after a stale-session restart. `GstSession.stop()`
  tore the GStreamer pipeline down (`set_state(NULL)`) in the caller's thread; when
  webrtcbin was wedged that call never returned, and because HA's next
  `/session/<id>/start` ran it inside the aiohttp event loop, `/health` and
  `/start` stopped answering entirely (observed 2026-11-04 22:23 UTC: 27 h
  unhealthy, HA logging "Bridge unreachable" every minute, the doorbell stream
  dark). Teardown now runs on the session's own thread after its GLib loop
  exits, `stop()` only issues quick bounded calls (websocket close with a 1 s
  timeout, ffmpeg terminate, loop quit), callers wait at most `STOP_TIMEOUT_SEC`
  (5) for it, and the start handler awaits instead of sleeping on the loop.
  `SIGUSR1` now dumps every thread's stack (`faulthandler`) so a future hang
  can be located from `docker logs`.

## [0.12.1] — 2026-11-01

### Fixed
- `camera_proxy` for a camera whose API device carries no `thumbnailUrl` answered
  500 on every dashboard load (card poster, more-info preview, notification
  images). `async_camera_image` now falls back to one frame from Home Assistant's
  bundled go2rtc (`/api/frame.jpeg?src=<entity_id>` on loopback), which already
  relays the camera's stream, and returns None only when that fails too.
- The raw device-list dump (`telus_smarthome_plus_dump.json`) is written once,
  like the live-stream dump, instead of being rewritten with a WARNING on every
  start.

## [0.8.0] to [0.12.0] — 2026-10-28

No notes were written for these versions. What is known: the tags `v0.8.0`,
`v0.10.0` and `v0.12.0` exist, all dated 2026-10-28, and the git history of
those days adds the doorbell press event (from `/chime`), the AI
recording/notification toggles (video-event-settings), the siren/HDR switches,
the spotlight/night-vision selects and the `send_command` service. See
`git log v0.12.0` for the rest.

## [0.7.1] — 2026-10-24

### Added
- `AUDIO_GAIN_DB` (default 15): mic boost with a limiter. The camera's mic is
  far-field and quiet; 15-25 dB makes speech clear without letting bangs clip.
  Set in `.env`, then `docker compose up -d`.

### Fixed (docs)
- `LAN_IP` must be set in `.env` (the bridge hands HA `rtsp://<LAN_IP>:8554/...`);
  with it unset HA is told `127.0.0.1` and cannot find the stream.

## [0.7.0] — 2026-10-24

### Added
- **Audio in the live stream.** The bridge now negotiates the camera's Opus audio
  and publishes it as AAC alongside the video (video is still copied, not
  re-encoded). Audio rides a separate pipe that is fed continuously (silence
  when the camera sends none), so it cannot stall video. If a session fails to
  come up with audio, the bridge automatically retries video-only. Turn it off
  with `ENABLE_AUDIO=0`.
- `/health` reports `audio_requested`, `audio_active` and `audio_bytes`.
- **Container limits** in `docker-compose.yml`: memory cap (bridge 768 MB,
  MediaMTX 256 MB, no swap), CPU and process limits, log rotation, `init: true`,
  and a healthcheck — so a leak or runaway process is capped and restarted
  instead of growing without bound.

## [0.6.1] — 2026-10-24

### Added
- **Save folder option** (Configure -> "Save folder for clips"). Point it at any
  folder Home Assistant can write to — e.g. a mounted network share such as
  `/media/nas/cameras` — for both auto-save and "Play & download". The path is
  tested for write access when you save the option. The `download_clip` service
  also accepts a `folder`.
- More logging around clip saving (ffmpeg command/errors).

## [0.6.0] — 2026-10-24

### Added
- **Download clips.** Media browser camera folder now has two views:
  *Play from cloud (stream)* and *Play & download* — the latter saves the clip
  as an MP4 in `media/telus_clips` and plays it from there (seekable, and the
  browser's Download button works).
- **Auto-save** (off by default): Configure -> "Auto-save new recorded clips".
  Checks every 5 minutes, saves new clips as MP4, and prunes files older than
  the "keep days" setting (default 14, 0 = keep forever).
- Service `telus_smarthome_plus.download_clip` (optional `device_id`, `clip_id`;
  defaults to the newest clip).
- Saved clips also appear under *Media -> My media -> telus_clips*.

## [0.5.2] — 2026-10-24

### Fixed
- Clip playback: label the stream `application/x-mpegURL` so Home Assistant's
  player uses its HLS support (browsers could not play it as `vnd.apple.mpegurl`).

## [0.5.1] — 2026-10-23

### Fixed
- Clip list now reads the detection type from the camera's `keywords`
  (e.g. Person + Motion) and shows clip duration, matching the real TELUS response.

## [0.5.0] — 2026-10-23

### Added
- **Recorded clips in the Media browser.** TELUS cloud recordings now appear
  under *Media -> TELUS SmartHome+ -> (camera)* with time, detection type and
  thumbnail, and play via the clip's own HLS stream (no bridge, no extra camera
  slot). Works on dashboards and can be cast to media players.
- The first clip-list response is written to `/config/telus_smarthome_plus_clips.json`
  to help confirm field names across firmware/regions.
- `tools/fetch_clips.py` — standalone script to list/download clips to MP4.

## [0.4.1] — 2026-10-22

### Changed
- **Brand images now ship with the integration** at
  `custom_components/telus_smarthome_plus/brand/` (icon + logo). Home Assistant
  2026.3+ serves these locally and they override the brands CDN, so the icon
  shows on the device/integration card with no submission to
  home-assistant/brands and no extra config.

## [0.4.0] — 2026-10-17

### Added
- **AI Sensor** — surfaces the camera's on-board object classification
  (Person / Vehicle / Animal / Package / Motion) as an entity, with
  confidence, timestamp, and bounding-box attributes.
- **Self-healing stream bridge** — the KVS→RTSP bridge now detects when the
  camera drops a live session (≈10-minute cap) and auto-reconnects within a
  few seconds, with a watchdog and a `/health` endpoint reporting per-session
  state. No more manual reloads to recover video.
- `hacs.json` — installable as a HACS custom repository.
- Project branding — logo and app icon in `brand/` (since 0.4.1 in
  `custom_components/telus_smarthome_plus/brand/`).

### Fixed
- **Token refresh on 403.** TELUS returns `403 "explicit deny"` (not `401`)
  for an expired token on several endpoints; the client now refreshes and
  retries on both, so entities no longer go *Unavailable* every few minutes.

## [0.3.0] — 2026-10-16

### Added
- **Live video** via a GStreamer `webrtcbin` → RTSP bridge (replacing an
  earlier aiortc attempt that never received media). Publishes to MediaMTX for
  Home Assistant and HomeKit.
- Motion, connectivity, Wi-Fi signal, and device-temperature sensors.

## [0.2.0] — 2026-10-16

### Added
- Headless email/password login (idpurl → credentials → token, with refresh).
- Device discovery, camera entity, and control scaffolding (switch/light/lock).

## [0.1.0] — 2026-10-16

### Added
- Initial reverse-engineering of the TELUS SmartHome+ Platform API and project
  scaffolding.
