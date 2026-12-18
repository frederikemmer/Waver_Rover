import time
import unittest
from unittest.mock import Mock

from wave_rover.slam import SlamController, TrackMap, cv2, np


@unittest.skipIf(cv2 is None, "OpenCV is required")
class SlamTests(unittest.TestCase):
    def setUp(self):
        random = np.random.default_rng(42)
        self.ground = cv2.GaussianBlur(random.integers(0, 256, (320, 320), np.uint8), (5, 5), 0)

    def test_accumulates_motion_from_ground_features(self):
        mapping = TrackMap()
        self.assertFalse(mapping.locate(self.ground, False))
        shifted = cv2.warpAffine(self.ground, np.float32([[1, 0, 4], [0, 1, 6]]), (320, 320))
        self.assertTrue(mapping.locate(shifted, False))
        np.testing.assert_allclose(mapping.to_map([(164, 306)]), [(160, 300)], atol=0.5)

    def test_speed_cap_and_stop_on_lost_track(self):
        camera = Mock()
        camera.status.return_value = {"state": "online"}
        drive = Mock(max_speed=0.5)
        drive.status.return_value = {"state": "connected"}
        controller = SlamController(camera, drive)
        controller.arm({"max_speed_percent": 20})
        route = [(170.0, y) for y in range(310, 142, -8)]
        controller._follow(self.ground, route, route, time.monotonic())
        drive.set_speeds.assert_not_called()
        controller._follow(self.ground, route, route, time.monotonic())
        left, right = drive.set_speeds.call_args.args
        self.assertGreater(left, right)
        self.assertLessEqual(left, 0.1)
        self.assertTrue(controller.status()["track"])
        now = time.monotonic()
        controller._follow(self.ground, [], [], now)
        self.assertEqual(controller.status()["state"], "track_recovering")
        controller._follow(self.ground, [], [], now + 0.31)
        self.assertFalse(controller.status()["active"])
        self.assertEqual(controller.status()["state"], "track_lost")
        self.assertEqual(drive.stop.call_count, 3)

    def test_sharp_turn_can_pivot_within_speed_cap(self):
        camera = Mock()
        camera.status.return_value = {"state": "online"}
        drive = Mock(max_speed=0.5)
        drive.status.return_value = {"state": "connected"}
        controller = SlamController(camera, drive)
        controller.arm({"max_speed_percent": 50})
        route = [(160.0 + 1.8 * (310 - y), y) for y in range(310, 277, -8)]
        controller._follow(self.ground, route, route, time.monotonic())
        controller._follow(self.ground, route, route, time.monotonic())
        outer, inner = drive.set_speeds.call_args.args
        self.assertAlmostEqual(outer, 0.25 * 0.65)
        self.assertAlmostEqual(inner, -outer)

    def test_preview_steers_before_center_of_spur_moves(self):
        camera = Mock()
        camera.status.return_value = {"state": "online"}
        drive = Mock(max_speed=0.5)
        drive.status.return_value = {"state": "connected"}
        controller = SlamController(camera, drive)
        controller.arm({"max_speed_percent": 80})
        route = [(160.0 - max(0, 280 - y), y) for y in range(310, 229, -4)]
        controller._follow(self.ground, route, route, time.monotonic())
        controller._follow(self.ground, route, route, time.monotonic())
        left, right = drive.set_speeds.call_args.args
        self.assertGreater(right - left, 0.20)
        self.assertGreater(left, 0)
        self.assertGreater(right, 0.33)
        self.assertLessEqual(right, 0.4)

    def test_centered_straight_keeps_both_wheels_at_speed_limit(self):
        camera = Mock()
        camera.status.return_value = {"state": "online"}
        drive = Mock(max_speed=0.5)
        drive.status.return_value = {"state": "connected"}
        controller = SlamController(camera, drive)
        controller.arm({"max_speed_percent": 80})
        route = [(160.0, y) for y in range(310, 229, -4)]
        controller._follow(self.ground, route, route, time.monotonic())
        controller._follow(self.ground, route, route, time.monotonic())
        self.assertEqual(drive.set_speeds.call_args.args, (0.4, 0.4))

    def test_tape_scale_places_chassis_behind_camera(self):
        camera = Mock()
        camera.status.return_value = {"state": "online"}
        drive = Mock(max_speed=0.5)
        drive.status.return_value = {"state": "connected"}
        controller = SlamController(camera, drive)
        controller.arm({"max_speed_percent": 20})
        route = [(170.0, y) for y in range(310, 229, -4)]
        controller._follow(self.ground, route, route, time.monotonic(), scale=4.0)
        controller._follow(self.ground, route, route, time.monotonic(), scale=4.0)
        np.testing.assert_allclose(controller.status()["route"][0], [160, 319 + 7 * 4], atol=0.1)
