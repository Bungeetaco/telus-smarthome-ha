# Backlog — review and audit findings with their status

**Status 2026-12-20: one row is OPEN (L1, the bridge on Debian 13).** Every other row is DONE, DECLINED or OBSOLETE; the rows of the "2026-11-17 audit" section that still carry an unverified point say exactly what would confirm it (a cloud payload or a click in a running Home Assistant). New findings go here as new rows.

Source: four independent reviews (correctness, security, operability, media
pipeline) of `gst_bridge/` and the bridge-facing parts of the integration on
2026-11-12, after commit c383a8c. Everything verified-and-cheap went into the
same-day follow-up commit; this file recorded what was deliberately left for a
decision, with the evidence, so "not implemented" never read as "not wanted".
The 2026-11-17 audit of the whole repository added the last section.

Severity is against the real deployment: HA, go2rtc, Frigate and the bridge on
one host (10.13.38.2) that sits on the IoT VLAN.

## A. Deployment / configuration decisions (operator)

| # | Item | Evidence | Proposed change | Effort |
|---|------|----------|-----------------|--------|
| A1 | **DONE 2026-11-12** (override: `MTX_RTSPADDRESS: 127.0.0.1:8556`, read/publish base and HA go2rtc.yaml on loopback). ~~MediaMTX accepts anonymous RTSP publish and read on every interface of the IoT VLAN.~~ Any device on 10.13.38.0/24 can watch the doorbell or ANNOUNCE its own H.264 to `telus_db-…` and replace the feed HA/Frigate consume. | `ss` shows `*:8556`; anonymous DESCRIBE from the LAN returns the SDP; MediaMTX 1.9.3 default `authInternalUsers` = any/any. | In the local compose override: `MTX_RTSPADDRESS: 127.0.0.1:8556`, `RTSP_PUBLISH_BASE`/`RTSP_READ_BASE: rtsp://127.0.0.1:8556`, and HA's `go2rtc.yaml` doorbell source → `127.0.0.1`. Every consumer is host-network on this VM, so no functional cost. Alternative if LAN reach is ever needed: `MTX_AUTHINTERNALUSERS` with a publish user embedded in the bridge's publish URL. | S |
| A2 | **DONE 2026-11-12** (`BRIDGE_HOST=127.0.0.1`, integration bridge URL `http://127.0.0.1:8787`; evening: `ENDPOINT_ALLOW_RE` allow-list on `/start` + `BRIDGE_TOKEN`/`X-Bridge-Token` shared secret, integration option "bridge token", in use on this deployment). ~~Bridge control API on 0.0.0.0:8787.~~ A LAN caller can stop the live session or point the bridge at its own signaling/TURN server (reachability oracle into BungeeNet from the one VM allowed through the firewall). | `handle_start` accepts any `wss_endpoint`/`https_endpoint`. | Set `BRIDGE_HOST=127.0.0.1` in the override (knob exists since 2026-11-12) and change the integration's Bridge URL to `http://127.0.0.1:8787`. Optional hardening: shared-secret header, endpoint allow-list `^wss://[a-z0-9.-]+\.kinesisvideo\.<region>\.amazonaws\.com$`. | S |
| A3 | **DONE 2026-11-12** (compose: uid 65534, read-only, cap_drop ALL, no-new-privileges, /tmp tmpfs, for both containers). ~~Container runs as root with host networking and parses attacker-selectable SDP/RTP/H.264/Opus in C libraries.** | `docker exec id` → uid 0; no `user:`, no `cap_drop`, no `read_only`. | compose: `user: "65534:65534"`, `read_only: true`, `tmpfs: [/tmp]`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `GST_REGISTRY=/tmp/gst-registry.bin HOME=/tmp`. Port 8787 > 1024 so nothing needs privilege. | S |
| A4 | **DONE 2026-11-12** (files deleted, dump code removed in 0.13.0). ~~Leftover diagnostic dumps in `/config`.~~ `telus_smarthome_plus_livestream.json` (0644) holds a now-expired AWS temporary credential set + channel ARN; `_dump.json`/`_clips.json` hold household/profile IDs. They ride along in the nightly B2 backup. | `__init__.py` `_dump_livestream`/`_dump_devices`, `media_source.py` `_dump_once` always run once. | Delete the three files; remove the dump calls or gate them behind a debug option. | S |
| A5 | **DONE 2026-11-12** (`chmod 600`; HA DID rewrite it 0644 within hours — the writer is HA core's `Store` for config entries, which is not `private` — so the host container watchdog (`ha-vm-maintenance`) now re-tightens it every 10 min). `.storage/core.config_entries` was 0644 while `.storage/auth` is 0600; it holds the TELUS password and tokens (HA-standard storage, but the mode is an anomaly). | `ls -l` on the HA config dir. | `chmod 600`; watch whether HA rewrites it 0644 and find the writer if so. | S |

## B. Media pipeline (design change, needs a maintenance window)

| # | Item | Evidence | Options | Effort |
|---|------|----------|---------|--------|
| B1 | **DONE 2026-11-12** (option (a), muxer in-graph: matroskamux first, replaced by mpegtsmux the same day because Matroska cannot take a mid-session SPS change — see CHANGELOG "MPEG-TS instead of Matroska" for the four live-only traps: buffer lists vs the heartbeat probe, PID-named pads, SPS/PPS before the first IDR, audio-before-video in the probe window; audio decoded/mixed and re-encoded into the mux (see B3), ffmpeg `-f mpegts`; plus arrival-time RTP re-stamping and a per-track smoothing clock because the camera's RTP clock is frame-count based and its Wi-Fi delivery is bursty; measured 19.3 PTS-s = 19.5 wall-s, spacing 20-50 ms, 0 ffmpeg warnings). ~~Video timestamps are fabricated at a fixed 19 fps.~~ A raw Annex-B pipe carries no PTS; ffmpeg 5.1 stamps every frame from the SPS VUI (`time_scale=38000, num_units_in_tick=1000`) and the `-framerate 30` flag is overridden. The camera really delivers 14–30 fps, so recordings run fast or slow against their (wall-paced) audio, Frigate's 10 s segments hold 10·real_fps/19 s of playback, and ffmpeg's interleaver held one stream back by up to 10 s (now bounded to 1 s by `-max_interleave_delta`). | `ffprobe -show_packets` on the published RTSP: 150 of 151 PTS deltas = 0.052622 s while the arrival rate measured 22.9 fps. `-use_wallclock_as_timestamps 1` was tried 2026-11-12 and rejected: with the 1 MiB pipe ffmpeg drains bursts and stamps a whole burst identically (storm of "Non-monotonous DTS"). | **(a)** Mux in GStreamer and carry the jitterbuffer PTS: `matroskamux streamable=true ! queue leaky=downstream ! fdsink` into ffmpeg `-f matroska`, audio as raw PCM or `opusparse` into the same mux (removes the second pipe and the Python audio writer; startup needs the audio pad before the header, or an `audiotestsrc wave=silence ! audiomixer` guarantee). **(b)** Drop ffmpeg: `apt-get install gstreamer1.0-rtsp` and publish with `rtspclientsink` (Opus end-to-end, or `voaacenc` for AAC); removes the child process and the kill/EOF machinery. **(c)** Spike: HA's go2rtc 1.9.x has `webrtc:` source `#format=kinesis` (used for Ring); the bridge would shrink to a URL signer. Add a timestamp-contract test first (see tests/). | M / M-L / L |
| B2 | **OBSOLETE 2026-11-12** (fdsink + per-track leaky queues in C replaced the Python write path). ~~Dedicated writer thread with a GOP-aware bounded deque~~ instead of writing on the depayloader's streaming thread. Only worth it if B1(a)/(b) are not done; with them the `queue leaky=downstream` does it in C. | `_on_sample` runs on the GStreamer streaming thread; a stall of `PIPE_WRITE_TIMEOUT_SEC` back-pressures the jitterbuffer. Mitigated 2026-11-12 (1 MiB pipe, 0.5 s bound, IDR wait after a drop). | — | M |
| B3 | **DONE 2026-11-12** (audio decoded into a live `audiomixer` with a silence source and re-encoded, so the audio pad never pauses; `force-live` does not exist in GStreamer 1.22 and `latency`/`min-upstream-latency` were tested and do not help; a video pause still stalls both, which is the stale-watchdog case anyway). ~~mpegtsmux~~ (GstAggregator, no `get_next_time`) waits for *every* pad before it emits anything: when the camera pauses one track (video pauses of 4-7 s during Wi-Fi bursts were seen on 2026-11-12 with audio still flowing) the other track stalls with it, and past 8 s the stale watchdog restarts the session. Harmless so far, but a sustained one-track pause means a reconnect instead of a one-track stream. Options: `aggregator::force-live` + a basetsmux timeout (needs a GStreamer with `get_next_time` for basetsmux), or two pipes into ffmpeg (video TS + audio TS, `-copyts`) so ffmpeg's interleaver handles the gap. `/health.last_au_age_s` shows which track starved. | per-track ages in `/health`; `stale (no frames …)` while one `last_au_age_s` stays small |
| B4 | **DONE 2026-11-12** (host container watchdog in `ha-vm-maintenance`: 0 fps for `FRIGATE_CAPTURE_DEAD_MIN` 5 min + source answers ffprobe → `docker restart frigate`, cooldown 30 min, urgent push). ~~Frigate~~'s doorbell capture process can die for good after a bridge session rotation (seen twice on 2026-11-12: `capture_pid` alive, `camera_fps 0`, `ffmpeg_cpu 0`, only `docker compose restart frigate` revives it). A small HA automation/watchdog could restart Frigate when `camera_fps` is 0 for > 5 min while `binary_sensor.…_bridge_stream` is on. Rotations are rarer now (MPEG-TS survives SPS changes), which is the real fix; this is the safety net. | Frigate `/api/stats` doorbell `camera_fps` |

## C. Observability / UX (integration side)

| # | Item | Proposed change | Effort |
|---|------|-----------------|--------|
| C1 | **DONE 2026-11-12** (0.13.0: `binary_sensor.<camera>_bridge_stream` + `sensor.<camera>_bridge_reconnects`). ~~Nothing in Home Assistant reflects bridge health.~~ Leaks and a 27 h outage were invisible except in Frigate recordings and docker logs. | Poll `{bridge_url}/health` every 30 s from the coordinator: `binary_sensor.<camera>_bridge_stream` (device_class connectivity; on = reachable and this device's session `healthy`) with attributes `secs_since_frame, reconnect_attempts, reconnects_total, gave_up, nack_negotiated, audio_fallback, video_drops, audio_drops, fds, ffmpeg_children, wedged_sessions, version`; `sensor.<camera>_bridge_reconnects` (total_increasing). All fields exist in `/health` since 2026-11-12. | M |
| C2 | **DONE 2026-11-12** (0.13.0). `camera.py` ignored `started=false` in the `/start` response and its error lines carry no device id or bridge URL. | Warn when `started` is false (`reused` too); prefix the three error logs with device_id and bridge_url; document the 45 s HA timeout vs the bridge's 12 s wait. | S |
| C3 | **DONE 2026-11-12** (flows probe `/health`; README "Deploying next to Home Assistant" covers the override, loopback and moving off 8554). Bridge URL was never validated in the config flow; `LAN_IP` unset is the #1 support issue (CHANGELOG 0.7.1) and the compose override's semantics are undocumented. | `GET {bridge_url}/health` in both flows with a clear error string; README paragraph on `docker-compose.override.yml` (auto-merged, gitignored, `docker compose config` shows the result) and on moving MediaMTX off 8554. (Bridge-side startup warning for a loopback `RTSP_READ_BASE` added 2026-11-12.) | S |
| C4 | **DONE 2026-11-12** (always one audio track: the mixer's silence source stands in whenever the camera sends none; `audio_source` in `/health` and HA says which). ~~Audio fallback~~ (video-only after `AUDIO_FALLBACK_AFTER` failed reconnects, or after `PAD_SETTLE_MS` without an audio pad) changes MediaMTX's track count under running readers, so go2rtc/Frigate must reconnect and recordings silently lose sound. | Log it at WARNING (done) and surface `audio_fallback` in HA (C1); consider keeping a silent AAC track in video-only mode so the track count never changes. | S/M |
| C5 | **DONE 2026-11-12** ("Verifying the bridge" section, tuning table complete incl. the new knobs as of that day; brought up to date again by the 2026-11-17 audit, ARCHITECTURE.md pipeline and audio text rewritten). ~~README still lacks~~ a "Verifying the bridge" section: a healthy `/health` body annotated, the three failure signatures (`secs_since_frame` > 8, `gave_up`, `wedged_sessions` > 0 / `ffmpeg_children` > sessions, MediaMTX "no one is publishing"), the `answer rtcp-fb … nack, nack pli` line, the `SIGUSR1` stack dump, and "Docker marks unhealthy but never restarts; pair with a watchdog". Tuning table should list `ENABLE_AUDIO, AUDIO_GAIN_DB, AUDIO_FALLBACK_AFTER, WATCHDOG_INTERVAL_SEC, RTSP_PUBLISH_BASE, RTSP_READ_BASE, BRIDGE_PORT, BRIDGE_HOST, MAX_SESSIONS`. `docs/ARCHITECTURE.md:100` still says audio is not muxed. | Docs only. | S |

## D. Image / build

| # | Item | Proposed change | Effort |
|---|------|-----------------|--------|
| D1 | **DONE 2026-11-12** (what is doable without dropping ffmpeg): base pinned by digest, `-libav` dropped, `-ugly` moved to a `test` build stage (runtime 1137 MB vs test 1141 MB — it was never the size problem). The remaining ~1.1 GB is ffmpeg's libav libraries; only B1 option (b) would change that. Image is 1.14 GB; `gstreamer1.0-libav` and `-plugins-ugly` are not in the data path (`x264enc` from -ugly is used only by the test suite), Mesa/VA-API/GTK are pulled transitively and unused. Base image unpinned. | Drop `-libav`; move `-ugly` to a test stage or keep it for tests only; `FROM debian:bookworm-slim@sha256:<digest>` (pin by digest, not per-package versions, so security point releases still apply). ~400–500 MB saved. | S |
| D2 | **DONE 2026-11-12** (60 s). Compose `healthcheck.start_period: 20s` is shorter than `STARTUP_GRACE_SEC=25`; `/health` can now return 503. | `start_period: 60s`. | S |

## E. Integration code hygiene (low)

| # | Item | Proposed change |
|---|------|-----------------|
| E1 | **DONE 2026-11-12** (0.13.0). `download_clip` took a free-form `folder`; `_prune` deletes every `*.mp4` older than `keep_days` under the save folder (a save folder of `/media` would prune unrelated files). | Constrain under the media root with `os.path.commonpath`; prune only files matching the bridge's own `^\d{8}_\d{6}_.*\.mp4$`. |
| E2 | **DONE 2026-11-12** (`file` dropped; response shape confirmed live as `{"body": {"streamingUrl": …}, "returnCode": …}`, `_find_url` reads that field first). `clips.py` remux `-protocol_whitelist` included `file`; `api.py._find_url` takes the first http(s) URL anywhere in the JSON. | Drop `file`; read the known field once the response shape is confirmed. |
| E3 | **DONE 2026-11-12**. `TelusAuthError`/`TelusApiError` embedded full response bodies in exceptions that are logged at WARNING. | Log `list(data)` / `text[:200]`. |
| E4 | **DONE 2026-11-12**. `camera.py:3` docstring said `kvs_bridge/` (directory is `gst_bridge/`). | Fix the path. |

## Ruled out (checked)

- TLS verification is not bypassed anywhere (websocket-client defaults, boto3 default verify, HA's shared session).
- No credentials in bridge logs or `/health`; signed WSS URL and TURN URIs are never logged.
- Hard-coded vendor gateway key / client id / User-Agent are the mobile app's public values, not operator secrets.
- Frigate's `connection_quality: unusable` on 2026-11-12 came from HA restarts and bridge redeploys, not bridge stalls.

## Operational notes learned while applying A1/A2 (2026-11-12)

- go2rtc's `PUT /api/streams` **persists the new source into go2rtc.yaml** and
  rejects sources containing spaces (the ffmpeg `#raw=-vf crop=...` form); the
  only runtime path for such a stream is editing the file and restarting the
  process. The `/config/go2rtc-1.9.9` process that owns 1984/9554 is launched
  and respawned by the **WebRTC custom integration** (custom_components/webrtc),
  not by HA core's go2rtc component (whose bundled binary fails to bind 1984 and
  sits idle on 18554/18555). Killing the WebRTC one is safe: it respawns in ~2 s.
- Integration code changes need a **full HA restart**; a config-entry reload
  re-runs the already imported modules.

## Observed camera behaviour (2026-11-12, for whoever touches timing next)

- RTP timestamps increase by 90000/19 per frame regardless of the real frame
  rate (14-30 fps by light); the SPS VUI claims a fixed 19 fps too.
- Wi-Fi delivery is bursty: tcpdump of the doorbell's flow (10.13.38.212 ->
  bridge, direct LAN candidate) shows 2-6 frames within 2 ms then 200-500 ms
  gaps, keyframes as ~13-packet bursts every second. rtpjitterbuffer in slave
  mode cannot cope with the clock-rate error (re-syncs every ~3 s).
- The Opus RTP clock is sample-accurate; it is still smoothed the same way so
  both tracks share one timebase.
- The "brief slow motion after a ~1 s stall" residual noted here on
  2026-11-12 was superseded on 2026-11-17 by the steady presentation clock, see
  CHANGELOG.

## Incident 2026-11-12 08:04Z: doorbell offline (camera side)

- Session published 06:15:58Z streamed continuously for 108 min, then MediaMTX
  saw the publisher go silent (i/o timeout 08:04:32Z). From then on: signaling
  reachable (offers sent, 43 of 806 answered), ICE never completed, no media.
- Camera facts: ARP for 10.13.38.212 failed at 14:05Z; later pings 10 % loss
  with 60-2000 ms RTT on the LAN; cloud connectivity flipping every 30-60 s;
  Wi-Fi RSSI (-61) and temperature (46 C) last reported 05:14Z. The living
  room camera (other bridge) was fine throughout: not a host/network issue.
- Resolution: the doorbell is MAINS powered (owner), so not a battery issue.
  A power cycle at ~15:17Z brought it back: pings 5 ms / 0 % loss, session up
  at 15:19:03Z, Frigate at 5 fps by 15:20Z. Cause was the camera's Wi-Fi link
  (RSSI -61 dBm at its last report, 1-2 s LAN round trips while degraded). If
  it repeats: check the access point it joins, channel/interference, doorbell
  firmware. Recovery after the camera returns takes up to RESTART_BACKOFF_SEC
  (120 s) because the bridge had given up.

## 2026-11-17 audit

Source: a whole-repo audit on 2026-11-17 (integration, `gst_bridge/`, tools,
docs). F-rows were verified against the code before being listed; K-rows came
from a critic pass and were verified by whoever implemented them (K, not C:
C1 to C5 are section C above). Paths
without a directory are under `custom_components/telus_smarthome_plus/`. What changed
and why is in CHANGELOG "[0.15.0]"; the fixes that came out of the review of
that work are folded into the rows. DECLINED = judged not worth doing at
this load (one household, 1-2 cameras), with the reason; it does not mean
unwanted.

| # | Item | Status |
|---|------|--------|
| F1 | Nothing re-opened the bridge session after give-up or a bridge restart | DONE (`camera.py`: re-posts `/start` from the bridge-health poll for every enabled camera that TELUS reports online and that has no healthy bridge session, opened through HA or not; at most one per 300 s, one per 150 s once the bridge reports `gave_up`, and a `/start` refused at connect does not count; `tests/test_entities.py`) |
| F2 | One failed re-login stopped polling forever | DONE (`api.py`: a 4xx on the login POST except 408/429 is a rejection, latched so nothing further is sent to TELUS until reauth or reload; any other failed login step (408/429/5xx, timeout, connection error) is an outage with a 5 min login cooldown per username that outlives the client, so setup retries do not shorten it. `config_flow.py`: reauth step; `tests/test_api.py`) |
| F3 | Request timeouts escaped as bare `TimeoutError` | DONE (`api.py`) |
| F4 | No test for the refresh-and-retry path | DONE (`tests/test_api.py`, 11 tests; needs aiohttp, run it in the bridge's test image as README "Verifying the bridge" shows) |
| F5 | Clip still being recorded was saved truncated | DONE (`clips.py`) |
| F6 | Options flow accepted a save folder that every save refused | DONE (`config_flow.py`, string `outside_media`) |
| F7 | `ConfigEntryAuthFailed` raised with no reauth step | DONE (`config_flow.py`, `strings.json`, `translations/en.json`; options reload through `OptionsFlowWithReload`, so reauth reloads the entry once). Not run end to end: needs a rejected password in a running HA |
| F8 | Media browser clip times in the process time zone | DONE (`media_source.py`) |
| F9 | Rapid video-event toggles reverted each other | DONE (`switch.py`) |
| F10 | Reconnect counter reset by the pad-link healthy window | DONE (`gst_bridge/telus_gst_bridge.py`: `is_proven()`). Side effect accepted by the finding: a MediaMTX or publish-side outage past about 45 s ends in give-up; the integration then posts `/start` every 150 s, so the stream can stay dark up to about 3 minutes after the fault is gone |
| F11 | Overlapping `/start` calls left an orphan session | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F12 | Video-only fallback left a recovered stream silent | DONE (`gst_bridge/telus_gst_bridge.py`: fallback deleted) |
| F13 | `_Pll` ran ahead of arrival after a 2-8 s outage | DONE (`gst_bridge/telus_gst_bridge.py`: resync clears the rate window). The backlog-after-stall case (up to ~1.3 s behind) is unchanged, as the finding states |
| F14 | Audio fallback outlived its reason; README default wrong | DONE (same change as F12; README row deleted) |
| F15 | Watchdog and `/start` state machine had no test | DONE (`gst_bridge/tests/test_bridge.py`, `_watchdog_tick()` extracted) |
| F16 | Timestamped override backup not ignored by git | DONE (`.gitignore`: `gst_bridge/docker-compose.override.yml*`). The stale backup file itself sits in the main checkout and was not deleted |
| F17 | README tuning table disagreed with the code | DONE (`README.md`) |
| F18 | README default for `AUDIO_FALLBACK_AFTER` wrong | DONE (`README.md`: row removed with the knob, F12) |
| F19 | README pointed at a clips dump file no longer written | DONE (`README.md`; `last_devices_raw` removed in `api.py`) |
| F20 | README still described a ~10 min session cap | DONE (`README.md`; comment in `gst_bridge/telus_gst_bridge.py`) |
| F21 | Env vars, an endpoint and `/health` keys undocumented | DONE (`README.md`) |
| F22 | `STOP_TIMEOUT_SEC` documented default never effective | DONE (`README.md`: floor stated) |
| F23 | README troubleshooting pointed at the removed dump file | DONE (`README.md`) |
| F24 | Same troubleshooting step as F19/F23 | DONE (`README.md`) |
| F25 | README test command ran the module baked into the image | DONE (`README.md` and the docstring of `gst_bridge/tests/test_bridge.py`: both mount the working-tree module) |
| F26 | Version badge and changelog sections out of step with the manifest | DONE (`README.md`: hard-coded version badge removed; `CHANGELOG.md`: sections 0.13.0 and 0.14.0, a note for 0.8.0-0.12.0) |
| F27 | README bridge reference behind the code (clock, knobs, endpoint) | DONE (`README.md`) |
| F28 | Six icon files were unreferenced byte-identical copies | DONE (root `brand/` and the component-root `icon.png` / `icon@2x.png` deleted) |
| F29 | No lock or cooldown on token refresh | DECLINED (no wrong result at this load; concurrent refreshes self-heal) |
| F30 | `_store_token` wiped the token before validating | DONE (`api.py`) |
| F31 | Two errors embedded the full response body | DONE (`api.py`) |
| F32 | Dead API surface (unused methods, never-read attribute) | DONE (`api.py`, `const.py`) |
| F33 | Client and `const.py` carried code for endpoints nothing calls | DONE (`api.py`, `const.py`; the unused endpoints are kept as a comment block in `const.py`) |
| F34 | `bridge_stream` attributes rewritten by the recorder every 30 s | DONE (`binary_sensor.py`: three attributes unrecorded; the per-poll state rows remain, as the finding says) |
| F35 | Live view failed on a TELUS error with a healthy bridge session | DONE (`camera.py`) |
| F36 | Camera advertised STREAM without a bridge; stale docstring | DONE (`camera.py`) |
| F37 | Two ffmpeg writers on one `.part`; cancelled download left ffmpeg running | DONE (`clips.py`: one module-level lock; ffmpeg killed and its `.part` removed on timeout or cancellation) |
| F38 | Always-failing clip retried every 5 min forever | DONE (`clips.py`: 3 tries, then a 6 h pause, then 3 more; `tests/test_entities.py`) |
| F39 | 26 unused constants in `const.py` | DONE (`const.py`, `api.py`) |
| F40 | Settings GET failure on the first poll hid the AI toggles | DONE (`coordinator.py` WARNING, `switch.py` listener) |
| F41 | Device-command failures surface as raw exceptions | DECLINED (the error still reaches the user; only its wording differs) |
| F42 | Doorbell ring had no freshness check | DONE (`event.py`: a press older than 180 s is not fired; `tests/test_entities.py`). Unconfirmed: that `/chime` carries `timestamp` in epoch ms. Needs one captured `/chime` payload from the cloud; without the field, or with a value below 1e12 (epoch seconds), the check does nothing and rings fire as before. A millisecond timestamp that does not move with the press (a last-update time, say) would suppress every ring: after deploy, a WARNING "not fired as a ring" for a press that just happened means exactly that |
| F43 | Speculative light/lock/plug platforms | DONE (`light.py`, `lock.py`, `TelusSwitch`, the capability helpers in `entity.py` and the `CAP_*` constants deleted; `Platform.LIGHT` / `Platform.LOCK` dropped). Precondition checked in the live entity registry on 2026-11-18: 26 entities (14 switch, 4 sensor, 4 binary_sensor, 2 select, 1 camera, 1 event), no light or lock, no unique id ending in `_switch`, `_light` or `_lock` |
| F44 | `async_timeout` imported but not declared; `aiohttp` declared needlessly | DONE (`manifest.json` requirements emptied; `api.py`, `config_flow.py`, `camera.py` and `bridge_health.py` use `asyncio.timeout`) |
| F45 | Offset-less clip timestamp raised `TypeError` | DONE (`media_source.py`) |
| F46 | Clip id unescaped into the TELUS API path | DONE (`media_source.py`: guard at the only free-text caller) |
| F47 | Dead leftovers in `media_source.py`; second device filter in `clips.py` | DONE (`media_source.py`, `clips.py`) |
| F48 | AI Detect/Notify switches never created after a failed first GET | DONE (`switch.py`) |
| F49 | ARCHITECTURE 'Known limits' stale | DONE (`docs/ARCHITECTURE.md`; the on-demand item stays, it is a real limit) |
| F50 | ARCHITECTURE and README contradicted the code and each other | DONE (`docs/ARCHITECTURE.md`, `README.md`) |
| F51 | ARCHITECTURE and BACKLOG pointed at replaced designs | DONE (`docs/ARCHITECTURE.md`, this file: B1 note, clock residual) |
| F52 | Tracked compose left MediaMTX's unused listeners open | DONE (`gst_bridge/docker-compose.yml`: RTMP/HLS/WebRTC/SRT off) |
| F53 | Healthcheck hard-codes 127.0.0.1:8787 | DECLINED (only breaks for binds nobody runs or is told to run) |
| F54 | Give-up backoff skipped when the thread had exited | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F55 | `get_ice_servers` used boto3 default timeouts | DONE (`gst_bridge/telus_gst_bridge.py`: 5 s, 2 attempts) |
| F56 | Live-config region not validated; non-string endpoint gave 500 | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F57 | Boolean env flags parsed by two rules | DONE (`gst_bridge/telus_gst_bridge.py`: `_env_flag`) |
| F58 | Watchdog error handler logged no traceback | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F59 | Dead state on the session | DONE (`gst_bridge/telus_gst_bridge.py`; `read_url` left, as the finding advises) |
| F60 | `PAD_SETTLE_MS` timer existed only for a log line | DONE (`gst_bridge/telus_gst_bridge.py`: deleted) |
| F61 | Arrival table entry poisons the same sequence number one wrap later | DECLINED (`_Pll` already absorbs a stale arrival; not reproduced) |
| F62 | `/health` could not tell an armed gap gate from an unparsed SPS | DONE (`gst_bridge/telus_gst_bridge.py`: `gap_gate_armed`) |
| F63 | Comments described pipelines that no longer exist | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F64 | `H264_GAP_GATE` re-implemented `_env_flag` | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F65 | Comments and README still described Matroska | DONE (`gst_bridge/telus_gst_bridge.py`, `README.md`) |
| F66 | Bridge comments described removed designs | DONE (`gst_bridge/telus_gst_bridge.py`) |
| F67 | Finished arrival-histogram investigation still on the hot path | DONE (`gst_bridge/telus_gst_bridge.py`: nicesrc half removed, `jb_in` kept) |
| F68 | `_Pll` tunables split between arguments and class constants | DECLINED (no wrong result; reader convenience only) |
| F69 | Test docstring said to run in the runtime image | DONE (`gst_bridge/tests/test_bridge.py`) |
| F70 | Kill tests passed even if the child survived | DONE (`gst_bridge/tests/test_bridge.py`) |
| F71 | Start-gate test never exercised the IDR check | DONE (`gst_bridge/tests/test_bridge.py`: two asserts; the caps change turned out cosmetic) |
| F72 | Declared minimum HA version lower than what the code imports | DONE (`hacs.json`, README badge: 2025.8, the release that added `OptionsFlowWithReload`, which `config_flow.py` imports; tested on 2026.11.0 only) |
| F73 | `fetch_clips.py` drifted from the integration's clip logic | DONE (`tools/fetch_clips.py`: exit code, 'not available' message, protocol whitelist; the `latest` pick is left, no wrong-order case is known) |
| F74 | `login_test.py` wrong profile level, false SUCCESS, printed secrets | DONE (`tools/login_test.py` deleted, as the finding proposes) |
| K1 | Options flow could not clear bridge URL, token or save folder | DONE (`config_flow.py`: `suggested_value`). Not verified: needs someone to clear a field in the options form of a running HA |
| K2 | Auto-light select read `mode` but wrote `modes` | DONE (`select.py`: takes whichever of `modes` and `mode` holds an option; `tests/test_entities.py`). Unconfirmed which key the camera reports: needs one device-list payload with `/spotlight` or `/ir_sensor` after a change |
| K3 | Still image depends on a go2rtc at 127.0.0.1:1984 | DECLINED (this deployment has that stream; the proposed ffmpeg-per-poster replacement costs a cloud call per image). Docstrings corrected in `camera.py` |
| K4 | Login POST treated every non-2xx as bad credentials | DONE (`api.py`: 4xx except 408/429 = rejection, 408/429/5xx = gateway outage; see F2) |
| K5 | `_kill_ffmpeg` freed the fd number while fdsink still wrote to it | DONE (`gst_bridge/telus_gst_bridge.py`: `/dev/null` held on the number) |
| K6 | `services.yaml` described `send_command` wrongly | DONE (`services.yaml`) |
| K7 | Tokens written to the config entry only at setup | DECLINED (the premise needs TELUS to rotate refresh tokens, which nothing shows; the fix would force a full password login on every start) |
| K8 | Camera test copied into five files | DONE (`entity.py`: `is_camera()`) |

## 2026-12-20 upstream refresh

The parent repository (akramercury/telus-smarthome-ha) is unchanged at 0.7.1, the
fork's merge base, so there was nothing to take from it. MediaMTX went to 1.22.1
the same day (CHANGELOG 0.15.1). The integration has no Python requirements.

| # | Item | Status |
|---|------|--------|
| L1 | Bridge still on Debian 12 (bookworm, oldstable): GStreamer 1.22.0, ffmpeg 5.1.9, Python 3.11.2 | **OPEN.** Tried on `debian:trixie-slim` (GStreamer 1.26.2, ffmpeg 7.1.6, Python 3.13.5, python3-aiohttp 3.11.16). The bridge suite passes 40/40 there and the integration suite 20/20, but against the real doorbell (2026-12-20 19:39:50-19:41:28 UTC, image stamped b3148c8, then rolled back) the session looked healthy and was not: SDP answer normal (`nack`, `nack pli`), both pads added, `/health` `healthy: true`, `secs_since_frame: 0.0`, yet after 80 s `rtp_restamped` was 1,697 and `video_bytes` 1.35 MB. Bookworm on the same camera minutes later: about 460 RTP packets/s and 475 kB/s of video. MediaMTX's SDP for the path had no `sprop-parameter-sets`, ffprobe read `h264, profile unknown, 0x0`, Frigate 0 fps. Ruled out offline, each on both images with identical results: ffmpeg 7.1 publishing an SPS-fronted TS; `VIDEO_BRANCH` + `MUX_CHAIN` on 20 s of this camera's own H.264 (SPS, PPS in front of every IDR, one IDR per 30 frames); the real `GstSession` (gates, `_Pll`, its ffmpeg) fed that recording paced at 30 fps with arrival-time stamps, published to a scratch MediaMTX. So the fault is in what only the camera exercises: webrtcbin / rtpbin / libnice 1.26 receiving from KVS (candidates: RTX or NACK handling, the jitterbuffer holding packets, RTCP feedback the camera throttles on). **Not captured during the trial and needed next time:** `arrival_hist.jb_in` (do the packets reach the jitterbuffer at all?), `GST_DEBUG=rtpjitterbuffer:5,rtpsession:5,webrtcbin:5` to the `/tmp` tmpfs, and the selected ICE candidate pair. Each attempt darkens the doorbell for the length of the trial. No deadline pressure: bookworm has LTS security support until mid-2028. |
| L2 | `/health` reported `healthy: true` with almost no video for 80 s | **OPEN (found with L1).** The heartbeat is the probe on fdsink's sink pad, and the mixer's silence track keeps buffers flowing through the muxer while the video is starved, so neither the stale watchdog nor `healthy` saw it. Proposed: a per-session video byte-rate floor (for example under 20 kB/s over 30 s once `_kf_seen`) as a `degraded` reason and a stale condition. Not done here: the threshold needs this camera's night-time minimum from real traces first. |
| L3 | hassfest: manifest key order, brand image names and sizes | DONE (0.15.1: keys sorted; `logo.png` 640x180, `logo@2x.png` 1280x360; `icon.svg` moved to `docs/`). `Invalid integrations: 0` with `ghcr.io/home-assistant/hassfest` of 2026-12-20. |
| L4 | Integration against Home Assistant 2026.12.3 | DONE, no change needed: deployed copy byte-identical to the repository, no deprecation or error line from it across two restarts, every module imports on 2026.12.3 (Python 3.14.10), `tests/` 20/20 in that image. |
| L5 | Debian base digest two point releases behind | DONE (0.15.1: `bookworm-slim` digest refreshed; 37 packages newer than the image deployed since 2026-11-18, among them libc6, libexpat1, zlib1g, libde265; GStreamer, ffmpeg and libnice unchanged). |
