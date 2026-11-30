"""Run ingest → geocode → associate → uncertainty → publisher boundary."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import replace
from math import atan2, degrees
from pathlib import Path
from uuid import uuid4

from middleware.associate.tracker import NearestNeighborTracker
from middleware.geocode.wgs84 import local_to_wgs84
from middleware.ingest.sionna import frames_from_radar_document, load_radar_detection_frames
from middleware.ingest.synthetic import (
    DetectionFrame,
    frames_from_local_document,
    load_detection_frames,
    load_origin,
    load_track_points,
    skip_reading,
)
from middleware.models import GeoPoint, SourceMeta, TrackPoint, horizontal_speed, parse_utc
from middleware.publish.mock_uss import (
    LIVE_LEAD_S,
    LIVE_MIN_AHEAD_S,
    LivePublisher,
    publish_tracks,
    write_track_points,
)
from middleware.uncertainty.estimate import estimate_uncertainty_m


def _heading_deg(east_mps: float, north_mps: float) -> float | None:
    if east_mps == 0 and north_mps == 0:
        return None
    return round(degrees(atan2(east_mps, north_mps)) % 360, 2)


def _meta_with_wgs84(
    meta: SourceMeta | None, origin: GeoPoint, cache: dict[int, SourceMeta]
) -> SourceMeta | None:
    """Add the sensor's lat/lng to its metadata (one copy per source)."""
    if meta is None or meta.sensor_position_m is None:
        return meta
    key = id(meta)
    if key not in cache:
        cache[key] = replace(
            meta, sensor_position_wgs84=local_to_wgs84(meta.sensor_position_m, origin)
        )
    return cache[key]


def _say(enabled: bool, message: str) -> None:
    if enabled:
        print(message)


class LocalTrackBuilder:
    """Turn detection frames into track points, keeping ids across frames."""

    def __init__(
        self,
        origin: GeoPoint,
        *,
        max_tracks: int = 3,
        gate_m: float = 25.0,
    ) -> None:
        self.origin = origin
        self.tracker = NearestNeighborTracker(max_tracks=max_tracks, gate_m=gate_m)
        self.kept_radar_uncertainty = False
        self.estimated_from_power = False
        self._sensor_wgs84_cache: dict[int, SourceMeta] = {}

    def update(self, frame: DetectionFrame) -> list[TrackPoint]:
        """Associate one frame and geocode the points it confirms."""
        output: list[TrackPoint] = []
        for track_id, detection in self.tracker.update(frame.detections):
            east, north, up = detection.velocity_mps
            if detection.uncertainty_m is not None:
                uncertainty_m = detection.uncertainty_m
                self.kept_radar_uncertainty = True
            else:
                uncertainty_m = estimate_uncertainty_m(detection.power)
                self.estimated_from_power = True
            output.append(
                TrackPoint(
                    track_id=track_id,
                    time=detection.time,
                    position=local_to_wgs84(detection.position_m, self.origin),
                    speed_mps=round(horizontal_speed(detection.velocity_mps), 2),
                    heading_deg=_heading_deg(east, north),
                    vertical_speed_mps=round(up, 2),
                    uncertainty_m=uncertainty_m,
                    source="hermespy-like",
                    source_meta=_meta_with_wgs84(
                        detection.source_meta, self.origin, self._sensor_wgs84_cache
                    ),
                )
            )
        return output


def process_local_detections(
    input_path: str | Path,
    origin_path: str | Path,
    *,
    max_tracks: int = 3,
    gate_m: float = 25.0,
    loader=load_detection_frames,
    announce: bool = False,
) -> list[TrackPoint]:
    """Convert local point-cloud frames into normalized geospatial tracks."""
    issues: list[str] = []
    frames = loader(input_path, issues=issues)
    if issues:
        _say(announce, f"Skipped {len(issues)} invalid readings. See the log lines above.")
    if loader is load_radar_detection_frames:
        _say(
            announce,
            f"Read radar range and power from {len(frames)} frames. "
            "Each range is placed straight north.",
        )
    else:
        _say(announce, f"Read {len(frames)} local detection frames.")
    builder = LocalTrackBuilder(load_origin(origin_path), max_tracks=max_tracks, gate_m=gate_m)
    output: list[TrackPoint] = []
    for frame in frames:
        output.extend(builder.update(frame))
    track_ids = ", ".join(sorted({point.track_id for point in output})) or "none"
    _say(announce, f"Associated tracks: {track_ids}.")
    _say(
        announce,
        f"Converted {len(output)} points to WGS84 from origin "
        f"{builder.origin.lat}, {builder.origin.lng}.",
    )
    if builder.kept_radar_uncertainty:
        _say(announce, "Kept the radar range uncertainty on each point.")
    if builder.estimated_from_power:
        _say(announce, "Estimated position uncertainty from detection power.")
    return output


def iter_replay_groups(
    frames: Iterable[DetectionFrame],
    sleeper,
    elapsed,
) -> Iterator[list[DetectionFrame]]:
    """Yield one frame at a time, waiting out the gap recorded in the file."""
    start_stamp = None
    start_elapsed = None
    for frame in frames:
        stamp = parse_utc(frame.time)
        if start_stamp is None:
            start_stamp = stamp
            start_elapsed = elapsed()
        else:
            delay = (stamp - start_stamp).total_seconds() - (elapsed() - start_elapsed)
            if delay > 0:
                sleeper(delay)
        yield [frame]


def iter_stream_groups(
    lines: Iterable[str],
    fmt: str,
    issues: list[str],
) -> Iterator[list[DetectionFrame]]:
    """Yield the frames from each JSON line. A bad line is skipped."""
    saw = False
    for index, line in enumerate(lines, start=1):
        text = line.strip()
        if not text:
            continue
        try:
            document = json.loads(text)
            if not isinstance(document, dict):
                raise ValueError("must contain a JSON object")
            if fmt == "radar":
                frames = frames_from_radar_document(
                    document, issues=issues, source=f"line {index}"
                )
            else:
                frames = frames_from_local_document(
                    document, issues=issues, source=f"line {index}"
                )
        except json.JSONDecodeError as error:
            skip_reading(issues, f"line {index}: {error}")
            continue
        except ValueError as error:
            skip_reading(issues, f"line {index}: {error}")
            continue
        saw = True
        yield frames
    if not saw:
        raise ValueError("No detection frames arrived")


def consume_frame_groups(
    groups: Iterable[list[DetectionFrame]],
    origin: GeoPoint,
    *,
    max_tracks: int = 3,
    gate_m: float = 25.0,
    output_path: str | Path | None = None,
    publisher: LivePublisher | None = None,
    announce: bool = False,
) -> list[TrackPoint]:
    """Track each group, rewrite the track file, and publish that group.

    The tracker is created once. A later group keeps the ids from earlier ones.
    The track file keeps the sensing timestamps. A live publisher stamps its
    own copy near the clock.
    """
    builder = LocalTrackBuilder(origin, max_tracks=max_tracks, gate_m=gate_m)
    accumulated: list[TrackPoint] = []
    for index, group in enumerate(groups, start=1):
        new_points: list[TrackPoint] = []
        for frame in group:
            new_points.extend(builder.update(frame))
        accumulated.extend(new_points)
        track_ids = ", ".join(sorted({point.track_id for point in new_points})) or "none"
        _say(announce, f"Frame {index}: {len(new_points)} points, tracks {track_ids}.")
        if output_path is not None:
            write_track_points(accumulated, output_path)
        if publisher is not None and new_points:
            publisher.publish_frame(new_points)
            _say(
                announce,
                f"Published {publisher.last_test_id}. "
                f"Samples start {publisher.lead_s:g} s ahead.",
            )
    track_ids = ", ".join(sorted({point.track_id for point in accumulated})) or "none"
    _say(announce, f"Associated tracks: {track_ids}.")
    _say(
        announce,
        f"Converted {len(accumulated)} points to WGS84 from origin {origin.lat}, {origin.lng}.",
    )
    if builder.kept_radar_uncertainty:
        _say(announce, "Kept the radar range uncertainty on each point.")
    if builder.estimated_from_power:
        _say(announce, "Estimated position uncertainty from detection power.")
    return accumulated


def _live_groups(args, issues: list[str]):
    """Frames for --stream or --replay. Close the returned handle when done."""
    if args.stream:
        lines = sys.stdin if args.input == "-" else Path(args.input).open(encoding="utf-8")
        return lines if args.input != "-" else None, iter_stream_groups(lines, args.format, issues)
    loader = load_radar_detection_frames if args.format == "radar" else load_detection_frames
    frames = loader(args.input, issues=issues)
    return None, iter_replay_groups(frames, time.sleep, time.monotonic)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input",
        nargs="?",
        help="Synthetic JSON input. Use - with --stream to read stdin.",
    )
    parser.add_argument(
        "--format",
        choices=("local", "geocoded", "radar"),
        default="local",
        help="Input shape: local frames, geocoded points, or raw radar range/power",
    )
    parser.add_argument("--origin", help="Scene-origin JSON; required for local input")
    parser.add_argument(
        "--output",
        default="build/normalized_tracks.json",
        help="Normalized output JSON path",
    )
    parser.add_argument("--max-tracks", type=int, default=3)
    parser.add_argument("--gate-m", type=float, default=25.0)
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Read one local or radar JSON document per line and track each line as it arrives",
    )
    parser.add_argument(
        "--replay",
        action="store_true",
        help="Play a saved detection file at its own frame spacing",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="PUT the tracks to the local mock_uss after writing JSON",
    )
    parser.add_argument(
        "--no-metadata-in-report",
        action="store_true",
        help="Leave source metadata out of the published report details",
    )
    parser.add_argument("--mock-uss-url", default="http://localhost:8081")
    parser.add_argument("--oauth-url", default="http://localhost:8085")
    parser.add_argument(
        "--test-id",
        default="",
        help="Injection test id. A new id is used when this is omitted.",
    )
    parser.add_argument(
        "--lead-seconds",
        type=float,
        default=120,
        help="How far in the future a file publish starts. Not used with --stream or --replay.",
    )
    parser.add_argument(
        "--live-lead-seconds",
        type=float,
        default=LIVE_LEAD_S,
        help="How far ahead each live frame is stamped. Must be longer than 2 seconds.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    if args.input is None:
        parser.error("input is required")
    if args.stream and args.replay:
        parser.error("use either --stream or --replay")
    if (args.stream or args.replay) and args.format == "geocoded":
        parser.error("--stream and --replay read detection frames, not geocoded points")

    if args.stream or args.replay:
        if not args.origin:
            parser.error("--origin is required for local and radar input")
        if args.live_lead_seconds <= LIVE_MIN_AHEAD_S:
            parser.error(f"--live-lead-seconds must be greater than {LIVE_MIN_AHEAD_S:g}")
        if args.format == "radar":
            print("Reading radar range and power. Each range is placed straight north.")
        elif args.stream:
            print("Reading local detection frames as they arrive.")
        else:
            print("Replaying detection frames at the spacing stored in the file.")
        issues: list[str] = []
        publisher = None
        if args.publish:
            print(
                f"Publishing each frame about {args.live_lead_seconds:g} s ahead. "
                "The track file keeps the sensing timestamps."
            )
            publisher = LivePublisher(
                mock_uss_url=args.mock_uss_url,
                oauth_url=args.oauth_url,
                run_id=args.test_id or f"live-{uuid4().hex[:8]}",
                lead_s=args.live_lead_seconds,
                include_metadata=not args.no_metadata_in_report,
            )
        handle, groups = _live_groups(args, issues)
        try:
            points = consume_frame_groups(
                groups,
                load_origin(args.origin),
                max_tracks=args.max_tracks,
                gate_m=args.gate_m,
                output_path=args.output,
                publisher=publisher,
                announce=True,
            )
        except ValueError as error:
            parser.error(str(error))
        finally:
            if handle is not None:
                handle.close()
        if issues:
            print(f"Skipped {len(issues)} invalid readings. See the log lines above.")
        print(f"Wrote {len(points)} points to {args.output}.")
        return

    if args.format in ("local", "radar"):
        if not args.origin:
            parser.error("--origin is required for local and radar input")
        points = process_local_detections(
            args.input,
            args.origin,
            max_tracks=args.max_tracks,
            gate_m=args.gate_m,
            loader=(
                load_radar_detection_frames
                if args.format == "radar"
                else load_detection_frames
            ),
            announce=True,
        )
    else:
        points = load_track_points(args.input)
        print(f"Loaded {len(points)} points that are already WGS84.")

    print(f"Writing {len(points)} points to {args.output}.")
    write_track_points(points, args.output)
    if args.publish:
        print(
            f"Preparing to push to mock_uss. "
            f"The first sample will start {args.lead_seconds:g} s ahead."
        )
        test_id = args.test_id or f"pipeline-{uuid4().hex[:8]}"
        result = publish_tracks(
            points,
            mock_uss_url=args.mock_uss_url,
            oauth_url=args.oauth_url,
            test_id=test_id,
            lead_s=args.lead_seconds,
            include_metadata=not args.no_metadata_in_report,
        )
        print(f"Published test {test_id} ({len(result.get('injected_flights', []))} flights)")


if __name__ == "__main__":
    main()
