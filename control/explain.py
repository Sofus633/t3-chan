"""Synchronized Explanation Mode: floating detached basic shapes + spoken steps.

Explanation Mode renders ONLY minimal floating strokes (`line`, `polyline`,
`freehand`, `arrow`, `double_arrow`, `curved_arrow`, `elbow_arrow`, `circle`,
`ellipse`, `rect`, `box`, `target`, `crosshair`) directly onto the transparent
overlay canvas—never UI scenes, text pills, callouts, badges, filled cards, or
tool panels—and synchronizes incremental shape steps with local Kokoro TTS.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from .daemon import ControlClient, DEFAULT_SOCK
from .display import DesktopGeometry, get_focused_window_info
from .draw_overlay import (
    DEFAULT_DRAW_SOCK,
    EXPLAIN_ALLOWED_TYPES,
    DrawOverlay,
    sanitize_explain_elements,
)
from .explain_skins import EXPLAIN_SKINS, list_explain_skins, resolve_explain_skin
from .pilot_loop import (
    HttpVisionBackend,
    OllamaVisionBackend,
    StreamVisionBackend,
    T3CLIVisionBackend,
    VisionBackend,
    extract_json_object,
    resolve_backend,
)
from .vision import DEFAULT_JPEG_QUALITY, DEFAULT_MAX_WIDTH, Frame, capture_frame

VALID_COORD_SPACES = ("norm1000", "norm1", "focused", "global")

EXPLAIN_SYSTEM_PROMPT = """You are t3-chan in Explanation Mode.
You see the user's focused monitor (coordinates normalized to 0..1000 on both X and Y axes;
0,0 is top-left and 1000,1000 is bottom-right).

Explain the user's topic step by step while drawing ONLY minimal floating basic shapes
directly on the screen—detached from any windows, like quick laser-pointer / whiteboard strokes.

STRICT VISUAL RULES:
- Allowed shape types ONLY: line, polyline, freehand, arrow, double_arrow, curved_arrow,
  elbow_arrow, circle, ellipse, rect, box, target, crosshair, write, handwrite.
- Use `write` sparingly for short 1-2 word floating handwritten labels (pure vector strokes,
  no box/card), e.g. {"type":"write","x":500,"y":145,"text":"root","size":30,"color":"gold"}.
- NEVER emit text, label, callout, badge, image, highlight, fill, bg, panel, or UI scenes.
- Every shape traces organically in real time on the transparent screen as you speak.
- Draw 1 to 4 simple shapes per step so the explanation unfolds naturally while you speak.
- Keep each step's "say" concise and natural (1-2 short spoken sentences).
- Use "group" on shapes if you want to remove them in a later step with "remove_group",
  or set "clear": true on a step to start a fresh visual phase.

Return ONLY a single JSON object matching this exact schema:
{
  "style": "clean",
  "skin": "auto",
  "animate": true,
  "coord_space": "norm1000",
  "clear_on_start": true,
  "clear_on_end": false,
  "end_ttl_ms": 5000,
  "steps": [
    {
      "say": "First, look at this area here.",
      "draw": [
        {"type": "circle", "x": 320, "y": 280, "r": 55, "color": "cyan", "width": 4, "group": "s1"},
        {"type": "write", "x": 320, "y": 200, "text": "start", "size": 28, "color": "gold", "group": "s1"}
      ],
      "pause_ms": 200
    },
    {
      "say": "Data flows from here over to this side.",
      "draw": [
        {"type": "curved_arrow", "x1": 370, "y1": 280, "x2": 640, "y2": 320, "color": "amber", "width": 4, "group": "s2"}
      ],
      "pause_ms": 200
    }
  ]
}
"""


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    return []


def normalize_sequence(spec: str | dict[str, Any] | list[Any]) -> dict[str, Any]:
    """Normalize and sanitize an explanation sequence specification.

    Accepts a JSON string, a list of step dicts, or a full sequence dict.
    Every step's `draw` elements are sanitized via `sanitize_explain_elements`
    so only detached floating basic shapes survive.
    """
    if isinstance(spec, str):
        parsed = json.loads(spec)
    else:
        parsed = spec

    if isinstance(parsed, list):
        raw_obj: dict[str, Any] = {"steps": parsed}
    elif isinstance(parsed, dict):
        raw_obj = parsed
    else:
        raise ValueError("Explanation sequence must be a JSON object or list of steps")

    raw_style = str(raw_obj.get("style") or "clean").lower().strip()
    style = "excalidraw" if raw_style in ("excalidraw", "rough", "sketch") else "clean"

    raw_skin = str(raw_obj.get("skin") or "auto").lower().strip()
    skin = raw_skin if raw_skin in EXPLAIN_SKINS or raw_skin == "auto" else "auto"

    animate = bool(raw_obj.get("animate", True))

    raw_cs = str(raw_obj.get("coord_space") or "norm1000").lower().strip()
    coord_space = raw_cs if raw_cs in VALID_COORD_SPACES else "norm1000"

    clear_on_start = bool(raw_obj.get("clear_on_start", True))
    clear_on_end = bool(raw_obj.get("clear_on_end", False))

    if "end_ttl_ms" not in raw_obj:
        end_ttl_ms: int | None = 5000
    elif raw_obj["end_ttl_ms"] is None:
        end_ttl_ms = None
    else:
        end_ttl_ms = max(0, int(raw_obj["end_ttl_ms"]))

    raw_steps = raw_obj.get("steps")
    if raw_steps is None:
        raw_steps = []
    if not isinstance(raw_steps, list):
        raise ValueError("Explanation sequence 'steps' must be a list")

    steps: list[dict[str, Any]] = []
    for item in raw_steps:
        if isinstance(item, str):
            item = {"say": item}
        if not isinstance(item, dict):
            raise ValueError("Each explanation step must be an object")

        raw_draw = item.get("draw")
        if raw_draw is None:
            raw_draw = item.get("elements")
        draw_elements = sanitize_explain_elements(raw_draw if isinstance(raw_draw, list) else [])

        step_group = item.get("group")
        if step_group is not None and str(step_group).strip():
            grp_str = str(step_group).strip()
            for el in draw_elements:
                if "group" not in el:
                    el["group"] = grp_str

        step_style_raw = item.get("style")
        step_style: str | None = None
        if step_style_raw is not None:
            s_norm = str(step_style_raw).lower().strip()
            step_style = "excalidraw" if s_norm in ("excalidraw", "rough", "sketch") else "clean"

        step_cs_raw = item.get("coord_space")
        step_cs: str | None = None
        if step_cs_raw is not None:
            cs_norm = str(step_cs_raw).lower().strip()
            if cs_norm in VALID_COORD_SPACES:
                step_cs = cs_norm

        pause_raw = item.get("pause_ms", 200)
        pause_ms = max(0, int(pause_raw if pause_raw is not None else 200))

        step_norm: dict[str, Any] = {
            "say": str(item.get("say") or "").strip(),
            "draw": draw_elements,
            "clear": bool(item.get("clear", False)),
            "remove": _as_str_list(item.get("remove")),
            "remove_group": _as_str_list(item.get("remove_group")),
            "pause_ms": pause_ms,
        }
        if item.get("trace_ms") is not None:
            step_norm["trace_ms"] = max(100, int(item["trace_ms"]))
        if item.get("animate") is not None:
            step_norm["animate"] = bool(item["animate"])
        if item.get("skin") is not None:
            sk = str(item["skin"]).lower().strip()
            if sk in EXPLAIN_SKINS or sk == "auto":
                step_norm["skin"] = sk
        if step_style is not None:
            step_norm["style"] = step_style
        if step_cs is not None:
            step_norm["coord_space"] = step_cs
        steps.append(step_norm)

    return {
        "style": style,
        "skin": skin,
        "animate": animate,
        "coord_space": coord_space,
        "clear_on_start": clear_on_start,
        "clear_on_end": clear_on_end,
        "end_ttl_ms": end_ttl_ms,
        "steps": steps,
    }


def _bump_explain_clear_gen() -> tuple[str, str]:
    run_dir = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "t3-chan")
    gen_file = os.path.join(run_dir, "explain_clear_gen")
    token = f"{time.time_ns()}-{os.getpid()}"
    try:
        os.makedirs(run_dir, exist_ok=True)
        with open(gen_file, "w", encoding="utf-8") as f:
            f.write(token)
    except OSError:
        pass
    return gen_file, token


def _schedule_detached_draw_clear(draw_sock: str, delay_ms: int) -> None:
    """Schedule a detached CLEAR to t3-chan-draw so TTL survives process exit."""
    if delay_ms <= 0:
        return
    gen_file, token = _bump_explain_clear_gen()
    helper = (
        "import os,socket,sys,time\n"
        "delay_s,tok,gen_f,dsock=float(sys.argv[1]),sys.argv[2],sys.argv[3],sys.argv[4]\n"
        "time.sleep(delay_s)\n"
        "try:\n"
        "  cur=open(gen_f).read().strip()\n"
        "except OSError:\n"
        "  cur=''\n"
        "if cur!=tok: sys.exit(0)\n"
        "if not os.path.exists(dsock): sys.exit(0)\n"
        "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.settimeout(1.0)\n"
        "try:\n"
        "  s.connect(dsock);s.sendall(b'CLEAR\\n');s.recv(64)\n"
        "except OSError: pass\n"
        "finally: s.close()\n"
    )
    try:
        subprocess.Popen(
            [sys.executable, "-c", helper, str(delay_ms / 1000.0), token, gen_file, draw_sock],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _ensure_control_daemon(sock_path: str) -> bool:
    """Start the control daemon when explanation drawing would otherwise miss the screen.

    The TTS interpreter has no Pillow. Drawing has to go through the daemon,
    which renders on the overlay. A missing daemon used to fall back in-process
    and crash, while the command still looked successful.
    """
    client = ControlClient(sock_path=sock_path)
    if client.is_running():
        return True
    bin_path = os.environ.get("T3_CHAN_CONTROL_BIN", "").strip()
    if not bin_path:
        candidate = os.path.expanduser("~/.local/bin/t3-chan-control")
        bin_path = candidate if os.path.isfile(candidate) else (shutil.which("t3-chan-control") or "")
    if not bin_path:
        return False
    try:
        subprocess.Popen(
            [bin_path, "daemon"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    for _ in range(25):
        if client.is_running():
            return True
        time.sleep(0.2)
    return False


class ExplainOverlaySession:
    """Stateful incremental overlay session for Explanation Mode sequences.

    Uses the running `t3-chan-control` daemon via `ControlClient` when available;
    otherwise keeps a single persistent in-process `DrawOverlay` alive across all
    steps of the sequence so incremental drawing works seamlessly standalone.
    """

    def __init__(
        self,
        *,
        sock_path: str = DEFAULT_SOCK,
        style: str = "clean",
        skin: str = "auto",
        animate: bool = True,
        coord_space: str = "norm1000",
        dry_run: bool = False,
        save_frames_dir: str | None = None,
        geometry: DesktopGeometry | None = None,
        prefer_daemon: bool = True,
        draw_sock_path: str = DEFAULT_DRAW_SOCK,
        persona_name: str | None = None,
        avatar_model: str | None = None,
    ):
        self.sock_path = sock_path
        self.style = style
        self.animate = bool(animate) and not dry_run
        self.persona_name = persona_name
        self.avatar_model = avatar_model
        resolved = resolve_explain_skin(
            skin,
            persona_name=persona_name,
            avatar_model=avatar_model,
            query_waifuland=not dry_run,
        )
        self.skin = resolved.name
        self.coord_space = coord_space
        self.dry_run = dry_run
        self.save_frames_dir = save_frames_dir or None
        self._client: ControlClient | None = None
        self._overlay: DrawOverlay | None = None
        self._use_daemon = False
        self.steps_run: int = 0
        self.elements_drawn: int = 0
        self.frames: list[str] = []

        if self.save_frames_dir:
            os.makedirs(self.save_frames_dir, exist_ok=True)

        if prefer_daemon and not dry_run:
            client = ControlClient(sock_path=sock_path)
            if not client.is_running():
                _ensure_control_daemon(sock_path)
            if client.is_running():
                self._client = client
                self._use_daemon = True

        if not self._use_daemon:
            self._overlay = DrawOverlay(
                geometry=geometry,
                sock_path=draw_sock_path,
                dry_run=dry_run,
            )
            self._overlay.style = self.style
            self._overlay.mode = "explain"
            self._overlay.skin_name = self.skin
            self._overlay.show_panel = False

        if not dry_run:
            _bump_explain_clear_gen()

    @property
    def using_daemon(self) -> bool:
        return self._use_daemon

    @property
    def overlay(self) -> DrawOverlay | None:
        return self._overlay

    def _call_daemon(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self._client is not None
        return self._client.call(payload)

    def start(self, clear_on_start: bool = True) -> dict[str, Any]:
        if clear_on_start:
            return self.clear()
        return {"ok": True}

    def clear(self, *, save_path: str | None = None) -> dict[str, Any]:
        if self._use_daemon:
            resp = self._call_daemon({"op": "draw", "action": "clear"})
            if save_path:
                self._call_daemon({
                    "op": "draw",
                    "action": "add",
                    "elements": [],
                    "mode": "explain",
                    "explain_mode": True,
                    "save_path": save_path,
                })
            return resp
        assert self._overlay is not None
        res = self._overlay.clear()
        if save_path:
            self._overlay.render(save_path=save_path)
        return res

    def apply_step(
        self,
        step: dict[str, Any],
        step_index: int | None = None,
        *,
        trace_ms: int | None = None,
        blocking: bool = True,
    ) -> dict[str, Any]:
        """Apply one normalized explanation step's visual delta to the overlay."""
        idx = step_index if step_index is not None else (self.steps_run + 1)
        frame_path = (
            os.path.join(self.save_frames_dir, f"step_{idx:03d}.png")
            if self.save_frames_dir
            else None
        )

        step_clear = bool(step.get("clear", False))
        remove_ids = _as_str_list(step.get("remove"))
        remove_groups = _as_str_list(step.get("remove_group"))
        elements = sanitize_explain_elements(step.get("draw") or [])
        step_style = str(step.get("style") or self.style)
        step_skin = str(step.get("skin") or self.skin)
        step_cs = str(step.get("coord_space") or self.coord_space)
        step_animate = bool(step.get("animate", self.animate)) and not self.dry_run
        step_trace_ms = step.get("trace_ms") if step.get("trace_ms") is not None else trace_ms

        last_resp: dict[str, Any] = {"ok": True, "elements": 0}
        saved_frame = False

        # If clearing AND there are no removals before draw, fold clear into draw_scheme
        # to avoid a visible blank flash between frames.
        fold_clear_into_draw = step_clear and bool(elements) and not remove_ids and not remove_groups

        if step_clear and not fold_clear_into_draw:
            want_save = frame_path if (not remove_ids and not remove_groups and not elements) else None
            last_resp = self.clear(save_path=want_save)
            if want_save:
                saved_frame = True

        for i, eid in enumerate(remove_ids):
            is_last_op = (i == len(remove_ids) - 1) and not remove_groups and not elements
            sp = frame_path if is_last_op else None
            if self._use_daemon:
                last_resp = self._call_daemon({
                    "op": "draw",
                    "action": "remove",
                    "element_id": eid,
                    "save_path": sp,
                })
            else:
                assert self._overlay is not None
                last_resp = self._overlay.remove(eid, save_path=sp)
            if sp:
                saved_frame = True

        for i, grp in enumerate(remove_groups):
            is_last_op = (i == len(remove_groups) - 1) and not elements
            sp = frame_path if is_last_op else None
            if self._use_daemon:
                last_resp = self._call_daemon({
                    "op": "draw",
                    "action": "remove_group",
                    "group": grp,
                    "save_path": sp,
                })
            else:
                assert self._overlay is not None
                last_resp = self._overlay.remove_group(grp, save_path=sp)
            if sp:
                saved_frame = True

        if elements:
            if self._use_daemon:
                last_resp = self._call_daemon({
                    "op": "draw",
                    "action": "add",
                    "elements": elements,
                    "clear": fold_clear_into_draw,
                    "style": step_style,
                    "skin": step_skin,
                    "animate": step_animate,
                    "duration_ms": step_trace_ms,
                    "blocking": blocking,
                    "coord_space": step_cs,
                    "mode": "explain",
                    "explain_mode": True,
                    "save_path": frame_path,
                    "persona_name": self.persona_name,
                    "avatar_model": self.avatar_model,
                })
            else:
                assert self._overlay is not None
                last_resp = self._overlay.draw_scheme(
                    elements=elements,
                    clear=fold_clear_into_draw,
                    style=step_style,
                    skin=step_skin,
                    animate=step_animate,
                    duration_ms=step_trace_ms,
                    blocking=blocking,
                    coord_space=step_cs,
                    mode="explain",
                    explain_mode=True,
                    save_path=frame_path,
                    persona_name=self.persona_name,
                    avatar_model=self.avatar_model,
                )
            if frame_path:
                saved_frame = True
        elif frame_path and not saved_frame:
            # Step had speech/pause only (no shape delta); still save current canvas snapshot if requested
            if self._use_daemon:
                last_resp = self._call_daemon({
                    "op": "draw",
                    "action": "add",
                    "elements": [],
                    "style": step_style,
                    "coord_space": step_cs,
                    "mode": "explain",
                    "explain_mode": True,
                    "save_path": frame_path,
                })
            else:
                assert self._overlay is not None
                self._overlay.render(save_path=frame_path)
            saved_frame = True

        self.steps_run += 1
        if last_resp.get("ok", True):
            self.elements_drawn += len(elements)
        if saved_frame and frame_path:
            self.frames.append(frame_path)

        return {
            "ok": bool(last_resp.get("ok", True)),
            "step": idx,
            "drawn": len(elements),
            "elements": int(last_resp.get("elements", len(self._overlay.elements) if self._overlay else 0)),
            "frame": frame_path if saved_frame else None,
        }

    def finish(self, clear_on_end: bool = False, end_ttl_ms: int | None = 5000) -> dict[str, Any]:
        if clear_on_end:
            return self.clear()
        if end_ttl_ms is not None and end_ttl_ms > 0:
            if self._use_daemon:
                return self._call_daemon({
                    "op": "draw",
                    "action": "add",
                    "elements": [],
                    "mode": "explain",
                    "explain_mode": True,
                    "ttl_ms": float(end_ttl_ms),
                })
            assert self._overlay is not None
            if self._overlay.elements:
                if self.dry_run:
                    self._overlay._arm_ttl(float(end_ttl_ms))
                else:
                    _schedule_detached_draw_clear(self._overlay.sock_path, int(end_ttl_ms))
        return {"ok": True}

    def close(self) -> None:
        if self._overlay is not None:
            self._overlay.close()

    def __enter__(self) -> "ExplainOverlaySession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _resolve_tts_bin(tts_bin: str | None = None) -> str | None:
    if tts_bin:
        return tts_bin if os.path.isfile(tts_bin) else shutil.which(tts_bin)
    repo_bin = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "t3-chan-tts")
    for cand in (
        repo_bin,
        shutil.which("t3-chan-tts"),
        os.path.expanduser("~/.local/bin/t3-chan-tts"),
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def run_sequence(
    spec: str | dict[str, Any] | list[Any],
    *,
    use_tts: bool = True,
    tts_bin: str | None = None,
    dry_run: bool = False,
    save_frames_dir: str | None = None,
    sock_path: str = DEFAULT_SOCK,
    style: str | None = None,
    skin: str | None = None,
    animate: bool | None = None,
    coord_space: str | None = None,
    clear_on_end: bool | None = None,
    end_ttl_ms: int | None = None,
    no_auto_hide: bool = False,
    lang: str | None = None,
    voice: str | None = None,
    speed: float | None = None,
    geometry: DesktopGeometry | None = None,
    prefer_daemon: bool = True,
) -> dict[str, Any]:
    """Run an Explanation Mode sequence (synchronized TTS + detached basic shapes).

    When `use_tts=True` and not `dry_run` (and at least one step has spoken text),
    delegates to `t3-chan-tts --sequence <tmp_json>` so Kokoro loads once with
    zero inter-step latency. Otherwise executes steps directly via
    `ExplainOverlaySession`.
    """
    seq = normalize_sequence(spec)
    if style is not None:
        s_norm = str(style).lower().strip()
        seq["style"] = "excalidraw" if s_norm in ("excalidraw", "rough", "sketch") else "clean"
    if skin is not None:
        sk_norm = str(skin).lower().strip()
        if sk_norm in EXPLAIN_SKINS or sk_norm == "auto":
            seq["skin"] = sk_norm
    if animate is not None:
        seq["animate"] = bool(animate)
    if coord_space is not None:
        cs_norm = str(coord_space).lower().strip()
        if cs_norm in VALID_COORD_SPACES:
            seq["coord_space"] = cs_norm
    if clear_on_end is not None:
        seq["clear_on_end"] = bool(clear_on_end)
    if end_ttl_ms is not None:
        seq["end_ttl_ms"] = max(0, int(end_ttl_ms))

    resolved_skin = resolve_explain_skin(seq["skin"], query_waifuland=not dry_run)
    seq["skin"] = resolved_skin.name

    steps = seq["steps"]
    has_speech = any(bool(s.get("say")) for s in steps)

    if use_tts and not dry_run and has_speech:
        exe = _resolve_tts_bin(tts_bin)
        if exe:
            rt_dir = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
            os.makedirs(rt_dir, exist_ok=True)
            fd, tmp_json = tempfile.mkstemp(prefix="t3chan-explain-", suffix=".json", dir=rt_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(seq, f, separators=(",", ":"))
                cmd = [exe, "--sequence", tmp_json, "--control-sock", sock_path]
                if save_frames_dir:
                    cmd.extend(["--frames-dir", save_frames_dir])
                if no_auto_hide:
                    cmd.append("--no-auto-hide")
                if lang:
                    cmd.extend(["--lang", lang])
                if voice:
                    cmd.extend(["--voice", voice])
                if speed is not None:
                    cmd.extend(["--speed", str(speed)])
                res = subprocess.run(cmd, check=False)
                frames: list[str] = []
                if save_frames_dir and os.path.isdir(save_frames_dir):
                    frames = sorted(
                        os.path.join(save_frames_dir, fn)
                        for fn in os.listdir(save_frames_dir)
                        if fn.startswith("step_") and fn.endswith(".png")
                    )
                total_drawn = sum(len(s.get("draw") or []) for s in steps)
                return {
                    "ok": res.returncode == 0,
                    "mode": "explain",
                    "dry_run": False,
                    "tts": True,
                    "returncode": res.returncode,
                    "style": seq["style"],
                    "skin": seq["skin"],
                    "animate": seq["animate"],
                    "coord_space": seq["coord_space"],
                    "steps_run": len(steps),
                    "elements_drawn": total_drawn,
                    "frames": frames,
                }
            finally:
                try:
                    os.unlink(tmp_json)
                except OSError:
                    pass

    step_results: list[dict[str, Any]] = []
    with ExplainOverlaySession(
        sock_path=sock_path,
        style=seq["style"],
        skin=seq["skin"],
        animate=seq["animate"],
        coord_space=seq["coord_space"],
        dry_run=dry_run,
        save_frames_dir=save_frames_dir,
        geometry=geometry,
        prefer_daemon=prefer_daemon,
    ) as session:
        session.start(clear_on_start=seq["clear_on_start"])
        for idx, step in enumerate(steps, start=1):
            step_res = session.apply_step(step, step_index=idx, blocking=True)
            step_results.append(step_res)
            if not dry_run and step["pause_ms"] > 0:
                time.sleep(step["pause_ms"] / 1000.0)
        session.finish(clear_on_end=seq["clear_on_end"], end_ttl_ms=seq["end_ttl_ms"])
        return {
            "ok": all(r.get("ok", True) for r in step_results),
            "mode": "explain",
            "dry_run": dry_run,
            "tts": False,
            "style": seq["style"],
            "skin": session.skin,
            "animate": session.animate,
            "coord_space": seq["coord_space"],
            "steps_run": session.steps_run,
            "elements_drawn": session.elements_drawn,
            "frames": list(session.frames),
            "steps": step_results,
        }


def _plan_explanation_sequence(
    topic: str,
    backend: VisionBackend,
    frame: Frame | None,
    window_info: dict[str, Any],
) -> dict[str, Any]:
    """Query a vision backend using EXPLAIN_SYSTEM_PROMPT to obtain a sequence JSON."""
    win_txt = json.dumps(window_info, separators=(",", ":"))
    user_text = (
        f"Topic to explain: {topic}\n"
        f"Focused window: {win_txt}\n"
        "Generate a concise step-by-step spoken + detached basic-shape sequence JSON only."
    )

    if isinstance(backend, (HttpVisionBackend, StreamVisionBackend)):
        user_content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        if frame is not None:
            user_content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{frame.to_base64()}", "detail": "low"},
            })
        body = {
            "model": backend.model,
            "messages": [
                {"role": "system", "content": EXPLAIN_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.2,
            "max_tokens": 1200,
        }
        headers = {"Authorization": f"Bearer {backend.api_key}"} if backend.api_key else None
        data = backend._client.post_json(body, headers=headers)
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return extract_json_object(content)

    if isinstance(backend, OllamaVisionBackend):
        user_msg: dict[str, Any] = {"role": "user", "content": user_text}
        if frame is not None:
            user_msg["images"] = [frame.to_base64()]
        body = {
            "model": backend.model,
            "stream": False,
            "format": "json",
            "keep_alive": "10m",
            "think": False,
            "options": {"temperature": 0.2, "num_predict": 1200},
            "messages": [
                {"role": "system", "content": EXPLAIN_SYSTEM_PROMPT},
                user_msg,
            ],
        }
        data = backend._client.post_json(body)
        content = (data.get("message") or {}).get("content", "")
        return extract_json_object(content)

    if isinstance(backend, T3CLIVisionBackend):
        if not backend.t3_bin:
            raise RuntimeError("T3 CLI not found for t3 vision backend")
        rt = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        fd, img_path = tempfile.mkstemp(prefix="t3chan-explain-vlm-", suffix=".jpg", dir=rt)
        os.close(fd)
        try:
            if frame is not None:
                with open(img_path, "wb") as f:
                    f.write(frame.jpeg_bytes)
                img_instr = f"Read the screenshot at `{img_path}` using read_file.\n"
            else:
                img_instr = ""
            prompt = f"{EXPLAIN_SYSTEM_PROMPT}\n\n{img_instr}{user_text}\nOutput ONLY the JSON object."
            cmd = [backend.t3_bin, "thread", "start", backend.project]
            if backend.provider and backend.model:
                cmd.extend(["--provider", backend.provider, "--model", backend.model])
            cmd.extend(["--wait", "--json", "-"])
            res = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=60.0, check=False)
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

    # Custom / test VisionBackend subclasses
    return backend.plan(f"{EXPLAIN_SYSTEM_PROMPT}\n\n{user_text}", frame, [], window_info)


def explain_topic(
    topic: str,
    *,
    backend: str | VisionBackend = "auto",
    style: str = "clean",
    skin: str | None = None,
    animate: bool | None = None,
    coord_space: str = "norm1000",
    use_tts: bool = True,
    tts_bin: str | None = None,
    dry_run: bool = False,
    save_frames_dir: str | None = None,
    sock_path: str = DEFAULT_SOCK,
    clear_on_end: bool | None = None,
    end_ttl_ms: int | None = None,
    no_auto_hide: bool = False,
    skip_capture: bool = False,
    draw_grid: bool = True,
    geometry: DesktopGeometry | None = None,
) -> dict[str, Any]:
    """Autonomous vision Explanation Mode: observe screen, plan basic-shape sequence, run it."""
    owns_backend = isinstance(backend, str)
    be = resolve_backend(backend) if isinstance(backend, str) else backend
    try:
        frame: Frame | None = None
        if not skip_capture:
            frame = capture_frame(
                max_width=DEFAULT_MAX_WIDTH,
                jpeg_quality=DEFAULT_JPEG_QUALITY,
                draw_grid=draw_grid,
            )
        win_info = get_focused_window_info()
        planned = _plan_explanation_sequence(topic, be, frame, win_info)
    finally:
        if owns_backend:
            be.close()

    seq = normalize_sequence(planned)
    res = run_sequence(
        seq,
        use_tts=use_tts,
        tts_bin=tts_bin,
        dry_run=dry_run,
        save_frames_dir=save_frames_dir,
        sock_path=sock_path,
        style=style,
        skin=skin,
        animate=animate,
        coord_space=coord_space,
        clear_on_end=clear_on_end,
        end_ttl_ms=end_ttl_ms,
        no_auto_hide=no_auto_hide,
        geometry=geometry,
    )
    res["topic"] = topic
    res["backend"] = getattr(be, "name", str(backend))
    res["sequence"] = seq
    return res


__all__ = [
    "EXPLAIN_ALLOWED_TYPES",
    "EXPLAIN_SKINS",
    "EXPLAIN_SYSTEM_PROMPT",
    "ExplainOverlaySession",
    "explain_topic",
    "list_explain_skins",
    "normalize_sequence",
    "resolve_explain_skin",
    "run_sequence",
    "sanitize_explain_elements",
]
