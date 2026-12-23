"""macOS loopback probe must accept sounddevice.DeviceList, not only builtin lists.

sounddevice >= 0.5 returns a custom ``DeviceList`` sequence from
``query_devices()``, which is not a ``list`` subclass. The probe has to iterate
it anyway or it reports "no virtual loopback device" with BlackHole installed.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Sequence

from aura_core.capture import macos


class DeviceList(Sequence):
    """Minimal stand-in for sounddevice.DeviceList: a Sequence, not a list."""

    def __init__(self, items):
        self._items = list(items)

    def __getitem__(self, index):
        return self._items[index]

    def __len__(self):
        return len(self._items)


def _fake_sounddevice(devices):
    return types.SimpleNamespace(query_devices=lambda: DeviceList(devices))


def test_probe_finds_blackhole_in_non_list_device_list(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    devices = [
        {"name": "Mac mini Speakers", "max_input_channels": 0},
        {"name": "BlackHole 2ch", "max_input_channels": 2},
    ]
    monkeypatch.setattr(macos, "import_sounddevice", lambda: _fake_sounddevice(devices))
    assert macos.MacosCapture.probe() == (True, "virtual device #1")


def test_probe_skips_output_only_virtual_devices(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    devices = [{"name": "BlackHole 2ch", "max_input_channels": 0}]
    monkeypatch.setattr(macos, "import_sounddevice", lambda: _fake_sounddevice(devices))
    ok, reason = macos.MacosCapture.probe()
    assert ok is False
    assert "no virtual loopback device" in reason
