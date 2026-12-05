"""
rebuild_audit_chain.py — one-off repair for a forked audit chain.

Walks every row of `audit_log` in `chain_seq` order (monotonic), recomputes
`prev_hash` and `hash` for each row from the canonical genesis, and updates
the informational `audit_chain_head` table.

This version is network-hardened: each UPDATE is retried up to 5 times on
connection errors (WinError 10054, ReadTimeout, 5xx from Supabase), with
exponential backoff. It also commits in batches so a mid-run failure does
not lose progress — re-running it from row 1 will converge.

Run from the project root:

    python rebuild_audit_chain.py
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

from services.supabase_client import admin_client
from services.audit import _row_digest, _client, verify_chain


GENESIS = "0" * 64
PAGE = 500
MAX_RETRIES = 12
# 1, 2, 4, 8, 16, 30, 30, 30, 30, 30, 30, 30  — total up to ~4 min of retry per row
BACKOFF_SECONDS = (1, 2, 4, 8, 16, 30, 30, 30, 30, 30, 30, 30) 


def _diagnose(client) -> dict:
    forks = (client.table("audit_log")
             .select("prev_hash")
             .not_.is_("prev_hash", "null")
             .execute().data or [])
    from collections import Counter
    counts = Counter(r["prev_hash"] for r in forks if r.get("prev_hash"))
    dup = {h: n for h, n in counts.items() if n > 1}

    resp = client.table("audit_log").select("id", count="exact").execute()
    total = int(getattr(resp, "count", 0) or 0)

    return {
        "total_rows":     total,
        "fork_heads":     len(dup),
        "fork_instances": sum(n - 1 for n in dup.values()),
    }


def _clear_stale_mismatch_rows(client) -> int:
    resp = (client.table("audit_log")
            .select("id")
            .eq("event", "audit.chain_mismatch")
            .execute())
    ids = [r["id"] for r in (resp.data or [])]
    if not ids:
        return 0
    (client.table("audit_log")
     .delete()
     .in_("id", ids)
     .execute())
    return len(ids)


def _update_with_retry(client, row_id: str, payload: dict) -> bool:
    """UPDATE one row, retrying on transient network errors.

    Returns True on success, False if all retries failed.
    """
    last_exc = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = (client.table("audit_log")
                    .update(payload)
                    .eq("id", row_id)
                    .execute())
            if not (resp.data or []):
                print(f"  !! UPDATE affected 0 rows for {row_id} "
                      f"— check RLS on audit_log")
                return False
            return True
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            retryable = any(k in msg for k in (
    "10054", "reset", "timeout", "timed out",
    "readerror", "readtimeout", "writetimeout",
    "connect", "connection", "temporarily unavailable",
    "502", "503", "504", "too many connections",
    "server disconnected", "remote protocol error",
    "incomplete chunked read", "stream closed",
))
            if not retryable:
                print(f"  !! non-retryable error for {row_id}: {exc}")
                return False
            backoff = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
            print(f"  ... retry {attempt + 1}/{MAX_RETRIES} for {row_id} "
                  f"in {backoff}s ({type(exc).__name__})")
            time.sleep(backoff)
    print(f"  !! giving up on {row_id} after {MAX_RETRIES} retries: "
          f"{type(last_exc).__name__}: {last_exc}")
    return False


def main() -> int:
    client = _client()

    print("=== Clearing stale audit.chain_mismatch rows ===")
    removed = _clear_stale_mismatch_rows(client)
    print(f"  removed {removed} stale audit.chain_mismatch row(s)")

    print("\n=== Before rebuild ===")
    before = _diagnose(client)
    print(f"  total rows:      {before['total_rows']}")
    print(f"  fork points:     {before['fork_heads']}")
    print(f"  extra fork rows: {before['fork_instances']}")

    print("\n=== Rebuilding chain ===")
    prev = GENESIS
    page = 0
    total = 0
    failures = 0

    while True:
        try:
            resp = (client.table("audit_log")
                    .select("id,event,actor_id,actor_email,target,detail,"
                            "severity,outcome,status_code,duration_ms,"
                            "request_id,meta,diff_json,tags,ip,created_at")
                    .order("chain_seq", desc=False)
                    .range(page * PAGE, page * PAGE + PAGE - 1)
                    .execute())
        except Exception as exc:
            print(f"  !! page fetch failed at offset {page * PAGE}: {exc}")
            print("     Re-run the script to resume.")
            return 1

        rows = resp.data or []
        if not rows:
            break

        for r in rows:
            new_hash = _row_digest(r, prev)
            ok = _update_with_retry(
                client, r["id"],
                {"prev_hash": prev, "hash": new_hash},
            )
            if not ok:
                failures += 1
                # Do NOT advance prev — the next row must chain from
                # the same predecessor so a re-run can fix this row.
                # Abort immediately to avoid making it worse.
                print(f"\n  Aborting after {total} successful rows. "
                      f"Re-run to resume from the failed row.")
                return 1
            prev = new_hash
            total += 1

        page += 1
        print(f"  ... {total} rows rewritten")

        # Small pause so we don't hammer the PostgREST pool.
        time.sleep(0.1)

    # Update the informational chain-head table.
    try:
        (client.table("audit_chain_head").update({
            "last_hash":  prev,
            "last_id":    None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", 1).execute())
    except Exception as exc:
        print(f"  (warning) audit_chain_head mirror update failed: {exc}")

    print(f"\n=== Done. {total} rows rewritten. ===")
    print(f"  new chain head: {prev}")

    print("\n=== Verifying with verify_chain() ===")
    result = verify_chain(limit=total + 1000)
    if result.get("ok"):
        print(f"  OK — {result.get('checked', 0)} rows verified.")
    else:
        print(f"  FAILED — mismatch at {result.get('first_mismatch')}: "
              f"{result.get('error') or ''}")
        return 1

    print("\n=== After rebuild ===")
    after = _diagnose(client)
    print(f"  total rows:      {after['total_rows']}")
    print(f"  fork points:     {after['fork_heads']}")
    print(f"  extra fork rows: {after['fork_instances']}")

    if after["fork_heads"] == 0 and after["fork_instances"] == 0:
        print("\nOK — chain is clean. You can now (re-)create the unique index.")
        return 0
    print("\nWARN — forks still present. Do NOT create the unique index yet.")
    return 1


if __name__ == "__main__":
    sys.exit(main())