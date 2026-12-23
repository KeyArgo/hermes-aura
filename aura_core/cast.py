"""Casting Aura to a TV: cast codes, LAN addresses, and an optional Cast sender.

Aura renders in a browser from the server's PCM stream, so a screen that can
run a browser with WebGL 2 is a second Aura screen with no video encoding: the
server exposes an opt-in LAN listener serving the same page at ``/c/<code>``,
and a Cast display receives that URL through the DashCast receiver.

This module owns everything except the HTTP listener itself:

* short, human-typable cast codes (service-style alphabet, 40 bits);
* local IPv4 addresses and hostnames, used for the LAN URL and the Host guard;
* an OPTIONAL Cast sender. ``pychromecast`` is imported lazily: without it the
  receiver page and its URL still work in a TV browser (Fire TV Silk, a smart
  TV, another computer) and the sender reports itself unavailable instead of
  crashing the server.

IPv4 only: Cast devices and the TV browsers this targets are IPv4, and keeping
IPv6 out of the Host guard keeps it exact.
"""

from __future__ import annotations

import logging
import secrets
import socket
import subprocess
import time
from typing import Any

logger = logging.getLogger("aura.cast")

#: Unambiguous upper-case letters + digits (no 0/O/1/I) for a remote-typed code.
CAST_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CAST_CODE_LEN = 8  # 32**8 = 2**40; not guessable across a LAN
CAST_CODE_CHARS = frozenset(CAST_CODE_ALPHABET)

#: Discovery timeout for the Cast sender (seconds). Kept short: it runs inside
#: a user-triggered request.
DISCOVERY_TIMEOUT_S = 3.0
#: How long the local address list is cached (interfaces can change).
ADDRESS_TTL_S = 15.0

_ADDRESS_CACHE: dict[str, Any] = {"at": 0.0, "addresses": [], "names": set()}


# ---------------------------------------------------------------------------
# cast codes
# ---------------------------------------------------------------------------

def new_code() -> str:
    """A fresh cast code: 8 characters from a 32-symbol unambiguous alphabet."""
    return "".join(secrets.choice(CAST_CODE_ALPHABET) for _ in range(CAST_CODE_LEN))


def normalize_code(value: Any) -> str:
    """Upper-case a supplied code and drop surrounding whitespace.

    Returns ``""`` when ``value`` cannot be a cast code (wrong type, length or
    alphabet). Comparison stays constant-time in the caller.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip().upper()
    if len(text) != CAST_CODE_LEN:
        return ""
    if any(ch not in CAST_CODE_CHARS for ch in text):
        return ""
    return text


# ---------------------------------------------------------------------------
# local addresses / names (LAN URL + Host guard)
# ---------------------------------------------------------------------------

def _primary_route_ip() -> str | None:
    """The IPv4 address this machine would use to reach the wider network.

    A UDP connect sends no packet; it only asks the kernel which local address
    the route table selects. TEST-NET-1 is a constant placeholder, never
    contacted.
    """
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127.") and ip != "0.0.0.0":
            return ip
    except OSError:
        return None
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
    return None


def _hostname_addresses() -> list[str]:
    """IPv4 addresses the system resolves for its own hostname."""
    found: list[str] = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return found
    for info in infos:
        try:
            addr = info[4][0]
        except (IndexError, TypeError):
            continue
        if isinstance(addr, str) and addr and not addr.startswith("127.") and addr != "0.0.0.0":
            found.append(addr)
    return found


def _local_hostnames() -> set[str]:
    """Hostnames that legitimately address this machine on the LAN.

    A TV browser may use the IP or the machine's ``.local`` name. The .local
    label is the Bonjour LocalHostName on macOS (``scutil --get LocalHostName``),
    which is not always the same as ``hostname``.
    """
    names: set[str] = {"localhost"}
    try:
        host = socket.gethostname().strip().lower().rstrip(".")
    except OSError:
        host = ""
    if host:
        names.add(host)
        short = host.split(".", 1)[0]
        if short:
            names.add(short)
            names.add(short + ".local")
    local_name = ""
    try:
        out = subprocess.run(
            ["scutil", "--get", "LocalHostName"],
            capture_output=True, text=True, timeout=2.0,
        )
        if out.returncode == 0:
            local_name = (out.stdout or "").strip().lower()
    except (OSError, subprocess.SubprocessError):
        local_name = ""
    if local_name:
        names.add(local_name)
        names.add(local_name + ".local")
    return names


def local_addresses(refresh: bool = False) -> list[str]:
    """Non-loopback IPv4 addresses of this machine, primary route first."""
    now = time.monotonic()
    if not refresh and _ADDRESS_CACHE["addresses"] and (now - _ADDRESS_CACHE["at"]) < ADDRESS_TTL_S:
        return list(_ADDRESS_CACHE["addresses"])
    seen: list[str] = []
    for addr in [_primary_route_ip()] + _hostname_addresses():
        if addr and addr not in seen:
            seen.append(addr)
    names = _local_hostnames()
    _ADDRESS_CACHE.update({"at": now, "addresses": seen, "names": names})
    return list(seen)


def allowed_hosts(refresh: bool = False) -> set[str]:
    """Host names the LAN listener accepts (DNS-rebinding guard).

    Only names that address this machine: every local IPv4 address, localhost,
    and the machine's own hostnames.
    """
    addresses = local_addresses(refresh=refresh)
    names = set(_ADDRESS_CACHE.get("names") or ())
    if not names:
        names = _local_hostnames()
        _ADDRESS_CACHE["names"] = names
    return names | set(addresses)


def reset_cache() -> None:
    """Drop the address cache (tests, interface changes)."""
    _ADDRESS_CACHE.update({"at": 0.0, "addresses": [], "names": set()})


def receiver_urls(port: int, code: str) -> list[str]:
    """The cast page URL on every LAN address, primary first.

    The cast code travels in the path (``/c/<code>``) so the page can read it
    from its own location and the URL needs no query string to type on a remote.
    """
    if not port or not code:
        return []
    return [f"http://{addr}:{int(port)}/c/{code}" for addr in local_addresses()]


# ---------------------------------------------------------------------------
# optional Cast sender (DashCast through pychromecast)
# ---------------------------------------------------------------------------

def _load_pychromecast():
    """Import pychromecast lazily; ``(module, DashCastController)`` or (None, None)."""
    try:
        import pychromecast  # type: ignore
        from pychromecast.controllers.dashcast import DashCastController  # type: ignore
    except Exception:  # noqa: BLE001 - an absent optional dependency is a state, not a crash
        return None, None
    return pychromecast, DashCastController


def sender_status() -> dict:
    """Whether the Cast sender can run in this interpreter."""
    pc, _ctrl = _load_pychromecast()
    if pc is None:
        return {"available": False, "reason": "pychromecast is not installed"}
    return {"available": True, "reason": None}


def _cast_dict(info: Any) -> dict | None:
    """Map one pychromecast CastInfo to the API device row, or None if audio-only."""
    try:
        cast_type = getattr(info, "cast_type", "") or ""
        if cast_type != "cast":
            return None  # audio-only devices (speakers, clocks) have no screen
        return {
            "id": str(getattr(info, "uuid", "") or ""),
            "name": str(getattr(info, "friendly_name", "") or ""),
            "model": str(getattr(info, "model_name", "") or ""),
            "manufacturer": str(getattr(info, "manufacturer", "") or ""),
            "host": str(getattr(info, "host", "") or ""),
            "type": cast_type,
        }
    except Exception:  # noqa: BLE001 - one odd device must not hide the rest
        return None


def _discover_infos(pc: Any, timeout: float) -> tuple[list, Any]:
    """Discover CastInfo records without connecting.

    Uses pychromecast's CastBrowser directly (what
    ``discover_chromecasts(timeout=...)`` wraps; that helper is deprecated and
    logs a line per call). Falls back to ``get_chromecasts`` plus a disconnect
    of every object it built when CastBrowser is not exposed.
    """
    discovery = getattr(pc, "discovery", None)
    browser_cls = getattr(discovery, "CastBrowser", None)
    listener_cls = getattr(discovery, "SimpleCastListener", None)
    create_zc = getattr(discovery, "create_zeroconf", None)
    if browser_cls is not None and listener_cls is not None and create_zc is not None:
        browser = browser_cls(listener_cls(lambda *_args: None), create_zc())
        browser.start_discovery()
        # Wait the full window: devices answer at their own pace and the scan
        # contract is "≤ timeout". Nothing is ever connected to.
        time.sleep(max(0.0, float(timeout)))
        return list(browser.devices.values()), browser
    casts, browser = pc.get_chromecasts(timeout=float(timeout))
    infos = []
    for cast in casts or []:
        try:
            infos.append(cast.cast_info)
        except Exception:  # noqa: BLE001
            continue
        try:
            cast.disconnect(timeout=0)
        except Exception:  # noqa: BLE001
            pass
    return infos, browser


def discover(timeout: float = DISCOVERY_TIMEOUT_S) -> dict:
    """Find Cast display devices on the LAN.

    Returns ``{"devices": [...], "error": None|str}``. The sender being absent
    is not an error here: the LAN page still works without it.
    """
    pc, _ctrl = _load_pychromecast()
    if pc is None:
        return {"devices": [], "error": None, "sender": sender_status()}
    browser = None
    try:
        infos, browser = _discover_infos(pc, timeout)
    except Exception as exc:  # noqa: BLE001
        logger.debug("aura: cast discovery failed (%s)", type(exc).__name__)
        return {"devices": [], "error": "discovery_failed", "sender": sender_status()}
    devices = []
    try:
        for info in infos or []:
            entry = _cast_dict(info)
            if entry is not None:
                devices.append(entry)
    finally:
        if browser is not None:
            try:
                browser.stop_discovery()
            except Exception:  # noqa: BLE001
                pass
    devices.sort(key=lambda d: (d["name"] or "").lower())
    return {"devices": devices, "error": None, "sender": sender_status()}


def send(device_id: str, url: str, action: str = "start",
         timeout: float = DISCOVERY_TIMEOUT_S) -> dict:
    """Cast ``url`` to a device (``start``) or stop the Cast app (``stop``).

    Returns ``{"ok": bool, "error": str|None}``. The receiver app is DashCast:
    it loads an arbitrary page; old Chromecast hardware without WebGL 2 shows
    the page's own "not supported" message instead of Aura.
    """
    if action not in ("start", "stop"):
        return {"ok": False, "error": "bad_action"}
    if not isinstance(device_id, str) or not device_id:
        return {"ok": False, "error": "bad_device"}
    if action == "start" and not (isinstance(url, str) and url.startswith("http://")):
        return {"ok": False, "error": "bad_url"}
    pc, dashcast = _load_pychromecast()
    if pc is None:
        return {"ok": False, "error": "sender_unavailable"}
    casts = []
    browser = None
    try:
        casts, browser = pc.get_chromecasts(timeout=float(timeout))
        target = None
        for cast in casts or []:
            try:
                if str(cast.cast_info.uuid) == device_id:
                    target = cast
                    break
            except Exception:  # noqa: BLE001
                continue
        if target is None:
            return {"ok": False, "error": "device_not_found"}
        target.wait(timeout=10.0)
        if action == "stop":
            target.quit_app()
            return {"ok": True, "error": None}
        # DashCast already running: pychromecast's launch() skips its callback
        # when the app is active, so load_url() would send nothing and the old
        # page would stay on screen. Quit first, then load the new URL.
        dashcast_app = str(getattr(pc, "APP_DASHCAST", "") or "84912283")
        try:
            status = getattr(target, "status", None)
            if status is not None and getattr(status, "app_id", "") == dashcast_app:
                target.quit_app()
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    now_status = getattr(target, "status", None)
                    if now_status is None or getattr(now_status, "app_id", "") != dashcast_app:
                        break
                    time.sleep(0.15)
        except Exception:  # noqa: BLE001 - a failed quit still tries the load
            logger.debug("aura: cast quit before reload failed")
        controller = dashcast()
        target.register_handler(controller)
        # force=True bypasses the DashCast iframe wrapper: the receiver page is
        # a full-screen visualizer and does not need to be framed by anything.
        controller.load_url(url, force=True)
        # DashCast sends no reply to load_url (a callback never fires), so
        # report success once the receiver shows the app active; that at least
        # catches a failed launch instead of always claiming success.
        deadline = time.time() + 4.0
        active = False
        while time.time() < deadline:
            status = getattr(target, "status", None)
            if status is not None and getattr(status, "app_id", "") == dashcast_app:
                active = True
                break
            time.sleep(0.1)
        if not active:
            return {"ok": False, "error": "send_failed"}
        return {"ok": True, "error": None}
    except Exception as exc:  # noqa: BLE001 - report, never raise into a request
        logger.debug("aura: cast send failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "send_failed"}
    finally:
        # One client per Cast/Stop request must not outlive it: an un-
        # disconnected pychromecast client keeps a reconnect thread and socket.
        for cast in casts or []:
            try:
                cast.disconnect(timeout=0)
            except Exception:  # noqa: BLE001
                pass
        if browser is not None:
            try:
                browser.stop_discovery()
            except Exception:  # noqa: BLE001
                pass
