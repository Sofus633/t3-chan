#!/usr/bin/env python3
"""Comprehensive automated unittest suite for t3-chan v2.0 Pilot desktop control."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from control.daemon import ControlClient, ControlDaemon
from control.display import DesktopGeometry, OutputRect, _build_geometry
from control.draw_overlay import (
    EXPLAIN_ALLOWED_TYPES,
    DrawOverlay,
    parse_color,
    sanitize_explain_elements,
)
from control.explain import (
    ExplainOverlaySession,
    explain_topic,
    normalize_sequence,
    run_sequence,
)
from control.input_engine import ABS_MAX, AbortedByUser, InputEngine
from control.pilot_loop import (
    HttpVisionBackend,
    OllamaVisionBackend,
    StreamVisionBackend,
    T3CLIVisionBackend,
    VisionBackend,
    extract_json_object,
    resolve_backend,
    run_pilot_loop,
)
from control.takeover import EV_KEY, EV_REL, KEY_ESC, REL_X, REL_Y, TakeoverMonitor
from control.vision import (
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_WIDTH,
    HAS_PIL,
    Frame,
    ScreenStream,
    compute_dhash,
    draw_norm1000_grid,
    hamming_distance,
)


class ScriptedVisionBackend(VisionBackend):
    """Test-only deterministic vision backend (kept out of production control/pilot_loop.py)."""

    name = "scripted-test"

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


class TestDesktopGeometry(unittest.TestCase):
    def test_single_monitor_all_coord_spaces_and_clamping(self):
        out = OutputRect("DP-1", 0, 0, 1920, 1080, 1.0, True)
        geom = _build_geometry("niri", [out])
        self.assertEqual((geom.min_x, geom.min_y), (0, 0))
        self.assertEqual((geom.total_width, geom.total_height), (1920, 1080))

        # focused
        self.assertEqual(geom.to_uinput_abs(0, 0, "focused"), (0, 0))
        self.assertEqual(geom.to_uinput_abs(960, 540, "focused"), (round(ABS_MAX / 2), round(ABS_MAX / 2)))
        self.assertEqual(geom.to_uinput_abs(1920, 1080, "focused"), (ABS_MAX, ABS_MAX))
        # clamping
        self.assertEqual(geom.to_uinput_abs(-500, -100, "focused"), (0, 0))
        self.assertEqual(geom.to_uinput_abs(9999, 9999, "focused"), (ABS_MAX, ABS_MAX))

        # norm1000
        self.assertEqual(geom.to_uinput_abs(0, 0, "norm1000"), (0, 0))
        self.assertEqual(geom.to_uinput_abs(500, 500, "norm1000"), (round(ABS_MAX / 2), round(ABS_MAX / 2)))
        self.assertEqual(geom.to_uinput_abs(1000, 1000, "norm1000"), (ABS_MAX, ABS_MAX))
        self.assertEqual(geom.to_uinput_abs(-50, 1500, "norm1000"), (0, ABS_MAX))

        # norm1
        self.assertEqual(geom.to_uinput_abs(0.0, 0.0, "norm1"), (0, 0))
        self.assertEqual(geom.to_uinput_abs(0.5, 0.5, "norm1"), (round(ABS_MAX / 2), round(ABS_MAX / 2)))
        self.assertEqual(geom.to_uinput_abs(1.0, 1.0, "norm1"), (ABS_MAX, ABS_MAX))
        self.assertEqual(geom.to_uinput_abs(-0.5, 2.0, "norm1"), (0, ABS_MAX))

        # global
        self.assertEqual(geom.to_uinput_abs(960, 540, "global"), (round(ABS_MAX / 2), round(ABS_MAX / 2)))
        self.assertEqual(geom.to_uinput_abs(-100, 5000, "global"), (0, ABS_MAX))

    def test_negative_offset_dual_monitor_layout(self):
        # Left monitor: x=-1920..0, Right (focused) monitor: x=0..1920 => total width 3840
        left = OutputRect("HDMI-A-1", -1920, 0, 1920, 1080, 1.0, False)
        right = OutputRect("DP-1", 0, 0, 1920, 1080, 1.0, True)
        geom = _build_geometry("niri", [left, right])
        self.assertEqual(geom.min_x, -1920)
        self.assertEqual(geom.total_width, 3840)
        self.assertEqual(geom.total_height, 1080)
        self.assertEqual(geom.focused_output.name, "DP-1")

        # Focused monitor (0..1920) occupies the right half [ABS_MAX/2 .. ABS_MAX]
        half_x = int(round(0.5 * ABS_MAX))
        three_quarter_x = int(round(0.75 * ABS_MAX))
        mid_y = int(round(0.5 * ABS_MAX))

        self.assertEqual(geom.to_uinput_abs(0, 0, "focused"), (half_x, 0))
        self.assertEqual(geom.to_uinput_abs(960, 540, "focused"), (three_quarter_x, mid_y))
        self.assertEqual(geom.to_uinput_abs(1920, 1080, "focused"), (ABS_MAX, ABS_MAX))

        self.assertEqual(geom.to_uinput_abs(0, 0, "norm1000"), (half_x, 0))
        self.assertEqual(geom.to_uinput_abs(500, 500, "norm1000"), (three_quarter_x, mid_y))
        self.assertEqual(geom.to_uinput_abs(1000, 1000, "norm1000"), (ABS_MAX, ABS_MAX))

        self.assertEqual(geom.to_uinput_abs(0.0, 0.0, "norm1"), (half_x, 0))
        self.assertEqual(geom.to_uinput_abs(0.5, 0.5, "norm1"), (three_quarter_x, mid_y))
        self.assertEqual(geom.to_uinput_abs(1.0, 1.0, "norm1"), (ABS_MAX, ABS_MAX))

        # Global coordinates span -1920..1920
        self.assertEqual(geom.to_uinput_abs(-1920, 0, "global"), (0, 0))
        self.assertEqual(geom.to_uinput_abs(0, 540, "global"), (half_x, mid_y))
        self.assertEqual(geom.to_uinput_abs(1920, 1080, "global"), (ABS_MAX, ABS_MAX))
        # Clamping outside global bounds
        self.assertEqual(geom.to_uinput_abs(-9999, -500, "global"), (0, 0))
        self.assertEqual(geom.to_uinput_abs(9999, 9999, "global"), (ABS_MAX, ABS_MAX))


class TestInputEngineDryRun(unittest.TestCase):
    def setUp(self):
        self.geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 1920, 1080, 1.0, True)])
        self.engine = InputEngine(geometry=self.geom, dry_run=True)

    def tearDown(self):
        self.engine.close()

    def test_individual_operations(self):
        ux, uy = self.engine.move(500, 500, coord_space="norm1000", smooth=False)
        self.assertEqual((ux, uy), (round(ABS_MAX / 2), round(ABS_MAX / 2)))

        ux2, uy2 = self.engine.move(1000, 0, coord_space="norm1000", smooth=True, duration_ms=40.0)
        self.assertEqual((ux2, uy2), (ABS_MAX, 0))
        self.assertEqual((self.engine._last_ux, self.engine._last_uy), (ABS_MAX, 0))

        self.engine.click(500, 500, button="left", count=1, coord_space="norm1000")
        self.engine.click(500, 500, button="left", count=2, coord_space="norm1000")
        self.engine.click(500, 500, button="right", count=1, coord_space="norm1000")
        self.engine.drag(100, 100, 900, 900, button="left", coord_space="norm1000", duration_ms=32.0)
        self.assertEqual(self.engine._last_ux, round(0.9 * ABS_MAX))
        self.engine.scroll(dy=-3, dx=1, x=500, y=500, coord_space="norm1000")
        self.engine.key("ctrl+c")
        self.engine.type_text("Hello Pilot!")

    def test_execute_batch_all_ops(self):
        batch = [
            {"op": "move", "x": 100, "y": 200, "coord_space": "norm1000"},
            {"op": "move", "x": 300, "y": 400, "coord_space": "norm1000", "smooth": True, "duration_ms": 24},
            {"op": "move_rel", "dx": 10, "dy": -5},
            {"op": "click", "x": 500, "y": 500, "coord_space": "norm1000"},
            {"op": "double_click", "x": 500, "y": 500, "coord_space": "norm1000"},
            {"op": "right_click", "x": 500, "y": 500, "coord_space": "norm1000"},
            {"op": "drag", "x1": 100, "y1": 100, "x2": 200, "y2": 200, "coord_space": "norm1000", "duration_ms": 24},
            {"op": "scroll", "dy": -2, "dx": 0, "x": 500, "y": 500, "coord_space": "norm1000"},
            {"op": "key", "combo": "alt+tab"},
            {"op": "type", "text": "test 123"},
            {"op": "wait", "ms": 5},
        ]
        results = self.engine.execute_batch(batch)
        self.assertEqual(len(results), len(batch))
        self.assertEqual([r["op"] for r in results], [a["op"] for a in batch])
        self.assertEqual(len(self.engine.history), len(batch))

    def test_unknown_op_raises_value_error(self):
        with self.assertRaises(ValueError):
            self.engine.execute_batch([{"op": "teleport_to_mars"}])


class TestTakeoverMonitor(unittest.TestCase):
    def test_disarmed_ignores_all_events(self):
        reasons = []
        mon = TakeoverMonitor(on_takeover=reasons.append, mouse_move_threshold=16, enabled=False)
        self.assertFalse(mon.process_event(EV_REL, REL_X, 500, "test-mouse"))
        self.assertFalse(mon.process_event(EV_KEY, KEY_ESC, 1, "test-kbd"))
        self.assertFalse(mon.abort_event.is_set())
        self.assertEqual(reasons, [])

    def test_jitter_below_threshold_ignored_and_movement_triggers(self):
        reasons = []
        mon = TakeoverMonitor(on_takeover=reasons.append, mouse_move_threshold=16, enabled=False)
        mon.arm()
        # Small jitter below threshold (5 + 5 = 10 < 16)
        self.assertFalse(mon.process_event(EV_REL, REL_X, 5, "test-mouse"))
        self.assertFalse(mon.process_event(EV_REL, REL_Y, -5, "test-mouse"))
        self.assertFalse(mon.abort_event.is_set())
        # Reaching threshold (10 + 6 = 16 >= 16) triggers immediately
        self.assertTrue(mon.process_event(EV_REL, REL_X, 6, "test-mouse"))
        self.assertTrue(mon.abort_event.is_set())
        self.assertEqual(mon.takeover_count, 1)
        self.assertIn("mouse movement", reasons[0])

    def test_physical_button_and_esc_panic_key(self):
        reasons = []
        mon = TakeoverMonitor(on_takeover=reasons.append, enabled=False)

        mon.arm()
        self.assertTrue(mon.process_event(EV_KEY, 272, 1, "test-mouse"))
        self.assertTrue(mon.abort_event.is_set())
        self.assertIn("physical key/button 272", reasons[-1])

        mon.arm()
        self.assertTrue(mon.process_event(EV_KEY, KEY_ESC, 1, "test-kbd"))
        self.assertTrue(mon.abort_event.is_set())
        self.assertIn("ESC panic key", reasons[-1])

    def test_aborts_running_batch_mid_flight(self):
        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 1920, 1080, 1.0, True)])
        engine = InputEngine(geometry=geom, dry_run=True)
        mon = TakeoverMonitor(on_takeover=lambda _: engine.release_all(), enabled=False)
        mon.arm()

        batch = [{"op": "wait", "ms": 200}, {"op": "wait", "ms": 200}, {"op": "click", "x": 500, "y": 500}]

        def trigger_soon():
            time.sleep(0.03)
            mon.process_event(EV_KEY, KEY_ESC, 1, "test-kbd")

        t = threading.Thread(target=trigger_soon, daemon=True)
        t.start()
        t0 = time.perf_counter()
        with self.assertRaises(AbortedByUser):
            engine.execute_batch(batch, abort_event=mon.abort_event)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        t.join(timeout=1.0)
        self.assertLess(elapsed_ms, 180.0, "Abort should interrupt wait well before batch completes")
        self.assertTrue(mon.abort_event.is_set())
        engine.close()


@unittest.skipUnless(HAS_PIL, "Pillow (PIL) not installed")
class TestVisionHelpers(unittest.TestCase):
    def test_dhash_and_hamming_distance(self):
        from PIL import Image, ImageDraw

        # Horizontal gradient left->right vs right->left have maximally different dHash
        img_a = Image.new("RGB", (64, 64))
        img_b = Image.new("RGB", (64, 64))
        for x in range(64):
            for y in range(64):
                img_a.putpixel((x, y), (x * 4, x * 4, x * 4))
                img_b.putpixel((x, y), ((63 - x) * 4, (63 - x) * 4, (63 - x) * 4))

        ha = compute_dhash(img_a)
        ha2 = compute_dhash(img_a.copy())
        hb = compute_dhash(img_b)

        self.assertEqual(hamming_distance(ha, ha2), 0)
        self.assertGreater(hamming_distance(ha, hb), 30)

        # Drawing a grid preserves size and modifies pixels
        gridded = draw_norm1000_grid(img_a, step=200)
        self.assertEqual(gridded.size, img_a.size)
        self.assertNotEqual(gridded.tobytes(), img_a.tobytes())


class TestControlDaemonAndClient(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.sock_path = os.path.join(self.tmpdir.name, "control.sock")
        self.daemon = ControlDaemon(sock_path=self.sock_path, dry_run=True, enable_takeover=False)
        self.thread = threading.Thread(target=self.daemon.serve_forever, daemon=True)
        self.thread.start()
        self.client = ControlClient(sock_path=self.sock_path, timeout=5.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not self.client.is_running():
            time.sleep(0.02)
        self.assertTrue(self.client.is_running(), "Daemon did not start in time")

    def tearDown(self):
        self.daemon.shutdown()
        self.thread.join(timeout=2.0)
        self.tmpdir.cleanup()

    def test_daemon_rpc_endpoints(self):
        # ping
        r = self.client.call({"op": "ping"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["pong"])

        # status
        st = self.client.call({"op": "status"})
        self.assertTrue(st["ok"])
        self.assertTrue(st["dry_run"])
        self.assertIn("geometry", st)

        # batch
        b = self.client.call({
            "op": "batch",
            "actions": [
                {"op": "move", "x": 500, "y": 500, "coord_space": "norm1000"},
                {"op": "click", "x": 500, "y": 500, "coord_space": "norm1000"},
            ],
        })
        self.assertTrue(b["ok"])
        self.assertEqual(len(b["results"]), 2)

        # stop + reset_takeover
        stp = self.client.call({"op": "stop", "reason": "unit test"})
        self.assertTrue(stp["ok"])
        self.assertTrue(stp["stopped"])
        st2 = self.client.call({"op": "status"})
        self.assertTrue(st2["takeover_aborted"])

        rst = self.client.call({"op": "reset_takeover"})
        self.assertTrue(rst["ok"])
        st3 = self.client.call({"op": "status"})
        self.assertFalse(st3["takeover_aborted"])

        # benchmark (explicitly scoped to input dispatch only, excluding LLM thinking)
        bm = self.client.call({"op": "benchmark", "iterations": 10})
        self.assertTrue(bm["ok"])
        self.assertEqual(bm["scope"], "input_dispatch_only")
        self.assertIn("thinking", bm["note"].lower())
        self.assertEqual(bm["iterations"], 10)
        self.assertGreaterEqual(bm["mean_ms"], 0.0)

        # draw & draw_clear over RPC
        if HAS_PIL:
            dr = self.client.call({
                "op": "draw",
                "style": "excalidraw",
                "panel": True,
                "elements": [
                    {"type": "curved_arrow", "x1": 100, "y1": 100, "x2": 500, "y2": 300, "color": "rose", "label": "Click"},
                ],
            })
            self.assertTrue(dr["ok"])
            self.assertEqual(dr["elements"], 1)
            clr = self.client.call({"op": "draw_clear"})
            self.assertTrue(clr["ok"])
            self.assertEqual(clr["elements"], 0)

        # batch > 100 guard
        too_big = self.client.call({"op": "batch", "actions": [{"op": "wait", "ms": 1}] * 101})
        self.assertFalse(too_big["ok"])
        self.assertIn("100", too_big["error"])

        # invalid JSON error handling over raw socket
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3.0)
        try:
            s.connect(self.sock_path)
            s.sendall(b"{not valid json\n")
            data = s.recv(4096)
        finally:
            s.close()
        err = json.loads(data.decode("utf-8"))
        self.assertFalse(err["ok"])
        self.assertIn("Invalid JSON", err["error"])


class TestPilotLoop(unittest.TestCase):
    def test_extract_json_object_variants(self):
        plain = '{"done": true, "actions": []}'
        self.assertEqual(extract_json_object(plain), {"done": True, "actions": []})

        fenced = 'Sure, here is the plan:\n```json\n{"thought": "ok", "done": false, "actions": []}\n```\n'
        self.assertEqual(extract_json_object(fenced)["thought"], "ok")

        prose = 'Looking at screen... {"thought": "click", "done": true, "actions": []} Thanks!'
        self.assertEqual(extract_json_object(prose)["thought"], "click")

    def test_run_pilot_loop_happy_path(self):
        backend = ScriptedVisionBackend()
        res = run_pilot_loop(
            goal="Click the center button",
            backend=backend,
            max_steps=5,
            dry_run=True,
            skip_capture=True,
        )
        self.assertTrue(res.ok)
        self.assertTrue(res.done)
        self.assertFalse(res.aborted_by_user)
        self.assertEqual(len(res.steps), 2)
        self.assertEqual(res.steps[0]["actions"], 2)

    def test_run_pilot_loop_max_steps_limit(self):
        never_done = ScriptedVisionBackend(
            script=[
                {"thought": f"step {i}", "say": "", "done": False, "actions": [{"op": "move", "x": 100 + i, "y": 100, "coord_space": "norm1000"}]}
                for i in range(10)
            ]
        )
        res = run_pilot_loop(
            goal="Never finishing task",
            backend=never_done,
            max_steps=3,
            dry_run=True,
            skip_capture=True,
        )
        self.assertFalse(res.ok)
        self.assertFalse(res.done)
        self.assertIn("max_steps (3)", res.reason)
        self.assertEqual(len(res.steps), 3)

    def test_http_ollama_and_stream_vision_backends_over_loopback(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received: list[tuple[str, dict]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                received.append((self.path, body))
                if self.path == "/api/chat":
                    reply = {"message": {"content": json.dumps({"thought": "ollama ok", "done": True, "actions": []})}}
                else:
                    reply = {
                        "choices": [{
                            "message": {"content": json.dumps({"thought": "http ok", "done": True, "actions": []})}
                        }]
                    }
                raw = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            f1 = Frame(64, 64, 1920, 1080, b"\xff\xd8\xff\xd9", 0x0000000000000000, 1.0, "test", time.monotonic() - 0.5)
            f2 = Frame(64, 64, 1920, 1080, b"\xff\xd8\xff\xd9", 0xffffffffffffffff, 1.0, "test", time.monotonic())

            hb = HttpVisionBackend(f"http://127.0.0.1:{port}/v1/chat/completions", model="qwen2.5-vl")
            try:
                out = hb.plan("test", f2, [], {"title": "win"})
                self.assertTrue(out["done"])
            finally:
                hb.close()

            ob = OllamaVisionBackend(f"http://127.0.0.1:{port}/api/chat", model="qwen2.5vl:3b")
            try:
                out = ob.plan("test", f2, [], {"title": "win"})
                self.assertTrue(out["done"])
            finally:
                ob.close()

            stream = ScreenStream(fps=2.0, buffer_size=4)
            stream.push_frame(f1)
            stream.push_frame(f2)
            sb = StreamVisionBackend(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                model="qwen2.5-vl",
                max_frames=3,
                stream=stream,
            )
            try:
                out = sb.plan("watch video", f2, [], {"title": "win"})
                self.assertTrue(out["done"])
                # Verify both distinct keyframes were sent in the streaming request
                last_path, last_body = received[-1]
                self.assertEqual(last_path, "/v1/chat/completions")
                img_parts = [p for p in last_body["messages"][1]["content"] if p.get("type") == "image_url"]
                self.assertEqual(len(img_parts), 2)
            finally:
                sb.close()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_resolve_backend_rejects_removed_names(self):
        for removed in ("openai", "gemini", "mock"):
            with self.assertRaises(ValueError):
                resolve_backend(removed)
        self.assertIsInstance(resolve_backend("t3"), T3CLIVisionBackend)


@unittest.skipUnless(HAS_PIL, "Pillow (PIL) not installed")
class TestDrawOverlay(unittest.TestCase):
    def test_draw_scheme_primitives_arrows_images_panel_and_undo(self):
        from PIL import Image

        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 800, 600, 1.0, True)])
        overlay = DrawOverlay(geometry=geom, dry_run=True)
        with tempfile.TemporaryDirectory() as td:
            sample_img = os.path.join(td, "badge.png")
            Image.new("RGBA", (64, 64), (30, 180, 255, 255)).save(sample_img)
            out_png = os.path.join(td, "overlay.png")

            self.assertEqual(parse_color("#0f8"), (0, 255, 136, 245))
            self.assertEqual(parse_color("red", opacity=0.5)[3], 128)

            res = overlay.draw_scheme(
                elements=[
                    {"type": "line", "x1": 50, "y1": 100, "x2": 200, "y2": 100, "color": "cyan", "dashed": True},
                    {"type": "arrow", "x1": 100, "y1": 200, "x2": 350, "y2": 250, "color": "rose", "label": "Step 1"},
                    {"type": "double_arrow", "x1": 100, "y1": 320, "x2": 350, "y2": 320, "color": "orange", "head": "open"},
                    {"type": "curved_arrow", "x1": 400, "y1": 150, "x2": 650, "y2": 350, "color": "green", "label": "Curved"},
                    {"type": "elbow_arrow", "x1": 400, "y1": 450, "x2": 700, "y2": 520, "color": "purple", "head": "diamond"},
                    {"type": "callout", "x1": 200, "y1": 500, "x2": 350, "y2": 420, "color": "blue", "label": "Look here"},
                    {"type": "rect", "x1": 500, "y1": 100, "x2": 700, "y2": 220, "color": "yellow", "fill": "yellow"},
                    {"type": "circle", "x": 600, "y": 400, "r": 35, "color": "pink"},
                    {"type": "highlight", "x1": 50, "y1": 700, "x2": 300, "y2": 760},
                    {"type": "target", "x": 500, "y": 500, "color": "red", "label": "Target"},
                    {"type": "badge", "x": 120, "y": 120, "text": "1", "color": "indigo"},
                    {"type": "text", "x": 50, "y": 820, "text": "Agent Note", "color": "white"},
                    {"type": "image", "path": sample_img, "x": 750, "y": 650, "w": 120, "caption": "Preview"},
                ],
                style="excalidraw",
                panel=True,
                save_path=out_png,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["elements"], 13)
            self.assertTrue(os.path.isfile(out_png))
            rendered = Image.open(out_png)
            self.assertEqual(rendered.size, (800, 600))
            # Verify non-transparent pixels exist
            self.assertGreater(rendered.getchannel("A").getbbox()[2], 0)

            # Undo -> empty, Redo -> 13 elements, Clear -> 0
            u = overlay.undo()
            self.assertTrue(u["undone"])
            self.assertEqual(u["elements"], 0)
            r = overlay.redo()
            self.assertTrue(r["redone"])
            self.assertEqual(r["elements"], 13)
            c = overlay.clear()
            self.assertEqual(c["elements"], 0)
            overlay.close()


class TestAccessibilityTypeToTalk(unittest.TestCase):
    def test_parse_type_combo_and_resolve_binding(self):
        import importlib.machinery
        import importlib.util

        ptt_path = os.path.join(REPO_ROOT, "bin", "t3-chan-ptt")
        loader = importlib.machinery.SourceFileLoader("t3_chan_ptt_mod", ptt_path)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        mods, code, label = mod.parse_type_combo("super+shift+t")
        self.assertEqual(mods, frozenset({"super", "shift"}))
        self.assertEqual(code, 20)
        self.assertEqual(label, "Shift+Super+T")

        mods2, code2, label2 = mod.parse_type_combo("f9")
        self.assertEqual(mods2, frozenset())
        self.assertEqual(code2, 67)
        self.assertEqual(label2, "F9")

        enabled, rmods, rcode, rlabel = mod.resolve_type_binding({"TYPE_INPUT_ENABLED": "1", "TYPE_COMBO": "ctrl+alt+t"})
        self.assertTrue(enabled)
        self.assertEqual(rmods, frozenset({"ctrl", "alt"}))
        self.assertEqual(rcode, 20)
        self.assertIn("T", rlabel)

        dis, _, _, _ = mod.resolve_type_binding({"TYPE_INPUT_ENABLED": "0", "TYPE_COMBO": "f9"})
        self.assertFalse(dis)


class TestVoiceCommandRouting(unittest.TestCase):
    def _parse(self, utterance: str) -> tuple[str, str]:
        script = f'source "{os.path.join(REPO_ROOT, "bin", "t3-chan")}" >/dev/null 2>&1 || true'
        # Call parse_voice_command by sourcing only its definition via python extraction or bash function
        cmd = [
            "bash",
            "-c",
            f'eval "$(sed -n "/^parse_voice_command()/,/^}}/p" "{os.path.join(REPO_ROOT, "bin", "t3-chan")}")"; parse_voice_command "$1"',
            "--",
            utterance,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        lines = res.stdout.splitlines()
        return (lines[0] if lines else "", "\n".join(lines[1:]))

    def test_stop_control_commands(self):
        for phrase in ("stop control", "Hey, stop moving!", "hands off", "arrête le contrôle"):
            kind, _ = self._parse(phrase)
            self.assertEqual(kind, "STOP_CONTROL", f"Failed for: {phrase}")

    def test_control_commands_require_explicit_prefix(self):
        for phrase, expected_goal in (
            ("pilot open settings", "open settings"),
            ("Hey desktop control click the submit button", "click the submit button"),
            ("control desktop scroll down", "scroll down"),
            ("control my screen open terminal", "open terminal"),
        ):
            kind, rest = self._parse(phrase)
            self.assertEqual(kind, "CONTROL", f"Failed for: {phrase}")
            self.assertEqual(rest, expected_goal)

        # Normal coding questions must NOT be hijacked
        for normal in (
            "click on the login button in our React test",
            "how do I control a subprocess in Python?",
            "write a function to stop the server",
        ):
            kind, _ = self._parse(normal)
            self.assertEqual(kind, "KEEP", f"Incorrectly hijacked: {normal}")

    def test_explain_and_clear_draw_voice_commands(self):
        for phrase, expected_rest in (
            ("explanation mode how the event loop works", "how the event loop works"),
            ("Hey explain mode show the data flow", "show the data flow"),
            ("explain on screen why this query is slow", "why this query is slow"),
            ("mode explication montre le pipeline", "montre le pipeline"),
            ("explique sur l'écran comment ça marche", "comment ça marche"),
        ):
            kind, rest = self._parse(phrase)
            self.assertEqual(kind, "EXPLAIN", f"Failed for: {phrase}")
            self.assertEqual(rest, expected_rest)

        for phrase in ("clear drawings", "clear the screen", "clear screen", "efface le dessin", "efface l'écran"):
            kind, _ = self._parse(phrase)
            self.assertEqual(kind, "CLEAR_DRAW", f"Failed for: {phrase}")

        # Asking for an explanation uses visual Explanation Mode on every model.
        for phrase, expected_rest in (
            ("explain closures in JavaScript", "closures in JavaScript"),
            ("can you explain why this unit test failed?", "why this unit test failed?"),
            ("Okay, can you please explain a linker list", "a linker list"),
            ("please explain a linked list", "a linked list"),
            ("explique-moi la différence entre let et const", "la différence entre let et const"),
            ("peux-tu expliquer une liste chaînée", "une liste chaînée"),
        ):
            kind, rest = self._parse(phrase)
            self.assertEqual(kind, "EXPLAIN", f"Failed for: {phrase}")
            self.assertEqual(rest, expected_rest)

        # Mentioning explain inside another task must NOT hijack into EXPLAIN
        for normal in (
            "write a function that explains closures",
            "don't explain, just fix the bug",
            "add an explanation of the API to the README",
        ):
            kind, _ = self._parse(normal)
            self.assertEqual(kind, "KEEP", f"Incorrectly hijacked: {normal}")


@unittest.skipUnless(HAS_PIL, "Pillow (PIL) not installed")
class TestExplanationMode(unittest.TestCase):
    def test_sanitize_explain_elements_strict_basic_shapes(self):
        mixed = [
            {"type": "line", "x1": 100, "y1": 100, "x2": 300, "y2": 100, "color": "cyan", "label": "Drop me", "group": "g1"},
            {"type": "arrow", "x1": 100, "y1": 200, "x2": 400, "y2": 200, "arrow_size": 18, "caption": "No"},
            {"type": "circle", "x": 500, "y": 500, "r": 50, "fill": "blue", "fill_opacity": 0.4, "bg": "black", "id": "c1"},
            {"type": "rect", "x1": 200, "y1": 200, "x2": 400, "y2": 350, "background": "red", "panel": True, "shadow_card": True},
            {"type": "text", "x": 100, "y": 100, "text": "UI card"},
            {"type": "label", "x": 100, "y": 100, "text": "Pill"},
            {"type": "callout", "x1": 100, "y1": 100, "x2": 200, "y2": 200, "label": "Callout"},
            {"type": "badge", "x": 100, "y": 100, "text": "1"},
            {"type": "image", "path": "/tmp/a.png", "x": 10, "y": 10},
            {"type": "highlight", "x1": 10, "y1": 10, "x2": 50, "y2": 50},
            {"type": "unknown_widget", "x": 10, "y": 10},
            "not-a-dict",
        ]
        cleaned = sanitize_explain_elements(mixed)
        self.assertEqual([e["type"] for e in cleaned], ["line", "arrow", "circle", "rect"])
        for el in cleaned:
            for forbidden in ("label", "text", "caption", "fill", "bg", "background", "panel", "shadow_card", "fill_opacity"):
                self.assertNotIn(forbidden, el)
        self.assertEqual(cleaned[0]["group"], "g1")
        self.assertEqual(cleaned[1]["arrow_size"], 18)
        self.assertEqual(cleaned[2]["id"], "c1")

        # Model mistakes that used to blank the screen: from/to, 0..1 coords, stacked writes.
        repaired = sanitize_explain_elements([
            {"type": "write", "text": "A"},
            {"type": "arrow", "from": [0, 0], "to": [1, 0]},
            {"type": "write", "text": "B"},
        ])
        self.assertEqual([e["type"] for e in repaired], ["write", "arrow", "write"])
        self.assertNotEqual((repaired[0]["x"], repaired[0]["y"]), (repaired[2]["x"], repaired[2]["y"]))
        self.assertEqual(repaired[1]["x1"], 220.0)
        self.assertEqual(repaired[1]["x2"], 780.0)
        self.assertGreaterEqual(repaired[1]["y1"], 300.0)
        self.assertLessEqual(repaired[1]["y1"], 900.0)
        self.assertNotIn("from", repaired[1])
        self.assertNotIn("to", repaired[1])

        # Verify all EXPLAIN_ALLOWED_TYPES survive sanitization (write/handwrite require text)
        all_allowed = [
            {"type": t, "x": 100, "y": 100, **({"text": "ok", "fill": "red", "panel": True} if t in ("write", "handwrite") else {})}
            for t in EXPLAIN_ALLOWED_TYPES
        ]
        sanitized_all = sanitize_explain_elements(all_allowed)
        self.assertEqual(len(sanitized_all), len(EXPLAIN_ALLOWED_TYPES))
        write_els = [e for e in sanitized_all if e["type"] in ("write", "handwrite")]
        self.assertEqual(len(write_els), 2)
        for we in write_els:
            self.assertEqual(we["text"], "ok")
            self.assertNotIn("fill", we)
            self.assertNotIn("panel", we)
        # Empty write is dropped cleanly
        self.assertEqual(sanitize_explain_elements([{"type": "write", "x": 100, "y": 100, "text": "   "}]), [])

    def test_circle_aspect_ratio_is_true_circle_on_widescreen(self):
        from PIL import Image

        # 16:9 widescreen canvas (1600x900)
        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 1600, 900, 1.0, True)])
        overlay = DrawOverlay(geometry=geom, dry_run=True)
        try:
            # norm1000 circle
            overlay.draw_scheme(
                elements=[{"type": "circle", "x": 500, "y": 500, "r": 100, "color": "cyan", "width": 4}],
                clear=True,
                style="clean",
                mode="explain",
            )
            img = overlay.render()
            bbox = img.getchannel("A").getbbox()
            self.assertIsNotNone(bbox)
            bw = bbox[2] - bbox[0]
            bh = bbox[3] - bbox[1]
            # True circle: bounding width and height stay nearly equal (not 1.78x widescreen oval!)
            self.assertLess(abs(bw - bh) / float(max(bw, bh)), 0.14, f"Circle squashed on 16:9 canvas: {bw}x{bh}")
            # Center pixel must be completely transparent (no fill card!)
            self.assertEqual(img.getpixel((800, 450))[3], 0)

            # norm1 circle
            overlay.draw_scheme(
                elements=[{"type": "circle", "x": 0.5, "y": 0.5, "r": 0.1, "color": "amber", "width": 4}],
                clear=True,
                coord_space="norm1",
                style="clean",
                mode="explain",
            )
            bbox2 = overlay.render().getchannel("A").getbbox()
            bw2, bh2 = bbox2[2] - bbox2[0], bbox2[3] - bbox2[1]
            self.assertLess(abs(bw2 - bh2) / float(max(bw2, bh2)), 0.14)

            # focused pixel circle
            overlay.draw_scheme(
                elements=[{"type": "circle", "x": 400, "y": 400, "r": 60, "color": "rose", "width": 4}],
                clear=True,
                coord_space="focused",
                style="clean",
                mode="explain",
            )
            bbox3 = overlay.render().getchannel("A").getbbox()
            bw3, bh3 = bbox3[2] - bbox3[0], bbox3[3] - bbox3[1]
            self.assertLess(abs(bw3 - bh3) / float(max(bw3, bh3)), 0.14)
        finally:
            overlay.close()

    def test_explain_mode_forces_no_panel_adds_halo_and_supports_remove_group(self):
        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 800, 600, 1.0, True)])
        overlay = DrawOverlay(geometry=geom, dry_run=True)
        try:
            res = overlay.draw_scheme(
                elements=[
                    {"type": "line", "x1": 200, "y1": 500, "x2": 600, "y2": 500, "color": "white", "width": 4, "group": "g1", "label": "Ignored"},
                    {"type": "rect", "x1": 200, "y1": 200, "x2": 400, "y2": 350, "color": "cyan", "fill": "blue", "group": "g2"},
                    {"type": "text", "x": 100, "y": 100, "text": "Should drop", "group": "g1"},
                    {"type": "callout", "x1": 100, "y1": 100, "x2": 200, "y2": 200, "label": "Drop"},
                ],
                style="clean",
                panel=True,  # Must be forced False in explain mode
                mode="explain",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "explain")
            self.assertFalse(res["panel"])
            self.assertFalse(overlay.show_panel)
            self.assertEqual(res["elements"], 2)

            img = overlay.render()
            # Top center edit-panel area must remain completely transparent (no panel HUD)
            self.assertEqual(img.getpixel((400, 25))[3], 0)
            # Center of rect must remain transparent (fill stripped)
            self.assertEqual(img.getpixel((240, 165))[3], 0)
            # Organic bowed line near y=300 (500/1000 * 600): bright white stroke + dark halo in column x=320
            col_pixels = [img.getpixel((320, yy)) for yy in range(270, 331)]
            has_bright_stroke = any(px[3] > 200 and px[0] > 200 for px in col_pixels)
            has_dark_halo = any(px[3] > 20 and px[0] < 90 and px[1] < 90 for px in col_pixels)
            self.assertTrue(has_bright_stroke, "Expected bright organic line stroke near y=300")
            self.assertTrue(has_dark_halo, "Expected dark readability halo adjacent to stroke")

            # Remove group g1 -> only g2 remains
            rg = overlay.remove_group("g1")
            self.assertTrue(rg["ok"])
            self.assertEqual(rg["removed"], 1)
            self.assertEqual(rg["elements"], 1)
            self.assertEqual(overlay.elements[0]["group"], "g2")

            # Subsequent normal mode draw still allows text + panel (no sticky explain mode)
            norm = overlay.draw_scheme(
                elements=[{"type": "text", "x": 100, "y": 100, "text": "Normal text"}],
                clear=True,
                panel=True,
            )
            self.assertEqual(norm["mode"], "normal")
            self.assertTrue(norm["panel"])
            self.assertEqual(norm["elements"], 1)
        finally:
            overlay.close()

    def test_daemon_rpc_explain_mode_and_remove_group(self):
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "ctl.sock")
            daemon = ControlDaemon(sock_path=sock, dry_run=True, enable_takeover=False)
            t = threading.Thread(target=daemon.serve_forever, daemon=True)
            t.start()
            client = ControlClient(sock_path=sock, timeout=5.0)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not client.is_running():
                time.sleep(0.02)
            self.assertTrue(client.is_running())
            try:
                r1 = client.call({
                    "op": "draw",
                    "mode": "explain",
                    "panel": True,
                    "style": "clean",
                    "elements": [
                        {"type": "circle", "x": 300, "y": 300, "r": 45, "color": "cyan", "group": "intro", "id": "c-intro"},
                        {"type": "arrow", "x1": 350, "y1": 300, "x2": 600, "y2": 300, "color": "amber", "group": "flow", "id": "a-flow"},
                        {"type": "text", "x": 100, "y": 100, "text": "Drop me"},
                    ],
                })
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["mode"], "explain")
                self.assertFalse(r1["panel"])
                self.assertEqual(r1["elements"], 2)

                r2 = client.call({"op": "draw", "action": "remove_group", "group": "intro"})
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["removed"], 1)
                self.assertEqual(r2["elements"], 1)

                r3 = client.call({"op": "draw", "action": "remove", "element_id": "a-flow"})
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["removed"], 1)
                self.assertEqual(r3["elements"], 0)

                # ExplainOverlaySession talking to live ControlDaemon
                with ExplainOverlaySession(sock_path=sock, dry_run=False, prefer_daemon=True) as sess:
                    self.assertTrue(sess.using_daemon)
                    sess.start(clear_on_start=True)
                    s1 = sess.apply_step({
                        "say": "Step 1",
                        "draw": [{"type": "circle", "x": 300, "y": 300, "r": 40, "group": "s1"}],
                    }, step_index=1)
                    self.assertTrue(s1["ok"])
                    self.assertEqual(s1["elements"], 1)
                    s2 = sess.apply_step({
                        "say": "Step 2",
                        "remove_group": ["s1"],
                        "draw": [{"type": "line", "x1": 100, "y1": 100, "x2": 500, "y2": 500}],
                    }, step_index=2)
                    self.assertTrue(s2["ok"])
                    self.assertEqual(s2["elements"], 1)
                    sess.finish(clear_on_end=True)
                    self.assertEqual(len(daemon.engine.draw_overlay.elements), 0)
            finally:
                daemon.shutdown()
                t.join(timeout=2.0)

    def test_normalize_sequence_and_session_frames_and_run_sequence(self):
        from PIL import Image

        seq = normalize_sequence([
            {
                "say": "Step one",
                "draw": [
                    {"type": "circle", "x": 300, "y": 400, "r": 50, "color": "cyan", "fill": "blue", "group": "s1"},
                    {"type": "badge", "x": 100, "y": 100, "text": "1"},
                ],
            },
            {
                "say": "Step two",
                "remove_group": "s1",
                "draw": [
                    {"type": "curved_arrow", "x1": 300, "y1": 400, "x2": 700, "y2": 400, "color": "amber", "label": "No pill"},
                ],
                "pause_ms": 0,
            },
        ])
        self.assertEqual(seq["style"], "clean")
        self.assertEqual(seq["coord_space"], "norm1000")
        self.assertTrue(seq["clear_on_start"])
        self.assertFalse(seq["clear_on_end"])
        self.assertEqual(seq["end_ttl_ms"], 5000)
        self.assertEqual(len(seq["steps"]), 2)
        self.assertEqual(len(seq["steps"][0]["draw"]), 1)
        self.assertNotIn("fill", seq["steps"][0]["draw"][0])
        self.assertEqual(seq["steps"][1]["remove_group"], ["s1"])
        self.assertNotIn("label", seq["steps"][1]["draw"][0])

        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 800, 600, 1.0, True)])
        with tempfile.TemporaryDirectory() as td:
            frames_dir = os.path.join(td, "frames")
            res = run_sequence(
                seq,
                use_tts=False,
                dry_run=True,
                save_frames_dir=frames_dir,
                geometry=geom,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["steps_run"], 2)
            self.assertEqual(res["elements_drawn"], 2)
            self.assertEqual(len(res["frames"]), 2)
            for fp in res["frames"]:
                self.assertTrue(os.path.isfile(fp))
                im = Image.open(fp)
                self.assertEqual(im.size, (800, 600))
                self.assertIsNotNone(im.getchannel("A").getbbox())

    def test_run_sequence_delegates_to_tts_bin(self):
        with tempfile.TemporaryDirectory() as td:
            capture_file = os.path.join(td, "captured.json")
            fake_tts = os.path.join(td, "fake-tts")
            with open(fake_tts, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env python3\n"
                    "import json, sys\n"
                    "idx = sys.argv.index('--sequence')\n"
                    "data = json.load(open(sys.argv[idx + 1]))\n"
                    f"json.dump({{'argv': sys.argv[1:], 'seq': data}}, open({capture_file!r}, 'w'))\n"
                )
            os.chmod(fake_tts, 0o755)

            res = run_sequence(
                {
                    "steps": [
                        {
                            "say": "Look at this circle.",
                            "draw": [
                                {"type": "circle", "x": 400, "y": 400, "r": 50, "fill": "red"},
                                {"type": "text", "x": 100, "y": 100, "text": "Dropped"},
                            ],
                        }
                    ]
                },
                use_tts=True,
                tts_bin=fake_tts,
                dry_run=False,
                clear_on_end=True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["tts"])
            self.assertEqual(res["steps_run"], 1)
            self.assertEqual(res["elements_drawn"], 1)

            with open(capture_file, encoding="utf-8") as cf:
                captured = json.load(cf)
            self.assertIn("--sequence", captured["argv"])
            self.assertTrue(captured["seq"]["clear_on_end"])
            self.assertEqual(len(captured["seq"]["steps"][0]["draw"]), 1)
            self.assertNotIn("fill", captured["seq"]["steps"][0]["draw"][0])

    def test_explain_topic_with_scripted_vision_backend(self):
        class ExplainBackend(VisionBackend):
            name = "scripted-explain"

            def plan(self, goal, frame, history, window_info):
                return {
                    "style": "clean",
                    "steps": [
                        {
                            "say": "Here is the input.",
                            "draw": [
                                {"type": "circle", "x": 250, "y": 300, "r": 40, "color": "cyan"},
                                {"type": "callout", "x1": 100, "y1": 100, "x2": 200, "y2": 200, "label": "Drop"},
                            ],
                        },
                        {
                            "say": "And it flows right here.",
                            "draw": [{"type": "arrow", "x1": 300, "y1": 300, "x2": 650, "y2": 300, "color": "amber"}],
                        },
                    ],
                }

        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 800, 600, 1.0, True)])
        res = explain_topic(
            "data flow",
            backend=ExplainBackend(),
            use_tts=False,
            dry_run=True,
            skip_capture=True,
            geometry=geom,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["topic"], "data flow")
        self.assertEqual(res["steps_run"], 2)
        self.assertEqual(res["elements_drawn"], 2)
        self.assertEqual(len(res["sequence"]["steps"][0]["draw"]), 1)

    def test_cli_explain_and_draw_subcommands(self):
        ctl = os.path.join(REPO_ROOT, "bin", "t3-chan-control")
        seq_json = json.dumps({
            "steps": [
                {"say": "First", "draw": [{"type": "circle", "x": 300, "y": 300, "r": 40, "color": "cyan", "group": "g1"}]},
                {"say": "Second", "remove_group": "g1", "draw": [{"type": "arrow", "x1": 300, "y1": 300, "x2": 600, "y2": 300, "color": "rose"}]},
            ]
        })
        with tempfile.TemporaryDirectory() as td:
            frames_dir = os.path.join(td, "cli_frames")
            r = subprocess.run(
                [ctl, "--dry-run", "explain", "--json", seq_json, "--frames-dir", frames_dir],
                capture_output=True, text=True, check=True,
            )
            out = json.loads(r.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["steps_run"], 2)
            self.assertEqual(len(out["frames"]), 2)

            # --file mode with --dry-run placed after explain
            seq_file = os.path.join(td, "seq.json")
            with open(seq_file, "w", encoding="utf-8") as f:
                f.write(seq_json)
            r_file = subprocess.run(
                [ctl, "explain", "--dry-run", "--file", seq_file, "--clear-on-end"],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(r_file.stdout)["ok"])

            # --stdin mode
            r_stdin = subprocess.run(
                [ctl, "explain", "--dry-run", "--stdin"],
                input=seq_json, capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(r_stdin.stdout)["ok"])

            # explain clear
            r_clr = subprocess.run(
                [ctl, "--dry-run", "explain", "clear"],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(r_clr.stdout)["ok"])

            # draw scheme --explain sanitizes disallowed shapes and forces panel=False
            mixed_scheme = json.dumps([
                {"type": "arrow", "x1": 100, "y1": 100, "x2": 400, "y2": 200, "color": "cyan", "label": "Strip"},
                {"type": "text", "x": 100, "y": 100, "text": "Drop"},
            ])
            r_sch = subprocess.run(
                [ctl, "--dry-run", "draw", "--panel", "scheme", "--explain", mixed_scheme],
                capture_output=True, text=True, check=True,
            )
            sch_out = json.loads(r_sch.stdout)
            self.assertTrue(sch_out["ok"])
            self.assertEqual(sch_out["mode"], "explain")
            self.assertFalse(sch_out["panel"])
            self.assertEqual(sch_out["elements"], 1)

            # draw remove & draw remove-group
            r_rem = subprocess.run([ctl, "--dry-run", "draw", "remove", "el-1"], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(r_rem.stdout)["ok"])
            r_rg = subprocess.run([ctl, "--dry-run", "draw", "remove-group", "g1"], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(r_rg.stdout)["ok"])

            # explain skins CLI
            r_sk = subprocess.run([ctl, "--dry-run", "explain", "skins"], capture_output=True, text=True, check=True)
            sk_out = json.loads(r_sk.stdout)
            self.assertTrue(sk_out["ok"])
            self.assertIn("witch", [s["name"] for s in sk_out["skins"]])

    def test_persona_skins_handwriting_and_progressive_tracing(self):
        from control.explain_skins import EXPLAIN_SKINS, resolve_explain_skin
        from control.handwriting import text_to_handwriting_strokes

        # Persona / avatar auto-resolution
        self.assertEqual(resolve_explain_skin("auto", avatar_model="Mao", query_waifuland=False).name, "witch")
        self.assertEqual(resolve_explain_skin("auto", avatar_model="Hiyori", query_waifuland=False).name, "chalk")
        self.assertEqual(resolve_explain_skin("auto", avatar_model="Haru", query_waifuland=False).name, "ink")
        self.assertEqual(resolve_explain_skin("auto", avatar_model="Rice", query_waifuland=False).name, "celestial")
        self.assertEqual(resolve_explain_skin("auto", persona_name="CyberBot", query_waifuland=False).name, "neon")
        self.assertEqual(resolve_explain_skin("chalk", avatar_model="Mao", query_waifuland=False).name, "chalk")
        self.assertIn("witch", EXPLAIN_SKINS)

        # Single-line handwriting produces non-empty organic strokes
        strokes = text_to_handwriting_strokes("root -> 10", 400.0, 200.0, size=34.0)
        self.assertGreater(len(strokes), 5)

        geom = _build_geometry("niri", [OutputRect("DP-1", 0, 0, 1200, 800, 1.0, True)])
        overlay = DrawOverlay(geometry=geom, dry_run=True)
        try:
            active_els = [
                {"type": "arrow", "x1": 200, "y1": 250, "x2": 750, "y2": 250, "color": "magic", "width": 5, "_explain": True},
                {"type": "write", "x": 480, "y": 170, "text": "root", "size": 36, "color": "gold", "_explain": True},
            ]
            # Progressive trace grows monotonically in visible pixel area
            f20 = overlay.render_trace_frame(active_els, 0.20, skin="witch", frame_time=0.2, show_tip=True)
            f60 = overlay.render_trace_frame(active_els, 0.60, skin="witch", frame_time=0.6, show_tip=True)
            f100 = overlay.render_trace_frame(active_els, 1.00, skin="witch", frame_time=1.0, show_tip=False)

            nz20 = sum(1 for a in f20.getchannel("A").tobytes() if a > 0)
            nz60 = sum(1 for a in f60.getchannel("A").tobytes() if a > 0)
            nz100 = sum(1 for a in f100.getchannel("A").tobytes() if a > 0)
            self.assertGreater(nz20, 100)
            self.assertGreater(nz60, nz20)
            self.assertGreater(nz100, nz60)

            # Verify floating handwriting has no solid rectangular background card around it
            # Corners right next to the text should remain transparent
            self.assertEqual(f100.getpixel((10, 10))[3], 0)

            # Verify organic arrow actually bows off the rigid straight horizontal chord y=200 (250/1000*800)
            arrow_strokes = overlay._element_to_organic_strokes(active_els[0], EXPLAIN_SKINS["witch"])
            shaft_ys = [pt[1] for pt in arrow_strokes[0].points]
            self.assertGreater(max(abs(yy - 200.0) for yy in shaft_ys), 3.0)

            # Regression test: dashed organic ellipse/rect/curved_arrow never hit float-mod loop
            dashed_els = [
                {"type": "ellipse", "cx": 705, "cy": 505, "rx": 155, "ry": 225, "color": "violet", "width": 3, "dashed": True, "_explain": True},
                {"type": "rect", "x1": 195, "y1": 385, "x2": 465, "y2": 735, "color": "cyan", "width": 3, "dashed": True, "_explain": True},
            ]
            fdash = overlay.render_trace_frame(dashed_els, 1.0, skin="witch", frame_time=1.0, show_tip=False)
            self.assertIsNotNone(fdash.getchannel("A").getbbox())
        finally:
            overlay.close()

    def test_talk_model_catalog_and_config_roundtrip(self):
        from control.talk_models import catalog_entries, list_talk_models, model_key, set_talk_model

        rows = catalog_entries(
            current={"provider": "grok", "model": "grok-4.6"},
            enabled={"grok", "cursor"},
        )
        keys = [r["key"] for r in rows]
        self.assertIn("default", keys)
        self.assertIn("grok/grok-4.6", keys)
        self.assertIn("cursor/grok-4.6", keys)
        self.assertNotIn("antigravity/gemini-4-neon", keys)
        self.assertTrue(next(r for r in rows if r["key"] == "grok/grok-4.6")["current"])
        self.assertEqual(model_key("opencode", "opencode/big-pickle"), "opencode/opencode/big-pickle")

        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "config")
            state = os.path.join(td, "state")
            os.makedirs(state, exist_ok=True)
            thread = os.path.join(state, "t3-chan", "current_thread")
            os.makedirs(os.path.dirname(thread), exist_ok=True)
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('T3_PROVIDER=""\nT3_MODEL=""\n')
            with open(thread, "w", encoding="utf-8") as f:
                f.write("mcp:old-thread\n")
            cache = os.path.join(td, "t3home", "caches")
            os.makedirs(cache, exist_ok=True)
            with open(os.path.join(cache, "grok.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "models": [{
                        "slug": "grok-4.6",
                        "capabilities": {"optionDescriptors": [{
                            "id": "reasoningEffort",
                            "label": "Reasoning",
                            "type": "select",
                            "role": "reasoning",
                            "currentValue": "high",
                            "options": [
                                {"id": "low", "label": "Low"},
                                {"id": "high", "label": "High", "isDefault": True},
                            ],
                        }]},
                    }, {
                        "slug": "grok-4.5",
                        "capabilities": {"optionDescriptors": [{
                            "id": "reasoningEffort",
                            "type": "select",
                            "currentValue": "low",
                            "options": [{"id": "low", "label": "Low", "isDefault": True}],
                        }]},
                    }]
                }, f)
            old = dict(os.environ)
            try:
                os.environ["T3_CHAN_CONFIG"] = cfg
                os.environ["XDG_STATE_HOME"] = state
                os.environ["T3CODE_HOME"] = os.path.join(td, "t3home")
                os.environ["T3_CHAN_T3_SETTINGS"] = os.path.join(td, "missing-settings.json")
                os.environ["T3_CHAN_SKIP_MODEL_APPLY"] = "1"
                from control.talk_models import reasoning_option_for
                self.assertEqual(reasoning_option_for("grok", "grok-4.6"), {"id": "reasoningEffort", "value": "high"})
                self.assertEqual(reasoning_option_for("grok", "grok-4.5")["value"], "low")
                self.assertIsNone(reasoning_option_for("grok", "missing"))
                listed = list_talk_models()
                self.assertTrue(listed["ok"])
                self.assertEqual(listed["current"]["key"], "default")
                res = set_talk_model("grok", "grok-4.6")
                self.assertTrue(res["ok"])
                self.assertEqual(res["provider"], "grok")
                self.assertEqual(res["model"], "grok-4.6")
                self.assertEqual(res["reasoning"], {"id": "reasoningEffort", "value": "high"})
                self.assertEqual(res["current"]["key"], "grok/grok-4.6")
                self.assertFalse(os.path.exists(thread))
                with open(cfg, encoding="utf-8") as f:
                    text = f.read()
                self.assertIn('T3_PROVIDER="grok"', text)
                self.assertIn('T3_MODEL="grok-4.6"', text)
                self.assertIn('T3_REASONING_OPTION="reasoningEffort"', text)
                self.assertIn('T3_REASONING_VALUE="high"', text)
                res = set_talk_model("grok", "grok-4.5")
                self.assertEqual(res["reasoning"]["value"], "low")
                with open(cfg, encoding="utf-8") as f:
                    text = f.read()
                self.assertIn('T3_REASONING_VALUE="low"', text)
                self.assertNotIn('T3_REASONING_VALUE="high"', text)
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_daemon_talk_model_from_overlay_and_close_hides_bubbles(self):
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "ctl.sock")
            bubble = os.path.join(td, "bubble.sock")
            cfg = os.path.join(td, "config")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('T3_PROVIDER=""\nT3_MODEL=""\n')
            received: list[str] = []
            stop = threading.Event()

            def bubble_server():
                try:
                    os.unlink(bubble)
                except OSError:
                    pass
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(bubble)
                srv.listen(8)
                srv.settimeout(0.2)
                while not stop.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    try:
                        data = conn.recv(256).decode("utf-8", errors="replace")
                        received.append(data)
                    finally:
                        conn.close()
                srv.close()

            bt = threading.Thread(target=bubble_server, daemon=True)
            old = dict(os.environ)
            os.environ["T3_CHAN_CONFIG"] = cfg
            os.environ["T3_CHAN_BUBBLE_SOCK"] = bubble
            os.environ["T3_CHAN_T3_SETTINGS"] = os.path.join(td, "missing.json")
            os.environ["T3_CHAN_SKIP_MODEL_APPLY"] = "1"
            os.environ["XDG_STATE_HOME"] = td
            import control.daemon as daemon_mod
            old_bubble = daemon_mod.BUBBLE_SOCK
            daemon_mod.BUBBLE_SOCK = bubble
            bt.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not os.path.exists(bubble):
                time.sleep(0.01)
            daemon = ControlDaemon(sock_path=sock, dry_run=True, enable_takeover=False)
            t = threading.Thread(target=daemon.serve_forever, daemon=True)
            t.start()
            client = ControlClient(sock_path=sock, timeout=5.0)
            ready = time.monotonic() + 3.0
            while time.monotonic() < ready and not client.is_running():
                time.sleep(0.02)
            self.assertTrue(client.is_running())
            try:
                listed = client.call({"op": "list_models"})
                self.assertTrue(listed["ok"])
                self.assertTrue(listed.get("models"))
                self.assertNotIn("overlay", listed)

                overlay_listed = client.call({"op": "list_models", "format": "overlay"})
                self.assertTrue(overlay_listed["ok"])
                self.assertTrue(overlay_listed.get("overlay"))
                self.assertIn("current", overlay_listed)
                self.assertNotIn("models", overlay_listed)

                paused = client.call({"op": "draw", "action": "pause_ttl"})
                self.assertTrue(paused["ok"])
                self.assertTrue(paused.get("ttl_paused"))

                hidden = client.call({"op": "draw", "action": "hide", "from_overlay": True})
                self.assertTrue(hidden["ok"])
                self.assertTrue(hidden.get("user_hidden"))

                shown = client.call({"op": "draw", "action": "show", "from_overlay": True})
                self.assertTrue(shown["ok"])
                self.assertFalse(shown.get("user_hidden"))

                cleared = client.call({"op": "draw", "action": "clear", "from_overlay": True})
                self.assertTrue(cleared["ok"])
                deadline2 = time.monotonic() + 1.0
                while time.monotonic() < deadline2 and not any("HIDE" in x for x in received):
                    time.sleep(0.02)
                self.assertTrue(any("HIDE" in x for x in received), f"bubble cmds={received}")

                setr = client.call({"op": "set_model", "provider": "grok", "model": "grok-4.6"})
                self.assertTrue(setr["ok"])
                self.assertEqual(setr["provider"], "grok")
                self.assertEqual(setr["model"], "grok-4.6")
            finally:
                stop.set()
                daemon.shutdown()
                t.join(timeout=2.0)
                daemon_mod.BUBBLE_SOCK = old_bubble
                os.environ.clear()
                os.environ.update(old)

    def test_set_talk_model_seeds_from_legacy_t3_voice_config(self):
        from control.talk_models import set_talk_model

        with tempfile.TemporaryDirectory() as td:
            old = os.environ.copy()
            try:
                os.environ.pop("T3_CHAN_CONFIG", None)
                os.environ["XDG_CONFIG_HOME"] = td
                os.environ["XDG_STATE_HOME"] = td
                os.environ["T3_CHAN_T3_SETTINGS"] = os.path.join(td, "missing.json")
                os.environ["T3_CHAN_SKIP_MODEL_APPLY"] = "1"
                legacy_dir = os.path.join(td, "t3-voice")
                os.makedirs(legacy_dir, exist_ok=True)
                legacy_cfg = os.path.join(legacy_dir, "config")
                with open(legacy_cfg, "w", encoding="utf-8") as f:
                    f.write('T3_PROJECT="/mnt/example/proj"\nWHISPER_THREADS=10\n')

                res = set_talk_model("grok", "grok-4.6")
                self.assertTrue(res["ok"])

                new_cfg = os.path.join(td, "t3-chan", "config")
                with open(new_cfg, encoding="utf-8") as f:
                    content = f.read()
                self.assertIn('T3_PROJECT="/mnt/example/proj"', content)
                self.assertIn("WHISPER_THREADS=10", content)
                self.assertIn('T3_PROVIDER="grok"', content)
                self.assertIn('T3_MODEL="grok-4.6"', content)
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_list_talk_models_includes_all_t3_providers_grouped(self):
        from control.talk_models import list_talk_models

        with tempfile.TemporaryDirectory() as td:
            t3home = os.path.join(td, "t3home")
            caches = os.path.join(t3home, "caches")
            userdata = os.path.join(t3home, "userdata")
            os.makedirs(caches, exist_ok=True)
            os.makedirs(userdata, exist_ok=True)
            with open(os.path.join(userdata, "settings.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "providerInstances": {
                        "claudeAgent": {"enabled": True, "driverKind": "claudeAgent"},
                        "antigravity": {"enabled": True, "driverKind": "antigravity"},
                        "opencode": {"enabled": True, "driverKind": "opencode"},
                        "disabledProv": {"enabled": False, "driverKind": "grok"},
                    }
                }, f)
            with open(os.path.join(caches, "claudeAgent.json"), "w", encoding="utf-8") as f:
                json.dump({"models": [{"slug": "claude-opus-5-6", "name": "Claude Opus 5.6"}]}, f)
            with open(os.path.join(caches, "antigravity.json"), "w", encoding="utf-8") as f:
                json.dump({"models": [{"slug": "gemini-4-neon", "name": "Gemini Neon"}]}, f)
            with open(os.path.join(caches, "opencode.json"), "w", encoding="utf-8") as f:
                json.dump({"models": [{"slug": "opencode/big-pickle", "name": "Big Pickle"}]}, f)

            cfg = os.path.join(td, "config")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('T3_PROVIDER="opencode"\nT3_MODEL="colibri/qwen4"\n')

            old = os.environ.copy()
            try:
                os.environ["T3_CHAN_CONFIG"] = cfg
                os.environ["T3CODE_HOME"] = t3home
                os.environ.pop("T3_CHAN_T3_SETTINGS", None)
                listed = list_talk_models()
                models = listed["models"]
                providers = [m["provider"] for m in models]
                # Grouped contiguously: default, antigravity, claudeAgent, opencode (with custom current inside opencode)
                self.assertEqual(providers[0], "")
                self.assertIn("antigravity", providers)
                self.assertIn("claudeAgent", providers)
                self.assertIn("opencode", providers)
                self.assertNotIn("disabledProv", providers)
                # Contiguous provider runs (each provider appears in a single block)
                runs = []
                for p in providers:
                    if not runs or runs[-1] != p:
                        runs.append(p)
                self.assertEqual(len(runs), len(set(runs)))
                self.assertEqual(
                    next(m["provider_label"] for m in models if m["provider"] == "claudeAgent"),
                    "Claude",
                )
                self.assertTrue(
                    next(m["current"] for m in models if m["key"] == "opencode/colibri/qwen4")
                )
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_set_talk_model_resolves_nested_slug_and_rejects_disabled_provider(self):
        from control.talk_models import set_talk_model

        with tempfile.TemporaryDirectory() as td:
            t3home = os.path.join(td, "t3home")
            caches = os.path.join(t3home, "caches")
            userdata = os.path.join(t3home, "userdata")
            os.makedirs(caches, exist_ok=True)
            os.makedirs(userdata, exist_ok=True)
            with open(os.path.join(userdata, "settings.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "providerInstances": {
                        "opencode": {"enabled": True, "driverKind": "opencode"},
                        "antigravity": {"enabled": True, "driverKind": "antigravity"},
                        "disabledProv": {"enabled": False, "driverKind": "grok"},
                    }
                }, f)
            with open(os.path.join(caches, "opencode.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "models": [{
                        "slug": "colibri/qwen4",
                        "name": "Qwen4-35B-A3B UD-Q4_K_M",
                    }]
                }, f)

            cfg = os.path.join(td, "config")
            state = os.path.join(td, "state")
            thread = os.path.join(state, "t3-chan", "current_thread")
            os.makedirs(os.path.dirname(thread), exist_ok=True)
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('T3_PROVIDER="antigravity"\nT3_MODEL="gemini-4-neon"\n')
            with open(thread, "w", encoding="utf-8") as f:
                f.write("mcp:keep-me\n")

            old = os.environ.copy()
            try:
                os.environ["T3_CHAN_CONFIG"] = cfg
                os.environ["XDG_STATE_HOME"] = state
                os.environ["T3CODE_HOME"] = t3home
                os.environ.pop("T3_CHAN_T3_SETTINGS", None)
                os.environ["T3_CHAN_SKIP_MODEL_APPLY"] = "1"

                # Invalid / disabled provider must fail without clobbering config or thread
                bad = set_talk_model("disabledProv", "grok-4.6")
                self.assertFalse(bad["ok"])
                self.assertTrue(os.path.exists(thread))
                with open(cfg, encoding="utf-8") as f:
                    self.assertIn('T3_PROVIDER="antigravity"', f.read())

                # Mistakenly split OpenCode nested slug ("colibri", "qwen4") resolves to opencode / colibri/qwen4
                res = set_talk_model("colibri", "qwen4")
                self.assertTrue(res["ok"])
                self.assertEqual(res["provider"], "opencode")
                self.assertEqual(res["model"], "colibri/qwen4")
                with open(cfg, encoding="utf-8") as f:
                    text = f.read()
                self.assertIn('T3_PROVIDER="opencode"', text)
                self.assertIn('T3_MODEL="colibri/qwen4"', text)

                # Single-arg forms also resolve cleanly
                res2 = set_talk_model("colibri/qwen4", "")
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["provider"], "opencode")
                self.assertEqual(res2["model"], "colibri/qwen4")

                res3 = set_talk_model("opencode/colibri/qwen4", "")
                self.assertTrue(res3["ok"])
                self.assertEqual(res3["provider"], "opencode")
                self.assertEqual(res3["model"], "colibri/qwen4")
            finally:
                os.environ.clear()
                os.environ.update(old)


if __name__ == "__main__":
    unittest.main()
