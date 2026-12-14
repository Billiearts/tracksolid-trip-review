"""
services/auto_release.py — background worker that closes stale
`truck_assignments` rows when their truck has come back from a trip.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone, timedelta

log = logging.getLogger(__name__)


def _admin_client():
    from services.supabase_client import admin_client
    return admin_client()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

# The sweeper is not time-critical — a trip that ended 5 minutes ago
# gets its attribution cleared on the next sweep, which is fine. Running
# every 2 minutes was too aggressive: it competed for the shared
# Tracksolid thread pool and made user-facing previews slower.
SWEEP_INTERVAL_SECONDS = 300
_SWEEP_JITTER_SECONDS  = 30

# Which fleet_state groups should trigger auto-release.
RELEASE_GROUPS = {
    "yard",
    "waiting",
    "maintenance",
    "fueling",
    "loading",
    "weighing",
    "waybill",
}

_thread: threading.Thread | None = None
_stop_evt = threading.Event()
_last_sweep: dict = {
    "at": None,
    "open_assignments": 0,
    "released": 0,
    "errors": 0,
}

_sweep_lock = threading.Lock()


def _snapshot() -> dict:
    with _sweep_lock:
        return dict(_last_sweep)


def last_sweep() -> dict:
    return _snapshot()


# ---------------------------------------------------------------------------
# One sweep
# ---------------------------------------------------------------------------

def _list_open_assignments() -> list[dict]:
    from services.supabase_client import admin_client
    try:
        resp = (admin_client().table("truck_assignments")
                .select("id,driver_id,truck_id,imei,assigned_at")
                .is_("released_at", "null")
                .order("assigned_at", desc=False)
                .limit(2000)
                .execute())
        return resp.data or []
    except Exception:
        log.exception("auto_release: open assignments lookup failed")
        return []


def _truck_had_trip_since(imei: str, since: datetime) -> bool:
    """Return True iff the truck left the yard on a trip after `since`.

    A trip start can show up as EITHER an `enter` alarm on a trip-time
    or on-road fence, OR an `exit` alarm — because yard fences are
    often defined as negated geo-fences (leaving the yard = trip
    starts), and the enter into the yard happens on return. So any
    fence alarm in the window whose group is trip_time / on_road
    counts as proof the truck went on a trip, regardless of direction.

    Falls back to True on fetch failure (fail-safe: assume the truck
    went out, so the release still happens rather than leaving the
    row stuck open).
    """
    from jimi import fetch_alarms_chunked, RateLimitExceeded
    from services.fleet_state import _event_kind, _fence_name, _fence_geoid, _parse_ts, classify_fence
    import time as _t

    # Round `end` down to the nearest 5-minute boundary so the
    # `_alarm_cache` key is stable within a 5-minute window.
    raw_end = datetime.now(timezone.utc)
    end = raw_end.replace(
        minute=(raw_end.minute // 5) * 5,
        second=0,
        microsecond=0,
    )

    t0 = _t.monotonic()
    try:
        alarms = fetch_alarms_chunked(imei, since, end) or []
        log.info(
            "auto_release: fetched %d alarms for %s in %.1fs (window %.1fh)",
            len(alarms), imei, _t.monotonic() - t0,
            (end - since).total_seconds() / 3600,
        )
    except Exception as exc:
        log.warning("auto_release: failed to fetch history for %s: %s", imei, exc)
        return True  # Fail-safe: assume it did go on a trip so we don't block release

    seen_groups = set()
    for a in alarms:
        kind  = _event_kind(a)
        name  = _fence_name(a)
        geoid = _fence_geoid(a)
        group = classify_fence(name, geoid)
        seen_groups.add(group)

        if group not in ("trip_time", "on_road"):
            continue

        # Enter OR exit — either proves the truck was out on the road.
        # (Old code only counted 'enter', which misses the common case
        # of a negated-yard geo-fence firing 'exit' when the trip
        # starts.)
        if kind in ("enter", "exit"):
            log.info(
                "auto_release: trip evidence for %s — kind=%s fence=%s "
                "geoid=%s group=%s",
                imei, kind, name, geoid, group,
            )
            return True

    # Nothing matched. Log the groups we *did* see so the next review
    # can tell whether the problem is a missing fence classifier vs a
    # genuinely-quiet truck.
    log.info(
        "auto_release: no trip evidence for %s over %.1fh — "
        "groups seen=%s",
        imei, (end - since).total_seconds() / 3600,
        sorted(g for g in seen_groups if g),
    )
    return False


def sweep_once() -> dict:
    """Run one release sweep. Safe to call from the worker or by hand."""
    from services import fleet_state
    from services import drivers as drivers_svc
    from jimi import RateLimitExceeded

    # Reset the per-request assignment cache. Sweeps run in their own
    # thread, so the Flask `before_app_request` hook never fires for
    # them — without this, a stale cache entry for an IMEI could make a
    # subsequent request read assignment data from before the sweep.
    try:
        drivers_svc._RequestCache.clear()
    except Exception:
        log.exception("auto_release: cache reset failed (non-fatal)")

    started_at = datetime.now(timezone.utc)
    open_rows  = _list_open_assignments()
    released   = 0
    errors     = 0
    rate_hit   = False

    for row in open_rows:
        imei = (row.get("imei") or "").strip()
        if not imei:
            errors += 1
            continue

        # 1. Check the current state of the truck
        try:
            state = fleet_state.current_state(imei)
        except RateLimitExceeded:
            rate_hit = True
            break
        except Exception:
            log.exception("auto_release: state lookup failed for %s", imei)
            errors += 1
            continue

        if state is None:
            errors += 1
            continue

        group = state.get("group")
        
        # 2. Only look at trucks that are currently in a yard group
        if group not in RELEASE_GROUPS:
            continue

        # 3. Verify the truck actually went on a trip after being assigned
        assigned_at_str = row.get("assigned_at")
        try:
            assigned_at = datetime.fromisoformat(
                assigned_at_str.replace("Z", "+00:00")
            )
            # Give it a 1-minute buffer to account for clock skew.
            since = assigned_at - timedelta(minutes=1)
            # Cap the lookback at 72h. A long-haul assignment can
            # legitimately sit open for a day or more before the truck
            # comes back to the yard; capping at 24h threw away the
            # start-of-trip alarm for those (as happened on 8025).
            # 72h still keeps the API window bounded.
            max_lookback = datetime.now(timezone.utc) - timedelta(hours=72)
            if since < max_lookback:
                since = max_lookback
        except Exception:
            # If we can't parse the assignment time, fall back to 72h ago
            since = datetime.now(timezone.utc) - timedelta(hours=72)

        if not _truck_had_trip_since(imei, since):
            # The truck never entered a trip fence. It's just sitting in the yard.
            # Do not release.
            continue

        # 4. The truck is in the yard, AND it went on a trip recently. Release!
        #
        # A hold on the row (from an earlier incident) means the trip
        # is over but the row was kept for attribution. Releasing it
        # here is the natural moment to clear the hold — otherwise it
        # lives on until an export happens to fire, and — as happened
        # on GT 8064 — it lingers for days, making a finished trip
        # look like an active one to any code that treats held rows as
        # "still active".
        try:
            released_row = drivers_svc.release_assignment(
                row["id"], reason="trip_ended",
            )
            if released_row.get("hold_for_attribution"):
                # `release_assignment` with reason='trip_ended' now clears
                # the hold (fix 4 from the earlier audit). If it didn't
                # for any reason, log so we can see it.
                log.warning(
                    "auto_release: assignment %s still holds after "
                    "trip_ended release — clearing explicitly",
                    row["id"],
                )
                try:
                    (_admin_client().table("truck_assignments")
                     .update({
                         "hold_for_attribution": False,
                         "hold_until":           _now_iso(),
                     })
                     .eq("id", row["id"])
                     .execute())
                except Exception:
                    log.exception(
                        "auto_release: explicit hold clear failed for %s",
                        row["id"],
                    )
            released += 1
            log.info(
                "auto_release: released assignment %s driver=%s truck=%s "
                "group=%s fence=%s",
                row["id"], row.get("driver_id"), row.get("truck_id"),
                group, state.get("fence"),
            )
        except Exception:
            log.exception("auto_release: release failed for %s", row["id"])
            errors += 1

    finished_at = datetime.now(timezone.utc)
    with _sweep_lock:
        _last_sweep.update({
            "at":               finished_at.isoformat(),
            "started_at":       started_at.isoformat(),
            "duration_s":       (finished_at - started_at).total_seconds(),
            "open_assignments": len(open_rows),
            "released":         released,
            "errors":           errors,
            "rate_limited":     rate_hit,
        })
    if open_rows:
        log.info(
            "auto_release sweep: open=%d released=%d errors=%d "
            "rate_limited=%s duration=%.1fs",
            len(open_rows), released, errors, rate_hit,
            (finished_at - started_at).total_seconds(),
        )
    return _snapshot()


# ---------------------------------------------------------------------------
# Worker lifecycle
# ---------------------------------------------------------------------------

def _loop():
    _stop_evt.wait(5 + (_SWEEP_JITTER_SECONDS * 0.1))
    while not _stop_evt.is_set():
        try:
            sweep_once()
        except Exception:
            log.exception("auto_release: sweep crashed")
        _stop_evt.wait(SWEEP_INTERVAL_SECONDS)


def start():
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop_evt.clear()
    _thread = threading.Thread(
        target=_loop, name="auto-release", daemon=True,
    )
    _thread.start()
    log.info("auto_release worker started (every %ss)",
             SWEEP_INTERVAL_SECONDS)


def stop():
    _stop_evt.set()
    if _thread is not None:
        _thread.join(timeout=5)
    log.info("auto_release worker stopped")


def force_sweep_now() -> dict:
    """Synchronous trigger, used by the admin button."""
    return sweep_once()