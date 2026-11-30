"""Read flights back from the local mock Service Provider.

This asks the same process that accepted ``--publish`` for the positions it
is willing to report right now. It does not read ``build/normalized_tracks.json``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from middleware.ingest.synthetic import load_origin
from middleware.models import format_utc, parse_utc

# Campus box around the scene origin. The diagonal stays under the 7 km limit
# the F3411-22a flights query enforces.
DEFAULT_VIEW = "37.220,-80.435,37.240,-80.415"
DISPLAY_SCOPE = "rid.display_provider"
RECENT_POSITIONS_S = 60

# Horizontal classes the Service Provider returns. The number is the class
# ceiling, not the original metre estimate.
_HORIZONTAL_CLASS_M = {
    "HA1m": 1.0,
    "HA3m": 3.0,
    "HA10m": 10.0,
    "HA30m": 30.0,
}

EMPTY_NOTE = (
    "The Service Provider returned no flights in the campus view. "
    "It only reports positions from the last 60 seconds. A file publish "
    "starts samples about 120 seconds ahead, and a live publish starts each "
    "frame about 5 seconds ahead, so this stays empty until those times are current."
)


def _request_json(method: str, url: str, token: str | None = None) -> dict:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers, method=method)
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed ({error.code}): {detail}") from error
    except URLError as error:
        raise RuntimeError(
            f"Could not reach {url}. The sandbox token server is port 8085 and the mock Service Provider is port 8081."
        ) from error
    if not isinstance(payload, dict):
        raise RuntimeError(f"{method} {url} did not return a JSON object")
    return payload


def fetch_display_token(oauth_url: str, audience: str = "localhost") -> str:
    """Get a sandbox token that can read flights from the Service Provider."""
    query = urlencode(
        {
            "grant_type": "client_credentials",
            "intended_audience": audience,
            "scope": DISPLAY_SCOPE,
        }
    )
    url = f"{oauth_url.rstrip('/')}/token?{query}"
    token = _request_json("GET", url).get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError(f"Token response from {oauth_url} had no access_token")
    return token


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _time_text(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("value"), str):
        return raw["value"]
    return None


def uncertainty_from_class(label: Any) -> float | None:
    """Map a reported horizontal class to its ceiling in metres."""
    if not isinstance(label, str):
        return None
    return _HORIZONTAL_CLASS_M.get(label)


def _position_fields(raw: Any) -> tuple[float, float, float | None, float | None] | None:
    if not isinstance(raw, dict):
        return None
    lat = _finite(raw.get("lat"))
    lng = _finite(raw.get("lng"))
    if lat is None or lng is None:
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng, _finite(raw.get("alt")), uncertainty_from_class(raw.get("accuracy_h"))


def _speed(value: Any) -> float | None:
    number = _finite(value)
    # 255 is the protocol value for unknown ground speed.
    if number is None or number == 255:
        return None
    return number


def _vertical_speed(value: Any) -> float | None:
    number = _finite(value)
    # 63 is the protocol value for unknown vertical speed.
    if number is None or abs(number) == 63:
        return None
    return number


def _heading(value: Any) -> float | None:
    number = _finite(value)
    # 361 is the protocol value for unknown track direction.
    if number is None or number == 361:
        return None
    return number


def _merge_tracks(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One track per id. A live publish stores each update as its own flight."""
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for track in tracks:
        points = grouped.setdefault(track["track_id"], {})
        for point in track["points"]:
            existing = points.get(point["time"])
            if existing is None or (
                existing.get("speed_mps") is None and point.get("speed_mps") is not None
            ):
                points[point["time"]] = point
    merged = [
        {
            "track_id": track_id,
            "points": sorted(points.values(), key=lambda point: parse_utc(point["time"])),
        }
        for track_id, points in grouped.items()
    ]
    merged.sort(key=lambda track: track["track_id"])
    return merged


def flights_to_document(payload: dict[str, Any], origin: dict[str, float], *, view: str) -> dict[str, Any]:
    """Turn a flights reply into the same track document the file reader returns."""
    flights = payload.get("flights")
    if not isinstance(flights, list):
        raise ValueError("Flights reply has no 'flights' list")

    tracks = []
    skipped = 0
    for flight in flights:
        if not isinstance(flight, dict) or not flight.get("id"):
            skipped += 1
            continue
        track_id = str(flight["id"])
        current = flight.get("current_state") if isinstance(flight.get("current_state"), dict) else {}
        current_time = _time_text(current.get("timestamp"))
        by_time: dict[str, dict[str, Any]] = {}

        recent = flight.get("recent_positions")
        if isinstance(recent, list):
            for item in recent:
                if not isinstance(item, dict):
                    skipped += 1
                    continue
                time_text = _time_text(item.get("time"))
                fields = _position_fields(item.get("position"))
                if time_text is None or fields is None:
                    skipped += 1
                    continue
                try:
                    stamped = format_utc(parse_utc(time_text))
                except ValueError:
                    skipped += 1
                    continue
                lat, lng, alt, uncertainty_m = fields
                by_time[stamped] = {
                    "track_id": track_id,
                    "time": stamped,
                    "lat": lat,
                    "lng": lng,
                    "alt": alt,
                    "speed_mps": None,
                    "heading_deg": None,
                    "vertical_speed_mps": None,
                    "uncertainty_m": uncertainty_m,
                    "source": "interuss",
                    "source_meta": None,
                }

        current_fields = _position_fields(current.get("position"))
        if current_time and current_fields:
            try:
                stamped = format_utc(parse_utc(current_time))
            except ValueError:
                stamped = None
            if stamped is not None:
                lat, lng, alt, uncertainty_m = current_fields
                point = by_time.get(stamped) or {
                    "track_id": track_id,
                    "time": stamped,
                    "lat": lat,
                    "lng": lng,
                    "alt": alt,
                    "uncertainty_m": uncertainty_m,
                    "source": "interuss",
                    "source_meta": None,
                }
                point["speed_mps"] = _speed(current.get("speed"))
                point["heading_deg"] = _heading(current.get("track"))
                point["vertical_speed_mps"] = _vertical_speed(current.get("vertical_speed"))
                if point.get("uncertainty_m") is None:
                    point["uncertainty_m"] = uncertainty_m
                by_time[stamped] = point

        if not by_time:
            skipped += 1
            continue
        tracks.append(
            {
                "track_id": track_id,
                "points": list(by_time.values()),
            }
        )

    tracks = _merge_tracks(tracks)
    document = {
        "source": "interuss",
        "origin": origin,
        "view": view,
        "tracks": tracks,
        "skipped_points": skipped,
    }
    if not tracks:
        document["note"] = EMPTY_NOTE
    return document


def load_tracks_interuss(
    origin_path: Path,
    *,
    mock_uss_url: str = "http://localhost:8081",
    oauth_url: str = "http://localhost:8085",
    view: str = DEFAULT_VIEW,
) -> dict[str, Any]:
    """Token, then GET the flights the mock Service Provider is reporting."""
    _validate_view(view)
    origin = load_origin(origin_path)
    token = fetch_display_token(oauth_url)
    query = urlencode({"view": view, "recent_positions_duration": str(RECENT_POSITIONS_S)})
    url = f"{mock_uss_url.rstrip('/')}/mock/ridsp/v2/uss/flights?{query}"
    payload = _request_json("GET", url, token=token)
    return flights_to_document(
        payload,
        {"lat": origin.lat, "lng": origin.lng, "alt_m": origin.alt_m},
        view=view,
    )


def _validate_view(view: str) -> None:
    parts = view.split(",")
    if len(parts) != 4:
        raise ValueError("view must be lat,lng,lat,lng")
    try:
        numbers = [float(part) for part in parts]
    except ValueError as error:
        raise ValueError("view must be lat,lng,lat,lng") from error
    lat1, lng1, lat2, lng2 = numbers
    if not (-90 <= lat1 <= 90 and -90 <= lat2 <= 90 and -180 <= lng1 <= 180 and -180 <= lng2 <= 180):
        raise ValueError("view coordinates are out of range")
