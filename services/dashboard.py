"""
services/dashboard.py — aggregation for the Dashboard landing page.

Design rule (the reason this file exists separate from the route):

  The REQUEST path of `/dashboard` must do ZERO slow I/O.
  It reads from `_CACHE` only. If a card's cache is missing or
  expired, it returns the stale entry (or an empty placeholder) and
  schedules a background refresh thread. The page then polls
  `/api/dashboard` and fills in as data becomes available.

  This is what makes login instant: the `/dashboard` redirect no
  longer waits on Tracksolid or Supabase admin calls.

Cache layers
------------
Each card is `(payload, expires_at)` in `_CACHE`. `expires_at` is
when a refresh should be *started*, not when the value is invalid —
the old value stays readable while a new fetch runs in the
background (classic stale-while-revalidate).

`_REFRESH_IN_FLIGHT` is a set of card keys currently being fetched;
we never schedule two concurrent refreshes of the same card.

Background threads use the same Supabase/Tracksolid clients as the
rest of the app. They are daemon threads — a request thread never
joins them.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone, timedelta

from services import auth as auth_svc
from services import drivers as drivers_svc
from services import incidents as incidents_svc
from services import reports_repo
from services import audit as audit_svc
from services import devices as devices_svc
from services import live_fleet as live_fleet_svc


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_LOCK = threading.Lock()

# Cards whose cache is older than their TTL get a background refresh.
_REFRESH_IN_FLIGHT: set[str] = set()
_REFRESH_LOCK = threading.Lock()

# TTLs (seconds) — how long until we kick off a *new* background fetch.
# The old value stays readable the whole time (stale-while-revalidate).
_TTL_OPERATIONAL = 30.0     # drivers, incidents today, reports today, alerts
_TTL_INCIDENTS   = 15.0     # incidents — the card ops watch; refresh fast
_TTL_USERS       = 300.0    # user list changes slowly
_TTL_LIVE        = 90.0     # trucks-on-trip; 90-day lookback is expensive, 90 s cache

# Empty placeholder shapes — used when there's no cache at all yet.
_EMPTY_DRIVERS = {
    "total": 0, "assigned": 0, "unassigned": 0,
    "assigned_rows": [], "unassigned_count": 0,
    "ready": False,
}
_EMPTY_INCIDENTS = {
    "total": 0,
    "by_type": {"accident": 0, "breakdown": 0,
                "out_of_fuel": 0, "tyres_damaged": 0},
    "by_severity": {"minor": 0, "major": 0},
    "recent": [], "ready": False,
}
_EMPTY_TRUCKS = {
    "total": 0, "on_trip": 0,
    "recent_entries": [],
    "ready": False,
}
_EMPTY_REPORTS = {
    "total": 0, "done": 0, "failed": 0,
    "failed_rows": [], "ready": False,
}
_EMPTY_USERS = {
    "total": 0,
    "by_role": {"super_admin": 0, "admin": 0, "user": 0},
    "ready": False,
}
_EMPTY_ALERTS = {"count": 0, "ready": False}
_EMPTY_AUDIT  = {"count": 0, "rows": [], "ready": False}


# ---------------------------------------------------------------------------
# Cache primitives
# ---------------------------------------------------------------------------

def _read(key: str):
    """Read a cache entry without touching its expiry."""
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return None
        return entry[1]


def _is_fresh(key: str, ttl: float) -> bool:
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return False
        return time.time() < entry[0]


def _write(key: str, payload, ttl: float) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, payload)


def _ensure_background_refresh(key: str, ttl: float, fetch_fn) -> None:
    """If `key` is stale (or missing), kick off a background fetch.

    Never blocks the caller. If a refresh is already running for this
    key, does nothing.
    """
    if _is_fresh(key, ttl):
        return
    with _REFRESH_LOCK:
        if key in _REFRESH_IN_FLIGHT:
            return
        _REFRESH_IN_FLIGHT.add(key)

    def _run():
        try:
            fetch_fn()
        except Exception:
            log.exception("dashboard: background refresh failed for %s", key)
        finally:
            with _REFRESH_LOCK:
                _REFRESH_IN_FLIGHT.discard(key)

    threading.Thread(
        target=_run, name=f"dashboard-refresh-{key}", daemon=True,
    ).start()


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------------------
# Card fetchers (run in background threads)
# ---------------------------------------------------------------------------

def _fetch_drivers() -> dict:
    try:
        total_res = drivers_svc.list_drivers(
            page=1, per_page=1, include_inactive=False)
        total_count = total_res.get("total", 0)
    except Exception:
        log.exception("dashboard: driver total failed")
        total_count = 0

    try:
        result = drivers_svc.list_drivers(page=1, per_page=200)
        rows = result.get("drivers", []) or []
    except Exception:
        log.exception("dashboard: driver list failed")
        rows = []

    open_ids = [d["id"] for d in rows if d.get("id")]
    try:
        assigned_map = drivers_svc.current_assignments_for_drivers(open_ids)
    except Exception:
        log.exception("dashboard: batch assignments failed")
        assigned_map = {}

    assigned   = [d for d in rows if d.get("id") in assigned_map]
    unassigned = [d for d in rows if d.get("id") not in assigned_map]

    # Sort the assigned rows by most-recent assignment first, and slice
    # to the 10 newest for the dashboard tile. The full list of assigned
    # drivers (count + name) is still available via the drivers page.
    assigned_sorted = sorted(
        assigned,
        key=lambda d: assigned_map[d["id"]].get("assigned_at")
            or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    recent_assigned = assigned_sorted[:10]

    card = {
        "total": total_count,
        "assigned": len(assigned),
        "unassigned": len(unassigned),
        "assigned_rows": [
            {
                "driver_id":  d["id"],
                "full_name":  d.get("full_name", ""),
                "staff_id":   d.get("staff_id", ""),
                "driver_role": d.get("driver_role_label") or "Driver",
                "truck_id":   assigned_map[d["id"]].get("truck_id", ""),
                "imei":       assigned_map[d["id"]].get("imei", ""),
                "assigned_at": assigned_map[d["id"]].get("assigned_at"),
            }
            for d in recent_assigned
        ],
        "unassigned_count": len(unassigned),
        "ready": True,
    }
    _write("drivers", card, _TTL_OPERATIONAL)
    return card


def _fetch_incidents_today() -> dict:
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    try:
        rows = incidents_svc.list_recent(
            begin=today_start, end=now, limit=500, return_total=True)
        if isinstance(rows, tuple):
            rows, _total = rows
        else:
            rows = rows or []
    except Exception:
        log.exception("dashboard: incidents today failed")
        rows = []

    by_type = {"accident": 0, "breakdown": 0,
               "out_of_fuel": 0, "tyres_damaged": 0}
    by_severity = {"minor": 0, "major": 0}
    for r in rows:
        t = r.get("incident_type") or ""
        if t in by_type:
            by_type[t] += 1
        sev = (r.get("severity") or "").lower()
        if sev in by_severity:
            by_severity[sev] += 1

    # Sort newest first; keep all of today's rows for the detail table.
    rows_sorted = sorted(
        rows,
        key=lambda r: r.get("reported_at")
            or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    detail_rows = []
    for r in rows_sorted:
        itype = r.get("incident_type") or ""

        # For out_of_fuel, the locations live inside the
        # out_of_fuel_events list — not in the row's top-level
        # `location_text` (which is only set for accident / breakdown /
        # tyres_damaged). Pull them out so the tile can show a real
        # location instead of falling back to the truck id.
        loc_text = (r.get("location_text") or "").strip()
        if itype == "out_of_fuel" and not loc_text:
            evs = r.get("out_of_fuel_events") or []
            locs = []
            for ev in evs:
                if isinstance(ev, dict):
                    lt = (ev.get("location_text") or "").strip()
                    if lt and lt not in locs:
                        locs.append(lt)
            if locs:
                loc_text = ", ".join(locs)

        # Per-type summary string, one line.
        if itype == "accident":
            detail = f"severity: {r.get('severity') or '—'}"
        elif itype == "breakdown":
            issue = (r.get("issue_label") or r.get("issue_code") or "").strip()
            detail = issue or "—"
        elif itype == "out_of_fuel":
            q = r.get("quantity")
            detail = f"{q} time(s)" if q else "—"
        elif itype == "tyres_damaged":
            td = r.get("tyre_details") or []
            if td:
                bits = [
                    f"#{t.get('position')} {str(t.get('side') or '')[0:1].upper()}/{str(t.get('damage') or '')[0:1].upper()}"
                    for t in td if isinstance(t, dict)
                ]
                detail = f"{len(bits)} tyre(s): " + ", ".join(bits)
            else:
                detail = "—"
        else:
            detail = "—"

        notes = (r.get("notes") or "").strip()
        if notes:
            notes = notes[:60] + ("…" if len(notes) > 60 else "")

        detail_rows.append({
            "id":            r.get("id"),
            "incident_type": itype,
            "severity":      (r.get("severity") or "").lower(),
            "location_text": loc_text,
            "truck_id":      r.get("truck_id") or "",
            "reported_at":   r.get("reported_at"),
            "detail":        detail,
            "notes":         notes,
        })

    card = {
        "total":       len(rows),
        "by_type":     by_type,
        "by_severity": by_severity,
        "recent":      detail_rows[:20],   # cap the detail table at 20 newest
        "ready":       True,
    }
    _write("incidents_today", card, _TTL_INCIDENTS)
    return card


def _fetch_trucks_on_trip(session_id: str | None) -> dict:
    """
    Read-only view of the live fleet scan.

    IMPORTANT: this function may take many seconds (Tracksolid
    location.get for ~180 devices). It MUST only be called from a
    background thread, never from the request path.
    """
    try:
        states, scan_in_progress, paused, diagnostics = (
            live_fleet_svc.get_fleet_state(
                force_refresh=False,
                session_id=session_id,
                scanning_allowed=True,
            )
        )
    except Exception:
        log.exception("dashboard: get_fleet_state failed")
        return {
            "total": 0, "on_trip": 0,
            "by_direction": {}, "by_motion": {},
            "scan_in_progress": False, "paused": False,
            "available": False, "ready": True,
        }

    summary   = live_fleet_svc.summarise(states or [])
    direction = summary.get("direction", {}) or {}
    motion    = summary.get("motion", {}) or {}
    total     = summary.get("total", 0)

    on_trip = (
        direction.get("heading_to_takoradi", 0)
        + direction.get("heading_to_awaso", 0)
        + direction.get("at_takoradi", 0)
        + direction.get("at_awaso", 0)
    )

    card = {
        "total":         total,
        "on_trip":       on_trip,
        "by_direction":  direction,
        "by_motion":     motion,
        "scan_in_progress": bool(scan_in_progress),
        "paused":        bool(paused),
        "available":     True,
        "ready":         True,
    }
    _write("trucks_on_trip", card, _TTL_LIVE)
    return card

# ---------------------------------------------------------------------------
# TRIP TIME fence state — "which trucks are on a trip right now"
# ---------------------------------------------------------------------------
#
# A truck is "on a trip" when its latest alarm is an `in` on a TRIP TIME
# fence. We reuse the same alarm-list batched shape as
# live_fleet._fetch_recent_yard_alarms (10 imeis / call, page_size 500,
# 24 h lookback) so the network cost matches what the live page already
# pays, and we cache the parsed result for 60 s.
#
# "Recent entries" = the trucks whose last `in` was most recent, sorted
# desc — this is what the "recent trucks which entered the fence" tile
# shows.

# Lookback for TRIP TIME fence state.
#
# Keep this short. We're building the feature incrementally — a
# long-window fetch (30-90 days) tripped the Tracksolid alarm.list
# span cap and made the whole tile stay at `ready: False`. A 24-hour
# lookback returns within seconds and the number is accurate for
# trucks that entered the TRIP TIME fence in the last day, which is
# what the tile reports as "recently entered". Trucks with longer
# open trips that entered before the window won't be counted until
# we do a bounded long-window sweep — see the note at the bottom of
# this module; for now, catch them by raising `_TRIP_TIME_ALARM_LOOKBACK_HOURS`
# in a later pass once the base tile is stable.

_TRIP_TIME_ALARM_LOOKBACK_HOURS = 24
_TRIP_TIME_ALARM_BATCH          = 10
_TRIP_TIME_ALARM_PAGE           = 500
_TRIP_TIME_RECENT_LIMIT         = 10


def _fetch_alarms_for_imeis(imeis: list[str]) -> dict[str, list[dict]]:
    """
    Batched alarm.list fetch over the last 24 hours.

    One API call per batch of 10 imeis — 18 calls for 180 trucks.
    Fast and reliable; the previous 30/90-day chained version blew the
    span cap and stalled the tile.
    """
    import jimi
    out = {imei: [] for imei in imeis}
    end   = datetime.now(timezone.utc)
    begin = end - timedelta(hours=_TRIP_TIME_ALARM_LOOKBACK_HOURS)

    for i in range(0, len(imeis), _TRIP_TIME_ALARM_BATCH):
        chunk = imeis[i:i + _TRIP_TIME_ALARM_BATCH]
        if not chunk:
            continue
        try:
            r = jimi.api_call("jimi.device.alarm.list", {
                "imeis":      ",".join(chunk),
                "begin_time": begin.strftime("%Y-%m-%d %H:%M:%S"),
                "end_time":   end.strftime("%Y-%m-%d %H:%M:%S"),
                "page":       1,
                "page_size":  _TRIP_TIME_ALARM_PAGE,
            })
            result = r.get("result") or r.get("data") or []
            if isinstance(result, dict):
                result = result.get("list") or []
            for a in result:
                imei = (a.get("imei") or "").strip()
                if imei in out:
                    out[imei].append(a)
        except Exception as exc:
            log.warning("dashboard: alarm.list batch failed: %s", exc)
    return out


def _is_trip_time_alarm(a: dict) -> bool:
    """True if the alarm is on a TRIP TIME fence (geoid or name)."""
    from report_analysis import GBC_GEOIDS, _alarm_fence_name
    geoid = (a.get("geoid") or "").strip()
    if geoid in GBC_GEOIDS:
        return True
    name = _alarm_fence_name(a)
    return any(fb in name for fb in ("TRIP TIME GBC", "GBC TRIP TIME"))


def _parse_ts(s) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(
            s, "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _derive_trip_time_state(alarms: list[dict]) -> dict | None:
    """
    Return {"inside": bool, "since": datetime|None, "last_out": datetime|None}
    for one imei, based on its TRIP TIME fence alarms.

    Takes the *latest* in/out for a TRIP TIME fence:
      * `inside=True`  with `since=<in time>`  → currently on a trip
      * `inside=False` → not on a trip (last event was an out)
    """
    trip_alarms = []
    for a in alarms:
        if not _is_trip_time_alarm(a):
            continue
        eid = (a.get("alertTypeId") or "").strip().lower()
        if eid not in ("in", "out"):
            continue
        t = _parse_ts(a.get("alertTime"))
        if t is None:
            continue
        trip_alarms.append((t, eid))

    if not trip_alarms:
        return None

    trip_alarms.sort(key=lambda x: x[0], reverse=True)
    latest_t, latest_kind = trip_alarms[0]

    last_out = None
    if latest_kind == "in":
        for t, k in trip_alarms[1:]:
            if k == "out":
                last_out = t
                break

    return {
        "inside": latest_kind == "in",
        "since":  latest_t if latest_kind == "in" else None,
        "last_out": last_out,
        "last_event": latest_t,
    }


def _fetch_trucks_on_trip() -> dict:
    """
    Fetch alarms for all regular devices, keep the TRIP TIME state
    per imei, and return:
      {
        "total":           N regular devices,
        "on_trip":         count currently inside a TRIP TIME fence,
        "recent_entries":  [{truck_id, imei, entered_at}, ...] — top 10 by entry time,
        "ready":           True,
      }

    Runs in a background thread only (never the request path).
    """
    try:
        all_devices = devices_svc.get_devices()
    except Exception:
        log.exception("dashboard: get_devices failed")
        return {
            "total": 0, "on_trip": 0, "recent_entries": [],
            "ready": True,
        }

    devices = [
        d for d in all_devices
        if devices_svc.classify_device(d.get("deviceName") or "") == "regular"
    ]
    if not devices:
        return {
            "total": 0, "on_trip": 0, "recent_entries": [],
            "ready": True,
        }

    imei_to_name = {d["imei"]: (d.get("deviceName") or d["imei"]) for d in devices}
    imeis = list(imei_to_name.keys())

    try:
        alarms_by_imei = _fetch_alarms_for_imeis(imeis)
    except Exception:
        log.exception("dashboard: alarm batch fetch failed")
        alarms_by_imei = {}

    on_trip = 0
    entries: list[dict] = []
    for imei, alarms in alarms_by_imei.items():
        state = _derive_trip_time_state(alarms)
        if not state:
            continue
        if state["inside"] and state["since"]:
            on_trip += 1
            entries.append({
                "truck_id":   imei_to_name.get(imei, imei),
                "imei":       imei,
                "entered_at": state["since"],
            })

    entries.sort(key=lambda e: e["entered_at"], reverse=True)

    card = {
        "total":          len(devices),
        "on_trip":        on_trip,
        "recent_entries": entries[:_TRIP_TIME_RECENT_LIMIT],
        "ready":          True,
    }
    _write("trucks_on_trip", card, _TTL_LIVE)
    return card


def _fetch_reports_today() -> dict:
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    try:
        rows = reports_repo.list_for(user_id=None, show_all=True)
    except Exception:
        log.exception("dashboard: reports list failed")
        rows = []

    today_rows = []
    for r in rows:
        queued = r.get("queued_at")
        if queued is None:
            continue
        if isinstance(queued, datetime) and queued.tzinfo is None:
            queued = queued.replace(tzinfo=timezone.utc)
        if queued >= today_start:
            today_rows.append(r)

    failed = [r for r in today_rows if (r.get("status") or "") == "failed"]
    done   = [r for r in today_rows if (r.get("status") or "") == "done"]

    card = {
        "total":      len(today_rows),
        "done":       len(done),
        "failed":     len(failed),
        "failed_rows": [
            {
                "id":       r.get("id"),
                "truck":    r.get("truck") or "",
                "filename": r.get("filename") or "",
                "error":    (r.get("error") or "")[:120],
            }
            for r in failed[:6]
        ],
        "ready": True,
    }
    _write("reports_today", card, _TTL_OPERATIONAL)
    return card


def _fetch_users() -> dict:
    try:
        result = auth_svc.list_users_with_roles(caller_user_id=None)
        rows = result if isinstance(result, list) else result.get("users", [])
    except Exception:
        log.exception("dashboard: user list failed")
        rows = []

    by_role = {"super_admin": 0, "admin": 0, "user": 0}
    for r in rows:
        role = r.get("role") or "user"
        if role in by_role:
            by_role[role] += 1
        else:
            by_role["user"] += 1

    card = {"total": len(rows), "by_role": by_role, "ready": True}
    _write("users", card, _TTL_USERS)
    return card


def _fetch_unacked_alerts() -> dict:
    try:
        count = audit_svc.unacked_alert_count()
    except Exception:
        log.exception("dashboard: unacked alerts failed")
        count = 0
    card = {"count": int(count or 0), "ready": True}
    _write("unacked_alerts", card, _TTL_OPERATIONAL)
    return card


def _fetch_audit_today() -> dict:
    try:
        result = audit_svc.list_events(page=1, per_page=20, days=1)
        rows = result.get("rows", []) or []
    except Exception:
        log.exception("dashboard: audit list failed")
        rows = []

    card = {
        "count": len(rows),
        "rows": [
            {
                "event":       r.get("event") or "",
                "severity":    r.get("severity") or "info",
                "actor_email": r.get("actor_email") or "",
                "target":      r.get("target") or "",
                "created_at":  r.get("created_at"),
            }
            for r in rows[:8]
        ],
        "ready": True,
    }
    _write("audit_today", card, _TTL_OPERATIONAL)
    return card


# ---------------------------------------------------------------------------
# Public API — synchronous read + background-refresh scheduler
# ---------------------------------------------------------------------------

def snapshot(*, session_id: str | None,
             is_admin: bool, is_super_admin: bool) -> dict:
    """
    Return the CURRENT cached dashboard payload — never blocks on I/O.
    Any stale/missing card gets a background refresh kicked off.

    The route calls this on every request. The JSON endpoint
    `/api/dashboard` calls this too (the JS poller polls until
    `all_ready` is true, then stops).
    """
    # Heartbeat the live viewer so the live scan keeps running while
    # the dashboard is on screen.
    try:
        live_fleet_svc.heartbeat(session_id)
    except Exception:
        log.debug("dashboard: heartbeat failed (non-fatal)")

    # --- Ensure every card has at least started loading ------------
    _ensure_background_refresh("drivers", _TTL_OPERATIONAL, _fetch_drivers)
    _ensure_background_refresh("incidents_today", _TTL_INCIDENTS,
                               _fetch_incidents_today)
    _ensure_background_refresh("trucks_on_trip", _TTL_LIVE, _fetch_trucks_on_trip)

    if is_admin or is_super_admin:
        _ensure_background_refresh("reports_today", _TTL_OPERATIONAL,
                                   _fetch_reports_today)

    if is_super_admin:
        _ensure_background_refresh("users", _TTL_USERS, _fetch_users)
        _ensure_background_refresh("unacked_alerts", _TTL_OPERATIONAL,
                                   _fetch_unacked_alerts)
        _ensure_background_refresh("audit_today", _TTL_OPERATIONAL,
                                   _fetch_audit_today)

    # --- Read whatever is cached right now -------------------------
    cards = {
        "drivers":         _read("drivers")         or _EMPTY_DRIVERS,
        "incidents_today": _read("incidents_today") or _EMPTY_INCIDENTS,
        "trucks_on_trip":  _read("trucks_on_trip")  or _EMPTY_TRUCKS,
    }
    if is_admin or is_super_admin:
        cards["reports_today"] = _read("reports_today") or _EMPTY_REPORTS
    if is_super_admin:
        cards["users"]          = _read("users")          or _EMPTY_USERS
        cards["unacked_alerts"] = _read("unacked_alerts") or _EMPTY_ALERTS
        cards["audit_today"]    = _read("audit_today")    or _EMPTY_AUDIT

    # `all_ready` drives the JS poller: once every card is `ready: True`
    # we can stop polling `/api/dashboard`.
    all_ready = all(bool(c.get("ready")) for c in cards.values())
    cards["all_ready"] = all_ready
    return cards