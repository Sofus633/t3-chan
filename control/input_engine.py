"""Sub-millisecond kernel-level virtual mouse & keyboard engine via /dev/uinput.

Designed for Real-time Pilot desktop control on Linux (Wayland & X11):
- Persistent virtual absolute tablet + relative mouse + scroll wheel (0ms spawn overhead)
- Persistent virtual keyboard with automatic `wtype` fallback for non-ASCII Unicode text
- Instant abort checking between every micro-step + emergency release_all()
- Full dry-run simulation mode for safe automated testing
"""
from __future__ import annotations

import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .display import DesktopGeometry, detect_geometry
from .draw_overlay import DrawOverlay

try:
    from evdev import AbsInfo, UInput, ecodes
    HAS_EVDEV = True
except ImportError:
    AbsInfo = None  # type: ignore
    UInput = None  # type: ignore
    ecodes = None  # type: ignore
    HAS_EVDEV = False

ABS_MAX = 65535
VIRTUAL_POINTER_NAME = "t3-chan-uinput-pointer"
VIRTUAL_KBD_NAME = "t3-chan-uinput-kbd"


def _build_key_maps() -> tuple[dict[str, int], dict[str, tuple[int, bool]]]:
    if not HAS_EVDEV:
        return {}, {}
    e = ecodes
    special = {
        "enter": e.KEY_ENTER,
        "return": e.KEY_ENTER,
        "tab": e.KEY_TAB,
        "esc": e.KEY_ESC,
        "escape": e.KEY_ESC,
        "backspace": e.KEY_BACKSPACE,
        "bs": e.KEY_BACKSPACE,
        "delete": e.KEY_DELETE,
        "del": e.KEY_DELETE,
        "space": e.KEY_SPACE,
        "up": e.KEY_UP,
        "down": e.KEY_DOWN,
        "left": e.KEY_LEFT,
        "right": e.KEY_RIGHT,
        "home": e.KEY_HOME,
        "end": e.KEY_END,
        "pageup": e.KEY_PAGEUP,
        "pgup": e.KEY_PAGEUP,
        "pagedown": e.KEY_PAGEDOWN,
        "pgdn": e.KEY_PAGEDOWN,
        "insert": e.KEY_INSERT,
        "ctrl": e.KEY_LEFTCTRL,
        "control": e.KEY_LEFTCTRL,
        "alt": e.KEY_LEFTALT,
        "shift": e.KEY_LEFTSHIFT,
        "super": e.KEY_LEFTMETA,
        "meta": e.KEY_LEFTMETA,
        "win": e.KEY_LEFTMETA,
        "cmd": e.KEY_LEFTMETA,
        "f1": e.KEY_F1, "f2": e.KEY_F2, "f3": e.KEY_F3, "f4": e.KEY_F4,
        "f5": e.KEY_F5, "f6": e.KEY_F6, "f7": e.KEY_F7, "f8": e.KEY_F8,
        "f9": e.KEY_F9, "f10": e.KEY_F10, "f11": e.KEY_F11, "f12": e.KEY_F12,
    }
    chars: dict[str, tuple[int, bool]] = {}
    for ch in "abcdefghijklmnopqrstuvwxyz":
        code = getattr(e, f"KEY_{ch.upper()}")
        chars[ch] = (code, False)
        chars[ch.upper()] = (code, True)
        special[ch] = code
    num_shifted = ")!@#$%^&*("
    for i, ch in enumerate("0123456789"):
        code = getattr(e, f"KEY_{ch}")
        chars[ch] = (code, False)
        chars[num_shifted[i]] = (code, True)
        special[ch] = code
    punct = [
        (" ", "", e.KEY_SPACE),
        ("-", "_", e.KEY_MINUS),
        ("=", "+", e.KEY_EQUAL),
        ("[", "{", e.KEY_LEFTBRACE),
        ("]", "}", e.KEY_RIGHTBRACE),
        ("\\", "|", e.KEY_BACKSLASH),
        (";", ":", e.KEY_SEMICOLON),
        ("'", '"', e.KEY_APOSTROPHE),
        ("`", "~", e.KEY_GRAVE),
        (",", "<", e.KEY_COMMA),
        (".", ">", e.KEY_DOT),
        ("/", "?", e.KEY_SLASH),
        ("\n", "", e.KEY_ENTER),
        ("\t", "", e.KEY_TAB),
    ]
    for lo, hi, code in punct:
        chars[lo] = (code, False)
        if hi:
            chars[hi] = (code, True)
    return special, chars


SPECIAL_KEYS, CHAR_MAP = _build_key_maps()


@dataclass
class ActionRecord:
    op: str
    params: dict
    elapsed_ms: float
    aborted: bool = False


class AbortedByUser(Exception):
    """Raised immediately when physical human input interrupts an agent batch."""


class InputEngine:
    """Persistent low-latency virtual mouse & keyboard controller."""

    def __init__(
        self,
        geometry: DesktopGeometry | None = None,
        dry_run: bool = False,
        max_actions_per_sec: float = 300.0,
    ):
        self.geometry = geometry or detect_geometry()
        self.dry_run = dry_run
        self.max_actions_per_sec = max(1.0, float(max_actions_per_sec))
        self._lock = threading.Lock()
        self._pointer: UInput | None = None
        self._kbd: UInput | None = None
        self._held_buttons: set[int] = set()
        self._held_keys: set[int] = set()
        self._last_ux: int = ABS_MAX // 2
        self._last_uy: int = ABS_MAX // 2
        self._draw: DrawOverlay | None = None
        self.history: list[ActionRecord] = []

        if not self.dry_run:
            self._open_devices()

    def _open_devices(self) -> None:
        if not HAS_EVDEV:
            raise RuntimeError("python-evdev is required for /dev/uinput control (install python-evdev)")
        e = ecodes
        ptr_caps = {
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE, e.BTN_SIDE, e.BTN_EXTRA, e.BTN_TOUCH],
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(value=0, min=0, max=ABS_MAX, fuzz=0, flat=0, resolution=0)),
                (e.ABS_Y, AbsInfo(value=0, min=0, max=ABS_MAX, fuzz=0, flat=0, resolution=0)),
            ],
            e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL],
        }
        all_keys = sorted(set(SPECIAL_KEYS.values()) | {c for c, _ in CHAR_MAP.values()})
        kbd_caps = {e.EV_KEY: all_keys}

        self._pointer = UInput(ptr_caps, name=VIRTUAL_POINTER_NAME)
        self._kbd = UInput(kbd_caps, name=VIRTUAL_KBD_NAME)
        # Brief settle so udev/libinput registers the virtual devices once at startup
        time.sleep(0.08)

    def refresh_geometry(self) -> DesktopGeometry:
        self.geometry = detect_geometry()
        if self._draw is not None:
            self._draw.geometry = self.geometry
        return self.geometry

    @property
    def draw_overlay(self) -> DrawOverlay:
        if self._draw is None:
            self._draw = DrawOverlay(geometry=self.geometry, dry_run=self.dry_run)
        return self._draw

    def draw_scheme(
        self,
        elements: list[dict] | None = None,
        *,
        action: str = "add",
        clear: bool = False,
        style: str | None = None,
        panel: bool | None = None,
        coord_space: str = "norm1000",
        ttl_ms: float | None = None,
        element_id: str | None = None,
        save_path: str | None = None,
    ) -> dict:
        """Excalidraw-style screen annotation overlay (lines, premade arrows, shapes, text, images)."""
        overlay = self.draw_overlay
        act = str(action or "add").lower().strip()
        if act == "clear":
            return overlay.clear()
        if act == "undo":
            return overlay.undo()
        if act == "redo":
            return overlay.redo()
        if act == "hide":
            return overlay.hide()
        if act == "show":
            return overlay.show()
        if act == "remove" and element_id is not None:
            return overlay.remove(element_id)
        return overlay.draw_scheme(
            elements=elements,
            clear=clear,
            style=style,
            panel=panel,
            coord_space=coord_space,
            ttl_ms=ttl_ms,
            save_path=save_path,
        )

    def close(self) -> None:
        with self._lock:
            self._release_all_locked()
            if self._draw is not None:
                self._draw.close()
                self._draw = None
            if self._pointer is not None:
                try:
                    self._pointer.close()
                except OSError:
                    pass
                self._pointer = None
            if self._kbd is not None:
                try:
                    self._kbd.close()
                except OSError:
                    pass
                self._kbd = None

    def release_all(self) -> None:
        with self._lock:
            self._release_all_locked()

    def _release_all_locked(self) -> None:
        if self.dry_run:
            self._held_buttons.clear()
            self._held_keys.clear()
            return
        if self._pointer and self._held_buttons:
            for btn in list(self._held_buttons):
                self._pointer.write(ecodes.EV_KEY, btn, 0)
            self._pointer.syn()
            self._held_buttons.clear()
        if self._kbd and self._held_keys:
            for code in list(self._held_keys):
                self._kbd.write(ecodes.EV_KEY, code, 0)
            self._kbd.syn()
            self._held_keys.clear()

    def _button_code(self, button: str) -> int:
        if not HAS_EVDEV:
            return {"left": 272, "right": 273, "middle": 274}.get(button.lower(), 272)
        return {
            "left": ecodes.BTN_LEFT,
            "right": ecodes.BTN_RIGHT,
            "middle": ecodes.BTN_MIDDLE,
            "side": ecodes.BTN_SIDE,
            "extra": ecodes.BTN_EXTRA,
        }.get(button.lower(), ecodes.BTN_LEFT)

    def _write_abs(self, ux: int, uy: int) -> None:
        self._last_ux, self._last_uy = ux, uy
        if self.dry_run or self._pointer is None:
            return
        self._pointer.write(ecodes.EV_ABS, ecodes.ABS_X, ux)
        self._pointer.write(ecodes.EV_ABS, ecodes.ABS_Y, uy)
        self._pointer.syn()

    def move(
        self,
        x: float,
        y: float,
        coord_space: str = "focused",
        smooth: bool = False,
        duration_ms: float = 0.0,
        abort_event: threading.Event | None = None,
    ) -> tuple[int, int]:
        ux, uy = self.geometry.to_uinput_abs(x, y, coord_space=coord_space, abs_max=ABS_MAX)
        duration_ms = max(0.0, min(5000.0, float(duration_ms)))
        if smooth and duration_ms > 8:
            steps = max(4, min(60, int(duration_ms / 8)))
            with self._lock:
                sx, sy = self._last_ux, self._last_uy
            step_dt = (duration_ms / 1000.0) / steps
            for i in range(1, steps + 1):
                if abort_event and abort_event.is_set():
                    raise AbortedByUser("Aborted during smooth move")
                t = i / steps
                # Cubic ease-out for crisp smooth pointer motion
                ease = 1.0 - (1.0 - t) ** 3
                cx = int(round(sx + (ux - sx) * ease))
                cy = int(round(sy + (uy - sy) * ease))
                with self._lock:
                    self._write_abs(cx, cy)
                if not self.dry_run:
                    time.sleep(step_dt)
        else:
            if abort_event and abort_event.is_set():
                raise AbortedByUser("Aborted before move")
            with self._lock:
                self._write_abs(ux, uy)
        return (ux, uy)

    def move_rel(self, dx: int, dy: int) -> None:
        with self._lock:
            if self.dry_run or self._pointer is None:
                return
            if dx:
                self._pointer.write(ecodes.EV_REL, ecodes.REL_X, int(dx))
            if dy:
                self._pointer.write(ecodes.EV_REL, ecodes.REL_Y, int(dy))
            self._pointer.syn()

    def click(
        self,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        count: int = 1,
        coord_space: str = "focused",
        smooth: bool = False,
        abort_event: threading.Event | None = None,
    ) -> None:
        if x is not None and y is not None:
            self.move(x, y, coord_space=coord_space, smooth=smooth, duration_ms=32.0 if smooth else 0.0, abort_event=abort_event)
            if not self.dry_run:
                time.sleep(0.002)
        code = self._button_code(button)
        clamped_count = max(1, min(10, int(count)))
        with self._lock:
            for i in range(clamped_count):
                if abort_event and abort_event.is_set():
                    self._release_all_locked()
                    raise AbortedByUser("Aborted during click")
                if not self.dry_run and self._pointer is not None:
                    self._pointer.write(ecodes.EV_KEY, code, 1)
                    self._pointer.syn()
                    self._held_buttons.add(code)
                    time.sleep(0.004)
                    self._pointer.write(ecodes.EV_KEY, code, 0)
                    self._pointer.syn()
                    self._held_buttons.discard(code)
                    if i + 1 < clamped_count:
                        time.sleep(0.035)

    def drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        coord_space: str = "focused",
        duration_ms: float = 120.0,
        abort_event: threading.Event | None = None,
    ) -> None:
        self.move(x1, y1, coord_space=coord_space, smooth=False, abort_event=abort_event)
        code = self._button_code(button)
        with self._lock:
            if not self.dry_run and self._pointer is not None:
                self._pointer.write(ecodes.EV_KEY, code, 1)
                self._pointer.syn()
                self._held_buttons.add(code)
                time.sleep(0.015)
        try:
            self.move(x2, y2, coord_space=coord_space, smooth=True, duration_ms=max(24.0, min(5000.0, float(duration_ms))), abort_event=abort_event)
        finally:
            with self._lock:
                if not self.dry_run and self._pointer is not None:
                    self._pointer.write(ecodes.EV_KEY, code, 0)
                    self._pointer.syn()
                    self._held_buttons.discard(code)

    def scroll(
        self,
        dy: int = 0,
        dx: int = 0,
        x: float | None = None,
        y: float | None = None,
        coord_space: str = "focused",
        abort_event: threading.Event | None = None,
    ) -> None:
        if x is not None and y is not None:
            self.move(x, y, coord_space=coord_space, smooth=False, abort_event=abort_event)
        with self._lock:
            if self.dry_run or self._pointer is None:
                return
            if dy:
                self._pointer.write(ecodes.EV_REL, ecodes.REL_WHEEL, int(dy))
            if dx:
                self._pointer.write(ecodes.EV_REL, ecodes.REL_HWHEEL, int(dx))
            self._pointer.syn()

    def key(self, combo: str, abort_event: threading.Event | None = None) -> None:
        parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
        if not parts:
            return
        if abort_event and abort_event.is_set():
            raise AbortedByUser("Aborted before key combo")
        if self.dry_run:
            return
        if not self._kbd:
            return
        codes = []
        for p in parts:
            if p not in SPECIAL_KEYS:
                raise ValueError(f"Unknown key name: '{p}' in combo '{combo}'")
            codes.append(SPECIAL_KEYS[p])
        with self._lock:
            try:
                for c in codes:
                    self._kbd.write(ecodes.EV_KEY, c, 1)
                    self._held_keys.add(c)
                self._kbd.syn()
                time.sleep(0.005)
            finally:
                for c in reversed(codes):
                    self._kbd.write(ecodes.EV_KEY, c, 0)
                    self._held_keys.discard(c)
                self._kbd.syn()

    def _paste_wayland(self, text: str) -> bool:
        """Ultra-fast layout- and Unicode-independent text entry via wl-copy + Ctrl+V (~15ms)."""
        wl_copy = shutil.which("wl-copy")
        if not wl_copy or not self._kbd:
            return False
        res = subprocess.run(
            [wl_copy, "--", text],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        if res.returncode != 0:
            return False
        time.sleep(0.008)
        self.key("ctrl+v")
        return True

    def type_text(self, text: str, abort_event: threading.Event | None = None, fast_paste: bool = True) -> None:
        if not text:
            return
        if abort_event and abort_event.is_set():
            raise AbortedByUser("Aborted before typing")
        if self.dry_run:
            return
        # Fast path for >8 chars on Wayland: wl-copy + Ctrl+V is ~30x faster than wtype (~15ms vs ~570ms)
        # and 100% layout-independent (AZERTY/QWERTZ/QWERTY + Unicode).
        if fast_paste and len(text) > 8 and self._paste_wayland(text):
            return
        # Prefer Wayland `wtype` when available for short strings (avoids touching clipboard)
        wtype = shutil.which("wtype")
        if wtype:
            res = subprocess.run([wtype, "--", text], capture_output=True, timeout=5, check=False)
            if res.returncode == 0:
                return
        if not self._kbd:
            return
        with self._lock:
            for ch in text:
                if abort_event and abort_event.is_set():
                    self._release_all_locked()
                    raise AbortedByUser("Aborted during typing")
                entry = CHAR_MAP.get(ch)
                if not entry:
                    continue
                code, need_shift = entry
                if need_shift:
                    self._kbd.write(ecodes.EV_KEY, ecodes.KEY_LEFTSHIFT, 1)
                    self._held_keys.add(ecodes.KEY_LEFTSHIFT)
                self._kbd.write(ecodes.EV_KEY, code, 1)
                self._kbd.syn()
                self._kbd.write(ecodes.EV_KEY, code, 0)
                if need_shift:
                    self._kbd.write(ecodes.EV_KEY, ecodes.KEY_LEFTSHIFT, 0)
                    self._held_keys.discard(ecodes.KEY_LEFTSHIFT)
                self._kbd.syn()
                time.sleep(0.001)

    def execute_batch(
        self,
        actions: list[dict],
        abort_event: threading.Event | None = None,
    ) -> list[dict]:
        """Execute a low-latency micro-action burst with per-step abort checks."""
        if not isinstance(actions, list):
            raise ValueError("'actions' must be a list")
        if len(actions) > 100:
            raise ValueError("Batch exceeds max 100 actions")
        results: list[dict] = []
        min_gap = 1.0 / self.max_actions_per_sec
        for act in actions:
            if abort_event and abort_event.is_set():
                self.release_all()
                raise AbortedByUser("Batch aborted by human takeover")
            op = str(act.get("op", "")).lower().strip()
            t0 = time.perf_counter()
            if op == "move":
                self.move(
                    float(act["x"]),
                    float(act["y"]),
                    coord_space=str(act.get("coord_space", "focused")),
                    smooth=bool(act.get("smooth", False)),
                    duration_ms=float(act.get("duration_ms", 0.0)),
                    abort_event=abort_event,
                )
            elif op == "move_rel":
                self.move_rel(int(act.get("dx", 0)), int(act.get("dy", 0)))
            elif op == "click":
                self.click(
                    x=float(act["x"]) if "x" in act and act["x"] is not None else None,
                    y=float(act["y"]) if "y" in act and act["y"] is not None else None,
                    button=str(act.get("button", "left")),
                    count=int(act.get("count", 1)),
                    coord_space=str(act.get("coord_space", "focused")),
                    smooth=bool(act.get("smooth", False)),
                    abort_event=abort_event,
                )
            elif op == "double_click":
                self.click(
                    x=float(act["x"]) if "x" in act and act["x"] is not None else None,
                    y=float(act["y"]) if "y" in act and act["y"] is not None else None,
                    button=str(act.get("button", "left")),
                    count=2,
                    coord_space=str(act.get("coord_space", "focused")),
                    smooth=bool(act.get("smooth", False)),
                    abort_event=abort_event,
                )
            elif op == "right_click":
                self.click(
                    x=float(act["x"]) if "x" in act and act["x"] is not None else None,
                    y=float(act["y"]) if "y" in act and act["y"] is not None else None,
                    button="right",
                    count=1,
                    coord_space=str(act.get("coord_space", "focused")),
                    smooth=bool(act.get("smooth", False)),
                    abort_event=abort_event,
                )
            elif op == "drag":
                self.drag(
                    float(act["x1"]),
                    float(act["y1"]),
                    float(act["x2"]),
                    float(act["y2"]),
                    button=str(act.get("button", "left")),
                    coord_space=str(act.get("coord_space", "focused")),
                    duration_ms=float(act.get("duration_ms", 120.0)),
                    abort_event=abort_event,
                )
            elif op == "scroll":
                self.scroll(
                    dy=int(act.get("dy", 0)),
                    dx=int(act.get("dx", 0)),
                    x=float(act["x"]) if "x" in act and act["x"] is not None else None,
                    y=float(act["y"]) if "y" in act and act["y"] is not None else None,
                    coord_space=str(act.get("coord_space", "focused")),
                    abort_event=abort_event,
                )
            elif op == "key":
                self.key(str(act["combo"]), abort_event=abort_event)
            elif op == "type":
                self.type_text(str(act.get("text", "")), abort_event=abort_event)
            elif op == "wait":
                ms = max(0.0, min(5000.0, float(act.get("ms", 100.0))))
                deadline = time.monotonic() + ms / 1000.0
                while time.monotonic() < deadline:
                    if abort_event and abort_event.is_set():
                        raise AbortedByUser("Aborted during wait")
                    time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
            elif op in ("draw", "draw_scheme"):
                elements = act.get("elements")
                if elements is None and "type" in act:
                    # Shorthand single-element draw action
                    el = {k: v for k, v in act.items() if k not in ("op", "action", "clear", "style", "panel", "ttl_ms", "save_path")}
                    elements = [el]
                self.draw_scheme(
                    elements=elements,
                    action=str(act.get("action", "add")),
                    clear=bool(act.get("clear", False)),
                    style=act.get("style"),
                    panel=act.get("panel"),
                    coord_space=str(act.get("coord_space", "norm1000")),
                    ttl_ms=float(act["ttl_ms"]) if act.get("ttl_ms") is not None else None,
                    element_id=act.get("element_id"),
                    save_path=act.get("save_path"),
                )
            elif op == "draw_clear":
                self.draw_scheme(action="clear")
            else:
                raise ValueError(f"Unsupported desktop action op: '{op}'")

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            rec = ActionRecord(op=op, params=dict(act), elapsed_ms=round(elapsed_ms, 3))
            self.history.append(rec)
            if len(self.history) > 500:
                self.history = self.history[-500:]
            results.append({"op": op, "elapsed_ms": rec.elapsed_ms})

            if not self.dry_run:
                rem = min_gap - (elapsed_ms / 1000.0)
                if rem > 0:
                    time.sleep(rem)
        return results
