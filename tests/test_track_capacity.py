"""How many separated aircraft the pipeline keeps and publishes accurately.

Each aircraft has its own heading, speed, altitude, and detection power, and
starts on a grid wide enough that the paths stay outside the 25 m gate. A
dropped aircraft is the track cap.

Publishing opens the sandbox: a token from port 8085, then a PUT of the
injection to the mock Service Provider on port 8081. The reply's flights are
checked against the aircraft positions, motion, and horizontal class.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from math import atan2, cos, degrees, dist, radians, sin
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from middleware.geocode.wgs84 import local_to_wgs84
from middleware.ingest.synthetic import load_origin
from middleware.models import horizontal_speed
from middleware.pipeline import process_local_detections
from middleware.publish.mock_uss import MIN_SPAN_DEG, horizontal_accuracy, publish_tracks, write_track_points

ROOT = Path(__file__).parents[1]
ORIGIN = ROOT / "scenarios/campus_origin.json"
START = datetime(2026, 9, 29, 18, 0, tzinfo=timezone.utc)
FRAMES = 11
COLUMNS = 6
SPACING_M = 160.0
POWERS = (0.15, 0.4, 0.8, 1.6, 4.0)


def aircraft_motion(index: int) -> dict:
    """One straight path: own heading, speed, altitude, and power."""
    heading = float((index * 40) % 360)
    speed = 3.0 + (index % 4)
    east_mps = round(speed * sin(radians(heading)), 4)
    north_mps = round(speed * cos(radians(heading)), 4)
    return {
        "east0": (index % COLUMNS) * SPACING_M,
        "north0": (index // COLUMNS) * SPACING_M,
        "up": 40.0 + (index % 5) * 30.0,
        "east_mps": east_mps,
        "north_mps": north_mps,
        "power": POWERS[index % len(POWERS)],
        "speed": round(horizontal_speed((east_mps, north_mps, 0.0)), 2),
        "heading": round(degrees(atan2(east_mps, north_mps)) % 360, 2),
    }


def local_position(index: int, second: int) -> tuple[float, float, float]:
    motion = aircraft_motion(index)
    return (
        motion["east0"] + motion["east_mps"] * second,
        motion["north0"] + motion["north_mps"] * second,
        motion["up"],
    )


def closest_approach_m(aircraft: int) -> float:
    """Smallest distance between any two aircraft at the same second."""
    worst = SPACING_M
    for second in range(FRAMES):
        places = [local_position(index, second) for index in range(aircraft)]
        for left in range(aircraft):
            for right in range(left + 1, aircraft):
                worst = min(worst, dist(places[left], places[right]))
    return worst


def write_scene(directory: Path, aircraft: int) -> Path:
    frames = []
    for second in range(FRAMES):
        when = (START + timedelta(seconds=second)).strftime("%Y-%m-%dT%H:%M:%SZ")
        detections = []
        for index in range(aircraft):
            motion = aircraft_motion(index)
            east, north, up = local_position(index, second)
            detections.append(
                {
                    "position_m": [east, north, up],
                    "velocity_mps": [motion["east_mps"], motion["north_mps"], 0.0],
                    "power": motion["power"],
                }
            )
        frames.append({"time": when, "detections": detections})
    path = directory / f"{aircraft}_aircraft.json"
    path.write_text(
        json.dumps(
            {
                "frame": "radar_local",
                "sensor": {"id": "bs1", "position_m": [0.0, 0.0, 25.0]},
                "frames": frames,
            }
        ),
        encoding="utf-8",
    )
    return path


def track_ids(points) -> set[str]:
    return {point.track_id for point in points}


def expected_path(aircraft_index: int, origin) -> list[tuple[float, float, float]]:
    """WGS84 samples for one aircraft, in frame order, including the area pad."""
    path = []
    for second in range(FRAMES):
        position = local_to_wgs84(local_position(aircraft_index, second), origin)
        path.append((position.lat, position.lng, position.alt_m))
    latitudes = [point[0] for point in path]
    longitudes = [point[1] for point in path]
    lat, lng, alt = path[-1]
    if max(latitudes) - min(latitudes) < MIN_SPAN_DEG:
        lat += MIN_SPAN_DEG
    if max(longitudes) - min(longitudes) < MIN_SPAN_DEG:
        lng += MIN_SPAN_DEG
    if (lat, lng) != (path[-1][0], path[-1][1]):
        path.append((lat, lng, alt))
    return path


def publish(points, label: str) -> dict:
    """PUT one injection to the local sandbox and return the stored flights."""
    test_id = f"capacity-{label}-{uuid4().hex[:8]}"
    result = publish_tracks(
        points,
        mock_uss_url="http://localhost:8081",
        oauth_url="http://localhost:8085",
        test_id=test_id,
        lead_s=120,
    )
    return {"test_id": test_id, "flights": result["injected_flights"]}


def assert_flight_matches_aircraft(
    test: unittest.TestCase,
    flight: dict,
    path: list[tuple[float, float, float]],
    motion: dict,
    uncertainty_m: float,
) -> None:
    """The published samples are that aircraft's path, plus an area pad when needed."""
    telemetry = flight["telemetry"]
    test.assertEqual(len(telemetry), len(path))
    for sample, (lat, lng, alt) in zip(telemetry, path):
        position = sample["position"]
        test.assertEqual((position["lat"], position["lng"], position["alt"]), (lat, lng, alt))
        test.assertEqual(position["accuracy_h"], horizontal_accuracy(uncertainty_m))
        test.assertEqual(sample["speed"], motion["speed"])
        test.assertEqual(sample["track"], motion["heading"])
        test.assertEqual(sample["vertical_speed"], 0.0)
    times = [datetime.fromisoformat(sample["timestamp"].replace("Z", "+00:00")) for sample in telemetry]
    test.assertEqual(
        [later - earlier for earlier, later in zip(times, times[1:])],
        [timedelta(seconds=1)] * (len(path) - 1),
    )
    test.assertGreater(times[0], datetime.now(timezone.utc))


class TrackCapacityTests(unittest.TestCase):
    def test_default_cap_keeps_three_of_ten(self) -> None:
        with TemporaryDirectory() as directory:
            scene = write_scene(Path(directory), 10)
            points = process_local_detections(scene, ORIGIN)

        self.assertEqual(track_ids(points), {"t1", "t2", "t3"})
        self.assertEqual(len(points), FRAMES * 3)

    def test_ten_separated_aircraft_all_keep_ids(self) -> None:
        with TemporaryDirectory() as directory:
            scene = write_scene(Path(directory), 10)
            points = process_local_detections(scene, ORIGIN, max_tracks=10)

        self.assertEqual(len(track_ids(points)), 10)
        self.assertEqual(len(points), FRAMES * 10)
        self.assertGreater(closest_approach_m(10), 25.0)
        counts = {sum(point.track_id == track_id for point in points) for track_id in track_ids(points)}
        self.assertEqual(counts, {FRAMES})

    def test_thirty_separated_aircraft_all_keep_ids(self) -> None:
        with TemporaryDirectory() as directory:
            scene = write_scene(Path(directory), 30)
            points = process_local_detections(scene, ORIGIN, max_tracks=30)

        self.assertEqual(len(track_ids(points)), 30)
        self.assertEqual(len(points), FRAMES * 30)
        self.assertGreater(closest_approach_m(30), 25.0)

    def test_default_cap_publishes_three_accurate_flights(self) -> None:
        self._assert_published(aircraft=10, max_tracks=3, published=3)

    def test_ten_aircraft_are_published_accurately(self) -> None:
        self._assert_published(aircraft=10, max_tracks=10, published=10)

    def test_thirty_aircraft_are_published_accurately(self) -> None:
        self._assert_published(aircraft=30, max_tracks=30, published=30)

    def _assert_published(self, aircraft: int, max_tracks: int, published: int) -> None:
        origin = load_origin(ORIGIN)
        with TemporaryDirectory() as directory:
            scene = write_scene(Path(directory), aircraft)
            points = process_local_detections(scene, ORIGIN, max_tracks=max_tracks)
            write_track_points(points, Path(directory) / "normalized_tracks.json")

        sent = publish(points, f"{aircraft}-of-{max_tracks}")
        flights = sent["flights"]
        self.assertEqual(len(flights), published)

        self.assertGreater(len({point.uncertainty_m for point in points}), 1)
        by_start = {}
        for index in range(aircraft):
            path = expected_path(index, origin)
            by_start[path[0]] = (path, aircraft_motion(index))
        published_starts = []
        for flight in flights:
            first = flight["telemetry"][0]["position"]
            key = (first["lat"], first["lng"], first["alt"])
            path, motion = by_start[key]
            uncertainty_m = next(
                point.uncertainty_m
                for point in points
                if (point.position.lat, point.position.lng, point.position.alt_m) == key
            )
            assert_flight_matches_aircraft(self, flight, path, motion, uncertainty_m)
            published_starts.append(key)
        kept = [expected_path(index, origin)[0] for index in range(published)]
        self.assertEqual(sorted(published_starts), sorted(kept))
