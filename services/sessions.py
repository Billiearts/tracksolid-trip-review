"""
services/sessions.py — Postgres-backed user sessions.

Every request that passes @login_required calls `load(sid)`, which
updates `last_seen_at` on the row. That makes `user_sessions.last_seen_at`
the de-facto "last activity" timestamp for every active user.

`last_seen_for_users(user_ids)` returns one row per user with the most
recent `last_seen_at` across all their sessions — used by the admin page
as the "Last login" column.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from services.supabase_client import admin_client


log = logging.getLogger(__name__)


_SESSION_TTL_DAYS = 30

# --- In-process session cache -------------------------------------------
# `load()` runs on every authenticated request (it's what @login_required
# calls to verify the session row) — 84k Supabase reads in the last
# billing cycle. A short per-process TTL cache cuts that sharply.
#
# Correctness notes:
#   * TTL is 30 s: a revoked session keeps working for at most 30 s on
#     this worker. delete() invalidates immediately (below), and the
#     cache is per-process so another worker's cache isn't affected —
#     acceptable for 30 s.
#   * A cached row is still re-validated for `expires_at` on every hit,
#     so an expired session never serves from cache.
#   * The `last_seen_at` bump writes the new value into the cached row
#     so the "last login" column stays accurate without a re-fetch.
_SESSION_CACHE_TTL_SECONDS = 30.0
_session_cache: dict[str, tuple[float, dict]] = {}
_session_cache_lock = threading.Lock()


def _cache_get(session_id: str) -> dict | None:
    now = time.time()
    with _session_cache_lock:
        entry = _session_cache.get(session_id)
        if entry is None:
            return None
        expires_at, row = entry
        if now > expires_at:
            _session_cache.pop(session_id, None)
            return None
        return row


def _cache_put(session_id: str, row: dict) -> None:
    with _session_cache_lock:
        _session_cache[session_id] = (
            time.time() + _SESSION_CACHE_TTL_SECONDS, row,
        )
        # Bound the cache — one entry per active session, but a long-
        # lived process could accumulate expired entries if a session is
        # never loaded again. Drop expired entries opportunistically.
        if len(_session_cache) > 5000:
            now = time.time()
            for k in [k for k, (exp, _) in _session_cache.items()
                      if now > exp]:
                _session_cache.pop(k, None)


def _cache_invalidate(session_id: str) -> None:
    with _session_cache_lock:
        _session_cache.pop(session_id, None)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create(*, user_id: str, email: str, role: str,
           full_name: str, extra_roles: list[str]) -> str:
    client = admin_client()
    now = _now()
    expires = now + timedelta(days=_SESSION_TTL_DAYS)
    payload = {
        "user_id":       user_id,
        "email":         email,
        "role":          role,
        "full_name":     full_name,
        "extra_roles":   extra_roles or [],
        "created_at":    now.isoformat(),
        "last_seen_at":  now.isoformat(),
        "expires_at":    expires.isoformat(),
    }
    resp = client.table("user_sessions").insert(payload).execute()
    rows = resp.data or []
    if not rows:
        raise RuntimeError("session create: no row returned")
    return rows[0]["id"]


def load(session_id: str) -> dict | None:
    if not session_id:
        return None

    # Fast path: serve from the in-process TTL cache when warm. Expiry
    # is re-checked on every hit so an expired session never serves
    # from cache (and the row is evicted).
    cached = _cache_get(session_id)
    if cached is not None:
        expires_at = cached.get("expires_at")
        if expires_at:
            try:
                exp = datetime.fromisoformat(
                    str(expires_at).replace("Z", "+00:00"))
                if exp < _now():
                    _cache_invalidate(session_id)
                    delete(session_id)
                    return None
            except ValueError:
                pass
        return cached

    client = admin_client()
    try:
        resp = (client.table("user_sessions")
                .select("*")
                .eq("id", session_id)
                .limit(1)
                .execute())
    except Exception:
        log.exception("session load failed for %s", session_id)
        return None

    rows = resp.data or []
    if not rows:
        return None
    row = rows[0]

    expires_at = row.get("expires_at")
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp < _now():
                _cache_invalidate(session_id)
                delete(session_id)
                return None
        except ValueError:
            pass

    # Bump last_seen_at so the admin page's Last login column reflects
    # real activity, not just the original sign-in. Throttled to once
    # per 60 s per session — otherwise every AJAX call on the page is
    # a Supabase write, which is both slow and quota-hungry.
    try:
        last = row.get("last_seen_at")
        bump = True
        if last:
            try:
                last_dt = datetime.fromisoformat(
                    str(last).replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - last_dt
                        ) < timedelta(seconds=60):
                    bump = False
            except ValueError:
                pass
        if bump:
            new_seen = _now().isoformat()
            client.table("user_sessions").update({
                "last_seen_at": new_seen,
            }).eq("id", session_id).execute()
            # Keep the cached row in sync so the next cache hit sees the
            # fresh last_seen_at without a re-fetch.
            row["last_seen_at"] = new_seen
    except Exception:
        log.debug("session load: last_seen bump failed for %s", session_id)

    _cache_put(session_id, row)
    return row


def delete(session_id: str) -> None:
    if not session_id:
        return
    _cache_invalidate(session_id)
    try:
        admin_client().table("user_sessions").delete().eq(
            "id", session_id).execute()
    except Exception:
        log.exception("session delete failed for %s", session_id)


def purge_expired() -> int:
    cutoff = _now().isoformat()
    try:
        resp = (admin_client().table("user_sessions")
                .delete()
                .lt("expires_at", cutoff)
                .execute())
        rows = resp.data or []
        for r in rows:
            sid = r.get("id")
            if sid:
                _cache_invalidate(sid)
        return len(rows)
    except Exception:
        log.exception("session purge failed")
        return 0


def last_seen_for_users(user_ids: list[str]) -> dict[str, datetime]:
    """Return {user_id: last_seen_at} for the given user IDs.

    One query, aggregated client-side (Supabase doesn't expose MAX +
    GROUP BY through the PostgREST client without an RPC). For a page of
    50 users this is trivial.
    """
    ids = [u for u in (user_ids or []) if u]
    if not ids:
        return {}

    try:
        resp = (admin_client().table("user_sessions")
                .select("user_id,last_seen_at")
                .in_("user_id", ids)
                .order("last_seen_at", desc=True)
                .execute())
    except Exception:
        log.exception("last_seen_for_users failed")
        return {}

    out: dict[str, datetime] = {}
    for row in (resp.data or []):
        uid = row.get("user_id")
        raw = row.get("last_seen_at")
        if not uid or not raw:
            continue
        if uid in out:
            # Already have the latest for this user; the ORDER BY
            # desc ensures the first hit per uid is the max.
            continue
        try:
            out[uid] = datetime.fromisoformat(
                str(raw).replace("Z", "+00:00")
            )
        except ValueError:
            continue
    return out