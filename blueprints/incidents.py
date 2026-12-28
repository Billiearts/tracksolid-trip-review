"""
blueprints/incidents.py — Incidents tab. v2.

Adds:
  * locations admin (/incidents/locations)
  * /incidents/api/locations
  * quantity / tyre_details / location handling in report + edit

v3 (Dec 2026):
  * inline_create falls through with assignment_id='' when the truck
    has no assignment (never assigned to a driver). The incident is
    still created with assignment_id=NULL — the column is nullable.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, jsonify, session, abort,
)

from decorators import login_required
from services import audit
from services import drivers as drivers_svc
from services import incidents as incidents_svc
from services.devices import lookup_device


log = logging.getLogger(__name__)
bp = Blueprint("incidents", __name__, url_prefix="/incidents")


# ---------------------------------------------------------------------------
# Cache scoping
# ---------------------------------------------------------------------------
# The shared `drivers_svc._RequestCache` is cleared by the single
# `before_app_request` hook in `blueprints/drivers.py`. Registering a
# second identical hook here just clears the cache twice per request.
# Do not add one.


# ---------------------------------------------------------------------------
# Access helpers
# ---------------------------------------------------------------------------

_LEGACY_VIEW_ROLES = ("drivers_manage",)


def _is_admin() -> bool:
    return session.get("role") in ("admin", "super_admin")


def _roles() -> set[str]:
    return set(session.get("extra_roles") or [])


def _has_view() -> bool:
    if _is_admin():
        return True
    r = _roles()
    return (
        "incidents_view" in r
        or "incidents_report" in r
        or "incidents_edit" in r
        or "incidents_manage_codes" in r
        or "incidents_manage_locations" in r
        or any(lr in r for lr in _LEGACY_VIEW_ROLES)
    )


def _has_report() -> bool:
    return _is_admin() or "incidents_report" in _roles()


def _has_edit() -> bool:
    return _is_admin() or "incidents_edit" in _roles()


def _has_manage_codes() -> bool:
    return _is_admin() or "incidents_manage_codes" in _roles()


def _has_manage_locations() -> bool:
    return _is_admin() or "incidents_manage_locations" in _roles()


def _require_view():
    if not _has_view():
        abort(403)


def _require_report():
    if not _has_report():
        abort(403)


def _require_edit():
    if not _has_edit():
        abort(403)


def _require_manage_codes():
    if not _has_manage_codes():
        abort(403)


def _require_manage_locations():
    if not _has_manage_locations():
        abort(403)


def _caller_id() -> str | None:
    uid = session.get("user_id")
    if not isinstance(uid, str):
        return None
    uid = uid.strip()
    return uid or None


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def _parse_dt(s: str) -> datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    # Fast path: ISO 8601 with optional microseconds and offset —
    # this is what `datetime.isoformat()` produces and what the
    # preview inline picker sends as `trip_end`. The strptime formats
    # below don't accept the "+00:00" suffix or fractional seconds,
    # so an isoformat() string silently parsed to None and the
    # incident was stored with trip_end_at_report = NULL (the bleed).
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _parse_dt_day_end(s: str) -> datetime | None:
    d = _parse_dt(s)
    if d is None:
        return None
    if len((s or "").strip()) == 10:
        return d.replace(hour=23, minute=59, second=59)
    return d


def _extract_tyre_details_from_form():
    """Read tyre_details from the form."""
    positions = request.form.getlist("tyre_pos[]")
    sides     = request.form.getlist("tyre_side[]")
    damages   = request.form.getlist("tyre_damage[]")

    out: list[dict] = []
    for i, pos_raw in enumerate(positions):
        try:
            pos = int(pos_raw)
        except (TypeError, ValueError):
            continue
        out.append({
            "position": pos,
            "side":     (sides[i]   if i < len(sides)   else "outer"),
            "damage":   (damages[i] if i < len(damages) else "puncture"),
        })
    return out


def _extract_out_of_fuel_events_from_form():
    """Read the out-of-fuel event list from the form."""
    times = request.form.getlist("of_time[]")
    locs  = request.form.getlist("of_location[]")
    n = max(len(times), len(locs))

    out: list[dict] = []
    for i in range(n):
        raw_t = (times[i] if i < len(times) else "").strip()
        loc   = (locs[i]  if i < len(locs)  else "").strip()
        if not raw_t and not loc:
            continue
        out.append({
            "occurred_at": raw_t or None,
            "location_id": loc or None,
        })
    return out


# ---------------------------------------------------------------------------
# Assignment lookups
# ---------------------------------------------------------------------------

def _assignment_trip_still_active(row: dict) -> bool:
    """Return True iff this assignment's trip is still in progress."""
    if row.get("released_at") is None:
        return True

    if not row.get("hold_for_attribution"):
        return False

    imei = (row.get("imei") or "").strip()
    if not imei:
        return False

    try:
        from services import fleet_state
        state = fleet_state.current_state(imei)
    except Exception:
        log.exception("_assignment_trip_still_active: state lookup failed")
        return True

    if state is None:
        return True

    return state.get("group") == "trip_time"


def _open_and_held_assignments(limit: int = 500) -> list[dict]:
    # Show only CURRENTLY-OPEN assignments — the truck is assigned to a
    # driver right now. Held-but-released assignments (the trip has
    # ended, but attribution is still on the driver) were historically
    # included; they now bloat the picker with trucks whose trips are
    # long over. Filtering to `released_at IS NULL` matches "only
    # trucks currently on a trip", which is what the picker is for.
    #
    # Note: this changes the function's semantics — despite its name it
    # now returns *open* assignments only. The `hold_for_attribution`
    # fields are still selected (a currently-open assignment can't have
    # a hold, but the field is projected for consistency; harmless).
    try:
        resp = (incidents_svc._client().table("truck_assignments")
                .select(
                    "id,driver_id,imei,truck_id,assigned_at,released_at,"
                    "hold_for_attribution,hold_reason,hold_until,"
                    "driver:driver_id(full_name)"
                )
                .is_("released_at", "null")
                .order("assigned_at", desc=True)
                .limit(max(1, min(2000, limit)))
                .execute())
    except Exception:
        log.exception("_open_and_held_assignments: query failed")
        return []

    log.info("_open_and_held_assignments: %d row(s) from truck_assignments "
             "(released_at IS NULL OR hold_for_attribution)",
             len(resp.data or []))

    out: list[dict] = []
    for row in (resp.data or []):
        driver = row.get("driver") or {}
        if isinstance(driver, list):
            driver = driver[0] if driver else {}
        if not isinstance(driver, dict):
            driver = {}

        imei = row.get("imei") or ""
        # Build truck_display from the stored `truck_id` (the display
        # name saved at assignment time), falling back to IMEI. The
        # previous version called `lookup_device(imei)` per row —
        # which either does a linear scan over the device list (O(n)
        # per row, dozens of rows → noticeable) OR, on a cold device
        # cache, calls `get_devices()` which blocks on a Tracksolid
        # fetch. Removing it here means this helper is now pure
        # Supabase — no Tracksolid calls, no linear scans.
        #
        # The trade-off: a truck renamed *after* it was assigned keeps
        # its old `truck_id` as the display. That's rare, and the
        # search in `api_assignments` also matches against `imei`, so
        # it's still findable. If a stale truck_display is ever a
        # problem, the correct fix is to backfill `truck_id` on rename
        # in `services/drivers.py`, not to reintroduce a lookup here.
        truck_display = row.get("truck_id") or imei

        # We deliberately do NOT call `_assignment_trip_still_active(row)`
        # here. That helper calls `fleet_state.current_state(imei)` for
        # every held assignment, which is a Tracksolid alarm.list call
        # per truck — dozens of network round-trips on a cold cache and
        # the reason the "Report incident" page took seconds to load.
        #
        # The picker's job is to show the reporter which assignments
        # are currently active so they can pick the truck that's
        # currently on a trip. Historical held assignments (trip has
        # ended) are filtered out at the query level. Whether a held
        # assignment's trip is still active is not required to render
        # the picker — the reporter can pick any assignment in the
        # list; the incident will be attributed correctly regardless.
        # If the trip has ended, we still want the reporter to be able
        # to record an incident against that assignment (retroactive
        # holds are the whole point of the "held" state).

        out.append({
            "assignment_id":        row["id"],
            "driver_id":            row.get("driver_id"),
            "driver_name":          driver.get("full_name") or "",
            "imei":                 imei,
            "truck_id":             row.get("truck_id") or "",
            "truck_display":        truck_display,
            "assigned_at":          _parse_dt(row.get("assigned_at")),
            "released_at":          _parse_dt(row.get("released_at")),
            "hold_for_attribution": bool(row.get("hold_for_attribution")),
            "hold_reason":          row.get("hold_reason") or "",
            "hold_until":           _parse_dt(row.get("hold_until")),
        })
    return out


def _find_assignment(assignment_id: str) -> dict | None:
    if not assignment_id:
        return None
    try:
        resp = (incidents_svc._client().table("truck_assignments")
                .select("id,driver_id,imei,truck_id,assigned_at,"
                        "released_at,hold_for_attribution,hold_reason,"
                        "hold_until")
                .eq("id", assignment_id)
                .limit(1)
                .execute())
    except Exception:
        log.exception("_find_assignment failed for %s", assignment_id)
        return None
    rows = resp.data or []
    if not rows:
        return None
    row = rows[0]
    return {
        "assignment_id":        row["id"],
        "driver_id":            row.get("driver_id"),
        "imei":                 row.get("imei") or "",
        "truck_id":             row.get("truck_id") or "",
        "assigned_at":          _parse_dt(row.get("assigned_at")),
        "released_at":          _parse_dt(row.get("released_at")),
        "hold_for_attribution": bool(row.get("hold_for_attribution")),
        "hold_reason":          row.get("hold_reason") or "",
        "hold_until":           _parse_dt(row.get("hold_until")),
    }


def _resolve_assignment_for_imei(imei: str,
                                 trip_start: str | None = None,
                                 trip_end: str | None = None) -> dict | None:
    """Find the assignment that a trip belongs to, by IMEI.

    Three-tier lookup:
      1. An OPEN assignment (released_at IS NULL) for the device.
      2. A released assignment whose window overlaps the trip window.
      3. The most recent assignment for the device, regardless of state.
    """
    imei = (imei or "").strip()
    if not imei:
        log.warning("_resolve_assignment_for_imei: called with empty imei")
        return None

    log.info(
        "_resolve_assignment_for_imei: resolving imei=%r trip_start=%r "
        "trip_end=%r",
        imei, trip_start, trip_end,
    )

    client = incidents_svc._client()

    def _z(dt: datetime | None) -> str | None:
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Open assignment (released_at is NULL).
    try:
        resp = (client.table("truck_assignments")
                .select("id,driver_id,imei,truck_id,assigned_at,"
                        "released_at,hold_for_attribution,hold_reason,"
                        "hold_until")
                .eq("imei", imei)
                .is_("released_at", "null")
                .order("assigned_at", desc=True)
                .limit(1)
                .execute())
        rows = resp.data or []
        if rows:
            row = rows[0]
            return {
                "assignment_id":        row["id"],
                "driver_id":            row.get("driver_id"),
                "imei":                 row.get("imei") or "",
                "truck_id":             row.get("truck_id") or "",
                "assigned_at":          _parse_dt(row.get("assigned_at")),
                "released_at":          _parse_dt(row.get("released_at")),
                "hold_for_attribution": bool(row.get("hold_for_attribution")),
                "hold_reason":          row.get("hold_reason") or "",
                "hold_until":           _parse_dt(row.get("hold_until")),
            }
    except Exception:
        log.exception("_resolve_assignment_for_imei: open lookup failed")

    # 2. Windowed lookup.
    try:
        builder = (client.table("truck_assignments")
                   .select("id,driver_id,imei,truck_id,assigned_at,"
                           "released_at,hold_for_attribution,hold_reason,"
                           "hold_until")
                   .eq("imei", imei))
        ts = _parse_dt(trip_start) if trip_start else None
        te = _parse_dt(trip_end)   if trip_end   else None
        if ts is not None:
            builder = builder.lte("assigned_at", _z(te or ts))
            builder = builder.or_(
                f"released_at.is.null,released_at.gte.{_z(ts)}"
            )
        resp = (builder.order("assigned_at", desc=True)
                .limit(1)
                .execute())
        rows = resp.data or []
        if rows:
            row = rows[0]
            return {
                "assignment_id":        row["id"],
                "driver_id":            row.get("driver_id"),
                "imei":                 row.get("imei") or "",
                "truck_id":             row.get("truck_id") or "",
                "assigned_at":          _parse_dt(row.get("assigned_at")),
                "released_at":          _parse_dt(row.get("released_at")),
                "hold_for_attribution": bool(row.get("hold_for_attribution")),
                "hold_reason":          row.get("hold_reason") or "",
                "hold_until":           _parse_dt(row.get("hold_until")),
            }
    except Exception:
        log.exception("_resolve_assignment_for_imei: windowed lookup failed")

    # 3. Last resort — most recent assignment for the IMEI.
    try:
        resp = (client.table("truck_assignments")
                .select("id,driver_id,imei,truck_id,assigned_at,"
                        "released_at,hold_for_attribution,hold_reason,"
                        "hold_until")
                .eq("imei", imei)
                .order("assigned_at", desc=True)
                .limit(1)
                .execute())
        rows = resp.data or []
        if rows:
            row = rows[0]
            log.warning(
                "_resolve_assignment_for_imei: falling back to most "
                "recent assignment %s for imei %s (no open, no window match) — "
                "released_at=%s assigned_at=%s",
                row["id"], imei, row.get("released_at"),
                row.get("assigned_at"),
            )
            return {
                "assignment_id":        row["id"],
                "driver_id":            row.get("driver_id"),
                "imei":                 row.get("imei") or "",
                "truck_id":             row.get("truck_id") or "",
                "assigned_at":          _parse_dt(row.get("assigned_at")),
                "released_at":          _parse_dt(row.get("released_at")),
                "hold_for_attribution": bool(row.get("hold_for_attribution")),
                "hold_reason":          row.get("hold_reason") or "",
                "hold_until":           _parse_dt(row.get("hold_until")),
            }
    except Exception:
        log.exception("_resolve_assignment_for_imei: fallback lookup failed")

    # 4. Delegate to the service-layer resolver.
    try:
        from services import drivers as _drivers_svc
        _resolved = _drivers_svc.resolve_trip_assignment(
            imei,
            _parse_dt(trip_start) if trip_start else None,
            trip_end=_parse_dt(trip_end) if trip_end else None,
        )
        if _resolved and _resolved.get("assignment_id"):
            log.info(
                "_resolve_assignment_for_imei: service-layer resolver "
                "found assignment %s for imei %s",
                _resolved["assignment_id"], imei,
            )
            return {
                "assignment_id":        _resolved["assignment_id"],
                "driver_id":            _resolved.get("driver_id"),
                "imei":                 _resolved.get("imei") or imei,
                "truck_id":             _resolved.get("truck_id") or "",
                "assigned_at":          _parse_dt(_resolved.get("assigned_at")),
                "released_at":          _parse_dt(_resolved.get("released_at")),
                "hold_for_attribution": bool(_resolved.get("hold_for_attribution")),
                "hold_reason":          _resolved.get("hold_reason") or "",
                "hold_until":           _parse_dt(_resolved.get("hold_until")),
            }
    except Exception:
        log.exception("_resolve_assignment_for_imei: service-layer resolver failed")

    log.warning(
        "_resolve_assignment_for_imei: ALL paths returned None for imei=%r "
        "trip_start=%r trip_end=%r — the IMEI has no truck_assignments rows, "
        "or the lookup is being passed the wrong IMEI",
        imei, trip_start, trip_end,
    )

    return None


def _driver_name(driver_id: str | None) -> str:
    if not driver_id:
        return ""
    d = drivers_svc.get_driver(driver_id)
    return (d or {}).get("full_name") or ""


def _truck_display(imei: str | None, fallback: str = "") -> str:
    if not imei:
        return fallback
    dev = lookup_device(imei)
    return (dev or {}).get("deviceName") or fallback or imei


def _resolve_identities_batch(incidents: list[dict]) -> dict[str, dict]:
    """Batch-resolve driver/truck identity for a list of incidents."""
    if not incidents:
        return {}

    need_assignment = any(
        not (i.get("driver_id") and i.get("imei")) for i in incidents
    )

    assignment_ids = set()
    if need_assignment:
        assignment_ids = {
            i.get("assignment_id") for i in incidents
            if i.get("assignment_id")
        }

    assignments_by_id: dict[str, dict] = {}
    if assignment_ids:
        try:
            resp = (incidents_svc._client().table("truck_assignments")
                    .select("id,driver_id,imei,truck_id")
                    .in_("id", list(assignment_ids))
                    .execute())
            for row in (resp.data or []):
                assignments_by_id[row["id"]] = row
        except Exception:
            log.exception(
                "_resolve_identities_batch: assignment fetch failed"
            )

    driver_ids = set()
    for inc in incidents:
        if inc.get("driver_id") and not inc.get("driver_name"):
            driver_ids.add(inc["driver_id"])
        a = assignments_by_id.get(inc.get("assignment_id") or "")
        if a and a.get("driver_id") and not inc.get("driver_name"):
            driver_ids.add(a["driver_id"])

    driver_names: dict[str, str] = {}
    if driver_ids:
        try:
            resp = (incidents_svc._client().table("drivers")
                    .select("id,full_name")
                    .in_("id", list(driver_ids))
                    .execute())
            for row in (resp.data or []):
                driver_names[row["id"]] = row.get("full_name") or ""
        except Exception:
            log.exception(
                "_resolve_identities_batch: driver fetch failed"
            )

    out: dict[str, dict] = {}
    for inc in incidents:
        own_driver_id   = inc.get("driver_id")
        own_driver_name = (inc.get("driver_name") or "").strip()
        own_imei        = inc.get("imei") or ""
        own_truck_id    = inc.get("truck_id") or ""
        assignment      = assignments_by_id.get(inc.get("assignment_id") or "")

        driver_id = own_driver_id or (assignment or {}).get("driver_id")
        imei      = own_imei      or (assignment or {}).get("imei") or ""
        truck_id  = own_truck_id  or (assignment or {}).get("truck_id") or ""

        driver_name = own_driver_name or driver_names.get(driver_id or "", "")
        truck_display = _truck_display(imei, truck_id)

        out[inc["id"]] = {
            "driver_id":     driver_id,
            "driver_name":   driver_name,
            "truck_id":      truck_id,
            "truck_display": truck_display,
        }
    return out


def _resolve_incident_identity(incident: dict) -> tuple[str, str, str, str]:
    """Resolve (driver_id, driver_name, truck_id, truck_display)."""
    own_driver_id = incident.get("driver_id")
    own_imei      = incident.get("imei")
    own_truck_id  = incident.get("truck_id") or ""

    assignment = None
    if incident.get("assignment_id"):
        try:
            assignment = _find_assignment(incident["assignment_id"])
        except Exception:
            log.exception(
                "_resolve_incident_identity: assignment lookup failed "
                "for %s", incident.get("assignment_id")
            )

    driver_id = own_driver_id or (assignment or {}).get("driver_id")
    imei      = own_imei      or (assignment or {}).get("imei") or ""
    truck_id  = own_truck_id  or (assignment or {}).get("truck_id") or ""

    driver_name = _driver_name(driver_id) if driver_id else ""
    truck_display = _truck_display(imei, truck_id)

    return driver_id, driver_name, truck_id, truck_display


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------

@bp.route("/")
@login_required
def index():
    _require_view()

    truck_q     = (request.args.get("truck") or "").strip()
    driver_q    = (request.args.get("driver") or "").strip()
    itype       = (request.args.get("type") or "").strip()
    location_id = (request.args.get("location_id") or "").strip()
    begin_s     = (request.args.get("begin") or "").strip()
    end_s       = (request.args.get("end") or "").strip()

    begin = _parse_dt(begin_s)
    end   = _parse_dt_day_end(end_s)

    try:
        page = max(1, int(request.args.get("page", "1")))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(request.args.get("per_page", "10"))
    except (TypeError, ValueError):
        per_page = 10
    if per_page not in (10, 25, 50, 100):
        per_page = 10
    offset = (page - 1) * per_page

    driver_id = None
    if driver_q:
        d = drivers_svc.find_driver_by_name(driver_q)
        driver_id = d["id"] if d else "__no_match__"

    if driver_id == "__no_match__":
        rows, total = [], 0
    else:
        rows, total = incidents_svc.list_recent(
            truck_id=truck_q or None,
            driver_id=driver_id,
            incident_type=(itype if itype in incidents_svc.INCIDENT_TYPES else None),
            location_id=(location_id or None),
            begin=begin,
            end=end,
            limit=per_page,
            offset=offset,
            return_total=True,
        )

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages
        offset = (page - 1) * per_page
        # Re-fetch the rows for the clamped page — the first fetch
        # used the out-of-range offset and came back empty, which
        # left the table showing "no results" while the counter
        # showed the real total.
        if driver_id == "__no_match__":
            rows = []
        else:
            rows, total = incidents_svc.list_recent(
                truck_id=truck_q or None,
                driver_id=driver_id,
                incident_type=(itype if itype in incidents_svc.INCIDENT_TYPES else None),
                location_id=(location_id or None),
                begin=begin,
                end=end,
                limit=per_page,
                offset=offset,
                return_total=True,
            )

    identities = _resolve_identities_batch(rows)
    for r in rows:
        info = identities.get(r["id"])
        if info:
            r["driver_id"]     = info["driver_id"]
            r["driver_name"]   = info["driver_name"]
            r["truck_id"]      = info["truck_id"]
            r["truck_display"] = info["truck_display"]

    return render_template(
        "incidents/list.html",
        rows=rows,
        filters={
            "truck":       truck_q,
            "driver":      driver_q,
            "type":        itype,
            "location_id": location_id,
            "begin":       begin_s,
            "end":         end_s,
        },
        incident_types=incidents_svc.INCIDENT_TYPES,
        locations=incidents_svc.list_locations(active_only=False),
        is_admin=_is_admin(),
        can_report=_has_report(),
        can_edit=_has_edit(),
        can_manage_codes=_has_manage_codes(),
        can_manage_locations=_has_manage_locations(),
        page=page,
        per_page=per_page,
        total=total,
        total_pages=total_pages,
    )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@bp.route("/report", methods=["GET", "POST"])
@login_required
def report():
    _require_report()
    if request.method == "POST":
        return _handle_report_post()

    assignment_id = (request.args.get("assignment_id") or "").strip()
    assignments   = _open_and_held_assignments()

    prefill = None
    if assignment_id:
        prefill = _find_assignment(assignment_id)
        if prefill and not any(
            a["assignment_id"] == assignment_id for a in assignments
        ):
            dev = lookup_device(prefill["imei"])
            prefill["truck_display"] = (
                (dev or {}).get("deviceName")
                or prefill["truck_id"]
                or prefill["imei"]
            )
            prefill["driver_name"] = _driver_name(prefill["driver_id"])

    type_hint = (request.args.get("incident_type_hint") or "").strip()
    if type_hint not in incidents_svc.INCIDENT_TYPES:
        type_hint = ""

    return render_template(
        "incidents/report.html",
        assignments=assignments,
        prefill=prefill,
        incident_types=incidents_svc.INCIDENT_TYPES,
        severities=incidents_svc.SEVERITIES,
        tyre_positions=incidents_svc.TYRE_POSITIONS,
        tyre_sides=incidents_svc.TYRE_SIDES,
        tyre_damages=incidents_svc.TYRE_DAMAGES,
        tyre_layout=incidents_svc.tyre_layout(),
        quantity_max=incidents_svc.QUANTITY_MAX,
        breakdown_issues=incidents_svc.list_breakdown_issues(active_only=True),
        locations=incidents_svc.list_locations(active_only=True),
        return_to=(request.args.get("return_to") or "").strip(),
        type_hint=type_hint,
    )


def _handle_report_post():
    assignment_id = (request.form.get("assignment_id") or "").strip()
    if not assignment_id:
        flash("Please pick an assignment.", "error")
        return redirect(url_for("incidents.report"))

    assignment = _find_assignment(assignment_id)
    if not assignment:
        flash("That assignment no longer exists.", "error")
        return redirect(url_for("incidents.report"))

    incident_type = (request.form.get("incident_type") or "").strip()
    if incident_type not in incidents_svc.INCIDENT_TYPES:
        flash("Please choose an incident type.", "error")
        return redirect(url_for("incidents.report",
                                assignment_id=assignment_id))

    severity   = (request.form.get("severity") or "").strip() or None
    issue_code = (request.form.get("issue_code") or "").strip() or None
    notes      = (request.form.get("notes") or "").strip() or None
    location_id = (request.form.get("location_id") or "").strip() or None

    quantity = None
    of_events = None
    if incident_type == "out_of_fuel":
        raw_q = (request.form.get("quantity") or "").strip()
        try:
            quantity = int(raw_q) if raw_q else None
        except (TypeError, ValueError):
            quantity = None
        of_events = _extract_out_of_fuel_events_from_form()

    tyre_details = None
    if incident_type == "tyres_damaged":
        tyre_details = _extract_tyre_details_from_form()

    if incident_type == "breakdown":
        codes = request.form.getlist("issue_code[]")
        locs  = request.form.getlist("location_id[]")
        if not codes and not locs:
            single_code = (request.form.get("issue_code") or "").strip()
            single_loc  = (request.form.get("location_id") or "").strip()
            if single_code or single_loc:
                codes = [single_code]
                locs  = [single_loc]
        n = max(len(codes), len(locs))
        pairs: list[dict] = []
        for i in range(n):
            c = (codes[i] if i < len(codes) else "").strip()
            l = (locs[i]  if i < len(locs)  else "").strip()
            if not c and not l:
                continue
            pairs.append({"issue_code": c, "location_id": l})
        _trip_end = None
        _raw_te = (request.form.get("trip_end_at_report") or "").strip()
        if _raw_te:
            _trip_end = _parse_dt(_raw_te)
        try:
            created = incidents_svc.create_breakdown_batch(
                assignment_id=assignment["assignment_id"],
                truck_id=assignment["truck_id"],
                imei=assignment["imei"],
                driver_id=assignment["driver_id"],
                pairs=pairs,
                notes=notes,
                reported_by=_caller_id(),
                trip_end_at_report=_trip_end,
            )
        except incidents_svc.IncidentError as exc:
            flash(str(exc), "error")
            return redirect(url_for("incidents.report",
                                    assignment_id=assignment_id))

        for inc in created:
            audit.record(
                "incident.report",
                target=inc["truck_id"] or inc["imei"] or inc["id"],
                detail=(f"type=breakdown, "
                        f"driver={inc['driver_id']}, "
                        f"assignment={assignment_id}"),
                meta={"incident_id": inc["id"],
                      "assignment_id": assignment_id,
                      "incident_type": "breakdown",
                      "issue_code":   inc.get("issue_code") or None,
                      "location_id":  inc.get("location_id"),
                      "location_text": inc.get("location_text") or None,
                      "driver_id":    inc.get("driver_id")},
                severity="warning",
            )

        n_created = len(created)
        truck_label = _truck_display(assignment["imei"],
                                     assignment["truck_id"])
        held = bool(created and created[0].get("hold_applied", True))
        if n_created == 1:
            flash(f"1 breakdown logged for {truck_label}."
                  + (" Attribution held until the trip ends." if held else ""),
                  "success")
        else:
            flash(f"{n_created} breakdowns logged for {truck_label}."
                  + (" Attribution held until the trip ends." if held else ""),
                  "success")
        return_to = (request.form.get("return_to") or "").strip()
        if return_to.startswith("/") and not return_to.startswith("//"):
            return redirect(return_to)
        return redirect(url_for("incidents.detail",
                                incident_id=created[0]["id"]))

    _trip_end = None
    _raw_te = (request.form.get("trip_end_at_report") or "").strip()
    if _raw_te:
        _trip_end = _parse_dt(_raw_te)
    try:
        incident = incidents_svc.create_incident(
            assignment_id=assignment["assignment_id"],
            truck_id=assignment["truck_id"],
            imei=assignment["imei"],
            incident_type=incident_type,
            driver_id=assignment["driver_id"],
            severity=severity,
            issue_code=issue_code,
            quantity=quantity,
            out_of_fuel_events=of_events,
            tyre_details=tyre_details,
            location_id=location_id,
            notes=notes,
            reported_by=_caller_id(),
            trip_end_at_report=_trip_end,
        )
    except incidents_svc.IncidentError as exc:
        flash(str(exc), "error")
        return redirect(url_for("incidents.report",
                                assignment_id=assignment_id))

    audit.record(
        "incident.report",
        target=incident["truck_id"] or incident["imei"] or incident["id"],
        detail=(f"type={incident_type}, driver={incident['driver_id']}, "
                f"assignment={assignment_id}"),
        meta={"incident_id": incident["id"],
              "assignment_id": assignment_id,
              "incident_type": incident_type,
              "severity":     incident.get("severity") or None,
              "issue_code":   incident.get("issue_code") or None,
              "quantity":     incident.get("quantity"),
              "tyre_details": incident.get("tyre_details") or [],
              "location_id":  incident.get("location_id"),
              "location_text": incident.get("location_text") or None,
              "driver_id":    incident.get("driver_id")},
        severity=("warning"
                  if incident_type in ("accident", "breakdown")
                  else "info"),
    )

    if incident.get("hold_applied", True):
        flash(
            f"Incident logged for "
            f"{_truck_display(assignment['imei'], assignment['truck_id'])}. "
            f"Attribution held until the trip ends.",
            "success",
        )
    else:
        flash(
            f"Incident logged for "
            f"{_truck_display(assignment['imei'], assignment['truck_id'])}.",
            "success",
        )
    return_to = (request.form.get("return_to") or "").strip()
    if return_to.startswith("/") and not return_to.startswith("//"):
        return redirect(return_to)
    return redirect(url_for("incidents.detail",
                            incident_id=incident["id"]))


# ---------------------------------------------------------------------------
# Detail + edit
# ---------------------------------------------------------------------------

@bp.route("/<incident_id>")
@login_required
def detail(incident_id):
    _require_view()
    incident = incidents_svc.get_incident(incident_id)
    if not incident:
        flash("Incident not found.", "error")
        return redirect(url_for("incidents.index"))

    drv_id, drv_name, truck_id, truck_display = _resolve_incident_identity(incident)
    incident["driver_id"]     = drv_id
    incident["driver_name"]   = drv_name
    incident["truck_id"]      = truck_id
    incident["truck_display"] = truck_display

    assignment = _find_assignment(incident["assignment_id"]) or {}

    return render_template(
        "incidents/detail.html",
        incident=incident,
        assignment=assignment,
        is_admin=_is_admin(),
        can_edit=_has_edit(),
        severities=incidents_svc.SEVERITIES,
        tyre_positions=incidents_svc.TYRE_POSITIONS,
        tyre_sides=incidents_svc.TYRE_SIDES,
        tyre_damages=incidents_svc.TYRE_DAMAGES,
        tyre_layout=incidents_svc.tyre_layout(),
        quantity_max=incidents_svc.QUANTITY_MAX,
        breakdown_issues=incidents_svc.list_breakdown_issues(
            active_only=False),
        locations=incidents_svc.list_locations(active_only=False),
    )


@bp.route("/<incident_id>/edit", methods=["POST"])
@login_required
def edit(incident_id):
    _require_edit()
    existing = incidents_svc.get_incident(incident_id)
    if not existing:
        flash("Incident not found.", "error")
        return redirect(url_for("incidents.index"))

    fields: dict = {}
    if existing["incident_type"] == "accident":
        fields["severity"] = (request.form.get("severity") or "").strip() or None
    if existing["incident_type"] == "breakdown":
        fields["issue_code"] = (request.form.get("issue_code") or "").strip() or None
    if existing["incident_type"] == "out_of_fuel":
        raw_q = (request.form.get("quantity") or "").strip()
        try:
            fields["quantity"] = int(raw_q) if raw_q else None
        except (TypeError, ValueError):
            fields["quantity"] = None
        fields["out_of_fuel_events"] = _extract_out_of_fuel_events_from_form()
    if existing["incident_type"] == "tyres_damaged":
        fields["tyre_details"] = _extract_tyre_details_from_form()
    fields["notes"]       = (request.form.get("notes") or "").strip() or None
    fields["location_id"] = (request.form.get("location_id") or "").strip() or None

    try:
        updated = incidents_svc.update_incident(incident_id, **fields)
    except incidents_svc.IncidentError as exc:
        flash(str(exc), "error")
        return redirect(url_for("incidents.detail",
                                incident_id=incident_id))

    audit.record_diff(
        "incident.update",
        target=updated["truck_id"] or updated["imei"] or updated["id"],
        before=existing, after=updated,
        meta={"incident_id": incident_id},
    )
    flash("Incident updated.", "success")
    return redirect(url_for("incidents.detail", incident_id=incident_id))


@bp.route("/<incident_id>/add-sibling", methods=["POST"])
@login_required
def add_sibling(incident_id):
    """Create one new breakdown row that inherits the parent's identity."""
    _require_edit()
    parent = incidents_svc.get_incident(incident_id)
    if not parent:
        return jsonify({"error": "Incident not found."}), 404

    if request.is_json:
        body = request.get_json(silent=True) or {}
        issue_code  = (body.get("issue_code") or "").strip() or None
        location_id = (body.get("location_id") or "").strip() or None
        notes       = body.get("notes")
    else:
        issue_code  = (request.form.get("issue_code") or "").strip() or None
        location_id = (request.form.get("location_id") or "").strip() or None
        notes       = request.form.get("notes")

    try:
        incident = incidents_svc.create_sibling_incident(
            incident_id,
            issue_code=issue_code,
            location_id=location_id,
            notes=notes,
            reported_by=_caller_id(),
        )
    except incidents_svc.IncidentError as exc:
        return jsonify({"error": str(exc)}), 400

    audit.record(
        "incident.report",
        target=(incident["truck_id"] or incident["imei"]
                or incident["id"]),
        detail=(f"type=breakdown (sibling of {incident_id}), "
                f"driver={incident['driver_id']}, "
                f"assignment={incident['assignment_id']}"),
        meta={"incident_id": incident["id"],
              "parent_incident_id": incident_id,
              "assignment_id": incident["assignment_id"],
              "incident_type": "breakdown",
              "issue_code":   incident.get("issue_code") or None,
              "location_id":  incident.get("location_id"),
              "location_text": incident.get("location_text") or None,
              "driver_id":    incident.get("driver_id")},
        severity="warning",
    )

    return jsonify({"incident": {
        "id":                 incident["id"],
        "incident_type":      incident["incident_type"],
        "severity":           incident["severity"],
        "issue_code":         incident["issue_code"],
        "issue_label":        incident.get("issue_label") or "",
        "quantity":           incident["quantity"],
        "out_of_fuel_events": incident.get("out_of_fuel_events") or [],
        "tyre_details":       incident["tyre_details"],
        "location_id":        incident["location_id"],
        "location_text":      incident["location_text"],
        "notes":              incident["notes"],
        "reported_at":        (incident["reported_at"].isoformat()
                               if incident.get("reported_at") else None),
    }})


@bp.route("/inline-create", methods=["POST"])
@login_required
def inline_create():
    """Create one incident from the preview page without navigating.

    JSON body:
      {
        "assignment_id": "..."        (optional — if omitted, resolved
                                       from imei + trip window),
        "imei":          "...",
        "trip_start":    "ISO",
        "trip_end":      "ISO",
        "truck_id":      "...",       (fallback when unassigned)
        "incident_type": "accident|breakdown|out_of_fuel|tyres_damaged",
        "severity":      "minor|major"           (accident only),
        "issue_code":    "...",                  (breakdown only)
        "location_id":   "...",
        "notes":         "...",
        "quantity":      N,                      (out_of_fuel only)
        "out_of_fuel_events": [{occurred_at, location_id}, ...],
        "tyre_details":  [{position, side, damage}, ...]
      }

    An unassigned truck can still have incidents recorded against it:
    when no assignment resolves, the incident is created with
    assignment_id=NULL and the truck_id/imei from the payload.
    """
    _require_report()
    body = request.get_json(silent=True) or {}
    assignment_id = (body.get("assignment_id") or "").strip()
    imei          = (body.get("imei") or "").strip()
    payload_truck_id = (body.get("truck_id") or "").strip()

    assignment = None
    if assignment_id:
        assignment = _find_assignment(assignment_id)

    if not assignment and imei:
        assignment = _resolve_assignment_for_imei(
            imei,
            trip_start=(body.get("trip_start") or "").strip() or None,
            trip_end=(body.get("trip_end") or "").strip() or None,
        )

    if assignment:
        assignment_id = assignment["assignment_id"]
    else:
        assignment_id = ""

    # Need at least one identifier: either an assignment (already
    # checked above) or the payload's imei/truck_id so the incident
    # still carries the truck it was reported against.
    if not assignment and not imei and not payload_truck_id:
        return jsonify({
            "error": ("Could not resolve an assignment for this trip. "
                      "Pass assignment_id, or imei with an active "
                      "assignment.")
        }), 400

    incident_type = (body.get("incident_type") or "").strip()
    if incident_type not in incidents_svc.INCIDENT_TYPES:
        return jsonify({"error": "Unknown incident type."}), 400

    severity    = (body.get("severity") or "").strip() or None
    issue_code  = (body.get("issue_code") or "").strip() or None
    location_id = (body.get("location_id") or "").strip() or None
    notes       = body.get("notes")

    quantity   = None
    of_events  = None
    if incident_type == "out_of_fuel":
        try:
            quantity = int(body.get("quantity")) if body.get("quantity") is not None else None
        except (TypeError, ValueError):
            quantity = None
        of_events = body.get("out_of_fuel_events") or []

    tyre_details = None
    if incident_type == "tyres_damaged":
        tyre_details = body.get("tyre_details") or []

    def _assigned(field, fallback):
        """Value from the resolved assignment, else the payload fallback."""
        if assignment:
            return assignment.get(field)
        return fallback

    truck_id  = _assigned("truck_id",  payload_truck_id)
    eff_imei  = _assigned("imei",      imei)
    driver_id = _assigned("driver_id", None)

    if incident_type == "breakdown":
        raw_pairs = body.get("pairs") or []
        pairs: list[dict] = []
        for p in raw_pairs:
            if not isinstance(p, dict):
                continue
            c = (p.get("issue_code") or "").strip()
            l = (p.get("location_id") or "").strip()
            if not c and not l:
                continue
            pairs.append({"issue_code": c, "location_id": l})
        _trip_end_dt = _parse_dt(body.get("trip_end") or "")
        try:
            created = incidents_svc.create_breakdown_batch(
                assignment_id=assignment_id,
                truck_id=truck_id,
                imei=eff_imei,
                driver_id=driver_id,
                pairs=pairs,
                notes=notes,
                reported_by=_caller_id(),
                trip_end_at_report=_trip_end_dt,
            )
        except incidents_svc.IncidentError as exc:
            return jsonify({"error": str(exc)}), 400

        for inc in created:
            audit.record(
                "incident.report",
                target=(inc["truck_id"] or inc["imei"] or inc["id"]),
                detail=(f"type=breakdown, "
                        f"driver={inc['driver_id']}, "
                        f"assignment={assignment_id or '(unassigned)'} "
                        f"(inline from preview)"),
                meta={"incident_id": inc["id"],
                      "assignment_id": assignment_id or None,
                      "incident_type": "breakdown",
                      "issue_code":   inc.get("issue_code") or None,
                      "location_id":  inc.get("location_id"),
                      "location_text": inc.get("location_text") or None,
                      "driver_id":    inc.get("driver_id")},
                severity="warning",
            )

        return jsonify({"incidents": [
            {
                "id":                 inc["id"],
                "incident_type":      inc["incident_type"],
                "severity":           inc["severity"],
                "issue_code":         inc["issue_code"],
                "issue_label":        inc.get("issue_label") or "",
                "quantity":           inc["quantity"],
                "out_of_fuel_events": inc.get("out_of_fuel_events") or [],
                "tyre_details":       inc["tyre_details"],
                "location_id":        inc["location_id"],
                "location_text":      inc["location_text"],
                "notes":              inc["notes"],
                "reported_at":        (inc["reported_at"].isoformat()
                                       if inc.get("reported_at") else None),
            }
            for inc in created
        ]})

    # stamp the trip window the incident belongs to. the preview
    # carries `trip_end` in the payload — pass it through so
    # list_for_report can disambiguate between trips on the same imei.
    _trip_end_dt = _parse_dt(body.get("trip_end") or "")
    try:
        incident = incidents_svc.create_incident(
            assignment_id=assignment_id,
            truck_id=truck_id,
            imei=eff_imei,
            incident_type=incident_type,
            driver_id=driver_id,
            severity=severity,
            issue_code=issue_code,
            quantity=quantity,
            out_of_fuel_events=of_events,
            tyre_details=tyre_details,
            location_id=location_id,
            notes=notes,
            reported_by=_caller_id(),
            trip_end_at_report=_trip_end_dt,
        )
    except incidents_svc.IncidentError as exc:
        return jsonify({"error": str(exc)}), 400

    audit.record(
        "incident.report",
        target=(incident["truck_id"] or incident["imei"]
                or incident["id"]),
        detail=(f"type={incident_type}, "
                f"driver={incident['driver_id']}, "
                f"assignment={assignment_id or '(unassigned)'} "
                f"(inline from preview)"),
        meta={"incident_id": incident["id"],
              "assignment_id": assignment_id or None,
              "incident_type": incident_type,
              "severity":     incident.get("severity") or None,
              "issue_code":   incident.get("issue_code") or None,
              "quantity":     incident.get("quantity"),
              "tyre_details": incident.get("tyre_details") or [],
              "location_id":  incident.get("location_id"),
              "location_text": incident.get("location_text") or None,
              "driver_id":    incident.get("driver_id")},
        severity=("warning"
                  if incident_type in ("accident", "breakdown")
                  else "info"),
    )

    return jsonify({"incident": {
        "id":                 incident["id"],
        "incident_type":      incident["incident_type"],
        "severity":           incident["severity"],
        "issue_code":         incident["issue_code"],
        "issue_label":        incident.get("issue_label") or "",
        "quantity":           incident["quantity"],
        "out_of_fuel_events": incident.get("out_of_fuel_events") or [],
        "tyre_details":       incident["tyre_details"],
        "location_id":        incident["location_id"],
        "location_text":      incident["location_text"],
        "notes":              incident["notes"],
        "reported_at":        (incident["reported_at"].isoformat()
                               if incident.get("reported_at") else None),
    }})


@bp.route("/<incident_id>/delete", methods=["POST"])
@login_required
def delete(incident_id):
    """Delete one incident row."""
    _require_edit()
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    try:
        summary = incidents_svc.delete_incident(incident_id)
    except incidents_svc.IncidentError as exc:
        if wants_json:
            return jsonify({"error": str(exc)}), 404
        flash(str(exc), "error")
        return redirect(request.referrer or url_for("incidents.index"))

    audit.record(
        "incident.delete",
        target=(summary["truck_id"] or summary["imei"]
                or summary["id"]),
        detail=(f"type={summary['incident_type']}, "
                f"assignment={summary['assignment_id']}"),
        meta={"incident_id": summary["id"],
              "assignment_id": summary["assignment_id"],
              "incident_type": summary["incident_type"]},
        severity="warning",
    )

    if wants_json:
        return jsonify({"deleted": summary})
    flash("Incident deleted.", "success")
    return redirect(request.referrer or url_for("incidents.index"))


# ---------------------------------------------------------------------------
# Admin — breakdown issue codes
# ---------------------------------------------------------------------------

@bp.route("/breakdown-issues", methods=["GET", "POST"])
@login_required
def breakdown_issues():
    _require_manage_codes()

    if request.method == "POST":
        action = (request.form.get("action") or "save").strip()
        code   = (request.form.get("code") or "").strip().lower()
        label  = (request.form.get("label") or "").strip()

        try:
            if action == "toggle":
                new_active = request.form.get("active") == "1"
                updated = incidents_svc.set_breakdown_issue_active(
                    code, new_active)
                audit.record(
                    "incident.breakdown_issue.toggle",
                    target=updated["code"],
                    detail=f"active={updated['active']}",
                    meta={"code": updated["code"],
                          "active": updated["active"]},
                )
                flash(f"Issue {updated['code']!r} "
                      f"{'activated' if updated['active'] else 'deactivated'}.",
                      "success")
            else:
                updated = incidents_svc.upsert_breakdown_issue(
                    code=code, label=label, active=True,
                    created_by=_caller_id(),
                )
                audit.record(
                    "incident.breakdown_issue.save",
                    target=updated["code"],
                    detail=f"label={updated['label']!r}",
                    meta={"code": updated["code"],
                          "label": updated["label"]},
                )
                flash(f"Issue {updated['code']!r} saved.", "success")
        except incidents_svc.IncidentError as exc:
            flash(str(exc), "error")

        return redirect(url_for("incidents.breakdown_issues"))

    issues = incidents_svc.list_breakdown_issues(active_only=False, limit=500)
    return render_template(
        "incidents/breakdown_issues.html",
        issues=issues,
        is_admin=True,
    )


# ---------------------------------------------------------------------------
# Admin — locations
# ---------------------------------------------------------------------------

@bp.route("/locations", methods=["GET", "POST"])
@login_required
def locations():
    _require_manage_locations()

    if request.method == "POST":
        action = (request.form.get("action") or "save").strip()

        try:
            if action == "toggle":
                loc_id    = (request.form.get("location_id") or "").strip()
                new_active = request.form.get("active") == "1"
                updated = incidents_svc.set_location_active(
                    loc_id, new_active)
                audit.record(
                    "incident.location.toggle",
                    target=updated["name"],
                    detail=f"active={updated['active']}",
                    meta={"location_id": updated["id"],
                          "active": updated["active"]},
                )
                flash(f"Location {updated['name']!r} "
                      f"{'activated' if updated['active'] else 'deactivated'}.",
                      "success")
            else:
                name = (request.form.get("name") or "").strip()
                updated = incidents_svc.upsert_location(
                    name=name, active=True, created_by=_caller_id())
                audit.record(
                    "incident.location.save",
                    target=updated["name"],
                    detail=f"name={updated['name']!r}",
                    meta={"location_id": updated["id"],
                          "name": updated["name"]},
                )
                flash(f"Location {updated['name']!r} saved.", "success")
        except incidents_svc.IncidentError as exc:
            flash(str(exc), "error")

        return redirect(url_for("incidents.locations"))

    rows = incidents_svc.list_locations(active_only=False, limit=1000)
    return render_template(
        "incidents/locations.html",
        locations=rows,
        is_admin=True,
    )


# ---------------------------------------------------------------------------
# JSON APIs
# ---------------------------------------------------------------------------

@bp.route("/api/assignments")
@login_required
def api_assignments():
    _require_view()
    q = (request.args.get("q") or "").strip().lower()
    rows = _open_and_held_assignments(limit=500)
    if q:
        rows = [
            r for r in rows
            if q in (r["truck_display"] or "").lower()
            or q in (r["driver_name"] or "").lower()
            or q in (r["truck_id"] or "").lower()
            or q in (r["imei"] or "").lower()
        ]
    return jsonify([
        {
            "assignment_id":        r["assignment_id"],
            "truck_id":             r["truck_id"],
            "truck_display":        r["truck_display"],
            "driver_id":            r["driver_id"],
            "driver_name":          r["driver_name"],
            "hold_for_attribution": r["hold_for_attribution"],
            "released_at":          (r["released_at"].isoformat()
                                     if r["released_at"] else None),
        }
        for r in rows
    ])


@bp.route("/api/breakdown-issues")
@login_required
def api_breakdown_issues():
    _require_view()
    q = (request.args.get("q") or "").strip()
    rows = incidents_svc.list_breakdown_issues(
        q=q, active_only=True, limit=20)
    return jsonify([
        {"code": r["code"], "label": r["label"]}
        for r in rows
    ])


@bp.route("/api/locations")
@login_required
def api_locations():
    _require_view()
    q = (request.args.get("q") or "").strip()
    rows = incidents_svc.list_locations(
        q=q, active_only=True, limit=50)
    return jsonify([
        {"id": r["id"], "name": r["name"]}
        for r in rows
    ])


@bp.route("/api/incidents/<incident_id>")
@login_required
def api_incident(incident_id):
    """Return one incident as JSON, for in-place refresh after auto-save."""
    _require_view()
    incident = incidents_svc.get_incident(incident_id)
    if not incident:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "id":                 incident["id"],
        "incident_type":      incident["incident_type"],
        "severity":           incident["severity"],
        "issue_code":         incident["issue_code"],
        "issue_label":        incident.get("issue_label") or "",
        "quantity":           incident["quantity"],
        "out_of_fuel_events": incident.get("out_of_fuel_events") or [],
        "tyre_details":       incident["tyre_details"],
        "location_id":        incident["location_id"],
        "location_text":      incident["location_text"],
        "notes":              incident["notes"],
        "reported_at":        (incident["reported_at"].isoformat()
                               if incident.get("reported_at") else None),
    })