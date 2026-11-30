# Interfaces

These are the files, messages, and functions that cross a module boundary. They are written from the code in this repo. If a field or a call changes, change this file in the same pull request. How the pieces connect is in [ARCHITECTURE.md](ARCHITECTURE.md).

Contents: [1 Input files](#1-input-files) | [2 Scene origin](#2-scene-origin-file) | [3 Track file](#3-track-file-output) | [4 Publish to InterUSS](#4-publish-to-interuss) | [5 Dashboard API](#5-dashboard-api) | [6 Python functions](#6-python-functions)

## 1. Input files

Every input is one JSON object. Times are ISO 8601 UTC with a timezone, for example `2026-09-29T18:00:00Z`. The pipeline chooses the reader with `--format`.

| `--format` | Reader | What the file holds |
|---|---|---|
| `local` (default) | `ingest/synthetic.py: load_detection_frames` | Frames of detections in local metres |
| `radar` | `ingest/sionna.py: load_radar_detection_frames` | Frames of HermesPy range and power |
| `geocoded` | `ingest/synthetic.py: load_track_points` | Finished latitude and longitude points |

### 1.1 Local frames (`--format local`)

| Field | Type | Required | Meaning |
|---|---|---|---|
| `frames` | list | yes | One entry per time step. A file with no usable frames is rejected |
| `frames[].time` | text | yes | Frame time |
| `frames[].detections` | list | no | Readings in that frame |
| `...detections[].position_m` | `[x, y, z]` metres | yes | East, north, up, from the scene origin |
| `...detections[].velocity_mps` | `[x, y, z]` m/s | no | Velocity. If absent, the tracker estimates it from position changes. A present but malformed value skips the reading |
| `...detections[].radial_speed_mps` | number, m/s | no | Doppler speed, positive away from the sensor. Written by `sionna_scene_run.py`. The tracker uses it only for a new track's first prediction, and only when `sensor.position_m` is given. A bad value is ignored and logged |
| `...detections[].power` | number above 0 | yes | Detection power |
| `sensor` | object | no | See 1.4 |

### 1.2 Radar frames (`--format radar`)

| Field | Type | Required | Meaning |
|---|---|---|---|
| `frames[].time` | text | yes | Frame time |
| `frames[].detections[].range_m` | number, 0 or more | yes | Distance from the radar in metres |
| `frames[].detections[].power` | number above 0 | yes | Detection power |
| `sensor` | object | no | See 1.4 |

The middleware does not read any other field, such as `true_range_m`. A single radar gives no angle, so the adapter places every reading straight north of the sensor at the sensor's height. The sensor position comes from `sensor.position_m`, or defaults to `(0, 0, 25)` metres (east, north, up) and is marked as assumed. Velocity is left empty and the tracker works it out from position changes.

### 1.3 Geocoded points (`--format geocoded`)

A `points` list. Each point needs `track_id`, `time`, `lat`, `lng`, `alt`. These are optional: `speed_mps` (default 0), `heading_deg`, `vertical_speed_mps` (default 0), `uncertainty_m` (default 100), `source` (default `synthetic`), `source_meta`. These points skip the tracker, the geocoder, and the uncertainty step. A point with a missing required field stops the run.

### 1.4 The `sensor` block

Describes where the readings came from. It is optional and every field in it is optional.

| Field | Type | Meaning |
|---|---|---|
| `id` | text | Sensor name. Default `unknown` |
| `type` | text | For example `radar` |
| `signal_type` | text | For example `FMCW` |
| `carrier_frequency_hz` | number above 0 | Carrier frequency |
| `bandwidth_hz` | number above 0 | Used to compute the range resolution, c / (2 x bandwidth) |
| `range_resolution_m` | number above 0 | Used only when `bandwidth_hz` is absent |
| `position_m` | `[x, y, z]` metres | Sensor position. If absent, the default above is used and flagged as assumed |
| `antenna_array` | object | Antenna setup. See 1.4.1. Optional |

A field that is missing or invalid is ignored and logged. It never stops the run.

#### 1.4.1 The `antenna_array` object

Optional, and every field in it is optional. A sensor with no array information leaves it out.

| Field | Type | Meaning |
|---|---|---|
| `layout` | text | Rows by columns, for example `2x2`. For separate transmit and receive arrays write both, for example `1x1 TX + 1x1 RX` |
| `num_elements` | whole number, 1 or more | Total antenna elements, transmit and receive together |
| `tx_elements` | list of whole numbers | Which elements transmit, counting from 0. An empty list means none |
| `rx_elements` | list of whole numbers | Which elements receive, counting from 0. One element can be in both lists |
| `polarization` | text | For example `V` (vertical), `H` (horizontal), `VH` |
| `element_positions_m` | list of `[east, north, up]` | One offset per element, in metres from the array center. The array center is the sensor position. The array's own tilt is not carried |

A bad field is ignored and logged (`Ignored optional field: antenna_array.<name>`). The other
fields are kept and no reading is skipped. When `num_elements` is valid, an element number
at or above it makes that list ignored, and `element_positions_m` must have exactly
`num_elements` offsets. If nothing usable is left, the array is treated as absent.

### 1.6 A live stream

`--stream` reads one JSON object per line. Each object is a local document (1.1) or a radar document (1.2), usually with a single frame. A blank line is ignored. A line that is not a JSON object, or that has no usable frame, is skipped and logged. The tracker is not reset between lines.

`tools/sionna_scene_run.py --stream` writes these lines to stdout and flushes each one. Progress goes to stderr. The pipeline does not import Sionna.

```
python tools/sionna_scene_run.py scenarios/campus_2drone_10s.json --scene <path>/burrus-test-3.xml --stream | python -m middleware.pipeline - --stream --origin scenarios/campus_origin.json --publish
```

`--replay` reads a finished local or radar file and waits out the gap between frame timestamps before handling the next frame. It uses the same per-frame publish as `--stream`.

```
python -m middleware.pipeline data/sionna/campus_2drone_10s.json --origin scenarios/campus_origin.json --replay --publish
```

### 1.5 Skipped readings

A reading is skipped, logged as `Skipped reading: ...`, and never becomes a track when:

- it is not a JSON object
- `position_m` is missing, or `position_m` or `velocity_mps` is not a list of three numbers or holds a non-finite value (local)
- `range_m` is missing, null, not a number, not finite, or negative (radar)
- `power` is missing, null, not a number, or 0 or below

A whole frame is skipped when it is not an object, `time` is missing or not text, or `detections` is not a list. The run continues, and the pipeline prints how many readings were skipped.

## 2. Scene origin file

`scenarios/campus_origin.json` holds an `origin` object with `lat`, `lng`, and `alt_m` (WGS84). Local and radar positions are east, north, up from this point. `--origin` is required for `local` and `radar` input, and the run stops before writing any output without it.

## 3. Track file (output)

`build/normalized_tracks.json`:

```json
{
  "description": "Normalized middleware output; not UAV-provided identity.",
  "points": [ { "track_id": "t1", "time": "2026-10-12T18:00:00Z", "...": "..." } ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `track_id` | text | `t1`, `t2`, `t3`. Not an aircraft serial or registration |
| `time` | text | UTC time |
| `lat`, `lng` | degrees | WGS84 position |
| `alt` | metres | Altitude |
| `speed_mps` | number | Horizontal speed. 0 on a track's first point |
| `heading_deg` | number or null | Compass angle of horizontal velocity. Null when there is none |
| `vertical_speed_mps` | number | Vertical speed |
| `uncertainty_m` | number | Position uncertainty. Radar points keep the range resolution. Local points are estimated from power |
| `source` | text | Where the point came from |
| `source_meta` | object | Optional. Present when the input described its sensor |

`source_meta` fields: `sensor_id`, `sensor_type`, `signal_type`, `carrier_frequency_hz`, `bandwidth_hz`, `range_resolution_m`, `sensor_position_m`, `sensor_position_assumed` (true when the position was a default), and `sensor_position_wgs84` (`lat`, `lng`, `alt_m`), and `antenna_array` (the object in 1.4.1, or `null` when the input gave none).

## 4. Publish to InterUSS

Used by `--publish`. Defaults: mock Service Provider `http://localhost:8081`, token server `http://localhost:8085`.

1. **Token.** `GET {oauth}/token?grant_type=client_credentials&intended_audience=localhost&scope=rid.inject_test_data`. The reply holds `access_token`.
2. **Inject.** `PUT {mock_uss}/ridsp/injection/tests/{test_id}` with `Authorization: Bearer {token}` and `Content-Type: application/json`. A new `test_id` is made on each run.

Before sending, sample times are shifted so the first sample starts `--lead-seconds` (default 120) ahead of the clock, because the DSS rejects a start in the past. If a flight changes by less than 0.0001 degrees in latitude or longitude, one extra point is added 1 second after the last, because the DSS rejects an area with no width.

`--stream --publish` and `--replay --publish` do not use `--lead-seconds`. Each new frame is stamped `--live-lead-seconds` ahead (default 5, and it must be more than 2). The track file keeps the sensing timestamps. Frames whose samples are still more than 2 seconds ahead are put again as one injection, and the injection they replace is removed with `DELETE {mock_uss}/ridsp/injection/tests/{test_id}/{version}`. The version is the `version` field of the PUT reply. A sample closer than 2 seconds to the clock is left in place until 60 seconds after its last sample, then that injection is deleted. The flight id stays the track id (`t1`, `t2`), so several injections share an id. The dashboard merges them.

Request body, one entry per track:

```json
{ "requested_flights": [ {
    "injection_id": "t1",
    "telemetry": [ {
      "timestamp": "...", "timestamp_accuracy": 0.1,
      "operational_status": "Airborne",
      "position": { "lat": 0, "lng": 0, "alt": 0, "accuracy_h": "HA3m", "accuracy_v": "VAUnknown" },
      "track": 0, "speed": 0, "speed_accuracy": "SAUnknown", "vertical_speed": 0 } ],
    "details_responses": [ {
      "effective_after": "...",
      "details": { "id": "t1", "uas_id": { "utm_id": "t1" }, "operation_description": "..." } } ]
} ] }
```

- `operational_status` is `Airborne` when altitude is above 0, otherwise `Ground`.
- `track` is `heading_deg`, or 0 when the heading is null.
- `operation_description` holds the one-line source description (from `source_meta`, including `array=`, `elements=`, `tx=`, `rx=` and `pol=` when an antenna array is given). It is left out when there is no metadata or when `--no-metadata-in-report` is set.
- `accuracy_h` comes from `uncertainty_m` and is never tighter than the metre value:

| `uncertainty_m` | `accuracy_h` |
|---|---|
| 1 or less | `HA1m` |
| above 1, up to 3 | `HA3m` |
| above 3, up to 10 | `HA10m` |
| above 10, up to 30 | `HA30m` |
| above 30 | `HAUnknown` |

If the server answers with an error, the pipeline raises an error that includes the status code and the reply body. If nothing is listening on the port (for example the sandbox is not running), the connection error is raised as is. The track file has already been written by then.

`middleware/publish/interuss_adapter.py` builds a different, prototype payload. Only `interuss_demo.py` and the tests use it. `--publish` does not.

## 5. Dashboard API

FastAPI, started from the repo root with `python -m uvicorn dashboard_api.app:app --port 8000`. `source=file` reads `build/normalized_tracks.json` and `scenarios/campus_origin.json`. `source=interuss` reads flights from the mock Service Provider. Neither mode writes the track file.

`GET /api/status` returns `{ "ok": true, "server_time": "...", "tracks_file_found": true }`.

`GET /api/tracks` and `GET /api/tracks?source=file` return:

```json
{
  "source": "file",
  "file": "normalized_tracks.json",
  "origin": { "lat": 37.228594, "lng": -80.424904, "alt_m": 630.0 },
  "tracks": [ { "track_id": "t1", "points": [ ] } ],
  "skipped_points": 0,
  "fetched_at": "..."
}
```

`GET /api/tracks?source=interuss` gets a token from port 8085 with scope `rid.display_provider`, then calls `GET http://localhost:8081/mock/ridsp/v2/uss/flights`. The query uses `view=37.220,-80.435,37.240,-80.415` and `recent_positions_duration=60`. An optional `view` query on `/api/tracks` replaces that box. It must be four numbers, `lat,lng,lat,lng`.

The reply uses the same `tracks` list. `source` is `interuss`. Flights that share an id are one track, because a live publish stores each update as its own injection. `uncertainty_m` is the ceiling of the reported horizontal class (`HA1m` is 1, `HA3m` is 3, `HA10m` is 10, `HA30m` is 30). `HAUnknown` and any other class become `null`. Speed, heading, and vertical speed are filled on the current position only. A speed of 255, a heading of 361, or a vertical speed of 63 is unknown and becomes `null`. `source_meta` is `null`. When the reply has no usable flights, `tracks` is empty and `note` explains that the Service Provider only returns the last 60 seconds. A file publish starts about 120 seconds ahead. A live publish starts each frame about 5 seconds ahead.

Errors: `400` when `source` is not `file` or `interuss`. `404` when the track file is missing. `422` when the file has no `points` list, or when `view` is not four coordinates. `502` when the token or flights request fails, including when nothing is listening on port 8081.

Each point has `track_id`, `time`, `lat`, `lng`, `alt`, `speed_mps`, `heading_deg`, `vertical_speed_mps`, `uncertainty_m`, `source`, and `source_meta`. A numeric field that is missing or not finite comes back as `null`. On a file point, `source_meta` is `null` when the file point has none. A point without a valid `track_id`, `time`, `lat`, or `lng` is dropped and counted in `skipped_points`. Points are grouped by `track_id` and sorted by time.

## 6. Python functions

| Function | Takes | Returns |
|---|---|---|
| `ingest.synthetic.load_detection_frames(path, *, issues=None)` | local file path, optional list that collects skip messages | `list[DetectionFrame]` |
| `ingest.sionna.load_radar_detection_frames(path, *, sensor_position_m=None, boresight_enu=(0, 1, 0), issues=None)` | radar file path | `list[DetectionFrame]` |
| `ingest.synthetic.load_track_points(path)` | geocoded file path | `list[TrackPoint]` |
| `ingest.synthetic.load_origin(path)` | origin file path | `GeoPoint` |
| `ingest.synthetic.read_source_meta(sensor, issues=None, *, default_position_m=None)` | a `sensor` block | `SourceMeta` |
| `ingest.synthetic.read_antenna_array(raw)` | an `antenna_array` object | `AntennaArray`, or `None` when absent or unusable |
| `associate.tracker.NearestNeighborTracker(max_tracks=3, gate_m=25.0, smoothing=0.5).update(detections)` | the detections of one frame | `list[(track_id, Detection)]` |
| `geocode.wgs84.local_to_wgs84(position_m, origin)` | east, north, up metres and a `GeoPoint` | `GeoPoint` |
| `uncertainty.estimate.estimate_uncertainty_m(power, ...)` | detection power | metres, between 3 and 100 by default |
| `uncertainty.estimate.range_resolution_m(bandwidth_hz)` | bandwidth in Hz | metres |
| `publish.mock_uss.write_track_points(points, path)` | `list[TrackPoint]`, output path | none. Writes the track file |
| `publish.mock_uss.publish_tracks(points, *, mock_uss_url, oauth_url, test_id, lead_s=120, include_metadata=True)` | `list[TrackPoint]` | the sandbox reply (`dict`) |
| `publish.mock_uss.LivePublisher(run_id, lead_s=5, min_ahead_s=2, ...).publish_frame(points, now=None)` | the new points of one frame | the sandbox reply. Replaces the open injection, or leaves it once a sample is within 2 s of the clock |
| `publish.mock_uss.delete_injection(test_id, version, *, mock_uss_url, token)` | ids from the PUT | the sandbox reply |
| `pipeline.process_local_detections(input_path, origin_path, *, max_tracks=3, gate_m=25.0, loader=..., announce=False)` | input and origin paths | `list[TrackPoint]` |
| `pipeline.iter_stream_groups(lines, fmt, issues)` | JSON lines, `local` or `radar` | groups of `DetectionFrame`. A bad line is recorded in `issues` |
| `pipeline.iter_replay_groups(frames, sleeper, elapsed)` | frames and two callables | one frame per group, after waiting out the stored gap |
| `pipeline.consume_frame_groups(groups, origin, *, output_path=None, publisher=None)` | frame groups | `list[TrackPoint]`. One tracker for the whole run |
| `dashboard_api.sources.interuss_source.load_tracks_interuss(origin_path, *, mock_uss_url, oauth_url, view)` | origin file and optional URLs | the dashboard track document, `source` `interuss` |

Data types are in `middleware/models.py`: `Detection`, `DetectionFrame`, `TrackPoint`, `GeoPoint`, `SourceMeta`, `AntennaArray`.
