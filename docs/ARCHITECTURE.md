# Architecture

This file shows how the pieces of the repo connect: who calls whom, and what passes between them. The exact fields of every file and message are in [INTERFACES.md](INTERFACES.md). Setup and run steps are in the [README](../README.md) and [SETUP.md](../SETUP.md).

**Keep this file current.** Update it in the same pull request as any change that adds, removes, or renames a module, changes who calls whom, or changes a file or message. The table at the bottom says which part to update. The diagrams are text (Mermaid). GitHub draws them, and a change to a diagram shows up in the pull request like any other change. To preview one while editing, paste it into <https://mermaid.live>.

## 1. The system

```mermaid
flowchart LR
    subgraph IN["Input"]
        L["Local frames JSON"]
        R["Radar frames JSON<br/>from tools/radar_intake.py"]
        G["Geocoded points JSON"]
        S["Sionna scene tool<br/>one JSON line per frame"]
    end
    subgraph MW["middleware (Python, standard library only)"]
        ING["ingest"] --> ASC["associate"] --> GEO["geocode"] --> UNC["uncertainty"]
    end
    T[("build/normalized_tracks.json")]
    PUB["publish"]
    OA["OAuth server<br/>port 8085"]
    SP["mock Service Provider<br/>port 8081"]
    DSS["InterUSS DSS"]
    API["dashboard_api<br/>FastAPI, port 8000"]
    FE["frontend<br/>React and Leaflet, port 5173"]
    L --> ING
    R --> ING
    S --> ING
    UNC --> T
    G --> T
    T --> PUB
    PUB --> OA
    PUB --> SP
    SP --> DSS
    T --> API
    API --> FE
    API --> OA
    API --> SP
```

Geocoded input is already latitude and longitude, so it skips `associate`, `geocode`, and `uncertainty` and goes straight to the track file. A live run does not import Sionna. `tools/sionna_scene_run.py --stream` writes one local-format JSON object per line as soon as that frame is traced, and the pipeline reads those lines with `--stream`. `--replay` plays a saved detection file at the spacing stored in it. The map reads the track file by default. When it is set to InterUSS, the dashboard gets a token and reads flights from the mock Service Provider on port 8081. That address is known in advance. Finding the Service Provider through the DSS is still not built.

## 2. Design names and code

The design documents and slides use the names in the left column.

| Design name | Code | Folder or file |
|---|---|---|
| Sensing intake | Readers for each input shape and the source metadata reader | `middleware/ingest/` (`synthetic.py` for local and geocoded files, `sionna.py` for radar) |
| Track builder | Tracker, coordinate conversion, uncertainty, run in order by the pipeline | `middleware/associate/tracker.py`, `middleware/geocode/wgs84.py`, `middleware/uncertainty/estimate.py`, `middleware/pipeline.py` |
| USS publisher | Track file writer and the InterUSS injection | `middleware/publish/mock_uss.py` |
| Dashboard API | Serves the track file, or flights read back from the mock Service Provider | `dashboard_api/` |
| Frontend | The map | `frontend/` |
| Radar input tool | Runs HermesPy and writes a radar input file | `tools/radar_intake.py` |
| Sionna scene tool | Flies the campus scene and writes local frames, or one frame per line | `tools/sionna_scene_run.py` |

`middleware/publish/interuss_adapter.py` and `interuss_demo.py` are an earlier prototype payload. `--publish` does not use them.

## 3. What each module does

Each has one job.

| Module | Job | Reads | Gives back |
|---|---|---|---|
| `ingest/synthetic.py` | Read local or geocoded files, build `SourceMeta` (with the optional `AntennaArray`), skip invalid readings | Input file | `DetectionFrame` list or `TrackPoint` list |
| `ingest/sionna.py` | Read radar range and power, place each reading on the map | Radar file | `DetectionFrame` list |
| `associate/tracker.py` | Give detections track ids, estimate speed | Detections of one frame | `(track_id, Detection)` pairs |
| `geocode/wgs84.py` | East, north, up metres to latitude, longitude, altitude | Position and scene origin | `GeoPoint` |
| `uncertainty/estimate.py` | Estimate uncertainty from power, compute range resolution from bandwidth | Power or bandwidth | Metres |
| `pipeline.py` | Run the steps in order, build `TrackPoint`s, write the file, optionally publish. `--stream` and `--replay` do this one frame at a time and keep the tracker | Command line arguments, a file, or JSON lines | Track file |
| `publish/mock_uss.py` | Write the track file, build and send the injection | `TrackPoint` list | Track file, sandbox reply |
| `dashboard_api/` | Group tracks and serve them. The file reader uses the track file. The InterUSS reader calls the mock Service Provider | Track file, or the flights reply | JSON for the frontend |
| `frontend/` | Draw positions, paths, and uncertainty, play back by time | Dashboard API | The map |

## 4. A pipeline run

```mermaid
sequenceDiagram
    actor Op as Operator
    participant PL as pipeline.py
    participant IN as ingest
    participant TR as associate tracker
    participant GE as geocode
    participant UN as uncertainty
    participant WR as publish write_track_points
    Op->>PL: python -m middleware.pipeline input with format and origin
    PL->>IN: loader(input_path, issues)
    loop each reading
        alt valid reading
            IN->>IN: build Detection with source_meta
        else invalid reading
            IN->>IN: skip_reading logs it and adds it to issues
        end
    end
    IN-->>PL: frames
    loop each frame
        PL->>TR: update(frame.detections)
        TR-->>PL: track_id and detection pairs
        PL->>GE: local_to_wgs84(position_m, origin)
        GE-->>PL: GeoPoint
        alt detection already has uncertainty_m
            Note over PL: keep it (radar range resolution)
        else no uncertainty yet
            PL->>UN: estimate_uncertainty_m(power)
            UN-->>PL: metres
        end
    end
    PL->>WR: write_track_points(points, output)
```

`--stream` and `--replay` use the same tracker, geocoder, and uncertainty step. The difference is when a frame is handled. `--stream` reads one JSON document per line and handles that line as soon as it arrives. `--replay` reads a finished local or radar file and waits out the gap between its timestamps. The tracker is created once, so a later frame keeps the ids from earlier frames. The track file is rewritten after each frame and keeps the sensing timestamps.

```mermaid
sequenceDiagram
    participant SC as "sionna_scene_run --stream"
    participant PL as "pipeline --stream"
    participant TR as associate tracker
    participant PU as LivePublisher
    participant SP as mock Service Provider
    SC->>PL: one local JSON object, stdout, flushed
    PL->>TR: update this frame only
    TR-->>PL: track ids carried over from earlier frames
    PL->>PL: rewrite the track file, sensing timestamps unchanged
    PL->>PU: publish_frame(the new points)
    PU->>SP: PUT this frame, stamped about 5 s ahead
    Note over PU,SP: Frames still more than 2 s ahead stay in one injection. The previous injection is deleted.
    Note over PU,SP: A frame about to become current is left in place until the 60 s display window ends, then deleted.
```

## 5. Publishing to InterUSS

```mermaid
sequenceDiagram
    participant PL as pipeline.py
    participant PU as publish mock_uss
    participant OA as OAuth server port 8085
    participant SP as mock Service Provider port 8081
    participant DSS as InterUSS DSS
    PL->>PU: publish_tracks(points, test_id, lead_s, include_metadata)
    PU->>PU: shift_to_future(points, lead_s)
    PU->>PU: build_injection_body(points)
    Note right of PU: one flight per track, one extra point if the flight has no area, accuracy class from uncertainty
    PU->>OA: GET /token with scope rid.inject_test_data
    OA-->>PU: access_token
    PU->>SP: PUT /ridsp/injection/tests/test_id with Bearer token
    SP->>DSS: registers the ISA (inside the sandbox)
    SP-->>PU: injected_flights
    PU-->>PL: reply
```

A file publish is one PUT. `--lead-seconds` (default 120) moves the first sample that far ahead, and every later sample keeps its original spacing. `--stream --publish` and `--replay --publish` do not use that lead. Each new frame is stamped `--live-lead-seconds` ahead (default 5). Frames whose samples are still more than 2 seconds ahead are sent again as one injection, and the injection they replace is deleted. A sample closer than that is left where it is, because replacing it would ask the DSS to start in the past. The map draws those finished injections for 60 seconds, which is as long as the flights query returns them. Each live injection id is `{test_id}-{frame}`, for example `live-1a2b3c4d-0002`. The PUT reply's `version` is what a later DELETE uses.

## 6. Showing tracks on the map

```mermaid
sequenceDiagram
    participant FE as frontend in the browser
    participant API as dashboard_api
    participant FS as file_source
    participant IU as interuss_source
    participant F as normalized_tracks.json
    participant OA as OAuth server port 8085
    participant SP as mock Service Provider port 8081
    loop every 5 seconds
        FE->>API: GET /api/status
        API-->>FE: ok, server_time, tracks_file_found
    end
    FE->>API: GET /api/tracks?source=file or interuss
    alt source is file
        API->>FS: load_tracks_file(tracks_path, origin_path)
        FS->>F: read
        F-->>FS: points
        FS-->>API: origin, tracks, skipped_points
        alt track file is missing
            API-->>FE: 404
        else file has no points list
            API-->>FE: 422
        else file is good
            API-->>FE: 200 with source file
        end
    else source is interuss
        API->>OA: GET /token with scope rid.display_provider
        OA-->>API: access_token
        API->>SP: GET /mock/ridsp/v2/uss/flights for the campus view
        SP-->>API: flights from the last 60 seconds
        API-->>FE: 200 with source interuss
    end
    loop each second of playback
        FE->>FE: draw positions, paths, and uncertainty circles for the current time
    end
```

The Vite dev server forwards requests that start with `/api` to port 8000. While InterUSS is selected, the map repeats the tracks request every second. The status check stays at every 5 seconds. The Service Provider only includes positions from the last 60 seconds. A file publish places the first sample about 120 seconds ahead, and a live publish places each new frame about 5 seconds ahead, so the InterUSS view stays empty until those times are current. Several injections can carry the same flight id. The dashboard merges them into one track.

## 7. How many aircraft

`tests/test_track_capacity.py` runs the pipeline and publishes to the local sandbox. The scene is 11 one-second frames. Aircraft start on a 160 m grid. Each has its own heading, in steps of 40 degrees, a speed from 3 to 6 m/s, its own altitude, and its own detection power. The paths stay outside the 25 m association gate. With 10 aircraft the closest approach is about 118 m. With 30 it is about 79 m.

The tracker default is `--max-tracks 3`. Ten aircraft go in, three tracks are kept, and those three are the flights the sandbox stores. With the cap raised, 10 of 10 and 30 of 30 are stored, and each stored position matches that aircraft. A 10-aircraft copy of this scene was written to `build/normalized_tracks.json` for the File view. That file is not committed. The InterUSS view still shows only the last 60 seconds of a publish.

A separate timing run used an earlier 5-second scene in which every aircraft flew north. It sent one injection five times. Building 30 tracks took about 17 ms. The sandbox PUT took about 1.9 s, with the five tries between 1.1 s and 2.6 s. Ten tracks took about 0.8 s. Three took about 0.5 s. That wait is this laptop's mock Service Provider and local DSS accepting the whole injection. It is not the pipeline's processing limit, and it is not a measurement of a real InterUSS publish. The pipeline limit to measure next is how many separated aircraft `process_local_detections` can turn into stable tracks inside one second.

## 8. Data types

```mermaid
classDiagram
    class DetectionFrame {
        +str time
        +list detections
    }
    class Detection {
        +datetime time
        +tuple position_m
        +tuple velocity_mps
        +float power
        +str sensor_id
        +float uncertainty_m
        +float radial_speed_mps
    }
    class AntennaArray {
        +str layout
        +int num_elements
        +tuple tx_elements
        +tuple rx_elements
        +str polarization
        +tuple element_positions_m
    }
    class SourceMeta {
        +str sensor_id
        +str sensor_type
        +str signal_type
        +float carrier_frequency_hz
        +float bandwidth_hz
        +float range_resolution_m
        +tuple sensor_position_m
        +bool sensor_position_assumed
        +AntennaArray antenna_array
        +describe() str
    }
    class GeoPoint {
        +float lat
        +float lng
        +float alt_m
    }
    class TrackPoint {
        +str track_id
        +datetime time
        +float speed_mps
        +float heading_deg
        +float vertical_speed_mps
        +float uncertainty_m
        +str source
        +to_dict() dict
    }
    class NearestNeighborTracker {
        +int max_tracks
        +float gate_m
        +float smoothing
        +update(detections) list
    }
    DetectionFrame --> Detection : holds many
    Detection --> SourceMeta : optional
    SourceMeta --> GeoPoint : sensor_position_wgs84, optional
    SourceMeta --> AntennaArray : optional
    TrackPoint --> GeoPoint : position
    TrackPoint --> SourceMeta : optional
    NearestNeighborTracker ..> Detection : reads
```

## 9. Not built yet

- The frontend finding the Service Provider through the DSS. The map can read flights from the known mock Service Provider URL. It does not discover that URL.
- A real DSS client. The sandbox injection route is the publish path, and the sandbox flights route is the read-back.
- Direction from a single radar. Each range is placed straight north.
- Using Doppler speed beyond the first prediction. A new track predicts its second point with the Doppler speed. After that, speed comes from position changes.

## 10. Which file to update

| You changed | Update |
|---|---|
| A field in an input file or the track file | `INTERFACES.md` (the section for that file), and the data types diagram above |
| An HTTP call or the API response | `INTERFACES.md` (sections 4 and 5), and the matching sequence diagram |
| Who calls whom, or the order of steps | The matching sequence diagram, and the table in section 3 |
| A new module, folder, or top-level file | The table in section 3, the system diagram, and the README layout |
| A feature that is now built | Remove it from section 9, and draw its line solid in section 1 |
