"""
services/report_jobs.py — CRUD for report_jobs / report_job_items.

A "job" is one of:
  kind='preview' — a batch of trips to compute.
  kind='export'  — a request to build one .xlsx from a completed preview.

Items now carry driver attribution:
    driver_id    — FK to public.drivers(id), nullable.
    driver_name  — denormalised snapshot of the driver's name, nullable.
Both are passed straight through from create_preview_job() to the worker,
AND backfilled from the worker's computed result in mark_item_done() so
the preview table and the eventual export always agree.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from services.supabase_client import admin_client


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# JSON serialisation helpers
# ---------------------------------------------------------------------------

def _to_jsonable(obj):
    if isinstance(obj, datetime):
        return {"$dt": obj.isoformat()}
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    return obj


def _from_jsonable(obj):
    if isinstance(obj, dict):
        if "$dt" in obj:
            return datetime.fromisoformat(obj["$dt"])
        return {k: _from_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_from_jsonable(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(s) -> datetime | None:
    if not s:
        return None
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def _row_to_job(row: dict) -> dict:
    return {
        "id":              row.get("id"),
        "created_by":      row.get("created_by"),
        "created_by_email": row.get("created_by_email"),
        "kind":            row.get("kind"),
        "status":          row.get("status"),
        "include_history": bool(row.get("include_history")),
        "history_by_driver": bool(row.get("history_by_driver")),
        "total_items":     int(row.get("total_items") or 0),
        "done_items":      int(row.get("done_items") or 0),
        "failed_items":    int(row.get("failed_items") or 0),
        "reports_row_id":  row.get("reports_row_id"),
        "created_at":      _parse_ts(row.get("created_at")),
        "started_at":      _parse_ts(row.get("started_at")),
        "finished_at":     _parse_ts(row.get("finished_at")),
        "heartbeat_at":    _parse_ts(row.get("heartbeat_at")),
        "error":           row.get("error"),
    }


def _row_to_item(row: dict) -> dict:
    raw_computed = row.get("computed_json")
    return {
        "id":          row.get("id"),
        "job_id":      row.get("job_id"),
        "imei":        row.get("imei"),
        "truck_id":    row.get("truck_id"),
        "driver_id":   row.get("driver_id"),
        "driver_name": row.get("driver_name") or "",
        "trip_start":  row.get("trip_start"),
        "trip_end":    row.get("trip_end"),
        "status":      row.get("status"),
        "error":       row.get("error"),
        "computed":    _from_jsonable(raw_computed)
                       if raw_computed is not None else None,
        "manual":      row.get("manual_json") or {},
        "attempts":    int(row.get("attempts") or 0),
        "started_at":  _parse_ts(row.get("started_at")),
        "finished_at": _parse_ts(row.get("finished_at")),
    }


_ITEM_COLUMNS = (
    "id,job_id,imei,truck_id,driver_id,driver_name,trip_start,trip_end,"
    "status,error,attempts,started_at,finished_at,computed_json,manual_json"
)


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

def create_preview_job(*, trips: list[dict],
                       include_history: bool,
                       created_by: str | None,
                       created_by_email: str | None,
                       history_by_driver: bool = False) -> str:
    if not trips:
        raise ValueError("create_preview_job: trips list is empty")

    client = admin_client()
    job_resp = client.table("report_jobs").insert({
        "created_by":        created_by,
        "created_by_email":  created_by_email,
        "kind":              "preview",
        "status":            "queued",
        "include_history":   include_history,
        "history_by_driver": history_by_driver,
        "total_items":       len(trips),
    }).execute()
    job_rows = job_resp.data or []
    if not job_rows:
        raise RuntimeError("create_preview_job: no row returned")
    job_id = job_rows[0]["id"]

    item_rows = []
    for t in trips:
        row = {
            "job_id":      job_id,
            "imei":        t["imei"],
            "truck_id":    t["truck"],
            "driver_name": t.get("driver") or "",
            "trip_start":  t["start"],
            "trip_end":    t["end"],
            "status":      "queued",
        }
        # driver_id is optional and nullable in the DB.
        did = t.get("driver_id")
        if did:
            row["driver_id"] = did
        item_rows.append(row)

    CHUNK = 100
    for i in range(0, len(item_rows), CHUNK):
        client.table("report_job_items").insert(
            item_rows[i:i + CHUNK]
        ).execute()

    log.info("created preview job %s with %d items (history_by_driver=%s)",
             job_id, len(item_rows), history_by_driver)
    return job_id


def create_export_job(*, preview_job_id: str,
                      reports_row_id: str,
                      created_by: str | None,
                      created_by_email: str | None) -> str:
    client = admin_client()
    resp = client.table("report_jobs").insert({
        "created_by":       created_by,
        "created_by_email": created_by_email,
        "kind":             "export",
        "status":           "queued",
        "include_history":  False,
        "total_items":      1,
        "reports_row_id":   reports_row_id,
    }).execute()
    rows = resp.data or []
    if not rows:
        raise RuntimeError("create_export_job: no row returned")
    return rows[0]["id"]


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

def get_job(job_id: str) -> dict | None:
    client = admin_client()
    try:
        resp = (client.table("report_jobs")
                .select("*")
                .eq("id", job_id)
                .limit(1)
                .execute())
    except Exception as exc:
        log.warning("get_job(%s) failed: %s", job_id, exc)
        return None
    rows = resp.data or []
    return _row_to_job(rows[0]) if rows else None


def get_job_items(job_id: str,
                  statuses: list[str] | None = None) -> list[dict]:
    client = admin_client()
    q = (client.table("report_job_items")
         .select(_ITEM_COLUMNS)
         .eq("job_id", job_id)
         .order("trip_start", desc=False))
    if statuses:
        q = q.in_("status", statuses)
    try:
        resp = q.execute()
    except Exception as exc:
        log.warning("get_job_items(%s) failed: %s", job_id, exc)
        return []
    return [_row_to_item(r) for r in (resp.data or [])]


def get_job_item(job_id: str, item_id: str) -> dict | None:
    client = admin_client()
    try:
        resp = (client.table("report_job_items")
                .select("*")
                .eq("job_id", job_id)
                .eq("id", item_id)
                .limit(1)
                .execute())
    except Exception as exc:
        log.warning("get_job_item(%s, %s) failed: %s", job_id, item_id, exc)
        return None
    rows = resp.data or []
    return _row_to_item(rows[0]) if rows else None


def pending_items_for_user(user_id: str) -> int:
    if not user_id:
        return 0
    client = admin_client()
    try:
        resp = (client.table("report_jobs")
                .select("id", count="exact")
                .eq("created_by", user_id)
                .eq("kind", "preview")
                .in_("status", ["queued", "running"])
                .execute())
        return int(getattr(resp, "count", 0) or 0)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# Job state transitions
# ---------------------------------------------------------------------------

def mark_job_running(job_id: str) -> None:
    client = admin_client()
    client.table("report_jobs").update({
        "status":       "running",
        "started_at":   _now_iso(),
        "heartbeat_at": _now_iso(),
    }).eq("id", job_id).execute()


def mark_job_done(job_id: str) -> None:
    client = admin_client()
    client.table("report_jobs").update({
        "status":      "done",
        "finished_at": _now_iso(),
    }).eq("id", job_id).execute()


def mark_job_failed(job_id: str, error: str) -> None:
    client = admin_client()
    client.table("report_jobs").update({
        "status":      "failed",
        "finished_at": _now_iso(),
        "error":       error[:2000],
    }).eq("id", job_id).execute()


def mark_job_cancelled(job_id: str) -> None:
    client = admin_client()
    client.table("report_jobs").update({
        "status":      "cancelled",
        "finished_at": _now_iso(),
    }).eq("id", job_id).execute()


def touch_job_heartbeat(job_id: str) -> None:
    client = admin_client()
    client.table("report_jobs").update({
        "heartbeat_at": _now_iso(),
    }).eq("id", job_id).execute()


def bump_job_counters(job_id: str,
                      *, done_delta: int = 0,
                      failed_delta: int = 0) -> None:
    client = admin_client()
    resp = (client.table("report_jobs")
            .select("done_items,failed_items")
            .eq("id", job_id)
            .limit(1)
            .execute())
    rows = resp.data or []
    if not rows:
        return
    row = rows[0]
    new_done = int(row.get("done_items") or 0) + done_delta
    new_failed = int(row.get("failed_items") or 0) + failed_delta
    client.table("report_jobs").update({
        "done_items":   new_done,
        "failed_items": new_failed,
        "heartbeat_at": _now_iso(),
    }).eq("id", job_id).execute()


# ---------------------------------------------------------------------------
# Item state transitions
# ---------------------------------------------------------------------------

def mark_item_running(item_id: str) -> None:
    client = admin_client()
    client.table("report_job_items").update({
        "status":     "running",
        "started_at": _now_iso(),
    }).eq("id", item_id).execute()


def mark_item_done(item_id: str, computed: dict) -> None:
    """Persist a finished item, backfilling driver attribution.

    `compute_report()` resolves the driver from the truck-assignment
    window and stores it on `computed["driver_id"]` /
    `computed["driver_name"]`. The item row was created at enqueue time
    from whatever the caller had on hand (often the blank Tracksolid
    driverName), so we backfill the resolved values here. Without this
    the preview table reads the stale item row and shows "keep
    automatic" even though the eventual export has the name.
    """
    client = admin_client()
    payload = {
        "status":        "done",
        "computed_json": _to_jsonable(computed),
        "finished_at":   _now_iso(),
        "error":         None,
    }
    if computed.get("driver_name"):
        payload["driver_name"] = computed["driver_name"]
    if computed.get("driver_id"):
        payload["driver_id"] = computed["driver_id"]

    client.table("report_job_items").update(payload).eq("id", item_id).execute()


def mark_item_failed(item_id: str, error: str) -> None:
    client = admin_client()
    client.table("report_job_items").update({
        "status":      "failed",
        "finished_at": _now_iso(),
        "error":       error[:2000],
    }).eq("id", item_id).execute()


def save_item_manual(job_id: str, item_id: str, manual: dict) -> bool:
    """Persist one trip's manual fields (waybill, signatures, stats).

    Called from the preview page on every (debounced) field edit so
    the server has the data when the user clicks "Export all". Without
    this, bulk exports had no per-trip manual data at all: the
    reports-row `manual_json` only carries export-level metadata, so
    every bulk sheet came out with blank waybills, signatures, and
    stats.

    Returns True if the row was updated, False otherwise.
    """
    if not job_id or not item_id:
        return False
    if not isinstance(manual, dict):
        return False

    client = admin_client()
    try:
        resp = (client.table("report_job_items")
                .update({"manual_json": _to_jsonable(manual)})
                .eq("id", item_id)
                .eq("job_id", job_id)
                .execute())
    except Exception:
        log.exception("save_item_manual failed for job=%s item=%s",
                      job_id, item_id)
        return False

    return bool(resp.data)


def get_all_item_manual(job_id: str) -> dict[str, dict]:
    """Return {item_id: manual_dict} for every done item in a job.

    Used by the bulk-export path to build `per_trip_manual`. Empty
    dict values are skipped so sheets with no edits stay blank.
    """
    if not job_id:
        return {}
    client = admin_client()
    try:
        resp = (client.table("report_job_items")
                .select("id,manual_json")
                .eq("job_id", job_id)
                .execute())
    except Exception:
        log.exception("get_all_item_manual failed for %s", job_id)
        return {}

    out: dict[str, dict] = {}
    for row in (resp.data or []):
        m = row.get("manual_json") or {}
        if isinstance(m, dict) and m:
            out[row["id"]] = m
    return out


def requeue_failed_items(job_id: str) -> int:
    client = admin_client()

    resp = (client.table("report_job_items")
            .select("id")
            .eq("job_id", job_id)
            .eq("status", "failed")
            .execute())
    ids = [r["id"] for r in (resp.data or [])]
    if not ids:
        return 0

    (client.table("report_job_items")
     .update({"status": "queued", "error": None,
              "started_at": None, "finished_at": None})
     .in_("id", ids)
     .execute())

    (client.table("report_jobs")
     .update({"status": "queued", "finished_at": None,
              "failed_items": 0})
     .eq("id", job_id)
     .execute())

    log.info("requeued %d failed item(s) for job %s", len(ids), job_id)
    return len(ids)


# ---------------------------------------------------------------------------
# Worker helpers
# ---------------------------------------------------------------------------

_TRANSIENT_MARKERS = (
    "WinError 10035",
    "would block",
    "ConnectionResetError",
    "handshake operation timed out",
    "Connection aborted",
    "RemoteProtocolError",
    "ReadTimeout",
    "ConnectTimeout",
    "Server disconnected",
)


def _is_transient(exc: Exception) -> bool:
    msg = str(exc)
    return any(marker in msg for marker in _TRANSIENT_MARKERS)


def claim_next_queued_job() -> dict | None:
    client = admin_client()

    for attempt in range(3):
        try:
            resp = (client.table("report_jobs")
                    .select("id")
                    .eq("status", "queued")
                    .order("created_at", desc=False)
                    .limit(1)
                    .execute())
        except Exception as exc:
            if _is_transient(exc) and attempt < 2:
                log.debug(
                    "claim_next_queued_job: select transient error "
                    "(attempt %d/3): %s", attempt + 1, exc,
                )
                time.sleep(0.5 * (attempt + 1))
                continue
            log.warning("claim_next_queued_job: select failed: %s", exc)
            return None

        rows = resp.data or []
        if not rows:
            return None

        candidate_id = rows[0]["id"]

        try:
            claim_resp = (client.table("report_jobs")
                          .update({
                              "status":       "running",
                              "started_at":   _now_iso(),
                              "heartbeat_at": _now_iso(),
                          })
                          .eq("id", candidate_id)
                          .eq("status", "queued")
                          .execute())
        except Exception as exc:
            if _is_transient(exc) and attempt < 2:
                log.debug(
                    "claim_next_queued_job: update transient error "
                    "(attempt %d/3): %s", attempt + 1, exc,
                )
                time.sleep(0.5 * (attempt + 1))
                continue
            log.warning("claim_next_queued_job: claim update failed: %s", exc)
            return None

        claimed_rows = claim_resp.data or []
        if not claimed_rows:
            log.debug(
                "claim_next_queued_job: job %s claimed by another worker",
                candidate_id,
            )
            continue

        job = _row_to_job(claimed_rows[0])
        log.info(
            "worker: claimed job %s (kind=%s, items=%d)",
            job["id"], job["kind"], job["total_items"],
        )
        return job

    return None


def next_queued_items_for_job(job_id: str, n: int) -> list[dict]:
    client = admin_client()
    try:
        resp = (client.table("report_job_items")
                .select("*")
                .eq("job_id", job_id)
                .eq("status", "queued")
                .order("id", desc=False)
                .limit(n)
                .execute())
    except Exception as exc:
        log.warning("next_queued_items_for_job(%s) failed: %s", job_id, exc)
        return []
    return [_row_to_item(r) for r in (resp.data or [])]


def requeue_stale_running(max_stale_minutes: int = 5) -> int:
    client = admin_client()
    cutoff = (datetime.now(timezone.utc)
              - timedelta(minutes=max_stale_minutes)).isoformat()
    try:
        resp = (client.table("report_job_items")
                .select("id,job_id")
                .eq("status", "running")
                .lt("started_at", cutoff)
                .execute())
        stale = resp.data or []
        if not stale:
            return 0

        item_ids = [r["id"] for r in stale]
        job_ids  = sorted({r["job_id"] for r in stale})

        (client.table("report_job_items")
         .update({"status": "queued", "started_at": None})
         .in_("id", item_ids)
         .execute())

        (client.table("report_jobs")
         .update({"status": "queued", "started_at": None})
         .in_("id", job_ids)
         .eq("status", "running")
         .execute())

        log.warning("requeued %d stale items across %d job(s)",
                    len(item_ids), len(job_ids))
        return len(item_ids)
    except Exception as exc:
        log.warning("requeue_stale_running failed: %s", exc)
        return 0