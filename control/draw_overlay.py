"""Excalidraw-style on-screen drawing & annotation overlay for t3-chan Pilot.

Renders crisp or hand-drawn ("excalidraw"/rough) vector primitives, premade arrows,
callouts, badges, text labels, images, and an optional floating edit-panel HUD onto
a transparent RGBA canvas, then streams it to the click-through Wayland layer-shell
overlay daemon (`t3-chan-draw`).

Supports the same coordinate spaces as InputEngine (`norm1000`, `norm1`, `focused`, `global`)
and works completely headless in `dry_run` mode (or with `save_path`) for testing.
"""
from __future__ import annotations

import hashlib
import math
import os
import random
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from .display import DesktopGeometry, detect_geometry
from .explain_skins import ExplainSkin, resolve_explain_skin, skin_color_rgba
from .handwriting import catmull_rom_chain, text_to_handwriting_strokes

try:
    import cairo
    HAS_CAIRO = True
except ImportError:
    cairo = None  # type: ignore
    HAS_CAIRO = False

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    np = None  # type: ignore
    HAS_NUMPY = False

try:
    from PIL import Image, ImageDraw, ImageFont
    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore
    HAS_PIL = False

DEFAULT_DRAW_SOCK = os.environ.get(
    "T3_CHAN_DRAW_SOCK",
    os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "t3-chan-draw.sock"),
)

# High-contrast natural marker palette (RGBA)
PALETTE: dict[str, tuple[int, int, int, int]] = {
    "red": (239, 68, 68, 248),
    "rose": (244, 63, 94, 248),
    "pink": (244, 114, 182, 248),
    "orange": (249, 115, 22, 248),
    "amber": (245, 165, 36, 248),
    "gold": (250, 198, 68, 248),
    "yellow": (250, 208, 42, 248),
    "lime": (132, 204, 22, 248),
    "green": (52, 211, 128, 248),
    "emerald": (52, 211, 153, 248),
    "teal": (45, 212, 191, 248),
    "cyan": (34, 211, 238, 248),
    "sky": (56, 189, 248, 248),
    "blue": (96, 165, 250, 248),
    "indigo": (129, 140, 248, 248),
    "purple": (192, 132, 252, 248),
    "violet": (167, 139, 250, 248),
    "white": (246, 248, 252, 248),
    "black": (15, 23, 42, 248),
    "gray": (148, 163, 184, 242),
    "slate": (100, 116, 139, 242),
    # Friendly color aliases kept for backwards compatibility
    "chalk": (246, 246, 240, 248),
    "ink": (238, 242, 250, 248),
    "moon": (214, 234, 252, 248),
    "star": (254, 236, 178, 248),
    "magic": (192, 132, 252, 248),
    "arcane": (167, 139, 250, 248),
}

PREMADE_ARROWS = ("arrow", "double_arrow", "curved_arrow", "elbow_arrow", "callout")
SUPPORTED_TYPES = (
    "line",
    "polyline",
    "freehand",
    "arrow",
    "double_arrow",
    "curved_arrow",
    "elbow_arrow",
    "callout",
    "rect",
    "box",
    "ellipse",
    "circle",
    "highlight",
    "target",
    "crosshair",
    "badge",
    "text",
    "label",
    "image",
)

EXPLAIN_ALLOWED_TYPES: tuple[str, ...] = (
    "line",
    "polyline",
    "freehand",
    "arrow",
    "double_arrow",
    "curved_arrow",
    "elbow_arrow",
    "circle",
    "ellipse",
    "rect",
    "box",
    "target",
    "crosshair",
    "write",
    "handwrite",
)

_EXPLAIN_ALLOWED_SET: frozenset[str] = frozenset(EXPLAIN_ALLOWED_TYPES)
_EXPLAIN_WRITE_TYPES: frozenset[str] = frozenset({"write", "handwrite"})
_EXPLAIN_STRIP_KEYS: frozenset[str] = frozenset({
    "label",
    "text",
    "caption",
    "fill",
    "bg",
    "background",
    "panel",
    "shadow_card",
    "fill_opacity",
})
_EXPLAIN_WRITE_STRIP_KEYS: frozenset[str] = _EXPLAIN_STRIP_KEYS - {"text"}


_EXPLAIN_ENDPOINT_TYPES = frozenset({
    "line", "arrow", "double_arrow", "curved_arrow", "elbow_arrow",
})


def _explain_num(val: Any) -> float | None:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _explain_pair(val: Any) -> tuple[float, float] | None:
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        x, y = _explain_num(val[0]), _explain_num(val[1])
        if x is not None and y is not None:
            return x, y
    if isinstance(val, dict):
        x, y = _explain_num(val.get("x")), _explain_num(val.get("y"))
        if x is not None and y is not None:
            return x, y
    return None


def _explain_norm1000(values: list[float]) -> list[float]:
    """Turn 0..1 coordinates into the 0..1000 space the overlay actually draws."""
    if values and max(abs(v) for v in values) <= 1.5:
        return [v * 1000.0 for v in values]
    return values


def sanitize_explain_elements(elements: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Filter and sanitize draw elements for Explanation Mode.

    Keeps ONLY floating basic shapes (plus single-line floating handwriting
    `write`/`handwrite`) in `EXPLAIN_ALLOWED_TYPES` and strips all pill/fill/card
    attributes so shapes render as pure detached strokes on the transparent canvas
    (never UI scenes, callouts, badges, or background cards).

    Also accepts the common model mistakes that previously drew nothing:
    `from`/`to` instead of `x1,y1,x2,y2`, unit coordinates in 0..1, and
    handwriting with no position (those used to stack on one pixel).
    """
    if not elements:
        return []
    out: list[dict[str, Any]] = []
    write_i = 0
    arrow_i = 0
    for raw in elements:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("type", "")).lower().strip()
        if kind not in _EXPLAIN_ALLOWED_SET:
            continue
        strip_keys = _EXPLAIN_WRITE_STRIP_KEYS if kind in _EXPLAIN_WRITE_TYPES else _EXPLAIN_STRIP_KEYS
        cleaned = {
            k: v
            for k, v in raw.items()
            if str(k).lower() not in strip_keys
        }
        cleaned["type"] = kind
        if kind in _EXPLAIN_WRITE_TYPES:
            txt = str(cleaned.get("text") or "").strip()
            if not txt:
                continue
            cleaned["text"] = txt
            x = _explain_num(cleaned.get("x"))
            y = _explain_num(cleaned.get("y"))
            if x is None or y is None:
                x = 180.0 + (write_i % 4) * 200.0
                y = 220.0 + (write_i // 4) * 170.0
            else:
                x, y = _explain_norm1000([x, y])
            cleaned["x"] = x
            cleaned["y"] = y
            write_i += 1
        elif kind in _EXPLAIN_ENDPOINT_TYPES:
            if "x1" not in cleaned or "y1" not in cleaned or "x2" not in cleaned or "y2" not in cleaned:
                start = _explain_pair(cleaned.get("from")) or _explain_pair(cleaned.get("start"))
                end = _explain_pair(cleaned.get("to")) or _explain_pair(cleaned.get("end"))
                if start and end:
                    cleaned["x1"], cleaned["y1"] = start
                    cleaned["x2"], cleaned["y2"] = end
                else:
                    y = 320.0 + len(out) * 90.0
                    cleaned.setdefault("x1", 180.0)
                    cleaned.setdefault("y1", y)
                    cleaned.setdefault("x2", 760.0)
                    cleaned.setdefault("y2", y)
            nums = [_explain_num(cleaned.get(k)) for k in ("x1", "y1", "x2", "y2")]
            if any(n is None for n in nums):
                continue
            raw_pts = [float(n) for n in nums]
            if max(abs(v) for v in raw_pts) <= 1.5:
                x1, y1, x2, y2 = (v * 1000.0 for v in raw_pts)
                # Unit arrows at the top edge draw off the visible page.
                if abs(y1) < 40.0 and abs(y2) < 40.0:
                    y = 360.0 + arrow_i * 140.0
                    y1 = y2 = y
                    if abs(x2 - x1) > 700.0:
                        x1, x2 = (220.0, 780.0) if x2 >= x1 else (780.0, 220.0)
                cleaned["x1"], cleaned["y1"], cleaned["x2"], cleaned["y2"] = x1, y1, x2, y2
            else:
                cleaned["x1"], cleaned["y1"], cleaned["x2"], cleaned["y2"] = raw_pts
            cleaned.pop("from", None)
            cleaned.pop("to", None)
            cleaned.pop("start", None)
            cleaned.pop("end", None)
            arrow_i += 1
        out.append(cleaned)
    return out


_FONT_CANDIDATES = (
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/Adwaita/AdwaitaSans-Bold.ttf",
    "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
)


def parse_color(
    color: str | tuple[int, ...] | list[int] | None,
    default: str = "rose",
    opacity: float | None = None,
) -> tuple[int, int, int, int]:
    """Parse a named color, hex string (#RGB/#RRGGBB/#RRGGBBAA), or RGB(A) tuple."""
    if color is None:
        rgba = PALETTE.get(default, (244, 63, 94, 245))
    elif isinstance(color, (tuple, list)):
        if len(color) == 3:
            rgba = (int(color[0]), int(color[1]), int(color[2]), 245)
        elif len(color) >= 4:
            rgba = (int(color[0]), int(color[1]), int(color[2]), int(color[3]))
        else:
            rgba = PALETTE.get(default, (244, 63, 94, 245))
    else:
        s = str(color).strip().lower()
        if s in PALETTE:
            rgba = PALETTE[s]
        elif s.startswith("#"):
            h = s[1:]
            if len(h) == 3:
                rgba = (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), 245)
            elif len(h) == 6:
                rgba = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 245)
            elif len(h) == 8:
                rgba = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(h[6:8], 16))
            else:
                rgba = PALETTE.get(default, (244, 63, 94, 245))
        else:
            rgba = PALETTE.get(default, (244, 63, 94, 245))

    r, g, b, a = (max(0, min(255, c)) for c in rgba)
    if opacity is not None:
        a = max(0, min(255, int(round(max(0.0, min(1.0, float(opacity))) * 255))))
    return (r, g, b, a)


def _load_font(size: int) -> Any:
    if not HAS_PIL:
        return None
    size = max(10, min(96, int(size)))
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _rgba_to_premul_bgra(img: "Image.Image") -> bytes:
    """Convert PIL RGBA image into Cairo/Wayland ARGB8888 premultiplied BGRA bytes."""
    rgba = img.convert("RGBA")
    if HAS_NUMPY:
        arr = np.asarray(rgba, dtype=np.uint16)
        a = arr[:, :, 3:4]
        bgra = np.empty(arr.shape, dtype=np.uint8)
        bgra[:, :, 0] = ((arr[:, :, 2:3] * a + 127) // 255)[:, :, 0]
        bgra[:, :, 1] = ((arr[:, :, 1:2] * a + 127) // 255)[:, :, 0]
        bgra[:, :, 2] = ((arr[:, :, 0:1] * a + 127) // 255)[:, :, 0]
        bgra[:, :, 3] = a[:, :, 0]
        return bgra.tobytes()
    r, g, b, a = rgba.split()
    # Premultiply RGB by alpha for Wayland WL_SHM_FORMAT_ARGB8888 compositing
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
    out = bytearray(len(bgra))
    mv = memoryview(bgra)
    for i in range(0, len(bgra), 4):
        alpha = mv[i + 3]
        if alpha == 0:
            continue
        if alpha == 255:
            out[i : i + 4] = mv[i : i + 4]
        else:
            out[i] = (mv[i] * alpha + 127) // 255
            out[i + 1] = (mv[i + 1] * alpha + 127) // 255
            out[i + 2] = (mv[i + 2] * alpha + 127) // 255
            out[i + 3] = alpha
    return bytes(out)


@dataclass
class _StrokePath:
    """One smooth continuous organic stroke path ready for partial/full tracing."""

    points: list[tuple[float, float]]
    cum_len: list[float]
    total_len: float
    color: tuple[int, int, int, int]
    width: float
    dashed: bool = False
    is_head: bool = False
    is_writing: bool = False
    seed: int = 0


def _build_stroke_path(
    points: list[tuple[float, float]],
    color: tuple[int, int, int, int],
    width: float,
    *,
    dashed: bool = False,
    is_head: bool = False,
    is_writing: bool = False,
    seed: int = 0,
) -> _StrokePath:
    cum = [0.0]
    total = 0.0
    for i in range(1, len(points)):
        d = math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1])
        total += d
        cum.append(total)
    return _StrokePath(
        points=points,
        cum_len=cum,
        total_len=total,
        color=color,
        width=width,
        dashed=dashed,
        is_head=is_head,
        is_writing=is_writing,
        seed=seed,
    )


def _clip_stroke_points(
    stroke: _StrokePath,
    frac: float,
) -> tuple[list[tuple[float, float]], tuple[float, float], float]:
    """Slice a stroke path up to arc-length fraction `frac` in (0, 1]."""
    pts = stroke.points
    if len(pts) < 2:
        p = pts[0] if pts else (0.0, 0.0)
        return list(pts), p, 0.0
    if frac >= 1.0 or stroke.total_len <= 1e-6:
        ang = math.atan2(pts[-1][1] - pts[-2][1], pts[-1][0] - pts[-2][0])
        return pts, pts[-1], ang

    target = max(0.0, min(1.0, frac)) * stroke.total_len
    out: list[tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts)):
        c_prev = stroke.cum_len[i - 1]
        c_cur = stroke.cum_len[i]
        if c_cur < target:
            out.append(pts[i])
        else:
            seg = max(1e-6, c_cur - c_prev)
            t = max(0.0, min(1.0, (target - c_prev) / seg))
            nx = pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * t
            ny = pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * t
            out.append((nx, ny))
            ang = math.atan2(pts[i][1] - pts[i - 1][1], pts[i][0] - pts[i - 1][0])
            return out, (nx, ny), ang
    ang = math.atan2(pts[-1][1] - pts[-2][1], pts[-1][0] - pts[-2][0])
    return out, pts[-1], ang


def _organic_line_points(
    p1: tuple[float, float],
    p2: tuple[float, float],
    rng: random.Random,
    *,
    wobble: float = 0.52,
    bow: float = 0.011,
) -> list[tuple[float, float]]:
    """Build a confident hand-scribed line: subtly human, still tidy and fairly straight."""
    x1, y1 = p1
    x2, y2 = p2
    dx, dy = x2 - x1, y2 - y1
    dist = math.hypot(dx, dy)
    if dist < 1.5:
        return [p1, p2]
    nx, ny = -dy / dist, dx / dist
    bow_sign = rng.choice((-1.0, 1.0))
    bow_amp = min(6.5, dist * bow * rng.uniform(0.55, 1.15)) * bow_sign
    wave_amp = min(2.4, max(0.45, dist * 0.0045)) * wobble
    wave_phase = rng.uniform(0.0, math.tau)
    n_ctrl = max(4, min(8, int(dist / 85.0) + 3))
    ctrl: list[tuple[float, float]] = []
    for i in range(n_ctrl):
        t = i / (n_ctrl - 1)
        envelope = math.sin(math.pi * t)
        offset = bow_amp * envelope + math.sin(t * math.tau * 1.05 + wave_phase) * wave_amp * envelope
        if 0 < i < n_ctrl - 1:
            offset += rng.uniform(-0.45, 0.45) * wobble
        bx = x1 + dx * t + nx * offset
        by = y1 + dy * t + ny * offset
        ctrl.append((bx, by))
    samples = max(4, min(10, int(dist / (n_ctrl * 8.0)) + 4))
    return catmull_rom_chain(ctrl, samples_per_seg=samples)


def _organic_curved_points(
    p1: tuple[float, float],
    p2: tuple[float, float],
    curve: float,
    rng: random.Random,
    *,
    wobble: float = 0.52,
) -> list[tuple[float, float]]:
    """Build a clean hand-drawn quadratic curve with restrained organic drift."""
    mx, my = (p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    dist = max(1.0, math.hypot(dx, dy))
    nx, ny = -dy / dist, dx / dist
    cx, cy = mx - dy * curve, my + dx * curve
    wave_amp = min(2.2, max(0.4, dist * 0.004)) * wobble
    phase = rng.uniform(0.0, math.tau)
    steps = max(24, min(56, int(dist / 9.0)))
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        u = 1.0 - t
        qx = u * u * p1[0] + 2.0 * u * t * cx + t * t * p2[0]
        qy = u * u * p1[1] + 2.0 * u * t * cy + t * t * p2[1]
        env = math.sin(math.pi * t)
        drift = math.sin(t * math.tau * 1.05 + phase) * wave_amp * env
        pts.append((qx + nx * drift, qy + ny * drift))
    return pts


def _organic_circle_points(
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    rng: random.Random,
    *,
    wobble: float = 0.52,
) -> list[tuple[float, float]]:
    """Build a clean hand-scribed circle/ellipse loop with subtle human asymmetry."""
    start_ang = math.radians(-105.0 + rng.uniform(-16.0, 16.0))
    sweep = math.tau + math.radians(rng.uniform(6.0, 12.0)) * min(1.2, max(0.3, wobble))
    p1 = rng.uniform(0.0, math.tau)
    p2 = rng.uniform(0.0, math.tau)
    a1 = 0.017 * wobble
    a2 = 0.010 * wobble
    circum = math.pi * (3.0 * (rx + ry) - math.sqrt(max(1.0, (3.0 * rx + ry) * (rx + 3.0 * ry))))
    steps = max(36, min(80, int(circum / 8.0)))
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        ang = start_ang + sweep * t
        mod = 1.0 + a1 * math.sin(2.0 * ang + p1) + a2 * math.cos(3.0 * ang + p2)
        end_drift = (t - 0.5) * 0.012 * wobble
        px = cx + math.cos(ang) * rx * (mod + end_drift)
        py = cy + math.sin(ang) * ry * (mod - end_drift * 0.6)
        pts.append((px, py))
    return pts


def _organic_arrowhead_strokes(
    tip: tuple[float, float],
    angle: float,
    color: tuple[int, int, int, int],
    width: float,
    size: float,
    rng: random.Random,
    *,
    wobble: float = 0.52,
) -> list[_StrokePath]:
    """Two crisp hand-flicked arrowhead strokes."""
    tx, ty = tip
    out: list[_StrokePath] = []
    for side in (-1.0, 1.0):
        spread = math.radians(26.0 + rng.uniform(-2.5, 2.5) * wobble)
        wing_len = size * rng.uniform(0.95, 1.06)
        wa = angle + side * spread
        wx = tx - wing_len * math.cos(wa)
        wy = ty - wing_len * math.sin(wa)
        mx = (tx + wx) * 0.5 + math.sin(wa) * side * wing_len * 0.045 * wobble
        my = (ty + wy) * 0.5 - math.cos(wa) * side * wing_len * 0.045 * wobble
        pts = catmull_rom_chain([(tx, ty), (mx, my), (wx, wy)], samples_per_seg=5)
        out.append(_build_stroke_path(pts, color, max(2.0, width * 0.94), is_head=True, seed=rng.randint(0, 10**9)))
    return out


def _deterministic_rng(seed_obj: Any) -> random.Random:
    digest = hashlib.blake2b(repr(seed_obj).encode("utf-8"), digest_size=8).digest()
    return random.Random(int.from_bytes(digest, "little"))


class DrawOverlay:
    """Stateful Excalidraw-style canvas & Wayland overlay controller."""

    def __init__(
        self,
        geometry: DesktopGeometry | None = None,
        sock_path: str = DEFAULT_DRAW_SOCK,
        dry_run: bool = False,
        auto_spawn: bool = True,
    ):
        self.geometry = geometry or detect_geometry()
        self.sock_path = sock_path
        self.dry_run = dry_run
        self.auto_spawn = auto_spawn
        self.elements: list[dict[str, Any]] = []
        self._undo_stack: list[list[dict[str, Any]]] = []
        self._redo_stack: list[list[dict[str, Any]]] = []
        self.style: str = "excalidraw"  # "clean" or "excalidraw" (sketchy double-stroke)
        self.mode: str = "normal"  # "normal" or "explain"
        self.skin_name: str = "auto"
        self.show_panel: bool = False
        self.visible: bool = False
        self._user_hidden: bool = False
        self._next_id: int = 1
        self._lock = threading.RLock()
        self._ttl_timer: threading.Timer | None = None
        self._anim_thread: threading.Thread | None = None
        self._anim_cancel = threading.Event()
        self._rt_dir = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        self._frame_path = os.path.join(self._rt_dir, f"t3chan-draw-{os.getpid()}.png")
        self._raw_paths = (
            os.path.join(self._rt_dir, f"t3chan-draw-{os.getpid()}-a.bgra"),
            os.path.join(self._rt_dir, f"t3chan-draw-{os.getpid()}-b.bgra"),
        )
        self._raw_idx = 0
        self._last_image: Any = None

    @property
    def canvas_size(self) -> tuple[int, int]:
        fo = self.geometry.focused_output
        return (max(320, int(fo.width)), max(240, int(fo.height)))

    def _to_px(self, x: float, y: float, coord_space: str) -> tuple[float, float]:
        w, h = self.canvas_size
        fo = self.geometry.focused_output
        if coord_space == "norm1000":
            return ((x / 1000.0) * w, (y / 1000.0) * h)
        if coord_space == "norm1":
            return (x * w, y * h)
        if coord_space == "global":
            return (x - fo.x, y - fo.y)
        return (float(x), float(y))

    def _scale_len(self, val: float, axis: str, coord_space: str) -> float:
        w, h = self.canvas_size
        if coord_space == "norm1000":
            return (val / 1000.0) * (w if axis == "x" else h)
        if coord_space == "norm1":
            return val * (w if axis == "x" else h)
        return float(val)

    def _scale_uniform(self, val: float, coord_space: str) -> float:
        """Scale a radius uniformly using min(w, h) so circles stay true circles."""
        w, h = self.canvas_size
        if coord_space == "norm1000":
            return (val / 1000.0) * min(w, h)
        if coord_space == "norm1":
            return val * min(w, h)
        return float(val)

    def _snapshot_undo(self) -> None:
        self._undo_stack.append([dict(e) for e in self.elements])
        if len(self._undo_stack) > 50:
            self._undo_stack = self._undo_stack[-50:]
        self._redo_stack.clear()

    def _cancel_ttl(self) -> None:
        if self._ttl_timer is not None:
            self._ttl_timer.cancel()
            self._ttl_timer = None

    def _arm_ttl(self, ttl_ms: float | None) -> None:
        self._cancel_ttl()
        if ttl_ms is not None and ttl_ms > 0:
            self._ttl_timer = threading.Timer(ttl_ms / 1000.0, self.clear)
            self._ttl_timer.daemon = True
            self._ttl_timer.start()

    def pause_ttl(self) -> dict[str, Any]:
        """Cancel any pending auto-clear TTL timer (e.g. while user opens context menu)."""
        with self._lock:
            self._cancel_ttl()
            return {"ok": True, "ttl_paused": True, "elements": len(self.elements)}

    def element_bbox_px(self, el: dict[str, Any]) -> tuple[float, float, float, float] | None:
        """Compute an approximate pixel bounding box (x1, y1, x2, y2) for hit-testing/group menus."""
        kind = str(el.get("type", "")).lower().strip()
        cs = str(el.get("coord_space") or "norm1000").lower()
        width = max(2.0, float(el.get("width", 4)))
        pad = max(14.0, width * 2.5)

        if bool(el.get("_explain")) or self.mode == "explain":
            try:
                el_skin = self._resolve_element_skin(el)
                strokes = self._element_to_organic_strokes(el, el_skin)
                xs: list[float] = []
                ys: list[float] = []
                for st in strokes:
                    for px, py in st.points:
                        xs.append(px)
                        ys.append(py)
                if xs and ys:
                    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
            except Exception:
                pass

        try:
            if kind in ("polyline", "freehand"):
                pts = [self._to_px(float(p[0]), float(p[1]), cs) for p in (el.get("points") or [])]
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
            elif kind in ("line", "arrow", "double_arrow", "curved_arrow", "elbow_arrow", "callout", "rect", "box", "highlight"):
                if "x1" in el and "x2" in el:
                    p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                    p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                    return (min(p1[0], p2[0]) - pad, min(p1[1], p2[1]) - pad, max(p1[0], p2[0]) + pad, max(p1[1], p2[1]) + pad)
                if "x" in el and "y" in el and "w" in el and "h" in el:
                    p1 = self._to_px(float(el["x"]), float(el["y"]), cs)
                    rw = self._scale_len(float(el["w"]), "x", cs)
                    rh = self._scale_len(float(el["h"]), "y", cs)
                    return (p1[0] - pad, p1[1] - pad, p1[0] + rw + pad, p1[1] + rh + pad)
            elif kind in ("circle", "ellipse"):
                if "x1" in el and "x2" in el:
                    p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                    p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                    return (min(p1[0], p2[0]) - pad, min(p1[1], p2[1]) - pad, max(p1[0], p2[0]) + pad, max(p1[1], p2[1]) + pad)
                cx, cy = self._to_px(float(el.get("cx", el.get("x", 500))), float(el.get("cy", el.get("y", 500))), cs)
                if kind == "circle":
                    r = self._scale_uniform(float(el.get("r", el.get("rx", el.get("ry", 40)))), cs)
                    return (cx - r - pad, cy - r - pad, cx + r + pad, cy + r + pad)
                rx = self._scale_len(float(el.get("rx", el.get("r", 40))), "x", cs)
                ry = self._scale_len(float(el.get("ry", el.get("r", 40))), "y", cs)
                return (cx - rx - pad, cy - ry - pad, cx + rx + pad, cy + ry + pad)
            elif kind in ("target", "crosshair", "badge"):
                cx, cy = self._to_px(float(el["x"]), float(el["y"]), cs)
                r = float(el.get("r", 22)) * 1.45 + pad
                return (cx - r, cy - r, cx + r, cy + r)
            elif kind in ("text", "label", "write", "handwrite"):
                cx, cy = self._to_px(float(el.get("x", 500)), float(el.get("y", 500)), cs)
                sz = float(el.get("size", el.get("font_size", 28)))
                txt = str(el.get("text", el.get("label", "")))
                hw = max(32.0, len(txt) * sz * 0.35) + pad
                hh = max(20.0, sz * 0.7) + pad
                return (cx - hw, cy - hh, cx + hw, cy + hh)
        except Exception:
            return None
        return None

    def compute_group_regions(self) -> list[dict[str, Any]]:
        """Aggregate pixel bounding boxes per named element group for right-click menus."""
        w, h = self.canvas_size
        by_group: dict[str, list[float]] = {}
        for el in self.elements:
            grp = str(el.get("group") or "").strip()
            if not grp:
                continue
            bbox = self.element_bbox_px(el)
            if bbox is None:
                continue
            x1, y1, x2, y2 = bbox
            if grp not in by_group:
                by_group[grp] = [x1, y1, x2, y2]
            else:
                cur = by_group[grp]
                cur[0] = min(cur[0], x1)
                cur[1] = min(cur[1], y1)
                cur[2] = max(cur[2], x2)
                cur[3] = max(cur[3], y2)
        out: list[dict[str, Any]] = []
        for grp, box in by_group.items():
            x1 = max(0, min(w, int(round(box[0]))))
            y1 = max(0, min(h, int(round(box[1]))))
            x2 = max(0, min(w, int(round(box[2]))))
            y2 = max(0, min(h, int(round(box[3]))))
            if x2 > x1 and y2 > y1:
                out.append({"group": grp, "x1": x1, "y1": y1, "x2": x2, "y2": y2})
        return out

    def _sync_group_regions(self) -> None:
        if self.dry_run:
            return
        regions = self.compute_group_regions()
        if not regions:
            self._send_daemon("GROUPS")
            return
        w, h = self.canvas_size
        parts: list[str] = []
        for r in regions[:32]:
            clean_name = r["group"].replace("|", "_").replace(":", "_").replace("\n", " ").replace("\r", " ")[:60]
            if not clean_name:
                continue
            parts.append(f"{r['x1']},{r['y1']},{r['x2']},{r['y2']}:{clean_name}")
        if parts:
            self._send_daemon(f"GROUPS {w} {h} " + "|".join(parts))
        else:
            self._send_daemon("GROUPS")

    def _send_daemon(self, cmd: str) -> bool:
        if self.dry_run:
            return True
        if not self._try_send(cmd):
            if self.auto_spawn and self._ensure_overlay_daemon():
                return self._try_send(cmd)
            return False
        return True

    def _try_send(self, cmd: str) -> bool:
        if not os.path.exists(self.sock_path):
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(1.5)
                s.connect(self.sock_path)
                s.sendall((cmd.rstrip("\n") + "\n").encode("utf-8"))
                reply = s.recv(128).decode("utf-8", errors="ignore").strip()
                return reply.startswith("OK")
        except OSError:
            return False

    def _ensure_overlay_daemon(self) -> bool:
        if not os.environ.get("WAYLAND_DISPLAY"):
            return False
        if self._try_send("PING"):
            return True
        repo_bin = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "draw", "t3-chan-draw")
        exe = (
            shutil.which("t3-chan-draw")
            or (repo_bin if os.path.isfile(repo_bin) and os.access(repo_bin, os.X_OK) else None)
            or os.path.expanduser("~/.local/bin/t3-chan-draw")
        )
        if not exe or not os.path.isfile(exe):
            return False
        env = dict(os.environ)
        env["T3_CHAN_DRAW_SOCK"] = self.sock_path
        try:
            subprocess.Popen(
                [exe],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        except OSError:
            return False
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if self._try_send("PING"):
                return True
            time.sleep(0.02)
        return False

    # ── Primitive Renderers ─────────────────────────────────────────────────

    @staticmethod
    def _halo_color(color: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return (10, 14, 24, max(45, min(155, int(color[3] * 0.55))))

    def _draw_segment(
        self,
        draw: "ImageDraw.ImageDraw",
        p1: tuple[float, float],
        p2: tuple[float, float],
        color: tuple[int, int, int, int],
        width: int,
        dashed: bool = False,
        rough: bool = False,
        rng: random.Random | None = None,
        halo: bool = False,
    ) -> None:
        x1, y1 = p1
        x2, y2 = p2
        dist = math.hypot(x2 - x1, y2 - y1)
        if dist < 0.5:
            return

        halo_col = self._halo_color(color) if halo else None
        halo_w = width + 4

        if dashed:
            dash_len = max(8.0, width * 3.2)
            gap_len = max(5.0, width * 2.0)
            ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
            segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            pos = 0.0
            while pos < dist:
                end = min(dist, pos + dash_len)
                segs.append(((x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)))
                pos += dash_len + gap_len
            if halo_col is not None:
                for a, b in segs:
                    draw.line([a, b], fill=halo_col, width=halo_w)
            for a, b in segs:
                draw.line([a, b], fill=color, width=width)
            return

        if not rough:
            if halo_col is not None:
                draw.line([(x1, y1), (x2, y2)], fill=halo_col, width=halo_w)
            draw.line([(x1, y1), (x2, y2)], fill=color, width=width)
            return

        # Excalidraw-style hand-drawn double-pass jittered polyline
        r = rng or _deterministic_rng((round(x1), round(y1), round(x2), round(y2)))
        steps = max(4, min(28, int(dist / 26.0)))
        jitter = max(1.0, min(3.2, width * 0.55))
        passes: list[list[tuple[float, float]]] = []
        for _ in range(2):
            pts = []
            for i in range(steps + 1):
                t = i / steps
                bx = x1 + (x2 - x1) * t
                by = y1 + (y2 - y1) * t
                if 0 < i < steps:
                    bx += r.uniform(-jitter, jitter)
                    by += r.uniform(-jitter, jitter)
                else:
                    bx += r.uniform(-jitter * 0.35, jitter * 0.35)
                    by += r.uniform(-jitter * 0.35, jitter * 0.35)
                pts.append((bx, by))
            passes.append(pts)
        if halo_col is not None:
            draw.line(passes[0], fill=halo_col, width=halo_w, joint="curve")
        for pass_idx, pts in enumerate(passes):
            w_pass = width if pass_idx == 0 else max(1, width - 1)
            c_pass = color if pass_idx == 0 else (color[0], color[1], color[2], int(color[3] * 0.72))
            draw.line(pts, fill=c_pass, width=w_pass, joint="curve")

    def _draw_arrowhead(
        self,
        draw: "ImageDraw.ImageDraw",
        tip: tuple[float, float],
        angle: float,
        color: tuple[int, int, int, int],
        width: int,
        head_style: str = "filled",
        head_size: float | None = None,
        halo: bool = False,
    ) -> None:
        size = head_size if head_size is not None else max(12.0, width * 4.2)
        tx, ty = tip
        spread = math.radians(28)

        def _render_head(col: tuple[int, int, int, int], sz: float, w: int, tip_pt: tuple[float, float]) -> None:
            hx, hy = tip_pt
            lx = hx - sz * math.cos(angle - spread)
            ly = hy - sz * math.sin(angle - spread)
            rx = hx - sz * math.cos(angle + spread)
            ry = hy - sz * math.sin(angle + spread)

            if head_style == "open":
                draw.line([(lx, ly), (hx, hy), (rx, ry)], fill=col, width=max(2, w))
            elif head_style == "dot":
                r = sz * 0.42
                draw.ellipse([(hx - r, hy - r), (hx + r, hy + r)], fill=col)
            elif head_style == "bar":
                px = -math.sin(angle) * sz * 0.55
                py = math.cos(angle) * sz * 0.55
                draw.line([(hx - px, hy - py), (hx + px, hy + py)], fill=col, width=max(2, w))
            elif head_style == "diamond":
                bx = hx - sz * 1.45 * math.cos(angle)
                by = hy - sz * 1.45 * math.sin(angle)
                mx = (hx + bx) * 0.5
                my = (hy + by) * 0.5
                px = -math.sin(angle) * sz * 0.42
                py = math.cos(angle) * sz * 0.42
                draw.polygon([(hx, hy), (mx + px, my + py), (bx, by), (mx - px, my - py)], fill=col)
            else:  # "filled"
                back_x = hx - sz * 0.78 * math.cos(angle)
                back_y = hy - sz * 0.78 * math.sin(angle)
                draw.polygon([(hx, hy), (lx, ly), (back_x, back_y), (rx, ry)], fill=col)

        if halo:
            halo_col = self._halo_color(color)
            if head_style in ("open", "bar"):
                _render_head(halo_col, size + 2.0, width + 4, tip)
            else:
                # Expand slightly along the arrow direction for a subtle dark outline under filled heads
                tip_pad = (tx + 2.0 * math.cos(angle), ty + 2.0 * math.sin(angle))
                _render_head(halo_col, size + 4.0, width + 4, tip_pad)

        _render_head(color, size, width, tip)

    def _draw_pill_label(
        self,
        draw: "ImageDraw.ImageDraw",
        x: float,
        y: float,
        text: str,
        color: tuple[int, int, int, int],
        font_size: int = 18,
        bg_color: tuple[int, int, int, int] | None = None,
        center: bool = False,
    ) -> None:
        if not text:
            return
        font = _load_font(font_size)
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x, pad_y = 10, 6
        rx = x - (tw * 0.5 + pad_x) if center else x
        ry = y - (th * 0.5 + pad_y) if center else y
        bg = bg_color or (15, 23, 42, 220)
        # Subtle shadow + pill border
        draw.rounded_rectangle(
            [(rx + 2, ry + 3), (rx + tw + pad_x * 2 + 2, ry + th + pad_y * 2 + 3)],
            radius=10,
            fill=(0, 0, 0, 95),
        )
        draw.rounded_rectangle(
            [(rx, ry), (rx + tw + pad_x * 2, ry + th + pad_y * 2)],
            radius=10,
            fill=bg,
            outline=color,
            width=2,
        )
        draw.text((rx + pad_x - bbox[0], ry + pad_y - bbox[1]), text, fill=(248, 250, 252, 255), font=font)

    def _resolve_element_skin(self, el: dict[str, Any], override_skin: ExplainSkin | None = None) -> ExplainSkin:
        if override_skin is not None:
            return override_skin
        sname = el.get("_skin") or el.get("skin") or self.skin_name or "auto"
        return resolve_explain_skin(str(sname), query_waifuland=not self.dry_run)

    def _safe_organic_strokes(self, el: dict[str, Any], skin: ExplainSkin) -> list[_StrokePath]:
        """One bad shape must not blank the rest of the explanation."""
        try:
            return self._element_to_organic_strokes(el, skin)
        except Exception:
            return []

    def _element_to_organic_strokes(self, el: dict[str, Any], skin: ExplainSkin) -> list[_StrokePath]:
        """Decompose an Explanation Mode element into smooth organic hand-drawn strokes."""
        kind = str(el.get("type", "line")).lower().strip()
        if kind not in _EXPLAIN_ALLOWED_SET:
            return []
        cs = str(el.get("coord_space", "norm1000"))
        opacity = el.get("opacity")
        color = skin_color_rgba(skin, el.get("color"), parse_color, opacity=opacity)
        width = max(1.5, min(32.0, float(el.get("width", 4))))
        dashed = bool(el.get("dashed", False))
        # Style 'excalidraw' boosts wobble slightly; 'clean' still keeps natural hand-drawn feel
        style_mult = 1.18 if self.style == "excalidraw" else 0.92
        wobble = max(0.0, float(el.get("wobble", skin.wobble * style_mult)))
        bow = max(0.0, float(el.get("bow", skin.bow)))
        arrow_size = float(el["arrow_size"]) if el.get("arrow_size") is not None else max(15.0, width * 4.4)
        rng = _deterministic_rng((el.get("id"), kind, el.get("x"), el.get("y"), el.get("x1"), el.get("y1"), el.get("x2"), el.get("y2"), el.get("text")))
        strokes: list[_StrokePath] = []

        if kind in _EXPLAIN_ENDPOINT_TYPES and any(k not in el for k in ("x1", "y1", "x2", "y2")):
            return []

        if kind == "line":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            pts = _organic_line_points(p1, p2, rng, wobble=wobble, bow=bow)
            strokes.append(_build_stroke_path(pts, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            return strokes

        if kind in ("polyline", "freehand"):
            raw_pts = el.get("points") or []
            pts = [self._to_px(float(p[0]), float(p[1]), cs) for p in raw_pts if len(p) >= 2]
            if len(pts) >= 2:
                if kind == "freehand" and len(pts) >= 3:
                    smooth = catmull_rom_chain(pts, samples_per_seg=4)
                    strokes.append(_build_stroke_path(smooth, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
                else:
                    merged: list[tuple[float, float]] = []
                    for i in range(len(pts) - 1):
                        seg = _organic_line_points(pts[i], pts[i + 1], rng, wobble=wobble, bow=bow * 0.65)
                        merged.extend(seg if not merged else seg[1:])
                    if el.get("closed") and len(pts) >= 3:
                        seg = _organic_line_points(pts[-1], pts[0], rng, wobble=wobble, bow=bow * 0.65)
                        merged.extend(seg[1:])
                    strokes.append(_build_stroke_path(merged, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            return strokes

        if kind in ("arrow", "double_arrow"):
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            pts = _organic_line_points(p1, p2, rng, wobble=wobble, bow=max(bow, 0.032))
            strokes.append(_build_stroke_path(pts, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            end_ang = math.atan2(pts[-1][1] - pts[-2][1], pts[-1][0] - pts[-2][0]) if len(pts) >= 2 else math.atan2(p2[1] - p1[1], p2[0] - p1[0])
            strokes.extend(_organic_arrowhead_strokes(pts[-1], end_ang, color, width, arrow_size, rng, wobble=wobble))
            if kind == "double_arrow":
                start_ang = math.atan2(pts[0][1] - pts[1][1], pts[0][0] - pts[1][0]) if len(pts) >= 2 else end_ang + math.pi
                strokes.extend(_organic_arrowhead_strokes(pts[0], start_ang, color, width, arrow_size, rng, wobble=wobble))
            return strokes

        if kind == "curved_arrow":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            curve = float(el.get("curve", 0.28))
            pts = _organic_curved_points(p1, p2, curve, rng, wobble=wobble)
            strokes.append(_build_stroke_path(pts, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            ang = math.atan2(pts[-1][1] - pts[-2][1], pts[-1][0] - pts[-2][0]) if len(pts) >= 2 else math.atan2(p2[1] - p1[1], p2[0] - p1[0])
            strokes.extend(_organic_arrowhead_strokes(pts[-1], ang, color, width, arrow_size, rng, wobble=wobble))
            return strokes

        if kind == "elbow_arrow":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            orientation = str(el.get("orientation", "horizontal")).lower()
            if orientation == "vertical":
                mid_y = (p1[1] + p2[1]) * 0.5
                corners = [p1, (p1[0], mid_y), (p2[0], mid_y), p2]
            else:
                mid_x = (p1[0] + p2[0]) * 0.5
                corners = [p1, (mid_x, p1[1]), (mid_x, p2[1]), p2]
            merged = []
            for i in range(len(corners) - 1):
                seg = _organic_line_points(corners[i], corners[i + 1], rng, wobble=wobble, bow=bow * 0.6)
                merged.extend(seg if not merged else seg[1:])
            strokes.append(_build_stroke_path(merged, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            ang = math.atan2(merged[-1][1] - merged[-2][1], merged[-1][0] - merged[-2][0]) if len(merged) >= 2 else 0.0
            strokes.extend(_organic_arrowhead_strokes(merged[-1], ang, color, width, arrow_size, rng, wobble=wobble))
            return strokes

        if kind in ("rect", "box"):
            if "x1" in el and "x2" in el:
                p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                x1, x2 = min(p1[0], p2[0]), max(p1[0], p2[0])
                y1, y2 = min(p1[1], p2[1]), max(p1[1], p2[1])
            else:
                p1 = self._to_px(float(el["x"]), float(el["y"]), cs)
                rw = self._scale_len(float(el.get("w", el.get("width_val", 120))), "x", cs)
                rh = self._scale_len(float(el.get("h", el.get("height_val", 80))), "y", cs)
                x1, y1, x2, y2 = p1[0], p1[1], p1[0] + rw, p1[1] + rh
            corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            for i in range(4):
                a, b = corners[i], corners[(i + 1) % 4]
                pts = _organic_line_points(a, b, rng, wobble=wobble, bow=bow * 0.75)
                strokes.append(_build_stroke_path(pts, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            return strokes

        if kind in ("ellipse", "circle"):
            if kind == "circle":
                if "x1" in el and "x2" in el:
                    p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                    p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                    cx = (p1[0] + p2[0]) * 0.5
                    cy = (p1[1] + p2[1]) * 0.5
                    rx = ry = min(abs(p2[0] - p1[0]), abs(p2[1] - p1[1])) * 0.5
                else:
                    cx, cy = self._to_px(float(el.get("cx", el.get("x", 500))), float(el.get("cy", el.get("y", 500))), cs)
                    raw_r = float(el.get("r", el.get("rx", el.get("ry", 40))))
                    rx = ry = self._scale_uniform(raw_r, cs)
            else:
                if "x1" in el and "x2" in el:
                    p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                    p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                    cx = (p1[0] + p2[0]) * 0.5
                    cy = (p1[1] + p2[1]) * 0.5
                    rx = abs(p2[0] - p1[0]) * 0.5
                    ry = abs(p2[1] - p1[1]) * 0.5
                else:
                    cx, cy = self._to_px(float(el.get("cx", el.get("x", 500))), float(el.get("cy", el.get("y", 500))), cs)
                    rx = self._scale_len(float(el.get("rx", el.get("r", 40))), "x", cs)
                    ry = self._scale_len(float(el.get("ry", el.get("r", 40))), "y", cs)
            pts = _organic_circle_points(cx, cy, max(4.0, rx), max(4.0, ry), rng, wobble=wobble)
            strokes.append(_build_stroke_path(pts, color, width, dashed=dashed, seed=rng.randint(0, 10**9)))
            return strokes

        if kind in ("target", "crosshair"):
            cx, cy = self._to_px(float(el["x"]), float(el["y"]), cs)
            r = max(10.0, float(el.get("r", 24)))
            ext = r * 1.45
            ring_pts = _organic_circle_points(cx, cy, r, r, rng, wobble=wobble * 0.85)
            strokes.append(_build_stroke_path(ring_pts, color, width, seed=rng.randint(0, 10**9)))
            h_pts = _organic_line_points((cx - ext, cy), (cx + ext, cy), rng, wobble=wobble * 0.7, bow=0.015)
            v_pts = _organic_line_points((cx, cy - ext), (cx, cy + ext), rng, wobble=wobble * 0.7, bow=0.015)
            strokes.append(_build_stroke_path(h_pts, color, max(2.0, width - 1.0), seed=rng.randint(0, 10**9)))
            strokes.append(_build_stroke_path(v_pts, color, max(2.0, width - 1.0), seed=rng.randint(0, 10**9)))
            return strokes

        if kind in _EXPLAIN_WRITE_TYPES:
            txt = str(el.get("text") or "").strip()
            if not txt:
                return []
            x, y = self._to_px(float(el.get("x", 500)), float(el.get("y", 500)), cs)
            size_px = float(el.get("size", el.get("font_size", 32)))
            align = str(el.get("align", "center")).lower().strip()
            slant = float(el.get("slant", 0.11))
            write_w = max(2.4, min(14.0, float(el.get("width", max(2.8, size_px * 0.11)))))
            raw_strokes = text_to_handwriting_strokes(
                txt,
                x,
                y,
                size=size_px,
                align=align,
                slant=slant,
                wobble=wobble,
                rng=rng,
            )
            for s_pts in raw_strokes:
                strokes.append(_build_stroke_path(s_pts, color, write_w, is_writing=True, seed=rng.randint(0, 10**9)))
            return strokes

        return strokes

    @staticmethod
    def _draw_star4(
        draw: "ImageDraw.ImageDraw",
        cx: float,
        cy: float,
        radius: float,
        color: tuple[int, int, int, int],
        angle: float = 0.0,
    ) -> None:
        """Draw a crisp 4-point arcane sparkle star directly on the transparent canvas."""
        if radius < 1.2:
            return
        inner = radius * 0.26
        poly: list[tuple[float, float]] = []
        for i in range(8):
            a = angle + i * (math.pi / 4.0)
            r = radius if (i % 2 == 0) else inner
            poly.append((cx + math.cos(a) * r, cy + math.sin(a) * r))
        draw.polygon(poly, fill=color)

    def _draw_dashed_polyline(
        self,
        draw: "ImageDraw.ImageDraw",
        pts: list[tuple[float, float]],
        color: tuple[int, int, int, int],
        width: int,
        dash_len: float,
        gap_len: float,
    ) -> None:
        if len(pts) < 2:
            return
        cycle = dash_len + gap_len
        dist_acc = 0.0
        cur_dash: list[tuple[float, float]] = [pts[0]]
        drawing = True
        for i in range(1, len(pts)):
            p0 = pts[i - 1]
            p1 = pts[i]
            seg_len = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
            if seg_len < 1e-4:
                continue
            pos = 0.0
            while pos + 1e-6 < seg_len:
                mod = dist_acc % cycle
                in_dash = mod < dash_len - 1e-6
                rem = (dash_len - mod) if in_dash else (cycle - mod)
                if rem < 1e-5:
                    dist_acc += 1e-4
                    continue
                step = min(seg_len - pos, rem)
                if step <= 1e-7:
                    break
                t_end = (pos + step) / seg_len
                pt_end = (p0[0] + (p1[0] - p0[0]) * t_end, p0[1] + (p1[1] - p0[1]) * t_end)
                if in_dash:
                    if not drawing:
                        t_start = pos / seg_len
                        pt_start = (p0[0] + (p1[0] - p0[0]) * t_start, p0[1] + (p1[1] - p0[1]) * t_start)
                        cur_dash = [pt_start]
                        drawing = True
                    cur_dash.append(pt_end)
                else:
                    if drawing and len(cur_dash) >= 2:
                        draw.line(cur_dash, fill=color, width=width, joint="curve")
                    cur_dash = []
                    drawing = False
                pos += step
                dist_acc += step
        if drawing and len(cur_dash) >= 2:
            draw.line(cur_dash, fill=color, width=width, joint="curve")

    def _draw_tapered_polyline(
        self,
        draw: "ImageDraw.ImageDraw",
        pts: list[tuple[float, float]],
        color: tuple[int, int, int, int],
        base_width: float,
        skin: ExplainSkin,
        *,
        is_writing: bool = False,
        seed: int = 0,
    ) -> None:
        """Render an organic polyline with subtle hand pressure variation and tapered ends."""
        n = len(pts)
        if n < 2:
            return
        if (skin.taper <= 0.05 and skin.pressure_var <= 0.05) or n < 5:
            draw.line(pts, fill=color, width=max(1, int(round(base_width))), joint="curve")
            return
        chunks = min(14, max(4, n // 4))
        phase = (seed % 360) * (math.pi / 180.0)
        taper = skin.taper * (0.65 if is_writing else 1.0)
        pvar = skin.pressure_var * (0.75 if is_writing else 1.0)
        for c in range(chunks):
            i0 = int(c * (n - 1) / chunks)
            i1 = int((c + 1) * (n - 1) / chunks)
            if i1 <= i0:
                continue
            mid_t = (c + 0.5) / chunks
            # Smooth end taper (thin at start/end, fuller in middle)
            end_env = math.sin(math.pi * mid_t) ** 0.45
            taper_mult = (1.0 - taper) + taper * end_env
            press_mult = 1.0 + pvar * math.sin(mid_t * math.tau * 1.3 + phase) * 0.5
            w_seg = max(1, int(round(base_width * taper_mult * press_mult)))
            seg_pts = pts[i0 : i1 + 1]
            draw.line(seg_pts, fill=color, width=w_seg, joint="curve")
            # Round cap join so adjacent pressure segments blend seamlessly
            if w_seg >= 3:
                jx, jy = seg_pts[-1]
                jr = w_seg * 0.45
                draw.ellipse([(jx - jr, jy - jr), (jx + jr, jy + jr)], fill=color)

    def _render_trace_tip(
        self,
        draw: "ImageDraw.ImageDraw",
        pts: list[tuple[float, float]],
        tip: tuple[float, float],
        angle: float,
        color: tuple[int, int, int, int],
        width: float,
        skin: ExplainSkin,
        frame_time: float,
        seed: int,
    ) -> None:
        """Render the live animated wand / chalk / ink / starlight tip while tracing."""
        tx, ty = tip
        r, g, b, _ = color
        rng = random.Random(seed ^ int(frame_time * 17.0))

        if skin.tip_style in ("wand_glow", "wand_star"):
            # Soft luminous arcane wand tip orb (no star sprites)
            glow_r = max(10.0, width * 3.0)
            draw.ellipse([(tx - glow_r, ty - glow_r), (tx + glow_r, ty + glow_r)], fill=(r, g, b, 55))
            mid_r = glow_r * 0.52
            draw.ellipse([(tx - mid_r, ty - mid_r), (tx + mid_r, ty + mid_r)], fill=(255, 240, 195, 135))
            core_r = max(2.8, width * 0.85)
            draw.ellipse([(tx - core_r, ty - core_r), (tx + core_r, ty + core_r)], fill=(255, 252, 240, 245))
            return

        if skin.tip_style in ("comet_glow", "star_comet"):
            glow_r = max(9.0, width * 2.8)
            draw.ellipse([(tx - glow_r, ty - glow_r), (tx + glow_r, ty + glow_r)], fill=(180, 230, 255, 65))
            core_r = max(2.6, width * 0.8)
            draw.ellipse([(tx - core_r, ty - core_r), (tx + core_r, ty + core_r)], fill=(245, 252, 255, 245))
            return

        if skin.tip_style == "chalk_dust":
            pr = max(5.0, width * 1.4)
            draw.ellipse([(tx - pr, ty - pr), (tx + pr, ty + pr)], fill=(r, g, b, 150))
            for _ in range(8):
                sx = tx + rng.uniform(-14.0, 14.0)
                sy = ty + rng.uniform(-12.0, 14.0)
                dr = rng.uniform(1.0, 2.2)
                draw.ellipse([(sx - dr, sy - dr), (sx + dr, sy + dr)], fill=(r, g, b, rng.randint(55, 135)))
            return

        if skin.tip_style == "plasma":
            glow_r = max(12.0, width * 3.4)
            draw.ellipse([(tx - glow_r, ty - glow_r), (tx + glow_r, ty + glow_r)], fill=(r, g, b, 85))
            cr = max(3.5, width * 1.0)
            draw.ellipse([(tx - cr, ty - cr), (tx + cr, ty + cr)], fill=(255, 255, 255, 255))
            for _ in range(5):
                ang = rng.uniform(0.0, math.tau)
                d = rng.uniform(6.0, 18.0)
                draw.line([(tx, ty), (tx + math.cos(ang) * d, ty + math.sin(ang) * d)], fill=(r, g, b, 180), width=2)
            return

        if skin.tip_style == "ink_nib":
            nr = max(3.0, width * 0.95)
            draw.ellipse([(tx - nr, ty - nr), (tx + nr, ty + nr)], fill=(r, g, b, 245))
            return

        # Default "dot"
        dr = max(4.0, width * 1.2)
        draw.ellipse([(tx - dr, ty - dr), (tx + dr, ty + dr)], fill=(255, 255, 255, 220))

    def _cairo_render_organic_strokes(
        self,
        img: "Image.Image",
        prepared: list[tuple[_StrokePath, list[tuple[float, float]], tuple[float, float], float, ExplainSkin, bool]],
        frame_time: float = 0.0,
    ) -> None:
        """Render organic strokes using pycairo for true subpixel anti-aliasing and Porter-Duff alpha glow."""
        w, h = img.size
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surf)
        cr.set_antialias(cairo.ANTIALIAS_BEST)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        def _trace_path(pts: list[tuple[float, float]]) -> None:
            cr.new_path()
            cr.move_to(pts[0][0], pts[0][1])
            for px, py in pts[1:]:
                cr.line_to(px, py)

        # Pass 1: Soft translucent luminous glow (subtle for writing, lush for shapes)
        for stroke, pts, _tip, _ang, skin, _active in prepared:
            r, g, b, a = stroke.color
            sw = max(1.5, stroke.width)
            layers = ((5.0, 0.16),) if (stroke.is_writing and skin.glow_layers) else skin.glow_layers
            if not layers:
                continue
            cr.set_dash([max(9.0, sw * 3.3), max(6.0, sw * 2.1)] if stroke.dashed else [])
            for extra_w, alpha_factor in layers:
                cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, (a / 255.0) * alpha_factor)
                cr.set_line_width(sw + extra_w)
                _trace_path(pts)
                cr.stroke()

        # Pass 2: Tight dark readability contrast halo (drawn BEFORE all core strokes!)
        for stroke, pts, _tip, _ang, skin, _active in prepared:
            if not skin.halo:
                continue
            sw = max(1.5, stroke.width)
            hr, hg, hb, ha = skin.halo_color
            extra = 2.6 if stroke.is_writing else float(skin.halo_extra)
            cr.set_dash([max(9.0, sw * 3.3), max(6.0, sw * 2.1)] if stroke.dashed else [])
            cr.set_source_rgba(hr / 255.0, hg / 255.0, hb / 255.0, (ha / 255.0) * (0.82 if stroke.is_writing else 1.0))
            cr.set_line_width(sw + extra)
            _trace_path(pts)
            cr.stroke()

        # Pass 3: Anti-aliased core strokes, subtle sketch echo, chalk grain, and soft glowing tip (zero stars)
        for stroke, pts, tip, _ang, skin, is_active_tip in prepared:
            r, g, b, a = stroke.color
            sw = max(1.5, stroke.width)
            cr.set_dash([max(9.0, sw * 3.3), max(6.0, sw * 2.1)] if stroke.dashed else [])
            cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, a / 255.0)

            if stroke.dashed or stroke.is_writing or len(pts) < 5 or (skin.taper <= 0.05 and skin.pressure_var <= 0.05):
                cr.set_line_width(sw)
                _trace_path(pts)
                cr.stroke()
            else:
                n = len(pts)
                chunks = min(16, max(5, n // 4))
                phase = (stroke.seed % 360) * (math.pi / 180.0)
                for c in range(chunks):
                    i0 = int(c * (n - 1) / chunks)
                    i1 = int((c + 1) * (n - 1) / chunks)
                    if i1 <= i0:
                        continue
                    mid_t = (c + 0.5) / chunks
                    end_env = math.sin(math.pi * mid_t) ** 0.42
                    taper_mult = (1.0 - skin.taper) + skin.taper * end_env
                    press_mult = 1.0 + skin.pressure_var * math.sin(mid_t * math.tau * 1.3 + phase) * 0.5
                    cr.set_line_width(max(1.2, sw * taper_mult * press_mult))
                    _trace_path(pts[i0 : i1 + 1])
                    cr.stroke()

            cr.set_dash([])
            if skin.double_pass and not stroke.dashed and not stroke.is_writing and len(pts) >= 4:
                srng = random.Random(stroke.seed ^ 0x5A5A)
                j = max(0.7, min(2.1, sw * 0.32))
                echo = [(px + srng.uniform(-j, j), py + srng.uniform(-j, j)) for px, py in pts[::2]]
                if len(echo) >= 2:
                    cr.set_source_rgba(
                        min(255, r + 28) / 255.0,
                        min(255, g + 28) / 255.0,
                        min(255, b + 28) / 255.0,
                        (a / 255.0) * skin.double_pass_alpha,
                    )
                    cr.set_line_width(max(1.0, sw * 0.48))
                    _trace_path(echo)
                    cr.stroke()

            if skin.chalk_grain > 0.05 and len(pts) >= 3:
                crng = random.Random(stroke.seed ^ 0xC4A1)
                step_n = max(2, int(len(pts) / max(6, int(stroke.total_len / 18.0))))
                spread = max(1.5, sw * 0.65)
                cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, (a / 255.0) * 0.38 * skin.chalk_grain)
                for px, py in pts[::step_n]:
                    gx = px + crng.uniform(-spread, spread)
                    gy = py + crng.uniform(-spread, spread)
                    gr = crng.uniform(0.7, 1.6)
                    cr.new_sub_path()
                    cr.arc(gx, gy, gr, 0.0, math.tau)
                cr.fill()

            if is_active_tip:
                tx, ty = tip
                if skin.tip_style in ("wand_glow", "wand_star", "comet_glow", "star_comet"):
                    for rad_m, alpha_m, col_rgb in (
                        (max(10.0, sw * 3.0), 0.22, (r, g, b)),
                        (max(5.5, sw * 1.6), 0.52, (255, 240, 200)),
                        (max(2.6, sw * 0.8), 0.96, (255, 253, 244)),
                    ):
                        cr.set_source_rgba(col_rgb[0] / 255.0, col_rgb[1] / 255.0, col_rgb[2] / 255.0, alpha_m)
                        cr.arc(tx, ty, rad_m, 0.0, math.tau)
                        cr.fill()
                elif skin.tip_style == "plasma":
                    cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, 0.35)
                    cr.arc(tx, ty, max(10.0, sw * 2.8), 0.0, math.tau)
                    cr.fill()
                    cr.set_source_rgba(1.0, 1.0, 1.0, 0.98)
                    cr.arc(tx, ty, max(3.0, sw * 0.85), 0.0, math.tau)
                    cr.fill()
                elif skin.tip_style == "chalk_dust":
                    cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, 0.55)
                    cr.arc(tx, ty, max(4.5, sw * 1.3), 0.0, math.tau)
                    cr.fill()
                else:
                    cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, 0.92)
                    cr.arc(tx, ty, max(3.0, sw * 0.9), 0.0, math.tau)
                    cr.fill()

        surf.flush()
        buf = surf.get_data()
        if HAS_NUMPY:
            bgra = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
            a_ch = bgra[:, :, 3]
            nz = a_ch > 0
            rgba = np.zeros((h, w, 4), dtype=np.uint8)
            if np.any(nz):
                a_nz = a_ch[nz].astype(np.uint16)
                rgba[nz, 0] = np.minimum(255, (bgra[nz, 2].astype(np.uint16) * 255 + (a_nz // 2)) // a_nz)
                rgba[nz, 1] = np.minimum(255, (bgra[nz, 1].astype(np.uint16) * 255 + (a_nz // 2)) // a_nz)
                rgba[nz, 2] = np.minimum(255, (bgra[nz, 0].astype(np.uint16) * 255 + (a_nz // 2)) // a_nz)
                rgba[nz, 3] = a_ch[nz]
            layer = Image.fromarray(rgba, mode="RGBA")
        else:
            import io
            bio = io.BytesIO()
            surf.write_to_png(bio)
            bio.seek(0)
            layer = Image.open(bio).convert("RGBA")
        img.alpha_composite(layer)

    def _render_organic_strokes_layered(
        self,
        draw: "ImageDraw.ImageDraw",
        items: list[tuple[_StrokePath, float, ExplainSkin, bool]],
        *,
        img: "Image.Image | None" = None,
        frame_time: float = 0.0,
    ) -> None:
        """Render a group of organic strokes in 3 clean passes (glow -> halo -> core)
        so dark halos never slice through intersecting letter strokes or arrowheads."""
        prepared: list[tuple[_StrokePath, list[tuple[float, float]], tuple[float, float], float, ExplainSkin, bool]] = []
        for stroke, frac, skin, is_active_tip in items:
            if frac <= 0.0 or len(stroke.points) < 2:
                continue
            pts, tip, angle = _clip_stroke_points(stroke, frac)
            if len(pts) < 2:
                continue
            prepared.append((stroke, pts, tip, angle, skin, is_active_tip))
        if not prepared:
            return

        if HAS_CAIRO and img is not None:
            self._cairo_render_organic_strokes(img, prepared, frame_time=frame_time)
            return

        # Pass 1: Luminous outer skin glow (subtle for handwriting so letters stay crisp)
        for stroke, pts, _tip, _angle, skin, _active in prepared:
            r, g, b, a = stroke.color
            w = max(1.5, stroke.width)
            dash_len = max(9.0, w * 3.3)
            gap_len = max(6.0, w * 2.1)
            layers = ((4, 0.16),) if (stroke.is_writing and skin.glow_layers) else skin.glow_layers
            for extra_w, alpha_factor in layers:
                ga = max(12, min(220, int(round(a * alpha_factor))))
                gcol = (r, g, b, ga)
                gw = max(2, int(round(w + extra_w)))
                if stroke.dashed:
                    self._draw_dashed_polyline(draw, pts, gcol, gw, dash_len, gap_len)
                else:
                    draw.line(pts, fill=gcol, width=gw, joint="curve")

        # Pass 2: Tight dark readability contrast halo (drawn BEFORE all core strokes!)
        for stroke, pts, _tip, _angle, skin, _active in prepared:
            if not skin.halo:
                continue
            w = max(1.5, stroke.width)
            dash_len = max(9.0, w * 3.3)
            gap_len = max(6.0, w * 2.1)
            hcol = skin.halo_color
            extra = 2 if stroke.is_writing else skin.halo_extra
            hw = max(2, int(round(w + extra)))
            if stroke.dashed:
                self._draw_dashed_polyline(draw, pts, hcol, hw, dash_len, gap_len)
            else:
                draw.line(pts, fill=hcol, width=hw, joint="curve")

        # Pass 3: Core strokes, optional sketchy echo, chalk grain, and active tracing tip
        for stroke, pts, tip, angle, skin, is_active_tip in prepared:
            r, g, b, a = stroke.color
            w = max(1.5, stroke.width)
            dash_len = max(9.0, w * 3.3)
            gap_len = max(6.0, w * 2.1)

            if stroke.dashed:
                self._draw_dashed_polyline(draw, pts, stroke.color, max(1, int(round(w))), dash_len, gap_len)
            elif stroke.is_writing:
                # Crisp uniform organic handwriting stroke with rounded joints & caps
                iw = max(2, int(round(w)))
                draw.line(pts, fill=stroke.color, width=iw, joint="curve")
                rad = iw * 0.45
                for end_pt in (pts[0], pts[-1]):
                    draw.ellipse([(end_pt[0] - rad, end_pt[1] - rad), (end_pt[0] + rad, end_pt[1] + rad)], fill=stroke.color)
            else:
                self._draw_tapered_polyline(draw, pts, stroke.color, w, skin, is_writing=False, seed=stroke.seed)

            if skin.double_pass and not stroke.dashed and not stroke.is_writing and len(pts) >= 4:
                srng = random.Random(stroke.seed ^ 0x5A5A)
                j = max(0.8, min(2.4, w * 0.36))
                echo = [(px + srng.uniform(-j, j), py + srng.uniform(-j, j)) for px, py in pts[::2]]
                if len(echo) >= 2:
                    ea = max(20, int(round(a * skin.double_pass_alpha)))
                    draw.line(echo, fill=(min(255, r + 24), min(255, g + 24), min(255, b + 24), ea), width=max(1, int(round(w * 0.55))), joint="curve")

            if skin.chalk_grain > 0.05 and len(pts) >= 3:
                crng = random.Random(stroke.seed ^ 0xC4A1)
                step_n = max(2, int(len(pts) / max(6, int(stroke.total_len / 18.0))))
                spread = max(1.5, w * 0.65)
                for pt in pts[::step_n]:
                    gx = pt[0] + crng.uniform(-spread, spread)
                    gy = pt[1] + crng.uniform(-spread, spread)
                    gr = crng.uniform(0.8, 1.8)
                    draw.ellipse([(gx - gr, gy - gr), (gx + gr, gy + gr)], fill=(r, g, b, int(a * 0.42 * skin.chalk_grain)))

            if is_active_tip:
                self._render_trace_tip(draw, pts, tip, angle, stroke.color, w, skin, frame_time, stroke.seed)

    def _render_explain_element(
        self,
        img: "Image.Image",
        draw: "ImageDraw.ImageDraw",
        el: dict[str, Any],
        *,
        skin: ExplainSkin | None = None,
        progress: float = 1.0,
        frame_time: float = 0.0,
        show_tip: bool = False,
    ) -> None:
        skin_obj = self._resolve_element_skin(el, override_skin=skin)
        strokes = self._safe_organic_strokes(el, skin_obj)
        if not strokes:
            return
        if progress >= 1.0:
            self._render_organic_strokes_layered(
                draw,
                [(st, 1.0, skin_obj, False) for st in strokes],
                img=img,
                frame_time=frame_time,
            )
            return
        total = sum(max(8.0, s.total_len) for s in strokes)
        budget = max(0.0, min(1.0, progress)) * total
        acc = 0.0
        batch: list[tuple[_StrokePath, float, ExplainSkin, bool]] = []
        for st in strokes:
            slen = max(8.0, st.total_len)
            if budget <= acc:
                break
            if budget >= acc + slen:
                batch.append((st, 1.0, skin_obj, False))
            else:
                frac = max(0.01, (budget - acc) / slen)
                batch.append((st, frac, skin_obj, show_tip))
                break
            acc += slen
        self._render_organic_strokes_layered(draw, batch, img=img, frame_time=frame_time)

    def _render_element(self, img: "Image.Image", draw: "ImageDraw.ImageDraw", el: dict[str, Any]) -> None:
        kind = str(el.get("type", "line")).lower().strip()
        is_explain = bool(el.get("_explain")) or self.mode == "explain"
        if is_explain:
            self._render_explain_element(img, draw, el, progress=1.0, show_tip=False)
            return
        cs = str(el.get("coord_space", "norm1000"))
        opacity = el.get("opacity")
        default_col = "yellow" if kind == "highlight" else "rose"
        if kind == "highlight" and opacity is None:
            opacity = 0.34
        color = parse_color(el.get("color"), default=default_col, opacity=opacity)
        width = max(1, min(40, int(el.get("width", 4 if kind != "highlight" else 18))))
        dashed = bool(el.get("dashed", False))
        rough = bool(el.get("rough", self.style == "excalidraw"))
        head_style = str(el.get("head", "filled")).lower().strip()
        arrow_size = float(el["arrow_size"]) if el.get("arrow_size") is not None else None
        label = "" if is_explain else str(el.get("label", "") or "")
        font_size = int(el.get("font_size", 18))
        rng = _deterministic_rng(el)
        halo = is_explain

        if kind == "line":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            self._draw_segment(draw, p1, p2, color, width, dashed=dashed, rough=rough, rng=rng, halo=halo)
            if label:
                self._draw_pill_label(draw, (p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2 - 22, label, color, font_size, center=True)
            return

        if kind in ("polyline", "freehand"):
            raw_pts = el.get("points") or []
            pts = [self._to_px(float(p[0]), float(p[1]), cs) for p in raw_pts if len(p) >= 2]
            if len(pts) >= 2:
                for i in range(len(pts) - 1):
                    self._draw_segment(draw, pts[i], pts[i + 1], color, width, dashed=dashed, rough=rough, rng=rng, halo=halo)
                if el.get("closed") and len(pts) >= 3:
                    self._draw_segment(draw, pts[-1], pts[0], color, width, dashed=dashed, rough=rough, rng=rng, halo=halo)
                if label:
                    self._draw_pill_label(draw, pts[0][0], pts[0][1] - 28, label, color, font_size, center=True)
            return

        if kind in ("arrow", "double_arrow", "callout"):
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            angle = math.atan2(p2[1] - p1[1], p2[0] - p1[0])
            self._draw_segment(draw, p1, p2, color, width, dashed=dashed, rough=rough, rng=rng, halo=halo)
            self._draw_arrowhead(draw, p2, angle, color, width, head_style=head_style, head_size=arrow_size, halo=halo)
            if kind == "double_arrow":
                self._draw_arrowhead(draw, p1, angle + math.pi, color, width, head_style=head_style, head_size=arrow_size, halo=halo)
            if kind == "callout" and not is_explain:
                text = label or str(el.get("text", "Note"))
                self._draw_pill_label(draw, p1[0], p1[1], text, color, font_size, center=True)
            elif label:
                self._draw_pill_label(draw, (p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2 - 24, label, color, font_size, center=True)
            return

        if kind == "curved_arrow":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            curve = float(el.get("curve", 0.28))
            mx, my = (p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5
            dx, dy = p2[0] - p1[0], p2[1] - p1[1]
            cx, cy = mx - dy * curve, my + dx * curve
            steps = 28
            pts = []
            for i in range(steps + 1):
                t = i / steps
                u = 1.0 - t
                qx = u * u * p1[0] + 2 * u * t * cx + t * t * p2[0]
                qy = u * u * p1[1] + 2 * u * t * cy + t * t * p2[1]
                pts.append((qx, qy))
            if halo and not dashed:
                draw.line(pts, fill=self._halo_color(color), width=width + 4, joint="curve")
            for i in range(len(pts) - 1):
                self._draw_segment(draw, pts[i], pts[i + 1], color, width, dashed=dashed, rough=False, halo=(halo and dashed))
            if rough:
                pts2 = [(px + rng.uniform(-1.2, 1.2), py + rng.uniform(-1.2, 1.2)) for px, py in pts]
                draw.line(pts2, fill=(color[0], color[1], color[2], int(color[3] * 0.65)), width=max(1, width - 1))
            angle = math.atan2(p2[1] - pts[-2][1], p2[0] - pts[-2][0])
            self._draw_arrowhead(draw, p2, angle, color, width, head_style=head_style, head_size=arrow_size, halo=halo)
            if label:
                mid = pts[len(pts) // 2]
                self._draw_pill_label(draw, mid[0], mid[1] - 24, label, color, font_size, center=True)
            return

        if kind == "elbow_arrow":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            orientation = str(el.get("orientation", "horizontal")).lower()
            if orientation == "vertical":
                mid_y = (p1[1] + p2[1]) * 0.5
                pts = [p1, (p1[0], mid_y), (p2[0], mid_y), p2]
            else:
                mid_x = (p1[0] + p2[0]) * 0.5
                pts = [p1, (mid_x, p1[1]), (mid_x, p2[1]), p2]
            for i in range(len(pts) - 1):
                self._draw_segment(draw, pts[i], pts[i + 1], color, width, dashed=dashed, rough=rough, rng=rng, halo=halo)
            angle = math.atan2(pts[-1][1] - pts[-2][1], pts[-1][0] - pts[-2][0])
            self._draw_arrowhead(draw, p2, angle, color, width, head_style=head_style, head_size=arrow_size, halo=halo)
            if label:
                self._draw_pill_label(draw, (pts[1][0] + pts[2][0]) / 2, (pts[1][1] + pts[2][1]) / 2 - 22, label, color, font_size, center=True)
            return

        if kind in ("rect", "box", "highlight"):
            if "x1" in el and "x2" in el:
                p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                x1, x2 = min(p1[0], p2[0]), max(p1[0], p2[0])
                y1, y2 = min(p1[1], p2[1]), max(p1[1], p2[1])
            else:
                p1 = self._to_px(float(el["x"]), float(el["y"]), cs)
                rw = self._scale_len(float(el.get("w", el.get("width_val", 120))), "x", cs)
                rh = self._scale_len(float(el.get("h", el.get("height_val", 80))), "y", cs)
                x1, y1, x2, y2 = p1[0], p1[1], p1[0] + rw, p1[1] + rh

            radius = int(el.get("radius", 10 if kind != "highlight" else 6))
            fill_spec = None if is_explain else el.get("fill")
            if kind == "highlight":
                fill_col = color
                outline_col = None
            elif fill_spec:
                fill_col = parse_color(fill_spec, default="blue", opacity=float(el.get("fill_opacity", 0.22)))
                outline_col = color
            else:
                fill_col = None
                outline_col = color

            if fill_col is not None:
                draw.rounded_rectangle([(x1, y1), (x2, y2)], radius=radius, fill=fill_col)
            if outline_col is not None:
                if rough and not dashed:
                    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
                    for i in range(4):
                        self._draw_segment(draw, corners[i], corners[(i + 1) % 4], outline_col, width, rough=True, rng=rng, halo=halo)
                elif dashed:
                    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
                    for i in range(4):
                        self._draw_segment(draw, corners[i], corners[(i + 1) % 4], outline_col, width, dashed=True, halo=halo)
                else:
                    if halo:
                        pad = 2
                        draw.rounded_rectangle(
                            [(x1 - pad, y1 - pad), (x2 + pad, y2 + pad)],
                            radius=radius + pad,
                            outline=self._halo_color(outline_col),
                            width=width + pad * 2,
                        )
                    draw.rounded_rectangle([(x1, y1), (x2, y2)], radius=radius, outline=outline_col, width=width)
            if label:
                self._draw_pill_label(draw, x1, max(4.0, y1 - 36), label, color, font_size, center=False)
            return

        if kind in ("ellipse", "circle"):
            if kind == "circle":
                if "x1" in el and "x2" in el:
                    p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                    p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                    cx = (p1[0] + p2[0]) * 0.5
                    cy = (p1[1] + p2[1]) * 0.5
                    rad = min(abs(p2[0] - p1[0]), abs(p2[1] - p1[1])) * 0.5
                else:
                    cx, cy = self._to_px(float(el.get("cx", el.get("x", 500))), float(el.get("cy", el.get("y", 500))), cs)
                    raw_r = float(el.get("r", el.get("rx", el.get("ry", 40))))
                    rad = self._scale_uniform(raw_r, cs)
                x1, y1, x2, y2 = cx - rad, cy - rad, cx + rad, cy + rad
            else:
                if "x1" in el and "x2" in el:
                    p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
                    p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
                    x1, x2 = min(p1[0], p2[0]), max(p1[0], p2[0])
                    y1, y2 = min(p1[1], p2[1]), max(p1[1], p2[1])
                else:
                    cx, cy = self._to_px(float(el.get("cx", el.get("x", 500))), float(el.get("cy", el.get("y", 500))), cs)
                    rx = self._scale_len(float(el.get("rx", el.get("r", 40))), "x", cs)
                    ry = self._scale_len(float(el.get("ry", el.get("r", 40))), "y", cs)
                    x1, y1, x2, y2 = cx - rx, cy - ry, cx + rx, cy + ry
            fill_spec = None if is_explain else el.get("fill")
            fill_col = parse_color(fill_spec, default="blue", opacity=float(el.get("fill_opacity", 0.20))) if fill_spec else None
            if halo:
                pad = 2
                draw.ellipse(
                    [(x1 - pad, y1 - pad), (x2 + pad, y2 + pad)],
                    outline=self._halo_color(color),
                    width=width + pad * 2,
                )
            draw.ellipse([(x1, y1), (x2, y2)], fill=fill_col, outline=color, width=width)
            if rough:
                j = max(1.5, width * 0.5)
                draw.ellipse(
                    [(x1 + rng.uniform(-j, j), y1 + rng.uniform(-j, j)),
                     (x2 + rng.uniform(-j, j), y2 + rng.uniform(-j, j))],
                    outline=(color[0], color[1], color[2], int(color[3] * 0.65)),
                    width=max(1, width - 1),
                )
            if label:
                self._draw_pill_label(draw, (x1 + x2) * 0.5, max(16.0, y1 - 24), label, color, font_size, center=True)
            return

        if kind in ("target", "crosshair"):
            cx, cy = self._to_px(float(el["x"]), float(el["y"]), cs)
            r = float(el.get("r", 22))
            ext = r * 1.45
            ring_w = max(2, width)
            line_w = max(2, width - 1)
            if halo:
                hcol = self._halo_color(color)
                pad = 2
                draw.ellipse([(cx - r - pad, cy - r - pad), (cx + r + pad, cy + r + pad)], outline=hcol, width=ring_w + pad * 2)
                draw.ellipse([(cx - r * 0.35 - pad, cy - r * 0.35 - pad), (cx + r * 0.35 + pad, cy + r * 0.35 + pad)], fill=hcol)
                draw.line([(cx - ext, cy), (cx + ext, cy)], fill=hcol, width=line_w + pad * 2)
                draw.line([(cx, cy - ext), (cx, cy + ext)], fill=hcol, width=line_w + pad * 2)
            draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=color, width=ring_w)
            draw.ellipse([(cx - r * 0.35, cy - r * 0.35), (cx + r * 0.35, cy + r * 0.35)], fill=color)
            draw.line([(cx - ext, cy), (cx + ext, cy)], fill=color, width=line_w)
            draw.line([(cx, cy - ext), (cx, cy + ext)], fill=color, width=line_w)
            if label:
                self._draw_pill_label(draw, cx + r + 10, cy - 16, label, color, font_size, center=False)
            return

        if kind == "badge":
            cx, cy = self._to_px(float(el["x"]), float(el["y"]), cs)
            text = str(el.get("text", el.get("number", label or "1")))
            r = max(14.0, float(el.get("r", 18)))
            draw.ellipse([(cx - r + 2, cy - r + 3), (cx + r + 2, cy + r + 3)], fill=(0, 0, 0, 100))
            draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], fill=color, outline=(255, 255, 255, 240), width=2)
            font = _load_font(int(r * 1.05))
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.text((cx - tw / 2 - bbox[0], cy - th / 2 - bbox[1]), text, fill=(255, 255, 255, 255), font=font)
            if label and label != text:
                self._draw_pill_label(draw, cx + r + 8, cy, label, color, font_size, center=False)
            return

        if kind in ("text", "label"):
            x, y = self._to_px(float(el["x"]), float(el["y"]), cs)
            text = str(el.get("text", label))
            bg = parse_color(el["bg"], default="black", opacity=0.86) if el.get("bg") else None
            self._draw_pill_label(draw, x, y, text, color, font_size, bg_color=bg, center=bool(el.get("center", False)))
            return

        if kind == "image":
            path = os.path.expanduser(str(el.get("path", "")))
            if not path or not os.path.isfile(path):
                raise FileNotFoundError(f"Draw image not found: {path}")
            x, y = self._to_px(float(el.get("x", 50)), float(el.get("y", 50)), cs)
            with Image.open(path) as raw_pic:
                pic = raw_pic.convert("RGBA")
                pw, ph = pic.size
                tw = int(round(self._scale_len(float(el["w"]), "x", cs))) if el.get("w") else None
                th = int(round(self._scale_len(float(el["h"]), "y", cs))) if el.get("h") else None
                if tw and not th:
                    th = max(1, int(round(ph * (tw / float(pw)))))
                elif th and not tw:
                    tw = max(1, int(round(pw * (th / float(ph)))))
                elif not tw and not th:
                    max_dim = min(self.canvas_size[0] // 2, self.canvas_size[1] // 2)
                    if max(pw, ph) > max_dim:
                        sc = max_dim / float(max(pw, ph))
                        tw, th = max(1, int(round(pw * sc))), max(1, int(round(ph * sc)))
                    else:
                        tw, th = pw, ph
                if (tw, th) != (pw, ph):
                    pic = pic.resize((max(1, tw), max(1, th)), Image.Resampling.LANCZOS)

                img_op = float(el.get("opacity", 1.0))
                if img_op < 1.0:
                    r_ch, g_ch, b_ch, a_ch = pic.split()
                    a_ch = a_ch.point(lambda p: int(p * max(0.0, min(1.0, img_op))))
                    pic = Image.merge("RGBA", (r_ch, g_ch, b_ch, a_ch))

                rad = int(el.get("radius", 10))
                if rad > 0:
                    mask = Image.new("L", pic.size, 0)
                    mdraw = ImageDraw.Draw(mask)
                    mdraw.rounded_rectangle([(0, 0), (pic.size[0] - 1, pic.size[1] - 1)], radius=rad, fill=255)
                    r_ch, g_ch, b_ch, a_ch = pic.split()
                    # Combine mask with existing alpha
                    a_bytes = bytes(min(a_b, m_b) for a_b, m_b in zip(a_ch.tobytes(), mask.tobytes()))
                    pic = Image.merge("RGBA", (r_ch, g_ch, b_ch, Image.frombytes("L", pic.size, a_bytes)))

                ix, iy = int(round(x)), int(round(y))
                img.alpha_composite(pic, (max(0, ix), max(0, iy)))

                b_width = int(el.get("border_width", 2))
                if b_width > 0:
                    b_col = parse_color(el.get("border_color", el.get("color", "white")), default="white")
                    draw.rounded_rectangle(
                        [(ix, iy), (ix + pic.size[0], iy + pic.size[1])],
                        radius=rad,
                        outline=b_col,
                        width=b_width,
                    )
                caption = str(el.get("caption", label) or "")
                if caption:
                    self._draw_pill_label(draw, ix, iy + pic.size[1] + 8, caption, color, font_size, center=False)
            return

        raise ValueError(f"Unsupported draw element type: '{kind}'")

    def _render_edit_panel(self, draw: "ImageDraw.ImageDraw") -> None:
        """Draw a compact Excalidraw-style floating edit-panel HUD at top center."""
        w, _ = self.canvas_size
        tools = [
            ("Line", "line"),
            ("Arrow", "arrow"),
            ("Curved", "curved_arrow"),
            ("Box", "rect"),
            ("Circle", "ellipse"),
            ("Text", "text"),
            ("Image", "image"),
        ]
        active_types = {str(e.get("type", "")).lower() for e in self.elements}
        swatches = ("rose", "orange", "yellow", "green", "cyan", "blue", "purple", "white")

        panel_w = 640
        panel_h = 46
        px = max(12, (w - panel_w) // 2)
        py = 14
        # Drop shadow + dark glass pill
        draw.rounded_rectangle([(px + 2, py + 4), (px + panel_w + 2, py + panel_h + 4)], radius=14, fill=(0, 0, 0, 110))
        draw.rounded_rectangle(
            [(px, py), (px + panel_w, py + panel_h)],
            radius=14,
            fill=(18, 22, 34, 232),
            outline=(148, 163, 184, 95),
            width=1,
        )

        font = _load_font(13)
        cx = px + 14
        for title, tkey in tools:
            is_active = tkey in active_types
            chip_w = 56
            chip_fill = (99, 102, 241, 210) if is_active else (30, 41, 59, 190)
            draw.rounded_rectangle([(cx, py + 9), (cx + chip_w, py + panel_h - 9)], radius=8, fill=chip_fill)
            bbox = draw.textbbox((0, 0), title, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.text(
                (cx + (chip_w - tw) / 2 - bbox[0], py + (panel_h - th) / 2 - bbox[1]),
                title,
                fill=(248, 250, 252, 255),
                font=font,
            )
            cx += chip_w + 6

        # Divider
        draw.line([(cx + 2, py + 10), (cx + 2, py + panel_h - 10)], fill=(148, 163, 184, 80), width=1)
        cx += 12

        # Color swatches
        for cname in swatches:
            col = PALETTE[cname]
            draw.ellipse([(cx, py + 15), (cx + 14, py + 29)], fill=col, outline=(255, 255, 255, 160), width=1)
            cx += 18

        # Element count badge
        count_txt = f"{len(self.elements)}"
        draw.text((px + panel_w - 32, py + 15), count_txt, fill=(148, 163, 184, 230), font=font)

    # ── Public API ──────────────────────────────────────────────────────────

    def _stop_animation(self) -> None:
        """Cancel any in-flight live trace animation thread cleanly before mutating state."""
        t = self._anim_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            self._anim_cancel.set()
            t.join(timeout=1.0)
        self._anim_thread = None
        self._anim_cancel.clear()

    def _send_image_to_daemon(self, img: "Image.Image") -> bool:
        """Push an RGBA Pillow image to `t3-chan-draw` via fast double-buffered RAW BGRA (or PNG fallback)."""
        if self.dry_run:
            return True
        w, h = img.size
        if HAS_NUMPY:
            raw_bytes = _rgba_to_premul_bgra(img)
            self._raw_idx = 1 - self._raw_idx
            raw_path = self._raw_paths[self._raw_idx]
            with open(raw_path, "wb") as f:
                f.write(raw_bytes)
            if self._send_daemon(f"RAW {w} {h} {raw_path}"):
                return True
        tmp_path = self._frame_path + ".tmp"
        img.save(tmp_path, format="PNG", compress_level=1)
        os.replace(tmp_path, self._frame_path)
        return self._send_daemon(f"PNG {self._frame_path}")

    def _render_elements_image(self, elements: list[dict[str, Any]]) -> "Image.Image":
        if not HAS_PIL:
            raise RuntimeError("Pillow (PIL) is required for draw_scheme rendering")
        w, h = self.canvas_size
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")
        for el in elements:
            self._render_element(img, draw, el)
        if self.show_panel and elements and self.mode != "explain":
            self._render_edit_panel(draw)
        return img

    def render_trace_frame(
        self,
        active_elements: list[dict[str, Any]],
        progress: float,
        *,
        skin: str | ExplainSkin | None = None,
        base_image: "Image.Image | None" = None,
        frame_time: float = 0.0,
        show_tip: bool = True,
        save_path: str | None = None,
    ) -> "Image.Image":
        """Render a deterministic progressive-trace frame for `active_elements` at `progress` in [0, 1]."""
        if not HAS_PIL:
            raise RuntimeError("Pillow (PIL) is required for draw_scheme rendering")
        if base_image is not None:
            img = base_image.copy()
        else:
            w, h = self.canvas_size
            img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")
        skin_obj = (
            skin
            if isinstance(skin, ExplainSkin)
            else resolve_explain_skin(
                str(skin) if skin else self.skin_name,
                query_waifuland=not self.dry_run,
            )
        )
        all_strokes: list[tuple[_StrokePath, ExplainSkin]] = []
        for el in active_elements:
            el_skin = self._resolve_element_skin(el, override_skin=skin_obj)
            for st in self._safe_organic_strokes(el, el_skin):
                all_strokes.append((st, el_skin))

        if all_strokes:
            p = max(0.0, min(1.0, float(progress)))
            total_len = sum(max(8.0, s.total_len) for s, _ in all_strokes)
            budget = p * total_len
            acc = 0.0
            batch: list[tuple[_StrokePath, float, ExplainSkin, bool]] = []
            for st, st_skin in all_strokes:
                slen = max(8.0, st.total_len)
                if budget <= acc:
                    break
                if budget >= acc + slen or p >= 0.999:
                    batch.append((st, 1.0, st_skin, False))
                else:
                    frac = max(0.01, (budget - acc) / slen)
                    batch.append((st, frac, st_skin, show_tip))
                    break
                acc += slen
            self._render_organic_strokes_layered(draw, batch, img=img, frame_time=frame_time)

        if save_path:
            img.save(save_path, format="PNG")
        return img

    def render(self, save_path: str | None = None) -> "Image.Image":
        """Render the current scene to an RGBA Pillow Image."""
        img = self._render_elements_image(self.elements)
        self._last_image = img
        if save_path:
            img.save(save_path, format="PNG")
        return img

    def _push_to_overlay(self, save_path: str | None = None) -> dict[str, Any]:
        if not self.elements:
            self.visible = False
            self._user_hidden = False
            self._last_image = None
            if save_path and HAS_PIL:
                self.render(save_path=save_path)
            sent = self._send_daemon("CLEAR")
            return {
                "ok": True,
                "visible": False,
                "elements": 0,
                "mode": self.mode,
                "skin": self.skin_name,
                "panel": self.show_panel,
                "daemon_updated": sent,
                "saved": save_path,
            }

        self._sync_group_regions()
        img = self.render(save_path=save_path)
        self.visible = not self._user_hidden
        sent = self._send_image_to_daemon(img)
        return {
            "ok": True,
            "visible": self.visible,
            "user_hidden": self._user_hidden,
            "elements": len(self.elements),
            "width": img.size[0],
            "height": img.size[1],
            "style": self.style,
            "mode": self.mode,
            "skin": self.skin_name,
            "panel": self.show_panel,
            "daemon_updated": sent,
            "saved": save_path,
        }

    def _run_trace_animation(
        self,
        base_img: "Image.Image",
        active_elements: list[dict[str, Any]],
        skin_obj: ExplainSkin,
        duration_s: float,
        cancel_ev: threading.Event,
        save_path: str | None,
        ttl_ms: float | None,
    ) -> None:
        """Stream progressive stroke-tracing frames to `t3-chan-draw` at ~26 fps."""
        fps = max(12, min(40, int(skin_obj.default_fps)))
        frame_dt = 1.0 / fps
        t0 = time.monotonic()
        while not cancel_ev.is_set():
            elapsed = time.monotonic() - t0
            raw_t = min(1.0, elapsed / max(0.08, duration_s))
            # Smooth natural pen easing (gentle start & graceful finish)
            eased = raw_t * raw_t * (3.0 - 2.0 * raw_t) if raw_t < 1.0 else 1.0
            frame = self.render_trace_frame(
                active_elements,
                eased,
                skin=skin_obj,
                base_image=base_img,
                frame_time=elapsed,
                show_tip=(raw_t < 0.995),
            )
            if cancel_ev.is_set():
                return
            self._send_image_to_daemon(frame)
            if raw_t >= 1.0:
                self._last_image = frame
                if save_path:
                    try:
                        frame.save(save_path, format="PNG")
                    except OSError:
                        pass
                break
            sleep_for = frame_dt - (time.monotonic() - (t0 + elapsed))
            if sleep_for > 0.002:
                cancel_ev.wait(sleep_for)
        if not cancel_ev.is_set() and ttl_ms is not None and ttl_ms > 0:
            self._arm_ttl(ttl_ms)

    def draw_scheme(
        self,
        elements: list[dict[str, Any]] | None = None,
        *,
        clear: bool = False,
        style: str | None = None,
        panel: bool | None = None,
        coord_space: str | None = None,
        ttl_ms: float | None = None,
        save_path: str | None = None,
        mode: str = "normal",
        explain_mode: bool = False,
        skin: str | None = None,
        animate: bool = False,
        duration_ms: float | None = None,
        blocking: bool = True,
        persona_name: str | None = None,
        avatar_model: str | None = None,
    ) -> dict[str, Any]:
        """Add or replace Excalidraw-style or Explanation Mode elements on the overlay."""
        self._stop_animation()
        with self._lock:
            self._snapshot_undo()
            is_explain = bool(explain_mode) or str(mode or "normal").lower().strip() == "explain"
            if clear:
                self.elements.clear()
                if self._user_hidden:
                    self._user_hidden = False
                    self._send_daemon("SHOW")
            if style is not None:
                self.style = "excalidraw" if str(style).lower() in ("excalidraw", "rough", "sketch") else "clean"

            prev_elements = list(self.elements)
            resolved_skin: ExplainSkin | None = None

            if is_explain:
                self.mode = "explain"
                self.show_panel = False
                skin_req = skin if skin is not None else self.skin_name
                resolved_skin = resolve_explain_skin(
                    skin_req,
                    persona_name=persona_name,
                    avatar_model=avatar_model,
                    query_waifuland=not self.dry_run,
                )
                self.skin_name = resolved_skin.name
                incoming = sanitize_explain_elements(elements)
            else:
                self.mode = "normal"
                if panel is not None:
                    self.show_panel = bool(panel)
                incoming = list(elements) if elements else []

            added_elements: list[dict[str, Any]] = []
            if incoming:
                for raw in incoming:
                    el = dict(raw)
                    if coord_space and "coord_space" not in el:
                        el["coord_space"] = coord_space
                    if "id" not in el:
                        el["id"] = f"el-{self._next_id}"
                        self._next_id += 1
                    if "group" in el and el["group"] is not None:
                        el["group"] = str(el["group"])
                    if is_explain:
                        el["_explain"] = True
                        if resolved_skin is not None:
                            el["_skin"] = resolved_skin.name
                    self.elements.append(el)
                    added_elements.append(el)

            want_animate = (
                bool(animate)
                and is_explain
                and bool(added_elements)
                and not self.dry_run
                and not self._user_hidden
                and HAS_PIL
            )
            if want_animate and resolved_skin is not None:
                self._sync_group_regions()
                # Pre-render static background once, then animate only the new strokes!
                base_img = self._render_elements_image(prev_elements)
                if duration_ms is not None and duration_ms > 0:
                    dur_s = max(0.25, min(6.0, float(duration_ms) / 1000.0))
                else:
                    total_px = sum(
                        s.total_len
                        for el in added_elements
                        for s in self._safe_organic_strokes(el, resolved_skin)
                    )
                    dur_s = max(0.50, min(2.4, total_px / max(240.0, resolved_skin.pixels_per_sec)))
                self.visible = True
                self._cancel_ttl()
                cancel_ev = threading.Event()
                self._anim_cancel = cancel_ev
                if blocking:
                    self._run_trace_animation(
                        base_img,
                        added_elements,
                        resolved_skin,
                        dur_s,
                        cancel_ev,
                        save_path,
                        ttl_ms,
                    )
                else:
                    t = threading.Thread(
                        target=self._run_trace_animation,
                        args=(base_img, added_elements, resolved_skin, dur_s, cancel_ev, save_path, ttl_ms),
                        daemon=True,
                    )
                    self._anim_thread = t
                    t.start()
                return {
                    "ok": True,
                    "visible": True,
                    "elements": len(self.elements),
                    "width": self.canvas_size[0],
                    "height": self.canvas_size[1],
                    "style": self.style,
                    "mode": self.mode,
                    "skin": resolved_skin.name,
                    "animated": True,
                    "duration_ms": int(round(dur_s * 1000)),
                    "panel": self.show_panel,
                    "daemon_updated": True,
                    "saved": save_path,
                }

            if not self._user_hidden:
                self._arm_ttl(ttl_ms)
            return self._push_to_overlay(save_path=save_path)

    def remove(self, element_id: str, *, save_path: str | None = None) -> dict[str, Any]:
        self._stop_animation()
        with self._lock:
            self._snapshot_undo()
            before = len(self.elements)
            self.elements = [e for e in self.elements if str(e.get("id")) != str(element_id)]
            res = self._push_to_overlay(save_path=save_path)
            res["removed"] = before - len(self.elements)
            return res

    def remove_group(self, group: str | list[str] | tuple[str, ...] | set[str], *, save_path: str | None = None) -> dict[str, Any]:
        """Remove all elements belonging to the given group name (or collection of group names)."""
        if isinstance(group, str):
            targets = {group}
        else:
            targets = {str(g) for g in group if g is not None and str(g)}
        self._stop_animation()
        with self._lock:
            self._snapshot_undo()
            before = len(self.elements)
            self.elements = [e for e in self.elements if str(e.get("group", "")) not in targets]
            res = self._push_to_overlay(save_path=save_path)
            res["removed"] = before - len(self.elements)
            return res

    def undo(self) -> dict[str, Any]:
        self._stop_animation()
        with self._lock:
            if not self._undo_stack:
                return {"ok": True, "undone": False, "elements": len(self.elements)}
            self._redo_stack.append([dict(e) for e in self.elements])
            self.elements = self._undo_stack.pop()
            res = self._push_to_overlay()
            res["undone"] = True
            return res

    def redo(self) -> dict[str, Any]:
        self._stop_animation()
        with self._lock:
            if not self._redo_stack:
                return {"ok": True, "redone": False, "elements": len(self.elements)}
            self._undo_stack.append([dict(e) for e in self.elements])
            self.elements = self._redo_stack.pop()
            res = self._push_to_overlay()
            res["redone"] = True
            return res

    def clear(self, *, from_overlay: bool = False) -> dict[str, Any]:
        self._stop_animation()
        with self._lock:
            self._cancel_ttl()
            self._user_hidden = False
            if self.elements:
                self._snapshot_undo()
            self.elements.clear()
            if from_overlay:
                self.visible = False
                self._last_image = None
                return {
                    "ok": True,
                    "visible": False,
                    "elements": 0,
                    "mode": self.mode,
                    "skin": self.skin_name,
                    "panel": self.show_panel,
                    "daemon_updated": True,
                }
            return self._push_to_overlay()

    def hide(self, *, from_overlay: bool = False, keep_pill: bool = False) -> dict[str, Any]:
        self._stop_animation()
        with self._lock:
            self._cancel_ttl()
            self.visible = False
            if from_overlay:
                self._user_hidden = True
                return {
                    "ok": True,
                    "visible": False,
                    "user_hidden": True,
                    "elements": len(self.elements),
                    "daemon_updated": True,
                }
            if keep_pill:
                self._user_hidden = True
                sent = self._send_daemon("HIDE_PILL")
            else:
                self._user_hidden = False
                sent = self._send_daemon("HIDE")
            return {
                "ok": True,
                "visible": False,
                "user_hidden": self._user_hidden,
                "elements": len(self.elements),
                "daemon_updated": sent,
            }

    def show(self, *, from_overlay: bool = False) -> dict[str, Any]:
        self._stop_animation()
        with self._lock:
            self._user_hidden = False
            if from_overlay:
                self.visible = bool(self.elements)
                return {
                    "ok": True,
                    "visible": self.visible,
                    "user_hidden": False,
                    "elements": len(self.elements),
                    "daemon_updated": True,
                }
            self._send_daemon("SHOW")
            return self._push_to_overlay()

    def close(self) -> None:
        self._stop_animation()
        self._cancel_ttl()
        for p in (self._frame_path, *self._raw_paths):
            try:
                if os.path.exists(p):
                    os.unlink(p)
            except OSError:
                pass
