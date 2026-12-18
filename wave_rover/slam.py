"""Experimental ground-plane visual mapping and receding-horizon track following."""

from __future__ import annotations

import logging
import time
from functools import lru_cache
from threading import Event, RLock, Thread

from .line_follower import COLOR_PRESETS, AutonomyNotReadyError, VisionUnavailableError, cv2, np, roi_boundary

logger = logging.getLogger(__name__)

DEFAULT_SLAM_CONFIG = {
    "color": "white",
    "strategy": "center",
    "course": "open",
    "max_speed_percent": 15,
    "roi_top_percent": 30,
    "roi_curve_percent": 6,
}

# Approximate ground plane for the current forward-facing camera mount.
# Coordinates are relative map units, not a metric calibration.
SIZE = 320
ORIGIN = (160, 319)
FRAME_TIMEOUT = 0.6
CELL_SIZE = 8
MAX_MAP_CELLS = 2500
WHITE_TAPE_WIDTH_CM = 5.0
CAMERA_AHEAD_OF_CENTER_CM = 2.0 + 10.0 / 2
WHEEL_TRACK_CM = 12.0


class TrackMap:
    def __init__(self):
        self.pose = np.eye(3)
        self.previous = None
        self.previous_feature_mask = None
        self.cells = {}
        self.route = []
        self.loop_closed = False
        self.anchor = None
        self.travel = 0.0
        self.units_per_cm = None
        self.orb = cv2.ORB_create(nfeatures=350)
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING)

    def locate(self, ground, allow_loop, feature_mask=None):
        if self.previous is None:
            self.previous = ground
            self.previous_feature_mask = feature_mask
            self.anchor = self.orb.detectAndCompute(ground, feature_mask)
            return False

        previous = self.previous
        previous_mask = self.previous_feature_mask
        self.previous = ground
        self.previous_feature_mask = feature_mask
        points = cv2.goodFeaturesToTrack(previous, 180, 0.01, 7, mask=previous_mask)
        if points is None or len(points) < 12:
            return False
        moved, valid, _ = cv2.calcOpticalFlowPyrLK(previous, ground, points, None)
        if moved is None or valid is None:
            return False
        back, reverse_valid, _ = cv2.calcOpticalFlowPyrLK(ground, previous, moved, None)
        if back is None or reverse_valid is None:
            return False
        keep = (valid.ravel() > 0) & (reverse_valid.ravel() > 0)
        keep &= np.linalg.norm((back - points).reshape(-1, 2), axis=1) < 1.5
        if feature_mask is not None:
            x, y = np.clip(np.rint(moved.reshape(-1, 2)).astype(int), 0, SIZE - 1).T
            keep &= feature_mask[y, x] != 0
        transform = self._alignment(moved[keep], points[keep])
        if transform is None:
            return False

        delta = np.linalg.norm(cv2.transform(np.float32([[ORIGIN]]), transform[:2])[0, 0] - ORIGIN)
        if delta > 45:
            return False
        self.travel += float(delta)
        self.pose = self.pose @ transform
        if allow_loop and self.travel > SIZE * 2 and not self.loop_closed:
            origin = self.to_map([ORIGIN])[0]
            if np.linalg.norm(origin - ORIGIN) < SIZE:
                self._close_loop(ground, feature_mask)
        return True

    @staticmethod
    def _alignment(current, previous):
        if len(current) < 12:
            return None
        affine, inliers = cv2.estimateAffinePartial2D(
            current, previous, method=cv2.RANSAC, ransacReprojThreshold=2.5
        )
        if affine is None or inliers is None or inliers.sum() < max(12, len(current) * 0.55):
            return None
        scale = np.linalg.norm(affine[:, 0])
        if not 0.9 <= scale <= 1.1:
            return None
        shift = affine[:, 2].copy()
        affine[:, :2] /= scale
        center = np.array(ORIGIN)
        affine[:, 2] = shift + (scale - 1) * (affine[:, :2] @ center)
        return np.vstack((affine, [0, 0, 1]))

    def _close_loop(self, ground, feature_mask):
        anchor_points, anchor_desc = self.anchor
        points, desc = self.orb.detectAndCompute(ground, feature_mask)
        if desc is None or anchor_desc is None or len(anchor_desc) < 2:
            return
        matches = self.matcher.knnMatch(desc, anchor_desc, k=2)
        good = [pair[0] for pair in matches if len(pair) == 2 and pair[0].distance < 0.7 * pair[1].distance]
        transform = self._alignment(
            np.float32([points[m.queryIdx].pt for m in good]),
            np.float32([anchor_points[m.trainIdx].pt for m in good]),
        )
        if transform is None:
            return
        previous = self.to_map([ORIGIN])[0]
        matched = cv2.transform(np.float32([[ORIGIN]]), transform[:2])[0, 0]
        if np.linalg.norm(previous - matched) > SIZE / 2 or np.linalg.norm(matched - ORIGIN) > 60:
            return
        self.pose = transform
        self.loop_closed = True

    def to_map(self, points):
        return cv2.transform(np.float32([points]), self.pose[:2])[0]

    def stabilize_route(self, track, route, strategy):
        if strategy == "center" or not self.cells:
            return route
        centers = self.to_map(track)
        local_pose = cv2.invertAffineTransform(self.pose[:2])
        result = []
        for (x, y), (center_x, center_y), (route_x, route_y) in zip(centers, track, route):
            key = (round(float(x) / CELL_SIZE), round(float(y) / CELL_SIZE))
            observed = self.cells.get(key)
            if observed is not None:
                mapped_x, mapped_y = local_pose @ (*observed, 1)
                if abs(mapped_y - center_y) <= 4:
                    # Only blend within the span already allowed between the
                    # current observation and its planned steering point.
                    route_x = float(np.clip(
                        route_x + 0.3 * (mapped_x - center_x),
                        min(center_x, route_x), max(center_x, route_x),
                    ))
            result.append((route_x, route_y))
        return result

    def observe(self, track, route, chassis_origin=ORIGIN):
        for x, y in self.to_map(track):
            key = (round(float(x) / CELL_SIZE), round(float(y) / CELL_SIZE))
            old = self.cells.get(key)
            if old is not None:
                self.cells[key] = (0.8 * old[0] + 0.2 * float(x), 0.8 * old[1] + 0.2 * float(y))
            elif len(self.cells) < MAX_MAP_CELLS:
                self.cells[key] = (float(x), float(y))
        self.route = self.to_map([chassis_origin, *route]).round(1).tolist()


@lru_cache(maxsize=1)
def _projection(roi_top_percent, roi_curve_percent):
    # Keep the original projection geometry so discarding the top of the
    # image does not change the ground coordinates used by the controller.
    warp = cv2.getPerspectiveTransform(
        np.float32([[190, 69], [290, 69], [479, 359], [0, 359]]),
        np.float32([[0, 0], [319, 0], [220, 319], [100, 319]]),
    )
    boundary = roi_boundary(480, 360, roi_top_percent, roi_curve_percent)
    support = (np.arange(360)[:, None] >= boundary).astype(np.uint8) * 255
    feature_mask = cv2.warpPerspective(support, warp, (SIZE, SIZE), flags=cv2.INTER_NEAREST)
    feature_mask = cv2.erode(feature_mask, np.ones((31, 31), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0)
    return warp, feature_mask, support


def analyze_track(
    jpeg, color, strategy,
    roi_top_percent=DEFAULT_SLAM_CONFIG["roi_top_percent"],
    roi_curve_percent=DEFAULT_SLAM_CONFIG["roi_curve_percent"],
):
    frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_REDUCED_COLOR_4)
    if frame is None:
        raise ValueError("Kamerabild nicht lesbar.")
    frame = cv2.resize(frame, (480, 360), interpolation=cv2.INTER_AREA)
    cutoff = frame.shape[0] * roi_top_percent // 100
    if cutoff == frame.shape[0]:
        empty = np.zeros((SIZE, SIZE), dtype=np.uint8)
        return empty, empty, [], [], None
    hsv = cv2.cvtColor(frame[cutoff:], cv2.COLOR_BGR2HSV)
    color_range = COLOR_PRESETS[color]
    h_min, h_max = color_range["h_min"], color_range["h_max"]
    low = (color_range["s_min"], color_range["v_min"])
    high = (color_range["s_max"], color_range["v_max"])
    mask = cv2.inRange(hsv, (h_min if h_min <= h_max else 0, *low), (h_max, *high))
    if h_min > h_max:
        mask |= cv2.inRange(hsv, (h_min, *low), (179, *high))
    kernel = np.ones((3, 3), dtype=np.uint8)
    warp, feature_mask, support = _projection(roi_top_percent, roi_curve_percent)
    mask &= support[cutoff:]
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.copyMakeBorder(mask, cutoff, 0, 0, 0, cv2.BORDER_CONSTANT)
    mask &= support
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray &= support
    gray = cv2.warpPerspective(gray, warp, (SIZE, SIZE))
    ground = cv2.warpPerspective(mask, warp, (SIZE, SIZE), flags=cv2.INTER_NEAREST)

    track, bounds = [], []
    expected = ORIGIN[0]
    for y in range(310, 5, -4):
        pixels = np.flatnonzero(ground[y])
        runs = np.split(pixels, np.flatnonzero(np.diff(pixels) > 1) + 1)
        candidates = [run for run in runs if 3 <= len(run) <= 95]
        run = min(candidates, key=lambda span: abs((span[0] + span[-1]) / 2 - expected), default=None)
        center = float(run[0] + run[-1]) / 2 if run is not None else None
        if center is None or abs(center - expected) > (18 if track else 67):
            if track and track[-1][1] - y <= 8:
                continue
            if len(track) >= 5:
                break
            track.clear()
            bounds.clear()
            expected = ORIGIN[0]
            continue
        track.append((center, y))
        bounds.append((int(run[0]), int(run[-1])))
        expected = center

    if len(track) < 5:
        return gray, feature_mask, track, [], None
    x = np.array([point[0] for point in track])
    if strategy != "center":
        radius = 8 if strategy == "edge" else 16
        padded = np.pad(x, radius, mode="edge")
        smooth = np.convolve(padded, np.ones(2 * radius + 1) / (2 * radius + 1), mode="valid")
        margin = 0 if strategy == "edge" else 10
        x = np.clip(smooth, [left - margin for left, _ in bounds], [right + margin for _, right in bounds])
    route = [(float(value), point[1]) for value, point in zip(x, track)]
    scale = _white_tape_scale(track, bounds) if color == "white" else None
    return gray, feature_mask, track, route, scale


def _white_tape_scale(track, bounds):
    widths = []
    for index, ((x, y), (left, right)) in enumerate(zip(track[:9], bounds)):
        if y < 270 or right - left < 6 or not 0 < left < right < SIZE - 1:
            continue
        next_x, next_y = track[min(index + 2, len(track) - 1)]
        if y - next_y < 4:
            continue
        slope = (next_x - x) / (y - next_y)
        if abs(slope) <= 0.9:
            widths.append((right - left + 1) / (1 + slope * slope) ** 0.5)
    if len(widths) < 4:
        return None
    return float(np.median(widths)) / WHITE_TAPE_WIDTH_CM


class SlamController:
    def __init__(self, camera, drive):
        self.camera, self.drive = camera, drive
        self.lock = RLock()
        self.closed = Event()
        self.enabled = Event()
        self.thread = None
        self.generation = 0
        self.config = dict(DEFAULT_SLAM_CONFIG)
        self.mapping = None
        self.active = False
        self.state = "idle"
        self.track_missing_since = None

    def start(self):
        if cv2 is not None:
            self.thread = Thread(target=self._run, name="rover-slam", daemon=True)
            self.thread.start()

    def close(self):
        self.stop()
        self.closed.set()
        self.enabled.set()
        if self.thread is not None:
            self.thread.join(timeout=2)

    def arm(self, config):
        if cv2 is None:
            raise VisionUnavailableError("OpenCV fehlt.")
        if set(config) - set(DEFAULT_SLAM_CONFIG):
            raise ValueError("Unbekannte SLAM-Einstellung.")
        settings = {**DEFAULT_SLAM_CONFIG, **config}
        if settings["color"] not in tuple(COLOR_PRESETS):
            raise ValueError("Ungültige Spurfarbe.")
        if settings["strategy"] not in ("center", "edge", "shortcut"):
            raise ValueError("Ungültige Spurtreue.")
        if settings["course"] not in ("open", "loop"):
            raise ValueError("Ungültiger Streckentyp.")
        roi = settings["roi_top_percent"]
        if type(roi) is not int or not 0 <= roi <= 100:
            raise ValueError("Suchstart muss zwischen 0 und 100 liegen.")
        bend = settings["roi_curve_percent"]
        if type(bend) is not int or not 0 <= bend <= 50:
            raise ValueError("Krümmung muss zwischen 0 und 50 liegen.")
        speed = settings["max_speed_percent"]
        if type(speed) is not int or not 0 <= speed <= 100:
            raise ValueError("Maximalgeschwindigkeit muss zwischen 0 und 100 liegen.")
        if self.camera.status()["state"] != "online" or self.drive.status()["state"] != "connected":
            raise AutonomyNotReadyError("Kamera und Antrieb müssen bereit sein.")
        with self.lock:
            if self.active:
                raise AutonomyNotReadyError("SLAM läuft bereits.")
            self.drive.stop()
            self.mapping = TrackMap()
            self.generation += 1
            self.config = settings
            self.track_missing_since = None
            self.state = "starting"
            self.active = True
            self.enabled.set()
            return self.status()

    def stop(self, state="idle"):
        with self.lock:
            if self.active:
                self.drive.stop()
                self.state = state
            self.active = False
            self.generation += 1
            self.enabled.clear()
            return self.status()

    def status(self):
        with self.lock:
            mapping = self.mapping
            return {
                "active": self.active,
                "state": self.state,
                "config": dict(self.config),
                "track": list(mapping.cells.values()) if mapping else [],
                "route": list(mapping.route) if mapping else [],
                "loop_closed": bool(mapping and mapping.loop_closed),
            }

    def _run(self):
        sequence, last_frame, previous_generation = 0, 0.0, -1
        while not self.closed.is_set():
            if not self.enabled.wait(0.25) or self.closed.is_set():
                continue
            with self.lock:
                generation, config = self.generation, self.config
            if generation != previous_generation:
                last_frame = time.monotonic()
                previous_generation = generation
            item = self.camera.wait_for_frame(sequence, timeout=0.15)
            now = time.monotonic()
            if item is None:
                with self.lock:
                    if self.active and generation == self.generation and now - last_frame > FRAME_TIMEOUT:
                        self.stop("camera_lost")
                continue
            sequence, jpeg = item
            last_frame = now
            try:
                gray, feature_mask, track, route, scale = analyze_track(
                    jpeg, config["color"], config["strategy"], config["roi_top_percent"], config["roi_curve_percent"]
                )
                with self.lock:
                    if not self.active or generation != self.generation:
                        continue
                    self._follow(gray, track, route, now, feature_mask, scale)
            except Exception:
                logger.exception("SLAM frame processing failed")
                with self.lock:
                    if generation == self.generation:
                        self.stop("error")

    def _follow(self, gray, track, route, captured_at, feature_mask=None, scale=None):
        mapping = self.mapping
        first_frame = mapping.previous is None
        localized = mapping.locate(gray, self.config["course"] == "loop", feature_mask)
        if first_frame:
            return
        if not localized:
            self.stop("pose_lost")
            return
        if not route:
            if self.track_missing_since is None:
                self.track_missing_since = captured_at
                self.drive.stop()
            if captured_at - self.track_missing_since >= 0.30:
                self.stop("track_lost")
            else:
                self.state = "track_recovering"
            return
        self.track_missing_since = None
        if time.monotonic() - captured_at > FRAME_TIMEOUT:
            self.stop("camera_lost")
            return

        route = mapping.stabilize_route(track, route, self.config["strategy"])
        if scale is not None:
            current_scale = mapping.units_per_cm
            mapping.units_per_cm = scale if current_scale is None else 0.9 * current_scale + 0.1 * scale
        units_per_cm = mapping.units_per_cm or 0
        camera_offset = CAMERA_AHEAD_OF_CENTER_CM * units_per_cm
        chassis_origin = (ORIGIN[0], ORIGIN[1] + camera_offset)
        mapping.observe(track, route, chassis_origin)
        if self.config["max_speed_percent"] > 0 and route[0][1] < 250:
            self.stop("track_far")
            return
        speed_fraction = self.config["max_speed_percent"] / 100
        near = min(route, key=lambda point: abs(point[1] - 284))
        preview_row = 252 - 20 * speed_fraction
        ahead = min(route, key=lambda point: abs(point[1] - preview_row))
        offset = near[0] - ORIGIN[0]
        upcoming_turn = ahead[0] - near[0]
        curvature = min(1.0, abs(upcoming_turn) / 45)
        # Match the stronger lateral response of the 2.5 line-following
        # reference, with an additional correction when the route bends ahead.
        lateral_gain = 1.2 + 0.35 * curvature
        # Transform the lookahead to the chassis reference. Keep the existing
        # gains as the empirical baseline and account for the longer lever arm.
        reach = ORIGIN[1] - near[1]
        reach_factor = reach / max(1, reach + camera_offset)
        steering = (lateral_gain * offset * reach_factor + upcoming_turn) / 45
        closest = route[0]
        near_span = closest[1] - near[1]
        near_turn = (near[0] - closest[0]) / max(1, near_span)
        # Preview can start a forward arc. Permit reversing only when the
        # nearby route itself requires the same tight turn.
        local_turn = abs(near_turn) if near_turn * steering > 0 and near_span >= 12 else 0
        if camera_offset:
            wheel_track = WHEEL_TRACK_CM * units_per_cm
            turn_distance = max(camera_offset, chassis_origin[1] - closest[1])
            local_turn *= wheel_track / (wheel_track + turn_distance)
        pivot_blend = max(0.0, min(1.0, (local_turn - 0.9) / 0.65))
        steering_limit = 0.36 + 0.64 * pivot_blend
        steering = max(-steering_limit, min(steering_limit, steering))
        limit = self.drive.max_speed * speed_fraction
        # A lateral correction is not itself a reason to brake. Keep the
        # reduction for sharp changes ahead and for short usable sight distance.
        turn_factor = 1 - 0.18 * curvature
        visible_depth = route[0][1] - route[-1][1]
        sight_factor = 0.65 + 0.35 * max(0.0, min(1.0, (visible_depth - 32) / 24))
        outer = limit * min(turn_factor, sight_factor)
        forward = 1 - abs(steering)
        left = outer * (forward + steering)
        right = outer * (forward - steering)
        self.state = "following" if limit > 0 else "paused"
        self.drive.set_speeds(left, right, valid_until=captured_at + FRAME_TIMEOUT)
