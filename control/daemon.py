"""Persistent hot Unix-socket daemon for sub-millisecond desktop control.

Keeping /dev/uinput virtual devices open inside a background daemon eliminates
device-creation overhead (0ms per click/move/type) and keeps the physical
human-takeover monitor armed whenever actions execute.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import statistics
import threading
import time

from . import __version__
from .display import get_focused_window_info
from .input_engine import AbortedByUser, InputEngine
from .takeover import TakeoverMonitor
from .talk_models import list_talk_models, set_talk_model
from .vision import DEFAULT_JPEG_QUALITY, DEFAULT_MAX_WIDTH, capture_frame

DEFAULT_SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "t3-chan-control.sock")
BUBBLE_SOCK = os.environ.get(
    "T3_CHAN_BUBBLE_SOCK",
    os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "t3-chan-bubble.sock"),
)


def _bubble_send(line: str) -> None:
    if not os.path.exists(BUBBLE_SOCK):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.15)
            s.connect(BUBBLE_SOCK)
            s.sendall((line.rstrip("\n") + "\n").encode("utf-8", errors="replace"))
    except OSError:
        pass


def _notify_bubble(text: str) -> None:
    _bubble_send(f"BOT {text}")


def _hide_bubble() -> None:
    _bubble_send("HIDE")


class ControlDaemon:
    """Line-delimited JSON-RPC Unix-socket server for desktop control."""

    def __init__(
        self,
        sock_path: str = DEFAULT_SOCK,
        dry_run: bool = False,
        enable_takeover: bool = True,
        max_actions_per_sec: float = 120.0,
    ):
        self.sock_path = sock_path
        self.dry_run = dry_run
        self.engine = InputEngine(dry_run=dry_run, max_actions_per_sec=max_actions_per_sec)
        self.takeover = TakeoverMonitor(
            on_takeover=self._on_takeover,
            enabled=enable_takeover and not dry_run,
        )
        self._srv: socket.socket | None = None
        self._stop = threading.Event()
        self._started_at = time.time()

    def _on_takeover(self, reason: str) -> None:
        self.engine.release_all()
        print(f"[t3-chan-control] HUMAN TAKEOVER: {reason}", flush=True)
        _notify_bubble("Yielded control back to you!")

    def handle_request(self, req: dict) -> dict:
        op = str(req.get("op", "")).lower().strip()
        if op == "ping":
            return {"ok": True, "pong": True, "version": __version__}

        if op == "status":
            geom = self.engine.refresh_geometry()
            return {
                "ok": True,
                "version": __version__,
                "dry_run": self.dry_run,
                "uptime_s": round(time.time() - self._started_at, 1),
                "takeover_aborted": self.takeover.abort_event.is_set(),
                "takeover_reason": self.takeover.last_reason,
                "takeover_count": self.takeover.takeover_count,
                "actions_executed": len(self.engine.history),
                "geometry": geom.to_dict(),
                "focused_window": get_focused_window_info(),
            }

        if op == "stop":
            self.takeover.trigger_manual_stop(str(req.get("reason", "stop command")))
            self.engine.release_all()
            return {"ok": True, "stopped": True}

        if op == "reset_takeover":
            self.takeover.abort_event.clear()
            self.takeover.last_reason = ""
            return {"ok": True}

        if op == "batch":
            actions = req.get("actions")
            if not isinstance(actions, list):
                return {"ok": False, "error": "'actions' must be a list"}
            if len(actions) > 100:
                return {"ok": False, "error": "Batch exceeds max 100 actions"}
            arm_takeover = not bool(req.get("ignore_takeover", False))
            if arm_takeover:
                self.takeover.arm()
            t0 = time.perf_counter()
            try:
                results = self.engine.execute_batch(
                    actions,
                    abort_event=self.takeover.abort_event if arm_takeover else None,
                )
                return {
                    "ok": True,
                    "results": results,
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            except AbortedByUser as e:
                return {
                    "ok": False,
                    "aborted_by_user": True,
                    "reason": self.takeover.last_reason or str(e),
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            except Exception as e:
                self.engine.release_all()
                return {"ok": False, "error": str(e)}
            finally:
                if arm_takeover:
                    self.takeover.disarm()

        if op == "screenshot":
            try:
                frame = capture_frame(
                    max_width=int(req.get("max_width", DEFAULT_MAX_WIDTH)),
                    jpeg_quality=int(req.get("quality", DEFAULT_JPEG_QUALITY)),
                    show_pointer=bool(req.get("show_pointer", True)),
                    draw_grid=bool(req.get("grid", False)),
                    save_path=req.get("save_path"),
                )
                resp = {
                    "ok": True,
                    "width": frame.width,
                    "height": frame.height,
                    "orig_width": frame.orig_width,
                    "orig_height": frame.orig_height,
                    "dhash": f"{frame.dhash:016x}",
                    "capture_ms": frame.capture_ms,
                    "backend": frame.backend,
                    "bytes": len(frame.jpeg_bytes),
                }
                if req.get("include_base64", False):
                    resp["image_b64"] = frame.to_base64()
                return resp
            except Exception as e:
                return {"ok": False, "error": str(e)}

        if op in ("draw", "draw_scheme"):
            try:
                overlay = self.engine.draw_overlay
                act = str(req.get("action") or "add").lower().strip()
                from_overlay = bool(req.get("from_overlay"))
                if act == "clear":
                    res = overlay.clear(from_overlay=from_overlay)
                    if from_overlay:
                        _hide_bubble()
                    return res
                if act == "undo":
                    return overlay.undo()
                if act == "redo":
                    return overlay.redo()
                if act == "hide":
                    return overlay.hide(from_overlay=from_overlay)
                if act == "show":
                    return overlay.show(from_overlay=from_overlay)
                if act == "pause_ttl":
                    return overlay.pause_ttl()
                if act == "remove":
                    element_id = req.get("element_id")
                    if element_id is None:
                        return {"ok": False, "error": "'element_id' is required for action 'remove'"}
                    return overlay.remove(str(element_id), save_path=req.get("save_path"))
                if act == "remove_group":
                    group = req.get("group")
                    if group is None:
                        return {"ok": False, "error": "'group' is required for action 'remove_group'"}
                    return overlay.remove_group(group, save_path=req.get("save_path"))

                elements = req.get("elements")
                if elements is None and "type" in req:
                    elements = [{
                        k: v for k, v in req.items()
                        if k not in (
                            "op", "action", "clear", "style", "panel", "ttl_ms",
                            "element_id", "group", "save_path", "mode", "explain_mode",
                            "skin", "animate", "duration_ms", "blocking", "persona_name", "avatar_model",
                        )
                    }]
                return overlay.draw_scheme(
                    elements=elements,
                    clear=bool(req.get("clear", False)),
                    style=req.get("style"),
                    panel=req.get("panel"),
                    coord_space=str(req.get("coord_space", "norm1000")),
                    ttl_ms=float(req["ttl_ms"]) if req.get("ttl_ms") is not None else None,
                    save_path=req.get("save_path"),
                    mode=str(req.get("mode") or "normal"),
                    explain_mode=bool(req.get("explain_mode", False)),
                    skin=req.get("skin"),
                    animate=bool(req.get("animate", False)),
                    duration_ms=float(req["duration_ms"]) if req.get("duration_ms") is not None else None,
                    blocking=bool(req.get("blocking", True)),
                    persona_name=req.get("persona_name"),
                    avatar_model=req.get("avatar_model"),
                )
            except Exception as e:
                return {"ok": False, "error": str(e)}

        if op in ("list_models", "models"):
            try:
                listed = list_talk_models()
                if isinstance(listed, dict):
                    fmt = str(req.get("format") or "").strip().lower()
                    if fmt == "overlay":
                        return {
                            "ok": bool(listed.get("ok", True)),
                            "current": listed.get("current"),
                            "overlay": listed.get("overlay", ""),
                        }
                    # Default response omits the duplicate overlay string so JSON clients
                    # get only the structured catalog.
                    listed.pop("overlay", None)
                return listed
            except Exception as e:
                return {"ok": False, "error": str(e)}

        if op == "set_model":
            try:
                res = set_talk_model(req.get("provider"), req.get("model"))
                if res.get("ok"):
                    _notify_bubble(f"Talk model: {res.get('label') or res.get('model') or 'project default'}")
                    # Keep this reply tiny. The avatar only reads `ok` and stops at 8KB,
                    # and the full catalog is one long line that used to be truncated.
                    return {
                        "ok": True,
                        "provider": res.get("provider") or "",
                        "model": res.get("model") or "",
                        "label": res.get("label") or "",
                        "thread_updated": bool(res.get("thread_updated")),
                        "thread_reset": bool(res.get("thread_reset")),
                    }
                return res
            except Exception as e:
                return {"ok": False, "error": str(e)}

        if op == "draw_clear":
            try:
                return self.engine.draw_scheme(action="clear")
            except Exception as e:
                return {"ok": False, "error": str(e)}

        if op == "benchmark":
            iters = max(5, min(200, int(req.get("iterations", 50))))
            samples: list[float] = []
            for i in range(iters):
                t0 = time.perf_counter()
                self.engine.move(500 + (i % 10), 500 + (i % 10), coord_space="norm1000", smooth=False)
                samples.append((time.perf_counter() - t0) * 1000.0)
            return {
                "ok": True,
                "scope": "input_dispatch_only",
                "note": (
                    "Benchmarks local input tool dispatch only (/dev/uinput kernel event injection); "
                    "does NOT include LLM thinking/planning before the tool is called, screen capture, or IPC round-trip."
                ),
                "iterations": iters,
                "dry_run": self.dry_run,
                "mean_ms": round(statistics.mean(samples), 4),
                "median_ms": round(statistics.median(samples), 4),
                "min_ms": round(min(samples), 4),
                "max_ms": round(max(samples), 4),
                "actions_per_min_est": int(60000.0 / max(0.05, statistics.mean(samples))),
            }

        return {"ok": False, "error": f"Unknown op: '{op}'"}

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(15.0)
            buf = b""
            while b"\n" not in buf and len(buf) < 1_048_576:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if not line:
                return
            try:
                req = json.loads(line)
                resp = self.handle_request(req) if isinstance(req, dict) else {"ok": False, "error": "Expected JSON object"}
            except ValueError as e:
                resp = {"ok": False, "error": f"Invalid JSON: {e}"}
            conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def serve_forever(self) -> None:
        os.makedirs(os.path.dirname(self.sock_path) or "/tmp", exist_ok=True)
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass

        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        self._srv.listen(32)
        self._srv.settimeout(0.5)
        self.takeover.start()

        print(
            f"[t3-chan-control] Listening on {self.sock_path} "
            f"(dry_run={self.dry_run}, compositor={self.engine.geometry.compositor}, "
            f"outputs={len(self.engine.geometry.outputs)})",
            flush=True,
        )

        def _on_sig(_signum, _frame):
            self._stop.set()

        try:
            signal.signal(signal.SIGTERM, _on_sig)
            signal.signal(signal.SIGINT, _on_sig)
        except ValueError:
            # Not in main thread (e.g., unit test server thread)
            pass

        try:
            while not self._stop.is_set():
                try:
                    conn, _ = self._srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        self.takeover.stop()
        self.engine.close()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


class ControlClient:
    """Thin Unix-socket client for t3-chan-control daemon."""

    def __init__(self, sock_path: str = DEFAULT_SOCK, timeout: float = 15.0):
        self.sock_path = sock_path
        self.timeout = timeout

    def is_running(self) -> bool:
        if not os.path.exists(self.sock_path):
            return False
        try:
            resp = self.call({"op": "ping"})
            return bool(resp.get("ok"))
        except OSError:
            return False

    def call(self, payload: dict) -> dict:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.sock_path)
            s.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return json.loads(buf.decode("utf-8", errors="replace"))
        finally:
            s.close()
