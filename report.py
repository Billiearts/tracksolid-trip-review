"""
report.py — public pipeline for the Trip Review report.

Two concerns live in sibling modules:

  * report_analysis.py — Tracksolid API queries, trip/stop/yard/event
    summarisation, 3-month history. No Excel.
  * report_excel.py    — openpyxl template filling, signature embedding,
    single-trip and bulk (multi-sheet) workbook assembly. No API calls.

This module ties them together with `compute_report()` / `write_excel()` /
`build_report()` and re-exports the public names that `app.py` and
`run_report.py` already import:

    from report import (
        compute_report, write_excel, write_bulk_excel,
        utc_str, find_trips,
    )

Driver attribution:
    compute_report() accepts an optional `driver_id` alongside the existing
    `driver_name`. It is stored on the returned dict so write_excel(),
    report_excel.fill_sheet(), and write_bulk_excel() can use it for
    driver-keyed filenames/sheet names and header text.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from jimi import RateLimitExceeded

from services import incidents as _incidents_svc  # noqa: E402

from report_analysis import (  # noqa: F401
    GBC_GEOIDS, MIN_STOP_SECONDS, MIN_REST_SECONDS,
    YARD_STATIONS, YARD_LOOKBACK, FMT, TOWN_SPEED_LIMIT_KPH,
    utc_str, parse_utc, history_window,
    find_trips, fetch_track, summarise_stops,
    summarise_yard, summarise_events, build_history,
    summarise_town_overspeed,
)

from report_excel import (  # noqa: F401
    fill_template, write_bulk_excel, _sanitise_sheet_name,
)


log = logging.getLogger(__name__)


def compute_report(*, imei: str, truck_id: str, driver_name: str,
                   begin: datetime, end: datetime,
                   include_history: bool = True,
                   alarms: list[dict] | None = None,
                   prefetch_begin: datetime | None = None,
                   prefetch_end: datetime | None = None,
                   driver_id: str | None = None,
                   history_by_driver: bool = False) -> dict:
    """Compute one trip's report.

    `driver_id` is optional: driver-first searches carry it, truck-first
    searches leave it None. It's recorded on the returned dict (and thus
    persisted into computed_json) so write_excel() / write_bulk_excel()
    can key filenames and sheet names off it.
    """
    log.info("compute_report: ENTER imei=%s truck=%s driver_id=%s "
             "history_by_driver=%s include_history=%s",
             imei, truck_id, driver_id, history_by_driver, include_history)
    t_start_wall = time.monotonic()
    timings: dict[str, float] = {}

    if include_history:
        hist_begin, hist_end = history_window(begin)
        union_begin = min(begin, hist_begin)
        union_end   = max(end,   hist_end)
    else:
        hist_begin = hist_end = None
        union_begin = begin - YARD_LOOKBACK
        union_end   = end

    if alarms is not None and prefetch_begin is not None and prefetch_end is not None:
        if prefetch_begin <= union_begin and prefetch_end >= union_end:
            all_alarms = alarms
            timings["alarms"] = 0.0
            log.info("[1/6] Reusing prefetched alarms (%d, window %s → %s)",
                     len(all_alarms),
                     utc_str(prefetch_begin), utc_str(prefetch_end))
        else:
            log.info("[1/6] Prefetch window %s → %s does not cover %s → %s; "
                     "refetching",
                     utc_str(prefetch_begin), utc_str(prefetch_end),
                     utc_str(union_begin), utc_str(union_end))
            t0 = time.monotonic()
            from jimi import fetch_alarms_chunked
            all_alarms = fetch_alarms_chunked(imei, union_begin, union_end)
            timings["alarms"] = time.monotonic() - t0
            log.info("      %d alarms fetched (%.1fs)",
                     len(all_alarms), timings["alarms"])
    elif alarms is not None:
        all_alarms = alarms
        timings["alarms"] = 0.0
        log.info("[1/6] Reusing prefetched alarms (%d)", len(all_alarms))
    else:
        t0 = time.monotonic()
        log.info("[1/6] Fetching alarms for %s → %s ...",
                 utc_str(union_begin), utc_str(union_end))
        try:
            from jimi import fetch_alarms_chunked
            all_alarms = fetch_alarms_chunked(imei, union_begin, union_end)
        except RateLimitExceeded:
            raise
        timings["alarms"] = time.monotonic() - t0
        log.info("      %d alarms fetched (%.1fs)",
                 len(all_alarms), timings["alarms"])

    from report_analysis import (
        _gbc_alarms_in_window, _trips_from_gbc_alarms, _alarm_time,
        fetch_track, summarise_stops, summarise_yard,
        summarise_events, build_history,
    )
    from jimi import fetch_parking

    gbc = _gbc_alarms_in_window(all_alarms, begin, end)
    trips = _trips_from_gbc_alarms(gbc)
    log.info("      %d trip(s) in search window", len(trips))

    if trips:
        trip = trips[0]
        trip_start, trip_end = trip["start"], trip["end"]
    else:
        trip_start = trip_end = None

    t0 = time.monotonic()
    log.info("[2/6] Fetching track ...")
    try:
        track = fetch_track(imei, trip_start or begin,
                            trip_end or end) if trip_start else []
    except RateLimitExceeded:
        track = []
    timings["track"] = time.monotonic() - t0
    log.info("      %d track points (%.1fs)",
             len(track), timings["track"])

    t0 = time.monotonic()
    log.info("[3/6] Fetching parking events ...")
    try:
        parking = fetch_parking(imei, trip_start or begin,
                                trip_end or end) if trip_start else []
    except RateLimitExceeded:
        parking = []
    timings["parking"] = time.monotonic() - t0
    log.info("      %d parking events (%.1fs)",
             len(parking), timings["parking"])

    log.info("[4/6] Filtering alarms for trip window ...")
    if trip_start and trip_end:
        alarms_in_trip = [
            a for a in all_alarms
            if (tt := _alarm_time(a)) is not None
            and trip_start <= tt <= trip_end
        ]
    else:
        alarms_in_trip = []
    log.info("      %d alarms in trip", len(alarms_in_trip))

    t0 = time.monotonic()
    log.info("[5/6] Summarising ...")
    stops  = summarise_stops(track, parking, trip_start, trip_end, debug=False)
    events = summarise_events(alarms_in_trip)
    yard   = summarise_yard(all_alarms, trip_start)
    timings["summarise"] = time.monotonic() - t0
    log.info("      stops >= %dm: %d  total %.2fh  (rests >= %dh: %d)",
             MIN_STOP_SECONDS // 60, stops["count"],
             stops["total_seconds"] / 3600,
             MIN_REST_SECONDS // 3600, stops["rest_break_count"])
    if yard:
        log.info("      yard visit %s → %s  (total %.2fh)",
                 utc_str(yard["visit"]["start"]),
                 utc_str(yard["visit"]["end"]),
                 yard["total_seconds"] / 3600)
        for key, _ in YARD_STATIONS:
            log.info("        %-12s %.2fh", key,
                     yard["operations"][key]["total_seconds"] / 3600)
    else:
        log.info("      yard visit: none before this trip")

    # Town overspeed (the new OVERSPEED geo-fences, 50 km/h limit).
    try:
        town_overspeed = summarise_town_overspeed(alarms_in_trip)
        if town_overspeed["total"]:
            log.info("      town overspeed: %d event(s) across %d town(s)",
                     town_overspeed["total"],
                     len(town_overspeed["towns"]))
    except Exception:
        log.exception("compute_report: town overspeed summarise failed")
        town_overspeed = {
            "limit_kph": TOWN_SPEED_LIMIT_KPH,
            "counts":    {k: 0 for k in
                          ("town_10", "town_20", "town_over_20")},
            "max_speed": {k: 0.0 for k in
                          ("town_10", "town_20", "town_over_20")},
            "towns":     [],
            "events":    [],
            "total":     0,
        }

    # Resolve the driver early — the history block needs it to decide
    # between truck-scoped (legacy) and driver-scoped history.
    resolved_driver_id   = driver_id
    resolved_driver_name = driver_name
    if trip_start and not driver_id:
        try:
            from services import drivers as _drivers_svc
            _resolved = _drivers_svc.resolve_trip_driver(
                imei, trip_start, trip_end=trip_end,
            )
            if _resolved:
                resolved_driver_id   = _resolved["driver_id"]
                resolved_driver_name = _resolved["driver_name"]
        except Exception:
            log.exception("compute_report: resolve_trip_driver failed")

    if not resolved_driver_name:
        resolved_driver_name = "—"

    history = None
    if include_history and trip_start:
        t0 = time.monotonic()
        log.info("[6/6] Building 3-month history (mode=%s) ...",
                 "driver" if history_by_driver else "truck")
        try:
            if history_by_driver:
                if not resolved_driver_id:
                    # Driver-mode but unresolvable: better to show
                    # "no history" than to fall back to truck history
                    # and credit the wrong driver. See the driver-
                    # attribution 48h-bound fix.
                    log.warning(
                        "driver-history requested but no driver resolved "
                        "for %s at %s — leaving history None",
                        imei, trip_start.isoformat(),
                    )
                    history = None
                else:
                    from report_history_driver import build_driver_history
                    history = build_driver_history(
                        driver_id=resolved_driver_id,
                        trip_start=trip_start,
                        hist_begin=hist_begin,
                        hist_end=trip_start,   # strictly before the trip
                    )
            else:
                history = build_history(
                    imei, trip_start,
                    alarms=all_alarms,
                    hist_begin=hist_begin,
                    hist_end=hist_end,
                )
        except RateLimitExceeded as exc:
            log.warning("history skipped (rate limit): %s", exc)
            history = None
        except Exception as exc:
            log.warning("history failed: %s", exc)
            log.exception("history traceback")
            history = None
        timings["history"] = time.monotonic() - t0
        log.info("      history stage took %.2fs", timings["history"])

    timings["total"] = time.monotonic() - t_start_wall
    log.info(
        "compute_report(%s) timings: alarms=%.1fs track=%.1fs parking=%.1fs "
        "summarise=%.1fs history=%.1fs total=%.1fs",
        truck_id,
        timings.get("alarms", 0),
        timings.get("track", 0),
        timings.get("parking", 0),
        timings.get("summarise", 0),
        timings.get("history", 0),
        timings["total"],
    )

    # ------------------------------------------------------------------
    # Structured incidents (Maintenance / Incidents feature).
    #
    # Attribution: an incident on a *held* assignment still belongs to
    # this trip even if the driver was dispatch-released before the
    # trip started. resolve_trip_assignment honours the hold, so we get
    # the right assignment_id here. Fall back to IMEI-only matching so
    # incidents reported against the truck (with no resolvable
    # assignment) still show up.
    # ------------------------------------------------------------------
    incidents: list[dict] = []
    assignment_id = None
    try:
        resolved_assignment = None
        if trip_start:
            from services import drivers as _drivers_svc
            resolved_assignment = _drivers_svc.resolve_trip_assignment(
                imei, trip_start, trip_end=trip_end,
            )
        assignment_id = (resolved_assignment or {}).get("assignment_id")
        incidents = _incidents_svc.list_for_report(
            assignment_id=assignment_id,
            imei=imei,
            trip_end=trip_end,
        )
        log.info("      %d incident(s) attached to report", len(incidents))
    except Exception:
        log.exception("compute_report: incident lookup failed; "
                      "report will ship without structured incidents")
        incidents = []

    return {
        "truck_id":          truck_id,
        "driver_id":         resolved_driver_id,
        "driver_name":       resolved_driver_name,
        "imei":              imei,
        "assignment_id":     assignment_id,
        "query_begin":       begin,
        "query_end":         end,
        "trip_start":        trip_start,
        "trip_end":          trip_end,
        "stops":             stops,
        "events":            events,
        "town_overspeed":    town_overspeed,
        "yard":              yard,
        "history":           history,
        "history_by_driver": history_by_driver,
        "trips":             trips,
        "alarm_count":       len(alarms_in_trip),
        "parking_count":     len(parking),
        "track_count":       len(track),
        "incidents":         incidents,
        "generated_at":      datetime.now(timezone.utc),
    }


def write_excel(computed: dict, template_path: Path | None, output_path: Path,
                *,
                created_by: str | None = None,
                created_by_email: str | None = None,
                manual: dict | None = None) -> None:
    log.info("[write] Writing %s ...", output_path)
    fill_template(
        output_path,
        truck_id=computed["truck_id"],
        driver_name=computed["driver_name"],
        trip_start=computed["trip_start"],
        trip_end=computed["trip_end"],
        stops=computed["stops"],
        events=computed["events"],
        yard=computed.get("yard"),
        history=computed["history"],
        manual=manual,
        town_overspeed=computed.get("town_overspeed"),
        incidents=computed.get("incidents"),
    )

    ts = computed["trip_start"]
    te = computed["trip_end"]
    stops = computed["stops"]
    history = computed["history"]
    yard = computed.get("yard")
    meta = {
        "truck_id":         computed["truck_id"],
        "driver_id":        computed.get("driver_id"),
        "driver_name":      computed["driver_name"],
        "imei":             computed["imei"],
        "trip_start":       utc_str(ts) if ts else None,
        "trip_end":         utc_str(te) if te else None,
        "query_begin":      utc_str(computed["query_begin"]),
        "query_end":        utc_str(computed["query_end"]),
        "generated_at":     utc_str(computed["generated_at"]),
        "trips_found":      len(computed["trips"]),
        "alarm_count":      computed["alarm_count"],
        "parking_count":    computed.get("parking_count", 0),
        "track_count":      computed.get("track_count", 0),
        "stops_count":      stops["count"],
        "stops_seconds":    stops["total_seconds"],
        "rest_break_count": stops["rest_break_count"],
        "rest_break_seconds": stops["rest_break_seconds"],
        "history_trips":    history["trip_count"] if history else 0,
        "yard_total_seconds": yard["total_seconds"] if yard else None,
        "yard_station_seconds": (
            {k: yard["operations"][k]["total_seconds"] for k in yard["operations"]}
            if yard else None
        ),
        "created_by":       created_by,
        "created_by_email": created_by_email,
        "manual":           manual or {},
    }
    try:
        output_path.with_suffix(".meta.json").write_text(
            __import__("json").dumps(meta, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("could not write metadata sidecar: %s", exc)


def build_report(*, imei: str, truck_id: str, driver_name: str,
                 begin: datetime, end: datetime,
                 template_path: Path, output_path: Path,
                 include_history: bool = True,
                 manual: dict | None = None,
                 driver_id: str | None = None) -> dict:
    computed = compute_report(
        imei=imei, truck_id=truck_id, driver_name=driver_name,
        driver_id=driver_id,
        begin=begin, end=end, include_history=include_history,
    )
    write_excel(computed, None, output_path, manual=manual)
    return computed