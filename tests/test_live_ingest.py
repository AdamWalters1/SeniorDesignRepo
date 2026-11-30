"""Live ingest: one frame at a time, with the tracker kept and a short publish lead."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from middleware.ingest.synthetic import DetectionFrame, load_origin
from middleware.models import GeoPoint, TrackPoint, parse_utc
from middleware.pipeline import (
    consume_frame_groups,
    iter_replay_groups,
    iter_stream_groups,
    process_local_detections,
)
from middleware.publish.mock_uss import LIVE_LEAD_S, LivePublisher

ROOT = Path(__file__).parents[1]
ORIGIN = ROOT / "scenarios/campus_origin.json"
SIONNA = ROOT / "data/sionna/campus_2drone_10s.json"
RADAR = ROOT / "data/hermespy/radar_fmcw_11s.json"


def _point(minute: int, lat: float, lng: float) -> TrackPoint:
    return TrackPoint(
        track_id="t1",
        time=datetime(2026, 9, 29, 18, minute, tzinfo=timezone.utc),
        position=GeoPoint(lat, lng, 120),
        speed_mps=4,
        heading_deg=20,
        vertical_speed_mps=0,
        uncertainty_m=8,
        source="test",
    )


def _lines(path: Path) -> list[str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    lines = []
    for frame in document["frames"]:
        one = dict(document)
        one["frames"] = [frame]
        lines.append(json.dumps(one))
    return lines


def _signature(points):
    return [
        (point.track_id, point.time, point.position.lat, point.position.lng, point.uncertainty_m)
        for point in points
    ]


class StreamTests(unittest.TestCase):
    def test_a_line_per_frame_matches_reading_the_file(self) -> None:
        lines = ["", "{"] + _lines(SIONNA)
        issues: list[str] = []
        points = consume_frame_groups(
            iter_stream_groups(lines, "local", issues),
            load_origin(ORIGIN),
        )
        expected = process_local_detections(SIONNA, ORIGIN)
        self.assertEqual(_signature(points), _signature(expected))
        self.assertEqual({point.track_id for point in points}, {"t1", "t2"})
        self.assertTrue(any("line 2" in message for message in issues))

    def test_a_radar_line_matches_the_radar_file(self) -> None:
        from middleware.ingest.sionna import load_radar_detection_frames

        issues: list[str] = []
        points = consume_frame_groups(
            iter_stream_groups(_lines(RADAR), "radar", issues),
            load_origin(ORIGIN),
        )
        expected = process_local_detections(RADAR, ORIGIN, loader=load_radar_detection_frames)
        self.assertEqual(_signature(points), _signature(expected))
        self.assertEqual(issues, [])

    def test_an_empty_stream_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            list(iter_stream_groups(["", "null"], "local", []))

    def test_the_track_file_keeps_sensing_time_while_publish_shifts(self) -> None:
        now = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        calls = []

        def fake_request(method, url, body=None, token=None):
            calls.append((method, url, body))
            if method == "GET":
                return {"access_token": "token"}
            return {"version": url.rsplit("/", 1)[-1] + "-v", "injected_flights": []}

        publisher = LivePublisher(
            run_id="stream",
            lead_s=LIVE_LEAD_S,
            include_metadata=False,
        )
        original_publish = publisher.publish_frame

        def publish_at_now(points, now=None):
            return original_publish(points, now=now or datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc))

        publisher.publish_frame = publish_at_now
        with TemporaryDirectory() as directory:
            output = Path(directory) / "tracks.json"
            with patch("middleware.publish.mock_uss._request_json", fake_request):
                points = consume_frame_groups(
                    iter_stream_groups(_lines(SIONNA)[:2], "local", []),
                    load_origin(ORIGIN),
                    output_path=output,
                    publisher=publisher,
                )
            saved = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(saved["points"][0]["time"], points[0].time.isoformat().replace("+00:00", "Z"))
        self.assertLess(points[0].time, now)
        put_times = [
            parse_utc(sample["timestamp"])
            for method, url, body in calls
            if method == "PUT"
            for flight in body["requested_flights"]
            for sample in flight["telemetry"]
        ]
        self.assertTrue(put_times)
        self.assertGreaterEqual(min(put_times), now + timedelta(seconds=LIVE_LEAD_S))


class ReplayTests(unittest.TestCase):
    def test_replay_waits_out_the_gap_stored_in_the_file(self) -> None:
        frames = [
            DetectionFrame("2026-09-29T18:00:00Z", []),
            DetectionFrame("2026-09-29T18:00:01Z", []),
            DetectionFrame("2026-09-29T18:00:03Z", []),
        ]
        clock = {"t": 0.0}
        slept = []

        def elapsed():
            return clock["t"]

        def sleeper(delay):
            slept.append(delay)
            clock["t"] += delay

        self.assertEqual(list(iter_replay_groups(frames, sleeper, elapsed)), [[frame] for frame in frames])
        self.assertEqual(slept, [1.0, 2.0])


class LivePublishTests(unittest.TestCase):
    def _publisher(self) -> LivePublisher:
        return LivePublisher(run_id="live", lead_s=5, include_metadata=False)

    def _run(self, publisher: LivePublisher, frames):
        calls = []

        def fake_request(method, url, body=None, token=None):
            calls.append((method, url, body))
            if method == "GET":
                return {"access_token": "token"}
            if method == "DELETE":
                return {}
            return {"version": url.rsplit("/", 1)[-1] + "-v", "injected_flights": []}

        with patch("middleware.publish.mock_uss._request_json", fake_request):
            for points, now in frames:
                publisher.publish_frame(points, now=now)
        return calls

    def test_a_later_frame_keeps_samples_that_are_still_ahead(self) -> None:
        now = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        calls = self._run(
            self._publisher(),
            [
                ([_point(0, 37.23, -80.42)], now),
                ([_point(1, 37.231, -80.419)], now + timedelta(seconds=1)),
            ],
        )
        puts = [(url, body) for method, url, body in calls if method == "PUT"]
        deletes = [url for method, url, body in calls if method == "DELETE"]
        self.assertEqual(len(puts), 2)
        self.assertTrue(puts[0][0].endswith("/live-0001"))
        self.assertTrue(puts[1][0].endswith("/live-0002"))
        second_times = [
            sample["timestamp"]
            for flight in puts[1][1]["requested_flights"]
            for sample in flight["telemetry"]
        ]
        self.assertEqual(
            second_times,
            [
                "2026-11-28T20:00:05Z",
                "2026-11-28T20:00:06Z",
            ],
        )
        self.assertEqual(deletes, [puts[0][0] + "/" + "live-0001-v"])

    def test_a_sample_about_to_become_current_is_left_in_place(self) -> None:
        now = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        calls = self._run(
            self._publisher(),
            [
                ([_point(0, 37.23, -80.42)], now),
                ([_point(1, 37.231, -80.419)], now + timedelta(seconds=1)),
                ([_point(2, 37.232, -80.418)], now + timedelta(seconds=10)),
            ],
        )
        deletes = [url for method, url, body in calls if method == "DELETE"]
        puts = [url for method, url, body in calls if method == "PUT"]
        self.assertTrue(puts[1].endswith("/live-0002"))
        self.assertNotIn(puts[1] + "/live-0002-v", deletes)
        self.assertTrue(puts[2].endswith("/live-0003"))

    def test_a_finished_injection_is_removed_after_the_display_window(self) -> None:
        now = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        calls = self._run(
            self._publisher(),
            [
                ([_point(0, 37.23, -80.42)], now),
                ([_point(1, 37.231, -80.419)], now + timedelta(seconds=1)),
                ([_point(2, 37.233, -80.417)], now + timedelta(seconds=80)),
            ],
        )
        deletes = [url for method, url, body in calls if method == "DELETE"]
        self.assertTrue(any(url.endswith("/live-0002/live-0002-v") for url in deletes))
