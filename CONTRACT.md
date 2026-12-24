# Aura — wire contract (v0.1, frozen 2026-11-04)

Every lane implements against THIS document. Do not change it without the orchestrator's
agreement: L1 (capture/server), L2 (viz page), L3 (desktop), L4 (hooks/mood) are built in
parallel and only the contract keeps them compatible.

## 1. Server

- Bind `127.0.0.1` only, port **0** (ephemeral, random per process). Never a fixed port.
- Reject any request whose `Host` header is not `127.0.0.1:<port>` or `localhost:<port>`
  (DNS-rebinding guard). Reject unknown paths with 404.
- Token: 32-byte urlsafe random, written to `<HERMES_HOME>/aura/token` mode 0600, regenerated
  on every process start. Never log it, never print it in tool output. Mask it in any preview
  (use `redact.py`).
- Auth: `Authorization: Bearer <token>` for HTTP; `?token=<token>` for the WebSocket only
  (browsers cannot set headers on WS). A missing/incorrect token is 401, never a redirect.
- `GET /healthz` → `{"ok": true, "version": "0.1.0", "pid": <int>, "capture": "pipewire"|"pulse"|"wasapi"|"none", "rate": 48000, "clients": <int>}`
- `GET /api/state` → the newest feature frame (§3) plus `{"enabled": bool, "mood": <mood>, "intensity": <0..1>, "preset": <str|null>, "reduced_motion": bool, ...}`. Cheap; safe to poll at ≤4 Hz.
- `GET /api/presets` → `{"presets": [{"name": <str>, "family": <str>, "strobe": <bool>}], "default": <str>}`
- `GET /api/config` → `{"intensity": <0..1>, "reduced_motion": bool, "capture": <backend>, "theme_opt_in": bool}`
- `POST /api/control` body `{"enabled"?: bool, "intensity"?: 0..1, "preset"?: <str|null>, "mood"?: <mood>}` → 200 `{"ok": true, "applied": {...}}`; 400 on bad types/out-of-range.
- `GET /api/stream` (WebSocket upgrade, token in query) → server pushes §2/§3 frames. Server closes with 1008 on bad token.
- All JSON is UTF-8, `Content-Type: application/json`. No CORS headers needed: the page is served by this same origin.
- **Static assets** (`/aura.js`, `/pcm-worklet.js`, `/presets.json`, `/vendor/*`) are served
  WITHOUT the token. A browser fetches `<script src>` itself and cannot attach an Authorization
  header, and rewriting every tag with `?token=` is brittle. They contain no secrets; every data
  endpoint and the WebSocket remain token-gated. Paths are whitelisted and confined to `web/`.

Port discovery for the desktop half goes through `dashboard/plugin_api.py` (§5) — never through a
fixed port, a lease file, or a watcher.

## 2. WebSocket frames

**Binary frame = PCM.** Exactly this layout, little-endian:

| offset | size | field |
|---|---|---|
| 0 | 4 | magic `AURA` |
| 4 | 1 | version `1` |
| 5 | 1 | flags (bit0 = silence) |
| 6 | 2 | header length `32` |
| 8 | 8 | sequence (u64, monotonic) |
| 16 | 8 | timestamp ms (u64, monotonic) |
| 24 | 4 | sample rate `48000` |
| 28 | 4 | sample count n |
| 32 | 4*n | float32 LE mono samples, nominal −1..1 |

Frames are ≤ 1024 samples (≈21 ms at 48 kHz). The page feeds them into an `AudioWorklet` and
into a **silent** graph (`gain 0` → destination) so Aura never makes sound. Drop, never queue,
when the socket is backed up.

**Text frame = JSON event.** `{"type": "features"|"mood"|"preset"|"config"|"error", ...}`

- `features`: `{"type":"features","seq":<int>,"ts_ms":<int>,"level":<0..1>,"bands":[8 floats 0..1],"onset":<bool>,"centroid":<0..1>,"flatness":<0..1>,"silence":<bool>}` — at most 10 Hz.
- `mood`: `{"type":"mood","mood":<mood>,"intensity":<0..1>,"ttl_ms":<int>,"seq":<int>}` — emitted on every transition and every 2 s while a non-idle mood holds. With `mood_reactive=false` the event also carries `agent_mood` (the raw activity, e.g. `thinking`) while `mood` itself stays `idle` (§9.5).
- `preset`: `{"type":"preset","name":<str>,"blend_ms":<int>}` — server-selected preset change.
- `config`: `{"type":"config", ...same as /api/config}` — pushed when control changes state.
- `error`: `{"type":"error","code":<str>,"message":<str>}` — e.g. `capture_lost`.

Client→server text frames are accepted and ignored except `{"type":"ping"}` → `{"type":"pong"}`.

## 3. Feature frame (analysis output)

`level` = RMS mapped to 0..1 on a −60..0 dBFS scale, clamped; `bands` = 8 octave-ish bands
(63/125/250/500/1k/2k/4k/8k Hz) normalized per-band by a slow AGC so a quiet passage still
moves; `onset` = transient detected this frame; `silence` = true when level < 0.02 for > 300 ms.
Analysis is local, in-memory, never written to disk, never sent off-machine.

## 4. Moods

`idle | thinking | tool | approval | error | streaming | done`. Semantics and caps live in
`aura_core/mood.py` (L4 owns it). Rules that every consumer must honour:

- `approval` and `error` are attention moods: intensity ≥ 0.6, but their pulse rate is capped at
  2 Hz and `ttl_ms` expires back to the previous mood (restore-on-clear), never latched forever.
- `done` is one short settle (≤ 1.5 s) then `idle`.
- When Aura is disabled or the page is gone, mood state must not survive: a fresh `/api/state`
  after re-enable starts at `idle`.
- Mood never changes the audio graph (Aura does not duck, pause, or play anything).

## 5. `dashboard/plugin_api.py` (port discovery)

The desktop half and the agent tool must never guess a port. This module is the single door:

- `GET /status` (through `/api/plugins/aura/status`) → `{"ok": bool, "port": <int|null>, "url": "<http://127.0.0.1:port/?token=…>", "capture": <backend>, "enabled": bool}`. The URL carries the token, so the desktop half can hand it straight to an iframe; the agent tool must redact it before showing it to the model.
- `POST /control` → forwards to the server's `/api/control`.
- The module imports the server module and asks it for its live port; it does not spawn a second server.

## 6. Failure behaviour (must be implemented, not described)

- No capture device → server still serves, `/healthz.capture == "none"`, features are all-zero
  with `silence: true`; the page shows a clear one-line message and falls back to accent-only.
- No WebGL / software GL → the page renders at reduced resolution and caps fps (see SPIKES.md S3),
  or shows the message if WebGL is absent entirely.
- Token mismatch → 401 / WS 1008, never a blank frame with no explanation.

## 7. Internal Python API (agreed between L1 and L4; import from `aura_core.server`)

The plugin glue and the desktop port-discovery module must not reimplement the server. L1
provides, in `aura_core/server.py`, module-level functions:

- `ensure_server() -> None` — start the server in a daemon thread if it is not running. Idempotent,
  never blocks `register()` for more than ~100 ms.
- `get_port() -> int | None` — live port, or `None` when the server has not started.
- `publish_mood(mood: str, intensity: float, ttl_ms: int) -> None` — queue a mood transition for
  connected pages; no-op when there are no clients. Must never raise into a hook.
- `publish_config() -> None` — push the current config after a control change.
- `stop_server() -> None` — clean shutdown: close sockets, join threads, leave no process/port.

L4 calls only these. L1 must keep them safe to call from any thread, and must make every one of
them swallow-and-log exceptions (a broken capture must never break an agent turn).

### 7.1 Single server per `HERMES_HOME`

Only one Python process/module copy serves a given `HERMES_HOME`. Leadership is elected with
`fcntl.flock(LOCK_EX | LOCK_NB)` on `<HERMES_HOME>/aura/server.lock` (0600), and the fd is held for
the server's lifetime. Because `flock` is per open file description, two copies of the module inside
one process also exclude each other.

- The leader binds the socket, starts capture, writes `<HERMES_HOME>/aura/token`, and advertises
  itself in `<HERMES_HOME>/aura/lease.json` (0600, atomic replace):
  `{"pid", "port", "token", "started", "capture"}`. The token is never logged.
- A follower does not bind or capture. `get_port()`, `get_token()` and `get_capture()` return the
  leader's values from `lease.json`, but only while that `pid` is alive; otherwise they return
  `None` / `"none"`.
- `ensure_server()`, `get_port()` and every publish retry the lock at most once per 2 s; if the
  leader has died, the follower acquires the lock and becomes the new leader (new token, new lease).
- `stop_server()` releases the lock and removes `lease.json` only when the lease belongs to this
  process/token.
- Follower forwarding: `publish_mood` POSTs `{"mood","intensity","ttl_ms"}` to the leader's
  `POST /api/mood`; `publish_config` POSTs `{}` to `POST /api/config/push`. Both use the bearer
  token, run in a daemon thread with a 0.5 s timeout, and swallow every error (a hook never blocks
  or raises). The leader's handlers call the local `publish_mood` / `publish_config`.

## 8. Non-goals for 0.1

Playback, music sources, DJ voice, multi-device sync, cover art, recording to disk, network
audio. Aura only listens to what the machine is already playing.

## 9. Display controls (additive, 2026-11-05)

Additive to §1/§2/§4. No existing field changed meaning. New config keys are persisted in
`<HERMES_HOME>/aura/config.json`, returned by `/api/config` and `/api/state`, carried in every
`config` event, and accepted by `POST /api/control` (400 on bad type/range, same style as
`intensity`).

### 9.1 Keys

| key | type | default | validation |
|---|---|---|---|
| `opacity` | number 0..1 | 0.25 | non-numeric/bool -> `opacity_must_be_number`; outside 0..1 -> `opacity_out_of_range` |
| `behavior` | `"calm"` \| `"balanced"` \| `"intense"` | `"calm"` | non-string -> `behavior_must_be_string`; unknown -> `bad_behavior` |
| `mood_reactive` | bool | `true` | non-bool -> `mood_reactive_must_be_bool` |
| `accent_pulse` | bool | `false` | non-bool -> `accent_pulse_must_be_bool` |
| `auto_preset` | bool | `true` | non-bool -> `auto_preset_must_be_bool` |
| `reduced_motion` | bool | `false` | non-bool -> `reduced_motion_must_be_bool` |
| `motion` | `"designs"` \| `"both"` \| `"music"` \| `"agent"` \| `"agent_music"` | `"agent_music"` | non-string -> `motion_must_be_string`; unknown -> `bad_motion`; `designs` stays accepted (legacy) but is no longer offered in the desktop select |
| `idle_motion` | `"stop"` \| `"ember"` \| `"always"` | `"always"` | non-string -> `idle_motion_must_be_string`; unknown -> `bad_idle_motion`; accepted case-insensitively (§9.7) |

All defaults above are first-run only: a saved `config.json` keeps its own values and a
corrupt/missing key alone falls back to the default.

`/api/config` and `config` events additionally carry `behavior_profile` — the concrete mapping
below, so a page never has to guess. Corrupt/missing config values are coerced to defaults on
load; only `/api/control` rejects with 400.

### 9.2 Opacity

The page applies `opacity` to the visualizer canvas and computes the scrim from it. The canvas
never paints below 0.1 (`MIN_VISIBLE_OPACITY`): a saved 0 is a faint visual, not an unexplained
black stage, and the desktop controls ("Visual opacity", "Visual strength") start at 10%. The
stored value keeps the full 0..1 range the server accepts; only the painted strength is floored.
The silence fade to 0 is a deliberate pause and is unaffected. The scrim's
element opacity is `0.85 + 0.15 * opacity` (0.85..1.0) and its gradient alphas are multiplied by
the inverse of that opacity, so the scrim's effective contrast is never below the pre-opacity
behaviour at any user opacity, and neither layer is ever fully transparent. Text and control
chrome are separate elements and are not dimmed. Live application only; no restart, no reload.

### 9.3 Behaviour profiles

Measured parameters (also in `aura_core/behavior.py` and `web/aura.js`):

| parameter | calm | balanced | intense |
|---|---|---|---|
| intensity ceiling | 0.60 | 1.00 | 1.00 |
| pulse rate ceiling (Hz) | 0.0 (no hard pulse) | 1.0 | 2.0 |
| preset-family preference | organic | liquid | geometric |
| preset blend time (ms) | 2400 | 1200 | 600 |
| mood gain scale | 0.35 | 1.0 | 1.35 |
| strobe presets allowed | no | yes | yes |
| hard pulses | no (static wash) | yes | yes |

`calm` is the reduced-motion-safe profile: no strobe presets, the lowest ceiling and no hard
pulses; an attention mood still shows a static accent wash.

Hard invariants every profile keeps: attention pulse ≤ 2 Hz (the page additionally clamps
`pulse_hz_max` to 2), flash limiter ≤ 3 flashes/s, `done` settles to idle within 1.5 s,
restore-on-clear, and mood never touches the audio graph. `mood_reactive=false` makes the server
hold `idle` (no latched mood, no leftover pulse); `auto_preset=false` makes the page ignore
`preset` rotation events while manual presets (delivered through the `config` event) still
apply. All three toggles can be turned back on live without a reload.

### 9.4 Agent tool

`aura_control` forwards to `/api/control`, so `opacity` and `behavior` are settable by the agent
with no extra plumbing.

### 9.5 Motion source

`motion` selects what drives the visual. `both` and `music` keep their existing behaviour.
`agent_music` is the default. `designs` is legacy-accepted and behaves as designs-only.

- `agent`: the ambient designs drive the visual only while the agent is active. Agent activity is
  the RAW mood stream: `thinking`, `tool`, `streaming`, `approval`, `error`, and `done` until it
  settles. When the raw mood is `idle`, the canvas pauses (`pauseVisual()`).
- `agent_music`: moves while the agent is active (ambient designs) OR while real audio is playing;
  real audio wins when both are present. Paused only when the agent is idle AND the capture is
  silent.
- Resume is immediate on an active mood event (same tick, well under 1 s).
- Pause waits `AGENT_IDLE_GRACE_MS` = 2500 ms of raw idle so tool-call gaps do not flicker; any
  new active mood cancels the pending pause.
- The gate uses the raw mood independently of the mood visuals: `mood_reactive=false` forces the
  visual mood to `idle` but does not freeze `agent`/`agent_music`. Because the server rewrites the
  visual mood before publishing it, the mood event carries the raw activity as `agent_mood`; the
  gate reads that field when it is present.
- At page load, if `/api/state` (or the first events) reports an active mood, the visual starts
  moving. Disabled Aura behaves as before.

### 9.6 Active chats and intensity

The active-chat count read was removed at review. Aura reads no session count, so
additional chats do not change intensity. The `sessions` and `session_boost`
fields remain in config events, `/api/state`, and `/api/config` for compatibility;
they stay at `0` and `1.0`, respectively.

### 9.7 Idle motion (additive, 2026-11-10, plugin 1.0.0)

What the visual does between agent turns, when the mood is `idle` or `done`:

| `idle_motion` | render gain while idle/done | desktop label |
|---|---|---|
| `always` | unchanged (pre-1.0.0 behaviour, the default) | Keep moving |
| `ember` | `IDLE_EMBER_GAIN` = 0.06 — a low ember glow, never dark | Ember — a low glow |
| `stop` | 0 — the visual rests | Stop — go dark |

- Precedence: an attention mood (`approval`, `error`) always renders at full gain, whatever
  `idle_motion` says; the gate beats the `motion` source choice (`real` vs `ambient`).
- The gate multiplies the existing `realGain`/`ambientGain` crossfade (`MOTION_FADE_S`), so
  there is no second render path and no new audio node. A mood change re-eases the gate in the
  same tick; `snapshot()` exposes `idleMotion` and the live `idleGate()`.
- Default `always` means an existing install behaves exactly as before the key existed.

## 10. Silence gate (additive, 2026-11-05)

Butterchurn presets advance on their own internal clock as well as the audio, so a bright preset
keeps glowing after capture stops. Measured in muted headless Chrome: with silence-only PCM and
`features.silence=true`, 20 of 21 curated presets stayed lit (mean 24..155 of 255).

The page therefore treats audio as the thing being visualised, not as a garnish:

- `feedPcm()` and `features` events are the only sources of audio presence. A frame with
  `flags & 1` (silence) or `features.silence=true` does **not** count.
- After `SILENCE_MS` = 1200 ms with no audio presence, the canvas fades out over
  `SILENCE_FADE_MS` = 600 ms and its WebGL drawing buffer is cleared; `viz.render()` stops being
  called (the rAF loop keeps ticking but does nothing) and `snapshot().silent` becomes `true`.
- Any non-silent frame resumes rendering immediately at the user's `opacity`; no reload, no
  preset reload, and the mood/preset state is preserved across the pause.
- The gate is subordinate to `enabled` and to a hard blocker: when Aura is off or the GPU has
  fallen back, the canvas is hidden anyway.
- `__aura.sampleNow()` honours the gate (it clears instead of rendering), so a measurement never
  wakes a paused preset up.

Consequence for testing: a silence assertion is now a test of the gate, not of a lucky preset.
`tools/silence_probe.py` measures the whole curated set (21/21 dark, mean 0, lit 0.000).

## 11. Host safety (additive, 2026-11-08; backdrop removed 2026-11-18)

The visualiser, the film, and radio render in Aura's own iframe, inside a surface Aura owns: the
Right panel, the `/aura` page, or the floating watch window. The iframe is `position: absolute`
with `inset: 0` inside that stage (the panel's `.ap-stage`, the page's `.aura-stage`, or the watch
window's frame). It is not `position: fixed` over the host window, and the panel film has no z-index
above the pane. Radio plays in that iframe in every mode. This build does not append a backdrop
iframe to the host body, does not inject `#aura-glass`, and does not read or set host glass
attributes. The full-window visual returns when Hermes ships a backdrop area (#155903).

The accent pulse is opt-in and off by default. **Restore my theme** turns the accent pulse off,
clears the accent override through `setAccentOverride(null)`, restores the previous theme if Aura
changed it, and removes every effect Aura applied. Disposal does the same and also removes all
contributions, timers and listeners.

The desktop half contributes the settings page, the Right panel, the Aura page, the watch window,
the accent pulse, the titlebar theme probe and polling. Host `html`/`body`/root styles are never
written.

## 12. Capture gate (additive, 2026-11-10, plugin 1.0.0)

No recorder is opened unless the visual actually needs audio:

- A capture backend opens only while `enabled` is true **and** `motion` is one of `both`,
  `music`, `agent_music` (`server._audio_wanted()`). `designs` and `agent` never open one.
- The capture loop re-reads the config every `CAPTURE_GATE_S` = 0.5 s. Turning Aura off (or
  switching to an audio-free motion) closes the recorder within half a second and pushes a
  `config` event, because the open page still shows "no system audio"; switching back reopens
  it at once instead of waiting out `CAPTURE_RETRY_S` (10 s).
- A replaced recorder is always closed (`_swap_capture()`), so neither the gate nor the silent
  retry path can leak a device handle.

## 13. Cast (additive, 2026-12-23)

Aura renders in a browser from the PCM stream, so a screen that can run a browser with WebGL 2
can be a second Aura screen with no video encoding. Cast is opt-in at runtime and never
persisted: it dies with the server.

### 13.1 Receiver (LAN listener)

- Off by default. `POST /api/cast` `{"enabled": bool}` on the loopback server starts/stops a
  second HTTP listener bound `0.0.0.0:0` (ephemeral). Disabling, `stop_server()` and a server
  restart all close it; a restart also rotates the code. Port and code are never logged.
- Cast code: 8 characters from a 32-symbol unambiguous alphabet (A-Z without I/O, digits 2-9),
  40 bits, compared case-insensitively in constant time. It is a separate credential from the
  loopback token; neither opens the other listener.
- Receiver page: `GET /c/<code>`. The page reads the code from its own path as its token. Static
  assets are tokenless exactly as on loopback.
- LAN listener surface: `GET /c/<code>`, the static whitelist minus `player.html`, `GET
  /api/stream?token=<code>`, and `GET /healthz|/api/state|/api/config|/api/presets` with
  `Authorization: Bearer <code>`. On this listener `/healthz` carries only `{ok, capture, rate}`
  (no pid/version) and `/api/state` drops `audio_requests`/`audio_request` (they hold URLs and
  labels the visualiser never reads). Everything else is 404 and every `POST` is 403 `read_only`
  — a TV is a viewer, never a remote. The access log masks `/c/<code>` before redaction, and the
  port and code never appear in logs.
- Host guard: `Host` must be `<name>:<port>` where name is a local IPv4 address, `localhost`,
  or one of the machine's own hostnames; anything else is 403 `bad_host` (DNS-rebinding guard
  adapted to a non-loopback bind).
- Page behaviour (`/c/<code>`): chromeless full-bleed canvas, no scrim, painted at full strength
  (the opacity setting exists to keep chat readable); controls are unbound and `postControl` is
  a no-op. Without WebGL 2 the message is "This screen can't run Aura — WebGL 2 is required.";
  library-load and GPU-start failures get their own TV wording. The preset catalog is fetched
  absolutely (`/presets.json`) — a relative fetch resolves under `/c/` and 401s. A plain-http
  LAN page is not a secure context, so `AudioContext.audioWorklet` is undefined there:
  `initAudio` falls back to a silent GainNode when the worklet is unavailable (PCM drives
  Butterchurn from the ring buffer; the worklet only carries the muted on-host pass-through),
  and `feedPcm` skips the worklet port. The cast page mirrors the same config/mood/preset
  events and counts as a WS client for the capture gate.

### 13.2 Sender (optional)

- `aura_core/cast.py` imports `pychromecast` lazily. Without it the receiver URL still works in
  a TV browser; `sender.available` is false with a reason and the UI says so.
- Loopback API (main token only):
  - `GET /api/cast` → `{ok, enabled, port, code, url, urls, sender, devices, scanned_at,
    devices_error}`. `urls` has one entry per local IPv4 address, primary route first.
  - `POST /api/cast` `{enabled}` → start/stop the receiver (400 `bad_enabled`, 503 `bind_failed`).
  - `POST /api/cast/scan` → mDNS discovery through pychromecast's `CastBrowser` for the
    requested window (3 s; no connection is created; falls back to `get_chromecasts` +
    disconnect when those classes are absent); display devices only
    (`cast_type == "cast"`), cached for `/api/cast`.
  - `POST /api/cast/send` `{device: <uuid>, action: "start"|"stop"}` → launches DashCast with
    the receiver URL (`force=True`), quitting an already-running DashCast first so a new URL
    actually loads (pychromecast's `launch()` skips its callback when the app is active).
    DashCast sends no reply to `load_url`, so success means the receiver reported the app active
    within 4 s; otherwise `send_failed`. Every pychromecast client opened for the request is
    disconnected before it returns. `start` requires the receiver on (409 `cast_off`).
- DashCast opens the page on any Cast display. Measured on this LAN: a Chromecast reporting model
  `Chromecast` (Chrome 90 / Vivante GC1000) has WebGL 1 only and shows the page's message instead
  of Aura; a Lenovo Smart Display 10 (Android 8.1 / Chrome 90 / Adreno 506) has WebGL 2 and
  rendered Butterchurn with Aura-shaped audio levels at ~25 fps at 960×540 (non-black pixels,
  no GL errors).

### 13.3 Fire TV (SSDP discovery + ADB sender)

- Discovery also sends one SSDP M-SEARCH for `urn:dial-multiscreen-org:service:dial:1` in parallel
  with the Cast browser window (≤ 2 s). A responder whose description is a DIAL `tvdevice` (or names
  Amazon / Fire TV) is listed as `{id: "firetv:<ipv4>", name, model, manufacturer, host, type:
  "firetv", uuid}`. Only a Location on the responder's own IPv4 is fetched (scheme `http`, host
  equal to the responder), and the response is capped at 64 KiB. Fire TVs are found even without
  pychromecast; Cast scan still returns Cast devices when only ADB is missing.
- `POST /api/cast/send` with a `firetv:<ipv4>` device runs the optional `adb` binary
  (`AURA_ADB`, PATH, common locations) with an argument list, never a shell: `connect <ip>:5555`,
  `-s <serial> get-state` (`unauthorized` → `adb_unauthorized`; not `device` → `adb_offline`),
  `pm list packages` to pick Silk (`com.amazon.firebrowsernw`, else `com.amazon.cloud9`; none →
  `no_browser`), then `am start -a android.intent.action.VIEW -d <receiver url> <package>`.
  `stop` sends `input keyevent KEYCODE_HOME`. Missing adb → `adb_unavailable`. The host is
  validated as IPv4 and the URL always comes from the receiver state.
- `sender` gains `adb: bool` alongside `available`/`reason`; `available` still means the Cast
  (pychromecast) sender, and the settings UI enables Scan when either is available. Measured on
  this LAN: an Insignia Fire TV (AFTHY7ABBA) is found over SSDP and opens the page in Silk
  (`com.amazon.cloud9`) through ADB in ~0.4 s; Silk keeps its own toolbar (the page's
  `requestFullscreen` attempt is ignored by that build).

### 13.4 Desktop UI and tests

`AuraSettings` gains a "Cast to a screen" section (receiver switch, URL with a copy button,
Scan, and one Cast/Stop pair per device). It fetches `/api/plugins/aura/cast` when rendered,
never on the 4 Hz poll. `tests/test_cast.py` covers the listener, auth, host guard, read-only
surface, code rotation, logging redaction and the sender (with a fake pychromecast);
`tests/test_web_cast_mode.mjs` covers the page mode; `tests/test_desktop_plugin.mjs` covers the
section's render.

