"""Tests for reading flights back from a mock Service Provider reply."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard_api.sources.interuss_source import (
    DISPLAY_SCOPE,
    flights_to_document,
    load_tracks_interuss,
)


ORIGIN = {"lat": 37.228594, "lng": -80.424904, "alt_m": 630.0}


def _flight() -> dict:
    return {
        "id": "t1",
        "current_state": {
            "timestamp": "2026-10-12T19:25:00Z",
            "position": {
                "lat": 37.23,
                "lng": -80.42,
                "alt": 120,
                "accuracy_h": "HA3m",
            },
            "track": 90,
            "speed": 8,
            "vertical_speed": 0,
        },
        "recent_positions": [
            {
                "time": "2026-10-12T19:24:00Z",
                "position": {
                    "lat": 37.22,
                    "lng": -80.42,
                    "alt": 110,
                    "accuracy_h": "HA3m",
                },
            },
            {
                "time": "2026-10-12T19:25:00Z",
                "position": {
                    "lat": 37.23,
                    "lng": -80.42,
                    "alt": 120,
                    "accuracy_h": "HA3m",
                },
            },
        ],
    }


class InterussSourceTests(unittest.TestCase):
    def test_recent_positions_become_one_track(self) -> None:
        document = flights_to_document({"flights": [_flight()]}, ORIGIN, view="1,2,3,4")
        self.assertEqual(document["source"], "interuss")
        self.assertNotIn("note", document)
        points = document["tracks"][0]["points"]
        self.assertEqual([point["time"] for point in points], [
            "2026-10-12T19:24:00Z",
            "2026-10-12T19:25:00Z",
        ])
        self.assertIsNone(points[0]["speed_mps"])
        self.assertEqual(points[1]["speed_mps"], 8)
        self.assertEqual(points[1]["heading_deg"], 90)
        self.assertEqual(points[1]["uncertainty_m"], 3)
        self.assertIsNone(points[0]["source_meta"])

    def test_unknown_class_and_empty_reply(self) -> None:
        flight = _flight()
        flight["recent_positions"] = []
        flight["current_state"]["position"]["accuracy_h"] = "HAUnknown"
        flight["current_state"]["speed"] = 255
        flight["current_state"]["track"] = 361
        document = flights_to_document({"flights": [flight]}, ORIGIN, view="1,2,3,4")
        point = document["tracks"][0]["points"][0]
        self.assertIsNone(point["uncertainty_m"])
        self.assertIsNone(point["speed_mps"])
        self.assertIsNone(point["heading_deg"])

        empty = flights_to_document({"flights": []}, ORIGIN, view="1,2,3,4")
        self.assertEqual(empty["tracks"], [])
        self.assertIn("60 seconds", empty["note"])

    def test_flights_that_share_an_id_become_one_path(self) -> None:
        older = _flight()
        newer = _flight()
        newer["current_state"] = {
            "timestamp": "2026-10-12T19:26:00Z",
            "position": {"lat": 37.24, "lng": -80.41, "alt": 130, "accuracy_h": "HA10m"},
            "track": 45,
            "speed": 6,
            "vertical_speed": 1,
        }
        newer["recent_positions"] = [
            {
                "time": "2026-10-12T19:26:00Z",
                "position": {"lat": 37.24, "lng": -80.41, "alt": 130, "accuracy_h": "HA10m"},
            }
        ]
        document = flights_to_document({"flights": [older, newer]}, ORIGIN, view="1,2,3,4")
        self.assertEqual([track["track_id"] for track in document["tracks"]], ["t1"])
        self.assertEqual(
            [point["time"] for point in document["tracks"][0]["points"]],
            ["2026-10-12T19:24:00Z", "2026-10-12T19:25:00Z", "2026-10-12T19:26:00Z"],
        )
        self.assertEqual(document["tracks"][0]["points"][-1]["speed_mps"], 6)

    def test_load_asks_for_the_display_scope_and_the_flights_url(self) -> None:
        seen: list[tuple[str, str]] = []

        def fake_request(method: str, url: str, token: str | None = None) -> dict:
            seen.append((method, url))
            if "access_token" not in url and "/token" in url:
                return {"access_token": "sandbox-token"}
            self.assertEqual(token, "sandbox-token")
            return {"flights": [_flight()]}

        with patch("dashboard_api.sources.interuss_source._request_json", side_effect=fake_request):
            with patch("dashboard_api.sources.interuss_source.load_origin") as load_origin:
                load_origin.return_value.lat = ORIGIN["lat"]
                load_origin.return_value.lng = ORIGIN["lng"]
                load_origin.return_value.alt_m = ORIGIN["alt_m"]
                document = load_tracks_interuss(
                    origin_path=Path("scenarios/campus_origin.json")
                )

        self.assertEqual(document["tracks"][0]["track_id"], "t1")
        self.assertIn(f"scope={DISPLAY_SCOPE}", seen[0][1])
        self.assertIn("/mock/ridsp/v2/uss/flights", seen[1][1])
        self.assertIn("recent_positions_duration=60", seen[1][1])
