"""Fast screen capture, downscaling, perceptual frame-diffing, and live frame streaming.

Automatically picks the lowest-latency capture backend for the active desktop:
  1. niri (`niri msg action screenshot-screen --path ... --write-to-disk true --show-pointer true`)
  2. grim (Hyprland / Sway / wlroots Wayland)
  3. spectacle (KDE Plasma)
  4. scrot / ffmpeg x11grab (X11)

Defaults (`1024px` max width, JPEG quality `75`, `BOX` area-average downscale) were chosen
by benchmarking width/quality/filter trade-offs for VLM speed vs. UI text accuracy.
"""
from __future__ import annotations

import base64
import collections
import io
import math
import os
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass

try:
    from PIL import Image, ImageDraw
    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    HAS_PIL = False

DEFAULT_MAX_WIDTH = int(os.environ.get("T3_CHAN_CAPTURE_WIDTH", "1024"))
DEFAULT_JPEG_QUALITY = int(os.environ.get("T3_CHAN_CAPTURE_QUALITY", "75"))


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
    timestamp: float = 0.0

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
    max_width: int = DEFAULT_MAX_WIDTH,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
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
            img = raw_img.convert("RGB") if raw_img.mode != "RGB" else raw_img.copy()
            orig_w, orig_h = img.size
            if max_width > 0 and orig_w > max_width:
                scale = max_width / float(orig_w)
                new_h = max(1, int(round(orig_h * scale)))
                img = img.resize((max_width, new_h), Image.Resampling.BOX)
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
        timestamp=time.monotonic(),
    )


class ScreenStream:
    """Continuous background screen frame ring-buffer for streaming/video vision backends.

    Maintains a rolling buffer of recent timestamped JPEG frames in the background so
    the Pilot loop can read the latest frame(s) in <0.1ms without blocking on capture,
    and can feed multi-frame temporal context (or an encoded short video clip) to
    video-capable vision models.
    """

    def __init__(
        self,
        fps: float = 2.0,
        buffer_size: int = 8,
        max_width: int = DEFAULT_MAX_WIDTH,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
        draw_grid: bool = False,
        backend: str = "auto",
        capture_fn=None,
    ):
        self.fps = max(0.25, min(15.0, float(fps)))
        self.buffer_size = max(2, int(buffer_size))
        self.max_width = max_width
        self.jpeg_quality = jpeg_quality
        self.draw_grid = draw_grid
        self.backend = backend
        self._capture_fn = capture_fn or capture_frame
        self._frames: collections.deque[Frame] = collections.deque(maxlen=self.buffer_size)
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str = ""

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="t3-chan-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        period = 1.0 / self.fps
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                frame = self._capture_fn(
                    max_width=self.max_width,
                    jpeg_quality=self.jpeg_quality,
                    draw_grid=self.draw_grid,
                    backend=self.backend,
                )
                with self._lock:
                    self._frames.append(frame)
                self._ready.set()
                self.last_error = ""
            except Exception as e:
                self.last_error = str(e)
            rem = period - (time.monotonic() - t0)
            if rem > 0:
                self._stop.wait(rem)

    def push_frame(self, frame: Frame) -> None:
        """Inject a frame directly (useful for testing or external pipe producers)."""
        with self._lock:
            self._frames.append(frame)
        self._ready.set()

    def latest(self, wait_timeout: float = 2.0) -> Frame | None:
        """Return the newest buffered frame (<0.1ms once stream is warm)."""
        if not self._ready.is_set() and wait_timeout > 0:
            self._ready.wait(timeout=wait_timeout)
        with self._lock:
            return self._frames[-1] if self._frames else None

    def recent_keyframes(self, max_frames: int = 3, min_hamming: int = 2) -> list[Frame]:
        """Return up to `max_frames` temporally ordered distinct frames (oldest -> newest)."""
        with self._lock:
            snap = list(self._frames)
        if not snap:
            return []
        selected: list[Frame] = [snap[-1]]
        for fr in reversed(snap[:-1]):
            if len(selected) >= max_frames:
                break
            if hamming_distance(fr.dhash, selected[-1].dhash) >= min_hamming:
                selected.append(fr)
        selected.reverse()
        return selected

    def encode_mp4_clip(self, frames: list[Frame] | None = None, fps: float = 2.0) -> bytes | None:
        """Encode recent JPEG frames into a compact MP4 clip via ffmpeg for video VLMs."""
        if not shutil.which("ffmpeg"):
            return None
        use_frames = frames if frames is not None else self.recent_keyframes(max_frames=6, min_hamming=1)
        if not use_frames:
            return None
        with tempfile.TemporaryDirectory(prefix="t3chan-clip-", dir=os.environ.get("XDG_RUNTIME_DIR", "/tmp")) as td:
            for idx, fr in enumerate(use_frames):
                with open(os.path.join(td, f"f_{idx:03d}.jpg"), "wb") as f:
                    f.write(fr.jpeg_bytes)
            out_mp4 = os.path.join(td, "clip.mp4")
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-framerate", str(max(1.0, fps)),
                "-i", os.path.join(td, "f_%03d.jpg"),
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                out_mp4,
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=6.0, check=False)
            if res.returncode != 0 or not os.path.isfile(out_mp4):
                return None
            with open(out_mp4, "rb") as f:
                return f.read()


def benchmark_capture_configs(
    widths: tuple[int, ...] = (640, 800, 1024, 1280, 1920),
    qualities: tuple[int, ...] = (65, 75, 85),
    runs: int = 3,
    backend: str = "auto",
) -> dict:
    """Benchmark capture width/quality trade-offs (latency, payload KB, PSNR) on the live screen."""
    if not HAS_PIL:
        raise RuntimeError("Pillow (PIL) is required for capture benchmarking")
    rt = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    fd, tmp_png = tempfile.mkstemp(prefix="t3chan-bench-", suffix=".png", dir=rt)
    os.close(fd)
    try:
        raw_times = []
        used = "none"
        for _ in range(max(1, runs)):
            t0 = time.perf_counter()
            used = capture_raw_png(tmp_png, show_pointer=True, backend=backend)
            raw_times.append((time.perf_counter() - t0) * 1000.0)

        with Image.open(tmp_png) as raw:
            orig_rgb = raw.convert("RGB")
        orig_w, orig_h = orig_rgb.size
        ref_hash = compute_dhash(orig_rgb)

        def _psnr(a: "Image.Image", b: "Image.Image") -> float:
            b_cmp = b.resize(a.size, Image.Resampling.BILINEAR) if b.size != a.size else b
            pa, pb = a.tobytes(), b_cmp.tobytes()
            step = 12
            mse = sum((pa[i] - pb[i]) ** 2 for i in range(0, len(pa), step)) / max(1, len(pa) // step)
            return 99.9 if mse == 0 else round(20.0 * math.log10(255.0 / math.sqrt(mse)), 2)

        results = []
        for w in widths:
            for q in qualities:
                proc_times = []
                out_bytes = b""
                for _ in range(max(1, runs)):
                    t0 = time.perf_counter()
                    with Image.open(tmp_png) as im:
                        img = im.convert("RGB") if im.mode != "RGB" else im.copy()
                        if w > 0 and orig_w > w:
                            nh = max(1, int(round(orig_h * (w / float(orig_w)))))
                            img = img.resize((w, nh), Image.Resampling.BOX)
                        compute_dhash(img)
                        buf = io.BytesIO()
                        img.save(buf, format="JPEG", quality=q, subsampling=2, optimize=False)
                        out_bytes = buf.getvalue()
                    proc_times.append((time.perf_counter() - t0) * 1000.0)
                dec = Image.open(io.BytesIO(out_bytes)).convert("RGB")
                results.append({
                    "max_width": w,
                    "quality": q,
                    "proc_median_ms": round(statistics.median(proc_times), 2),
                    "total_est_ms": round(statistics.median(raw_times) + statistics.median(proc_times), 2),
                    "size_kb": round(len(out_bytes) / 1024.0, 1),
                    "psnr_db": _psnr(orig_rgb, dec),
                    "dhash_diff": hamming_distance(ref_hash, compute_dhash(dec)),
                })

        return {
            "ok": True,
            "scope": "capture_and_encode_only",
            "note": "Measures screen capture, downscale, and JPEG encode only; excludes VLM inference latency.",
            "backend": used,
            "orig_size": [orig_w, orig_h],
            "raw_capture_median_ms": round(statistics.median(raw_times), 2),
            "default_config": {"max_width": DEFAULT_MAX_WIDTH, "quality": DEFAULT_JPEG_QUALITY},
            "results": results,
        }
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass
