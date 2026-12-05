"""
prune_request_end.py — delete `request.end` audit rows older than N days.

Keeps all real audit events (auth.*, admin.*, driver.*, report.*,
live.*, audit.*) regardless of age.

After this runs, the hash chain is broken wherever rows were deleted.
Run `fix_chain_from_here.py` or `rebuild_audit_chain.py` afterwards to
repair it.

Usage:
    python prune_request_end.py            # default 3 days
    python prune_request_end.py --days 7   # custom cutoff
    python prune_request_end.py --dry-run  # just report, don't delete
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone

from services.supabase_client import admin_client


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=args.days)).isoformat()
    print(f"Cutoff: created_at < {cutoff}  (older than {args.days} days)")
    print(f"Mode:   {'DRY RUN' if args.dry_run else 'DELETE'}")

    client = admin_client()

    # 1. Count what would be deleted.
    cnt_resp = (client.table("audit_log")
                .select("id", count="exact")
                .eq("event", "request.end")
                .lt("created_at", cutoff)
                .execute())
    total = int(getattr(cnt_resp, "count", 0) or 0)
    print(f"\n`request.end` rows older than {args.days} days: {total}")

    if args.dry_run:
        print("\nDRY RUN — no rows deleted.")
        return 0

    if total == 0:
        print("\nNothing to delete.")
        return 0

    # 2. Delete in batches of 500 so a network hiccup doesn't leave a
    #    half-deleted state, and so each request is small.
    deleted = 0
    BATCH = 500
    while True:
        # Fetch a batch of IDs.
        resp = (client.table("audit_log")
                .select("id")
                .eq("event", "request.end")
                .lt("created_at", cutoff)
                .limit(BATCH)
                .execute())
        ids = [r["id"] for r in (resp.data or [])]
        if not ids:
            break

        # Delete them.
        (client.table("audit_log")
         .delete()
         .in_("id", ids)
         .execute())

        deleted += len(ids)
        print(f"  deleted {deleted}/{total}")

        if len(ids) < BATCH:
            break

    print(f"\nDone. Deleted {deleted} rows.")
    print("The hash chain is now broken at each deletion point.")
    print("Run `python fix_chain_from_here.py` to repair it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())