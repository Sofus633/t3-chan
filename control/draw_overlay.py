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
from typing import Any

from .display import DesktopGeometry, detect_geometry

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

# Excalidraw-inspired high-contrast color palette (RGBA)
PALETTE: dict[str, tuple[int, int, int, int]] = {
    "red": (239, 68, 68, 245),
    "rose": (244, 63, 94, 245),
    "pink": (244, 114, 182, 245),
    "orange": (249, 115, 22, 245),
    "amber": (245, 158, 11, 245),
    "yellow": (250, 204, 21, 245),
    "lime": (132, 204, 22, 245),
    "green": (34, 197, 94, 245),
    "teal": (20, 184, 166, 245),
    "cyan": (6, 182, 212, 245),
    "sky": (56, 189, 248, 245),
    "blue": (59, 130, 246, 245),
    "indigo": (99, 102, 241, 245),
    "purple": (168, 85, 247, 245),
    "violet": (139, 92, 246, 245),
    "white": (248, 250, 252, 245),
    "black": (15, 23, 42, 245),
    "gray": (148, 163, 184, 240),
    "slate": (100, 116, 139, 240),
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
        self.show_panel: bool = False
        self.visible: bool = False
        self._next_id: int = 1
        self._lock = threading.RLock()
        self._ttl_timer: threading.Timer | None = None
        self._rt_dir = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        self._frame_path = os.path.join(self._rt_dir, f"t3chan-draw-{os.getpid()}.png")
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
    ) -> None:
        x1, y1 = p1
        x2, y2 = p2
        dist = math.hypot(x2 - x1, y2 - y1)
        if dist < 0.5:
            return

        if dashed:
            dash_len = max(8.0, width * 3.2)
            gap_len = max(5.0, width * 2.0)
            ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
            pos = 0.0
            while pos < dist:
                end = min(dist, pos + dash_len)
                draw.line(
                    [(x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)],
                    fill=color,
                    width=width,
                )
                pos += dash_len + gap_len
            return

        if not rough:
            draw.line([(x1, y1), (x2, y2)], fill=color, width=width)
            return

        # Excalidraw-style hand-drawn double-pass jittered polyline
        r = rng or _deterministic_rng((round(x1), round(y1), round(x2), round(y2)))
        steps = max(4, min(28, int(dist / 26.0)))
        jitter = max(1.0, min(3.2, width * 0.55))
        for pass_idx in range(2):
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
    ) -> None:
        size = head_size if head_size is not None else max(12.0, width * 4.2)
        tx, ty = tip
        spread = math.radians(28)
        lx = tx - size * math.cos(angle - spread)
        ly = ty - size * math.sin(angle - spread)
        rx = tx - size * math.cos(angle + spread)
        ry = ty - size * math.sin(angle + spread)

        if head_style == "open":
            draw.line([(lx, ly), (tx, ty), (rx, ry)], fill=color, width=max(2, width))
        elif head_style == "dot":
            r = size * 0.42
            draw.ellipse([(tx - r, ty - r), (tx + r, ty + r)], fill=color)
        elif head_style == "bar":
            px = -math.sin(angle) * size * 0.55
            py = math.cos(angle) * size * 0.55
            draw.line([(tx - px, ty - py), (tx + px, ty + py)], fill=color, width=max(2, width))
        elif head_style == "diamond":
            bx = tx - size * 1.45 * math.cos(angle)
            by = ty - size * 1.45 * math.sin(angle)
            mx = (tx + bx) * 0.5
            my = (ty + by) * 0.5
            px = -math.sin(angle) * size * 0.42
            py = math.cos(angle) * size * 0.42
            draw.polygon([(tx, ty), (mx + px, my + py), (bx, by), (mx - px, my - py)], fill=color)
        else:  # "filled"
            back_x = tx - size * 0.78 * math.cos(angle)
            back_y = ty - size * 0.78 * math.sin(angle)
            draw.polygon([(tx, ty), (lx, ly), (back_x, back_y), (rx, ry)], fill=color)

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

    def _render_element(self, img: "Image.Image", draw: "ImageDraw.ImageDraw", el: dict[str, Any]) -> None:
        kind = str(el.get("type", "line")).lower().strip()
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
        label = str(el.get("label", "") or "")
        font_size = int(el.get("font_size", 18))
        rng = _deterministic_rng(el)

        if kind == "line":
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            self._draw_segment(draw, p1, p2, color, width, dashed=dashed, rough=rough, rng=rng)
            if label:
                self._draw_pill_label(draw, (p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2 - 22, label, color, font_size, center=True)
            return

        if kind in ("polyline", "freehand"):
            raw_pts = el.get("points") or []
            pts = [self._to_px(float(p[0]), float(p[1]), cs) for p in raw_pts if len(p) >= 2]
            if len(pts) >= 2:
                for i in range(len(pts) - 1):
                    self._draw_segment(draw, pts[i], pts[i + 1], color, width, dashed=dashed, rough=rough, rng=rng)
                if el.get("closed") and len(pts) >= 3:
                    self._draw_segment(draw, pts[-1], pts[0], color, width, dashed=dashed, rough=rough, rng=rng)
                if label:
                    self._draw_pill_label(draw, pts[0][0], pts[0][1] - 28, label, color, font_size, center=True)
            return

        if kind in ("arrow", "double_arrow", "callout"):
            p1 = self._to_px(float(el["x1"]), float(el["y1"]), cs)
            p2 = self._to_px(float(el["x2"]), float(el["y2"]), cs)
            angle = math.atan2(p2[1] - p1[1], p2[0] - p1[0])
            self._draw_segment(draw, p1, p2, color, width, dashed=dashed, rough=rough, rng=rng)
            self._draw_arrowhead(draw, p2, angle, color, width, head_style=head_style)
            if kind == "double_arrow":
                self._draw_arrowhead(draw, p1, angle + math.pi, color, width, head_style=head_style)
            if kind == "callout":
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
            for i in range(len(pts) - 1):
                self._draw_segment(draw, pts[i], pts[i + 1], color, width, dashed=dashed, rough=False)
            if rough:
                pts2 = [(px + rng.uniform(-1.2, 1.2), py + rng.uniform(-1.2, 1.2)) for px, py in pts]
                draw.line(pts2, fill=(color[0], color[1], color[2], int(color[3] * 0.65)), width=max(1, width - 1))
            angle = math.atan2(p2[1] - pts[-2][1], p2[0] - pts[-2][0])
            self._draw_arrowhead(draw, p2, angle, color, width, head_style=head_style)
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
                self._draw_segment(draw, pts[i], pts[i + 1], color, width, dashed=dashed, rough=rough, rng=rng)
            angle = math.atan2(pts[-1][1] - pts[-2][1], pts[-1][0] - pts[-2][0])
            self._draw_arrowhead(draw, p2, angle, color, width, head_style=head_style)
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
            fill_spec = el.get("fill")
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
                        self._draw_segment(draw, corners[i], corners[(i + 1) % 4], outline_col, width, rough=True, rng=rng)
                elif dashed:
                    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
                    for i in range(4):
                        self._draw_segment(draw, corners[i], corners[(i + 1) % 4], outline_col, width, dashed=True)
                else:
                    draw.rounded_rectangle([(x1, y1), (x2, y2)], radius=radius, outline=outline_col, width=width)
            if label:
                self._draw_pill_label(draw, x1, max(4.0, y1 - 36), label, color, font_size, center=False)
            return

        if kind in ("ellipse", "circle"):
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
            fill_spec = el.get("fill")
            fill_col = parse_color(fill_spec, default="blue", opacity=float(el.get("fill_opacity", 0.20))) if fill_spec else None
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
            draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=color, width=max(2, width))
            draw.ellipse([(cx - r * 0.35, cy - r * 0.35), (cx + r * 0.35, cy + r * 0.35)], fill=color)
            ext = r * 1.45
            draw.line([(cx - ext, cy), (cx + ext, cy)], fill=color, width=max(2, width - 1))
            draw.line([(cx, cy - ext), (cx, cy + ext)], fill=color, width=max(2, width - 1))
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

    def render(self, save_path: str | None = None) -> "Image.Image":
        """Render the current scene to an RGBA Pillow Image."""
        if not HAS_PIL:
            raise RuntimeError("Pillow (PIL) is required for draw_scheme rendering")
        w, h = self.canvas_size
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")
        for el in self.elements:
            self._render_element(img, draw, el)
        if self.show_panel and self.elements:
            self._render_edit_panel(draw)
        self._last_image = img
        if save_path:
            img.save(save_path, format="PNG")
        return img

    def _push_to_overlay(self, save_path: str | None = None) -> dict[str, Any]:
        if not self.elements:
            self.visible = False
            self._last_image = None
            sent = self._send_daemon("CLEAR")
            return {"ok": True, "visible": False, "elements": 0, "daemon_updated": sent}

        img = self.render(save_path=save_path)
        self.visible = True
        sent = True
        if not self.dry_run:
            tmp_path = self._frame_path + ".tmp"
            img.save(tmp_path, format="PNG", compress_level=1)
            os.replace(tmp_path, self._frame_path)
            sent = self._send_daemon(f"PNG {self._frame_path}")
        return {
            "ok": True,
            "visible": True,
            "elements": len(self.elements),
            "width": img.size[0],
            "height": img.size[1],
            "style": self.style,
            "panel": self.show_panel,
            "daemon_updated": sent,
            "saved": save_path,
        }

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
    ) -> dict[str, Any]:
        """Add or replace Excalidraw-style elements on the screen overlay."""
        with self._lock:
            self._snapshot_undo()
            if clear:
                self.elements.clear()
            if style is not None:
                self.style = "excalidraw" if str(style).lower() in ("excalidraw", "rough", "sketch") else "clean"
            if panel is not None:
                self.show_panel = bool(panel)
            if elements:
                for raw in elements:
                    el = dict(raw)
                    if coord_space and "coord_space" not in el:
                        el["coord_space"] = coord_space
                    if "id" not in el:
                        el["id"] = f"el-{self._next_id}"
                        self._next_id += 1
                    self.elements.append(el)
            self._arm_ttl(ttl_ms)
            return self._push_to_overlay(save_path=save_path)

    def remove(self, element_id: str) -> dict[str, Any]:
        with self._lock:
            self._snapshot_undo()
            self.elements = [e for e in self.elements if str(e.get("id")) != str(element_id)]
            return self._push_to_overlay()

    def undo(self) -> dict[str, Any]:
        with self._lock:
            if not self._undo_stack:
                return {"ok": True, "undone": False, "elements": len(self.elements)}
            self._redo_stack.append([dict(e) for e in self.elements])
            self.elements = self._undo_stack.pop()
            res = self._push_to_overlay()
            res["undone"] = True
            return res

    def redo(self) -> dict[str, Any]:
        with self._lock:
            if not self._redo_stack:
                return {"ok": True, "redone": False, "elements": len(self.elements)}
            self._undo_stack.append([dict(e) for e in self.elements])
            self.elements = self._redo_stack.pop()
            res = self._push_to_overlay()
            res["redone"] = True
            return res

    def clear(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_ttl()
            if self.elements:
                self._snapshot_undo()
            self.elements.clear()
            return self._push_to_overlay()

    def hide(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_ttl()
            self.visible = False
            sent = self._send_daemon("HIDE")
            return {"ok": True, "visible": False, "elements": len(self.elements), "daemon_updated": sent}

    def show(self) -> dict[str, Any]:
        with self._lock:
            return self._push_to_overlay()

    def close(self) -> None:
        self._cancel_ttl()
        try:
            if os.path.exists(self._frame_path):
                os.unlink(self._frame_path)
        except OSError:
            pass
