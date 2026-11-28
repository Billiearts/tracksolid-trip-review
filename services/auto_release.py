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

SWEEP_INTERVAL_SECONDS = 120
_SWEEP_JITTER_SECONDS  = 15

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
    """
    Check if the truck actually went out on a trip after `since`.
    Returns True if there was an 'enter' event for TRIP TIME or HAULAGE EXIT.
    """
    from jimi import fetch_alarms_chunked, RateLimitExceeded
    from services.fleet_state import _event_kind, _fence_name, _fence_geoid, _parse_ts, classify_fence

    end = datetime.now(timezone.utc)
    try:
        alarms = fetch_alarms_chunked(imei, since, end) or []
    except Exception as exc:
        log.warning("auto_release: failed to fetch history for %s: %s", imei, exc)
        return True  # Fail-safe: assume it did go on a trip so we don't block release

    for a in alarms:
        kind = _event_kind(a)
        if kind != "enter":
            continue
            
        name = _fence_name(a)
        geoid = _fence_geoid(a)
        group = classify_fence(name, geoid)
        
        # If we see an 'enter' event for trip_time or on_road fences, it left the yard.
        if group in ("trip_time", "on_road"):
            return True
            
    return False


def sweep_once() -> dict:
    """Run one release sweep. Safe to call from the worker or by hand."""
    from services import fleet_state
    from services import drivers as drivers_svc
    from jimi import RateLimitExceeded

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
            assigned_at = datetime.fromisoformat(assigned_at_str.replace("Z", "+00:00"))
            # Give it a 1-minute buffer to account for clock skew
            since = assigned_at - timedelta(minutes=1) 
        except Exception:
            # If we can't parse the assignment time, fall back to 24 hours ago
            since = datetime.now(timezone.utc) - timedelta(hours=24)

        if not _truck_had_trip_since(imei, since):
            # The truck never entered a trip fence. It's just sitting in the yard.
            # Do not release.
            continue

        # 4. The truck is in the yard, AND it went on a trip recently. Release!
        try:
            drivers_svc.release_assignment(row["id"], reason="trip_ended")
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