"""
report_history_driver.py — driver-scoped history aggregation.

Driver mode ("Previous 3 months" should reflect the *driver*, not the
*truck*) requires:
  * the driver's trips across all trucks they drove, and
  * each trip's own parking and track data (not just the truck's).

The truck-history path in report_analysis.build_history is IMEI-based and
fetches parking/track against a single IMEI. Driver mode has no single
IMEI. This module is self-contained: it fetches everything per-truck, but
only for the driver's own trips. That keeps the network cost proportional
to the number of trips the driver actually took, not the truck's 3-month
history.

Returns the same dict shape as build_history().
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from jimi import (
    RateLimitExceeded, fetch_alarms_chunked, fetch_parking,
)
from report_analysis import fetch_track
from report_analysis import (
    YARD_STATIONS,
    _aggregate_yard,
    _alarm_time,
    _gbc_alarms_in_window,
    _prep_yard,
    _trips_from_gbc_alarms,
    build_geoid_to_fence_map,
    summarise_events,
    summarise_stops,
    summarise_town_overspeed,
    summarise_yard_from_prep,
    utc_str,
)


log = logging.getLogger(__name__)


_HISTORY_WORKERS = 4


def _resolve_driver_trucks(
    driver_id: str,
    hist_begin: datetime,
    hist_end: datetime,
) -> list[str]:
    """IMEIs the driver held at any point in [hist_begin, hist_end)."""
    try:
        from services import drivers as drivers_svc
    except Exception:
        log.exception("driver-history: import services.drivers failed")
        return []

    try:
        assignments = drivers_svc.list_assignments(
            driver_id=driver_id, limit=5000,
        )
    except Exception:
        log.exception("driver-history: list_assignments failed for %s",
                      driver_id)
        return []

    imeis: set[str] = set()
    for a in assignments:
        start = a.get("assigned_at")
        stop = a.get("released_at")
        imei = (a.get("imei") or "").strip()
        if not imei or start is None:
            continue
        if start >= hist_end:
            continue
        if stop is not None and stop <= hist_begin:
            continue
        imeis.add(imei)

    return sorted(imeis)


def _driver_trips_for_truck(
    imei: str,
    driver_id: str,
    hist_begin: datetime,
    hist_end: datetime,
) -> tuple[list[dict], list[dict]]:
    """Return (driver_trips, alarms) for one truck.

    Fetches the truck's GBC alarms for the window, reconstructs trips,
    annotates them with drivers, and keeps only the ones that resolve
    to this driver (and finish strictly before hist_end).
    """
    try:
        alarms = fetch_alarms_chunked(imei, hist_begin, hist_end)
    except RateLimitExceeded:
        raise
    except Exception as exc:
        log.warning("driver-history: alarms failed for %s: %s", imei, exc)
        return [], []

    gbc = _gbc_alarms_in_window(alarms, hist_begin, hist_end)
    all_trips = _trips_from_gbc_alarms(gbc)
    all_trips = [t for t in all_trips if hist_begin <= t["start"] < hist_end]

    if not all_trips:
        return [], alarms

    try:
        from services import drivers as drivers_svc
        drivers_svc.annotate_trips_with_drivers(imei, all_trips)
    except RateLimitExceeded:
        raise
    except Exception:
        log.exception("driver-history: annotate failed for %s", imei)
        return [], alarms

    kept: list[dict] = []
    for t in all_trips:
        if t.get("driver_id") != driver_id:
            continue
        t_end = t.get("end")
        if t_end is None or t_end > hist_end:
            continue
        kept.append(t)

    return kept, alarms


def _fetch_track_for_trip(
    imei: str, t: dict,
) -> list[dict]:
    try:
        return fetch_track(imei, t["start"], t["end"])
    except RateLimitExceeded:
        raise
    except Exception as exc:
        log.warning("driver-history: track failed for %s %s: %s",
                    imei, t["start"], exc)
        return []


def build_driver_history(
    *,
    driver_id: str,
    trip_start: datetime,
    hist_begin: datetime,
    hist_end: datetime,
    hist_workers: int = _HISTORY_WORKERS,
) -> dict | None:
    """Aggregate the driver's strictly-before trips into a history dict
    matching build_history()'s shape.

    Returns None when the driver has no attributable trips in the
    window — the report then renders "Previous 3 months" cells blank,
    which is the correct signal for "not attributable".
    """
    if not driver_id:
        return None

    import time as _t
    t0 = _t.monotonic()

    imeis = _resolve_driver_trucks(driver_id, hist_begin, hist_end)
    if not imeis:
        log.info("driver-history: %s has no assignments in window", driver_id)
        return None

    log.info("driver-history: %s → %d truck(s) in window (%s → %s): %s",
             driver_id, len(imeis),
             hist_begin.isoformat(), hist_end.isoformat(),
             imeis)

    # 1. Per-truck: alarms + filtered trips. Do this in parallel; it's
    #    the expensive step (alarm fetches).
    trips_by_imei: dict[str, list[dict]] = {}
    alarms_by_imei: dict[str, list[dict]] = {}
    try:
        with ThreadPoolExecutor(
            max_workers=max(1, int(hist_workers)),
            thread_name_prefix="driver-history-truck",
        ) as pool:
            futures = {
                pool.submit(
                    _driver_trips_for_truck,
                    imei, driver_id, hist_begin, hist_end,
                ): imei for imei in imeis
            }
            for f in as_completed(futures):
                imei = futures[f]
                try:
                    kept, alarms = f.result()
                except RateLimitExceeded:
                    raise
                except Exception:
                    log.exception("driver-history: truck task failed for %s",
                                  imei)
                    kept, alarms = [], []
                trips_by_imei[imei] = kept
                alarms_by_imei[imei] = alarms
    except RateLimitExceeded:
        raise

    # 2. Flatten trips. Sort so aggregation is deterministic.
    flat_trips: list[dict] = []
    for imei, trips in trips_by_imei.items():
        for t in trips:
            flat_trips.append({**t, "imei": imei})
    flat_trips.sort(key=lambda x: x["start"])

    if not flat_trips:
        log.info("driver-history: %s has no attributable trips", driver_id)
        return None

    # Diagnostic: which trips came from which truck?
    from collections import Counter
    by_imei_counts = Counter(t["imei"] for t in flat_trips)
    log.info("driver-history: %s → %d trips across %d truck(s) after filter",
             driver_id, len(flat_trips), len(imeis))
    log.info("driver-history: per-truck trip counts: %s",
             dict(by_imei_counts))
    for t in flat_trips:
        log.info("driver-history: trip %s → %s (imei=%s)",
                 t["start"].isoformat(), t["end"].isoformat(), t["imei"])

    # 3. Fetch parking per truck ONLY over the union of that truck's
    #    driver-trip time ranges. This is much cheaper than fetching the
    #    whole 3-month window.
    def _fetch_parking_for_truck(imei: str) -> tuple[str, list[dict]]:
        truck_trips = trips_by_imei.get(imei, [])
        if not truck_trips:
            return imei, []
        p_begin = min(t["start"] for t in truck_trips)
        p_end = max(t["end"] for t in truck_trips)
        try:
            rows = fetch_parking(imei, p_begin, p_end)
        except RateLimitExceeded:
            raise
        except Exception as exc:
            log.warning("driver-history: parking failed for %s: %s",
                        imei, exc)
            return imei, []
        return imei, rows

    parking_by_imei: dict[str, list[dict]] = {}
    try:
        with ThreadPoolExecutor(
            max_workers=max(1, int(hist_workers)),
            thread_name_prefix="driver-history-parking",
        ) as pool:
            futures = [
                pool.submit(_fetch_parking_for_truck, imei)
                for imei in trips_by_imei
            ]
            for f in as_completed(futures):
                try:
                    imei, rows = f.result()
                    parking_by_imei[imei] = rows
                except RateLimitExceeded:
                    raise
                except Exception:
                    log.exception("driver-history: parking task failed")
    except RateLimitExceeded:
        raise

    # 4. Fetch track per trip.
    def _track_task(imei: str, t: dict) -> tuple[str, dict, list[dict]]:
        return imei, t, _fetch_track_for_trip(imei, t)

    tracks: dict[tuple, list[dict]] = {}
    try:
        with ThreadPoolExecutor(
            max_workers=max(1, int(hist_workers)),
            thread_name_prefix="driver-history-track",
        ) as pool:
            futures = [
                pool.submit(_track_task, t["imei"], t)
                for t in flat_trips
            ]
            for f in as_completed(futures):
                try:
                    imei, t, pts = f.result()
                    tracks[(imei, utc_str(t["start"]),
                            utc_str(t["end"]))] = pts
                except RateLimitExceeded:
                    raise
                except Exception:
                    log.exception("driver-history: track task failed")
    except RateLimitExceeded:
        raise

    # 5. Per-truck yard prep. Yard brackets and station events are
    #    truck-specific — building one combined prep would mix
    #    "GBC EXIT" from truck A with "GBC EXITED" from truck B and
    #    produce cross-truck nonsense visits (and the station intervals
    #    within them would either be zero or dropped as "bogus" because
    #    the paired in/out events would be hours apart, from
    #    different trucks). Build one prep per IMEI and use the prep
    #    for the trip's truck.
    yard_prep_by_imei: dict[str, tuple] = {
        imei: _prep_yard(lst)
        for imei, lst in alarms_by_imei.items()
    }

    # 6. Aggregate.
    stop_counts:   list[int]   = []
    stop_totals_s: list[float] = []
    rest_breaks_s: list[float] = []

    behav_events = {k: 0 for k in
                    ("hard_braking", "hard_acceleration", "hard_cornering",
                     "speeding_10", "speeding_20", "speeding_over_20",
                     "town_10", "town_20", "town_over_20")}
    behav_max = {k: 0.0 for k in behav_events}
    behav_per_trip_max = {k: [] for k in behav_events}

    # Town overspeed needs a geoid -> fence-name map. Build one per
    # truck from that truck's whole-window alarms (which include every
    # in/out boundary), so a trip that starts inside a fence keeps its
    # town label. Per-truck is correct: a geoid belongs to one truck's
    # fence set, and mixing trucks' maps would be wrong.
    geoid_to_fence_by_imei: dict[str, dict[str, str]] = {
        imei: build_geoid_to_fence_map(lst)
        for imei, lst in alarms_by_imei.items()
    }

    yard_visits: list[dict] = []

    for t in flat_trips:
        imei = t["imei"]

        track = tracks.get(
            (imei, utc_str(t["start"]), utc_str(t["end"])), []
        )
        parking_rows = parking_by_imei.get(imei, [])
        parking = [
            p for p in parking_rows
            if p.get("start") is not None and p.get("end") is not None
            and p["start"] < t["end"] and p["end"] > t["start"]
        ]
        try:
            s = summarise_stops(track, parking, t["start"], t["end"])
            stop_counts.append(s["count"])
            stop_totals_s.append(s["total_seconds"])
            if s["rest_break_count"]:
                rest_breaks_s.append(s["rest_break_seconds"])
        except Exception:
            log.exception("driver-history: summarise_stops failed for %s",
                          t["start"])

        trip_alarms = []
        for a in alarms_by_imei.get(imei, []):
            at = _alarm_time(a)
            if at is None:
                continue
            if t["start"] <= at <= t["end"]:
                trip_alarms.append(a)
        try:
            e = summarise_events(trip_alarms)
        except Exception:
            log.exception("driver-history: summarise_events failed for %s",
                          t["start"])
            e = {"counts": {k: 0 for k in
                            ("hard_braking", "hard_acceleration",
                             "hard_cornering", "speeding_10",
                             "speeding_20", "speeding_over_20")},
                 "max_speed": {k: 0.0 for k in
                               ("hard_braking", "hard_acceleration",
                                "hard_cornering", "speeding_10",
                                "speeding_20", "speeding_over_20")}}
        for k in ("hard_braking", "hard_acceleration", "hard_cornering",
                  "speeding_10", "speeding_20", "speeding_over_20"):
            behav_events[k] += e["counts"].get(k, 0)
            behav_max[k] = max(behav_max[k], e["max_speed"].get(k, 0.0))
            if e["counts"].get(k, 0) > 0:
                behav_per_trip_max[k].append(e["max_speed"].get(k, 0.0))

        # Town overspeed — same accumulators so h.behaviours carries
        # town_10 / town_20 / town_over_20 in driver-mode history too.
        try:
            town = summarise_town_overspeed(
                trip_alarms,
                geoid_to_fence=geoid_to_fence_by_imei.get(imei),
            )
        except Exception:
            log.exception("driver-history: town overspeed failed for %s",
                          t["start"])
            town = {"counts": {k: 0 for k in
                               ("town_10", "town_20", "town_over_20")},
                    "max_speed": {k: 0.0 for k in
                                  ("town_10", "town_20", "town_over_20")}}
        for k in ("town_10", "town_20", "town_over_20"):
            behav_events[k] += town["counts"].get(k, 0)
            behav_max[k] = max(behav_max[k], town["max_speed"].get(k, 0.0))
            if town["counts"].get(k, 0) > 0:
                behav_per_trip_max[k].append(town["max_speed"].get(k, 0.0))

        try:
            prep_for_truck = yard_prep_by_imei.get(imei)
            if prep_for_truck is None:
                visit = None
            else:
                visit = summarise_yard_from_prep(prep_for_truck, t["start"])
            if visit is not None:
                yard_visits.append(visit)
        except Exception:
            log.exception("driver-history: summarise_yard failed for %s",
                          t["start"])

    def _avg(xs):
        return sum(xs) / len(xs) if xs else 0.0

    log.info("driver-history: built in %.1fs (%d trips)",
             _t.monotonic() - t0, len(flat_trips))

    return {
        "trip_count": len(flat_trips),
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