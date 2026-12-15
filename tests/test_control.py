#!/usr/bin/env python3
"""Comprehensive automated unittest suite for t3-chan v2.0 Skydive desktop control."""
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
from control.input_engine import ABS_MAX, AbortedByUser, InputEngine
from control.skydive_loop import MockVisionBackend, extract_json_object, run_skydive_loop
from control.takeover import EV_KEY, EV_REL, KEY_ESC, REL_X, REL_Y, TakeoverMonitor
from control.vision import HAS_PIL, compute_dhash, draw_norm1000_grid, hamming_distance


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
        self.engine.type_text("Hello Skydive!")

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

        # benchmark
        bm = self.client.call({"op": "benchmark", "iterations": 10})
        self.assertTrue(bm["ok"])
        self.assertEqual(bm["iterations"], 10)
        self.assertGreaterEqual(bm["mean_ms"], 0.0)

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


class TestSkydiveLoop(unittest.TestCase):
    def test_extract_json_object_variants(self):
        plain = '{"done": true, "actions": []}'
        self.assertEqual(extract_json_object(plain), {"done": True, "actions": []})

        fenced = 'Sure, here is the plan:\n```json\n{"thought": "ok", "done": false, "actions": []}\n```\n'
        self.assertEqual(extract_json_object(fenced)["thought"], "ok")

        prose = 'Looking at screen... {"thought": "click", "done": true, "actions": []} Thanks!'
        self.assertEqual(extract_json_object(prose)["thought"], "click")

    def test_run_skydive_loop_happy_path(self):
        backend = MockVisionBackend()
        res = run_skydive_loop(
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

    def test_run_skydive_loop_max_steps_limit(self):
        never_done = MockVisionBackend(
            script=[
                {"thought": f"step {i}", "say": "", "done": False, "actions": [{"op": "move", "x": 100 + i, "y": 100, "coord_space": "norm1000"}]}
                for i in range(10)
            ]
        )
        res = run_skydive_loop(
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
            ("skydive open settings", "open settings"),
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


if __name__ == "__main__":
    unittest.main()
