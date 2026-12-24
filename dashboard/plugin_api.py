"""Aura Hermes Desktop dashboard API — the single port-discovery door (§5).

The desktop half and the agent tool must never guess a port, read a lease file
or start a second server. This module asks the *already imported* server module
for its live port and token, and forwards control calls to it.

Import strategy (follows REVamp's plugin glue): the plugin may be loaded as a
package (``aura``) or as a plain directory, so the server module is located by
scanning ``sys.modules`` first, then by relative/absolute import, and only as a
last resort by file path. Every path is guarded: this file must never raise
while the dashboard is mounting routes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
try:
    from fastapi import WebSocket
except ImportError:  # pragma: no cover - stubbed FastAPI in tests
    WebSocket = None  # type: ignore[assignment,misc]
from fastapi.responses import JSONResponse

logger = logging.getLogger("aura.dashboard")

router = APIRouter()

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# locating the live server module (same object the agent process imported)
# ---------------------------------------------------------------------------

def _server_module():
    """Return the server module, preferring the already-imported instance."""
    for name, module in list(sys.modules.items()):
        if module is None:
            continue
        if name == "aura_core.server" or name.endswith(".aura_core.server"):
            return module
    for loader in (
        lambda: __import__("aura_core.server", fromlist=["server"]),
        lambda: __import__("aura.aura_core.server", fromlist=["server"]),
    ):
        try:
            return loader()
        except Exception:  # noqa: BLE001
            continue
    try:
        if str(_PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(_PLUGIN_ROOT))
        import aura_core.server as module  # noqa: F811
        return module
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: server module unavailable (%s)", type(exc).__name__)
        return None


def _hermes_home() -> Path:
    """The active profile's home, through the plugin's own resolver.

    ``HERMES_HOME`` alone is the process-wide default; in a multi-profile gateway the
    active profile is a context-local override that ``aura_core.config`` follows.
    """
    for loader in (
        lambda: __import__("aura_core.config", fromlist=["config"]),
        lambda: __import__("aura.aura_core.config", fromlist=["config"]),
    ):
        try:
            return Path(loader().hermes_home())
        except Exception:  # noqa: BLE001 - fall back to the environment below
            continue
    raw = os.environ.get("HERMES_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path("~/.hermes").expanduser()


def _file_token() -> str:
    try:
        return (_hermes_home() / "aura" / "token").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _enabled() -> bool:
    """Whether Aura is on, resolved the way the server resolves it.

    A missing file or one without ``enabled`` means the defaults, and the
    default is on. Reading the file by hand here made /status answer off for a
    server that was running on, so the desktop removed a stage nobody switched
    off.
    """
    try:
        raw = json.loads((_hermes_home() / "aura" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return True
    if not isinstance(raw, dict):
        return True
    return bool(raw.get("enabled", True))


def _live():
    """``(server_module, port, token)`` with port/token possibly None."""
    server = _server_module()
    if server is None:
        return None, None, _file_token()
    port = None
    token = None
    try:
        port = server.get_port()
    except Exception:  # noqa: BLE001
        port = None
    if port is None:
        try:
            server.ensure_server()  # idempotent; same in-process singleton
            port = server.get_port()
        except Exception:  # noqa: BLE001
            port = None
    try:
        token = server.get_token()
    except Exception:  # noqa: BLE001
        token = None
    return server, port, token or _file_token()


# ---------------------------------------------------------------------------
# payload builders / forwarders (also callable from tests without FastAPI)
# ---------------------------------------------------------------------------

# Same-origin prefix the visualizer page is served under (mounted at
# /api/plugins/aura/). See the /view proxy at the end of this file.
VIEW_PREFIX = "/api/plugins/aura/view"


def status_payload() -> dict:
    """The §5 GET /status body."""
    try:
        server, port, token = _live()
        capture = "none"
        if server is not None:
            try:
                capture = server.get_capture()
            except Exception:  # noqa: BLE001
                capture = "none"
        # Same-origin proxied URL, not http://127.0.0.1:<port>: the Aura server
        # binds loopback only (and on an ephemeral port), so a browser reached
        # through a reverse proxy (NPM) would otherwise iframe its own
        # 127.0.0.1 and get nothing. The /view proxy below forwards to the
        # loopback server and injects the token server-side.
        url = f"{VIEW_PREFIX}/?token={token}" if port else ""
        return {
            "ok": port is not None,
            "port": port,
            "url": url,
            "capture": capture,
            "enabled": _enabled(),
        }
    except Exception as exc:  # noqa: BLE001 - the door must always answer
        logger.info("aura dashboard: status failed (%s)", type(exc).__name__)
        return {"ok": False, "port": None, "url": "", "capture": "none", "enabled": False}


def control_payload(body: dict) -> tuple[int, dict]:
    """Forward ``body`` to the server's /api/control; ``(status, response)``."""
    try:
        _server, port, token = _live()
        if port is None:
            return 503, {"ok": False, "error": "server_not_running"}
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/control",
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(data)),
                "Authorization": f"Bearer {token}",
                "Host": f"127.0.0.1:{port}",
            },
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            return int(resp.status), payload
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            payload = {"ok": False, "error": "http_error"}
        return int(exc.code), payload
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: control forward failed (%s)", type(exc).__name__)
        return 502, {"ok": False, "error": "server_unreachable"}


def state_payload() -> dict:
    """Forward the server's /api/state — the desktop half's accent pulse reads this.

    Without this route the accent pulse silently degrades to no-op (L3 polls
    ``/state`` on the plugin_api proxy, not the server directly).
    """
    try:
        _server, port, token = _live()
        if port is None:
            return {"ok": False, "error": "server_not_running"}
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            headers={
                "Authorization": f"Bearer {token}",
                "Host": f"127.0.0.1:{port}",
            },
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
        if isinstance(payload, dict):
            payload.setdefault("ok", True)
        return payload
    except Exception as exc:  # noqa: BLE001 - the door must always answer
        logger.info("aura dashboard: state failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "server_unreachable"}


def _forward_json(path: str, body: dict | None = None,
                  timeout: float = 8.0) -> tuple[int, dict]:
    """Forward a call to the live server; ``(status, response)``. Never raises."""
    try:
        _server, port, token = _live()
        if port is None:
            return 503, {"ok": False, "error": "server_not_running"}
        data = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Host": f"127.0.0.1:{port}",
        }
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(data))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method="POST" if body is not None else "GET",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            return int(resp.status), payload
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            payload = {"ok": False, "error": "http_error"}
        return int(exc.code), payload
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: %s forward failed (%s)", path, type(exc).__name__)
        return 502, {"ok": False, "error": "server_unreachable"}


def window_payload() -> dict:
    """``GET /window`` — is the film in its own OS window?"""
    _code, payload = _forward_json("/api/window", timeout=5.0)
    return payload


async def _off_loop(fn, *args):
    """Run a blocking forward in a worker thread and await it.

    ``urlopen`` waits on the Aura server — a fresh pop-out spends 1.5 s there
    learning Chromium stayed up, and a slow launch can hold its 15 s. Called
    straight from an ``async`` route that wait holds the event loop, so every
    other dashboard request queued behind the pop-out.
    """
    # to_thread carries this request's context along: the profile is
    # context-local, and a bare executor thread would forward to the default one.
    return await asyncio.to_thread(fn, *args)


# ---------------------------------------------------------------------------
# FastAPI routes mounted at /api/plugins/aura/
# ---------------------------------------------------------------------------

@router.get("/status")
def status() -> dict:
    return status_payload()


@router.get("/state")
def state() -> dict:
    return state_payload()


@router.get("/player")
def player_status() -> dict:
    return _forward_json("/api/player", timeout=5.0)[1]


@router.get("/player/commands")
def player_commands(after: int = 0) -> dict:
    return _forward_json(f"/api/player/commands?after={max(0, after)}", timeout=5.0)[1]


@router.post("/player/report")
async def player_report(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body_must_be_object"}, status_code=400)
    code, payload = await _off_loop(_forward_json, "/api/player/report", body, 5.0)
    return JSONResponse(payload, status_code=code)


@router.post("/player/command")
async def player_command(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body_must_be_object"}, status_code=400)
    code, payload = await _off_loop(_forward_json, "/api/player/command", body, 5.0)
    return JSONResponse(payload, status_code=code)


# -- pop-out window ---------------------------------------------------------
# The desktop half calls these through ctx.rest('/window'…) — never the server
# directly (the plugin never guesses a port).

@router.get("/window")
def window_status() -> dict:
    return window_payload()


@router.post("/window/open")
async def window_open(request: Request) -> JSONResponse:
    try:
        body: Any = await request.json()
    except Exception:  # noqa: BLE001 - empty or malformed body
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body_must_be_object"}, status_code=400)
    code, payload = await _off_loop(_forward_json, "/api/window/open", body, 15.0)
    return JSONResponse(payload, status_code=code)


@router.post("/window/close")
async def window_close() -> JSONResponse:
    code, payload = await _off_loop(_forward_json, "/api/window/close", {}, 15.0)
    return JSONResponse(payload, status_code=code)


@router.post("/window/manage")
async def window_manage(request: Request) -> JSONResponse:
    """The panel's ☰: a real web page (the playlist) in the pop-out window."""
    try:
        body: Any = await request.json()
    except Exception:  # noqa: BLE001 - empty or malformed body
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body_must_be_object"}, status_code=400)
    code, payload = await _off_loop(_forward_json, "/api/window/manage", body, 15.0)
    return JSONResponse(payload, status_code=code)


def _version_dict() -> dict:
    """Which exact build is running: version, commit, dates, dirty, channel.

    Read through the vendored ``version_stamp`` (BUILD_INFO.json -> live git -> plugin.yaml),
    the same module the CLI and any other surface use, so the chip cannot disagree with them.
    """
    module = None
    for loader in (
        lambda: __import__("aura_core.version_stamp", fromlist=["version_stamp"]),
        lambda: __import__("aura.version_stamp", fromlist=["version_stamp"]),
    ):
        try:
            module = loader()
            break
        except Exception:  # noqa: BLE001 - try the next import shape
            continue
    if module is None:
        try:
            if str(_PLUGIN_ROOT) not in sys.path:
                sys.path.insert(0, str(_PLUGIN_ROOT))
            module = __import__("aura_core.version_stamp", fromlist=["version_stamp"])
        except Exception:  # noqa: BLE001 - a status line must always answer
            module = None
    if module is not None:
        try:
            return module.as_dict()
        except Exception:  # noqa: BLE001
            logger.info("aura dashboard: version stamp unreadable", exc_info=True)
    return {"version": "unknown", "commit": "", "commit_short": "", "commit_date": "",
            "built_at": "", "channel": "release", "dirty": False, "source": "manifest"}


@router.get("/version")
@router.get("/api/v1/version")
def version_route() -> dict:
    """The header chip's only source — never a number compiled into the desktop bundle."""
    return _version_dict()


# ---------------------------------------------------------------------------
# Playlist resolution
#
# A YouTube playlist embed starts at item #1, and if that item has embedding
# disabled the whole playlist shows "video unavailable". Listing the episodes
# lets Aura skip past such items instead of dying on them. Done here (not in the
# renderer) because the playlist page is cross-origin and sends no CORS headers.
# No API key: the public playlist page carries ytInitialData.
# ---------------------------------------------------------------------------

_PLAYLIST_CACHE: dict[str, tuple[float, list[dict]]] = {}
_PLAYLIST_TTL = 300.0
_LIST_RE = re.compile(r"[A-Za-z0-9_-]{10,64}")
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/124.0.0.0 Safari/537.36")


def _initial_data(html: str) -> Any:
    """The page's ``ytInitialData`` object, or None.

    Decoding from the first ``{`` after the assignment is bracket-safe (unlike a
    greedy regex): the object carries braces of its own, and a later
    ``<script>`` block would otherwise be pulled into the match.
    """
    marker = html.find("ytInitialData")
    if marker < 0:
        return None
    start = html.find("{", marker)
    if start < 0:
        return None
    try:
        data, _end = json.JSONDecoder().raw_decode(html[start:])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _walkPlaylist(node: Any, out: list[dict]) -> None:
    if isinstance(node, dict):
        renderer = node.get("playlistVideoRenderer")
        if isinstance(renderer, dict):
            vid = renderer.get("videoId")
            title_obj = renderer.get("title") or {}
            title = ""
            runs = title_obj.get("runs") if isinstance(title_obj, dict) else None
            if isinstance(runs, list):
                title = "".join(str(part.get("text", "")) for part in runs if isinstance(part, dict))
            elif isinstance(title_obj, dict) and isinstance(title_obj.get("simpleText"), str):
                title = title_obj["simpleText"]
            length = ""
            length_obj = renderer.get("lengthText")
            if isinstance(length_obj, dict) and isinstance(length_obj.get("simpleText"), str):
                length = length_obj["simpleText"]
            if isinstance(vid, str) and len(vid) == 11:
                out.append({"videoId": vid, "title": title.strip()[:160], "length": length})
        # YouTube's newer playlist UI: `lockupViewModel` carries the same facts.
        lockup = node.get("lockupViewModel")
        if isinstance(lockup, dict):
            vid = lockup.get("contentId")
            title = ""
            meta = lockup.get("metadata") or {}
            lockup_meta = meta.get("lockupMetadataViewModel") if isinstance(meta, dict) else None
            if isinstance(lockup_meta, dict):
                title_obj = lockup_meta.get("title") or {}
                if isinstance(title_obj, dict) and isinstance(title_obj.get("content"), str):
                    title = title_obj["content"]
            length = ""
            image = lockup.get("contentImage") or {}
            thumb = image.get("thumbnailViewModel") if isinstance(image, dict) else None
            if isinstance(thumb, dict):
                for overlay in thumb.get("overlays") or []:
                    bottom = overlay.get("thumbnailBottomOverlayViewModel") if isinstance(overlay, dict) else None
                    for badge in (bottom or {}).get("badges") or []:
                        view = badge.get("thumbnailBadgeViewModel") if isinstance(badge, dict) else None
                        if isinstance(view, dict) and isinstance(view.get("text"), str) and view["text"]:
                            length = view["text"]
                            break
                    if length:
                        break
            if isinstance(vid, str) and len(vid) == 11:
                out.append({"videoId": vid, "title": title.strip()[:160], "length": length})
        for value in node.values():
            _walkPlaylist(value, out)
    elif isinstance(node, list):
        for value in node:
            _walkPlaylist(value, out)


def playlistItems(list_id: str) -> list[dict]:
    """Episodes of a playlist, newest fetch cached for 5 minutes. Never raises."""
    if not isinstance(list_id, str) or not _LIST_RE.fullmatch(list_id):
        return []
    now = time.time()
    hit = _PLAYLIST_CACHE.get(list_id)
    if hit and now - hit[0] < _PLAYLIST_TTL:
        return hit[1]
    request = urllib.request.Request(
        f"https://www.youtube.com/playlist?list={list_id}&hl=en",
        headers={"User-Agent": _UA, "Accept-Language": "en"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        html = response.read().decode("utf-8", "replace")
    data = _initial_data(html)
    if data is None:
        return []
    found: list[dict] = []
    _walkPlaylist(data, found)
    seen: set[str] = set()
    items: list[dict] = []
    for item in found:
        if item["videoId"] in seen:
            continue
        seen.add(item["videoId"])
        items.append(item)
    _PLAYLIST_CACHE[list_id] = (now, items)
    return items


@router.get("/playlist")
def playlist(id: str = "") -> dict:
    try:
        items = playlistItems(id)
    except Exception as exc:  # noqa: BLE001 - the door must always answer
        logger.info("aura dashboard: playlist failed (%s)", type(exc).__name__)
        return {"ok": False, "error": type(exc).__name__, "items": []}
    return {"ok": True, "items": items}


# ---------------------------------------------------------------------------
# [watch lane] YouTube search — "Hermes, find me something to watch"
#
# Same keyless trick as playlist resolution above, but driven by the shared
# ``aura_core.search`` module so the dashboard and the ``aura_watch`` tool can
# never disagree about a result. Runs in the dashboard process, so it calls the
# module directly — no loopback round trip, no token to carry.
# ---------------------------------------------------------------------------

def _search_module():
    """The aura_core.search module, preferring the already-imported instance."""
    for name, module in list(sys.modules.items()):
        if module is None:
            continue
        if name == "aura_core.search" or name.endswith(".aura_core.search"):
            return module
    for loader in (
        lambda: __import__("aura_core.search", fromlist=["search"]),
        lambda: __import__("aura.aura_core.search", fromlist=["search"]),
    ):
        try:
            return loader()
        except Exception:  # noqa: BLE001 - try the other import shape
            continue
    try:
        if str(_PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(_PLUGIN_ROOT))
        return __import__("aura_core.search", fromlist=["search"])
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: search module unavailable (%s)", type(exc).__name__)
        return None


def search_payload(q: str = "", limit: int = 6) -> dict:
    """Numbered YouTube results for ``q``; an outage is an empty list, not a 500."""
    module = _search_module()
    if module is None:
        return {"ok": False, "error": "search_unavailable", "items": []}
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = 6
    wanted = max(1, min(12, wanted))
    try:
        items = module.youtube_search(q, wanted)
    except Exception as exc:  # noqa: BLE001 - the door must always answer
        logger.info("aura dashboard: search failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "search_failed", "items": []}
    if not items:
        return {"ok": True, "query": str(q or ""), "count": 0, "items": [],
                "note": "Nothing came back; YouTube may be unreachable or nothing matched."}
    return {"ok": True, "query": str(q or ""), "count": len(items), "items": items}


@router.get("/search")
def search_route(q: str = "", limit: int = 6) -> dict:
    return search_payload(q, limit)


# ---------------------------------------------------------------------------
# [listen lane] Radio: search / popular / presets / favorites / resolve
#
# These are dashboard routes (mounted at /api/plugins/aura/radio/...) backed by
# aura_core.radio. They run in the dashboard process, so they can call the
# radio module directly — no loopback round trip, no token to carry.
# Every payload builder is callable without FastAPI (tests do exactly that),
# and none of them raise: an unreachable Radio Browser answers with the
# curated presets and a plain error string.
# ---------------------------------------------------------------------------

def _radio_module():
    """The aura_core.radio module, preferring the already-imported instance."""
    for name, module in list(sys.modules.items()):
        if module is None:
            continue
        if name == "aura_core.radio" or name.endswith(".aura_core.radio"):
            return module
    for loader in (
        lambda: __import__("aura_core.radio", fromlist=["radio"]),
        lambda: __import__("aura.aura_core.radio", fromlist=["radio"]),
    ):
        try:
            return loader()
        except Exception:  # noqa: BLE001 - try the other import shape
            continue
    try:
        if str(_PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(_PLUGIN_ROOT))
        return __import__("aura_core.radio", fromlist=["radio"])
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: radio module unavailable (%s)", type(exc).__name__)
        return None


def _preset_fallback(q: str = "", tag: str = "") -> list[dict]:
    """Curated presets, optionally narrowed by a substring match."""
    module = _radio_module()
    try:
        rows = module.presets() if module is not None else []
    except Exception:  # noqa: BLE001
        rows = []
    needle = (q or "").strip().lower()
    want = (tag or "").strip().lower()
    out = []
    for row in rows:
        name = str(row.get("name", "")).lower()
        tags = [str(t).lower() for t in row.get("tags") or []]
        if needle and needle not in name and not any(needle in t for t in tags):
            continue
        if want and not any(want in t for t in tags):
            continue
        out.append(row)
    return out


def radio_search_payload(q: str = "", tag: str = "", limit: int = 30) -> dict:
    """Stations matching ``q``/``tag``; presets are the outage fallback."""
    module = _radio_module()
    if module is None:
        return {"ok": False, "error": "radio_unavailable", "stations": [], "fallback": True}
    try:
        stations = module.search(q, tag, limit)
        return {"ok": True, "stations": stations, "source": "radiobrowser"}
    except module.RadioUnavailable as exc:
        logger.info("aura dashboard: radio search offline (%s)", type(exc).__name__)
        return {"ok": False, "error": "radio_unreachable", "stations": _preset_fallback(q, tag),
                "fallback": True}
    except module.RadioError as exc:
        return {"ok": False, "error": str(exc), "stations": [], "fallback": False}
    except Exception as exc:  # noqa: BLE001 - the door must always answer
        logger.info("aura dashboard: radio search failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "radio_failed", "stations": _preset_fallback(q, tag),
                "fallback": True}


def radio_popular_payload(limit: int = 24) -> dict:
    module = _radio_module()
    if module is None:
        return {"ok": False, "error": "radio_unavailable", "stations": _preset_fallback()}
    try:
        return {"ok": True, "stations": module.popular(limit)}
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: radio popular failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "radio_failed", "stations": _preset_fallback()}


def radio_presets_payload() -> dict:
    return {"ok": True, "stations": _preset_fallback()}


def radio_favorites_payload() -> dict:
    module = _radio_module()
    if module is None:
        return {"ok": False, "error": "radio_unavailable", "stations": []}
    try:
        return {"ok": True, "stations": module.favorites()}
    except module.RadioError as exc:
        return {"ok": False, "error": str(exc), "stations": []}
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: radio favorites failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "radio_failed", "stations": []}


def radio_favorite_add(body: Any) -> tuple[int, dict]:
    """POST /radio/favorites — add (or replace) one station. ``(status, body)``."""
    module = _radio_module()
    if module is None:
        return 503, {"ok": False, "error": "radio_unavailable"}
    if not isinstance(body, dict):
        return 400, {"ok": False, "error": "body_must_be_object"}
    try:
        station = module.add_favorite(body)
    except module.RadioError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: favorite add failed (%s)", type(exc).__name__)
        return 500, {"ok": False, "error": "radio_failed"}
    return 200, {"ok": True, "station": station, "stations": radio_favorites_payload()["stations"]}


def radio_favorite_remove(sid: str) -> tuple[int, dict]:
    module = _radio_module()
    if module is None:
        return 503, {"ok": False, "error": "radio_unavailable"}
    if not isinstance(sid, str) or not sid.strip():
        return 400, {"ok": False, "error": "id_required"}
    try:
        removed = module.remove_favorite(sid.strip())
    except module.RadioError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: favorite remove failed (%s)", type(exc).__name__)
        return 500, {"ok": False, "error": "radio_failed"}
    return (200 if removed else 404), {"ok": removed,
                                       "stations": radio_favorites_payload()["stations"]}


def radio_resolve_payload(url: str) -> dict:
    """.pls/.m3u -> the first public stream URL (validated, never a private host)."""
    module = _radio_module()
    if module is None:
        return {"ok": False, "error": "radio_unavailable", "url": ""}
    try:
        return {"ok": True, "url": module.prepare_stream(url)}
    except module.RadioError as exc:
        return {"ok": False, "error": str(exc), "url": ""}
    except Exception as exc:  # noqa: BLE001
        logger.info("aura dashboard: radio resolve failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "radio_failed", "url": ""}


@router.get("/radio/search")
def radio_search(q: str = "", tag: str = "", limit: int = 30) -> dict:
    return radio_search_payload(q, tag, limit)


@router.get("/radio/popular")
def radio_popular(limit: int = 24) -> dict:
    return radio_popular_payload(limit)


@router.get("/radio/presets")
def radio_presets() -> dict:
    return radio_presets_payload()


@router.get("/radio/favorites")
def radio_favorites() -> dict:
    return radio_favorites_payload()


@router.post("/radio/favorites")
async def radio_favorite_create(request: Request) -> JSONResponse:
    try:
        body: Any = await request.json()
    except Exception:  # noqa: BLE001 - empty or malformed body
        body = {}
    code, payload = radio_favorite_add(body)
    return JSONResponse(payload, status_code=code)


@router.delete("/radio/favorites")
def radio_favorite_delete(id: str = "") -> JSONResponse:
    code, payload = radio_favorite_remove(id)
    return JSONResponse(payload, status_code=code)


@router.get("/radio/resolve")
def radio_resolve(url: str = "") -> dict:
    return radio_resolve_payload(url)


@router.post("/control")
async def control(request: Request) -> JSONResponse:
    try:
        body: Any = await request.json()
    except Exception:  # noqa: BLE001 - empty or malformed body
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body_must_be_object"}, status_code=400)
    code, payload = await _off_loop(control_payload, body)
    return JSONResponse(payload, status_code=code)


# ---------------------------------------------------------------------------
# Same-origin visualizer proxy: /api/plugins/aura/view/* -> loopback server
#
# The Aura server binds 127.0.0.1:<ephemeral> and rejects non-loopback Host
# headers, so it can never be reached directly through a reverse proxy.
# Serving the page through the dashboard (already proxied by NPM) fixes that:
# the desktop iframe gets a relative URL, the page's relative asset loads
# resolve under /view/, and its absolute /api/... and /healthz calls are
# rewritten in the served JS/HTML to /view/api/... and /view/healthz.
# The token is injected server-side as a Bearer header; the browser only
# ever carries it in the initial ?token= query, as before.
# ---------------------------------------------------------------------------

_REWRITE_PATHS = {"/", "/index.html", "/player.html", "/aura.js", "/audio.js"}


def _rewrite_for_view(text: str) -> str:
    """Point the page's absolute Aura calls at the /view proxy."""
    if VIEW_PREFIX in text:
        return text
    out = text.replace("'/api/", f"'{VIEW_PREFIX}/api/")
    out = out.replace('"/api/', f'"{VIEW_PREFIX}/api/')
    out = out.replace("'/healthz'", f"'{VIEW_PREFIX}/healthz'")
    out = out.replace('"/healthz"', f'"{VIEW_PREFIX}/healthz"')
    return out


async def _view_forward(request: Request, upstream_path: str) -> Response:
    # Imported here, not at module top: this file must import cleanly even
    # when FastAPI is stubbed (tests) or only partially available.
    from fastapi.responses import Response, StreamingResponse

    _server, port, token = _live()
    if port is None:
        return JSONResponse({"ok": False, "error": "server_not_running"}, status_code=503)
    target = f"http://127.0.0.1:{port}{upstream_path}"
    if request.url.query:
        target += f"?{request.url.query}"
    headers = {
        "Host": f"127.0.0.1:{port}",
        "Authorization": f"Bearer {token}",
        "Accept": request.headers.get("accept", "*/*"),
    }
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = content_type
    body = await request.body()
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx ships with Hermes
        return JSONResponse({"ok": False, "error": "proxy_unavailable"}, status_code=502)
    timeout = httpx.Timeout(30.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await client.request(
                request.method, target, headers=headers, content=body or None)
        except Exception as exc:  # noqa: BLE001 - proxy must answer, not raise
            logger.info("aura view proxy: %s %s failed (%s)", request.method, upstream_path, type(exc).__name__)
            return JSONResponse({"ok": False, "error": "server_unreachable"}, status_code=502)
    out_headers = {}
    for key in ("content-type", "cache-control", "set-cookie"):
        if key in resp.headers:
            out_headers[key] = resp.headers[key]
    if upstream_path in _REWRITE_PATHS and resp.status_code == 200:
        try:
            rewritten = _rewrite_for_view(resp.text)
        except Exception:  # noqa: BLE001 - serve unrewritten rather than fail
            rewritten = None
        if rewritten is not None:
            return Response(rewritten, status_code=resp.status_code,
                            headers=out_headers, media_type=out_headers.get("content-type"))
    return Response(resp.content, status_code=resp.status_code, headers=out_headers)


@router.api_route("/view", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def view_root(request: Request) -> Response:
    return await _view_forward(request, "/")


@router.api_route("/view/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def view_proxy(request: Request, path: str) -> Response:
    return await _view_forward(request, "/" + path)


@router.websocket("/view/api/stream")
async def view_stream(websocket: WebSocket) -> None:
    """Relay the Aura WebSocket (features/mood/config + binary PCM) to the loopback server."""
    _server, port, token = _live()
    if port is None:
        await websocket.close(code=1011)
        return
    await websocket.accept()
    try:
        import websockets.asyncio.client as ws_client
    except ImportError:  # pragma: no cover
        await websocket.close(code=1011)
        return
    try:
        upstream = await ws_client.connect(
            f"ws://127.0.0.1:{port}/api/stream?token={token}", max_size=None)
    except Exception as exc:  # noqa: BLE001
        logger.info("aura view ws: upstream connect failed (%s)", type(exc).__name__)
        await websocket.close(code=1011)
        return

    async def _down() -> None:
        try:
            async for message in upstream:
                await websocket.send_bytes(message) if isinstance(message, bytes) else await websocket.send_text(message)
        except Exception:  # noqa: BLE001 - either side closing ends the relay
            pass

    async def _up() -> None:
        try:
            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                if "bytes" in message and message["bytes"] is not None:
                    await upstream.send(message["bytes"])
                elif "text" in message and message["text"] is not None:
                    await upstream.send(message["text"])
        except Exception:  # noqa: BLE001
            pass

    import asyncio as _asyncio
    tasks = [_asyncio.create_task(_down()), _asyncio.create_task(_up())]
    try:
        await _asyncio.wait(tasks, return_when=_asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        try:
            await upstream.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass
