"""Fast screen capture, downscaling, perceptual frame-diffing, and optional grid overlay.

Automatically picks the lowest-latency capture backend for the active desktop:
  1. niri (`niri msg action screenshot-screen --path ... --write-to-disk true --show-pointer true`)
  2. grim (Hyprland / Sway / wlroots Wayland)
  3. spectacle (KDE Plasma)
  4. scrot / ffmpeg x11grab (X11)
"""
from __future__ import annotations

import base64
import io
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass

try:
    from PIL import Image, ImageDraw
    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    HAS_PIL = False


@dataclass
class Frame:
    width: int
    height: int
    orig_width: int
    orig_height: int
    jpeg_bytes: bytes
    dhash: int
    capture_ms: float
    backend: str

    def to_base64(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")


def compute_dhash(img: "Image.Image", hash_size: int = 8) -> int:
    """Compute a fast 64-bit difference hash for change detection (<1ms)."""
    small = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = small.tobytes()
    bits = 0
    for row in range(hash_size):
        offset = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def draw_norm1000_grid(img: "Image.Image", step: int = 100, in_place: bool = False) -> "Image.Image":
    """Draw a subtle 0..1000 normalized coordinate grid to boost VLM click precision."""
    out = img if in_place else img.copy()
    draw = ImageDraw.Draw(out, "RGBA")
    w, h = out.size
    for v in range(step, 1000, step):
        x = int(round((v / 1000.0) * w))
        y = int(round((v / 1000.0) * h))
        draw.line([(x, 0), (x, h)], fill=(255, 80, 140, 75), width=1)
        draw.line([(0, y), (w, y)], fill=(255, 80, 140, 75), width=1)
        draw.text((x + 3, 4), str(v), fill=(255, 220, 235, 200))
        draw.text((4, y + 3), str(v), fill=(255, 220, 235, 200))
    return out


def _detect_backend() -> str:
    desk = (os.environ.get("XDG_CURRENT_DESKTOP", "") + " " + os.environ.get("XDG_SESSION_DESKTOP", "")).lower()
    if (os.environ.get("NIRI_SOCKET") or "niri" in desk) and shutil.which("niri"):
        return "niri"
    if shutil.which("grim"):
        return "grim"
    if shutil.which("spectacle"):
        return "spectacle"
    if shutil.which("scrot"):
        return "scrot"
    if os.environ.get("DISPLAY") and shutil.which("ffmpeg"):
        return "ffmpeg"
    if shutil.which("niri"):
        return "niri"
    return "none"


def _wait_for_nonempty(path: str, timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if os.path.exists(path) and os.path.getsize(path) > 64:
                return True
        except OSError:
            pass
        time.sleep(0.001)
    return False


def capture_raw_png(path: str, show_pointer: bool = True, backend: str = "auto") -> str:
    chosen = _detect_backend() if backend == "auto" else backend
    if chosen == "niri":
        cmd = [
            "niri", "msg", "action", "screenshot-screen",
            "--path", path,
            "--write-to-disk", "true",
            "--show-pointer", "true" if show_pointer else "false",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        if res.returncode != 0 or not _wait_for_nonempty(path, timeout=1.5):
            raise RuntimeError(f"niri screenshot failed: {res.stderr.strip() or 'no output file'}")
        return "niri"
    if chosen == "grim":
        cmd = ["grim"]
        if show_pointer:
            cmd.append("-c")
        cmd.append(path)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        if res.returncode != 0 or not _wait_for_nonempty(path, timeout=1.0):
            raise RuntimeError(f"grim screenshot failed: {res.stderr.strip()}")
        return "grim"
    if chosen == "spectacle":
        cmd = ["spectacle", "-b", "-n", "-f", "-o", path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=4.0, check=False)
        if res.returncode != 0 or not _wait_for_nonempty(path, timeout=1.5):
            raise RuntimeError(f"spectacle screenshot failed: {res.stderr.strip()}")
        return "spectacle"
    if chosen == "scrot":
        cmd = ["scrot", "-o", path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0, check=False)
        if res.returncode != 0 or not _wait_for_nonempty(path, timeout=1.0):
            raise RuntimeError(f"scrot screenshot failed: {res.stderr.strip()}")
        return "scrot"
    if chosen == "ffmpeg":
        disp = os.environ.get("DISPLAY", ":0")
        cmd = ["ffmpeg", "-y", "-f", "x11grab", "-i", disp, "-frames:v", "1", path]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=4.0, check=False)
        if res.returncode != 0 or not _wait_for_nonempty(path, timeout=1.0):
            raise RuntimeError(f"ffmpeg x11grab failed: {res.stderr.strip()}")
        return "ffmpeg"
    raise RuntimeError("No supported screenshot backend found (install grim, niri, spectacle, scrot, or ffmpeg)")


def capture_frame(
    max_width: int = 1280,
    jpeg_quality: int = 72,
    show_pointer: bool = True,
    draw_grid: bool = False,
    backend: str = "auto",
    save_path: str | None = None,
) -> Frame:
    """Capture the focused screen, scale & encode as compact JPEG, and compute dHash."""
    if not HAS_PIL:
        raise RuntimeError("Pillow (PIL) is required for screen capture processing")
    t0 = time.perf_counter()
    rt = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    fd, tmp_png = tempfile.mkstemp(prefix="t3chan-cap-", suffix=".png", dir=rt)
    os.close(fd)
    try:
        used_backend = capture_raw_png(tmp_png, show_pointer=show_pointer, backend=backend)
        with Image.open(tmp_png) as raw_img:
            img = raw_img.convert("RGB")
            orig_w, orig_h = img.size
            if max_width > 0 and orig_w > max_width:
                scale = max_width / float(orig_w)
                new_h = max(1, int(round(orig_h * scale)))
                img = img.resize((max_width, new_h), Image.Resampling.BILINEAR)
            dhash = compute_dhash(img)
            if draw_grid:
                img = draw_norm1000_grid(img, in_place=True)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=jpeg_quality, subsampling=2, optimize=False)
            jpeg_bytes = buf.getvalue()
            if save_path:
                with open(save_path, "wb") as f:
                    f.write(jpeg_bytes)
            w, h = img.size
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass
    capture_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return Frame(
        width=w,
        height=h,
        orig_width=orig_w,
        orig_height=orig_h,
        jpeg_bytes=jpeg_bytes,
        dhash=dhash,
        capture_ms=capture_ms,
        backend=used_backend,
    )
