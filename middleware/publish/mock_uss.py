"""Publish normalized tracks to the local InterUSS mock Service Provider.

The DSS rejects an airspace area that starts in the past, and it also rejects
an area with no width or height. Sample files use old timestamps and a
single-radar track may only move north, so this module shifts time forward
and, when needed, adds one extra point so the advertised area is a real box.

A file publish sends every track in one injection. A live publish sends the
frames that are still in the future, replacing that injection as new frames
arrive, and leaves an injection alone once its first sample is about to
become current. The flights query only returns samples from the last 60
seconds, so those finished injections are what the map draws as the path.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from middleware.models import GeoPoint, TrackPoint, format_utc

MIN_SPAN_DEG = 0.0001
LIVE_LEAD_S = 5.0
# A sample closer than this to the clock stays in the injection that already
# holds it. Replacing that injection would ask the DSS to start in the past.
LIVE_MIN_AHEAD_S = 2.0
DISPLAY_WINDOW_S = 60.0

logger = logging.getLogger("middleware.publish")


def write_track_points(points: list[TrackPoint], path: str | Path) -> None:
    """Write the normalized middleware output as JSON."""
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "description": "Normalized middleware output; not UAV-provided identity.",
        "points": [point.to_dict() for point in points],
    }
    with output_path.open("w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2)
        handle.write("\n")


def group_by_track(points: list[TrackPoint]) -> dict[str, list[TrackPoint]]:
    """Group chronologically for one injection flight per track."""
    grouped: dict[str, list[TrackPoint]] = defaultdict(list)
    for point in points:
        grouped[point.track_id].append(point)
    return {
        track_id: sorted(track_points, key=lambda point: point.time)
        for track_id, track_points in grouped.items()
    }


def shift_to_future(
    points: list[TrackPoint],
    *,
    lead_s: float = 120,
    now: datetime | None = None,
) -> list[TrackPoint]:
    """Keep the spacing between samples, but start the set in the future."""
    if not points:
        return []
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("now must include a timezone")
    delta = (current + timedelta(seconds=lead_s)) - min(point.time for point in points)
    return [
        TrackPoint(
            track_id=point.track_id,
            time=point.time + delta,
            position=point.position,
            speed_mps=point.speed_mps,
            heading_deg=point.heading_deg,
            vertical_speed_mps=point.vertical_speed_mps,
            uncertainty_m=point.uncertainty_m,
            source=point.source,
            source_meta=point.source_meta,
        )
        for point in points
    ]


def _with_area(points: list[TrackPoint]) -> list[TrackPoint]:
    """Ensure a flight spans both latitude and longitude.

    mock_uss turns the positions into a polygon. A single point, or a track
    that only changes latitude, produces a polygon the DSS rejects.
    """
    latitudes = [point.position.lat for point in points]
    longitudes = [point.position.lng for point in points]
    last = points[-1]
    lat = last.position.lat
    lng = last.position.lng
    if max(latitudes) - min(latitudes) < MIN_SPAN_DEG:
        lat += MIN_SPAN_DEG
    if max(longitudes) - min(longitudes) < MIN_SPAN_DEG:
        lng += MIN_SPAN_DEG
    if lat == last.position.lat and lng == last.position.lng:
        return points
    return [
        *points,
        TrackPoint(
            track_id=last.track_id,
            time=last.time + timedelta(seconds=1),
            position=GeoPoint(lat, lng, last.position.alt_m),
            speed_mps=last.speed_mps,
            heading_deg=last.heading_deg,
            vertical_speed_mps=last.vertical_speed_mps,
            uncertainty_m=last.uncertainty_m,
            source=last.source,
            source_meta=last.source_meta,
        ),
    ]


def horizontal_accuracy(uncertainty_m: float) -> str:
    """Map a metre uncertainty to the nearest honest horizontal class."""
    if uncertainty_m <= 1:
        return "HA1m"
    if uncertainty_m <= 3:
        return "HA3m"
    if uncertainty_m <= 10:
        return "HA10m"
    if uncertainty_m <= 30:
        return "HA30m"
    return "HAUnknown"


def _telemetry(point: TrackPoint) -> dict:
    return {
        "timestamp": format_utc(point.time),
        "timestamp_accuracy": 0.1,
        "operational_status": "Airborne" if point.position.alt_m > 0 else "Ground",
        "position": {
            "lat": point.position.lat,
            "lng": point.position.lng,
            "alt": point.position.alt_m,
            "accuracy_h": horizontal_accuracy(point.uncertainty_m),
            "accuracy_v": "VAUnknown",
        },
        "track": 0 if point.heading_deg is None else point.heading_deg,
        "speed": point.speed_mps,
        "speed_accuracy": "SAUnknown",
        "vertical_speed": point.vertical_speed_mps,
    }


def build_injection_body(points: list[TrackPoint], *, include_metadata: bool = True) -> dict:
    """Build the mock_uss test-injection body used by the working sandbox call.

    When the track carries source metadata, a one-line summary goes in the
    standard ``operation_description`` text field of the flight details. No
    new field names are added, so the report keeps its existing shape.
    """
    flights = []
    for track_id, track_points in group_by_track(points).items():
        reported = _with_area(track_points)
        details = {
            "id": track_id,
            "uas_id": {"utm_id": track_id},
        }
        meta = reported[0].source_meta
        if include_metadata and meta is not None:
            details["operation_description"] = meta.describe()
        flights.append(
            {
                "injection_id": track_id,
                "telemetry": [_telemetry(point) for point in reported],
                "details_responses": [
                    {
                        "effective_after": format_utc(reported[0].time),
                        "details": details,
                    }
                ],
            }
        )
    return {"requested_flights": flights}


def _request_json(method: str, url: str, body: dict | None = None, token: str | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed ({error.code}): {detail}") from error


def fetch_token(oauth_url: str, audience: str = "localhost") -> str:
    """Get a sandbox token for the injection scope."""
    url = (
        f"{oauth_url.rstrip('/')}/token?grant_type=client_credentials"
        f"&intended_audience={audience}&scope=rid.inject_test_data"
    )
    return _request_json("GET", url)["access_token"]


def delete_injection(
    test_id: str,
    version: str,
    *,
    mock_uss_url: str,
    token: str,
) -> dict:
    """Remove one injection. The version comes from the PUT that created it."""
    url = f"{mock_uss_url.rstrip('/')}/ridsp/injection/tests/{test_id}/{version}"
    return _request_json("DELETE", url, token=token)


@dataclass
class _Injection:
    test_id: str
    version: str
    latest: datetime


class LivePublisher:
    """Publish one frame at a time without pushing earlier samples forward.

    Each new frame is stamped ``lead_s`` ahead of the clock. Frames that are
    still further ahead than ``min_ahead_s`` stay in one injection, and that
    injection is replaced so the path is one flight. Once a sample is about
    to become current, its injection is left in place until the 60 second
    display window has passed, then deleted.
    """

    def __init__(
        self,
        *,
        mock_uss_url: str = "http://localhost:8081",
        oauth_url: str = "http://localhost:8085",
        run_id: str,
        lead_s: float = LIVE_LEAD_S,
        min_ahead_s: float = LIVE_MIN_AHEAD_S,
        include_metadata: bool = True,
    ) -> None:
        if lead_s <= min_ahead_s:
            raise ValueError("live lead must be longer than the minimum ahead time")
        self.mock_uss_url = mock_uss_url
        self.oauth_url = oauth_url
        self.run_id = run_id
        self.lead_s = lead_s
        self.min_ahead_s = min_ahead_s
        self.include_metadata = include_metadata
        self.open_points: list[TrackPoint] = []
        self.open: _Injection | None = None
        self.sealed: list[_Injection] = []
        self._frame = 0
        self.last_test_id = ""

    def publish_frame(self, points: list[TrackPoint], *, now: datetime | None = None) -> dict:
        """Publish this frame. Earlier future frames stay attached to it."""
        if not points:
            return {}
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must include a timezone")
        shifted = shift_to_future(points, lead_s=self.lead_s, now=current)
        horizon = current + timedelta(seconds=self.min_ahead_s)
        carried = [point for point in self.open_points if point.time > horizon]
        sealing = self.open is not None and len(carried) != len(self.open_points)
        previous = self.open
        body_points = shifted if sealing else [*carried, *shifted]

        self._frame += 1
        test_id = f"{self.run_id}-{self._frame:04d}"
        self.last_test_id = test_id
        token = fetch_token(self.oauth_url)
        url = f"{self.mock_uss_url.rstrip('/')}/ridsp/injection/tests/{test_id}"
        result = _request_json(
            "PUT",
            url,
            build_injection_body(body_points, include_metadata=self.include_metadata),
            token,
        )
        version = result.get("version")
        if not isinstance(version, str) or not version:
            raise RuntimeError(
                f"Injection {test_id} had no version, so a later frame cannot replace it"
            )
        # The area pad, when there is one, sits one second after the last sample.
        latest = max(point.time for point in body_points) + timedelta(seconds=1)
        self.open = _Injection(test_id, version, latest)
        self.open_points = body_points
        if sealing and previous is not None:
            self.sealed.append(previous)
        elif previous is not None and not self._delete(previous, token):
            self.sealed.append(previous)
        self._expire(current, token)
        return result

    def _delete(self, item: _Injection, token: str) -> bool:
        try:
            delete_injection(
                item.test_id,
                item.version,
                mock_uss_url=self.mock_uss_url,
                token=token,
            )
        except RuntimeError as error:
            logger.warning("Could not remove injection %s: %s", item.test_id, error)
            return False
        return True

    def _expire(self, now: datetime, token: str) -> None:
        still: list[_Injection] = []
        for item in self.sealed:
            aged_out = item.latest + timedelta(seconds=DISPLAY_WINDOW_S) <= now
            if aged_out and self._delete(item, token):
                continue
            still.append(item)
        self.sealed = still


def publish_tracks(
    points: list[TrackPoint],
    *,
    mock_uss_url: str = "http://localhost:8081",
    oauth_url: str = "http://localhost:8085",
    test_id: str,
    lead_s: float = 120,
    include_metadata: bool = True,
) -> dict:
    """Shift times forward and PUT one injection covering every track."""
    body = build_injection_body(
        shift_to_future(points, lead_s=lead_s), include_metadata=include_metadata
    )
    token = fetch_token(oauth_url)
    url = f"{mock_uss_url.rstrip('/')}/ridsp/injection/tests/{test_id}"
    return _request_json("PUT", url, body, token)
