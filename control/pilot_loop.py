"""Real-time Pilot Observe -> Plan -> Act desktop control loop.

Features:
- Sub-second observe/act cycles with batched micro-actions (click + type + enter in one turn)
- Pluggable vision backends: `openai` (OpenAI / local llama-server / Ollama / vLLM),
  `gemini` (Google Gemini Vision API), `t3` (local T3 Code CLI bridge), and `mock` (testing)
- Perceptual dHash frame-diffing so unchanged frames are flagged to avoid wasted steps
- Instant physical human-takeover abort & hard step/rate-limit guardrails
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field

from .daemon import ControlClient, DEFAULT_SOCK, _notify_bubble
from .display import get_focused_window_info
from .input_engine import AbortedByUser, InputEngine
from .takeover import TakeoverMonitor
from .vision import Frame, capture_frame, hamming_distance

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

Batch obvious consecutive micro-actions (e.g., click input box -> type -> enter) in ONE response for minimal latency.
Set "done": true with "actions": [] as soon as the user's goal is achieved or cannot be completed safely.
Never perform destructive system actions (formatting disks, deleting files, sending money) without explicit instruction.
"""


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


class VisionBackend:
    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        raise NotImplementedError


class OpenAIVisionBackend(VisionBackend):
    """Any OpenAI-compatible Vision Chat Completions API (OpenAI, Ollama, llama-server, vLLM)."""

    def __init__(self, url: str, model: str, api_key: str = "", timeout: float = 20.0):
        self.url = url
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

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
        payload = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "max_tokens": 400,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=payload, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return extract_json_object(content)


class GeminiVisionBackend(VisionBackend):
    """Google Gemini generateContent Vision API."""

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash", timeout: float = 20.0):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        hist_txt = json.dumps(history[-5:], separators=(",", ":")) if history else "[]"
        win_txt = json.dumps(window_info, separators=(",", ":"))
        parts: list[dict] = [
            {"text": f"{SYSTEM_PROMPT}\n\nGoal: {goal}\nFocused window: {win_txt}\nRecent steps: {hist_txt}"}
        ]
        if frame is not None:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": frame.to_base64()}})
        payload = json.dumps({
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        cands = data.get("candidates") or [{}]
        text = (((cands[0].get("content") or {}).get("parts") or [{}])[0]).get("text", "")
        return extract_json_object(text)


class T3CLIVisionBackend(VisionBackend):
    """Bridge through local T3 Code CLI (zero extra API keys needed)."""

    def __init__(
        self,
        project: str | None = None,
        t3_bin: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ):
        self.project = project or os.getcwd()
        self.t3_bin = t3_bin or os.environ.get("T3CODE_CLI_PATH") or os.path.expanduser("~/.t3/bin/t3")
        if not os.path.exists(self.t3_bin):
            self.t3_bin = shutil.which("t3") or ""
        self.provider = provider if provider is not None else os.environ.get("T3_CHAN_T3_PROVIDER", "")
        self.model = model if model is not None else os.environ.get("T3_CHAN_T3_MODEL", "")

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


class MockVisionBackend(VisionBackend):
    """Deterministic scripted backend for automated testing & demos."""

    def __init__(self, script: list[dict] | None = None):
        self.script = list(script or [
            {
                "thought": "Moving pointer to center and clicking",
                "say": "Clicking center",
                "done": False,
                "actions": [
                    {"op": "move", "x": 500, "y": 500, "coord_space": "norm1000"},
                    {"op": "click", "x": 500, "y": 500, "coord_space": "norm1000"},
                ],
            },
            {
                "thought": "Goal complete",
                "say": "All done",
                "done": True,
                "actions": [],
            },
        ])
        self._idx = 0

    def plan(self, goal: str, frame: Frame | None, history: list[dict], window_info: dict) -> dict:
        if self._idx >= len(self.script):
            return {"thought": "Finished", "say": "", "done": True, "actions": []}
        step = self.script[self._idx]
        self._idx += 1
        return step


def resolve_backend(name: str = "auto") -> VisionBackend:
    choice = name.lower().strip()
    if choice == "mock":
        return MockVisionBackend()

    if choice in ("auto", "openai"):
        url = os.environ.get("T3_CHAN_VISION_URL", "")
        key = os.environ.get("T3_CHAN_VISION_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        model = os.environ.get("T3_CHAN_VISION_MODEL", "gpt-4o-mini")
        if url or key:
            return OpenAIVisionBackend(
                url=url or "https://api.openai.com/v1/chat/completions",
                model=model,
                api_key=key,
            )
        if choice == "openai":
            raise RuntimeError("Set OPENAI_API_KEY or T3_CHAN_VISION_URL for openai backend")

    if choice in ("auto", "gemini"):
        gkey = os.environ.get("GEMINI_API_KEY", "")
        if gkey:
            return GeminiVisionBackend(
                api_key=gkey,
                model=os.environ.get("T3_CHAN_GEMINI_MODEL", "gemini-2.5-flash"),
            )
        if choice == "gemini":
            raise RuntimeError("Set GEMINI_API_KEY for gemini backend")

    if choice in ("auto", "t3"):
        return T3CLIVisionBackend()

    raise ValueError(f"Unknown vision backend: '{name}'")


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
                frame = capture_frame(max_width=1280, jpeg_quality=72, draw_grid=draw_grid)
                cap_ms = frame.capture_ms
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
        if local_takeover is not None:
            local_takeover.stop()
        if local_engine is not None:
            local_engine.close()
