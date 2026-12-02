"""macOS capture must find BlackHole in sounddevice's real device list.

sounddevice.query_devices() returns a DeviceList, a tuple subclass, not a list.
The finder used to accept only lists, so on a real Mac it never saw any device
and capture reported "install BlackHole" with BlackHole installed.
"""
import sys

from aura_core.capture import macos


class DeviceList(tuple):
    """Same shape as sounddevice.DeviceList."""


class FakeSd:
    def __init__(self, devices):
        self._devices = devices

    def query_devices(self):
        return self._devices


DEVICES = DeviceList((
    {"name": "MacBook Pro Microphone", "max_input_channels": 1},
    {"name": "MacBook Pro Speakers", "max_input_channels": 0},
    {"name": "BlackHole 2ch", "max_input_channels": 2},
))


def test_finds_blackhole_in_sounddevice_device_list():
    assert macos._find_virtual_device(FakeSd(DEVICES)) == 2


def test_never_picks_the_microphone():
    only_mic = DeviceList(({"name": "MacBook Pro Microphone", "max_input_channels": 1},))
    assert macos._find_virtual_device(FakeSd(only_mic)) is None


def test_probe_reports_the_device_on_darwin(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macos, "import_sounddevice", lambda: FakeSd(DEVICES))
    ok, why = macos.MacosCapture.probe()
    assert ok, why
    assert "#2" in why
