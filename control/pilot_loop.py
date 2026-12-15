"""Real-time Pilot Observe -> Plan -> Act desktop control loop.

Features:
- Sub-second observe/act cycles with batched micro-actions (click + type + enter + draw in one turn)
- Local-first, external-capable vision backends:
    * `local` / `http`: persistent keep-alive HTTP client for local servers (llama-server,
      Ollama, vLLM, LM Studio) or any external chat-completions vision endpoint
    * `ollama`: native Ollama `/api/chat` with raw base64 images & `keep_alive`
    * `stream`: continuous background frame ring-buffer feeding multi-frame temporal sequences
      or short MP4 clips to video-capable vision models (eliminates per-step capture stall)
    * `t3`: global T3 Code CLI bridge with warm thread reuse (`t3 thread start` -> `send`)
- Perceptual dHash frame-diffing so unchanged frames are flagged to avoid wasted steps
- Instant physical human-takeover abort & hard step/rate-limit guardrails
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field

from .daemon import ControlClient, DEFAULT_SOCK, _notify_bubble
from .display import get_focused_window_info
from .input_engine import AbortedByUser, InputEngine
from .takeover import TakeoverMonitor
from .vision import (
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_WIDTH,
    Frame,
    ScreenStream,
    capture_frame,
    hamming_distance,
)

SYSTEM_PROMPT = """You are t3-chan Pilot, an ultra-low-latency desktop control agent on Linux.
You see the user's focused monitor (coordinates normalized to 0..1000 on both X and Y axes;
0,0 is top-left and 1000,1000 is bottom-right).

Return ONLY a single compact JSON object matching this exact schema:
{
  "thought": "brief 1-sentence observation",
  "say": "optional short spoken update (<12 words) or empty string",
  "done": false,
  "actions": [
    {"op": "click", "x": 500, "y": 320, "coord_space": "norm1000"},
    {"op": "type", "text": "hello"},
    {"op": "key", "combo": "enter"}
  ]
}

Supported ops:
- move: {"op":"move","x":500,"y":500,"coord_space":"norm1000","smooth":false}
- click / double_click / right_click: {"op":"click","x":500,"y":300,"coord_space":"norm1000"}
- drag: {"op":"drag","x1":100,"y1":100,"x2":400,"y2":400,"coord_space":"norm1000"}
- scroll: {"op":"scroll","dy":-3,"x":500,"y":500,"coord_space":"norm1000"}
- type: {"op":"type","text":"..."}
- key: {"op":"key","combo":"ctrl+l"}
- wait: {"op":"wait","ms":200}
- draw: {"op":"draw","style":"excalidraw","panel":true,"ttl_ms":5000,"elements":[{"type":"curved_arrow","x1":300,"y1":200,"x2":500,"y2":320,"color":"rose","label":"Click here"}]}
  (element types: line, polyline, arrow, double_arrow, curved_arrow, elbow_arrow, callout, rect, ellipse, highlight, target, badge, text, image)
- draw_clear: {"op":"draw_clear"}

Batch obvious consecutive micro-actions (e.g., click input box -> type -> enter) in ONE response for minimal latency.
Set "done": true with "actions": [] as soon as the user's goal is achieved or cannot be completed safely.
Never perform destructive system actions (formatting disks, deleting files, sending money) without explicit instruction.
"""

# Common local vision inference servers checked automatically (local-first discovery)
LOCAL_VISION_CANDIDATES: tuple[tuple[str, str, int, str], ...] = (
    ("ollama", "127.0.0.1", 11434, "http://127.0.0.1:11434/api/chat"),
    ("http", "127.0.0.1", 8080, "http://127.0.0.1:8080/v1/chat/completions"),
    ("http", "127.0.0.1", 8000, "http://127.0.0.1:8000/v1/chat/completions"),
    ("http", "127.0.0.1", 1234, "http://127.0.0.1:1234/v1/chat/completions"),
)


def extract_json_object(raw: str) -> dict:
    """Robustly extract a JSON object from model output (with or without code fences)."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from vision planner")
    return data


class _KeepAliveJsonClient:
    """Persistent HTTP/HTTPS keep-alive JSON client (eliminates per-step TCP/TLS handshake)."""

    def __init__(self, url: str, timeout: float = 20.0):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid vision endpoint URL: {url}")
        self.url = url
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.path = parsed.path or "/"
        if parsed.query:
            self.path = f"{self.path}?{parsed.query}"
        self.timeout = timeout
        self._conn: http.client.HTTPConnection | None = None

    def _connect(self) -> http.client.HTTPConnection:
        if self._conn is None:
            if self.scheme == "https":
                self._conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout)
            else:
                self._conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        return self._conn

    def post_json(self, body: dict, headers: dict[str, str] | None = None) -> dict:
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        req_headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "Content-Length": str(len(payload)),
        }
        if headers:
            req_headers.update(headers)

        last_err: Exception | None = None
        for attempt in range(2):
            conn = self._connect()
            try:
                conn.request("POST", self.path, body=payload, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status} from {self.url}: {raw.decode('utf-8', errors='replace')[:300]}")
                return json.loads(raw.decode("utf-8"))
            except (http.client.HTTPException, OSError) as e:
                last_err = e
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError(f"HTTP request failed: {last_err}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None


def _probe_tcp(host: str, port: int, timeout: float = 0.12) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def discover_local_vision_server() -> tuple[str, str] | None:
    """Return `(backend_kind, url)` for the first listening local vision server, or None."""
    for kind, host, port, url in LOCAL_VISION_CANDIDATES:
        if _probe_tcp(host, port):
            return (kind, url)
    return None


class VisionBackend:
    """Abstract vision planner backend."""

    name: str = "base"

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        raise NotImplementedError

    def close(self) -> None:
        pass


class HttpVisionBackend(VisionBackend):
    """Persistent keep-alive chat-completions HTTP Vision API backend.

    Works with local inference servers (llama-server, Ollama `/v1/chat/completions`,
    vLLM, LM Studio) as well as any external chat-completions vision endpoint.
    """

    name: str = "http"

    def __init__(self, url: str, model: str, api_key: str = "", timeout: float = 20.0):
        self.url = url
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self._client = _KeepAliveJsonClient(url, timeout=timeout)

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        hist_txt = json.dumps(history[-5:], separators=(",", ":")) if history else "[]"
        win_txt = json.dumps(window_info, separators=(",", ":"))
        user_content: list[dict] = [
            {
                "type": "text",
                "text": f"Goal: {goal}\nFocused window: {win_txt}\nRecent steps: {hist_txt}\nRespond with JSON only.",
            }
        ]
        if frame is not None:
            user_content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{frame.to_base64()}", "detail": "low"},
            })
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "max_tokens": 400,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        data = self._client.post_json(body, headers=headers)
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return extract_json_object(content)

    def close(self) -> None:
        self._client.close()


class OllamaVisionBackend(VisionBackend):
    """Native local Ollama `/api/chat` vision backend with raw base64 images & hot keep_alive."""

    name: str = "ollama"

    def __init__(
        self,
        url: str = "http://127.0.0.1:11434/api/chat",
        model: str = "qwen2.5vl:3b",
        timeout: float = 25.0,
    ):
        self.url = url
        self.model = model
        self.timeout = timeout
        self._client = _KeepAliveJsonClient(url, timeout=timeout)

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        hist_txt = json.dumps(history[-5:], separators=(",", ":")) if history else "[]"
        win_txt = json.dumps(window_info, separators=(",", ":"))
        user_msg: dict = {
            "role": "user",
            "content": f"Goal: {goal}\nFocused window: {win_txt}\nRecent steps: {hist_txt}\nRespond with JSON only.",
        }
        if frame is not None:
            user_msg["images"] = [frame.to_base64()]
        body = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "keep_alive": "10m",
            "think": False,
            "options": {"temperature": 0.1, "num_predict": 400},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                user_msg,
            ],
        }
        data = self._client.post_json(body)
        content = (data.get("message") or {}).get("content", "")
        return extract_json_object(content)

    def close(self) -> None:
        self._client.close()


class StreamVisionBackend(VisionBackend):
    """Live frame-stream / video-reading Vision backend.

    Uses a continuous background `ScreenStream` ring buffer instead of blocking on an
    isolated single screenshot per step (<0.1ms frame retrieval once warm), and sends
    either a temporal sequence of recent distinct keyframes (`stream_format="frames"`)
    or a short MP4 video clip (`stream_format="video"`) to a video-capable vision model
    (e.g. Qwen2.5-VL, MiniCPM-V, SmolVLM2, InternVL) over persistent HTTP keep-alive.
    """

    name: str = "stream"

    def __init__(
        self,
        url: str,
        model: str,
        api_key: str = "",
        fps: float = 2.0,
        max_frames: int = 3,
        stream_format: str = "frames",
        max_width: int = DEFAULT_MAX_WIDTH,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
        draw_grid: bool = True,
        timeout: float = 25.0,
        stream: ScreenStream | None = None,
    ):
        self.url = url
        self.model = model
        self.api_key = api_key
        self.max_frames = max(1, min(8, int(max_frames)))
        self.stream_format = stream_format.lower().strip()
        self.timeout = timeout
        self._client = _KeepAliveJsonClient(url, timeout=timeout)
        self._owns_stream = stream is None
        self.stream = stream or ScreenStream(
            fps=fps,
            buffer_size=max(6, self.max_frames * 2),
            max_width=max_width,
            jpeg_quality=jpeg_quality,
            draw_grid=draw_grid,
        )
        if self._owns_stream:
            self.stream.start()

    def get_latest_frame(self) -> Frame | None:
        return self.stream.latest(wait_timeout=2.5)

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        frames = self.stream.recent_keyframes(max_frames=self.max_frames, min_hamming=2)
        if not frames and frame is not None:
            frames = [frame]
        hist_txt = json.dumps(history[-5:], separators=(",", ":")) if history else "[]"
        win_txt = json.dumps(window_info, separators=(",", ":"))

        now_t = frames[-1].timestamp if frames else time.monotonic()
        offsets = [f"t={fr.timestamp - now_t:+.2f}s" for fr in frames]
        user_content: list[dict] = [
            {
                "type": "text",
                "text": (
                    f"Live screen stream ({len(frames)} frames: {', '.join(offsets)}).\n"
                    f"Goal: {goal}\nFocused window: {win_txt}\nRecent steps: {hist_txt}\n"
                    "Use the newest frame for exact click coordinates. Respond with JSON only."
                ),
            }
        ]

        if self.stream_format == "video" and len(frames) >= 2:
            clip = self.stream.encode_mp4_clip(frames, fps=max(1.0, self.stream.fps))
            if clip:
                b64_vid = base64.b64encode(clip).decode("ascii")
                user_content.append({
                    "type": "video_url",
                    "video_url": {"url": f"data:video/mp4;base64,{b64_vid}"},
                })
            else:
                for fr in frames:
                    user_content.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{fr.to_base64()}", "detail": "low"},
                    })
        else:
            for fr in frames:
                user_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{fr.to_base64()}", "detail": "low"},
                })

        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "max_tokens": 400,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        data = self._client.post_json(body, headers=headers)
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return extract_json_object(content)

    def close(self) -> None:
        if self._owns_stream:
            self.stream.stop()
        self._client.close()


class T3CLIVisionBackend(VisionBackend):
    """Global T3 Code CLI vision bridge (zero extra API keys, reuses one warm thread)."""

    name: str = "t3"

    def __init__(
        self,
        project: str | None = None,
        t3_bin: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        reuse_thread: bool = True,
    ):
        self.project = project or os.getcwd()
        self.t3_bin = t3_bin or os.environ.get("T3CODE_CLI_PATH") or os.path.expanduser("~/.t3/bin/t3")
        if not os.path.exists(self.t3_bin):
            self.t3_bin = shutil.which("t3") or ""
        self.provider = provider if provider is not None else os.environ.get("T3_CHAN_T3_PROVIDER", "")
        self.model = model if model is not None else os.environ.get("T3_CHAN_T3_MODEL", "")
        self.reuse_thread = reuse_thread
        self._thread_id: str | None = None

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        if not self.t3_bin:
            raise RuntimeError("T3 CLI not found for t3 vision backend")
        rt = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        fd, img_path = tempfile.mkstemp(prefix="t3chan-vlm-", suffix=".jpg", dir=rt)
        os.close(fd)
        try:
            if frame is not None:
                with open(img_path, "wb") as f:
                    f.write(frame.jpeg_bytes)

            if self._thread_id and self.reuse_thread:
                prompt = (
                    f"Read the updated screenshot at `{img_path}` using read_file.\n"
                    f"Goal: {goal}\nFocused window: {json.dumps(window_info)}\n"
                    f"Recent steps: {json.dumps(history[-4:])}\n"
                    "Output ONLY the JSON object."
                )
                cmd = [self.t3_bin, "thread", "send", self._thread_id, "--wait", "--json", "-"]
            else:
                prompt = (
                    f"{SYSTEM_PROMPT}\n\n"
                    f"Read the screenshot at `{img_path}` using read_file.\n"
                    f"Goal: {goal}\nFocused window: {json.dumps(window_info)}\n"
                    f"Recent steps: {json.dumps(history[-4:])}\n"
                    "Output ONLY the JSON object."
                )
                cmd = [self.t3_bin, "thread", "start", self.project]
                if self.provider and self.model:
                    cmd.extend(["--provider", self.provider, "--model", self.model])
                cmd.extend(["--wait", "--json", "-"])

            res = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=45.0,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(f"t3 CLI failed: {res.stderr.strip()}")
            data = json.loads(res.stdout)
            if self.reuse_thread and not self._thread_id:
                tid = data.get("threadId") or (data.get("thread") or {}).get("threadId") or data.get("id")
                if isinstance(tid, str) and tid:
                    self._thread_id = tid
            reply = data.get("reply") or ""
            if not reply and isinstance(data.get("messages"), list):
                for m in reversed(data["messages"]):
                    if m.get("role") == "assistant" and m.get("text"):
                        reply = m["text"]
                        break
            return extract_json_object(reply)
        finally:
            try:
                os.unlink(img_path)
            except OSError:
                pass


def resolve_backend(name: str = "auto") -> VisionBackend:
    """Resolve the fastest available vision backend (local-first, external-capable, T3 fallback)."""
    choice = name.lower().strip()
    env_url = os.environ.get("T3_CHAN_VISION_URL", "").strip()
    env_key = os.environ.get("T3_CHAN_VISION_API_KEY", "").strip()
    env_model = os.environ.get("T3_CHAN_VISION_MODEL", "").strip()

    if choice == "stream":
        url = env_url
        if not url:
            found = discover_local_vision_server()
            if found:
                kind, found_url = found
                url = (
                    "http://127.0.0.1:11434/v1/chat/completions"
                    if kind == "ollama"
                    else found_url
                )
        if not url:
            raise RuntimeError(
                "No local vision server detected and T3_CHAN_VISION_URL is unset for 'stream' backend. "
                "Start llama-server/ollama/vLLM locally or set T3_CHAN_VISION_URL."
            )
        return StreamVisionBackend(
            url=url,
            model=env_model or "qwen2.5-vl",
            api_key=env_key,
            fps=float(os.environ.get("T3_CHAN_STREAM_FPS", "2.0")),
            max_frames=int(os.environ.get("T3_CHAN_STREAM_FRAMES", "3")),
            stream_format=os.environ.get("T3_CHAN_VISION_STREAM_FORMAT", "frames"),
        )

    if choice == "ollama":
        url = env_url if env_url.endswith("/api/chat") else "http://127.0.0.1:11434/api/chat"
        return OllamaVisionBackend(url=url, model=env_model or "qwen2.5vl:3b")

    if choice in ("local", "http"):
        url = env_url
        if not url:
            found = discover_local_vision_server()
            if found:
                kind, found_url = found
                if kind == "ollama" and choice == "local":
                    return OllamaVisionBackend(url=found_url, model=env_model or "qwen2.5vl:3b")
                url = "http://127.0.0.1:11434/v1/chat/completions" if kind == "ollama" else found_url
        if not url:
            raise RuntimeError(
                f"No local vision server found on ports 11434/8080/8000/1234 and T3_CHAN_VISION_URL is unset for '{choice}' backend."
            )
        return HttpVisionBackend(url=url, model=env_model or "qwen2.5-vl", api_key=env_key)

    if choice == "auto":
        # 1. Explicit stream mode via env
        if os.environ.get("T3_CHAN_VISION_MODE", "").lower() == "stream" and (env_url or discover_local_vision_server()):
            return resolve_backend("stream")
        # 2. Local-first: prefer an actively listening local vision server (fastest latency)
        local = discover_local_vision_server()
        if local and not env_url:
            kind, found_url = local
            if kind == "ollama":
                return OllamaVisionBackend(url=found_url, model=env_model or "qwen2.5vl:3b")
            return HttpVisionBackend(url=found_url, model=env_model or "qwen2.5-vl", api_key=env_key)
        # 3. Configured local or external HTTP vision endpoint
        if env_url:
            if env_url.rstrip("/").endswith("/api/chat"):
                return OllamaVisionBackend(url=env_url, model=env_model or "qwen2.5vl:3b")
            return HttpVisionBackend(url=env_url, model=env_model or "vision", api_key=env_key)
        # 4. Zero-key global T3 Code CLI bridge
        return T3CLIVisionBackend()

    if choice == "t3":
        return T3CLIVisionBackend()

    raise ValueError(f"Unknown vision backend: '{name}' (supported: auto, local, http, ollama, stream, t3)")


def benchmark_vision_backends(runs: int = 3) -> dict:
    """Benchmark capture paths (single-shot vs stream ring-buffer) and probe available vision backends."""
    report: dict = {
        "ok": True,
        "scope": "vision_pipeline_and_backend_probe",
        "note": "Measures single-shot vs stream frame retrieval latency and detects running local/external/T3 backends.",
        "local_servers": [],
        "external_configured": bool(os.environ.get("T3_CHAN_VISION_URL", "").strip()),
        "t3_cli_available": bool(T3CLIVisionBackend().t3_bin),
        "selected_auto_backend": None,
        "capture_comparison": {},
    }

    for kind, host, port, url in LOCAL_VISION_CANDIDATES:
        t0 = time.perf_counter()
        up = _probe_tcp(host, port, timeout=0.12)
        report["local_servers"].append({
            "kind": kind,
            "url": url,
            "reachable": up,
            "probe_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        })

    try:
        auto_be = resolve_backend("auto")
        report["selected_auto_backend"] = auto_be.name
        auto_be.close()
    except Exception as e:
        report["selected_auto_backend"] = f"error: {e}"

    # Benchmark single-shot capture vs warm ScreenStream ring-buffer retrieval
    try:
        single_times = []
        last_frame: Frame | None = None
        for _ in range(max(1, runs)):
            fr = capture_frame(max_width=DEFAULT_MAX_WIDTH, jpeg_quality=DEFAULT_JPEG_QUALITY, draw_grid=True)
            single_times.append(fr.capture_ms)
            last_frame = fr

        stream = ScreenStream(fps=2.0, max_width=DEFAULT_MAX_WIDTH, jpeg_quality=DEFAULT_JPEG_QUALITY, draw_grid=True)
        if last_frame is not None:
            stream.push_frame(last_frame)
        stream_read_times = []
        for _ in range(20):
            t0 = time.perf_counter()
            _ = stream.latest(wait_timeout=0.05)
            stream_read_times.append((time.perf_counter() - t0) * 1000.0)

        report["capture_comparison"] = {
            "single_shot_median_ms": round(statistics.median(single_times), 2),
            "stream_ring_read_median_ms": round(statistics.median(stream_read_times), 4),
            "frame_size_kb": round(len(last_frame.jpeg_bytes) / 1024.0, 1) if last_frame else 0.0,
            "resolution": [last_frame.width, last_frame.height] if last_frame else [0, 0],
            "capture_backend": last_frame.backend if last_frame else "none",
        }
    except Exception as e:
        report["capture_comparison"] = {"error": str(e)}

    return report


@dataclass
class PilotResult:
    ok: bool
    done: bool
    aborted_by_user: bool
    reason: str
    steps: list[dict] = field(default_factory=list)
    total_ms: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "done": self.done,
            "aborted_by_user": self.aborted_by_user,
            "reason": self.reason,
            "steps": self.steps,
            "total_ms": self.total_ms,
        }


def run_pilot_loop(
    goal: str,
    backend: VisionBackend,
    max_steps: int = 15,
    dry_run: bool = False,
    draw_grid: bool = True,
    sock_path: str = DEFAULT_SOCK,
    skip_capture: bool = False,
) -> PilotResult:
    """Execute the real-time Pilot Observe -> Plan -> Act loop."""
    t_start = time.perf_counter()
    client = ControlClient(sock_path=sock_path)
    use_daemon = (not dry_run) and client.is_running()

    local_engine: InputEngine | None = None
    local_takeover: TakeoverMonitor | None = None
    if not use_daemon:
        local_engine = InputEngine(dry_run=dry_run)
        local_takeover = TakeoverMonitor(
            on_takeover=lambda r: local_engine.release_all() if local_engine else None,
            enabled=not dry_run,
        )
        local_takeover.start()
    else:
        client.call({"op": "reset_takeover"})

    steps_log: list[dict] = []
    prev_hash: int | None = None
    unchanged_streak = 0
    bounded_steps = max(1, min(100, int(max_steps)))

    try:
        for step_idx in range(1, bounded_steps + 1):
            frame: Frame | None = None
            cap_ms = 0.0
            if not skip_capture:
                if isinstance(backend, StreamVisionBackend):
                    t_cap = time.perf_counter()
                    frame = backend.get_latest_frame()
                    cap_ms = round((time.perf_counter() - t_cap) * 1000.0, 2)
                else:
                    frame = capture_frame(
                        max_width=DEFAULT_MAX_WIDTH,
                        jpeg_quality=DEFAULT_JPEG_QUALITY,
                        draw_grid=draw_grid,
                    )
                    cap_ms = frame.capture_ms
                if frame is not None:
                    if prev_hash is not None and hamming_distance(prev_hash, frame.dhash) <= 1:
                        unchanged_streak += 1
                    else:
                        unchanged_streak = 0
                    prev_hash = frame.dhash

            win_info = get_focused_window_info()
            t_plan = time.perf_counter()
            plan = backend.plan(goal, frame, steps_log, win_info)
            plan_ms = round((time.perf_counter() - t_plan) * 1000.0, 2)

            say = str(plan.get("say") or "").strip()
            thought = str(plan.get("thought") or "").strip()
            done = bool(plan.get("done", False))
            actions = plan.get("actions") or []
            if not isinstance(actions, list):
                actions = []
            elif len(actions) > 100:
                actions = actions[:100]
            if say:
                _notify_bubble(say)

            act_ms = 0.0
            if actions:
                if use_daemon:
                    resp = client.call({"op": "batch", "actions": actions})
                    act_ms = float(resp.get("total_ms", 0.0))
                    if resp.get("aborted_by_user"):
                        return PilotResult(
                            ok=False,
                            done=False,
                            aborted_by_user=True,
                            reason=str(resp.get("reason", "human takeover")),
                            steps=steps_log,
                            total_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                        )
                    if not resp.get("ok"):
                        return PilotResult(
                            ok=False,
                            done=False,
                            aborted_by_user=False,
                            reason=str(resp.get("error", "action batch failed")),
                            steps=steps_log,
                            total_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                        )
                else:
                    assert local_engine is not None and local_takeover is not None
                    local_takeover.arm()
                    t_act = time.perf_counter()
                    try:
                        local_engine.execute_batch(actions, abort_event=local_takeover.abort_event)
                    except AbortedByUser as e:
                        return PilotResult(
                            ok=False,
                            done=False,
                            aborted_by_user=True,
                            reason=local_takeover.last_reason or str(e),
                            steps=steps_log,
                            total_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                        )
                    finally:
                        local_takeover.disarm()
                    act_ms = round((time.perf_counter() - t_act) * 1000.0, 2)

            steps_log.append({
                "step": step_idx,
                "thought": thought,
                "actions": len(actions),
                "capture_ms": cap_ms,
                "plan_ms": plan_ms,
                "act_ms": act_ms,
                "unchanged_streak": unchanged_streak,
                "done": done,
            })

            if done:
                return PilotResult(
                    ok=True,
                    done=True,
                    aborted_by_user=False,
                    reason=thought or "completed",
                    steps=steps_log,
                    total_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                )

            if unchanged_streak >= 3:
                return PilotResult(
                    ok=False,
                    done=False,
                    aborted_by_user=False,
                    reason="Stopped: screen did not change for 3 consecutive steps",
                    steps=steps_log,
                    total_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                )

        return PilotResult(
            ok=False,
            done=False,
            aborted_by_user=False,
            reason=f"Reached max_steps ({max_steps})",
            steps=steps_log,
            total_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
        )
    finally:
        backend.close()
        if local_takeover is not None:
            local_takeover.stop()
        if local_engine is not None:
            local_engine.close()
