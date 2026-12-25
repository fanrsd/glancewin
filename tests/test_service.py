"""Run: python -m unittest tests.test_service"""
import unittest
from unittest import mock

from face_service import camera, service
from face_service.config import Config

STRANGER = (False, 1.2, True)
MATCH = (True, 0.2, True)


class CaptureTest(unittest.TestCase):
    def setUp(self):
        cfg = Config(verify_frames=5, verify_required=2, persistent_camera=False, language="en")
        self.svc = service.FaceService(cfg)
        self.svc._cam = mock.Mock()
        self.svc.recog = mock.Mock()

    def verify(self, results):
        self.svc.recog.verify_frame.side_effect = results
        return self.svc._capture_and_verify()

    def test_stranger_gets_no_more_than_verify_frames_attempts(self):
        ok, _, _ = self.verify([STRANGER] * 5 + [MATCH] * 5)
        self.assertFalse(ok)
        self.assertEqual(self.svc.recog.verify_frame.call_count, 5)

    def test_waits_for_a_face_that_arrives_late(self):
        self.assertTrue(self.verify([None] * 20 + [MATCH, MATCH])[0])

    def test_single_match_is_not_enough(self):
        self.assertFalse(self.verify([MATCH] + [STRANGER] * 4)[0])

    def test_spoof_frames_use_up_attempts(self):
        self.assertFalse(self.verify([(False, 1.0, False)] * 5 + [MATCH] * 2)[0])

    def test_empty_room_and_dead_camera_stop_at_the_deadline(self):
        with mock.patch.object(service, "FACE_WAIT_S", 0.1):
            self.svc.recog.verify_frame.return_value = None
            self.assertFalse(self.svc._capture_and_verify()[0])
            self.svc._cam.read.return_value = None
            self.assertFalse(self.svc._capture_and_verify()[0])

    def test_failed_open_is_retried_on_the_next_request(self):
        self.svc._cam = None
        with mock.patch.object(service, "Camera") as cam:
            cam.return_value.open.side_effect = [RuntimeError("busy"), None]
            with self.assertRaises(RuntimeError):
                self.svc._get_camera()
            self.assertIs(self.svc._get_camera(), cam.return_value)
            self.assertEqual(cam.return_value.open.call_count, 2)


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.svc = service.FaceService(Config(persistent_camera=False, language="en"))
        self.cam = self.enterContext(mock.patch.object(service, "Camera")).return_value

    def test_unused_camera_is_closed(self):
        with mock.patch.object(service, "PREPARE_HOLD_S", 0.05):
            self.svc._prepare_camera()
            self.assertIsNotNone(self.svc._cam)
            self.svc._hold.join(2)
        self.cam.close.assert_called_once()
        self.assertIsNone(self.svc._cam)

    def test_repeated_prepare_does_not_extend_the_hold(self):
        self.svc._prepare_camera()
        first = self.svc._hold
        self.svc._prepare_camera()
        self.assertIs(self.svc._hold, first)
        self.svc._release_camera()

    def test_stale_timer_leaves_a_newer_camera_open(self):
        self.svc._prepare_camera()
        stale = self.svc._hold
        self.svc._release_camera()
        self.svc._prepare_camera()
        stale.function()
        self.assertIsNotNone(self.svc._cam)
        self.svc._release_camera()

    def test_prepare_is_ignored_only_just_after_a_lock(self):
        self.svc._on_lock()
        self.svc._prepare_camera()
        self.assertIsNone(self.svc._cam)
        self.svc._locked_at -= service.LOCK_GRACE_S
        self.svc._prepare_camera()
        self.assertIsNotNone(self.svc._cam)
        self.svc._release_camera()

    def test_lock_closes_a_camera_prepared_before_the_notification(self):
        self.svc._prepare_camera()
        self.svc._on_lock()
        self.cam.close.assert_called_once()
        self.assertIsNone(self.svc._cam)

    def test_no_prepare_while_enrollment_owns_the_camera(self):
        self.svc._handle({"cmd": "pause_camera", "seconds": 60})
        self.svc._prepare_camera()
        self.assertIsNone(self.svc._cam)


class CameraTest(unittest.TestCase):
    def test_stalled_backend_is_read_once_then_skipped(self):
        stalled, good = mock.Mock(), mock.Mock()
        stalled.read.return_value = (False, None)
        good.read.return_value = (True, None)
        with mock.patch.object(camera.cv2, "VideoCapture", side_effect=[stalled, good]), \
             mock.patch.object(camera.Camera, "STALL_S", -1), \
             mock.patch.object(camera.Camera, "_warmup"):
            cam = camera.Camera()
            cam.open()
        stalled.read.assert_called_once()
        self.assertIs(cam._cap, good)


if __name__ == "__main__":
    unittest.main()
