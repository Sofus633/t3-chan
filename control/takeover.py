"""Instant physical human-takeover monitor (Skydive safety guarantee).

Watches physical /dev/input/event* mouse and keyboard streams (ignoring our own
virtual t3-chan-uinput-* devices). The instant the human physically moves their
mouse beyond a tiny jitter threshold, clicks a physical button, or presses a key,
the monitor sets `abort_event` in <1ms and triggers the takeover callback.
"""
from __future__ import annotations

import glob
import os
import selectors
import struct
import threading
import time
from typing import Callable

from .input_engine import VIRTUAL_KBD_NAME, VIRTUAL_POINTER_NAME

EVENT_FMT = "@llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FMT)
EV_KEY = 0x01
EV_REL = 0x02
REL_X = 0x00
REL_Y = 0x01
KEY_ESC = 1


def _sysfs_name(path: str) -> str:
    try:
        with open(f"/sys/class/input/{os.path.basename(path)}/device/name") as f:
            return f.read().strip()
    except OSError:
        return ""


def _has_pointer_or_kbd_caps(event_path: str) -> bool:
    """Detect physical mice & keyboards via sysfs capabilities (vendor-agnostic)."""
    base = f"/sys/class/input/{os.path.basename(event_path)}/device/capabilities"
    try:
        rel_hex = open(f"{base}/rel").read().strip()
        # Bits 0 (REL_X) and 1 (REL_Y) indicate a relative pointer/mouse
        if int(rel_hex.split()[-1], 16) & 0x3 == 0x3:
            return True
    except (OSError, ValueError, IndexError):
        pass
    try:
        key_hex = open(f"{base}/key").read().strip()
        # Bit 1 (KEY_ESC) or low key bits 1..30 indicate a real keyboard
        low_word = int(key_hex.split()[-1], 16)
        if (low_word & 0x2) and (low_word & 0x7FFFE) > 0xFF:
            return True
    except (OSError, ValueError, IndexError):
        pass
    return False


def discover_physical_devices() -> list[tuple[str, str]]:
    """Return readable physical mouse/keyboard /dev/input/event* devices."""
    by_id_targets: set[str] = set()
    for pat in ("/dev/input/by-id/*-event-mouse", "/dev/input/by-id/*-event-kbd"):
        for link in glob.glob(pat):
            by_id_targets.add(os.path.realpath(link))

    out: list[tuple[str, str]] = []
    for path in sorted(glob.glob("/dev/input/event*")):
        name = _sysfs_name(path)
        low = name.lower()
        if not name:
            continue
        if VIRTUAL_POINTER_NAME in low or VIRTUAL_KBD_NAME in low or "t3-chan" in low:
            continue
        real = os.path.realpath(path)
        if real not in by_id_targets and not _has_pointer_or_kbd_caps(path):
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            out.append((path, name))
        except OSError:
            continue
    return out


class TakeoverMonitor:
    """Monitors physical human input and immediately yields agent control."""

    def __init__(
        self,
        on_takeover: Callable[[str], None] | None = None,
        mouse_move_threshold: int = 16,
        enabled: bool = True,
    ):
        self.on_takeover = on_takeover
        self.mouse_move_threshold = max(1, int(mouse_move_threshold))
        self.enabled = enabled
        self.abort_event = threading.Event()
        self._armed = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_reason: str = ""
        self.takeover_count: int = 0
        self._accum_motion: int = 0
        self._last_motion_t: float = 0.0

    def arm(self) -> None:
        """Arm takeover detection before an agent action burst starts."""
        self.abort_event.clear()
        self.last_reason = ""
        self._accum_motion = 0
        self._armed.set()

    def disarm(self) -> None:
        """Disarm while agent is idle so normal user activity doesn't log takeovers."""
        self._armed.clear()

    def trigger_manual_stop(self, reason: str = "manual stop") -> None:
        self._trigger(reason)

    def _trigger(self, reason: str) -> None:
        if not self.abort_event.is_set():
            self.last_reason = reason
            self.takeover_count += 1
            self.abort_event.set()
            self._armed.clear()
            if self.on_takeover:
                try:
                    self.on_takeover(reason)
                except Exception:
                    pass

    def process_event(self, etype: int, code: int, value: int, dev_name: str = "physical") -> bool:
        """Process a single raw input_event tuple (exposed for deterministic unit tests)."""
        if not self._armed.is_set():
            return False
        if etype == EV_KEY and value == 1:
            if code == KEY_ESC:
                self._trigger(f"ESC panic key on {dev_name}")
            else:
                self._trigger(f"physical key/button {code} on {dev_name}")
            return True
        if etype == EV_REL and code in (REL_X, REL_Y):
            now = time.monotonic()
            if now - self._last_motion_t > 0.25:
                self._accum_motion = 0
            self._last_motion_t = now
            self._accum_motion += abs(value)
            if self._accum_motion >= self.mouse_move_threshold:
                self._trigger(f"physical mouse movement on {dev_name}")
                return True
        return False

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="t3-chan-takeover", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _loop(self) -> None:
        devs = discover_physical_devices()
        if not devs:
            return
        sel = selectors.DefaultSelector()
        fds: dict[int, str] = {}
        for path, name in devs:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                fds[fd] = name
                sel.register(fd, selectors.EVENT_READ, name)
            except OSError:
                continue
        if not fds:
            sel.close()
            return
        try:
            while not self._stop.is_set():
                for key, _ in sel.select(timeout=0.1):
                    dev_name = key.data
                    try:
                        data = os.read(key.fileobj, EVENT_SIZE * 32)
                    except OSError:
                        continue
                    for off in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
                        _, _, etype, code, value = struct.unpack(EVENT_FMT, data[off : off + EVENT_SIZE])
                        self.process_event(etype, code, value, dev_name)
        finally:
            sel.close()
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
