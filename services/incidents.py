"""
services/incidents.py — CRUD for structured incident records. v2.

Adds on top of v1:
  * quantity (1..10) for out-of-fuel
  * tyre_details jsonb (list of {position, side, damage})
  * location_id + location_text (managed list of locations)
  * incident_locations CRUD

Attribution is unchanged: reporting any incident sets a hold on the
assignment via drivers.apply_attribution_hold.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from services.supabase_client import admin_client


log = logging.getLogger(__name__)


INCIDENT_TYPES = ("accident", "breakdown", "out_of_fuel", "tyres_damaged")
SEVERITIES     = ("minor", "major")

# 9-axle truck layout:
#   Axle 1 (steer, FRONT)   — 1 tyre per side, positions 1–2, side='single'
#   Axles 2–3 (drive, HIPPO) — 2 tyres per side, positions 3–10
#   Axles 4–9 (trailer)      — 2 tyres per side, positions 11–34
# Total: 34 tyres.
TYRE_POSITIONS = tuple(range(1, 35))
TYRE_SIDES     = ("outer", "inner", "single")
TYRE_DAMAGES   = ("blast", "puncture", "worn")
QUANTITY_MAX   = 10


# Human-readable grouping, used by the picker template and the
# service-layer validation error messages.
TYRE_GROUP = {
    1:  "front",
    2:  "front",
    3:  "hippo", 4:  "hippo",
    5:  "hippo", 6:  "hippo",
    7:  "hippo", 8:  "hippo",
    9:  "hippo", 10: "hippo",
    11: "trailer", 12: "trailer", 13: "trailer", 14: "trailer",
    15: "trailer", 16: "trailer", 17: "trailer", 18: "trailer",
    19: "trailer", 20: "trailer", 21: "trailer", 22: "trailer",
    23: "trailer", 24: "trailer", 25: "trailer", 26: "trailer",
    27: "trailer", 28: "trailer", 29: "trailer", 30: "trailer",
    31: "trailer", 32: "trailer", 33: "trailer", 34: "trailer",
}


def tyre_layout():
    """Return the tyre layout grouped by axle and side.

    The structure is:
      [
        {
          "axle":  1,
          "group": "front",
          "label": "Axle 1 (Steer)",
          "tyres": [
            {"position": 1, "side": "single", "column": "left"},
            {"position": 2, "side": "single", "column": "right"},
          ],
        },
        {
          "axle":  2,
          "group": "hippo",
          "label": "Axle 2 (Drive 1)",
          "tyres": [
            {"position": 3, "side": "outer", "column": "left"},
            {"position": 4, "side": "inner", "column": "left"},
            {"position": 5, "side": "outer", "column": "right"},
            {"position": 6, "side": "inner", "column": "right"},
          ],
        },
        ...
      ]
    """
    layout = []
    pos = 1
    for axle in range(1, 10):
        if axle == 1:
            group = "front"
            label = "Axle 1 (Steer)"
            tyres = [
                {"position": 1, "side": "single", "column": "left"},
                {"position": 2, "side": "single", "column": "right"},
            ]
            pos = 3
        else:
            if axle <= 3:
                group = "hippo"
                label = f"Axle {axle} (Drive {axle - 1})"
            else:
                group = "trailer"
                label = f"Axle {axle} (Trailer {axle - 3})"
            # Numbering follows GBC's physical convention:
            #   Left side  — outer is the odd number, inner is even
            #                 (pos, pos+1)
            #   Right side — outer is the EVEN number, inner is odd
            #                 (pos+2 = inner, pos+3 = outer)
            # That's why 3=outer, 4=inner, 5=inner, 6=outer, 7=outer, …
            left_outer, left_inner   = pos,     pos + 1
            right_inner, right_outer = pos + 2, pos + 3
            pos += 4
            tyres = [
                {"position": left_outer,   "side": "outer", "column": "left"},
                {"position": left_inner,   "side": "inner", "column": "left"},
                {"position": right_inner,  "side": "inner", "column": "right"},
                {"position": right_outer,  "side": "outer", "column": "right"},
            ]
        layout.append({
            "axle":  axle,
            "group": group,
            "label": label,
            "tyres": tyres,
        })
    return layout


class IncidentError(RuntimeError):
    """Raised for validation / lookup failures the UI can show."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _client():
    return admin_client()


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    dt = _utc(dt)
    return dt.isoformat() if dt else None


def _blank(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _parse_dt(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return _utc(v)
    try:
        return _utc(datetime.fromisoformat(str(v).replace("Z", "+00:00")))
    except ValueError:
        return None


def _normalise_tyre_details(raw) -> list[dict] | None:
    """Coerce list of {position, side, damage} into a canonical list.

    Accepts either:
      * list of dicts (from the form / blueprint)
      * None / empty -> None

    The dedupe key is (position, side) — NOT position alone. An axle
    has two tyres (outer and inner) and both can be damaged; each is a
    distinct tyre. Position 4 outer and position 4 inner are two
    separate records.

    Rejects unknown side/damage strings, dedupes by (position, side)
    (later wins), and sorts by (position, side).
    """
    if not raw:
        return None
    by_key: dict[tuple[int, str], dict] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            pos = int(item.get("position"))
        except (TypeError, ValueError):
            continue
        if pos not in TYRE_POSITIONS:
            continue
        side   = (item.get("side") or "").strip().lower()
        damage = (item.get("damage") or "").strip().lower()
        if side not in TYRE_SIDES or damage not in TYRE_DAMAGES:
            raise IncidentError(
                f"Invalid side/damage for position {pos}: "
                f"side={side!r} damage={damage!r}. "
                f"Allowed sides: {TYRE_SIDES}. "
                f"Allowed damages: {TYRE_DAMAGES}."
            )
        # Side is position-dependent:
        #   positions 1–2  → side must be 'single' (steer axle)
        #   positions 3–34 → side must be 'outer' or 'inner'
        if pos in (1, 2):
            if side != "single":
                raise IncidentError(
                    f"Position {pos} is on the steer axle — side "
                    f"must be 'single', not {side!r}."
                )
        else:
            if side not in ("outer", "inner"):
                raise IncidentError(
                    f"Position {pos} is a drive/trailer tyre — side "
                    f"must be 'outer' or 'inner', not {side!r}."
                )
        by_key[(pos, side)] = {
            "position": pos, "side": side, "damage": damage,
        }
    if not by_key:
        return None
    # Sort by (position, side) so the stored order is deterministic.
    # Outer before inner within an axle.
    return [
        by_key[k] for k in sorted(
            by_key,
            key=lambda k: (k[0], 0 if k[1] == "outer" else 1),
        )
    ]


def _normalise_out_of_fuel_events(
        raw,
        *,
        trip_start: datetime | None = None,
        trip_end: datetime | None = None,
) -> list[dict]:
    """Coerce the out_of_fuel_events payload into a canonical list.

    Each event must have a valid ISO/parseable occurred_at, a resolved
    location_id, and (after this function) a location_text snapshot.
    Blanks are rejected. Trip-window bounds are enforced when provided.
    """
    if not raw:
        raise IncidentError(
            "Out of fuel requires at least one event (time and location)."
        )
    if not isinstance(raw, list):
        raise IncidentError(
            "out_of_fuel_events must be a list of {occurred_at, location_id}."
        )
    if len(raw) > QUANTITY_MAX:
        raise IncidentError(
            f"At most {QUANTITY_MAX} out-of-fuel events can be recorded."
        )

    cleaned: list[dict] = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise IncidentError(f"Event {i}: invalid payload.")
        loc_id = _blank(item.get("location_id"))
        if not loc_id:
            raise IncidentError(f"Event {i}: please pick a location.")

        raw_at = item.get("occurred_at")
        if raw_at in (None, ""):
            raise IncidentError(f"Event {i}: please pick a time.")
        if isinstance(raw_at, datetime):
            occurred_at = _utc(raw_at)
        else:
            try:
                occurred_at = _utc(
                    datetime.fromisoformat(str(raw_at).replace("Z", "+00:00"))
                )
            except ValueError:
                raise IncidentError(
                    f"Event {i}: '{raw_at}' is not a valid date/time."
                )

        if trip_start is not None and occurred_at < _utc(trip_start):
            raise IncidentError(
                f"Event {i}: occurred before the trip started."
            )
        if trip_end is not None and occurred_at > _utc(trip_end):
            raise IncidentError(
                f"Event {i}: occurred after the trip ended."
            )

        loc = get_location(loc_id)
        if not loc:
            raise IncidentError(f"Event {i}: location not found.")

        cleaned.append({
            "occurred_at":   occurred_at.isoformat(),
            "location_id":   loc["id"],
            "location_text": loc["name"],
        })

    # Sort chronologically so the display order is stable.
    cleaned.sort(key=lambda e: e["occurred_at"])
    return cleaned

# ---------------------------------------------------------------------------
# Breakdown issue labels — memoised so a list of 500 incidents doesn't
# do 500 label lookups.
# ---------------------------------------------------------------------------

_issue_label_cache: dict[str, str] = {}
_issue_label_cache_ts: float = 0.0
_ISSUE_LABEL_TTL_SECONDS = 300.0


def _issue_label_map(force_refresh: bool = False) -> dict[str, str]:
    """Return {code: label} for every breakdown issue.

    Memoised for 5 minutes so a page that renders many breakdown
    incidents pays one query, not N. `force_refresh=True` (used by
    the code-management routes) reloads immediately.
    """
    global _issue_label_cache, _issue_label_cache_ts
    import time as _time
    now = _time.monotonic()
    if (not force_refresh
            and _issue_label_cache
            and now - _issue_label_cache_ts < _ISSUE_LABEL_TTL_SECONDS):
        return _issue_label_cache

    try:
        resp = (_client().table("breakdown_issues")
                .select("code,label")
                .execute())
    except Exception:
        log.exception("_issue_label_map: query failed")
        # Preserve whatever we have rather than wiping the cache.
        return _issue_label_cache

    labels = {
        (r.get("code") or ""): (r.get("label") or "")
        for r in (resp.data or [])
    }
    _issue_label_cache = labels
    _issue_label_cache_ts = now
    return labels

def _row_to_incident(row: dict) -> dict:
    tyre_details = row.get("tyre_details")
    if not isinstance(tyre_details, list):
        tyre_details = []
    of_events = row.get("out_of_fuel_events")
    if not isinstance(of_events, list):
        of_events = []
    # Preserve the ISO string form, but make every event's shape
    # predictable so downstream templates never have to guard.
    normalised_of_events = []
    for ev in of_events:
        if not isinstance(ev, dict):
            continue
        normalised_of_events.append({
            "occurred_at":   ev.get("occurred_at") or "",
            "location_id":   ev.get("location_id"),
            "location_text": ev.get("location_text") or "",
        })
    # For breakdown incidents, look up the human-readable label so
    # templates never have to render the machine code. Cheap: the label
    # map is loaded once per call and can be memoised by the caller if
    # needed. On failure, fall back to the code.
    issue_code = row.get("issue_code") or ""
    issue_label = ""
    if issue_code:
        try:
            labels = _issue_label_map()
            issue_label = labels.get(issue_code) or issue_code
        except Exception:
            log.exception(
                "_row_to_incident: issue label lookup failed for %r",
                issue_code,
            )
            issue_label = issue_code

    return {
        "id":                 row.get("id"),
        "assignment_id":      row.get("assignment_id"),
        "driver_id":          row.get("driver_id"),
        "truck_id":           row.get("truck_id") or "",
        "imei":               row.get("imei") or "",
        "incident_type":      row.get("incident_type") or "",
        "severity":           row.get("severity") or "",
        "issue_code":         issue_code,
        "issue_label":        issue_label,
        "quantity":           row.get("quantity"),
        "out_of_fuel_events": normalised_of_events,
        "tyre_details":       tyre_details,
        "location_id":        row.get("location_id"),
        "location_text":      row.get("location_text") or "",
        "notes":              row.get("notes") or "",
        "reported_at":        _parse_dt(row.get("reported_at")),
        "reported_by":        row.get("reported_by"),
        "trip_end_at_report": _parse_dt(row.get("trip_end_at_report")),
        "created_at":         _parse_dt(row.get("created_at")),
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _validate(*, incident_type: str,
              severity: str | None,
              issue_code: str | None,
              quantity: int | None,
              tyre_details: list[dict] | None) -> dict:
    if incident_type not in INCIDENT_TYPES:
        raise IncidentError(f"Unknown incident type {incident_type!r}.")

    out = {
        "severity":     None,
        "issue_code":   None,
        "quantity":     None,
        "tyre_details": None,
    }

    if incident_type == "accident":
        if severity not in SEVERITIES:
            raise IncidentError("Accident requires a severity of "
                                "'minor' or 'major'.")
        out["severity"] = severity

    elif incident_type == "breakdown":
        code = _blank(issue_code)
        if not code:
            raise IncidentError("Breakdown requires an issue code.")
        out["issue_code"] = code

    elif incident_type == "out_of_fuel":
        if quantity is None:
            raise IncidentError(
                "Out of fuel requires a quantity between 1 and 10.")
        try:
            q = int(quantity)
        except (TypeError, ValueError):
            raise IncidentError("Quantity must be a whole number.")
        if q < 1 or q > QUANTITY_MAX:
            raise IncidentError(
                f"Quantity must be between 1 and {QUANTITY_MAX}.")
        out["quantity"] = q

    elif incident_type == "tyres_damaged":
        td = _normalise_tyre_details(tyre_details)
        if not td:
            raise IncidentError(
                "Tyre damage requires at least one tyre position.")
        # 34 distinct tyres on a 9-axle truck:
        #   axle 1   — 2 steer tyres (1 per side)
        #   axles 2–9 — 4 tyres each (outer + inner, both sides)
        if len(td) > 34:
            raise IncidentError("Too many tyre positions selected.")
        out["tyre_details"] = td

    return out


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def create_incident(*,
                    assignment_id: str,
                    truck_id: str,
                    imei: str | None,
                    incident_type: str,
                    driver_id: str | None = None,
                    severity: str | None = None,
                    issue_code: str | None = None,
                    quantity: int | None = None,
                    out_of_fuel_events: list[dict] | None = None,
                    tyre_details: list[dict] | None = None,
                    location_id: str | None = None,
                    notes: str | None = None,
                    reported_by: str | None = None,
                    trip_end_at_report: datetime | None = None,
                    trip_start: datetime | None = None,
                    trip_end: datetime | None = None,
                    apply_hold: bool = True) -> dict:
    if not assignment_id:
        raise IncidentError("Missing assignment id.")
    if not truck_id:
        raise IncidentError("Missing truck id.")

    fields = _validate(
        incident_type=incident_type,
        severity=severity,
        issue_code=issue_code,
        quantity=quantity,
        tyre_details=tyre_details,
    )

    location_id   = _blank(location_id)
    location_text = None
    if location_id:
        loc = get_location(location_id)
        if not loc:
            raise IncidentError("Location not found.")
        location_text = loc["name"]

    # Out-of-fuel: every event is required, and quantity is derived
    # from the list length (never trusted from the form).
    normalised_events = None
    if incident_type == "out_of_fuel":
        normalised_events = _normalise_out_of_fuel_events(
            out_of_fuel_events,
            trip_start=trip_start,
            trip_end=trip_end,
        )
        if len(normalised_events) != fields["quantity"]:
            raise IncidentError(
                f"Quantity ({fields['quantity']}) does not match the "
                f"number of out-of-fuel events ({len(normalised_events)})."
            )

    payload = {
        "assignment_id":      assignment_id,
        "driver_id":          _blank(driver_id),
        "truck_id":           truck_id,
        "imei":               _blank(imei),
        "incident_type":      incident_type,
        "severity":           fields["severity"],
        "issue_code":         fields["issue_code"],
        "quantity":           fields["quantity"],
        "out_of_fuel_events": normalised_events,
        "tyre_details":       fields["tyre_details"],
        "location_id":        location_id,
        "location_text":      location_text,
        "notes":              _blank(notes),
        "reported_by":        _blank(reported_by),
    }
    if trip_end_at_report is not None:
        payload["trip_end_at_report"] = _iso(trip_end_at_report)

    try:
        resp = _client().table("truck_incidents").insert(payload).execute()
    except Exception as exc:
        log.exception("create_incident failed payload=%s", payload)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc

    rows = resp.data or []
    if not rows:
        raise IncidentError("Database did not return the created incident.")
    incident = _row_to_incident(rows[0])

    hold_applied = False
    if apply_hold:
        from services import drivers as drivers_svc
        reason_map = {
            "accident":      "accident",
            "breakdown":     "breakdown",
            "out_of_fuel":   "breakdown",
            "tyres_damaged": "recovery",
        }
        try:
            drivers_svc.apply_attribution_hold(
                assignment_id, reason_map[incident_type],
            )
            hold_applied = True
        except Exception:
            log.exception(
                "create_incident: hold failed for assignment %s "
                "(incident was saved, attribution is NOT held)",
                assignment_id,
            )

    incident["hold_applied"] = hold_applied
    return incident


def update_incident(incident_id: str, **fields) -> dict:
    if not incident_id:
        raise IncidentError("Missing incident id.")

    existing = get_incident(incident_id)
    if not existing:
        raise IncidentError("Incident not found.")

    itype = existing["incident_type"]

    severity      = fields.get("severity",      existing["severity"] or None)
    issue_code    = fields.get("issue_code",    existing["issue_code"] or None)
    quantity_raw  = fields.get("quantity",      existing["quantity"])
    tyre_details  = fields.get("tyre_details",  existing["tyre_details"])

    try:
        quantity = int(quantity_raw) if quantity_raw not in (None, "") else None
    except (TypeError, ValueError):
        quantity = None

    validated = _validate(
        incident_type=itype,
        severity=severity,
        issue_code=issue_code,
        quantity=quantity,
        tyre_details=tyre_details,
    )

    # out_of_fuel_events: only touched when the caller passes it, and
    # only meaningful for out_of_fuel. Whenever present, quantity is
    # re-derived from the event list.
    events_out = None
    if itype == "out_of_fuel" and "out_of_fuel_events" in fields:
        events_out = _normalise_out_of_fuel_events(
            fields["out_of_fuel_events"],
            trip_start=fields.get("trip_start", existing.get("trip_start")),
            trip_end=fields.get("trip_end", existing.get("trip_end")),
        )
        validated["quantity"] = len(events_out)
    elif itype == "out_of_fuel":
        # Editing other fields (notes, location) — preserve the stored
        # events. If somehow the row has none, refuse: an out_of_fuel
        # incident without events is invalid.
        stored = existing.get("out_of_fuel_events") or []
        if not stored:
            raise IncidentError(
                "This out-of-fuel incident has no events. "
                "Add at least one (time and location) before saving."
            )
        events_out = stored
        validated["quantity"] = len(events_out)

    payload = {
        "severity":           validated["severity"],
        "issue_code":         validated["issue_code"],
        "quantity":           validated["quantity"],
        "out_of_fuel_events": events_out,
        "tyre_details":       validated["tyre_details"],
    }
    if "notes" in fields:
        payload["notes"] = _blank(fields["notes"])

    if "location_id" in fields:
        loc_id = _blank(fields["location_id"])
        if loc_id:
            loc = get_location(loc_id)
            if not loc:
                raise IncidentError("Location not found.")
            payload["location_id"]   = loc_id
            payload["location_text"] = loc["name"]
        else:
            payload["location_id"]   = None
            payload["location_text"] = None

    try:
        resp = (_client().table("truck_incidents")
                .update(payload)
                .eq("id", incident_id)
                .execute())
    except Exception as exc:
        log.exception("update_incident failed for %s", incident_id)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc
    rows = resp.data or []
    if not rows:
        raise IncidentError("Incident not found.")
    return _row_to_incident(rows[0])


def delete_incident(incident_id: str) -> dict:
    """Delete one incident row and return a summary for audit logging.

    Does NOT touch the assignment's hold flags and does NOT touch any
    other incident in the same assignment. History stays valid.

    Returns {id, incident_type, truck_id, imei, assignment_id}.
    Raises IncidentError if the incident does not exist.
    """
    if not incident_id:
        raise IncidentError("Missing incident id.")
    existing = get_incident(incident_id)
    if not existing:
        raise IncidentError("Incident not found.")
    try:
        resp = (_client().table("truck_incidents")
                .delete()
                .eq("id", incident_id)
                .execute())
    except Exception as exc:
        log.exception("delete_incident failed for %s", incident_id)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc
    # Supabase returns the deleted rows in .data; if empty the row was
    # already gone (race) — treat as success since the caller only
    # cares that it is gone.
    return {
        "id":            existing["id"],
        "incident_type": existing["incident_type"],
        "truck_id":      existing["truck_id"],
        "imei":          existing["imei"],
        "assignment_id": existing["assignment_id"],
    }


def create_sibling_incident(
        parent_incident_id: str,
        *,
        issue_code: str | None = None,
        location_id: str | None = None,
        notes: str | None = None,
        reported_by: str | None = None) -> dict:
    """Create one new breakdown row that inherits the parent's identity.

    Copies assignment_id, driver_id, truck_id, imei, incident_type,
    trip_end_at_report and reported_at from the parent, applies the
    attribution hold once, and sets the supplied issue_code /
    location_id / notes.

    The parent MUST be a breakdown (the only multi-entry-capable type).
    issue_code and location_id are REQUIRED here — the client-side
    card only calls this once the user has filled both in, so no
    empty breakdown rows ever reach the DB (design decision b).

    Returns the new incident dict (same shape as create_incident,
    including `hold_applied`).
    """
    if not parent_incident_id:
        raise IncidentError("Missing parent incident id.")
    parent = get_incident(parent_incident_id)
    if not parent:
        raise IncidentError("Parent incident not found.")
    if parent["incident_type"] != "breakdown":
        raise IncidentError(
            "Only breakdown incidents support adding another."
        )

    code = _blank(issue_code)
    if not code:
        raise IncidentError("Breakdown requires an issue code.")
    loc_id = _blank(location_id)
    if not loc_id:
        raise IncidentError("Breakdown requires a location.")

    # Validate the issue code exists.
    labels = _issue_label_map()
    if code not in labels:
        raise IncidentError(f"Unknown issue code {code!r}.")

    # Validate the location exists and snapshot its name.
    loc = get_location(loc_id)
    if not loc:
        raise IncidentError("Location not found.")

    payload = {
        "assignment_id":      parent["assignment_id"],
        "driver_id":          _blank(parent["driver_id"]),
        "truck_id":           parent["truck_id"],
        "imei":               _blank(parent["imei"]),
        "incident_type":      "breakdown",
        "severity":           None,
        "issue_code":         code,
        "quantity":           None,
        "out_of_fuel_events": None,
        "tyre_details":       None,
        "location_id":        loc["id"],
        "location_text":      loc["name"],
        "notes":              _blank(notes) if notes is not None
                              else _blank(parent.get("notes")),
        "reported_by":        _blank(reported_by)
                              if reported_by is not None
                              else _blank(parent.get("reported_by")),
    }
    if parent.get("trip_end_at_report") is not None:
        payload["trip_end_at_report"] = _iso(parent["trip_end_at_report"])

    try:
        resp = (_client().table("truck_incidents")
                .insert(payload).execute())
    except Exception as exc:
        log.exception("create_sibling_incident failed payload=%s", payload)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc

    rows = resp.data or []
    if not rows:
        raise IncidentError("Database did not return the created incident.")
    incident = _row_to_incident(rows[0])

    hold_applied = False
    try:
        from services import drivers as drivers_svc
        drivers_svc.apply_attribution_hold(
            parent["assignment_id"], "breakdown",
        )
        hold_applied = True
    except Exception:
        log.exception(
            "create_sibling_incident: hold failed for assignment %s",
            parent["assignment_id"],
        )

    incident["hold_applied"] = hold_applied
    return incident


def create_breakdown_batch(
        *,
        assignment_id: str,
        truck_id: str,
        imei: str | None,
        driver_id: str | None,
        pairs: list[dict],
        notes: str | None = None,
        reported_by: str | None = None,
        trip_end_at_report: datetime | None = None,
        apply_hold: bool = True) -> list[dict]:
    """Create N breakdown incidents, one per {issue_code, location_id} pair.

    All-or-nothing: every pair is validated BEFORE any INSERT. The
    inserts use a single bulk insert so they land atomically (the
    Supabase client sends one INSERT with N rows).

    Applies the attribution hold ONCE (the hold lives on the
    assignment, not the incident).

    Returns the list of created incident dicts, in the order supplied.
    Raises IncidentError if any pair is invalid.
    """
    if not assignment_id:
        raise IncidentError("Missing assignment id.")
    if not truck_id:
        raise IncidentError("Missing truck id.")
    if not pairs:
        raise IncidentError("At least one breakdown entry is required.")

    labels = _issue_label_map()
    cleaned: list[dict] = []
    for i, p in enumerate(pairs, start=1):
        if not isinstance(p, dict):
            raise IncidentError(f"Breakdown {i}: invalid payload.")
        code = _blank(p.get("issue_code"))
        if not code:
            raise IncidentError(f"Breakdown {i}: please pick an issue.")
        if code not in labels:
            raise IncidentError(
                f"Breakdown {i}: unknown issue code {code!r}."
            )
        loc_id = _blank(p.get("location_id"))
        if not loc_id:
            raise IncidentError(f"Breakdown {i}: please pick a location.")
        loc = get_location(loc_id)
        if not loc:
            raise IncidentError(f"Breakdown {i}: location not found.")
        cleaned.append({
            "issue_code":    code,
            "location_id":   loc["id"],
            "location_text": loc["name"],
        })

    shared_notes = _blank(notes)
    shared_reporter = _blank(reported_by)
    trip_end_iso = _iso(trip_end_at_report) if trip_end_at_report else None

    payloads: list[dict] = []
    for entry in cleaned:
        row = {
            "assignment_id":      assignment_id,
            "driver_id":          _blank(driver_id),
            "truck_id":           truck_id,
            "imei":               _blank(imei),
            "incident_type":      "breakdown",
            "severity":           None,
            "issue_code":         entry["issue_code"],
            "quantity":           None,
            "out_of_fuel_events": None,
            "tyre_details":       None,
            "location_id":        entry["location_id"],
            "location_text":      entry["location_text"],
            "notes":              shared_notes,
            "reported_by":        shared_reporter,
        }
        if trip_end_iso:
            row["trip_end_at_report"] = trip_end_iso
        payloads.append(row)

    try:
        resp = (_client().table("truck_incidents")
                .insert(payloads).execute())
    except Exception as exc:
        log.exception(
            "create_breakdown_batch failed assignment=%s", assignment_id
        )
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc

    rows = resp.data or []
    if not rows:
        raise IncidentError("Database did not return the created incidents.")
    created = [_row_to_incident(r) for r in rows]

    hold_applied = False
    if apply_hold:
        from services import drivers as drivers_svc
        try:
            drivers_svc.apply_attribution_hold(assignment_id, "breakdown")
            hold_applied = True
        except Exception:
            log.exception(
                "create_breakdown_batch: hold failed for assignment %s",
                assignment_id,
            )
    for inc in created:
        inc["hold_applied"] = hold_applied
    return created


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def get_incident(incident_id: str) -> dict | None:
    if not incident_id:
        return None
    try:
        resp = (_client().table("truck_incidents")
                .select("*").eq("id", incident_id).limit(1).execute())
    except Exception:
        log.exception("get_incident failed for %s", incident_id)
        return None
    rows = resp.data or []
    return _row_to_incident(rows[0]) if rows else None


def list_for_assignment(assignment_id: str) -> list[dict]:
    if not assignment_id:
        return []
    try:
        resp = (_client().table("truck_incidents")
                .select("*")
                .eq("assignment_id", assignment_id)
                .order("reported_at", desc=False)
                .execute())
    except Exception:
        log.exception("list_for_assignment failed for %s", assignment_id)
        return []
    return [_row_to_incident(r) for r in (resp.data or [])]


def list_for_report(assignment_id: str | None,
                    imei: str | None,
                    trip_end: datetime | None,
                    *,
                    include_after_trip_end: bool = False) -> list[dict]:
    """List incidents for a report.

    By default, only incidents with `reported_at <= trip_end` are
    returned — this is the report *computation* context (you don't
    want to pull a later trip's incident into this one).

    Pass `include_after_trip_end=True` for the **preview / view**
    refresh path: incidents logged after the trip was first computed
    must still appear on the report detail page. The cutoff is
    skipped; the assignment_id + imei match is what ties the
    incident to this trip.
    """
    if trip_end is None and not include_after_trip_end:
        return []
    cutoff = _iso(trip_end) if trip_end is not None else None

    seen: dict[str, dict] = {}

    if assignment_id:
        try:
            builder = (_client().table("truck_incidents")
                       .select("*")
                       .eq("assignment_id", assignment_id))
            if not include_after_trip_end and cutoff is not None:
                builder = builder.lte("reported_at", cutoff)
            resp = builder.order("reported_at", desc=False).execute()
            for r in (resp.data or []):
                inc = _row_to_incident(r)
                seen[inc["id"]] = inc
        except Exception:
            log.exception("list_for_report: assignment query failed")

    if imei:
        try:
            builder = (_client().table("truck_incidents")
                       .select("*")
                       .eq("imei", imei))
            if not include_after_trip_end and cutoff is not None:
                builder = builder.lte("reported_at", cutoff)
            resp = builder.order("reported_at", desc=False).execute()
            for r in (resp.data or []):
                inc = _row_to_incident(r)
                seen.setdefault(inc["id"], inc)
        except Exception:
            log.exception("list_for_report: imei query failed")

    out = list(seen.values())
    out.sort(key=lambda i: i["reported_at"] or datetime.min.replace(
        tzinfo=timezone.utc))
    return out


def list_recent(*,
                truck_id: str | None = None,
                driver_id: str | None = None,
                incident_type: str | None = None,
                severity: str | None = None,
                location_id: str | None = None,
                begin: datetime | None = None,
                end: datetime | None = None,
                limit: int = 200,
                offset: int = 0,
                return_total: bool = False):
    """List recent incidents, newest first.

    Returns a plain list by default (backwards compatible). When
    `return_total=True`, returns `(rows, total_count)` where
    `total_count` is the number of rows matching the filters across
    ALL pages — used by the paginated list view.

    `limit` is capped at 2000. `offset` is clamped to ≥ 0.
    """
    limit = max(1, min(2000, int(limit or 200)))
    offset = max(0, int(offset or 0))

    builder = (_client().table("truck_incidents").select("*"))
    # When we need the total, request an exact count alongside the page.
    if return_total:
        builder = (_client().table("truck_incidents")
                   .select("*", count="exact"))

    if truck_id:
        builder = builder.eq("truck_id", truck_id)
    if driver_id:
        builder = builder.eq("driver_id", driver_id)
    if incident_type in INCIDENT_TYPES:
        builder = builder.eq("incident_type", incident_type)
    if severity in SEVERITIES:
        builder = builder.eq("severity", severity)
    if location_id:
        builder = builder.eq("location_id", location_id)
    if begin is not None:
        builder = builder.gte("reported_at", _iso(begin))
    if end is not None:
        builder = builder.lte("reported_at", _iso(end))

    try:
        resp = (builder.order("reported_at", desc=True)
                .range(offset, offset + limit - 1)
                .execute())
    except Exception:
        log.exception("list_recent failed")
        return ([], 0) if return_total else []

    rows = [_row_to_incident(r) for r in (resp.data or [])]
    if return_total:
        total = int(getattr(resp, "count", 0) or 0)
        return rows, total
    return rows


# ---------------------------------------------------------------------------
# Breakdown issue codes
# ---------------------------------------------------------------------------

def _row_to_issue(row: dict) -> dict:
    return {
        "id":         row.get("id"),
        "code":       row.get("code") or "",
        "label":      row.get("label") or "",
        "active":     bool(row.get("active", True)),
        "created_at": _parse_dt(row.get("created_at")),
        "created_by": row.get("created_by"),
    }


def list_breakdown_issues(*, q: str = "",
                          active_only: bool = True,
                          limit: int = 100) -> list[dict]:
    limit = max(1, min(500, int(limit or 100)))
    try:
        builder = (_client().table("breakdown_issues").select("*"))
        if active_only:
            builder = builder.eq("active", True)
        needle = _blank(q)
        if needle:
            safe = needle.replace(",", " ").replace("%", "")
            builder = builder.or_(
                f"code.ilike.%{safe}%,label.ilike.%{safe}%"
            )
        resp = (builder.order("code", desc=False)
                .limit(limit).execute())
    except Exception:
        log.exception("list_breakdown_issues failed (q=%r)", q)
        return []
    return [_row_to_issue(r) for r in (resp.data or [])]


def upsert_breakdown_issue(*,
                           code: str,
                           label: str,
                           active: bool = True,
                           created_by: str | None = None) -> dict:
    code = (_blank(code) or "").lower()
    label = _blank(label)
    if not code:
        raise IncidentError("Issue code is required.")
    if not label:
        raise IncidentError("Issue label is required.")
    if not all(c.isalnum() or c in "-_" for c in code):
        raise IncidentError(
            "Issue code may only contain letters, digits, '-' and '_'.")

    payload = {"code": code, "label": label, "active": bool(active)}
    actor = _blank(created_by)
    if actor:
        payload["created_by"] = actor

    try:
        resp = (_client().table("breakdown_issues")
                .upsert(payload, on_conflict="code")
                .execute())
    except Exception as exc:
        log.exception("upsert_breakdown_issue failed payload=%s", payload)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc
    rows = resp.data or []
    if not rows:
        raise IncidentError("Database did not return the saved issue.")
    _issue_label_map(force_refresh=True)
    return _row_to_issue(rows[0])


def set_breakdown_issue_active(code: str, active: bool) -> dict:
    code = _blank(code)
    if not code:
        raise IncidentError("Missing issue code.")
    try:
        resp = (_client().table("breakdown_issues")
                .update({"active": bool(active)})
                .eq("code", code)
                .execute())
    except Exception as exc:
        log.exception("set_breakdown_issue_active failed for %s", code)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc
    rows = resp.data or []
    if not rows:
        raise IncidentError("Issue code not found.")
    _issue_label_map(force_refresh=True)
    return _row_to_issue(rows[0])


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

def _row_to_location(row: dict) -> dict:
    return {
        "id":         row.get("id"),
        "name":       row.get("name") or "",
        "active":     bool(row.get("active", True)),
        "created_at": _parse_dt(row.get("created_at")),
        "created_by": row.get("created_by"),
    }


def list_locations(*, q: str = "",
                   active_only: bool = True,
                   limit: int = 500) -> list[dict]:
    limit = max(1, min(1000, int(limit or 500)))
    try:
        builder = (_client().table("incident_locations").select("*"))
        if active_only:
            builder = builder.eq("active", True)
        needle = _blank(q)
        if needle:
            safe = needle.replace(",", " ").replace("%", "")
            builder = builder.ilike("name", f"%{safe}%")
        resp = (builder.order("name", desc=False)
                .limit(limit).execute())
    except Exception:
        log.exception("list_locations failed (q=%r)", q)
        return []
    return [_row_to_location(r) for r in (resp.data or [])]


def get_location(location_id: str) -> dict | None:
    location_id = _blank(location_id)
    if not location_id:
        return None
    try:
        resp = (_client().table("incident_locations")
                .select("*").eq("id", location_id).limit(1).execute())
    except Exception:
        log.exception("get_location failed for %s", location_id)
        return None
    rows = resp.data or []
    return _row_to_location(rows[0]) if rows else None


def upsert_location(*,
                    name: str,
                    active: bool = True,
                    created_by: str | None = None) -> dict:
    name = _blank(name)
    if not name:
        raise IncidentError("Location name is required.")

    payload = {"name": name, "active": bool(active)}
    actor = _blank(created_by)
    if actor:
        payload["created_by"] = actor

    try:
        resp = (_client().table("incident_locations")
                .upsert(payload, on_conflict="name")
                .execute())
    except Exception as exc:
        log.exception("upsert_location failed payload=%s", payload)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc
    rows = resp.data or []
    if not rows:
        raise IncidentError("Database did not return the saved location.")
    return _row_to_location(rows[0])


def set_location_active(location_id: str, active: bool) -> dict:
    location_id = _blank(location_id)
    if not location_id:
        raise IncidentError("Missing location id.")
    try:
        resp = (_client().table("incident_locations")
                .update({"active": bool(active)})
                .eq("id", location_id)
                .execute())
    except Exception as exc:
        log.exception("set_location_active failed for %s", location_id)
        raise IncidentError(f"{type(exc).__name__}: {exc}") from exc
    rows = resp.data or []
    if not rows:
        raise IncidentError("Location not found.")
    return _row_to_location(rows[0])