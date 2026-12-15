"""Compositor-aware multi-monitor display geometry and window introspection.

Supports Niri, Hyprland, Sway, and X11 (xrandr) with safe fallbacks so
absolute /dev/uinput tablet coordinates (0..65535) map pixel-accurately even
across negative-offset multi-monitor Wayland layouts.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field


@dataclass(frozen=True)
class OutputRect:
    name: str
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    focused: bool = False


@dataclass(frozen=True)
class DesktopGeometry:
    compositor: str
    outputs: list[OutputRect] = field(default_factory=list)
    min_x: int = 0
    min_y: int = 0
    total_width: int = 1920
    total_height: int = 1080
    focused_output: OutputRect = field(
        default_factory=lambda: OutputRect("default", 0, 0, 1920, 1080, 1.0, True)
    )

    def to_uinput_abs(
        self,
        x: float,
        y: float,
        coord_space: str = "focused",
        abs_max: int = 65535,
    ) -> tuple[int, int]:
        """Convert coordinates in `coord_space` to global uinput ABS_X/ABS_Y.

        coord_space:
          - "focused": pixel coordinates relative to the focused monitor (0..W, 0..H)
          - "norm1000": normalized 0..1000 coordinates on the focused monitor (Skydive / VLM standard)
          - "norm1": normalized 0.0..1.0 coordinates on the focused monitor
          - "global": logical desktop pixel coordinates across all monitors
        """
        fo = self.focused_output
        if coord_space == "norm1000":
            gx = fo.x + (max(0.0, min(1000.0, x)) / 1000.0) * fo.width
            gy = fo.y + (max(0.0, min(1000.0, y)) / 1000.0) * fo.height
        elif coord_space == "norm1":
            gx = fo.x + max(0.0, min(1.0, x)) * fo.width
            gy = fo.y + max(0.0, min(1.0, y)) * fo.height
        elif coord_space == "global":
            gx = x
            gy = y
        else:  # "focused"
            gx = fo.x + max(0.0, min(float(fo.width), x))
            gy = fo.y + max(0.0, min(float(fo.height), y))

        tw = max(1, self.total_width)
        th = max(1, self.total_height)
        ux = int(round(((gx - self.min_x) / tw) * abs_max))
        uy = int(round(((gy - self.min_y) / th) * abs_max))
        return (max(0, min(abs_max, ux)), max(0, min(abs_max, uy)))

    def to_dict(self) -> dict:
        return {
            "compositor": self.compositor,
            "min_x": self.min_x,
            "min_y": self.min_y,
            "total_width": self.total_width,
            "total_height": self.total_height,
            "focused_output": {
                "name": self.focused_output.name,
                "x": self.focused_output.x,
                "y": self.focused_output.y,
                "width": self.focused_output.width,
                "height": self.focused_output.height,
                "scale": self.focused_output.scale,
            },
            "outputs": [
                {
                    "name": o.name,
                    "x": o.x,
                    "y": o.y,
                    "width": o.width,
                    "height": o.height,
                    "scale": o.scale,
                    "focused": o.focused,
                }
                for o in self.outputs
            ],
        }


def _run_json(cmd: list[str], timeout: float = 1.5) -> object | None:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _build_geometry(compositor: str, outputs: list[OutputRect]) -> DesktopGeometry:
    if not outputs:
        default = OutputRect("default", 0, 0, 1920, 1080, 1.0, True)
        return DesktopGeometry(compositor, [default], 0, 0, 1920, 1080, default)

    min_x = min(o.x for o in outputs)
    min_y = min(o.y for o in outputs)
    max_x = max(o.x + o.width for o in outputs)
    max_y = max(o.y + o.height for o in outputs)
    focused = next((o for o in outputs if o.focused), outputs[0])
    return DesktopGeometry(
        compositor=compositor,
        outputs=outputs,
        min_x=min_x,
        min_y=min_y,
        total_width=max(1, max_x - min_x),
        total_height=max(1, max_y - min_y),
        focused_output=focused,
    )


def _query_niri() -> DesktopGeometry | None:
    outs = _run_json(["niri", "msg", "-j", "outputs"])
    if not isinstance(outs, dict) or not outs:
        return None
    foc = _run_json(["niri", "msg", "-j", "focused-output"])
    foc_name = foc.get("name") if isinstance(foc, dict) else None

    rects: list[OutputRect] = []
    for name, info in outs.items():
        if not isinstance(info, dict):
            continue
        logical = info.get("logical") or {}
        w = int(logical.get("width") or 0)
        h = int(logical.get("height") or 0)
        if w <= 0 or h <= 0:
            continue
        rects.append(
            OutputRect(
                name=name,
                x=int(logical.get("x") or 0),
                y=int(logical.get("y") or 0),
                width=w,
                height=h,
                scale=float(logical.get("scale") or 1.0),
                focused=(name == foc_name),
            )
        )
    if not rects:
        return None
    if not any(r.focused for r in rects):
        # Prefer output at origin (0, 0) if focused-output wasn't reported
        for i, r in enumerate(rects):
            if r.x == 0 and r.y == 0:
                rects[i] = OutputRect(r.name, r.x, r.y, r.width, r.height, r.scale, True)
                break
    return _build_geometry("niri", rects)


def _query_hyprland() -> DesktopGeometry | None:
    mons = _run_json(["hyprctl", "-j", "monitors"])
    if not isinstance(mons, list) or not mons:
        return None
    rects: list[OutputRect] = []
    for m in mons:
        if not isinstance(m, dict):
            continue
        scale = float(m.get("scale") or 1.0)
        w = int(round(int(m.get("width") or 0) / max(scale, 0.1)))
        h = int(round(int(m.get("height") or 0) / max(scale, 0.1)))
        if w <= 0 or h <= 0:
            continue
        rects.append(
            OutputRect(
                name=str(m.get("name") or "monitor"),
                x=int(m.get("x") or 0),
                y=int(m.get("y") or 0),
                width=w,
                height=h,
                scale=scale,
                focused=bool(m.get("focused")),
            )
        )
    return _build_geometry("hyprland", rects) if rects else None


def _query_sway() -> DesktopGeometry | None:
    outs = _run_json(["swaymsg", "-t", "get_outputs"])
    if not isinstance(outs, list) or not outs:
        return None
    rects: list[OutputRect] = []
    for o in outs:
        if not isinstance(o, dict) or not o.get("active", True):
            continue
        rect = o.get("rect") or {}
        w, h = int(rect.get("width") or 0), int(rect.get("height") or 0)
        if w <= 0 or h <= 0:
            continue
        rects.append(
            OutputRect(
                name=str(o.get("name") or "output"),
                x=int(rect.get("x") or 0),
                y=int(rect.get("y") or 0),
                width=w,
                height=h,
                scale=float(o.get("scale") or 1.0),
                focused=bool(o.get("focused")),
            )
        )
    return _build_geometry("sway", rects) if rects else None


def _query_xrandr() -> DesktopGeometry | None:
    try:
        res = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, timeout=1.5, check=False)
        if res.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None

    rects: list[OutputRect] = []
    pat = re.compile(r"^(\S+)\s+connected\s+(primary\s+)?(\d+)x(\d+)\+(-?\d+)\+(-?\d+)")
    for line in res.stdout.splitlines():
        m = pat.match(line)
        if not m:
            continue
        rects.append(
            OutputRect(
                name=m.group(1),
                x=int(m.group(5)),
                y=int(m.group(6)),
                width=int(m.group(3)),
                height=int(m.group(4)),
                scale=1.0,
                focused=bool(m.group(2)),
            )
        )
    return _build_geometry("x11", rects) if rects else None


def detect_geometry() -> DesktopGeometry:
    """Detect current compositor outputs and logical bounding box."""
    desk = (os.environ.get("XDG_CURRENT_DESKTOP", "") + " " + os.environ.get("XDG_SESSION_DESKTOP", "")).lower()
    if os.environ.get("NIRI_SOCKET") or "niri" in desk:
        geom = _query_niri()
        if geom:
            return geom
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "hyprland" in desk:
        geom = _query_hyprland()
        if geom:
            return geom
    if os.environ.get("SWAYSOCK") or "sway" in desk:
        geom = _query_sway()
        if geom:
            return geom

    for fn in (_query_niri, _query_hyprland, _query_sway, _query_xrandr):
        geom = fn()
        if geom:
            return geom
    return _build_geometry("unknown", [])


def get_focused_window_info() -> dict:
    """Return lightweight metadata about the focused window (title, app_id)."""
    desk = (os.environ.get("XDG_CURRENT_DESKTOP", "") + " " + os.environ.get("XDG_SESSION_DESKTOP", "")).lower()
    if os.environ.get("NIRI_SOCKET") or "niri" in desk:
        win = _run_json(["niri", "msg", "-j", "focused-window"])
        if isinstance(win, dict):
            return {
                "app_id": win.get("app_id", ""),
                "title": win.get("title", ""),
                "id": win.get("id"),
            }
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "hyprland" in desk:
        win = _run_json(["hyprctl", "-j", "activewindow"])
        if isinstance(win, dict):
            return {
                "app_id": win.get("class", ""),
                "title": win.get("title", ""),
                "id": win.get("address"),
            }
    return {}
