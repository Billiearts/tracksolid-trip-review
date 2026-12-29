"""
report_analysis.py — Tracksolid Pro trip/stop/yard/event analysis.

This module talks to the Tracksolid API (via jimi.py) and turns raw alarms,
track points, and parking events into plain Python dicts:

  * find_trips(imei, begin, end)              -> list[trip dict]
  * summarise_stops(track, parking, ...)      -> stops dict
  * summarise_events(alarms)                  -> events dict
  * summarise_yard(alarms, trip_start)        -> yard dict | None
  * build_history(imei, reference, ...)       -> history dict | None

Nothing here imports openpyxl or touches Excel. Keeping the analysis layer
pure means it can be reused from a CLI, a background worker, or a test
harness without dragging in presentation concerns.

Stop detection merges two sources:
  - Track points (jimi.device.track.list) — catches stops the parking API
    misses, e.g. deep-sleep overnight stops reported with a single sample.
  - Parking events (jimi.open.platform.report.parking) — accurate boundaries
    and an address when it fires.

Both sources filter their own stops at >= MIN_STOP_SECONDS before merging.
Track detection uses raw run durations only (no extension), which prevents
the historical over-extension bug where a 3-4 minute stop was inflated past
the 5-minute threshold.

History parallelism — since Nov 2026:
  The Tracksolid track endpoint caps a single request at 7 days
  ('Time span over specified range' above that). The parking endpoint has
  no such cap. History is therefore built as:

    1. ONE fetch_parking() call across the whole history window (~3 months).
       Parking rows are then filtered per trip.

    2. fetch_track_chunked() — the history window is sliced into 7-day
       chunks, each chunk is fetched once per truck, and per-trip track
       arrays are assembled by filtering the cached chunk points.

    3. Any individual trip >7 days long is split into 7-day sub-windows
       and merged (handles the rare unclosed-fence trip that spans weeks).

  The chunk cache is per-(imei, chunk_start) so the cost per truck is
  ~ceil(window_days / 7) calls, not ~N_trips calls. For a 3-month window
  that's ~13 calls per truck instead of ~67, with 100% accuracy.

Event coordinates:
  Tracksolid alarms carry `lat` and `lng` alongside `alertTime`. We pass
  them through to summarise_events() so every event row on the preview
  page can link to a map. Parking rows already have lat/lng from
  _normalise_parking_row(); we surface them on stop intervals too.

Alert matching (Nov 2026):
  The `alertTypeId` values returned by `jimi.device.alarm.list` differ from
  the numeric ids documented in older Tracksolid docs. On this account the
  platform sends strings like `suddenAcceleration`, `suddenDeceleration`,
  `sharpTurnLeft`, `sharpTurnRight`, `overSpeed`. Device firmware also varies
  the human-readable `alarmTypeName` ("Sudden Acceleration Alert" vs
  "Harsh Acceleration" vs "Sudden Acceleration Alarm"). We therefore match
  on BOTH the id and a set of English-name substrings, plus the legacy
  numeric ids for older firmware, so a report never silently loses events.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from jimi import (
    api_call, fetch_alarms, fetch_alarms_chunked,
    fetch_parking, parallel_call, RateLimitExceeded,
)


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GBC_GEOIDS = frozenset({
    "791a3bb604ef41cfa302e5dc8f2c356c",   # TRIP TIME GBC
    "6c5a0541387f4fa0af8cd7d334efa857",   # GBC TRIP TIME
})
GBC_FENCE_NAME_FALLBACKS = ("TRIP TIME GBC", "GBC TRIP TIME")

SPEED_LIMIT_KPH = 75.0
# Town overspeed fences (the new OVERSPEED geo-fences) are set to a
# 50 km/h limit — separate from the general 75 limit. The
# `fenceOverspeed` alarm type fires when the truck exceeds the
# fence's own limit (50), and its `speed` field is the actual speed.
TOWN_SPEED_LIMIT_KPH = 50.0

MIN_STOP_SECONDS     = 300
MIN_REST_SECONDS     = 7200
STATIONARY_SPEED_KPH = 1.5

FMT = "%Y-%m-%d %H:%M:%S"

YARD_BRACKET_NAMES = ("GBC EXIT", "GBC EXITED")

YARD_STATIONS = (
    ("maintenance", "MAINTENANCE TIME"),
    ("waybill",     "WAYBILL TIME"),
    ("fueling",     "FUELING TIME"),
    ("loading",     "LOADING TIME"),
    ("weighing",    "WEIGHING TIME"),
    ("waiting",     "WAITING TIME"),
)
_YARD_STATION_NAME_TO_KEY = {name: key for key, name in YARD_STATIONS}

YARD_WRAPPER_NAMES = frozenset({
    "FUEL AND WAYBILL",
    "LOADED AND PARKED",
    "HAULAGE TRUCKS EXIT",
    "GBC AWASO",
    "GBC AWASO 2",
})

YARD_LOOKBACK = timedelta(hours=48)
YARD_TRIP_TOLERANCE = timedelta(minutes=5)

_TRACK_CHUNK_DAYS = 7
_HISTORY_WORKERS = 4


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def utc_str(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(FMT)


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, FMT).replace(tzinfo=timezone.utc)


def _to_float(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _to_float_or_none(x) -> float | None:
    if x is None:
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _speed_of(p: dict) -> float:
    for key in ("gpsSpeed", "speed"):
        v = p.get(key)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return 0.0


def _is_stationary_point(p: dict) -> bool:
    ignition_off = (p.get("ignition") or "").upper() == "OFF"
    slow = _speed_of(p) < STATIONARY_SPEED_KPH
    return ignition_off and slow


def history_window(reference: datetime) -> tuple[datetime, datetime]:
    first_of_this_month = reference.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    end = reference
    y, m = first_of_this_month.year, first_of_this_month.month - 3
    while m <= 0:
        m += 12
        y -= 1
    calendar_begin = first_of_this_month.replace(year=y, month=m)
    retention_floor = reference - timedelta(days=89)
    begin = max(calendar_begin, retention_floor)
    return begin, end


# ---------------------------------------------------------------------------
# Alarm helpers
# ---------------------------------------------------------------------------

_FENCE_NAME_RE = re.compile(r"\(([^()]*)\)\s*$")


def _alarm_fence_name(alarm: dict) -> str:
    name = alarm.get("alarmTypeName") or ""
    m = _FENCE_NAME_RE.search(name)
    return m.group(1).strip() if m else ""


def _alarm_boundary_event(alarm: dict) -> str | None:
    eid = (alarm.get("alertTypeId") or "").strip().lower()
    return eid if eid in ("in", "out") else None


def _alarm_time(alarm: dict) -> datetime | None:
    ts = alarm.get("alertTime")
    if not ts:
        return None
    try:
        return parse_utc(ts)
    except ValueError:
        return None


def _alarm_coords(alarm: dict) -> tuple[float | None, float | None]:
    lat = _to_float_or_none(alarm.get("lat"))
    lng = _to_float_or_none(alarm.get("lng"))
    if lng is None:
        lng = _to_float_or_none(alarm.get("lon"))

    if lat is None or lng is None:
        return None, None
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        return None, None
    if abs(lat) < 1e-9 and abs(lng) < 1e-9:
        return None, None
    return lat, lng


# ---------------------------------------------------------------------------
# Trip detection
# ---------------------------------------------------------------------------

def _is_gbc_alarm(alarm: dict) -> bool:
    geoid = (alarm.get("geoid") or "").strip()
    if geoid in GBC_GEOIDS:
        return True
    name = alarm.get("alarmTypeName") or ""
    return any(fb in name for fb in GBC_FENCE_NAME_FALLBACKS)


def _gbc_alarms_in_window(alarms: list[dict],
                          begin: datetime, end: datetime) -> list[dict]:
    gbc: list[dict] = []
    for a in alarms:
        if not _is_gbc_alarm(a):
            continue
        t = _alarm_time(a)
        if t is None or t < begin or t > end:
            continue
        gbc.append(a)
    gbc.sort(key=lambda a: a.get("alertTime") or "")
    return gbc


def _trips_from_gbc_alarms(gbc: list[dict]) -> list[dict]:
    trips: list[dict] = []
    open_start: datetime | None = None
    for a in gbc:
        event = _alarm_boundary_event(a)
        if event is None:
            continue
        t = _alarm_time(a)
        if t is None:
            continue
        if event == "in":
            if open_start is not None:
                log.warning("unclosed trip starting %s; restarting", open_start)
            open_start = t
        elif event == "out":
            if open_start is None:
                continue
            if t <= open_start:
                open_start = None
                continue
            trips.append({
                "start": open_start, "end": t,
                "duration_s": (t - open_start).total_seconds(),
            })
            open_start = None
    return trips


def find_trips(imei: str, begin: datetime, end: datetime) -> list[dict]:
    alarms = fetch_alarms_chunked(imei, begin, end)
    gbc = _gbc_alarms_in_window(alarms, begin, end)
    return _trips_from_gbc_alarms(gbc)


# ---------------------------------------------------------------------------
# Track fetch — 7-day chunk cache
# ---------------------------------------------------------------------------

_track_cache: dict = {}
_track_cache_lock = threading.Lock()
_TRACK_CACHE_TTL = 900
_TRACK_CACHE_MAX = 100   # was 500 — a full track for one trip is smaller
                          # than a 7-day chunk, but 500 is still a lot

_track_chunk_cache: dict = {}
_track_chunk_cache_lock = threading.Lock()
# Was 3600 s / 500 entries. 500 entries × a few MB each = too much
# memory for a small Render instance; a track chunk for a busy 7-day
# window can be 5-20 MB, and bulk exports warm dozens of chunks. Cut
# the TTL to 10 minutes (a chunk's useful life is within a single
# search session) and cap at 50 entries — 50 × 10 MB ≈ 500 MB worst
# case, and typically much less.
_TRACK_CHUNK_CACHE_TTL = 600
_TRACK_CHUNK_CACHE_MAX = 50


def _track_cache_get(key):
    with _track_cache_lock:
        entry = _track_cache.get(key)
        if entry is None:
            return None
        expires_at, points = entry
        if time.time() > expires_at:
            _track_cache.pop(key, None)
            return None
        return points


def _track_cache_put(key, points):
    with _track_cache_lock:
        _track_cache[key] = (time.time() + _TRACK_CACHE_TTL, points)
        # LRU by insertion order, same pattern as _track_chunk_cache.
        while len(_track_cache) > _TRACK_CACHE_MAX:
            oldest = next(iter(_track_cache))
            _track_cache.pop(oldest, None)


def _chunk_cache_get(key):
    with _track_chunk_cache_lock:
        entry = _track_chunk_cache.get(key)
        if entry is None:
            return None
        expires_at, points = entry
        if time.time() > expires_at:
            _track_chunk_cache.pop(key, None)
            return None
        return points


def _chunk_cache_put(key, points):
    with _track_chunk_cache_lock:
        _track_chunk_cache[key] = (
            time.time() + _TRACK_CHUNK_CACHE_TTL, points,
        )
        while len(_track_chunk_cache) > _TRACK_CHUNK_CACHE_MAX:
            oldest = next(iter(_track_chunk_cache))
            _track_chunk_cache.pop(oldest, None)


def _chunk_start_of(dt: datetime) -> datetime:
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    days_since_epoch = (day_start - datetime(1970, 1, 1, tzinfo=timezone.utc)).days
    bucket_index = days_since_epoch // _TRACK_CHUNK_DAYS
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
        days=bucket_index * _TRACK_CHUNK_DAYS
    )


def _fetch_track_chunk(imei: str, chunk_start: datetime) -> list[dict]:
    chunk_end = chunk_start + timedelta(days=_TRACK_CHUNK_DAYS) - timedelta(seconds=1)
    key = (imei, utc_str(chunk_start))
    cached = _chunk_cache_get(key)
    if cached is not None:
        return cached

    response = api_call("jimi.device.track.list", {
        "imei":       imei,
        "begin_time": utc_str(chunk_start),
        "end_time":   utc_str(chunk_end),
    })
    result = response.get("result") or response.get("data") or []
    if isinstance(result, dict):
        result = result.get("list", [])
    points = result or []
    _chunk_cache_put(key, points)
    return points


def fetch_track(imei: str, begin: datetime, end: datetime) -> list[dict]:
    key = (imei, utc_str(begin), utc_str(end))
    cached = _track_cache_get(key)
    if cached is not None:
        return cached

    if (end - begin) <= timedelta(days=_TRACK_CHUNK_DAYS):
        response = api_call("jimi.device.track.list", {
            "imei":       imei,
            "begin_time": utc_str(begin),
            "end_time":   utc_str(end),
        })
        result = response.get("result") or response.get("data") or []
        if isinstance(result, dict):
            result = result.get("list", [])
        points = result or []
        _track_cache_put(key, points)
        return points

    log.info(
        "fetch_track: %.1f-day window exceeds 7-day cap; chunking",
        (end - begin).total_seconds() / 86400,
    )
    all_points: list[dict] = []
    cursor = begin
    while cursor < end:
        chunk_start = _chunk_start_of(cursor)
        points = _fetch_track_chunk(imei, chunk_start)
        for p in points:
            ts = p.get("gpsTime")
            if not ts:
                continue
            try:
                t = parse_utc(ts)
            except ValueError:
                continue
            if cursor <= t < min(end, chunk_start + timedelta(days=_TRACK_CHUNK_DAYS)):
                all_points.append(p)
        cursor = chunk_start + timedelta(days=_TRACK_CHUNK_DAYS)

    all_points.sort(key=lambda p: p.get("gpsTime") or "")
    _track_cache_put(key, all_points)
    return all_points


# ---------------------------------------------------------------------------
# Stops
# ---------------------------------------------------------------------------

def _track_stop_intervals(track: list[dict],
                          trip_start: datetime | None,
                          trip_end: datetime | None,
                          debug: bool = False) -> list[dict]:
    if not track:
        return []

    points: list[tuple[datetime, bool, float | None, float | None]] = []
    for p in track:
        ts = p.get("gpsTime")
        if not ts:
            continue
        try:
            dt = parse_utc(ts)
        except ValueError:
            continue
        lat = _to_float_or_none(p.get("lat"))
        lng = _to_float_or_none(p.get("lng"))
        if lng is None:
            lng = _to_float_or_none(p.get("lon"))
        points.append((dt, _is_stationary_point(p), lat, lng))
    points.sort(key=lambda x: x[0])

    if trip_start:
        points = [p for p in points if p[0] >= trip_start]
    if trip_end:
        points = [p for p in points if p[0] <= trip_end]
    if not points:
        return []

    raw_runs: list[tuple[int, int]] = []
    i = 0
    while i < len(points):
        if points[i][1]:
            j = i
            while j + 1 < len(points) and points[j + 1][1]:
                j += 1
            raw_runs.append((i, j))
            i = j + 1
        else:
            i += 1

    intervals: list[dict] = []
    for i0, j0 in raw_runs:
        start = points[i0][0]
        end = points[j0][0]
        dur = (end - start).total_seconds()
        if dur < MIN_STOP_SECONDS:
            continue
        lat, lng = points[i0][2], points[i0][3]
        intervals.append({
            "start": start, "end": end, "seconds": dur, "address": "",
            "lat": lat, "lng": lng,
        })
    return intervals


def _parking_stop_intervals(parking_events: list[dict],
                            trip_start: datetime | None,
                            trip_end: datetime | None) -> list[dict]:
    out: list[dict] = []
    for e in parking_events:
        s = e.get("start")
        en = e.get("end")
        if s is None or en is None:
            continue
        if trip_start and s < trip_start:
            continue
        if trip_end and s > trip_end:
            continue
        dur = e.get("seconds", 0)
        if dur < MIN_STOP_SECONDS:
            continue
        out.append({
            "start": s, "end": en, "seconds": dur,
            "address": e.get("address", "") or "",
            "lat": e.get("lat"),
            "lng": e.get("lng"),
        })
    return out


def _merge_stop_intervals(parking_intervals: list[dict],
                          track_intervals: list[dict]) -> list[dict]:
    def overlaps(a_start, a_end, b_start, b_end):
        return a_start < b_end and a_end > b_start

    out = list(parking_intervals)
    for t in track_intervals:
        if any(overlaps(t["start"], t["end"], p["start"], p["end"])
               for p in parking_intervals):
            continue
        out.append(t)

    # The parking API can return overlapping rows (it does on some
    # firmware when a stop spans a geofence boundary). Keep the
    # longest of each overlapping pair, since the extra row is
    # usually a fragment of the same real stop.
    out.sort(key=lambda x: (x["start"], -x["seconds"]))
    merged: list[dict] = []
    for it in out:
        if merged and it["start"] < merged[-1]["end"]:
            last = merged[-1]
            if it["seconds"] > last["seconds"]:
                merged[-1] = it
            # else: drop this fragment
            continue
        merged.append(it)
    merged.sort(key=lambda x: x["start"])
    return merged


def summarise_stops(track: list[dict],
                    parking_events: list[dict],
                    trip_start: datetime | None = None,
                    trip_end: datetime | None = None,
                    debug: bool = False) -> dict:
    track_intervals = _track_stop_intervals(
        track, trip_start, trip_end, debug=debug)
    parking_intervals = _parking_stop_intervals(
        parking_events, trip_start, trip_end)

    merged = _merge_stop_intervals(parking_intervals, track_intervals)
    merged = [x for x in merged if x["seconds"] >= MIN_STOP_SECONDS]
    merged.sort(key=lambda x: x["start"])

    durations = [x["seconds"] for x in merged]
    rest_intervals = [x for x in merged if x["seconds"] >= MIN_REST_SECONDS]
    rest_durations = [x["seconds"] for x in rest_intervals]

    return {
        "count":                 len(merged),
        "total_seconds":         sum(durations),
        "longest_seconds":       max(durations) if durations else 0,
        "durations":             list(durations),
        "intervals":             merged,
        "rest_break_count":      len(rest_intervals),
        "rest_break_seconds":    sum(rest_durations),
        "rest_break_longest_s":  max(rest_durations) if rest_durations else 0,
        "rest_durations":        list(rest_durations),
        "rest_intervals":        rest_intervals,
    }


def _empty_stops() -> dict:
    return {
        "count": 0, "total_seconds": 0, "longest_seconds": 0,
        "durations": [], "intervals": [],
        "rest_break_count": 0, "rest_break_seconds": 0,
        "rest_break_longest_s": 0,
        "rest_durations": [], "rest_intervals": [],
    }


# ---------------------------------------------------------------------------
# Yard operations
# ---------------------------------------------------------------------------

def _pair_boundaries(events: list[tuple[datetime, str]]) -> list[tuple[datetime, datetime]]:
    events = sorted(events, key=lambda x: x[0])
    intervals: list[tuple[datetime, datetime]] = []
    open_start: datetime | None = None
    for t, ev in events:
        if ev == "in":
            if open_start is not None:
                log.debug("discarding unpaired 'in' at %s", open_start)
            open_start = t
        else:
            if open_start is not None:
                if t > open_start:
                    intervals.append((open_start, t))
                open_start = None
    return intervals


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    intervals = sorted(intervals, key=lambda x: x[0])
    merged: list[list[datetime]] = [list(intervals[0])]
    for start, end in intervals[1:]:
        last = merged[-1]
        if start <= last[1]:
            if end > last[1]:
                last[1] = end
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _prep_yard(alarms: list[dict]):
    brackets: list[tuple[datetime, str]] = []
    trip_events: list[tuple[datetime, str]] = []
    stations: dict[str, list[tuple[datetime, str]]] = {k: [] for k, _ in YARD_STATIONS}
    for a in alarms:
        ev = _alarm_boundary_event(a)
        if ev is None:
            continue
        t = _alarm_time(a)
        if t is None:
            continue
        geoid = (a.get("geoid") or "").strip()
        fence = _alarm_fence_name(a)
        if geoid in GBC_GEOIDS:
            trip_events.append((t, ev))
            continue
        if fence in YARD_BRACKET_NAMES:
            brackets.append((t, ev))
            continue
        if fence in _YARD_STATION_NAME_TO_KEY:
            stations[_YARD_STATION_NAME_TO_KEY[fence]].append((t, ev))
    return brackets, stations, trip_events


def _bracket_intervals(brackets: list[tuple[datetime, str]],
                       trip_events: list[tuple[datetime, str]]) -> list[tuple[datetime, datetime]]:
    trip_events_sorted = sorted(trip_events, key=lambda x: x[0])
    out_events = [t for t, ev in trip_events_sorted if ev == "out"]
    in_events = [t for t, ev in trip_events_sorted if ev == "in"]

    primary: list[tuple[datetime, datetime]] = []
    for out_t in out_events:
        next_in = next((t for t in in_events if t > out_t), None)
        if next_in is None:
            continue
        primary.append((out_t, next_in))

    secondary = _pair_boundaries(brackets)
    combined = primary + secondary
    return _merge_intervals(combined)


def _yard_visit_intervals(prep) -> list[dict]:
    brackets, stations, trip_events = prep
    intervals = _bracket_intervals(brackets, trip_events)
    return [{"start": s, "end": e} for s, e in intervals]


def summarise_yard_from_prep(prep, trip_start: datetime | None) -> dict | None:
    brackets, stations, trip_events = prep
    visits = _yard_visit_intervals(prep)
    if not visits:
        return None

    if trip_start is None:
        chosen = visits[-1]
    else:
        cutoff = trip_start + YARD_TRIP_TOLERANCE
        eligible = [v for v in visits if v["end"] <= cutoff]
        if not eligible:
            return None
        chosen = eligible[-1]

    vs, ve = chosen["start"], chosen["end"]
    visit_seconds = (ve - vs).total_seconds()

    operations: dict[str, dict] = {}
    for key, _ in YARD_STATIONS:
        paired = _pair_boundaries(stations[key])
        sane: list[tuple[datetime, datetime]] = []
        for s, e in paired:
            if (e - s).total_seconds() > visit_seconds:
                log.warning(
                    "dropping bogus %s interval %s → %s (%.0fs > visit %.0fs)",
                    key, s, e, (e - s).total_seconds(), visit_seconds,
                )
                continue
            sane.append((s, e))

        clipped = _merge_intervals([
            (max(s, vs), min(e, ve))
            for s, e in sane if s < ve and e > vs
        ])
        durations = [(e - s).total_seconds() for s, e in clipped]
        operations[key] = {
            "total_seconds":   sum(durations),
            "count":           len(clipped),
            "longest_seconds": max(durations) if durations else 0.0,
        }

    return {
        "visit":         {"start": vs, "end": ve},
        "total_seconds": visit_seconds,
        "operations":    operations,
    }


def summarise_yard(alarms: list[dict], trip_start: datetime | None) -> dict | None:
    return summarise_yard_from_prep(_prep_yard(alarms), trip_start)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

_BRAKE_IDS = frozenset({"48", "suddendeceleration", "suddenbraking",
                        "harshbraking", "hardbraking"})
_ACCEL_IDS = frozenset({"41", "45", "suddenacceleration",
                        "harshacceleration", "hardacceleration"})
_CORNER_IDS = frozenset({"43", "sharpturnleft", "sharpturnright",
                         "sharpcornering", "harshcornering",
                         "hardcornering", "sharpturn"})
_OVERSPEED_IDS = frozenset({"overspeed", "overspeeding"})


def _classify_alarm(alert_type_id: str, alarm_name: str) -> str | None:
    a = (alert_type_id or "").strip().lower()
    n = (alarm_name or "").lower()

    if a in _OVERSPEED_IDS or "overspeed" in n or "over speed" in n:
        return "speeding"

    if a in _BRAKE_IDS or "deceleration" in n \
            or "harsh brak" in n or "hard brak" in n \
            or "sudden brak" in n:
        return "hard_braking"

    if a in _ACCEL_IDS or "acceleration" in n \
            or "harsh accel" in n or "hard accel" in n:
        return "hard_acceleration"

    if a in _CORNER_IDS or "sharp turn" in n or "cornering" in n \
            or "harsh turn" in n or "hard corner" in n:
        return "hard_cornering"

    return None


def summarise_events(alarms: list[dict]) -> dict:
    counts = {
        "hard_braking":      0,
        "hard_acceleration": 0,
        "hard_cornering":    0,
        "speeding_10":       0,
        "speeding_20":       0,
        "speeding_over_20":  0,
    }
    max_speed = {k: 0.0 for k in counts}
    event_list: list[dict] = []

    def _emit(kind: str, label: str, alarm: dict, speed: float):
        lat, lng = _alarm_coords(alarm)
        event_list.append({
            "time":  alarm.get("alertTime"),
            "type":  label,
            "kind":  kind,
            "speed": speed,
            "lat":   lat,
            "lng":   lng,
        })

    for a in alarms:
        kind = _classify_alarm(
            a.get("alertTypeId") or "",
            a.get("alarmTypeName") or "",
        )
        if kind is None:
            continue

        speed = _to_float(a.get("speed"))

        if kind == "speeding":
            over = speed - SPEED_LIMIT_KPH
            if over <= 0:
                continue
            bucket = ("speeding_10" if over < 10 else
                      "speeding_20" if over < 20 else
                      "speeding_over_20")
            counts[bucket] += 1
            max_speed[bucket] = max(max_speed[bucket], speed)
            label = {
                "speeding_10":      "Speeding <10 kph over",
                "speeding_20":      "Speeding <20 kph over",
                "speeding_over_20": "Speeding >20 kph over",
            }[bucket]
            _emit(bucket, label, a, speed)
            continue

        counts[kind] += 1
        max_speed[kind] = max(max_speed[kind], speed)
        label = {
            "hard_braking":      "Hard braking",
            "hard_acceleration": "Hard acceleration",
            "hard_cornering":    "Hard cornering",
        }[kind]
        _emit(kind, label, a, speed)

    event_list.sort(key=lambda e: e.get("time") or "")

    return {
        "counts":    counts,
        "max_speed": max_speed,
        "events":    event_list,
    }


# ---------------------------------------------------------------------------
# Town overspeed (the new OVERSPEED geo-fences)
# ---------------------------------------------------------------------------

def _town_of_fence(fence_name: str) -> str:
    """'AWASO OVERSPEED' -> 'AWASO'.
       'BOGOSO OVERSPEED 2' -> 'BOGOSO'.
       'APEMENYIM AGONA OVERSPEED' -> 'APEMENYIM AGONA'.

    Trailing digits and the trailing word OVERSPEED are stripped; the
    rest is the town name. Town names may contain spaces
    (APEMENYIM AGONA), so we only strip the trailing tokens.
    """
    if not fence_name:
        return ""
    parts = fence_name.strip().upper().split()
    while parts and parts[-1].isdigit():
        parts.pop()
    if parts and parts[-1] == "OVERSPEED":
        parts.pop()
    return " ".join(parts)


def build_geoid_to_fence_map(alarms: list[dict]) -> dict[str, str]:
    """Build a geoid -> fence-name map from the in/out fence alarms.

    The `fenceOverspeed` alarm carries only a `geoid`; the human name is
    recovered from the in/out fence alarms for the same geoid
    (`alarmTypeName` = 'Enter geo-fence(AWASO OVERSPEED)' /
    'Exit geo-fence(AWASO OVERSPEED)').

    Factored out so `build_history` / `build_driver_history` can hoist
    it once across the whole history window (and so per-trip calls can
    reuse it) instead of rebuilding it per trip.
    """
    geoid_to_fence: dict[str, str] = {}
    for a in alarms:
        aid = (a.get("alertTypeId") or "").strip().lower()
        if aid not in ("in", "out"):
            continue
        geoid = (a.get("geoid") or "").strip()
        if not geoid:
            continue
        name = _alarm_fence_name(a)
        if name and geoid not in geoid_to_fence:
            geoid_to_fence[geoid] = name
    return geoid_to_fence


def summarise_town_overspeed(alarms: list[dict], *,
                             geoid_to_fence: dict[str, str] | None = None
                             ) -> dict:
    """Town overspeed — `fenceOverspeed` alarms, grouped by town.

    The `fenceOverspeed` alarm carries only a `geoid` (no fence name
    in `alarmTypeName` — it's just 'Fence Overspeed alert'). The name
    is recovered from the in/out fence alarms for the same geoid,
    whose `alarmTypeName` is 'Enter geo-fence(AWASO OVERSPEED)' /
    'Exit geo-fence(AWASO OVERSPEED)'. That gives a geoid -> fence
    name -> town map.

    `geoid_to_fence` is optional: when omitted, the map is built from
    `alarms` (current-trip behaviour, unchanged). History callers can
    hoist the map across the whole window and pass it in so per-trip
    calls don't lose the label when a trip starts mid-fence.

    Speed is bucketed relative to TOWN_SPEED_LIMIT_KPH (50 km/h):
      town_10       — 50 < speed <= 60   (up to 10 over)
      town_20       — 60 < speed <= 70   (10 to 20 over)
      town_over_20  — speed > 70         (more than 20 over)

    Returns:
      {
        "limit_kph": 50.0,
        "counts":    {town_10, town_20, town_over_20},     # ints
        "max_speed": {town_10, town_20, town_over_20},     # floats
        "towns":     [{town, count, max_speed}, ...]       # sorted by count desc
        "events":    [{time, town, speed, lat, lng}, ...]  # sorted by time
        "total":     int,
      }
    """
    # 1. Resolve the geoid -> fence-name map. Build it from the alarms
    #    only when the caller didn't hoist one (current-trip call site).
    if geoid_to_fence is None:
        geoid_to_fence = build_geoid_to_fence_map(alarms)

    # 2. Walk the fenceOverspeed alarms, bucket by speed vs the 50
    #    limit, group by town.
    counts = {k: 0 for k in ("town_10", "town_20", "town_over_20")}
    max_speed = {k: 0.0 for k in counts}
    events: list[dict] = []
    by_town: dict[str, dict] = {}

    for a in alarms:
        if (a.get("alertTypeId") or "").strip().lower() != "fenceoverspeed":
            continue
        speed = _to_float(a.get("speed"))
        over = speed - TOWN_SPEED_LIMIT_KPH
        if over <= 0:
            continue

        bucket = ("town_10" if over <= 10 else
                  "town_20" if over <= 20 else
                  "town_over_20")
        counts[bucket] += 1
        max_speed[bucket] = max(max_speed[bucket], speed)

        geoid = (a.get("geoid") or "").strip()
        fence_name = geoid_to_fence.get(geoid, "")
        if fence_name:
            town = _town_of_fence(fence_name) or fence_name
        else:
            # No in/out alarm for this geoid in the window — fall
            # back to a short geoid prefix so the event is still
            # visible (rare: truck was already inside the fence at
            # window start).
            town = geoid[:8] if geoid else "?"

        t = by_town.setdefault(town, {
            "town": town, "count": 0, "max_speed": 0.0,
        })
        t["count"] += 1
        t["max_speed"] = max(t["max_speed"], speed)

        lat, lng = _alarm_coords(a)
        events.append({
            "time":  a.get("alertTime"),
            "type":  "Town overspeed",
            "kind":  bucket,
            "speed": speed,
            "town":  town,
            "lat":   lat,
            "lng":   lng,
        })

    events.sort(key=lambda e: e.get("time") or "")

    return {
        "limit_kph":   TOWN_SPEED_LIMIT_KPH,
        "counts":      counts,
        "max_speed":   max_speed,
        "towns":       sorted(by_town.values(),
                              key=lambda t: (-t["count"], t["town"])),
        "events":      events,
        "total":       len(events),
    }


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def _aggregate_yard(visits: list[dict]) -> dict | None:
    if not visits:
        return None

    totals = [v["total_seconds"] for v in visits]

    operations: dict[str, dict] = {}
    for key, _ in YARD_STATIONS:
        per_visit = [v["operations"][key]["total_seconds"] for v in visits]
        if not per_visit:
            operations[key] = {"avg_seconds": 0.0, "max_seconds": 0.0, "min_seconds": 0.0}
            continue
        operations[key] = {
            "avg_seconds": sum(per_visit) / len(per_visit),
            "max_seconds": max(per_visit),
            "min_seconds": min(per_visit),
        }

    return {
        "visits":            len(visits),
        "avg_total_seconds": sum(totals) / len(totals),
        "max_total_seconds": max(totals),
        "min_total_seconds": min(totals),
        "operations":        operations,
    }


def _fetch_one_history_trip(imei: str, t: dict, parking: list[dict] | None):
    try:
        track = fetch_track(imei, t["start"], t["end"])
    except RateLimitExceeded as exc:
        log.warning("history: track rate-limited for %s: %s", t["start"], exc)
        track = None
    except Exception as exc:
        log.warning("history: track fetch failed for %s: %s", t["start"], exc)
        track = None

    parking_for_trip: list[dict] | None
    if parking is None:
        parking_for_trip = None
    else:
        parking_for_trip = [
            p for p in parking
            if p.get("start") is not None and p.get("end") is not None
            and p["start"] < t["end"] and p["end"] > t["start"]
        ]

    return t, parking_for_trip, track


def build_history(imei: str, reference: datetime, *,
                  alarms: list[dict] | None = None,
                  hist_begin: datetime | None = None,
                  hist_end: datetime | None = None,
                  driver_id: str | None = None,
                  driver_trips: list[dict] | None = None) -> dict | None:
    """Aggregate history for one truck, or — when `driver_trips` is
    provided — for a specific driver's trips across multiple trucks.

    `driver_trips`: when not None, this is the pre-filtered set of trips
    the driver took in the window (built by
    `report_history_driver.build_driver_history`). The function then
    skips its own trip discovery and aggregating only those trips.
    `imei` is ignored in that path; the truck-path is unchanged when
    `driver_trips` is None.
    """
    import time as _time
    t0 = _time.monotonic()

    if hist_begin is None or hist_end is None:
        hist_begin, hist_end = history_window(reference)

    if driver_trips is not None:
        # Driver-scoped aggregation. The caller already resolved trips
        # to this driver and filtered them to [hist_begin, hist_end).
        # We only need alarms for behaviour summarisation; if `alarms`
        # wasn't provided, callers can pass an empty list and we'll
        # skip event counts (defensive; the driver-history module
        # always supplies alarms).
        alarms = alarms or []
        log.info("history (driver) window %s → %s: %d trip(s), %d alarms",
                 utc_str(hist_begin), utc_str(hist_end),
                 len(driver_trips), len(alarms))

        alarms_with_time = [(a, _alarm_time(a)) for a in alarms]
        alarms_with_time = [
            (a, t) for a, t in alarms_with_time if t is not None
        ]
        trips = list(driver_trips)
    else:
        if alarms is None:
            try:
                alarms = fetch_alarms_chunked(imei, hist_begin, hist_end)
            except RateLimitExceeded as exc:
                log.warning("history skipped — rate limit hit: %s", exc)
                return None

        log.info("history window %s → %s (reusing %d alarms)",
                 utc_str(hist_begin), utc_str(hist_end), len(alarms))

        alarms_with_time = [(a, _alarm_time(a)) for a in alarms]
        alarms_with_time = [
            (a, t) for a, t in alarms_with_time if t is not None
        ]

        gbc = _gbc_alarms_in_window(alarms, hist_begin, hist_end)
        trips = _trips_from_gbc_alarms(gbc)
        trips = [t for t in trips if hist_begin <= t["start"] < hist_end]
        log.info("%d trip(s) starting in window", len(trips))

    t_fetch_parking = _time.monotonic()
    try:
        parking_full = fetch_parking(imei, hist_begin, hist_end)
        log.info("history: parking fetched for whole window (%d rows, %.1fs)",
                 len(parking_full), _time.monotonic() - t_fetch_parking)
    except RateLimitExceeded as exc:
        log.warning("history: parking rate-limited: %s", exc)
        parking_full = None
    except Exception as exc:
        log.warning("history: parking fetch failed: %s", exc)
        parking_full = None

    t_fetch0 = _time.monotonic()
    fetched = parallel_call(
        lambda t: _fetch_one_history_trip(imei, t, parking_full),
        trips,
        workers=_HISTORY_WORKERS,
    )
    log.info("history: fetched track for %d trip(s) in %.1fs",
             len(fetched), _time.monotonic() - t_fetch0)

    stop_counts:   list[int]   = []
    stop_totals_s: list[float] = []
    rest_breaks_s: list[float] = []

    behav_events = {k: 0 for k in
                    ("hard_braking", "hard_acceleration", "hard_cornering",
                     "speeding_10", "speeding_20", "speeding_over_20",
                     "town_10", "town_20", "town_over_20")}
    behav_max = {k: 0.0 for k in behav_events}
    behav_per_trip_max = {k: [] for k in behav_events}

    # Town overspeed needs a geoid -> fence-name map. Build it once
    # across the whole history window (all alarms_with_time includes
    # every in/out fence boundary), then pass it to each per-trip
    # summarise_town_overspeed call. Without this, a trip that starts
    # inside a fence would lose its town label (the in-alarm is before
    # the trip start and not in trip_alarms).
    geoid_to_fence = build_geoid_to_fence_map(
        [a for a, _tt in alarms_with_time])

    yard_prep = _prep_yard(alarms)
    yard_visits: list[dict] = []

    for t, parking, track in fetched:
        trip_alarms = [
            a for a, tt in alarms_with_time
            if t["start"] <= tt <= t["end"]
        ]

        if parking is None or track is None:
            log.info("history: skipping stops for trip %s (parking/track unavailable)",
                     t["start"])
        else:
            s = summarise_stops(track, parking, t["start"], t["end"], debug=False)
            stop_counts.append(s["count"])
            stop_totals_s.append(s["total_seconds"])
            if s["rest_break_count"]:
                rest_breaks_s.append(s["rest_break_seconds"])

        e = summarise_events(trip_alarms)
        for k in ("hard_braking", "hard_acceleration", "hard_cornering",
                  "speeding_10", "speeding_20", "speeding_over_20"):
            behav_events[k] += e["counts"][k]
            behav_max[k] = max(behav_max[k], e["max_speed"][k])
            if e["counts"][k] > 0:
                behav_per_trip_max[k].append(e["max_speed"][k])

        # Town overspeed — aggregated into the same behav_* dicts so
        # h.behaviours carries town_10 / town_20 / town_over_20.
        town = summarise_town_overspeed(
            trip_alarms, geoid_to_fence=geoid_to_fence)
        for k in ("town_10", "town_20", "town_over_20"):
            behav_events[k] += town["counts"][k]
            behav_max[k] = max(behav_max[k], town["max_speed"][k])
            if town["counts"][k] > 0:
                behav_per_trip_max[k].append(town["max_speed"][k])

        visit = summarise_yard_from_prep(yard_prep, t["start"])
        if visit is not None:
            yard_visits.append(visit)

    def _avg(xs):
        return sum(xs) / len(xs) if xs else 0.0

    log.info("history: built in %.1fs", _time.monotonic() - t0)

    return {
        "trip_count": len(trips),
        "window_begin": hist_begin,
        "window_end":   hist_end,
        "stops": {
            "avg_count":    _avg(stop_counts),
            "max_count":    max(stop_counts) if stop_counts else 0,
            "min_count":    min(stop_counts) if stop_counts else 0,
            "avg_seconds":  _avg(stop_totals_s),
            "max_seconds":  max(stop_totals_s) if stop_totals_s else 0.0,
            "min_seconds":  min(stop_totals_s) if stop_totals_s else 0.0,
            "longest_single_stop_s":  0.0,
            "shortest_single_stop_s": 0.0,
        },
        "rests": {
            "avg_seconds":  _avg(rest_breaks_s),
            "max_seconds":  max(rest_breaks_s) if rest_breaks_s else 0.0,
            "min_seconds":  min(rest_breaks_s) if rest_breaks_s else 0.0,
            "longest_single_rest_s": 0.0,
            "shortest_single_rest_s": 0.0,
        },
        "behaviours": {
            k: {
                "total_events":  behav_events[k],
                "max_speed":     behav_max[k],
                "avg_max_speed": _avg(behav_per_trip_max[k]),
            }
            for k in behav_events
        },
        "yard": _aggregate_yard(yard_visits),
    }