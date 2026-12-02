"""Prove macOS capture end to end on a real Mac runner.

Run after BlackHole is installed and set as the default output. Plays a tone
through the default output, reads it back through Aura's own macOS backend
(the same open_capture path the server uses), then checks silence reads as
silence once playback stops.
"""
import math
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aura_core.capture import base  # noqa: E402
from aura_core.capture.macos import MacosCapture  # noqa: E402


def tone(path: Path, seconds: float = 8.0, hz: float = 440.0) -> None:
    rate = 48000
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            v = int(0.5 * 32767 * math.sin(2 * math.pi * hz * i / rate))
            frames += struct.pack("<hh", v, v)
        w.writeframes(bytes(frames))


def rms_for(cap, seconds: float) -> float:
    total, count, deadline = 0.0, 0, time.time() + seconds
    while time.time() < deadline:
        chunk = cap.read(base.FRAME_SAMPLES)
        if not chunk:
            time.sleep(0.01)
            continue
        samples = struct.unpack("<%df" % (len(chunk) // 4), chunk)
        total += sum(s * s for s in samples)
        count += len(samples)
    return math.sqrt(total / count) if count else 0.0


def main() -> int:
    ok, why = MacosCapture.probe()
    print(f"probe: {ok} ({why})", flush=True)
    if not ok:
        return 1
    print(f"best backend: {base.best_backend()}", flush=True)
    cap = base.open_capture("macos")
    print(f"opened: {type(cap).__name__}", flush=True)
    if not isinstance(cap, MacosCapture):
        cap.close()
        print("FAIL: open_capture fell back instead of using the macOS backend", flush=True)
        return 1
    try:
        quiet_before = rms_for(cap, 1.5)
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "tone.wav"
            tone(wav)
            player = subprocess.Popen(["afplay", str(wav)])
            time.sleep(1.0)
            loud = rms_for(cap, 3.0)
            player.terminate()
            player.wait(timeout=5)
        time.sleep(1.0)
        quiet_after = rms_for(cap, 1.5)
    finally:
        cap.close()
    print(f"rms silence before={quiet_before:.5f} tone={loud:.5f} silence after={quiet_after:.5f}", flush=True)
    if loud < 0.05:
        print("FAIL: the tone did not reach Aura's capture", flush=True)
        return 1
    if quiet_after > loud / 10:
        print("FAIL: silence after the tone is not quiet", flush=True)
        return 1
    print("PASS: macOS capture hears system audio through BlackHole and goes quiet when it stops", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
