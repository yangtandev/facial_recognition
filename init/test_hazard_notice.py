import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import requests
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

import init.function as functions
from init.hazard_notice import HazardNoticeState, post_checked_recognition
from ui.config_window import ConfigWindow
from ui.user_show import MainWindow
from setting.build_config import default_config, merge_config


ENABLED = {"hazard_notice_enabled": True, "hazard_notice_seconds": 5}


class HazardRequestTest(unittest.TestCase):
    def setUp(self):
        self.api = SimpleNamespace(url="https://example.test/api/v1", location=1,
                                   face_recognition_url="/accesses/recognition_logs/")

    def response(self, code, body):
        return Mock(status_code=code, json=Mock(return_value=body))

    def test_201_and_202_parse_every_supported_status(self):
        for code in (201, 202):
            for status in ("signed", "unsigned", "disabled", "skipped", "unavailable"):
                with self.subTest(code=code, status=status), patch(
                        "init.hazard_notice.requests.post",
                        return_value=self.response(code, {"hazard_notice_status": status})):
                    self.assertEqual((code, status), post_checked_recognition(self.api, "EMP001", "in"))

    def test_json_boolean_timestamp_and_both_directions(self):
        for action, direction in (("in", "enter"), ("out", "exit")):
            with patch("init.hazard_notice.requests.post", return_value=self.response(201, {})) as post:
                post_checked_recognition(self.api, "EMP001", action)
            self.assertEqual("https://example.test/api/v1/accesses/recognition_logs/", post.call_args.args[0])
            data = post.call_args.kwargs["json"]
            self.assertIs(data["check_hazard_notice"], True)
            self.assertIs(type(data["timestamp"]), int)
            self.assertLess(data["timestamp"], 10**11)
            self.assertEqual(("EMP001", 1, direction), (data["staff_id"], data["location"], data["direction"]))

    def test_legacy_missing_unknown_and_invalid_bodies_are_not_unsigned(self):
        for body in ({}, "Direction could be wrong", None, [],
                     {"hazard_notice_status": "new-status"}, {"hazard_notice_status": ["unsigned"]}):
            with self.subTest(body=body), patch("init.hazard_notice.requests.post", return_value=self.response(202, body)):
                self.assertEqual((202, None), post_checked_recognition(self.api, "EMP001", "in"))
        response = self.response(202, None)
        response.json.side_effect = ValueError("non-JSON")
        with patch("init.hazard_notice.requests.post", return_value=response):
            self.assertEqual((202, None), post_checked_recognition(self.api, "EMP001", "in"))

    def test_error_status_does_not_parse_unsigned(self):
        for code in (200, 400, 403, 500):
            response = self.response(code, {"hazard_notice_status": "unsigned"})
            with patch("init.hazard_notice.requests.post", return_value=response):
                self.assertEqual((code, None), post_checked_recognition(self.api, "EMP001", "in"))
            response.json.assert_not_called()

    def test_network_error_remains_an_error(self):
        with patch("init.hazard_notice.requests.post", side_effect=requests.Timeout):
            with self.assertRaises(requests.Timeout):
                post_checked_recognition(self.api, "EMP001", "in")

    def test_unavailable_is_logged(self):
        with patch("init.hazard_notice.requests.post", return_value=self.response(201, {"hazard_notice_status": "unavailable"})), \
                patch("init.hazard_notice.LOGGER.warning") as warning:
            self.assertEqual((201, "unavailable"), post_checked_recognition(self.api, "EMP001", "in"))
        warning.assert_called_once()


class HazardStateTest(unittest.TestCase):
    def setUp(self):
        self.notice = HazardNoticeState(ENABLED)

    def test_only_unsigned_entry_reminds(self):
        for action in ("in", "out"):
            for status in ("signed", "unsigned", "disabled", "skipped", "unavailable", None, "unknown"):
                with self.subTest(action=action, status=status):
                    context = self.notice.begin("A", action)
                    self.notice.resolve(context, status)
                    self.assertEqual(status == "unsigned" and action == "in", self.notice.remaining() > 0)

    def test_default_off_and_disable_clear_reminder(self):
        self.assertIsNone(HazardNoticeState({}).begin("A", "in"))
        context = self.notice.begin("A", "in")
        self.notice.resolve(context, "unsigned")
        self.notice.configure({})
        self.assertEqual(0, self.notice.remaining())
        self.notice.resolve(context, "unsigned")
        self.assertEqual(0, self.notice.remaining())

    def test_switch_away_and_back_rejects_previous_response(self):
        old = self.notice.begin("A", "in")
        self.notice.set_person("B")
        self.notice.set_person("A")
        self.notice.resolve(old, "unsigned")
        self.assertEqual(0, self.notice.remaining())

    def test_face_loss_keeps_reminder_until_original_expiry(self):
        with patch("init.hazard_notice.time.monotonic", return_value=100):
            self.notice.resolve(self.notice.begin("A", "in"), "unsigned")
        for person in ("None", None, ""):
            with self.subTest(person=person), patch("init.hazard_notice.time.monotonic", return_value=102):
                self.notice.set_person(person)
                self.assertEqual(3, self.notice.remaining())
        with patch("init.hazard_notice.time.monotonic", return_value=105):
            self.assertEqual(0, self.notice.remaining())

    def test_face_loss_during_request_does_not_drop_result(self):
        context = self.notice.begin("A", "in")
        self.notice.set_person("None")
        self.notice.resolve(context, "unsigned")
        self.assertGreater(self.notice.remaining(), 0)

    def test_same_person_reapproaches_without_flicker_or_extending_countdown(self):
        with patch("init.hazard_notice.time.monotonic", return_value=100):
            self.notice.resolve(self.notice.begin("A", "in"), "unsigned")
        with patch("init.hazard_notice.time.monotonic", return_value=102):
            self.notice.set_person("None")
            self.notice.set_person("A")
            context = self.notice.begin("A", "in")
            self.assertEqual(3, self.notice.remaining())
            self.notice.resolve(context, "unsigned")
            self.assertEqual(3, self.notice.remaining())
        with patch("init.hazard_notice.time.monotonic", return_value=105):
            self.assertEqual(0, self.notice.remaining())

    def test_actual_person_switch_still_clears_visible_reminder(self):
        self.notice.resolve(self.notice.begin("A", "in"), "unsigned")
        self.notice.set_person("None")
        self.assertGreater(self.notice.remaining(), 0)
        self.notice.set_person("B")
        self.assertEqual(0, self.notice.remaining())

    def test_repeat_request_returning_after_expiry_does_not_redisplay(self):
        with patch("init.hazard_notice.time.monotonic", return_value=100):
            self.notice.resolve(self.notice.begin("A", "in"), "unsigned")
        with patch("init.hazard_notice.time.monotonic", return_value=104):
            repeat = self.notice.begin("A", "in")
        with patch("init.hazard_notice.time.monotonic", return_value=106):
            self.notice.resolve(repeat, "unsigned")
            self.assertEqual(0, self.notice.remaining())

    def test_new_signed_result_clears_unsigned_and_rejects_old_response(self):
        old = self.notice.begin("A", "in")
        self.notice.resolve(old, "unsigned")
        new = self.notice.begin("A", "in")
        self.assertGreater(self.notice.remaining(), 0)
        self.notice.resolve(old, "unsigned")
        self.notice.resolve(new, "signed")
        self.assertEqual(0, self.notice.remaining())

    def test_expiry_and_duplicate_response_do_not_restart_timer(self):
        context = self.notice.begin("A", "in")
        with patch("init.hazard_notice.time.monotonic", return_value=100):
            self.notice.resolve(context, "unsigned")
            self.assertEqual(5, self.notice.remaining())
        with patch("init.hazard_notice.time.monotonic", return_value=106):
            self.assertEqual(0, self.notice.remaining())
            self.notice.resolve(context, "unsigned")
            self.assertEqual(0, self.notice.remaining())

    def test_offline_response_and_previous_process_are_ignored(self):
        context = self.notice.begin("A", "in")
        context["created_at"] -= 31
        self.notice.resolve(context, "unsigned")
        self.assertEqual(0, self.notice.remaining())
        fresh = HazardNoticeState(ENABLED)
        fresh.resolve(context, "unsigned")
        self.assertEqual(0, fresh.remaining())


class HazardQueueTest(unittest.TestCase):
    def setUp(self):
        self.notice = HazardNoticeState(ENABLED)
        self.system = SimpleNamespace(state=SimpleNamespace(hazard_notices=[self.notice], check_time={}))
        self.func = Mock(__name__="face_recognition_in", return_value=202)

    def item(self, action="in"):
        context = self.notice.begin("EMP001", action)
        context["camera_num"] = 0
        return {"func_name": "face_recognition_" + action, "args": ["EMP001"],
                "staff_id": "EMP001", "action": action, "hazard_context": context}

    def test_queue_recreates_deleted_shared_target_without_replacing_link(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = os.path.join(directory, "shared", "data")
            app = os.path.join(directory, "app")
            os.mkdir(app)
            link = os.path.join(app, "data")
            os.symlink(shared, link)
            with patch.object(functions, "API_QUEUE_PATH", os.path.join(link, "pending.json")):
                item = self.item()
                functions._save_api_queue_locked([item])
                self.assertEqual([item], functions._load_api_queue_locked())
                os.unlink(os.path.join(shared, "pending.json"))
                os.rmdir(shared)
                functions._save_api_queue_locked([])
                self.assertEqual([], functions._load_api_queue_locked())
            self.assertTrue(os.path.islink(link))
            self.assertEqual(shared, os.readlink(link))

    def test_enqueue_storage_error_is_reported_without_killing_caller(self):
        self.system.health = Mock()
        with patch.object(functions, "_enqueue_api_retry", side_effect=OSError("disk full")):
            self.assertIs(False, functions.async_api_call(self.func, system=self.system))
        self.system.health.set.assert_called_with(api_queue=False)
        with patch.object(functions, "_enqueue_api_retry"):
            self.assertIs(True, functions.async_api_call(self.func, system=self.system))
        self.system.health.set.assert_called_with(api_queue=True)

    def test_failed_queue_replace_preserves_existing_pending_calls(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
                functions, "API_QUEUE_PATH", os.path.join(directory, "pending.json")):
            original = self.item()
            functions._save_api_queue_locked([original])
            with patch.object(functions.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    functions._save_api_queue_locked([])
            self.assertEqual([original], functions._load_api_queue_locked())
            functions._save_api_queue_locked([])
            self.assertEqual([], functions._load_api_queue_locked())

    def test_worker_survives_storage_error_and_retries(self):
        self.system.health = Mock()
        recovered = threading.Event()

        def save(items):
            if not recovered.is_set():
                recovered.set()
                raise PermissionError("read only")
            self.system._shutdown_flag = True

        with patch.object(functions, "_load_api_queue_locked", return_value=[]), \
                patch.object(functions, "_save_api_queue_locked", side_effect=save) as writer, \
                patch.object(functions.time, "sleep"):
            functions._ensure_api_retry_worker(self.system)
            self.system._api_retry_thread.join(2)
            self.assertFalse(self.system._api_retry_thread.is_alive())
            self.assertEqual(2, writer.call_count)
        self.system.health.set.assert_any_call(api_queue=False)
        self.system.health.set.assert_called_with(api_queue=True)

    def test_failed_enqueue_does_not_speak_success_or_open_door(self):
        self.system.state.last_direction = ["In", "Out"]
        self.system.state.hint_text = ["", ""]
        self.system.state.hazard_notices = [self.notice, HazardNoticeState(ENABLED)]
        self.system.speaker = Mock()
        self.system.health = Mock()
        config_data = dict(ENABLED, Schedule={"enabled": False}, Clothes_detection=False,
                           say={"in": "請進入", "out": "請離開"}, door="1")
        with patch.object(functions, "CONFIG", config_data), \
                patch.object(functions, "_enqueue_api_retry", side_effect=PermissionError("read only")), \
                patch.object(functions.threading, "Timer") as timer:
            for camera in (0, 1):
                functions.check_in_out(self.system, "測試人員", "EMP001", camera, False, 0.99)
                self.assertIn("儲存失敗", self.system.state.hint_text[camera])
        self.system.speaker.say.assert_not_called()
        timer.assert_not_called()
        self.system.health.set.assert_called_with(api_queue=False)

    def test_disabled_and_legacy_queue_use_original_function(self):
        item = self.item()
        for config_data in ({}, ENABLED):
            if config_data:
                item.pop("hazard_context")
            with patch.object(functions, "CONFIG", config_data), patch.object(functions, "post_checked_recognition") as post:
                self.assertEqual(202, functions._execute_queued_api(item, self.func, self.system))
                post.assert_not_called()
        self.assertEqual(2, self.func.call_count)

    def test_202_without_staff_or_success_uses_request_identity(self):
        item = self.item()
        with patch.object(functions, "CONFIG", ENABLED), patch(
                "init.hazard_notice.requests.post", return_value=Mock(
                    status_code=202, json=Mock(return_value={"detail": "duplicate", "hazard_notice_status": "unsigned"}))):
            self.assertEqual(202, functions._execute_queued_api(item, self.func, self.system))
        self.func.assert_not_called()
        self.assertGreater(self.notice.remaining(), 0)

    def test_failure_then_retry_keeps_request_context(self):
        item = self.item()
        with patch.object(functions, "CONFIG", ENABLED), patch.object(
                functions, "post_checked_recognition", side_effect=[(500, None), (201, "unsigned")]):
            self.assertEqual(500, functions._execute_queued_api(item, self.func, self.system))
            self.assertEqual(0, self.notice.remaining())
            self.assertEqual(201, functions._execute_queued_api(item, self.func, self.system))
        self.assertGreater(self.notice.remaining(), 0)

    def test_switching_people_during_request_rejects_response(self):
        item = self.item()
        def response(*args):
            self.notice.set_person("OTHER")
            return 201, "unsigned"
        with patch.object(functions, "CONFIG", ENABLED), patch.object(functions, "post_checked_recognition", side_effect=response):
            self.assertEqual(201, functions._execute_queued_api(item, self.func, self.system))
        self.assertEqual(0, self.notice.remaining())

    def test_queue_persists_context_and_success_preserves_existing_callback(self):
        self.system._api_retry_lock = threading.Lock()
        context = self.item()["hazard_context"]
        with tempfile.TemporaryDirectory() as directory, patch.object(
                functions, "API_QUEUE_PATH", os.path.join(directory, "pending.json")), \
                patch.object(functions, "_ensure_api_retry_worker"):
            functions.async_api_call(self.func, ("EMP001",), system=self.system,
                                     staff_id="EMP001", action="in", hazard_context=context)
            queued = functions._load_api_queue_locked()
            self.assertEqual(context, queued[0]["hazard_context"])
            self.assertEqual(["EMP001"], queued[0]["args"])
        for code in (201, 202):
            callback = Mock()
            functions._apply_api_success(self.func, code, callback, self.system, "EMP001", "in")
            callback.assert_called_once_with(code)
            self.assertIs(self.system.state.check_time["EMP001"][0], False)

    def test_background_worker_flushes_201_and_202_with_reminder(self):
        apply_success = functions._apply_api_success
        for code in (201, 202):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                self.system._shutdown_flag = False
                item = self.item()
                item.update(id="test", created_at=0, expires_at=10**11, attempts=0)
                callback = Mock()
                def success(*args, **kwargs):
                    apply_success(*args, **kwargs)
                    self.system._shutdown_flag = True
                with patch.object(functions, "API_QUEUE_PATH", os.path.join(directory, "pending.json")), \
                        patch.object(functions, "CONFIG", ENABLED), \
                        patch.object(functions, "_resolve_api_func", return_value=self.func), \
                        patch.object(functions, "_resolve_api_callback", return_value=callback), \
                        patch.object(functions, "_apply_api_success", side_effect=success), \
                        patch("init.hazard_notice.requests.post", return_value=Mock(
                            status_code=code, json=Mock(return_value={"hazard_notice_status": "unsigned"}))):
                    functions._save_api_queue_locked([item])
                    functions._ensure_api_retry_worker(self.system)
                    self.system._api_retry_thread.join(2)
                    self.assertFalse(self.system._api_retry_thread.is_alive())
                    self.assertEqual([], functions._load_api_queue_locked())
                callback.assert_called_once_with(code)
                self.assertGreater(self.notice.remaining(), 0)
                self.assertIs(self.system.state.check_time["EMP001"][0], False)

    def test_two_camera_requests_can_start_and_share_one_queue_worker(self):
        notices = [HazardNoticeState(ENABLED), HazardNoticeState(ENABLED)]
        self.system.state.hazard_notices = notices
        ready = threading.Barrier(2)
        delivered = threading.Event()
        native_thread = threading.Thread
        calls = []

        def enqueue(camera):
            staff_id = f"EMP{camera}"
            context = dict(notices[camera].begin(staff_id, "in"), camera_num=camera)
            ready.wait(timeout=2)
            return functions.async_api_call(self.func, (staff_id,), system=self.system,
                                            action="in", staff_id=staff_id, hazard_context=context)

        def respond(_, staff_id, action):
            calls.append((staff_id, action))
            return 201, "unsigned" if staff_id == "EMP1" else "signed"

        def apply_success(*args, **kwargs):
            if len(calls) == 2:
                delivered.set()

        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=2) as pool, patch.object(
                functions, "CONFIG", ENABLED), patch.object(
                functions, "API_QUEUE_PATH", os.path.join(directory, "pending.json")), patch.object(
                functions, "_resolve_api_func", return_value=self.func), patch.object(
                functions, "post_checked_recognition", side_effect=respond), patch.object(
                functions, "_apply_api_success", side_effect=apply_success), patch.object(
                functions.threading, "Thread", side_effect=native_thread) as threads:
            try:
                requests = [pool.submit(enqueue, camera) for camera in (0, 1)]
                self.assertTrue(all(request.result(timeout=3) for request in requests))
                self.assertTrue(delivered.wait(3))
            finally:
                self.system._shutdown_flag = True
                worker = getattr(self.system, "_api_retry_thread", None)
                if worker is not None:
                    worker.join(2)
            self.assertEqual(1, sum(call.kwargs.get("name") == "api-retry-queue" for call in threads.call_args_list))
            self.assertCountEqual([("EMP0", "in"), ("EMP1", "in")], calls)
            self.assertEqual([], functions._load_api_queue_locked())
            self.assertEqual([False, True], [notice.remaining() > 0 for notice in notices])

    def test_face_in_out_path_adds_context_and_keeps_speech_and_door(self):
        self.system.state.last_direction = ["In", "Out"]
        self.system.speaker = Mock()
        config_data = dict(ENABLED, Schedule={"enabled": False}, Clothes_detection=False,
                           say={"in": "請進入", "out": "請離開"}, door="0")
        for camera, action in ((0, "in"), (1, "out")):
            self.system.state.hazard_notices = [self.notice, HazardNoticeState(ENABLED)]
            with patch.object(functions, "CONFIG", config_data), patch.object(functions, "async_api_call") as enqueue:
                functions.check_in_out(self.system, "測試人員", "EMP001", camera, False, 0.99)
            call = enqueue.call_args.kwargs
            self.assertEqual(action, call["action"])
            self.assertEqual(("EMP001",), call["args"])
            self.assertEqual(camera, call["hazard_context"]["camera_num"])
            self.assertEqual(action, call["hazard_context"]["action"])
        self.assertEqual(2, self.system.speaker.say.call_count)

    def test_dual_entry_door_and_hazard_requests_follow_each_cameras_ppe(self):
        config = dict(ENABLED, Schedule={"enabled": True, "mode": "always_in"},
                      cameraIP={"in_camera": "camera-a", "out_camera": "camera-b"},
                      Clothes_detection=True, say={"in": "請進入"}, door="1")
        for eligible in ((True, False), (False, True), (True, True), (False, False)):
            with self.subTest(eligible=eligible), patch.object(functions, "CONFIG", config), patch.object(
                    functions, "async_api_call", return_value=True) as enqueue, patch.object(
                    functions.threading, "Timer") as timer:
                gates = [functions.ClothesGateState(), functions.ClothesGateState()]
                notices = [HazardNoticeState(config), HazardNoticeState(config)]
                self.system.state.clothes_gates = gates
                self.system.state.hazard_notices = notices
                self.system.state.last_direction = ["In", "Out"]
                self.system.speaker = Mock()
                for gate, passed in zip(gates, eligible):
                    gate.observe([passed, False, passed])

                for camera, passed in enumerate(eligible):
                    other_token = gates[1 - camera].current_token()
                    self.assertIsNone(functions.check_in_out(
                        self.system, "測試人員", f"EMP{camera}", camera, False, .99,
                        clothes_gate_token=other_token))
                    if passed:
                        functions.check_in_out(self.system, "測試人員", f"EMP{camera}", camera, False, .99,
                                               clothes_gate_token=gates[camera].current_token())

                self.assertEqual(sum(eligible), timer.call_count)
                self.assertEqual(sum(eligible), timer.return_value.start.call_count)
                self.assertTrue(all(call.args == (0, functions.open_door) for call in timer.call_args_list))
                self.assertEqual([i for i, passed in enumerate(eligible) if passed],
                                 [call.kwargs["hazard_context"]["camera_num"] for call in enqueue.call_args_list])
                self.assertTrue(all(call.kwargs["action"] == "in" for call in enqueue.call_args_list))

                # Replay the queued API results in reverse camera order.
                def checked_recognition(_, staff_id, action):
                    self.assertEqual("in", action)
                    return (201, "signed") if staff_id == "EMP0" else (202, "unsigned")

                with patch.object(functions, "post_checked_recognition", side_effect=checked_recognition) as post:
                    for call in reversed(enqueue.call_args_list):
                        event = call.kwargs
                        item = dict(event, func_name="face_recognition_in")
                        functions._execute_queued_api(item, event["func"], self.system)
                    self.assertEqual(sum(eligible), post.call_count)
                self.assertEqual([False, eligible[1]], [notice.remaining() > 0 for notice in notices])

    def test_dual_hazard_countdowns_and_person_changes_stay_in_the_originating_window(self):
        notices = [HazardNoticeState(ENABLED), HazardNoticeState(ENABLED)]
        self.system.state.hazard_notices = notices
        items = []
        for camera, notice in enumerate(notices):
            context = dict(notice.begin("EMP001", "in"), camera_num=camera)
            items.append({"func_name": "face_recognition_in", "args": ["EMP001"], "hazard_context": context})
        self.assertNotEqual(items[0]["hazard_context"]["token"], items[1]["hazard_context"]["token"])
        with patch.object(functions, "CONFIG", ENABLED), patch.object(
                functions, "post_checked_recognition", return_value=(201, "unsigned")), patch(
                "init.hazard_notice.time.monotonic") as monotonic:
            monotonic.return_value = 100
            functions._execute_queued_api(items[1], self.func, self.system)
            monotonic.return_value = 102
            functions._execute_queued_api(items[0], self.func, self.system)
            self.assertEqual([5, 3], [notice.remaining() for notice in notices])
            notices[0].set_person("EMP002")
            functions._execute_queued_api(items[0], self.func, self.system)
            self.assertEqual([0, 3], [notice.remaining() for notice in notices])
            monotonic.return_value = 105
            self.assertEqual([0, 0], [notice.remaining() for notice in notices])


class HazardGuiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        if hasattr(self, "window"):
            if hasattr(self.window, "my_thread"):
                self.window.my_thread.wait(1000)
            self.window.close()

    def test_gui_timer_hides_expired_reminder_and_leaves_primary_hint(self):
        notice = HazardNoticeState(dict(ENABLED, hazard_notice_seconds=1))
        self.window = MainWindow(lambda: None, 0, hazard_notice=notice)
        self.window.show()
        original = self.window.hint2.text()
        notice.resolve(notice.begin("A", "in"), "unsigned")
        QTest.qWait(150)
        self.assertTrue(self.window.hazard_card.isVisible())
        QTest.qWait(1100)
        self.assertFalse(self.window.hazard_card.isVisible())
        self.assertEqual(original, self.window.hint2.text())
        self.assertTrue(self.window.hazard_timer.isActive())

    def test_gui_switch_and_narrow_window_layout(self):
        notice = HazardNoticeState(ENABLED)
        self.window = MainWindow(lambda: None, 0, hazard_notice=notice)
        self.window.show()
        for width, height in ((640, 720), (960, 810), (1920, 1080)):
            self.window.resize(width, height)
            self.window.win_resize(None)
            notice.resolve(notice.begin("A", "in"), "unsigned")
            self.window.update_hazard_notice()
            self.app.processEvents()
            self.assertTrue(self.window.img1.geometry().contains(self.window.hazard_card.geometry()))
            self.assertFalse(self.window.hint2.geometry().intersects(self.window.hazard_card.geometry()))
            self.assertGreaterEqual(self.window.hazard_text.height(), self.window.hazard_text.sizeHint().height())
        notice.set_person("B")
        QTest.qWait(150)
        self.assertFalse(self.window.hazard_card.isVisible())

    def test_off_does_not_start_reminder_timer(self):
        self.window = MainWindow(lambda: None, 0, hazard_notice=HazardNoticeState({}))
        self.assertFalse(self.window.hazard_timer.isActive())
        self.assertTrue(self.window.hazard_card.isHidden())

    def test_gui_face_loss_preserves_reminder_but_another_person_clears_it(self):
        notice = HazardNoticeState(ENABLED)
        self.window = MainWindow(lambda: None, 0, hazard_notice=notice)
        self.window.show()
        notice.resolve(notice.begin("A", "in"), "unsigned")
        QTest.qWait(150)
        self.assertTrue(self.window.hazard_card.isVisible())
        notice.set_person("None")
        QTest.qWait(150)
        self.assertTrue(self.window.hazard_card.isVisible())
        notice.set_person("B")
        QTest.qWait(150)
        self.assertFalse(self.window.hazard_card.isVisible())

    def test_settings_old_config_defaults_and_save_roundtrip(self):
        with open("config.json", encoding="utf-8") as stream:
            old = json.load(stream)
        old.pop("hazard_notice_enabled", None)
        old.pop("hazard_notice_seconds", None)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(old, stream)
            with patch("ui.config_window.CONFIG_PATH", path):
                self.window = ConfigWindow()
                self.assertFalse(self.window.chk_hazard_notice.isChecked())
                self.assertEqual(5, self.window.hazard_notice_seconds.value())
                self.assertFalse(self.window.hazard_notice_seconds.isEnabled())
                self.window.chk_hazard_notice.setChecked(True)
                self.assertTrue(self.window.hazard_notice_seconds.isEnabled())
                self.window.hazard_notice_seconds.setValue(8)
                with patch.object(self.window, "restart_system"):
                    self.window.save_config()
                self.window.load_config()
                self.assertTrue(self.window.chk_hazard_notice.isChecked())
                self.assertEqual(8, self.window.hazard_notice_seconds.value())
                self.window.chk_hazard_notice.setChecked(False)
                with patch.object(self.window, "restart_system"):
                    self.window.save_config()
            with open(path, encoding="utf-8") as stream:
                self.assertIs(json.load(stream)["hazard_notice_enabled"], False)

    def test_config_generator_keeps_new_settings(self):
        self.assertIs(default_config["hazard_notice_enabled"], False)
        self.assertEqual(5, default_config["hazard_notice_seconds"])
        updated = merge_config(default_config, {"hazard_notice_enabled": True, "hazard_notice_seconds": 8})
        self.assertIs(updated["hazard_notice_enabled"], True)
        self.assertEqual(8, updated["hazard_notice_seconds"])


if __name__ == "__main__":
    unittest.main()
