"""Cast receiver tests: the opt-in LAN listener and the optional Cast sender.

Run with the shared venv:
    python -m pytest tests -q
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import logging
import os
import secrets
import socket
import struct
import time
import types

import pytest

from aura_core import cast as casting
from aura_core import config, server


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_lan_firetv(monkeypatch):
    """Keep Cast tests hermetic: no real SSDP on the LAN."""
    monkeypatch.setattr(casting, "_discover_firetv", lambda timeout=2.0: [])
    casting._FIRETV_STAY_ON.clear()

@pytest.fixture()
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("AURA_CAPTURE", "none")
    server.stop_server()
    server.ensure_server()
    port = server.get_port()
    token = server.get_token()
    assert port and token, "server did not start"
    try:
        yield {"port": port, "token": token, "home": tmp_path}
    finally:
        server.stop_server()


def http_call(port, method, path, token=None, body=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {}
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(data))
    if host is not None:
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", host)
        for key, value in hdrs.items():
            conn.putheader(key, value)
        conn.endheaders(data)
    else:
        conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp.status, payload


def json_body(payload: bytes):
    return json.loads(payload.decode("utf-8"))


def cast_on(live, monkeypatch, addresses=("192.168.4.25",)):
    """Turn the receiver on with a deterministic address list and return its info."""
    monkeypatch.setattr(casting, "local_addresses", lambda refresh=False: list(addresses))
    casting.reset_cache()
    status, payload = http_call(live["port"], "POST", "/api/cast", token=live["token"],
                                body={"enabled": True})
    assert status == 200, payload
    info = json_body(payload)
    assert info["enabled"] is True
    return info


@contextlib.contextmanager
def ws_connect(port, path, host=None, timeout=5.0):
    """Minimal WebSocket client for handshake/close assertions."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    host_header = host or f"127.0.0.1:{port}"
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(request.encode("ascii"))
    try:
        yield sock
    finally:
        try:
            sock.close()
        except OSError:
            pass


def ws_status(sock) -> bytes:
    # Byte-by-byte: a 101 and the following close frame can arrive in one TCP
    # segment, and a bulk recv would swallow the close frame with the headers.
    data = b""
    while not data.endswith(b"\r\n\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            break
        data += chunk
    return data.split(b"\r\n", 1)[0]


def ws_close_code(sock) -> int | None:
    buf = b""
    deadline = time.time() + 3
    while len(buf) < 4 and time.time() < deadline:
        try:
            chunk = sock.recv(4096)
        except (socket.timeout, OSError):
            break
        if not chunk:
            return None
        buf += chunk
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    if (b0 & 0x0F) != 0x8:
        return None
    length = b1 & 0x7F
    offset = 2
    if length == 126:
        if len(buf) < 4:
            return None
        length = struct.unpack(">H", buf[2:4])[0]
        offset = 4
    if len(buf) < offset + 2:
        return None
    return struct.unpack(">H", buf[offset:offset + 2])[0]


def wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


# ---------------------------------------------------------------------------
# cast codes
# ---------------------------------------------------------------------------

def test_cast_code_shape_and_normalisation():
    codes = {casting.new_code() for _ in range(50)}
    assert len(codes) == 50
    for code in codes:
        assert len(code) == casting.CAST_CODE_LEN
        assert all(ch in casting.CAST_CODE_ALPHABET for ch in code)
    assert casting.normalize_code("  abcd efgh ") == ""
    assert casting.normalize_code("abcd2efg") == "ABCD2EFG"
    assert casting.normalize_code("ABCD2EFG") == "ABCD2EFG"
    assert casting.normalize_code("ABC0EFGH") == ""  # 0 is not in the alphabet
    assert casting.normalize_code(None) == ""
    assert casting.normalize_code(12345678) == ""


# ---------------------------------------------------------------------------
# receiver lifecycle
# ---------------------------------------------------------------------------

def test_cast_off_by_default(live):
    status, payload = http_call(live["port"], "GET", "/api/cast", token=live["token"])
    assert status == 200
    info = json_body(payload)
    assert info["ok"] is True
    assert info["enabled"] is False
    assert info["port"] is None
    assert info["code"] is None
    assert info["url"] is None
    assert info["urls"] == []


def test_cast_toggle_starts_and_stops_lan_listener(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    code = info["code"]
    assert isinstance(port, int) and port > 0 and port != live["port"]
    assert code and len(code) == 8
    assert info["url"] == f"http://192.168.4.25:{port}/c/{code}"
    assert info["urls"] == [info["url"]]
    # The LAN port actually accepts a connection.
    sock = socket.create_connection(("127.0.0.1", port), timeout=2)
    sock.close()

    status, payload = http_call(live["port"], "POST", "/api/cast", token=live["token"],
                                body={"enabled": False})
    assert status == 200
    off = json_body(payload)
    assert off["enabled"] is False
    assert off["port"] is None
    assert off["code"] is None
    assert wait_until(lambda: _refused(port)), "cast listener still accepting after disable"


def _refused(port: int) -> bool:
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=0.3)
    except OSError:
        return True
    sock.close()
    return False


def test_cast_toggle_rejects_bad_body(live):
    for body in ({"enabled": "yes"}, {"enabled": 1}, {}, []):
        status, payload = http_call(live["port"], "POST", "/api/cast", token=live["token"], body=body)
        assert status == 400, (body, payload)
        assert json_body(payload)["error"] == "bad_enabled"
    # Missing token still 401, never toggles.
    status, _ = http_call(live["port"], "POST", "/api/cast", body={"enabled": True})
    assert status == 401
    assert server.cast_payload()["enabled"] is False


def test_cast_requires_main_token_for_api(live):
    status, _ = http_call(live["port"], "GET", "/api/cast")
    assert status == 401


def test_stop_server_closes_cast_listener(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    server.stop_server()
    assert wait_until(lambda: _refused(port)), "cast listener survived stop_server"
    server.ensure_server()
    assert server.cast_payload()["enabled"] is False


# ---------------------------------------------------------------------------
# LAN listener: host guard, auth, read-only surface
# ---------------------------------------------------------------------------

def test_cast_host_guard_rejects_foreign_host(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    status, payload = http_call(port, "GET", f"/c/{info['code']}", host=f"evil.example:{port}")
    assert status == 403
    assert json_body(payload)["error"] == "bad_host"
    # A wrong port in the Host header is rejected too.
    status, _ = http_call(port, "GET", f"/c/{info['code']}", host=f"192.168.4.25:{port + 1}")
    assert status == 403
    # The machine's own LAN address and localhost are accepted.
    status, _ = http_call(port, "GET", f"/c/{info['code']}", host=f"192.168.4.25:{port}")
    assert status == 200
    status, _ = http_call(port, "GET", f"/c/{info['code']}", host=f"localhost:{port}")
    assert status == 200


def test_cast_page_requires_code(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    status, payload = http_call(port, "GET", "/c/WRONG234", host=f"localhost:{port}")
    assert status == 401
    assert json_body(payload)["error"] == "unauthorized"
    status, _ = http_call(port, "GET", "/", host=f"localhost:{port}")
    assert status == 401
    # The code is accepted case-insensitively (a remote types it by hand).
    status, payload = http_call(port, "GET", f"/c/{info['code'].lower()}", host=f"localhost:{port}")
    assert status == 200
    assert b"aura-cast" in payload
    assert b"/vendor/butterchurn.min.js" in payload


def test_cast_read_surface_and_read_only(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    code = info["code"]
    host = f"localhost:{port}"

    # Static assets need no token on the LAN listener either.
    status, payload = http_call(port, "GET", "/aura.js", host=host)
    assert status == 200
    status, payload = http_call(port, "GET", "/vendor/butterchurn.min.js", host=host)
    assert status == 200

    # Data routes need the cast code.
    status, _ = http_call(port, "GET", "/api/config", host=host)
    assert status == 401
    status, payload = http_call(port, "GET", "/api/config", token=code, host=host)
    assert status == 200
    status, payload = http_call(port, "GET", "/healthz", token=code, host=host)
    assert status == 200
    health = json_body(payload)
    assert health["ok"] is True
    assert "pid" not in health and "version" not in health
    status, payload = http_call(port, "GET", "/api/state", token=code, host=host)
    assert status == 200
    state = json_body(payload)
    assert "audio_requests" not in state and "audio_request" not in state
    status, payload = http_call(port, "GET", "/api/presets", token=code, host=host)
    assert status == 200
    # The film page is not part of the visualiser.
    status, _ = http_call(port, "GET", "/player.html", token=code, host=host)
    assert status == 404

    # Loopback-only routes do not exist on the LAN listener.
    for path in ("/api/window", "/api/player", "/api/window/bootstrap", "/api/cast"):
        status, _ = http_call(port, "GET", path, token=code, host=host)
        assert status == 404, path

    # The LAN receiver never writes, even with the right code.
    for path, body in (
        ("/api/control", {"enabled": False}),
        ("/api/control", {"intensity": 0.1}),
        ("/api/mood", {"mood": "error"}),
        ("/api/audio", {"action": "play", "url": "https://example.com/a.mp3"}),
        ("/api/window/open", {}),
        ("/api/cast", {"enabled": False}),
    ):
        status, payload = http_call(port, "POST", path, token=code, body=body, host=host)
        assert status == 403, (path, payload)
        assert json_body(payload)["error"] == "read_only"
        status, _ = http_call(port, "POST", path, token=live["token"], body=body, host=host)
        assert status == 403, path
    # And the refusals changed nothing.
    assert config.load_config()["enabled"] is True
    assert server.cast_payload()["enabled"] is True


def test_cast_and_loopback_tokens_do_not_cross(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    code = info["code"]
    # Cast code against the loopback server: refused.
    status, _ = http_call(live["port"], "GET", "/api/state", token=code)
    assert status == 401
    status, _ = http_call(live["port"], "POST", "/api/control", token=code, body={"enabled": False})
    assert status == 401
    # Loopback token against the LAN listener: refused.
    status, _ = http_call(port, "GET", "/api/state", token=live["token"], host=f"localhost:{port}")
    assert status == 401
    status, _ = http_call(port, "GET", f"/c/{live['token']}", host=f"localhost:{port}")
    assert status == 401
    # Neither token opens the WebSocket on the wrong listener.
    with ws_connect(port, f"/api/stream?token={live['token']}", host=f"localhost:{port}") as sock:
        assert ws_status(sock).startswith(b"HTTP/1.1 101")
        assert ws_close_code(sock) == 1008
    with ws_connect(live["port"], f"/api/stream?token={code}") as sock:
        assert ws_status(sock).startswith(b"HTTP/1.1 101")
        assert ws_close_code(sock) == 1008


def test_cast_code_rotates_and_old_url_dies(live, monkeypatch):
    first = cast_on(live, monkeypatch)
    old_port = first["port"]
    old_code = first["code"]
    status, _ = http_call(live["port"], "POST", "/api/cast", token=live["token"], body={"enabled": False})
    assert status == 200
    second = cast_on(live, monkeypatch)
    assert second["code"] != old_code
    assert second["port"] != old_port
    assert wait_until(lambda: _refused(old_port))
    status, _ = http_call(second["port"], "GET", f"/c/{old_code}", host=f"localhost:{second['port']}")
    assert status == 401


def test_cast_ws_client_is_tracked_and_dropped_on_disable(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    code = info["code"]
    with ws_connect(port, f"/api/stream?token={code}", host=f"localhost:{port}") as sock:
        assert ws_status(sock).startswith(b"HTTP/1.1 101")
        assert wait_until(lambda: any(getattr(c, "cast", False) for c in server._clients_snapshot()))
        # Bad token -> close 1008 on the LAN listener too.
        status, _ = http_call(live["port"], "POST", "/api/cast", token=live["token"],
                              body={"enabled": False})
        assert status == 200
        assert wait_until(lambda: not any(getattr(c, "cast", False) for c in server._clients_snapshot()))
        assert wait_until(lambda: socket_closed(sock))


def socket_closed(sock) -> bool:
    try:
        sock.settimeout(0.5)
        data = sock.recv(4096)
        return data == b"" or data.startswith(b"\x88")
    except OSError:
        return True


def test_cast_ws_bad_token_1008(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    port = info["port"]
    with ws_connect(port, "/api/stream?token=NOPE2345", host=f"localhost:{port}") as sock:
        assert ws_status(sock).startswith(b"HTTP/1.1 101")
        assert ws_close_code(sock) == 1008


def test_cast_code_never_logged(live, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    info = cast_on(live, monkeypatch)
    port = info["port"]
    code = info["code"]
    host = f"localhost:{port}"
    http_call(port, "GET", f"/c/{code}", host=host)
    http_call(port, "GET", f"/c/{code}x", host=host)  # an error path that names the URL
    http_call(port, "GET", f"/c/{code}", host=f"evil.example:{port}")
    http_call(port, "GET", f"/c/{code}", host=host)
    text = caplog.text
    assert code not in text
    assert code.lower() not in text.lower()
    # The access log really did run (DEBUG), and it masked the path instead.
    assert "/c/<code>" in text
    # Neither does the ephemeral LAN port appear in the log.
    assert f":{port}" not in text


# ---------------------------------------------------------------------------
# optional Cast sender
# ---------------------------------------------------------------------------

class _Info:
    def __init__(self, uuid, name, model="Chromecast", cast_type="cast",
                 host="192.168.4.44", manufacturer="Google"):
        self.uuid = uuid
        self.friendly_name = name
        self.model_name = model
        self.cast_type = cast_type
        self.host = host
        self.manufacturer = manufacturer


class _FakeCast:
    def __init__(self, info, calls):
        self.cast_info = info
        self.calls = calls
        self.waited = False
        self.controllers = []
        self.quit_called = False
        self.status = None

    def wait(self, timeout=None):
        self.waited = True

    def register_handler(self, controller):
        self.controllers.append(controller)

    def quit_app(self):
        self.quit_called = True
        self.status = types.SimpleNamespace(app_id="E8C28D3C")  # Backdrop
        self.calls.append(("quit", self.cast_info.uuid))

    def disconnect(self, timeout=None):
        self.disconnected = True
        self.calls.append(("disconnect", self.cast_info.uuid))


class _FakeBrowser:
    def __init__(self, calls):
        self.calls = calls

    def stop_discovery(self):
        self.calls.append(("stop_discovery",))


def _fake_pychromecast(casts_spec, fast=True):
    """A fake pychromecast module + DashCastController recording what was cast."""
    calls = []
    casts = [_FakeCast(_Info(**spec), calls) for spec in casts_spec]

    class DashCastController:
        def __init__(self):
            self.loaded = []

        def load_url(self, url, force=False):
            self.loaded.append((url, force))
            calls.append(("load_url", url, force))
            # The receiver app is now active on every fake device.
            for cast in casts:
                cast.status = types.SimpleNamespace(app_id="84912283")

    def get_chromecasts(timeout=None):
        calls.append(("discover", timeout))
        return casts, _FakeBrowser(calls)

    class FakeCastBrowser:
        def __init__(self, listener, zc):
            self.devices = {cast.cast_info.uuid: cast.cast_info for cast in casts}

        def start_discovery(self):
            calls.append(("discover_browser",))

        def stop_discovery(self):
            calls.append(("stop_discovery",))

    attrs = {"get_chromecasts": get_chromecasts, "APP_DASHCAST": "84912283", "casts": casts}
    if fast:
        attrs["discovery"] = types.SimpleNamespace(
            CastBrowser=FakeCastBrowser,
            SimpleCastListener=lambda cb: cb,
            create_zeroconf=lambda: object(),
        )
    pc = types.SimpleNamespace(**attrs)
    return pc, DashCastController, calls


def test_cast_discover_filters_audio_and_maps_fields(live, monkeypatch):
    pc, dashcast, calls = _fake_pychromecast([
        {"uuid": "tv-1", "name": "Living Room TV", "model": "Chromecast"},
        {"uuid": "spk-1", "name": "Living Room speaker", "model": "Google Home", "cast_type": "audio"},
        {"uuid": "sd-1", "name": "Living Room Display", "model": "Lenovo Smart Display 10", "cast_type": "cast"},
    ])
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (pc, dashcast))
    result = casting.discover(timeout=0.1)
    assert result["error"] is None
    assert [d["id"] for d in result["devices"]] == ["sd-1", "tv-1"]
    tv = next(d for d in result["devices"] if d["id"] == "tv-1")
    assert tv == {"id": "tv-1", "name": "Living Room TV", "model": "Chromecast",
                  "manufacturer": "Google", "host": "192.168.4.44", "type": "cast"}
    assert ("discover_browser",) in calls, "discovery did not use the non-connecting browser"
    assert ("stop_discovery",) in calls


def test_cast_discover_falls_back_and_disconnects_legacy_clients(live, monkeypatch):
    pc, dashcast, calls = _fake_pychromecast([
        {"uuid": "tv-1", "name": "Living Room TV"},
    ], fast=False)
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (pc, dashcast))
    result = casting.discover(timeout=0.1)
    assert [d["id"] for d in result["devices"]] == ["tv-1"]
    assert ("discover", 0.1) in calls
    assert ("disconnect", "tv-1") in calls, "a fallback discovery client was leaked"
    assert ("stop_discovery",) in calls


def test_cast_without_pychromecast_reports_unavailable(live, monkeypatch):
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (None, None))
    status = casting.sender_status()
    assert status["available"] is False
    assert status["reason"] == "pychromecast is not installed"
    assert isinstance(status["adb"], bool)
    status, payload = http_call(live["port"], "GET", "/api/cast", token=live["token"])
    assert json_body(payload)["sender"]["available"] is False
    status, payload = http_call(live["port"], "POST", "/api/cast/scan", token=live["token"], body={})
    assert status == 200
    body = json_body(payload)
    assert body["devices"] == []
    assert body["sender"]["available"] is False
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "tv-1", "action": "start"})
    assert status == 409  # receiver is off first
    cast_on(live, monkeypatch)
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "tv-1", "action": "start"})
    assert status == 502
    assert json_body(payload)["error"] == "sender_unavailable"


def test_cast_scan_endpoint_caches_devices(live, monkeypatch):
    pc, dashcast, calls = _fake_pychromecast([
        {"uuid": "sd-1", "name": "Living Room Display", "model": "Lenovo Smart Display 10"},
    ])
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (pc, dashcast))
    status, payload = http_call(live["port"], "POST", "/api/cast/scan", token=live["token"], body={})
    assert status == 200
    body = json_body(payload)
    assert body["ok"] is True
    assert body["error"] is None
    assert [d["id"] for d in body["devices"]] == ["sd-1"]
    assert any(c[0] == "discover_browser" for c in calls)
    # The loopback status now carries the cached list.
    status, payload = http_call(live["port"], "GET", "/api/cast", token=live["token"])
    cached = json_body(payload)
    assert [d["id"] for d in cached["devices"]] == ["sd-1"]
    assert cached["scanned_at"] is not None


def test_cast_send_starts_and_stops_a_device(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    pc, dashcast, calls = _fake_pychromecast([
        {"uuid": "sd-1", "name": "Living Room Display", "model": "Lenovo Smart Display 10"},
    ])
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (pc, dashcast))

    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "sd-1", "action": "start"})
    assert status == 200, payload
    assert json_body(payload) == {"ok": True}
    loaded = [c for c in calls if c[0] == "load_url"]
    assert loaded and loaded[0][1] == info["url"]
    assert loaded[0][2] is True  # force=True: the receiver page is not framed
    assert ("disconnect", "sd-1") in calls, "the Cast client outlived the request"

    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "sd-1", "action": "stop"})
    assert status == 200, payload
    assert any(c == ("quit", "sd-1") for c in calls)


def test_cast_send_restarts_dashcast_when_it_is_already_running(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    pc, dashcast, calls = _fake_pychromecast([
        {"uuid": "sd-1", "name": "Living Room Display", "model": "Lenovo Smart Display 10"},
    ])
    # The screen is already showing a previous Aura cast. pychromecast's
    # launch() is a no-op then, so the sender must quit first or the new URL
    # never loads.
    pc.casts[0].status = types.SimpleNamespace(app_id="84912283")
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (pc, dashcast))
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "sd-1", "action": "start"})
    assert status == 200, payload
    assert pc.casts[0].quit_called is True
    kinds = [c[0] for c in calls]
    assert "quit" in kinds
    load_at = kinds.index("load_url")
    assert kinds.index("quit") < load_at, "load_url was sent before quitting the old page"
    assert calls[load_at][1] == info["url"]


def test_cast_send_validation(live, monkeypatch):
    info = cast_on(live, monkeypatch)
    pc, dashcast, calls = _fake_pychromecast([
        {"uuid": "sd-1", "name": "Living Room Display"},
    ])
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (pc, dashcast))
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "missing", "action": "start"})
    assert status == 404
    assert json_body(payload)["error"] == "device_not_found"
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"action": "start"})
    assert status == 400
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "sd-1", "action": "explode"})
    assert status == 400
    assert not [c for c in calls if c[0] == "load_url"]
    # Sending while the receiver is off is refused before touching the network.
    http_call(live["port"], "POST", "/api/cast", token=live["token"], body={"enabled": False})
    status, payload = http_call(live["port"], "POST", "/api/cast/send", token=live["token"],
                                body={"device": "sd-1", "action": "start"})
    assert status == 409
    assert json_body(payload)["error"] == "cast_off"


def test_cast_send_rejects_non_http_url():
    assert casting.send("sd-1", "javascript:alert(1)", "start")["error"] == "bad_url"
    assert casting.send("", "http://x/", "start")["error"] == "bad_device"
    assert casting.send("sd-1", "http://x/", "explode")["error"] == "bad_action"


# ---------------------------------------------------------------------------
# Fire TV sender (SSDP DIAL discovery + ADB)
# ---------------------------------------------------------------------------

def _dial_xml(device_type, name, manufacturer, model, udn="uuid:37effab6-73d7-3420-ad62-ee16c0026505"):
    return (
        '<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0"><device>'
        f"<deviceType>{device_type}</deviceType><friendlyName>{name}</friendlyName>"
        f"<manufacturer>{manufacturer}</manufacturer><modelName>{model}</modelName>"
        f"<UDN>{udn}</UDN></device></root>"
    ).encode()


def _dial_response(body):
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n):
            return body

    return Resp()


def test_firetv_dial_description_maps_a_tv_device(monkeypatch):
    xml = _dial_xml("urn:schemas-upnp-org:device:tvdevice:1", "Tony's 2nd Fire TV",
                    "INSIGNIA", "NS-50F501NA26")
    monkeypatch.setattr(casting.urllib.request, "urlopen", lambda req, timeout=0: _dial_response(xml))
    entry = casting._dial_device("192.168.4.23", "http://192.168.4.23:60000/dd.xml")
    assert entry == {
        "id": "firetv:192.168.4.23",
        "name": "Tony's 2nd Fire TV",
        "model": "NS-50F501NA26",
        "manufacturer": "INSIGNIA",
        "host": "192.168.4.23",
        "type": "firetv",
        "uuid": "37effab6-73d7-3420-ad62-ee16c0026505",
    }


def test_firetv_dial_ignores_non_firetv_and_foreign_hosts(monkeypatch):
    calls = []
    monkeypatch.setattr(casting.urllib.request, "urlopen", lambda *a, **k: calls.append(1))
    assert casting._dial_device("192.168.4.23", "http://192.168.4.99:60000/dd.xml") is None
    assert casting._dial_device("192.168.4.23", "ftp://192.168.4.23:60000/dd.xml") is None
    assert calls == [], "a foreign Location must not be fetched"

    clock = _dial_xml("urn:dial-multiscreen-org:device:dial:1", "Bedroom clock", "LENOVO",
                      "Lenovo Smart Clock", udn="uuid:f4c6c776-6589-49c8-2143-3aa27c34c9c4")
    monkeypatch.setattr(casting.urllib.request, "urlopen", lambda req, timeout=0: _dial_response(clock))
    assert casting._dial_device("192.168.4.43", "http://192.168.4.43:8008/ssdp/device-desc.xml") is None


def test_discover_merges_firetv_without_pychromecast(monkeypatch):
    monkeypatch.setattr(casting, "_load_pychromecast", lambda: (None, None))
    monkeypatch.setattr(casting, "_discover_firetv", lambda timeout=2.0: [{
        "id": "firetv:192.168.4.23", "name": "Fire TV", "model": "AFT",
        "manufacturer": "Amazon", "host": "192.168.4.23", "type": "firetv", "uuid": "u",
    }])
    result = casting.discover(timeout=0.1)
    assert [d["id"] for d in result["devices"]] == ["firetv:192.168.4.23"]
    assert result["error"] is None
    assert result["sender"]["available"] is False


def _fake_adb(monkeypatch, handlers):
    """Install a fake adb runner. handlers: list of (substring, (rc, out, err))."""
    calls = []
    monkeypatch.setattr(casting, "adb_path", lambda: "/fake/adb")

    def run(adb, args, timeout):
        calls.append(args)
        joined = " ".join(args)
        for needle, (rc, out, err) in handlers:
            if needle in joined:
                return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(casting, "_run_adb", run)
    return calls


def test_send_firetv_opens_the_url_in_silk(monkeypatch):
    calls = _fake_adb(monkeypatch, [
        ("get-state", (0, "device\n", "")),
        ("stay_on_while_plugged_in", (0, "0\n", "")),
        ("pm list packages", (0, "package:com.amazon.cloud9\npackage:com.amazon.other\n", "")),
        ("am start", (0, "Starting: Intent { act=android.intent.action.VIEW }\n", "")),
    ])
    url = "http://192.168.4.25:56776/c/ABCDEFGH"
    result = casting.send("firetv:192.168.4.23", url, "start")
    assert result == {"ok": True, "error": None}
    assert calls[0] == ["connect", "192.168.4.23:5555"]
    assert ["-s", "192.168.4.23:5555", "get-state"] in calls
    joined = [" ".join(c) for c in calls]
    assert any("settings get global stay_on_while_plugged_in" in j for j in joined)
    assert any("svc power stayon true" in j for j in joined), "the Fire TV was not kept awake"
    assert casting._FIRETV_STAY_ON.get("192.168.4.23:5555") == "0"
    launch = next(c for c in calls if "am start" in " ".join(c))
    assert launch[:4] == ["-s", "192.168.4.23:5555", "shell", "am"]
    assert "-d" in launch and url in launch
    assert launch[-1] == "com.amazon.cloud9"


def test_send_firetv_reports_unauthorized_without_launching(monkeypatch):
    calls = _fake_adb(monkeypatch, [("get-state", (1, "", "error: device unauthorized.\n"))])
    result = casting.send("firetv:192.168.4.23", "http://192.168.4.25:56776/c/ABCDEFGH", "start")
    assert result == {"ok": False, "error": "adb_unauthorized"}
    assert not any("am start" in " ".join(c) for c in calls)


def test_send_firetv_reports_offline_when_adb_refuses_connection(monkeypatch):
    calls = _fake_adb(monkeypatch, [
        ("connect", (1, "", "failed to connect to '192.168.4.23:5555': Connection refused\n")),
        ("get-state", (1, "", "error: device '192.168.4.23:5555' not found\n")),
    ])
    result = casting.send("firetv:192.168.4.23", "http://192.168.4.25:56776/c/ABCDEFGH", "start")
    assert result == {"ok": False, "error": "adb_offline"}
    assert not any("am start" in " ".join(c) for c in calls)


def test_send_firetv_requires_silk(monkeypatch):
    calls = _fake_adb(monkeypatch, [
        ("get-state", (0, "device\n", "")),
        ("pm list packages", (0, "package:com.amazon.webview.chromium\n", "")),
    ])
    result = casting.send("firetv:192.168.4.23", "http://192.168.4.25:56776/c/ABCDEFGH", "start")
    assert result == {"ok": False, "error": "no_browser"}
    assert not any("am start" in " ".join(c) for c in calls)


def test_send_firetv_stop_goes_home_and_restores_sleep(monkeypatch):
    calls = _fake_adb(monkeypatch, [("get-state", (0, "device\n", ""))])
    casting._FIRETV_STAY_ON["192.168.4.23:5555"] = "0"
    result = casting.send("firetv:192.168.4.23", "", "stop")
    assert result == {"ok": True, "error": None}
    joined = [" ".join(c) for c in calls]
    assert any("KEYCODE_HOME" in j for j in joined)
    assert any("settings put global stay_on_while_plugged_in 0" in j for j in joined), \
        "Stop did not restore the TV's sleep setting"
    assert "192.168.4.23:5555" not in casting._FIRETV_STAY_ON
    assert not any("am start" in j for j in joined)


def test_send_firetv_stop_leaves_unknown_sleep_setting_alone(monkeypatch):
    calls = _fake_adb(monkeypatch, [("get-state", (0, "device\n", ""))])
    result = casting.send("firetv:192.168.4.23", "", "stop")
    assert result == {"ok": True, "error": None}
    assert not any("stay_on_while_plugged_in" in " ".join(c) for c in calls)


def test_send_firetv_needs_adb_and_a_valid_address(monkeypatch):
    monkeypatch.setattr(casting, "adb_path", lambda: None)
    assert casting.send("firetv:192.168.4.23", "http://192.168.4.25:56776/c/ABCDEFGH", "start") == {
        "ok": False, "error": "adb_unavailable"}
    monkeypatch.setattr(casting, "adb_path", lambda: "/fake/adb")
    assert casting.send("firetv:not-an-ip", "http://192.168.4.25:56776/c/ABCDEFGH", "start") == {
        "ok": False, "error": "bad_device"}
