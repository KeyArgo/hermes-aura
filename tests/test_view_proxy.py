"""The /view/ same-origin proxy: status URL and asset rewriting.

The Aura server binds 127.0.0.1 on an ephemeral port, so a status URL built
from that address is useless to anyone reaching Hermes through a reverse
proxy. status_payload must hand out the dashboard-relative /view/ URL, and
_rewrite_for_view must point the served page's absolute /api and /healthz
calls back through /view/ so they stay same-origin.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load_plugin_api():
    class Router:
        def _record(self, method):
            def decorator(path):
                return lambda fn: fn
            return decorator

        def get(self, path):
            return self._record("GET")(path)

        def post(self, path):
            return self._record("POST")(path)

        def delete(self, path):
            return self._record("DELETE")(path)

        def api_route(self, path, **kwargs):
            return self._record("API")(path)

        def websocket(self, path):
            return self._record("WS")(path)

    fake = types.ModuleType("fastapi")
    fake.APIRouter = Router
    fake.Request = object
    responses = types.ModuleType("fastapi.responses")
    responses.JSONResponse = lambda payload, status_code=200: payload
    fake.responses = responses
    sys.modules["fastapi"] = fake
    sys.modules["fastapi.responses"] = responses
    import importlib

    sys.modules.pop("dashboard.plugin_api", None)
    return importlib.import_module("dashboard.plugin_api")


def test_status_url_is_same_origin_view_prefix(monkeypatch):
    api = _load_plugin_api()
    monkeypatch.setattr(api, "_live", lambda: (None, 4567, "s3cr3t"))
    payload = api.status_payload()
    assert payload["url"] == "/api/plugins/aura/view/?token=s3cr3t"
    assert "127.0.0.1" not in payload["url"]


def test_status_url_empty_when_server_down(monkeypatch):
    api = _load_plugin_api()
    monkeypatch.setattr(api, "_live", lambda: (None, None, None))
    assert api.status_payload()["url"] == ""


def test_rewrite_for_view_rewrites_api_and_healthz():
    api = _load_plugin_api()
    out = api._rewrite_for_view(
        "fetch('/api/state'); fetch(\"/api/stream\"); fetch('/healthz');"
    )
    assert "'/api/plugins/aura/view/api/state'" in out
    assert '"/api/plugins/aura/view/api/stream"' in out
    assert "'/api/plugins/aura/view/healthz'" in out
    assert "'/api/state'" not in out


def test_rewrite_for_view_is_idempotent():
    api = _load_plugin_api()
    once = api._rewrite_for_view("fetch('/api/state')")
    assert api._rewrite_for_view(once) == once
