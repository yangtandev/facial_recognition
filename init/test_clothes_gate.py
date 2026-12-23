"""PPE mode regression tests without cameras, network calls or real models."""
import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import QApplication

import init.function as functions
from init.ppe import (PPE_INPUT_SIZE, camera_checks_clothes,
                      camera_requires_clothes, camera_shows_clothes_icons, clothes_gate_mode,
                      clothes_device_args, clothes_person_class, clothes_requires_vest, clothes_target_continues,
                      detect_person_ppe, dual_entry_clothes_enabled, face_matches_clothes_target, recognition_roi_bounds,
                      required_clothes_classes)
from init.ppe_trace_summary import summarize
from ota.core import migrate_config
from setting.build_config import (
    HELMET_MIN_CONFIDENCE, PPE_CONFIRMATION_FRAMES, clothes_thresholds, default_config, face_width_limits,
    merge_config, recognition_filters, update_config_file,
)
from ui.config_window import ConfigWindow
from ui.user_show import MainWindow
from web_ui import app as web

ROOT = Path(__file__).resolve().parent.parent
DUAL_ENTRY = {
    "cameraIP": {"in_camera": "camera-a", "out_camera": "camera-b"},
    "Schedule": {"enabled": True, "mode": "always_in"},
    "Clothes_detection": True,
}


def method(path, class_name, method_name, namespace):
    """Load the actual method without starting main's GUI, cameras or warmup."""
    namespace.setdefault("CONFIG", {})
    namespace.setdefault("recognition_filters", recognition_filters)
    namespace.setdefault("face_width_limits", face_width_limits)
    tree = ast.parse((ROOT / path).read_text())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    node = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == method_name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ROOT / path), "exec"), namespace)
    return namespace[method_name]


class ClothesGateTest(unittest.TestCase):
    def setUp(self):
        self.gate = functions.ClothesGateState()

    def test_every_detection_combination_in_both_modes(self):
        for mode in ("helmet_only", "helmet_and_vest"):
            for helmet in (False, True):
                for vest in (False, True):
                    with self.subTest(mode=mode, helmet=helmet, vest=vest), patch.object(
                            functions, "CONFIG", {"Clothes_gate_mode": mode}):
                        self.gate.reset()
                        expected = helmet and (vest or mode == "helmet_only")
                        self.assertEqual(expected, self.gate.observe([vest, False, helmet], 100))
                        self.assertEqual(expected, self.gate.current_token(100) is not None)
                        self.assertEqual([vest, False, helmet], list(self.gate.confirmed))
                        icons = (helmet, vest) if mode == "helmet_and_vest" else (helmet, helmet)
                        self.assertEqual(icons, self.gate.icon_status(100))

    def test_hold_expiry_does_not_extend_without_new_detection(self):
        for mode in ("helmet_only", "helmet_and_vest"):
            with self.subTest(mode=mode), patch.object(functions, "CONFIG", {"Clothes_gate_mode": mode}):
                self.gate.reset()
                vest = mode == "helmet_and_vest"
                self.gate.observe([vest, False, True], 100)
                self.assertTrue(self.gate.observe([False] * 3, 101, retain=True))
                self.assertEqual(100, self.gate.passed_at)
                self.assertEqual([False] * 3, list(self.gate.confirmed))
                self.assertFalse(self.gate.observe([False] * 3, 102.1, retain=True))
                self.assertEqual(0, self.gate.passed_at)

    def test_separate_helmet_and_vest_observations_do_not_create_a_pass(self):
        with patch.object(functions, "CONFIG", {"Clothes_gate_mode": "helmet_and_vest"}):
            self.gate.reset()
            self.assertFalse(self.gate.observe([False, False, True], 100))
            self.assertFalse(self.gate.observe([True, False, False], 100.1))
            self.assertEqual([True, False, False], list(self.gate.confirmed))
            self.assertEqual(0, self.gate.passed_at)
            self.assertEqual((True, True), self.gate.icon_status(100.1))
            self.assertIsNone(self.gate.current_token(100.1))
            self.assertEqual((False, True), self.gate.icon_status(102.05))

    def test_icons_and_gate_during_hold_expiry_and_revocation(self):
        for mode in ("helmet_only", "helmet_and_vest"):
            config = {"Clothes_gate_mode": mode, "Clothes_gate_hold_seconds": 5}
            now = 100
            show = method("main.py", "CameraSystem", "show_save", {
                "QPixmap": lambda path: Path(path).name, "main_path": str(ROOT)})
            camera = SimpleNamespace(clothes_gate=SimpleNamespace(icon_status=lambda: self.gate.icon_status(now)))
            green = ("helmet_G.png", "vest_G.png")
            red = ("helmet_R.png", "vest_R.png")
            with self.subTest(mode=mode), patch.object(functions, "CONFIG", config):
                self.gate.reset()
                qualified = [mode == "helmet_and_vest", False, True]
                self.gate.observe(qualified, now)
                self.assertEqual(green, show(camera))
                now = 101
                self.assertTrue(self.gate.observe([False] * 3, now, retain=True))
                self.assertEqual(green, show(camera))
                self.assertIsNotNone(self.gate.current_token(now))
                self.assertEqual(100, self.gate.passed_at)
                now = 105.01
                self.assertEqual(red, show(camera))
                self.gate.observe(qualified, now)
                self.assertEqual(green, show(camera))
                self.assertFalse(self.gate.observe([False] * 3, now, retain=True,
                                                  missing_helmet=True, missing_vest=True))
                self.assertEqual(red, show(camera))

    def test_each_item_renews_only_its_own_icon(self):
        config = {"Clothes_gate_mode": "helmet_and_vest", "Clothes_gate_hold_seconds": 3.5}
        with patch.object(functions, "CONFIG", config):
            self.assertTrue(self.gate.observe([True, False, True], 100))
            self.assertTrue(self.gate.observe([False, False, True], 102, retain=True))
            self.assertEqual((True, True), self.gate.icon_status(103.5))
            self.assertEqual((True, False), self.gate.icon_status(103.6))
            self.assertIsNone(self.gate.current_token(103.6))
            self.assertFalse(self.gate.observe([True, False, False], 103.7, retain=True))
            self.assertEqual((True, True), self.gate.icon_status(103.7))
            self.assertIsNone(self.gate.current_token(103.7))
            self.assertEqual((False, True), self.gate.icon_status(105.6))

    def test_explicit_absence_revokes_only_the_affected_icon_and_the_gate(self):
        with patch.object(functions, "CONFIG", {"Clothes_gate_mode": "helmet_and_vest"}):
            for helmet_missing in (False, True):
                with self.subTest(helmet_missing=helmet_missing):
                    self.gate.reset()
                    self.gate.observe([True, False, True], 100)
                    self.assertFalse(self.gate.observe(
                        [False] * 3, 101, retain=True, missing_helmet=helmet_missing, missing_vest=not helmet_missing))
                    self.assertEqual((not helmet_missing, helmet_missing), self.gate.icon_status(101))
                    self.assertIsNone(self.gate.current_token(101))

    def test_gate_cannot_be_reused_after_target_changes_or_absence_revokes_it(self):
        with patch.object(functions, "CONFIG", {"Clothes_gate_mode": "helmet_and_vest"}):
            self.assertTrue(clothes_target_continues([100, 100, 180, 200], [95, 95, 195, 215]))
            self.assertFalse(clothes_target_continues([100, 100, 180, 200], [190, 100, 270, 200]))
            self.assertFalse(clothes_target_continues([100, 100, 180, 200], None))
            self.gate.observe([True, False, True], 100)
            original_token = self.gate.current_token(100)
            self.assertFalse(self.gate.observe([True, False, False], 100.1))
            self.gate.observe([True, False, True], 100.2)
            self.assertIsNotNone(self.gate.current_token(100.3))
            self.assertIsNot(original_token, self.gate.current_token(100.3))

    def test_dual_entry_icons_show_each_cameras_own_items(self):
        show = method("main.py", "CameraSystem", "show_save", {
            "QPixmap": lambda path: Path(path).name, "main_path": str(ROOT)})
        with patch.object(functions, "CONFIG", dict(DUAL_ENTRY, Clothes_gate_mode="helmet_and_vest")), patch.object(
                functions.time, "time", return_value=100) as clock:
            cameras = [SimpleNamespace(clothes_gate=functions.ClothesGateState()) for _ in range(2)]
            for start, helmet_camera in ((100, 0), (103, 1)):
                clock.return_value = start
                for camera_num, camera in enumerate(cameras):
                    helmet = camera_num == helmet_camera
                    self.assertFalse(camera.clothes_gate.observe([not helmet, False, helmet]))
                    self.assertTrue(camera_shows_clothes_icons(DUAL_ENTRY, camera_num))
                    icons = ("helmet_G.png", "vest_R.png") if helmet else ("helmet_R.png", "vest_G.png")
                    self.assertEqual(icons, show(camera))
                    self.assertIsNone(camera.clothes_gate.current_token())
            clock.return_value = 105.1
            for camera in cameras:
                self.assertEqual(("helmet_R.png", "vest_R.png"), show(camera))

    def test_stream_loss_rejects_late_detection_without_revoking_another_camera(self):
        first, second = functions.ClothesGateState(), functions.ClothesGateState()
        qualified = [True, False, True]
        with patch.object(functions, "CONFIG", DUAL_ENTRY):
            old_stream = second.stream
            first.observe(qualified, 100)
            second.observe(qualified, 100, stream=old_stream)
            first_token = first.current_token(100)
            second.stream_lost()
            self.assertFalse(second.observe(qualified, 100.1, stream=old_stream))
            self.assertIsNone(second.current_token(100.1))
            self.assertIs(first_token, first.current_token(100.1))
            self.assertEqual((False, False), second.icon_status(100.1))
            self.assertEqual((True, True), first.icon_status(100.1))

    def test_mode_change_cannot_reuse_or_resurrect_previous_pass(self):
        config = {"Clothes_gate_mode": "helmet_only"}
        with patch.object(functions, "CONFIG", config):
            self.gate.observe([False, False, True], 100)
            config["Clothes_gate_mode"] = "helmet_and_vest"
            self.assertIsNone(self.gate.current_token(100.1))
            config["Clothes_gate_mode"] = "helmet_only"
            self.assertIsNone(self.gate.current_token(100.2))

    def test_missing_or_invalid_mode_keeps_strict_rule(self):
        for mode in (None, "", "unknown", [], {}):
            with self.subTest(mode=mode), patch.object(functions, "CONFIG", {"Clothes_gate_mode": mode}):
                self.gate.reset()
                self.assertFalse(self.gate.observe([False, False, True], 100))
        self.assertEqual("helmet_and_vest", clothes_gate_mode({}))

    def test_entry_hard_gate_respects_mode_and_exit_stays_open(self):
        gate = functions.ClothesGateState()
        system = SimpleNamespace(state=SimpleNamespace(
            check_time={}, last_direction=["In", "Out"], hint_text=["", ""],
            clothes_gates=[gate, functions.ClothesGateState()]), speaker=Mock())
        config = {"Clothes_detection": True, "Clothes_gate_mode": "helmet_only",
                  "Schedule": {}, "say": {"in": "請進入", "out": "請離開"}, "door": "1"}
        with patch.object(functions, "CONFIG", config), patch.object(functions.time, "time", return_value=100), \
                patch.object(functions, "async_api_call", return_value=True) as enqueue, \
                patch.object(functions.threading, "Timer") as timer:
            gate.observe([False, False, True], 100)
            token = gate.current_token(100)
            functions.check_in_out(system, "Test", "A", 0, False, .99, clothes_gate_token=token)
            self.assertEqual("in", enqueue.call_args.kwargs["action"])
            gate.reset()
            gate.observe([False, False, True], 100)
            enqueue.reset_mock()
            timer.reset_mock()
            system.speaker.reset_mock()
            self.assertIsNone(functions.check_in_out(
                system, "Test", "A", 0, False, .99, clothes_gate_token=token))
            enqueue.assert_not_called()
            timer.assert_not_called()
            system.speaker.say.assert_not_called()
            token = gate.current_token(100)
            config["Clothes_gate_mode"] = "helmet_and_vest"
            enqueue.reset_mock()
            timer.reset_mock()
            system.speaker.reset_mock()
            functions.check_in_out(system, "Test", "A", 0, False, .99, clothes_gate_token=token)
            enqueue.assert_not_called()
            timer.assert_not_called()
            system.speaker.say.assert_not_called()
            functions.check_in_out(system, "Test", "A", 1, False, .99)
            self.assertEqual("out", enqueue.call_args.kwargs["action"])
            config["Clothes_detection"] = False
            functions.check_in_out(system, "Test", "A", 0, False, .99)
            self.assertEqual("in", enqueue.call_args.kwargs["action"])


class ClothesModelTest(unittest.TestCase):
    def test_second_camera_uses_ppe_only_in_dual_entry_mode(self):
        comparison_requires = method("init/model.py", "Comparison", "_clothes_gate_required", {
            "camera_requires_clothes": camera_requires_clothes,
            "is_schedule_entry_active": functions.is_schedule_entry_active})
        cases = (
            (DUAL_ENTRY, True),
            (dict(DUAL_ENTRY, Schedule={"enabled": False, "mode": "always_in"}), False),
            (dict(DUAL_ENTRY, Schedule={"enabled": True, "mode": "always_out"}), False),
            (dict(DUAL_ENTRY, Schedule={"enabled": True, "mode": "schedule"}), False),
            (dict(DUAL_ENTRY, cameraIP={"in_camera": "camera-a", "out_camera": "camera-a"}), False),
            (dict(DUAL_ENTRY, cameraIP={"in_camera": "camera-a", "out_camera": "0"}), False),
            (dict(DUAL_ENTRY, Clothes_detection=False, Clothes_show=True), False),
        )
        for config, expected in cases:
            with self.subTest(config=config):
                comparison_requires.__globals__["CONFIG"] = config
                self.assertEqual(expected, camera_checks_clothes(config, 1))
                self.assertEqual(expected, comparison_requires(SimpleNamespace(frame_num=1)))
                self.assertEqual(expected, camera_shows_clothes_icons(config, 1))

    def test_preview_and_quality_share_the_roi_for_each_mode(self):
        config = {"inCamera": {"close": True}}

        def qimage(data, width, height, stride, format):
            return np.frombuffer(data, dtype=np.uint8).copy().reshape(height, width, 3)

        show = method("main.py", "CameraSystem", "show_main", {
            "CONFIG": config, "cv2": cv2, "QPixmap": SimpleNamespace(fromImage=lambda image: image),
            "QImage": Mock(side_effect=qimage), "camera_checks_clothes": camera_checks_clothes,
            "recognition_roi_bounds": recognition_roi_bounds})
        check_quality = method("init/model.py", "Comparison", "check_face_quality", {
            "recognition_roi_bounds": recognition_roi_bounds})
        cam = SimpleNamespace(show_frame=np.full((10, 400, 3), 200, dtype=np.uint8), img1_size=(400, 10),
                              frame_num=0, _is_entry_active=lambda: True)

        cases = (({}, 0, True, False), ({"Clothes_detection": True}, 0, True, True),
                 ({"Clothes_show": True}, 0, True, True), ({"Clothes_show": True}, 0, False, False),
                 ({"Clothes_detection": True}, 1, True, False))
        for flags, camera, is_entry, clothes_active in cases:
            with self.subTest(flags=flags, camera=camera, is_entry=is_entry):
                config.clear()
                config.update({"inCamera": {"close": True}, **flags})
                cam.frame_num = camera
                cam._is_entry_active = lambda: is_entry
                image = show(cam)
                left, right = (100, 300) if clothes_active else (130, 270)
                np.testing.assert_array_equal(np.flatnonzero(image[0, :, 0] == 200), np.arange(left, right))
                # An out-of-frame feature point stops the check after the centering decision.
                _, message, metrics = check_quality(None, [265, 10, 315, 70], [(0, 0)],
                                                    400, 200, None, clothes_active=clothes_active)
                self.assertEqual((right - left) / 2, metrics["center_limit_px"])
                self.assertEqual(not clothes_active, message.startswith("未置中"))

    def test_ppe_crop_keeps_a_vest_outside_the_pure_face_roi(self):
        mask = method("init/model.py", "Detector", "apply_mask", {
            "recognition_roi_bounds": recognition_roi_bounds})
        frame = np.zeros((100, 400, 3), dtype=np.uint8)
        frame[:, 275:295] = 255
        crop, offset = mask(None, frame)
        self.assertEqual((100, 200), (offset, crop.shape[1]))
        self.assertTrue(np.all(crop[:, 175:195] == 255))

    def run_detector_frames(self, frames, *, trace_lines=None, repeat_frame_at=(), mode="helmet_and_vest",
                            camera=0, disconnect=False, trace_from_config=False, confirmation_frames=None,
                            hold_seconds=5):
        config = dict(DUAL_ENTRY, Clothes_gate_mode=mode, Clothes_gate_hold_seconds=hold_seconds, min_face_percent=25)
        if confirmation_frames is not None:
            config["Clothes_confirmation_frames"] = confirmation_frames
        if trace_from_config:
            config["PPE_trace"] = True
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        gate = functions.ClothesGateState()
        model, lock = object(), threading.Lock()
        system = SimpleNamespace(mp_detectors={}, clothes_model_for=lambda _: (model, lock),
                                 state=SimpleNamespace(
            frame=[frame, frame], frame_high_res=None, detection_interval=.01,
            max_box=[None, None], max_points=[None, None], frame_data=[None, None],
            gaze_status=[None, None], head_pose=[None, None], hint_text=["", ""],
            frame_mtcnn=[None, None]))
        sequence = iter(frames)
        observations = []

        class EndOfFrames(Exception):
            pass

        def face_detection(image):
            nonlocal sample
            next_sample = next(sequence, None)
            if next_sample is None:
                raise EndOfFrames
            if sample is not None:
                observe()
            sample = next_sample
            if len(observations) not in repeat_frame_at:
                system.state.frame[camera] = frame.copy()
            boxes = np.array(sample[0]) if sample[0] else None
            return boxes, None, np.zeros((len(sample[0]), 5, 2))

        sample = None
        detector = SimpleNamespace(
            system=system, frame_num=camera, stop_threads=False, clothes_gate=gate,
            do_clothes=camera_checks_clothes(config, camera),
            frame_packet_id=0, TIMEZONE=timezone.utc,
            mp_handler=SimpleNamespace(detect=face_detection, check_gaze=Mock(return_value=(True, "", None, None))),
            _is_entry_active=lambda: True,
            last_clothes_observation=None, last_clothes_gate_block_log_time=0.,
            last_clothes_hint_speak_time=0., clothes_hint_cooldown_seconds=2., _say_hint=Mock())

        def detect(selected_model, frame, config, *, min_face, face_box, enable_zoom):
            self.assertIs(model, selected_model)
            self.assertIsNot(frame, system.state.frame[camera])
            self.assertEqual(100, min_face)
            return sample[1], sample[2], sample[3]

        def observe():
            observations.append((list(gate.confirmed), gate.passed_at > 0))

        def sleep(_):
            if len(observations) + 1 == len(frames):
                if disconnect and system.state.frame[camera] is not None:
                    observe()
                    system.state.frame[camera] = None
                else:
                    detector.stop_threads = True
            elif disconnect and system.state.frame[camera] is None:
                detector.stop_threads = True

        logger = Mock()
        loop = method("init/model.py", "Detector", "face_detector", {
            "time": functions.time, "cv2": cv2, "tensor_test_img": [None], "CONFIG": config,
            "LOGGER": logger, "POTENTIAL_MISS_RATIO": .8, "datetime": datetime,
            "clothes_thresholds": clothes_thresholds,
            "os": SimpleNamespace(environ={"PPE_TRACE": "1"} if trace_lines is not None and not trace_from_config else {}),
            "json": json, "clothes_gate_mode": clothes_gate_mode,
            "clothes_target_continues": clothes_target_continues, "clothes_requires_vest": clothes_requires_vest,
            "recognition_roi_bounds": recognition_roi_bounds, "detect_person_ppe": detect,
            "face_matches_clothes_target": face_matches_clothes_target,
            "camera_requires_clothes": camera_requires_clothes})
        with patch.object(functions, "CONFIG", config), patch.object(
                functions.time, "time", side_effect=iter(100 + i / 10 for i in range(1000))), patch.object(
                functions.time, "sleep", side_effect=sleep):
            try:
                loop(detector)
            except EndOfFrames:
                pass
        observe()
        if trace_lines is not None:
            trace_lines.extend(call.args[0] % call.args[1] for call in logger.info.call_args_list
                               if call.args[0] == "[PPE trace] %s")
        return observations, system.state.frame_data[camera]

    def test_second_camera_produces_own_pass_and_clears_it_on_disconnect(self):
        sample = ([[140, 100, 260, 220]], [115, 60, 285, 360], [True, False, True], {})
        self.assertEqual(1, PPE_CONFIRMATION_FRAMES)
        frames = [sample]
        trace = []
        observations, packet = self.run_detector_frames(frames, camera=1, trace_lines=trace, trace_from_config=True)
        self.assertTrue(observations[-1][1])
        self.assertIsNotNone(packet[5]["clothes_gate_token"])
        self.assertTrue(trace)
        self.assertTrue(all(json.loads(line.split("] ", 1)[1])["frame_num"] == 1 for line in trace))
        self.assertTrue(all(json.loads(line.split("] ", 1)[1])["inference_ms"] >= 0 for line in trace))
        observations, packet = self.run_detector_frames(frames, camera=1, disconnect=True)
        self.assertEqual([True, False], [passed for _, passed in observations[-2:]])
        self.assertIsNone(packet)

    def test_trace_summary_tracks_interleaved_cameras_and_model_wait(self):
        lines = []
        for seq in (1, 2, 3):
            for camera in (0, 1):
                frame = {"frame_num": camera, "session": "test", "seq": seq,
                         "timestamp": f"2026-12-22T14:00:0{seq}+10:30", "mode": "helmet_and_vest",
                         "same_target": seq > 1, "observed": [camera == 0, False, True],
                         "person_box": [0, 0, 10, 20], "face_conflicts": False, "details": {},
                         "wait_ms": 5 + camera * 10, "inference_ms": seq * 10}
                lines.append("[PPE trace] " + json.dumps(frame))

        both = summarize(lines)["helmet_and_vest"]
        self.assertEqual(6, both["frames"])
        self.assertEqual(1, both["confirmations"][3]["count"])
        self.assertEqual(2000, both["confirmations"][3]["max_added_ms"])
        second = summarize(lines, camera=1)["helmet_and_vest"]
        self.assertEqual(3, second["frames"])
        self.assertEqual(0, second["confirmations"][3]["count"])
        self.assertEqual({"median": 15, "p95": 15}, second["timing_ms"]["wait_ms"])
        self.assertEqual({"median": 20, "p95": 30}, second["timing_ms"]["inference_ms"])

    def test_ppe_trace_compares_raw_streaks_and_logs_live_confirmation(self):
        person = (80, 70, 240, 380)
        close = [[100, 100, 210, 210]]
        hit = (close, person, [True, False, True], {})
        incomplete = (close, person, [False, False, True], {})
        other = ([[230, 100, 320, 210]], (225, 80, 345, 390), [True, False, True], {})
        frames = [hit, hit, incomplete, hit, hit, other, other, other]
        trace_lines = []
        observations, _ = self.run_detector_frames(frames, trace_lines=trace_lines, repeat_frame_at={0},
                                                    confirmation_frames=3)
        self.assertEqual([False] * 7 + [True], [ok for _, ok in observations])
        self.assertEqual(len(frames) - 1, len(trace_lines))
        self.assertEqual([True, False, True], json.loads(trace_lines[-1].split("] ", 1)[1])["confirmed"])
        result = summarize(trace_lines)["helmet_and_vest"]
        self.assertEqual({"helmet": 4, "vest": 3, "required": 3}, result["longest"])
        self.assertEqual(2, result["confirmations"][2]["count"])
        self.assertEqual(1, result["confirmations"][3]["count"])
        self.assertGreater(result["confirmations"][3]["max_added_ms"],
                           result["confirmations"][2]["max_added_ms"])
        helmet_trace = []
        self.run_detector_frames([incomplete] * 3, trace_lines=helmet_trace, mode="helmet_only")
        self.assertEqual(3, summarize(helmet_trace)["helmet_only"]["longest"]["required"])

    def test_detector_does_not_merge_recent_hits_from_different_frames(self):
        close = [[100, 100, 210, 210]]
        person = (80, 70, 240, 380)
        observations, packet = self.run_detector_frames([
            (close, person, [False, False, True], {}), (close, person, [True, False, False], {})])
        self.assertEqual([([False, False, True], False), ([True, False, False], False)], observations)
        self.assertIsNone(packet)

    def test_detector_confirms_each_item_independently_then_allows_face_matching(self):
        close = [[100, 100, 210, 210]]
        person = (80, 70, 240, 380)
        helmet = (close, person, [False, False, True], {})
        both = (close, person, [True, False, True], {})
        frames = [helmet] * 3 + [both] * 3
        observed, packet = self.run_detector_frames(frames[:-1], confirmation_frames=3)
        self.assertEqual([([False] * 3, False)] * 2 + [([False, False, True], False)] * 3, observed)
        self.assertIsNone(packet)
        observed, packet = self.run_detector_frames(frames, confirmation_frames=3)
        self.assertEqual(([True, False, True], True), observed[-1])
        self.assertIsNotNone(packet[5]["clothes_gate_token"])

    def test_configured_streak_applies_to_each_item_on_either_camera(self):
        close = [[100, 100, 210, 210]]
        person = (80, 70, 240, 380)
        helmet = (close, person, [False, False, True], {})
        both = (close, person, [True, False, True], {})
        for camera in (0, 1):
            for count in (1, 2, 4):
                with self.subTest(camera=camera, count=count):
                    observations, packet = self.run_detector_frames(
                        [helmet] * count + [both] * count, camera=camera, confirmation_frames=count)
                    self.assertEqual(([False, False, True], False), observations[count - 1])
                    self.assertTrue(all(not passed for _, passed in observations[:-1]))
                    self.assertEqual(([True, False, True], True), observations[-1])
                    self.assertIsNotNone(packet[5]["clothes_gate_token"])

    def test_ppe_before_any_face_then_enter_only_with_the_same_target(self):
        close = [[100, 100, 210, 210]]
        person = (80, 70, 240, 380)
        passed = ([], (105, 100, 215, 330), [True, False, True], {})
        confirmed = [passed] * 3
        observed, packet = self.run_detector_frames(confirmed, confirmation_frames=3)
        self.assertEqual([False, False, True], [ok for _, ok in observed])
        self.assertIsNone(packet)
        observed, packet = self.run_detector_frames(confirmed + [(close, person, [False] * 3, {})],
                                                    confirmation_frames=3)
        self.assertEqual([False, False, True, True], [ok for _, ok in observed])
        self.assertIsNotNone(packet[5]["clothes_gate_token"])
        outside = [[-10, 120, 90, 230]]
        observed, packet = self.run_detector_frames(confirmed + [(outside + close, person, [False] * 3, {})],
                                                    confirmation_frames=3)
        self.assertEqual([False, False, True, True], [ok for _, ok in observed])
        self.assertEqual(close[0], packet[2])
        for next_frame in ((close, person, [True, False, False], {"absence": {"helmet": .8}}),
                           (close, person, [False, False, True], {"contradictions": ["vest"]}),
                           (close, (235, 70, 365, 380), [True, False, True], {}),
                           ([[220, 120, 340, 230]], person, [True, False, True], {}),
                           (close + [[235, 120, 345, 230]], person, [True, False, True], {}),
                           (close + [[235, 120, 345, 230]], person, [False] * 3, {"too_far": True}),
                           ([], None, [False] * 3, {})):
            observed, packet = self.run_detector_frames(confirmed + [next_frame], confirmation_frames=3)
            self.assertEqual([False, False, True, False], [ok for _, ok in observed])
            self.assertIsNone(packet)

    def test_same_person_retreat_keeps_pass_until_original_expiry(self):
        close = [[100, 100, 210, 210]]
        person = (80, 70, 240, 380)
        passed = (close, person, [True, False, True], {})
        retreat = ([[135, 125, 195, 190]], (110, 115, 210, 305), [False] * 3, {"too_far": True})
        return_without_new_hit = (close, person, [False] * 3, {})
        for camera in (0, 1):
            with self.subTest(camera=camera):
                observations, packet = self.run_detector_frames([passed, retreat], camera=camera, hold_seconds=3)
                self.assertEqual(([True, False, True], True), observations[-1])
                self.assertIsNone(packet)

                _, packet = self.run_detector_frames([passed, retreat, return_without_new_hit],
                                                      camera=camera, hold_seconds=3)
                self.assertIsNotNone(packet[5]["clothes_gate_token"])

                trace = []
                _, packet = self.run_detector_frames([passed] + [retreat] * 20 + [return_without_new_hit],
                                                      camera=camera, hold_seconds=3, trace_lines=trace)
                self.assertIsNone(packet)
                self.assertTrue(json.loads(trace[1].split("] ", 1)[1])["gate_valid"])
                self.assertFalse(json.loads(trace[-2].split("] ", 1)[1])["gate_valid"])

    def test_both_modes_use_only_central_crop_and_zoom_can_retry_at_higher_resolution(self):
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        frame[:, :100] = 255
        frame[:, 300:] = 255
        result = SimpleNamespace(boxes=[
            SimpleNamespace(cls=cls, conf=[score], xyxy=np.array([bounds]))
            for cls, score, bounds in ((3, .45, (50, 100, 150, 270)),
                                       (0, .80, (75, 96, 125, 130)),
                                       (4, .70, (56, 162, 144, 235)))])
        for zoom in (False, True):
            model = Mock(names={0: "helmet", 3: "person", 4: "vest"},
                         side_effect=[[SimpleNamespace(boxes=[])], [result]])
            person, observed, details = detect_person_ppe(model, frame, {}, min_face=100, enable_zoom=zoom)
            self.assertEqual((150, 100, 250, 270) if zoom else None, person)
            self.assertEqual([zoom, False, zoom], observed)
            self.assertEqual(2 if zoom else 1, model.call_count)
            self.assertEqual([640, 960] if zoom else [640],
                             [call.kwargs["imgsz"] for call in model.call_args_list])
            for call in model.call_args_list:
                image = call.kwargs["source"]
                self.assertEqual((400, 200, 3), image.shape)
                self.assertFalse(image.any())
            if zoom:
                self.assertEqual((175, 96, 225, 130), details["helmet"]["box"])

    def test_normal_mode_uses_min_face_with_a_body_width_fallback(self):
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        result = SimpleNamespace(boxes=[
            SimpleNamespace(cls=cls, conf=[.8], xyxy=np.array([bounds]))
            for cls, bounds in ((3, (50, 80, 150, 350)),
                                (0, (76, 75, 125, 124)),
                                (4, (62, 165, 140, 285)))])
        for min_face, face, zoom, expected in (
                (50, [175, 95, 225, 145], False, True),
                (50, [176, 95, 225, 145], False, False),
                (44, None, False, True),
                (45, None, False, False),
                (50, None, True, True)):
            with self.subTest(min_face=min_face, face=face, zoom=zoom):
                model = Mock(names={0: "helmet", 3: "person", 4: "vest"}, return_value=[result])
                person, observed, details = detect_person_ppe(
                    model, frame, {}, min_face=min_face, face_box=face, enable_zoom=zoom)
                self.assertEqual((150, 80, 250, 350), person)
                self.assertEqual([expected, False, expected], observed)
                self.assertEqual(not expected, details.get("too_far", False))
                model.assert_called_once()

    def test_person_ppe_rejects_ambiguity_absence_and_unassociated_gear(self):
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        person = (3, .75, (30, 50, 150, 360))
        helmet = (0, .80, (60, 45, 120, 110))
        vest = (4, .80, (45, 153, 135, 260))
        for boxes, expected in (
                ([person, helmet, vest], [True, False, True]),
                ([helmet, vest], [False, False, False]),
                ([person, helmet, vest, (3, .65, (145, 100, 199, 350))], [False, False, False]),
                ([(3, .75, (155, 50, 200, 360)), helmet, vest], [False, False, False]),
                ([person, helmet, vest, (1, .85, (60, 45, 120, 110))], [True, False, False]),
                ([person, (0, .90, (61, 110, 119, 195)), vest], [True, False, False]),
                ([person, helmet, (4, .90, (0, 185, 25, 270))], [False, False, True])):
            with self.subTest(boxes=boxes):
                model = Mock(names={0: "helmet", 1: "no-helmet", 3: "person", 4: "vest"},
                             return_value=[SimpleNamespace(boxes=[
                                 SimpleNamespace(cls=cls, conf=[score], xyxy=np.array([bounds]))
                                 for cls, score, bounds in boxes])])
                _, observed, _ = detect_person_ppe(model, frame, {}, min_face=50)
                self.assertEqual(expected, observed)

    def test_vest_recheck_filters_cropped_shirt_predictions_but_preserves_corroborated_vest(self):
        frame = np.zeros((1440, 2560, 3), dtype=np.uint8)
        crop_person = (3, .682, (36, 158, 1109, 1434))
        crop_helmet = (0, .805, (289, 156, 862, 553))
        wide_person = (3, .841, (619, 139, 1766, 1434))
        wide_no_vest = (2, .545, (696, 881, 1735, 1432))
        wide_vest = (4, .62, (690, 849, 1700, 1434))
        cases = (
            ((4, .488, (0, 856, 1180, 1434)), [wide_person, wide_no_vest], False),
            ((4, .59, (0, 856, 1180, 1434)), [wide_person, wide_no_vest], False),
            ((4, .34, (95, 871, 1050, 1432)), [wide_person], False),
            ((4, .34, (95, 871, 1050, 1432)), [wide_person, wide_vest], True),
            ((4, .34, (95, 871, 1050, 1432)), [(3, .90, (1280, 160, 1660, 1434)),
                                             (4, .90, (1301, 849, 1640, 1434))], False),
        )

        def result(boxes):
            return [SimpleNamespace(boxes=[
                SimpleNamespace(cls=cls, conf=[score], xyxy=np.array([box])) for cls, score, box in boxes
            ])]

        for candidate, verification, expected in cases:
            with self.subTest(candidate=candidate, verification=verification):
                model = Mock(names={0: "helmet", 2: "no-vest", 3: "person", 4: "vest"},
                             side_effect=[result((crop_person, crop_helmet, candidate)), result(verification)])
                _, observed, details = detect_person_ppe(
                    model, frame, {"Clothes_device": "cpu"}, min_face=409.6, face_box=[996, 463, 1423, 933])
                self.assertEqual([expected, False, True], observed)
                self.assertEqual(expected, details["vest_recheck"]["accepted"])
                self.assertEqual(not expected, "vest" in details["contradictions"])
                self.assertEqual([(1440, 1280, 3), (1440, 2560, 3)],
                                 [call.kwargs["source"].shape for call in model.call_args_list])
                self.assertEqual(["cpu", "cpu"], [call.kwargs["device"] for call in model.call_args_list])

    def test_custom_confidence_thresholds_preserve_absence_and_vest_recheck(self):
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        person = (3, .75, (30, 50, 150, 360))
        helmet = (0, .47, (60, 45, 120, 110))
        vest = (4, .22, (45, 153, 135, 260))
        cases = (
            (.50, .25, [], True, [False, False, False], .25),
            (.45, .25, [], True, [False, False, True], .25),
            (.45, .20, [], True, [True, False, True], .20),
            (.45, .20, [], False, [False, False, True], .20),
            (.45, .20, [(1, .49, helmet[2])], True, [True, False, True], .20),
            (.45, .20, [(1, .52, helmet[2])], True, [True, False, False], .20),
        )
        for helmet_min, vest_min, extra, corroborated, expected, model_min in cases:
            with self.subTest(helmet_min=helmet_min, vest_min=vest_min, extra=extra, corroborated=corroborated):
                def predict(*, source, conf, **options):
                    if source.shape[1] == frame.shape[1]:
                        boxes = [person, vest] if corroborated else [person]
                        offset = 100
                    else:
                        boxes = [person, helmet, vest, *extra]
                        offset = 0
                    return [SimpleNamespace(boxes=[SimpleNamespace(cls=cls, conf=[score], xyxy=np.array([
                        (x1 + offset, y1, x2 + offset, y2)
                    ])) for cls, score, (x1, y1, x2, y2) in boxes if score >= conf])]

                model = Mock(names={0: "helmet", 1: "no-helmet", 3: "person", 4: "vest"}, side_effect=predict)
                config = {"Clothes_helmet_min_confidence": helmet_min, "Clothes_vest_min_confidence": vest_min}
                _, observed, details = detect_person_ppe(model, frame, config, min_face=50)
                self.assertEqual(expected, observed)
                self.assertEqual([model_min] * model.call_count, [call.kwargs["conf"] for call in model.call_args_list])
                if vest_min == .20:
                    self.assertEqual(corroborated, details["vest_recheck"]["accepted"])

    def test_long_distance_helmet_can_be_found_without_full_frame_mesh(self):
        detect = method("init/model.py", "Detector", "clothes_detector", {
            "cv2": cv2, "CONFIG": {"Clothes_gate_mode": "helmet_only"},
            "HELMET_MIN_CONFIDENCE": HELMET_MIN_CONFIDENCE, "clothes_requires_vest": clothes_requires_vest,
            "recognition_roi_bounds": recognition_roi_bounds, "clothes_model_helmet_class": lambda: 0,
            "CLOTHES_INTERNAL_HELMET_CLASS": 2, "CLOTHES_INTERNAL_VEST_CLASS": 0})
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        frame[60, 144] = 255
        coordinates = Mock()
        coordinates.cpu.return_value.numpy.return_value = np.array([11, 20, 101, 70])
        helmet = SimpleNamespace(cls=0, conf=[.85], xyxy=[coordinates])

        def infer(source, **kwargs):
            return [SimpleNamespace(boxes=[helmet] if np.all(source[0, 0] == 255) else [])]

        detector = SimpleNamespace(frame_num=0, system=SimpleNamespace(
            model_clothes=Mock(names={0: "helmet"}, side_effect=infer)),
            mp_handler=SimpleNamespace(detect_mesh=lambda _: None),
            apply_mask=lambda image: (image[:, 100:300], 100))
        for zoom in (False, True):
            state = [False] * 3
            boxes, details = detect(detector, 0, state, frame=frame,
                                    target_face_box=[180, 120, 220, 160], enable_zoom=zoom)
            self.assertEqual(zoom, state[2])
            self.assertEqual([(2, [155, 80, 245, 130])] if zoom else [], boxes)
            self.assertEqual("target_head" if zoom else None, details["helmet"].get("source"))

    def test_low_confidence_crop_boxes_do_not_turn_ppe_green(self):
        config = {"Clothes_gate_mode": "helmet_and_vest"}
        detect = method("init/model.py", "Detector", "clothes_detector", {
            "cv2": cv2, "LOGGER": Mock(), "CONFIG": config, "HELMET_MIN_CONFIDENCE": HELMET_MIN_CONFIDENCE,
            "recognition_roi_bounds": recognition_roi_bounds,
            "clothes_requires_vest": clothes_requires_vest,
            "clothes_model_helmet_class": lambda: 0, "clothes_model_vest_class": lambda: 4,
            "CLOTHES_INTERNAL_HELMET_CLASS": 2, "CLOTHES_INTERNAL_VEST_CLASS": 0})

        def box(cls, confidence, coordinates):
            tensor = Mock()
            tensor.cpu.return_value.numpy.return_value = np.array(coordinates)
            return SimpleNamespace(cls=cls, conf=[confidence], xyxy=[tensor])

        cases = ((.10, .10, None, 0, [False, False, False]),
                 (.19, .90, None, 0, [True, False, False]),
                 (.90, .24, None, 0, [False, False, True]),
                 (.4086, .90, None, 0, [True, False, False]),
                 (.507691, .90, None, 0, [True, False, True]),
                 (.50, .25, None, 0, [True, False, True]),
                 (.90, .90, None, 0, [True, False, True]),
                 (None, None, .99, 0, [False, False, False]),
                 (.90, .90, .99, 0, [False, False, False]),
                 (.90, .90, .90, 0, [False, False, False]),
                 (.90, .90, .30, 0, [True, False, True]),
                 (.90, .90, .99, 300, [True, False, True]))
        for helmet_conf, vest_conf, absent_conf, shift, expected in cases:
            with self.subTest(helmet_conf=helmet_conf, vest_conf=vest_conf, absent_conf=absent_conf, shift=shift):
                frame = np.zeros((400, 400, 3), dtype=np.uint8)
                boxes = [
                    box(0, helmet_conf, [95, 50, 205, 130]),
                    box(4, vest_conf, [50, 200, 250, 390])
                ] if helmet_conf is not None else []
                if absent_conf is not None:
                    boxes += [box(1, absent_conf, [95 + shift, 50, 205 + shift, 130]),
                              box(2, absent_conf, [50 + shift, 200, 250 + shift, 390])]
                model = Mock(names={0: "helmet", 1: "no-helmet", 2: "no-vest", 4: "vest"},
                             return_value=[SimpleNamespace(boxes=boxes)])
                detector = SimpleNamespace(frame_num=0,
                    system=SimpleNamespace(model_clothes=model, state=SimpleNamespace(frame=[frame])),
                    mp_handler=SimpleNamespace(detect_mesh=Mock(return_value=[SimpleNamespace(landmark=[])]),
                        detect_pose=Mock(return_value=SimpleNamespace(
                            pose_landmarks=SimpleNamespace(landmark=[SimpleNamespace(x=.375)])))),
                    apply_mask=lambda image: (image, 0),
                    _crop_head_mesh=lambda *args: (frame, 0, 0),
                    _crop_body_pose=lambda *args: (frame, 0, 0))
                state = [False] * 3
                _, details = detect(detector, 0, state, target_face_box=[100, 100, 200, 200])
                self.assertEqual(expected, state)
                self.assertEqual(expected[2], details["helmet"]["detected"])
                self.assertEqual(expected[0], details["vest"]["detected"])

    def test_helmet_only_rejects_a_high_confidence_box_covering_the_lower_face(self):
        detect = method("init/model.py", "Detector", "clothes_detector", {
            "cv2": cv2, "CONFIG": {"Clothes_gate_mode": "helmet_only"},
            "HELMET_MIN_CONFIDENCE": HELMET_MIN_CONFIDENCE, "clothes_requires_vest": clothes_requires_vest,
            "recognition_roi_bounds": recognition_roi_bounds, "clothes_model_helmet_class": lambda: 0,
            "CLOTHES_INTERNAL_HELMET_CLASS": 2, "CLOTHES_INTERNAL_VEST_CLASS": 0})
        frame = np.zeros((400, 400, 3), dtype=np.uint8)
        for bottom, expected in ((164, False), (148, False), (134, False), (133, True)):
            coordinates = Mock()
            coordinates.cpu.return_value.numpy.return_value = np.array([95, 50, 205, bottom])
            model = Mock(names={0: "helmet"},
                         return_value=[SimpleNamespace(boxes=[SimpleNamespace(
                             cls=0, conf=[.85], xyxy=[coordinates])])])
            detector = SimpleNamespace(frame_num=0, system=SimpleNamespace(model_clothes=model),
                                       mp_handler=SimpleNamespace(
                                           detect_mesh=lambda _: [SimpleNamespace(landmark=[])]),
                                       _crop_head_mesh=lambda *args: (frame, 0, 0),
                                       apply_mask=lambda image: (image, 0))
            state = [False] * 3
            _, details = detect(detector, 0, state, frame=frame, target_face_box=[100, 100, 200, 200])
            self.assertEqual([False, False, expected], state)
            self.assertEqual("head_crop" if expected else None, details["helmet"].get("source"))

    def test_helmet_only_skips_pose_and_vest_inference(self):
        detector_method = method("init/model.py", "Detector", "clothes_detector", {
            "cv2": cv2, "time": functions.time, "LOGGER": Mock(), "HELMET_MIN_CONFIDENCE": HELMET_MIN_CONFIDENCE,
            "recognition_roi_bounds": recognition_roi_bounds,
            "clothes_requires_vest": clothes_requires_vest,
            "clothes_model_helmet_class": lambda: 0, "clothes_model_vest_class": lambda: 4,
            "CLOTHES_INTERNAL_HELMET_CLASS": 2, "CLOTHES_INTERNAL_VEST_CLASS": 0})
        for mode in ("helmet_only", "helmet_and_vest"):
            detector_method.__globals__["CONFIG"] = {"Clothes_gate_mode": mode}
            frame = np.zeros((64, 64, 3), dtype=np.uint8)
            model = Mock(names={0: "helmet", 4: "vest"}, return_value=[SimpleNamespace(boxes=[])])
            detector = SimpleNamespace(
                frame_num=0,
                system=SimpleNamespace(model_clothes=model, state=SimpleNamespace(frame=[frame])),
                mp_handler=SimpleNamespace(detect_mesh=Mock(return_value=[]),
                    detect_pose=Mock(return_value=SimpleNamespace(pose_landmarks=None))),
                apply_mask=lambda image: (image, 0))
            states = [False] * 3
            detections, details = detector_method(detector, 0, states)
            self.assertEqual([], detections)
            self.assertEqual([False] * 3, states)
            self.assertFalse(details["vest"]["detected"])
            self.assertEqual(mode == "helmet_and_vest", detector.mp_handler.detect_pose.called)

    def test_missing_model_or_classes_blocks_and_valid_model_can_be_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "models").mkdir()
            config = {"Clothes_model": "ppe.pt", "Clothes_gate_mode": "helmet_only"}
            model = SimpleNamespace(names={0: "helmet"})
            factory = Mock(return_value=model)
            load = method("main.py", "FaceRecognitionSystem", "load_clothes_model", {
                "os": os, "Path": Path, "__file__": str(root / "main.py"),
                "CONFIG": config, "YOLO": factory, "LOGGER": Mock(),
                "required_clothes_classes": required_clothes_classes,
                "dual_entry_clothes_enabled": dual_entry_clothes_enabled,
                "clothes_device_args": clothes_device_args,
                "clothes_person_class": clothes_person_class})
            system = SimpleNamespace(health=Mock(), _set_parallel_clothes_cpu_threads=Mock())
            load(system)
            factory.assert_not_called()
            self.assertIsNone(system.model_clothes)
            system.health.set.assert_called_with(models=False)
            (root / "models/ppe.pt").write_bytes(b"fixture")
            load(system)
            self.assertIsNone(system.model_clothes)
            system.health.set.assert_called_with(models=False)
            factory.reset_mock()
            model.names[3] = "person"
            load(system)
            self.assertIs(model, system.model_clothes)
            system.health.set.assert_called_with(models=True)
            load(system)
            factory.assert_called_once()
            config["Clothes_gate_mode"] = "helmet_and_vest"
            load(system)
            self.assertIsNone(system.model_clothes)
            system.health.set.assert_called_with(models=False)
            model.names[4] = "vest"
            load(system)
            self.assertIs(model, system.model_clothes)

    def test_parallel_models_use_independent_locks_and_fall_back_to_shared(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "models").mkdir()
            (root / "models/ppe.pt").write_bytes(b"fixture")
            config = dict(DUAL_ENTRY, Clothes_model="ppe.pt", Clothes_device="cpu")
            primary, secondary = [Mock(names={0: "helmet", 3: "person", 4: "vest"}, predictor=None)
                                  for _ in range(2)]
            for model in (primary, secondary):
                model.predict.side_effect = lambda model=model, **_: setattr(
                    model, "predictor", SimpleNamespace(device=SimpleNamespace(type="cpu")))
            factory = Mock(side_effect=[primary, secondary])
            logger = Mock()
            load = method("main.py", "FaceRecognitionSystem", "load_clothes_model", {
                "os": os, "Path": Path, "__file__": str(root / "main.py"),
                "CONFIG": config, "YOLO": factory, "LOGGER": logger, "np": np,
                "PPE_INPUT_SIZE": PPE_INPUT_SIZE, "dual_entry_clothes_enabled": dual_entry_clothes_enabled,
                "clothes_device_args": clothes_device_args,
                "required_clothes_classes": required_clothes_classes, "clothes_person_class": clothes_person_class})
            select = method("main.py", "FaceRecognitionSystem", "clothes_model_for", {})
            threads = 8

            def set_threads(value):
                nonlocal threads
                threads = value

            configure_threads = method("main.py", "FaceRecognitionSystem", "_set_parallel_clothes_cpu_threads", {
                "torch": SimpleNamespace(get_num_threads=lambda: threads, set_num_threads=set_threads)})
            system = SimpleNamespace(health=Mock(), clothes_model_lock=threading.Lock(),
                                     secondary_clothes_model_lock=threading.Lock())
            system._set_parallel_clothes_cpu_threads = lambda enabled: configure_threads(system, enabled)

            with patch.dict(os.environ, {"PPE_PARALLEL": "0"}):
                load(system)
            self.assertEqual(select(system, 0), select(system, 1))
            self.assertEqual(8, threads)
            primary.predict.assert_not_called()

            with patch.dict(os.environ):
                os.environ.pop("PPE_PARALLEL", None)
                load(system)
                load(system)
            self.assertEqual(2, factory.call_count)
            self.assertEqual(4, threads)
            self.assertIs(primary, select(system, 0)[0])
            self.assertIs(secondary, select(system, 1)[0])
            self.assertEqual(["cpu", "cpu"], [model.predict.call_args.kwargs["device"] for model in (primary, secondary)])

            both_running = threading.Barrier(2, timeout=2)

            def infer(camera):
                model, lock = select(system, camera)
                with lock:
                    both_running.wait()
                    return model

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual([primary, secondary], list(pool.map(infer, (0, 1))))

            with patch.dict(os.environ, {"PPE_PARALLEL": "1"}):
                config["Schedule"] = {"enabled": True, "mode": "always_out"}
                load(system)
                self.assertEqual(select(system, 0), select(system, 1))
                self.assertEqual(8, threads)
                config["Schedule"] = DUAL_ENTRY["Schedule"]
                factory.side_effect = RuntimeError("second model unavailable")
                load(system)
            self.assertEqual(select(system, 0), select(system, 1))
            self.assertIs(primary, select(system, 0)[0])
            system.health.set.assert_called_with(models=True)
            logger.warning.assert_called_once()

    def test_required_classes_reject_duplicate_or_negative_mapping(self):
        for config in ({"Clothes_model_helmet_class": -1}, {"Clothes_model_vest_class": 0}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                required_clothes_classes(config)
        self.assertEqual([0], required_clothes_classes(
            {"Clothes_gate_mode": "helmet_only", "Clothes_model_vest_class": "unused"}))


class ClothesSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_face_width_percentages_scale_to_original_frame(self):
        legacy = {"min_face": 300, "max_face": 700, "inCamera": {"min_face": 400}}
        for width, minimum, maximum in (
            (1920, 307.2, 691.2),
            (2560, 409.6, 921.6),
            (3840, 614.4, 1382.4),
        ):
            with self.subTest(width=width):
                self.assertEqual((minimum, maximum), face_width_limits(legacy, 0, width))
                self.assertEqual((minimum, maximum), face_width_limits(legacy, 1, width))

    def test_face_width_settings_roundtrip_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            legacy_data = {**default_config, "min_face_percent": 17.5, "test_mod": True}
            path.write_text(json.dumps(legacy_data))
            rebuilt_path = Path(directory) / "rebuilt.json"
            rebuilt_path.write_text(json.dumps(legacy_data))
            update_config_file(rebuilt_path)
            rebuilt = json.loads(rebuilt_path.read_text())
            self.assertEqual(17.5, rebuilt["inCamera"]["min_face_percent"])
            self.assertEqual(17.5, rebuilt["outCamera"]["min_face_percent"])
            self.assertNotIn("min_face_percent", rebuilt)
            with patch("ui.config_window.CONFIG_PATH", str(path)), patch.object(web, "CONFIG_PATH", str(path)):
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["logged_in"] = True
                legacy = client.get("/api/config").json
                self.assertEqual(17.5, legacy["inCamera"]["min_face_percent"])
                self.assertEqual(17.5, legacy["outCamera"]["min_face_percent"])
                self.assertNotIn("min_face_percent", legacy)
                self.assertNotIn("test_mod", legacy)
                self.assertEqual(400, client.post("/api/config", json={"inCamera": {"min_face_percent": None}}).status_code)
                response = client.post("/api/config", json={"inCamera": {"min_face_percent": 15.625987}})
                self.assertTrue(response.json["success"])
                window = ConfigWindow()
                try:
                    self.assertEqual("15.6 %", window.min_face_in.text())
                    self.assertEqual("17.5 %", window.min_face_out.text())
                    self.assertEqual("36.0 %", window.max_face.text())
                    window.min_face_out.setValue(16.125987)
                    window.max_face.setValue(17.123456)
                    with patch.object(window, "restart_system"):
                        window.save_config()
                    self.assertEqual(400, client.post("/api/config", json={"max_face_percent": 16}).status_code)
                    cfg = client.get("/api/config").json
                    self.assertEqual(15.625987, cfg["inCamera"]["min_face_percent"])
                    self.assertEqual(16.125987, cfg["outCamera"]["min_face_percent"])
                    self.assertEqual(17.123456, cfg["max_face_percent"])
                finally:
                    window.close()

    def test_desktop_two_choices_and_roundtrip_including_disabled_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(default_config))
            with patch("ui.config_window.CONFIG_PATH", str(path)):
                window = ConfigWindow()
                try:
                    self.assertEqual(2, window.clothes_gate_mode.count())
                    self.assertEqual("helmet_and_vest", window.clothes_gate_mode.currentData())
                    self.assertFalse(window.clothes_gate_mode.isEnabled())
                    for mode in ("helmet_only", "helmet_and_vest"):
                        window.chk_clothes.setChecked(True)
                        self.assertTrue(window.clothes_gate_mode.isEnabled())
                        window.clothes_gate_mode.setCurrentIndex(window.clothes_gate_mode.findData(mode))
                        with patch.object(window, "restart_system"):
                            window.save_config()
                        window.load_config()
                        self.assertEqual(mode, window.clothes_gate_mode.currentData())
                        window.chk_clothes.setChecked(False)
                        with patch.object(window, "restart_system"):
                            window.save_config()
                        self.assertEqual(mode, json.loads(path.read_text())["Clothes_gate_mode"])
                finally:
                    window.close()

    def test_filter_settings_roundtrip_between_desktop_and_web(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            legacy = {key: value for key, value in default_config.items() if key != "recognition_filters"}
            path.write_text(json.dumps(legacy))
            with patch("ui.config_window.CONFIG_PATH", str(path)), patch.object(web, "CONFIG_PATH", str(path)):
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["logged_in"] = True
                self.assertIn(b'name="recognition_filters.eye_closure"', client.get("/").data)
                cfg = client.get("/api/config").json
                self.assertTrue(cfg["recognition_filters"]["eye_closure"])
                self.assertFalse(cfg["recognition_filters"]["sunset"])
                cfg["recognition_filters"]["eye_closure"] = False
                self.assertTrue(client.post("/api/config", json=cfg).json["success"])
                window = ConfigWindow()
                try:
                    self.assertFalse(window.filter_checks["eye_closure"].isChecked())
                    window.filter_checks["sunset"].setChecked(True)
                    with patch.object(window, "restart_system"):
                        window.save_config()
                    stored = client.get("/api/config").json["recognition_filters"]
                    self.assertTrue(stored["sunset"])
                    self.assertFalse(stored["eye_closure"])
                    cfg["recognition_filters"]["eye_closure"] = "false"
                    self.assertEqual(400, client.post("/api/config", json=cfg).status_code)
                    self.assertEqual(stored, client.get("/api/config").json["recognition_filters"])
                finally:
                    window.close()

    def test_pose_and_eye_filters_can_be_disabled_independently(self):
        check = method("init/model.py", "Comparison", "check_face_quality", {
            "recognition_roi_bounds": recognition_roi_bounds})
        comparator = SimpleNamespace(frame_num=0, system=SimpleNamespace(
            state=SimpleNamespace(frame_mtcnn=[None])))
        box = [400, 100, 900, 600]
        points = [[500, 250], [800, 250], [650, 350], [550, 450], [750, 450]]
        gaze = (True, "Pass", (0, 24, 0), 0.08)
        filters = recognition_filters({})
        self.assertIn("SideFaceGeometry", check(comparator, box, points, 1300, 800, gaze, filters=filters)[1])
        filters["head_pose"] = False
        self.assertIn("眼睛閉合", check(comparator, box, points, 1300, 800, gaze, filters=filters)[1])
        filters["eye_closure"] = False
        score, msg, _ = check(comparator, box, points, 1300, 800, gaze, filters=filters)
        self.assertEqual("Pass", msg)
        self.assertLess(score, 1.0)

    def test_single_camera_updates_both_icon_widgets(self):
        show = method("main.py", "CameraSystem", "show_save", {
            "QPixmap": QPixmap, "main_path": str(ROOT)})
        clock = Mock()
        update_screen = method("main.py", "CameraSystem", "updata_screen", {"time": clock})
        cases = (
            ("helmet_only", True, False, False, ("R", "R")),
            ("helmet_only", True, True, False, ("G", "G")),
            ("helmet_only", False, True, False, None),
            ("helmet_and_vest", True, True, False, ("G", "R")),
            ("helmet_and_vest", True, False, True, ("R", "G")),
        )
        for mode, is_entry, helmet, vest, colors in cases:
            with self.subTest(mode=mode, is_entry=is_entry, helmet=helmet, vest=vest), patch.object(
                    functions, "CONFIG", {"Clothes_gate_mode": mode}):
                gate = functions.ClothesGateState()
                gate.observe([vest, False, helmet], 100)

                window = MainWindow(lambda: None, 0)
                try:
                    cam = SimpleNamespace(
                        win=window, frame_num=0, clothes_de=True, stop_threads=False,
                        clothes_gate=SimpleNamespace(icon_status=lambda: gate.icon_status(101)),
                        show_frame=np.zeros((1, 1, 3), dtype=np.uint8),
                        _is_entry_active=Mock(return_value=is_entry), _sync_window_title=Mock(),
                        show_main=lambda _: QPixmap(), shwo_head=QPixmap, show_hint=Mock(return_value=("", "")))
                    cam.show_save = lambda: show(cam)
                    icons = (window.img3, window.img4)
                    window.update_visibility(icons, not is_entry)
                    clock.sleep.side_effect = [None, None]

                    def stop_after_update():
                        cam.stop_threads = True
                        return "", ""

                    cam.show_hint.side_effect = stop_after_update
                    update_screen(cam)
                    for i, (widget, item) in enumerate(zip(icons, ("helmet", "vest"))):
                        self.assertEqual(not is_entry, widget.isHidden())
                        if is_entry:
                            expected = QPixmap(str(ROOT / "other" / f"{item}_{colors[i]}.png"))
                            self.assertFalse(expected.isNull())
                            self.assertEqual(expected.toImage(), widget.pixmap().toImage())
                finally:
                    window.my_thread.wait(1000)
                    window.close()

    def test_ota_and_config_generator_preserve_site_mode_and_model(self):
        manifest = json.loads((ROOT / "ota/deploy.json").read_text())
        self.assertEqual(default_config, manifest["defaults"])
        site = {"Clothes_gate_mode": "helmet_only", "Clothes_model": "site.pt",
                "Clothes_device": "cpu", "Clothes_model_helmet_class": 3, "Clothes_model_vest_class": 7,
                "Clothes_confirmation_frames": 2, "Clothes_helmet_min_confidence": .55, "Clothes_vest_min_confidence": .30}
        for result in (merge_config(default_config, site), migrate_config(manifest["defaults"], site, [])):
            for key, value in site.items():
                self.assertEqual(value, result[key])
        self.assertEqual("helmet_and_vest", migrate_config(default_config, {}, [])["Clothes_gate_mode"])

    def test_ppe_thresholds_roundtrip_between_desktop_and_web_with_validation(self):
        defaults = clothes_thresholds({})
        custom = {"Clothes_confirmation_frames": 2, "Clothes_helmet_min_confidence": .45,
                  "Clothes_vest_min_confidence": .30}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({key: value for key, value in default_config.items() if key not in defaults}))
            with patch("ui.config_window.CONFIG_PATH", str(path)), patch.object(web, "CONFIG_PATH", str(path)):
                client = web.app.test_client()
                with client.session_transaction() as session:
                    session["logged_in"] = True
                page = client.get("/").data
                loaded = client.get("/api/config").json
                for key, value in defaults.items():
                    self.assertIn(f'name="{key}"'.encode(), page)
                    self.assertEqual(value, loaded[key])
                self.assertTrue(client.post("/api/config", json=custom).json["success"])
                before = path.read_bytes()
                for key, invalid in (("Clothes_confirmation_frames", (None, True, 0, 2.5, 11, "2")),
                                     ("Clothes_helmet_min_confidence", (False, 0, .345, 1.01)),
                                     ("Clothes_vest_min_confidence", (None, -.2, 1.01, float("nan")))):
                    for value in invalid:
                        with self.subTest(key=key, value=value):
                            self.assertEqual(400, client.post("/api/config", json={key: value}).status_code)
                self.assertEqual(before, path.read_bytes())
                window = ConfigWindow()
                try:
                    for key, value in custom.items():
                        self.assertEqual(value, window.clothes_threshold_inputs[key].value())
                    self.assertEqual("2", window.clothes_threshold_inputs["Clothes_confirmation_frames"].text())
                    window.clothes_threshold_inputs["Clothes_confirmation_frames"].setValue(4)
                    with patch.object(window, "restart_system") as restart:
                        window.save_config()
                    restart.assert_called_once()
                    loaded = client.get("/api/config").json
                    self.assertEqual({**custom, "Clothes_confirmation_frames": 4},
                                     {key: loaded[key] for key in custom})
                finally:
                    window.close()

    def test_web_roundtrip_and_invalid_mode_rejected_without_write(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(web, "CONFIG_PATH", str(Path(directory)/"config.json")):
            client = web.app.test_client()
            with client.session_transaction() as session:
                session["logged_in"] = True
            for mode in ("helmet_only", "helmet_and_vest"):
                response = client.post("/api/config", json={"Clothes_gate_mode": mode})
                self.assertTrue(response.json["success"])
                self.assertEqual(mode, client.get("/api/config").json["Clothes_gate_mode"])
            with patch.object(web, "save_config_file") as save:
                response = client.post("/api/config", json={"Clothes_gate_mode": "unknown"})
                self.assertEqual(400, response.status_code)
                save.assert_not_called()
            client.post("/api/config", json={"theme": "dark"})
            self.assertEqual("helmet_and_vest", client.get("/api/config").json["Clothes_gate_mode"])


if __name__ == "__main__":
    unittest.main()
