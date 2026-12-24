# Security

## Reporting a vulnerability
Please report security problems privately through GitHub: **Security → Report a vulnerability** on
this repository. Do not open a public issue. You will get an answer as soon as possible.

## What Aura touches
- **Audio:** system output loopback only (PipeWire/PulseAudio monitor on Linux, WASAPI loopback on
  Windows). Never the microphone. Samples are analysed in memory for the visualiser and discarded;
  nothing is recorded, written to disk or uploaded.
- **Network:** the local Aura server binds `127.0.0.1` and requires a per-launch token. Films are
  fetched from the URLs you choose. Keyless search reads YouTube's public results page and caches it
  for five minutes. No account, no telemetry, no self-updater.
  **Cast (opt-in, off by default):** while the cast receiver is switched on, a second listener is
  bound to all IPv4 interfaces on an ephemeral port and serves the read-only visualiser page
  (`/c/<8-character code>`), the PCM stream and read-only status routes to the local network. Every
  `POST` is refused, the code rotates on every switch-on and restart, and the listener closes when
  the receiver is switched off or Hermes restarts. The Cast sender discovers Cast devices on the local
  network (mDNS) and asks a chosen display to open that URL through the DashCast receiver. Fire TVs
  are found with SSDP (DIAL); sending to one uses the `adb` binary, when the user has installed it and
  enabled ADB debugging on the TV, and runs only fixed commands with an argument list (never a shell):
  `adb connect <ip>:5555`, `get-state`, `pm list packages`, `am start -a android.intent.action.VIEW -d
  <receiver url> <Silk package>`, `settings get/put global stay_on_while_plugged_in` (saved before
  the cast, restored on Stop), `svc power stayon true` and `input keyevent KEYCODE_HOME`. The sender
  also discovers the machine's own LAN address for the URL. Nothing is sent off the local network.
- **Files:** Aura writes only its own settings and source list in the plugin data folder.

## Supported versions
Only the latest release receives fixes.
