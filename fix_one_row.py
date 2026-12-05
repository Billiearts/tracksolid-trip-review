"""
fix_chain_from_here.py — repair the audit chain in one forward pass.

Finds the first mismatch (via a single verify_chain call), then walks
forward from that chain_seq, recomputing and updating each row in order,
using the just-computed hash of the previous row as `prev_hash`.

This is safe because:
  * Rows before the mismatch were verified OK by the initial scan.
  * Rows at and after the mismatch are recomputed deterministically from
    their content and their true predecessor.
  * Order is chain_seq ASC, so each update sees its real predecessor.
  * No verify_chain() is called in the loop — no full re-reads.

Retries each UPDATE up to 5× with backoff on transient network errors.

Run from the project root:

    python fix_chain_from_here.py
"""
from __future__ import annotations

import sys
import time
# Give httpx a longer read timeout so slow Supabase responses don't
# trigger a false "read operation timed out" mid-update.
import os
os.environ.setdefault("SUPABASE_HTTP_TIMEOUT_SECONDS", "120")

from services.audit import _row_digest, _client, verify_chain


MAX_RETRIES   = 8
PAGE_SIZE     = 200
PAUSE_SECONDS = 0.03


def _retryable(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in (
        "10054", "reset", "timeout", "timed out",
        "readerror", "readtimeout", "writetimeout",
        "connect", "connection", "temporarily unavailable",
        "502", "503", "504", "too many connections",
        "server disconnected", "remote protocol error",
        "incomplete chunked read", "stream closed",
    ))


def _do_with_retry(label: str, fn):
    """Run fn() with retries. Returns fn()'s result, or raises after
    MAX_RETRIES. Rebuilds the client implicitly via fn (fn closes over
    whatever it needs)."""
    last_exc = None
    for attempt in range(MAX_RETRIES):
        try:
            return fn()
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            last_exc = exc
            if not _retryable(exc):
                print(f"  !! non-retryable ({label}): {exc}")
                raise
            wait = min(2 ** attempt, 30)
            print(f"  ... retry {attempt + 1}/{MAX_RETRIES} ({label}) "
                  f"in {wait}s: {type(exc).__name__}")
            time.sleep(wait)
    print(f"  !! giving up on {label} after {MAX_RETRIES} retries: "
          f"{type(last_exc).__name__}: {last_exc}")
    raise last_exc


def _find_first_mismatch() -> tuple[str, int]:
    """Return (first_mismatch_id, chain_seq) or ('', 0) if clean."""
    # verify_chain has its own pagination. If it errors mid-scan, retry
    # the whole scan — but the scan is only ~17 paged GETs for 8k rows,
    # and it will succeed eventually.
    def _scan():
        r = verify_chain(limit=100_000)
        if r.get("error"):
            raise RuntimeError(r["error"])
        return r

    result = _do_with_retry("initial verify_chain", _scan)
    if result.get("ok"):
        return "", 0

    mismatch_id = result.get("first_mismatch")
    if not mismatch_id:
        raise RuntimeError(f"verify_chain reported not-ok with no "
                           f"first_mismatch: {result}")

    client = _client()
    resp = (client.table("audit_log")
            .select("chain_seq")
            .eq("id", mismatch_id)
            .limit(1)
            .execute())
    rows = resp.data or []
    if not rows:
        raise RuntimeError(f"first_mismatch id {mismatch_id} not found")
    return mismatch_id, int(rows[0]["chain_seq"])


def _load_page(client, start_seq: int, limit: int) -> list[dict]:
    resp = (client.table("audit_log")
            .select("id,chain_seq,event,actor_id,actor_email,target,detail,"
                    "severity,outcome,status_code,duration_ms,"
                    "request_id,meta,diff_json,tags,ip,created_at,"
                    "prev_hash,hash")
            .gte("chain_seq", start_seq)
            .order("chain_seq", desc=False)
            .limit(limit)
            .execute())
    return resp.data or []


def main() -> int:
    print("=== Finding first mismatch ===")
    mismatch_id, start_seq = _find_first_mismatch()
    if not mismatch_id:
        print("chain already clean.")
        return 0
    print(f"  first mismatch id = {mismatch_id}")
    print(f"  chain_seq         = {start_seq}")

    print("\n=== Walking forward from the break ===")
    client = _client()

    # Predecessor hash = the current hash of the row immediately before
    # the first mismatch. It was verified OK by the initial scan.
    pred_resp = _do_with_retry(
        "load predecessor",
        lambda: (client.table("audit_log")
                 .select("hash")
                 .lt("chain_seq", start_seq)
                 .order("chain_seq", desc=True)
                 .limit(1)
                 .execute()),
    )
    pred_rows = pred_resp.data or []
    prev_hash = pred_rows[0]["hash"] if pred_rows else ("0" * 64)
    print(f"  starting prev_hash = {prev_hash[:16]}...")

    cursor = start_seq
    fixed = 0

    while True:
        page = _do_with_retry(
            f"load page start_seq={cursor}",
            lambda: _load_page(client, cursor, PAGE_SIZE),
        )
        if not page:
            break

        for row in page:
            new_hash = _row_digest(row, prev_hash)
            if (row.get("prev_hash") == prev_hash
                    and row.get("hash") == new_hash):
                # Already correct; just advance.
                prev_hash = new_hash
                continue

            def _upd(r=row, ph=prev_hash, nh=new_hash):
                return (client.table("audit_log")
                        .update({"prev_hash": ph, "hash": nh})
                        .eq("id", r["id"])
                        .execute())

            _do_with_retry(f"update chain_seq={row['chain_seq']}", _upd)
            prev_hash = new_hash
            fixed += 1
            if fixed % 50 == 0:
                print(f"  ... {fixed} rows fixed (chain_seq={row['chain_seq']})")

        cursor = page[-1]["chain_seq"] + 1
        time.sleep(PAUSE_SECONDS)

    print(f"\n=== Done. {fixed} rows rewritten. ===")
    print(f"  new chain head: {prev_hash}")

    print("\n=== Final verify_chain ===")
    def _verify():
        r = verify_chain(limit=100_000)
        if r.get("error"):
            raise RuntimeError(r["error"])
        return r
    result = _do_with_retry("final verify_chain", _verify)
    if result.get("ok"):
        print(f"  OK — {result.get('checked', 0)} rows verified.")
        return 0
    print(f"  FAILED — mismatch at {result.get('first_mismatch')}")
    print(f"  expected = {result.get('expected')}")
    print(f"  actual   = {result.get('actual')}")
    return 1


if __name__ == "__main__":
    sys.exit(main())