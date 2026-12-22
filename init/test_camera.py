"""Capture regressions without opening a camera connection."""

import io
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from init.camera import VideoCapture


def capture(frame_num=0):
    with patch.object(VideoCapture, "_reader_manager", return_value=None), patch(
            "init.camera.get_best_hw_accel", return_value="cpu"):
        video = VideoCapture("test-camera", low_latency=True, frame_num=frame_num)
        video.thread.join()
        return video


class CameraCaptureTest(unittest.TestCase):
    def test_reader_replaces_queued_frames_and_discards_previous_stream(self):
        video = capture()
        generation = video._generation
        video._publish_frame(generation, "old")
        video._publish_frame(generation, "latest")
        self.assertEqual("latest", video.read())

        video._invalidate_stream(generation)
        video._publish_frame(video._generation, "new connection")
        video._publish_frame(generation, "late previous frame")
        self.assertIsNone(video.read())
        self.assertEqual("new connection", video.read())

    def test_growing_delay_restarts_only_the_affected_stream(self):
        slow, fast = capture(0), capture(1)
        generation = slow._generation
        slow._publish_frame(generation, "stale")
        fast._publish_frame(fast._generation, "live")
        process = SimpleNamespace(
            stderr=io.BytesIO(b"out_time_us=N/A\nout_time_us=0\nout_time_us=1000000\n"
                              b"out_time_us=1900000\nout_time_us=2100000\n"),
            terminate=Mock(), wait=Mock(),
        )
        with patch("init.camera.time.monotonic", side_effect=[100, 101.2, 105.1, 106.2]):
            slow._monitor_progress(process, generation)

        process.terminate.assert_called_once()
        self.assertIsNone(slow.read())
        self.assertEqual("live", fast.read())

    def test_regular_media_clock_and_timestamp_reset_do_not_reconnect(self):
        video = capture()
        process = SimpleNamespace(
            stderr=io.BytesIO(b"out_time_us=4000000\nout_time_us=4950000\n"
                              b"out_time_us=6000000\nout_time_us=0\nout_time_us=1000000\n"),
            terminate=Mock(),
        )
        with patch("init.camera.time.monotonic", side_effect=[100, 101, 102, 103, 104]):
            video._monitor_progress(process, video._generation)
        process.terminate.assert_not_called()
