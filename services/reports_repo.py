"""
services/reports_repo.py — Postgres CRUD for the reports table.

Two nullable columns carry driver attribution:
    driver_id     — FK to public.drivers(id), set when the report was
                    generated from a driver search.
    driver_name   — denormalised snapshot of the driver's full name at
                    generation time, kept even if the driver is later
                    renamed or soft-deleted, so a saved report's header
                    doesn't silently change under the user's feet.

`mark_done()` now accepts and persists `filename`. Bulk exports used to
leave `filename` NULL on the completed row, which made the reports
list hide the Download button until the user manually regenerated the
workbook. Writing both `status='done'` and `filename` in the same
UPDATE makes the row immediately downloadable.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from services.supabase_client import admin_client


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_ts(s) -> datetime | None:
    if s is None:
        return None
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _to_iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _row_to_dict(row: dict) -> dict:
    return {
        "id":               row["id"],
        "truck":            row.get("truck_id") or "(unknown)",
        "imei":             row.get("imei") or "",
        "driver_id":        row.get("driver_id"),
        "driver_name":      row.get("driver_name") or "",
        "status":           row.get("status") or "queued",
        "filename":         row.get("filename"),
        "queued_at":        _parse_ts(row.get("queued_at")),
        "started_at":       _parse_ts(row.get("started_at")),
        "finished_at":      _parse_ts(row.get("finished_at")),
        "error":            row.get("error"),
        "trip_start":       row.get("trip_start"),
        "trip_end":         row.get("trip_end"),
        "created_by":       row.get("created_by"),
        "created_by_email": row.get("created_by_email"),
        "filesize_bytes":   row.get("filesize_bytes"),
        "from_disk":        False,
    }


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def insert_queued(*, filename: str, truck_id: str, imei: str | None,
                  trip_start, trip_end,
                  created_by: str | None, created_by_email: str | None,
                  manual: dict | None = None,
                  driver_id: str | None = None,
                  driver_name: str | None = None) -> str:
    client = admin_client()
    payload = {
        "filename":         filename,
        "truck_id":         truck_id,
        "imei":             imei,
        "status":           "queued",
        "trip_start":       _to_iso(trip_start),
        "trip_end":         _to_iso(trip_end),
        "created_by":       created_by,
        "created_by_email": created_by_email,
        "manual_json":      manual or {},
    }
    if driver_id:
        payload["driver_id"] = driver_id
    if driver_name:
        payload["driver_name"] = driver_name
    resp = client.table("reports").insert(payload).execute()
    rows = resp.data or []
    if not rows:
        raise RuntimeError("insert_queued: Supabase returned no row.")
    return rows[0]["id"]


def mark_running(report_id: str) -> None:
    client = admin_client()
    client.table("reports").update({
        "status":     "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", report_id).execute()


def mark_done(report_id: str, filesize_bytes: int | None = None,
              filename: str | None = None) -> None:
    """Mark a report finished. Persist `filename` alongside `status`.

    The reports-list template only shows the Download button when
    `status == 'done'` AND `filename` is set. Bulk exports used to
    finish with a NULL filename, so the button stayed hidden until
    the user opened the report and regenerated it. Writing both fields
    in one UPDATE makes the row downloadable the moment the worker
    finishes.
    """
    client = admin_client()
    payload = {
        "status":      "done",
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "error":       None,
    }
    if filesize_bytes is not None:
        payload["filesize_bytes"] = filesize_bytes
    if filename:
        payload["filename"] = filename
    client.table("reports").update(payload).eq("id", report_id).execute()


def mark_failed(report_id: str, error: str) -> None:
    client = admin_client()
    client.table("reports").update({
        "status":      "failed",
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "error":       error,
    }).eq("id", report_id).execute()


def save_computed(report_id: str, data) -> None:
    client = admin_client()
    client.table("reports").update({
        "computed_json": data,
    }).eq("id", report_id).execute()


def update_manual(report_id: str, manual,
                  filesize_bytes: int | None = None) -> None:
    client = admin_client()
    payload = {"manual_json": manual or {}}
    if filesize_bytes is not None:
        payload["filesize_bytes"] = filesize_bytes
    client.table("reports").update(payload).eq("id", report_id).execute()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

# Columns the reports list actually renders. Deliberately excludes
# computed_json and manual_json — those are the large JSONB blobs
# (whole per-trip computed dicts, signatures). SELECT * pulled them
# for every row in the list, and they were the bulk of the `reports`
# egress in the last billing cycle. The report view / edit paths
# still call get_full() (SELECT *) for the detail page.
_LIST_COLUMNS = (
    "id,truck_id,imei,driver_id,driver_name,status,filename,"
    "queued_at,started_at,finished_at,error,"
    "trip_start,trip_end,created_by,created_by_email,filesize_bytes"
)


def list_for(user_id: str | None, show_all: bool) -> list[dict]:
    client = admin_client()
    query = (client.table("reports")
             .select(_LIST_COLUMNS)
             .order("queued_at", desc=True))
    if not show_all:
        if not user_id:
            return []
        query = query.eq("created_by", user_id)
    resp = query.execute()
    return [_row_to_dict(r) for r in (resp.data or [])]


def all_filenames() -> set[str]:
    client = admin_client()
    resp = client.table("reports").select("filename").execute()
    return {r["filename"] for r in (resp.data or []) if r.get("filename")}


def get_by_filename(filename: str) -> dict | None:
    client = admin_client()
    resp = (
        client.table("reports")
        .select("*")
        .eq("filename", filename)
        .limit(1)
        .execute()
    )
    rows = resp.data or []
    return _row_to_dict(rows[0]) if rows else None


def get_full(report_id: str) -> dict | None:
    client = admin_client()
    try:
        resp = (
            client.table("reports")
            .select("*")
            .eq("id", report_id)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        log.warning("get_full failed for %s: %s", report_id, exc)
        return None
    rows = resp.data or []
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------

def sweep_stale(minutes: int = 10) -> int:
    """Mark genuinely stuck reports as failed.

    A report is 'stuck' if:
      * status='queued'  and queued_at < cutoff  (never started), OR
      * status='running' and started_at < cutoff (started, then died).

    Previously this used queued_at for both. A bulk export that had
    been running for 11 minutes but was only queued 12 minutes ago
    got swept — even though its worker was still writing the file.
    The worker then called mark_done on a row that was already
    'failed', hiding the Download button on a successfully-written
    workbook. Using started_at for the running case fixes it.
    """
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    client = admin_client()
    now_iso = datetime.now(timezone.utc).isoformat()

    error_msg = "Job interrupted (server restart or crash)."
    total = 0

    # Queued rows: never started. Use queued_at as the age.
    try:
        resp_q = (
            client.table("reports")
            .update({
                "status":      "failed",
                "finished_at": now_iso,
                "error":       error_msg,
            })
            .eq("status", "queued")
            .lt("queued_at", cutoff)
            .execute()
        )
        total += len(resp_q.data or [])
    except Exception as exc:
        log.warning("sweep_stale: queued sweep failed: %s", exc)

    # Running rows: started, then died. Use started_at as the age.
    try:
        resp_r = (
            client.table("reports")
            .update({
                "status":      "failed",
                "finished_at": now_iso,
                "error":       error_msg,
            })
            .eq("status", "running")
            .lt("started_at", cutoff)
            .execute()
        )
        total += len(resp_r.data or [])
    except Exception as exc:
        log.warning("sweep_stale: running sweep failed: %s", exc)

    return total